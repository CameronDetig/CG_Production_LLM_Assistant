"""Route checks for the deployed FastAPI app (backend/api_app.py) with AWS-backed services stubbed.

The DynamoDB conversation store and the Cognito helpers are replaced with mocks before api_app
is imported; the agent, database and Bedrock calls are already deferred behind *_request helpers,
which the tests patch directly. Needs fastapi and httpx (for TestClient).

Run from the repo root:  PYTHONPATH=backend python -m unittest tests.backend.test_api_app
"""

import importlib
import json
import os
import sys
import time
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'backend'))

from fastapi.testclient import TestClient  # noqa: E402

STUBBED_MODULES = ['src.services.conversations', 'src.auth.cognito']

# Assigned in setUpModule once the AWS-backed modules are stubbed.
_patcher: Any = None
api_app: Any = None
client: Any = None

AUTH = {'Authorization': 'Bearer good-token'}


def setUpModule():
    global _patcher, api_app, client
    _patcher = patch.dict(sys.modules, {name: MagicMock() for name in STUBBED_MODULES})
    _patcher.start()
    sys.modules.pop('api_app', None)
    api_app = importlib.import_module('api_app')
    client = TestClient(api_app.app)


def tearDownModule():
    sys.modules.pop('api_app', None)
    _patcher.stop()


def parse_sse(text):
    """Return [(event, data)] for each SSE event, skipping heartbeat comments."""
    events = []
    for block in text.strip().split('\n\n'):
        lines = block.split('\n')
        if lines[0].startswith(':'):
            continue
        event = lines[0].removeprefix('event: ')
        data = json.loads(lines[1].removeprefix('data: '))
        events.append((event, data))
    return events


class ApiAppTestCase(unittest.TestCase):
    def setUp(self):
        self.patches = {
            name: patch.object(api_app, name) for name in (
                'admit_message', 'validate_token', 'authenticate_user', 'signup_user',
                'create_conversation', 'get_conversation', 'get_conversation_context',
                'add_message', 'list_conversations', 'delete_conversation',
                'generate_title_from_query', 'run_chat_agent_request',
                'stream_final_answer_request', 'filter_options_request',
                'ensure_database_awake_request', 'warm_up_events_request',
            )
        }
        self.mocks = {name: p.start() for name, p in self.patches.items()}
        self.addCleanup(patch.stopall)
        self.mocks['validate_token'].side_effect = (
            lambda token: {'email': 'user-1', 'sub': 'subject-1'} if token == 'good-token' else None
        )


class HealthAndAuthTest(ApiAppTestCase):
    def test_health_on_both_paths(self):
        for path in ('/health', '/api/health'):
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'status': 'ok'})

    def test_missing_token_returns_401(self):
        response = client.get('/api/conversations')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {'detail': 'Authentication required'})

    def test_invalid_token_returns_401(self):
        response = client.get('/api/conversations', headers={'Authorization': 'Bearer bad'})
        self.assertEqual(response.status_code, 401)

    def test_cloudfront_token_header_is_accepted(self):
        self.mocks['list_conversations'].return_value = []
        response = client.get('/api/conversations', headers={'X-Cognito-Token': 'good-token'})
        self.assertEqual(response.status_code, 200)

    def test_non_bearer_authorization_is_rejected(self):
        response = client.get('/api/conversations', headers={'Authorization': 'Basic good-token'})
        self.assertEqual(response.status_code, 401)

    def test_auth_success_returns_tokens(self):
        self.mocks['authenticate_user'].return_value = {'id_token': 'i', 'access_token': 'a'}
        response = client.post('/api/auth', json={'email': 'a@example.com', 'password': 'pw'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'id_token': 'i', 'access_token': 'a', 'user_id': 'a@example.com'})

    def test_auth_failure_returns_401(self):
        self.mocks['authenticate_user'].return_value = None
        response = client.post('/api/auth', json={'email': 'a@example.com', 'password': 'pw'})
        self.assertEqual(response.status_code, 401)

    def test_signup_failure_returns_400_with_message(self):
        self.mocks['signup_user'].return_value = {'success': False, 'message': 'Password too short'}
        response = client.post('/api/signup', json={'email': 'a@example.com', 'password': 'pw'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {'detail': 'Password too short'})

    def test_signup_with_tokens_logs_the_user_in(self):
        self.mocks['signup_user'].return_value = {
            'success': True, 'message': 'ok', 'user_confirmed': True, 'tokens': {'id_token': 'i'},
        }
        response = client.post('/api/signup', json={'email': 'a@example.com', 'password': 'pw'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'message': 'ok', 'user_confirmed': True, 'id_token': 'i', 'user_id': 'a@example.com',
        })


class ConversationRoutesTest(ApiAppTestCase):
    def test_list_is_scoped_to_the_user(self):
        self.mocks['list_conversations'].return_value = [{'conversation_id': 'c1'}]
        response = client.get('/api/conversations', headers=AUTH)
        self.assertEqual(response.json(), {'conversations': [{'conversation_id': 'c1'}]})
        self.mocks['list_conversations'].assert_called_once_with('user-1', 50)

    def test_get_existing_and_missing(self):
        self.mocks['get_conversation'].side_effect = lambda cid, uid: {'conversation_id': cid} if cid == 'c1' else None
        self.assertEqual(client.get('/api/conversations/c1', headers=AUTH).json(),
                         {'conversation': {'conversation_id': 'c1'}})
        self.assertEqual(client.get('/api/conversations/nope', headers=AUTH).status_code, 404)

    def test_delete_existing_and_missing(self):
        self.mocks['delete_conversation'].side_effect = lambda cid, uid: cid == 'c1'
        self.assertEqual(client.delete('/api/conversations/c1', headers=AUTH).status_code, 200)
        self.assertEqual(client.delete('/api/conversations/nope', headers=AUTH).status_code, 404)
        self.mocks['delete_conversation'].assert_any_call('c1', 'user-1')

    def test_filters_returns_options(self):
        self.mocks['filter_options_request'].return_value = {
            'shows': [{'name': 'charge', 'file_count': 3}], 'file_types': [],
        }
        response = client.get('/api/filters', headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['shows'], [{'name': 'charge', 'file_count': 3}])

    def test_filters_requires_auth(self):
        self.assertEqual(client.get('/api/filters').status_code, 401)


class ChatStreamTest(ApiAppTestCase):
    def setUp(self):
        super().setUp()
        self.mocks['generate_title_from_query'].return_value = 'Title'
        self.mocks['create_conversation'].return_value = 'new-conv'
        self.agent_result = {
            'enhanced_query': 'better query',
            'sql_query': 'SELECT 1',
            'query_results': [{'n': 1}],
            'all_sql_queries': [{'sql': 'SELECT 1', 'attempt': 1, 'results': [{'n': 1}], 'result_count': 1}],
            'thumbnails_to_display': [],
            'final_answer': 'One row.',
        }

        def run_agent(query, history, image, filters, on_event, model):
            # The real agent reports these from inside its graph nodes as each step finishes.
            on_event('enhanced_query', {'query': 'better query'})
            on_event('status', {'stage': 'generating_sql', 'message': 'Writing a database query'})
            on_event('sql_query', {'query': 'SELECT 1', 'attempt': 1})
            on_event('query_results', {'count': 1, 'attempt': 1, 'results': [{'n': 1}]})
            return self.agent_result

        self.mocks['run_chat_agent_request'].side_effect = run_agent
        self.mocks['stream_final_answer_request'].return_value = iter(['One ', 'row.'])

    def chat(self, body):
        response = client.post('/api/chat', json=body, headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers['content-type'].startswith('text/event-stream'))
        return parse_sse(response.text)

    def test_model_catalog_and_selection(self):
        catalog = client.get('/api/models', headers=AUTH).json()
        self.assertEqual(catalog['default'], 'gpt-oss-120b')
        self.assertEqual([m['id'] for m in catalog['models']], ['gpt-oss-120b', 'gpt-oss-20b', 'claude-haiku-4-5'])
        for model in [None, 'gpt-oss-20b', 'claude-haiku-4-5']:
            self.chat({'query': 'hello', **({'model': model} if model else {})})
            expected = model or catalog['default']
            self.mocks['admit_message'].assert_called_with('subject-1', expected)
            self.assertEqual(self.mocks['run_chat_agent_request'].call_args.args[-1], expected)
            self.assertEqual(self.mocks['stream_final_answer_request'].call_args.args[-1], expected)

    def test_disabled_and_retired_models_rejected_before_admission(self):
        with patch.dict(os.environ, {'CHAT_ENABLED_MODELS': 'gpt-oss-120b'}):
            for model in ['gpt-oss-20b', 'claude-haiku-4-5', 'gpt-6-luna', 'claude-sonnet-5-5', '']:
                response = client.post('/api/chat', json={'query': 'hello', 'model': model}, headers=AUTH)
                self.assertEqual(response.status_code, 422)
        self.mocks['admit_message'].assert_not_called()

    def test_limit_blocks_work_before_streaming(self):
        self.mocks['admit_message'].side_effect = api_app.LimitReached('minute', int(time.time()) + 30)
        response = client.post('/api/chat', json={'query': 'hello'}, headers=AUTH)
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers['Retry-After']), 0)
        self.mocks['create_conversation'].assert_not_called()
        self.mocks['ensure_database_awake_request'].assert_not_called()

    def test_limit_during_turn_is_terminal(self):
        for stage in ['run_chat_agent_request', 'stream_final_answer_request']:
            with self.subTest(stage=stage), patch.object(api_app, stage, side_effect=api_app.LimitReached('global', 86400)):
                events = self.chat({'query': 'hello'})
                self.assertEqual(events[-2][0], 'error')
                self.assertIn('daily model call limit', events[-2][1]['message'])
                self.assertTrue(events[-1][1]['failed'])

    def test_new_conversation_streams_full_event_sequence(self):
        events = self.chat({'query': 'how many?'})
        names = [name for name, _ in events]
        self.assertEqual(names, [
            'agent_start', 'status', 'enhanced_query', 'status', 'sql_query', 'query_results',
            'status', 'answer_start', 'answer_chunk', 'answer_chunk', 'answer_end', 'done',
        ])
        self.assertEqual(events[3][1], {'stage': 'generating_sql', 'message': 'Writing a database query'})
        self.assertEqual(events[6][1]['stage'], 'answering')
        self.assertEqual(events[0][1]['conversation_id'], 'new-conv')
        self.assertEqual(events[-1][1], {'conversation_id': 'new-conv', 'message_count': 2})
        assistant_call = self.mocks['add_message'].call_args_list[-1]
        self.assertEqual(assistant_call.args[:4], ('new-conv', 'user-1', 'assistant', 'One row.'))

    def test_agent_events_are_streamed_as_reported_not_replayed_from_result(self):
        self.mocks['run_chat_agent_request'].side_effect = None
        self.mocks['run_chat_agent_request'].return_value = self.agent_result
        events = self.chat({'query': 'q'})
        names = [name for name, _ in events]
        for name in ('enhanced_query', 'sql_query', 'query_results'):
            self.assertNotIn(name, names)

    def test_thumbnails_follow_agent_events(self):
        thumbnail = {'file_id': 7, 'file_name': 'a.png', 'file_type': 'image', 'thumbnail_url': 'https://t'}
        self.agent_result['thumbnails_to_display'] = [thumbnail]
        events = self.chat({'query': 'q'})
        names = [name for name, _ in events]
        self.assertLess(names.index('query_results'), names.index('thumbnail'))
        self.assertLess(names.index('thumbnail'), names.index('answer_start'))
        self.assertIn(('thumbnail', thumbnail), events)

    def test_active_filters_are_announced_and_passed_to_agent(self):
        filters = {'shows': ['charge'], 'file_types': []}
        events = self.chat({'query': 'q', 'filters': filters})
        self.assertIn(('filters', filters), events)
        self.assertEqual(self.mocks['run_chat_agent_request'].call_args.args[3], filters)

    def test_empty_filters_are_not_announced(self):
        events = self.chat({'query': 'q', 'filters': {'shows': [], 'file_types': []}})
        self.assertNotIn('filters', [name for name, _ in events])

    def test_unknown_conversation_starts_a_new_one(self):
        self.mocks['get_conversation'].return_value = None
        events = self.chat({'query': 'q', 'conversation_id': 'someone-elses'})
        self.assertEqual(events[0][1]['conversation_id'], 'new-conv')
        self.mocks['get_conversation_context'].assert_not_called()

    def test_agent_failure_emits_error_and_failed_done(self):
        self.mocks['run_chat_agent_request'].side_effect = RuntimeError('boom')
        with self.assertLogs('api_app', 'ERROR'):
            events = self.chat({'query': 'q'})
        self.assertEqual(events[-2][0], 'error')
        self.assertEqual(events[-1], ('done', {'conversation_id': 'new-conv', 'failed': True}))

    def test_chat_requires_auth_and_valid_body(self):
        self.assertEqual(client.post('/api/chat', json={'query': 'q'}).status_code, 401)
        self.assertEqual(client.post('/api/chat', json={'query': ''}, headers=AUTH).status_code, 422)

    def test_awake_database_adds_no_status(self):
        events = self.chat({'query': 'q'})
        stages = [data.get('stage') for name, data in events if name == 'status']
        self.assertNotIn('waking_database', stages)
        self.mocks['ensure_database_awake_request'].assert_called_once_with()

    def test_slow_database_is_announced_before_the_agent_starts(self):
        def resume():
            time.sleep(0.2)
            return 0.2

        self.mocks['ensure_database_awake_request'].side_effect = resume
        with patch.object(api_app, 'DATABASE_WAKE_NOTICE_SECONDS', 0.01):
            events = self.chat({'query': 'q'})
        stages = [data.get('stage') for name, data in events if name == 'status']
        self.assertEqual(stages[:2], ['waking_database', 'analyzing'])
        self.assertIn('database', events[1][1]['message'])

    def test_failed_wake_check_does_not_fail_the_chat(self):
        self.mocks['ensure_database_awake_request'].side_effect = RuntimeError('no route')
        events = self.chat({'query': 'q'})
        self.assertEqual(events[-1][0], 'done')
        self.assertNotIn('error', [name for name, _ in events])


class WarmupStreamTest(ApiAppTestCase):
    def test_progress_is_relayed_as_status_events(self):
        self.mocks['warm_up_events_request'].return_value = iter([
            {'stage': 'server_ready', 'message': 'Server is up'},
            {'stage': 'warming', 'message': 'Waking the database'},
            {'stage': 'ready', 'message': 'Ready', 'steps': {'database': '14800ms', 'assistant': 'warm', 'search_model': 'loading'}},
        ])
        response = client.post('/api/warmup/stream', headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers['content-type'].startswith('text/event-stream'))
        events = parse_sse(response.text)
        self.assertEqual([name for name, _ in events], ['status', 'status', 'status'])
        self.assertEqual([data['stage'] for _, data in events], ['server_ready', 'warming', 'ready'])

    def test_a_crash_is_reported_as_partial_not_as_an_http_error(self):
        def broken():
            yield {'stage': 'server_ready', 'message': 'Server is up'}
            raise RuntimeError('model download failed')

        self.mocks['warm_up_events_request'].return_value = broken()
        response = client.post('/api/warmup/stream', headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([data['stage'] for _, data in parse_sse(response.text)], ['server_ready', 'partial'])

    def test_requires_auth(self):
        self.assertEqual(client.post('/api/warmup/stream').status_code, 401)
        self.mocks['warm_up_events_request'].assert_not_called()


if __name__ == '__main__':
    unittest.main()
