"""ASGI transport for the CG Production Assistant.

The AWS Lambda Web Adapter runs this app in Lambda.  Keeping HTTP concerns here
lets the agent and service modules remain usable from diagnostics and tests.
"""

import asyncio
import logging
import os
import time
from typing import Annotated, Any, AsyncGenerator, Callable, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from src.auth.cognito import authenticate_user, validate_token, signup_user
from src.services.conversations import (
    add_message,
    create_conversation,
    delete_conversation,
    generate_title_from_query,
    get_conversation,
    get_conversation_context,
    list_conversations,
)
from src.services.models import DEFAULT_MODEL, MODELS, enabled_models
from src.services.quotas import LimitReached, QuotaUnavailable, admit_message
from src.services.streaming import dynamo_safe, final_answer_prompt, sse

logger = logging.getLogger(__name__)
# How long a chat waits on the database before telling the client it is being woken.
DATABASE_WAKE_NOTICE_SECONDS = 1.5
app = FastAPI(title="CG Production Assistant API", docs_url=None, redoc_url=None)


def run_chat_agent_request(
    query: str,
    conversation_history: list,
    uploaded_image_base64: Optional[str],
    filters: Optional[Dict[str, Any]] = None,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    model: str = DEFAULT_MODEL,
) -> Dict[str, Any]:
    """Load the heavyweight agent stack only for an actual chat request."""
    from src.core.chat_agent import run_chat_agent

    return run_chat_agent(
        query, conversation_history, uploaded_image_base64, 2, filters, on_event, model
    )


def filter_options_request() -> Dict[str, Any]:
    """Defer the database driver import until filter options are actually requested."""
    from src.services.database import get_filter_options

    return get_filter_options()


def ensure_database_awake_request() -> float:
    """Defer the database driver import until a request actually needs the database."""
    from src.services.database import ensure_awake

    return ensure_awake()


def warm_up_events_request():
    """Defer the warmup module (and what it loads) until a client asks for it."""
    from src.services.warmup import warm_up_events

    return warm_up_events()


def stream_final_answer_request(query: str, candidate: str, model: str):
    """Defer Bedrock client initialization until a response is ready to stream."""
    from src.services.bedrock_client import invoke_bedrock

    return invoke_bedrock(
        final_answer_prompt(query, candidate),
        streaming=True,
        temperature=0.2,
        max_tokens=2048,
        model=model,
    )


FilterValue = Annotated[str, StringConstraints(min_length=1, max_length=255)]


class SearchFilters(BaseModel):
    """Restrict a search. An empty list means no restriction for that dimension."""

    shows: List[FilterValue] = Field(
        default_factory=list,
        max_length=100,
        description="Show names (files.show) to search in, as listed by GET /api/filters.",
    )
    file_types: List[FilterValue] = Field(
        default_factory=list,
        max_length=100,
        description="File types (files.file_type) to search in, such as image, video or blend.",
    )


class ChatRequest(BaseModel):
    model: Optional[str] = None
    query: str = Field(min_length=1, max_length=20_000)
    conversation_id: Optional[str] = None
    uploaded_image_base64: Optional[str] = Field(default=None, max_length=2_000_000)
    filters: Optional[SearchFilters] = None


class ModelOption(BaseModel):
    id: str
    label: str


class ModelCatalog(BaseModel):
    default: str
    models: List[ModelOption]


class FilterOption(BaseModel):
    name: str
    file_count: int


class FilterOptions(BaseModel):
    shows: List[FilterOption]
    file_types: List[FilterOption]


class CredentialsRequest(BaseModel):
    email: str
    password: str


def authenticated_claims(
    x_cognito_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> dict:
    """Accept the CloudFront-forwarded token or a local Bearer token."""
    token = x_cognito_token
    if not token and authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            token = value
    claims = validate_token(token) if token else None
    if not claims or not claims.get("sub"):
        raise HTTPException(status_code=401, detail="Authentication required")
    return claims


def authenticated_user(claims: dict = Depends(authenticated_claims)) -> str:
    return claims.get("email") or claims.get("cognito:username") or claims["sub"]


async def chat_events(
    request: Request,
    payload: ChatRequest,
    user_id: str,
) -> AsyncGenerator[str, None]:
    conversation_id = payload.conversation_id
    history = []
    if conversation_id:
        conversation = await asyncio.to_thread(get_conversation, conversation_id, user_id)
        if conversation:
            history = await asyncio.to_thread(
                get_conversation_context, conversation_id, user_id, 10
            )
        else:
            conversation_id = None

    if not conversation_id:
        title = generate_title_from_query(payload.query)
        conversation_id = await asyncio.to_thread(create_conversation, user_id, title)

    filters = payload.filters.model_dump() if payload.filters else None
    filters_active = bool(filters and (filters["shows"] or filters["file_types"]))

    await asyncio.to_thread(add_message, conversation_id, user_id, "user", payload.query)
    yield sse("agent_start", {"conversation_id": conversation_id, "attempts": 0})
    if filters_active:
        yield sse("filters", filters)

    # The database pauses when idle and takes about 15 seconds to resume. Say so instead of
    # leaving the first step looking stuck; when it is awake this check takes milliseconds.
    wake = asyncio.create_task(asyncio.to_thread(ensure_database_awake_request))
    try:
        done, _ = await asyncio.wait({wake}, timeout=DATABASE_WAKE_NOTICE_SECONDS)
        if not done:
            yield sse("status", {
                "stage": "waking_database",
                "message": "Waking the database (about 15 seconds)",
            })
            while not wake.done():
                if await request.is_disconnected():
                    return
                done, _ = await asyncio.wait({wake}, timeout=12)
                if not done:
                    yield ": heartbeat\n\n"
        wake.result()
    except Exception:
        # The agent reports database failures itself; this check only improves the wait.
        logger.warning("Database wake check failed", exc_info=True)

    yield sse("status", {"stage": "analyzing", "message": "Analyzing your request"})

    # The agent runs in a worker thread and reports each step (interpreted request, SQL,
    # results, stage changes) as it happens. Events cross back to the event loop through
    # this queue; the task's done callback queues a sentinel that arrives after them all.
    loop = asyncio.get_running_loop()
    events: asyncio.Queue = asyncio.Queue()
    finished = object()

    def on_event(event: str, data: Dict[str, Any]) -> None:
        loop.call_soon_threadsafe(events.put_nowait, (event, data))

    task = asyncio.create_task(
        asyncio.to_thread(
            run_chat_agent_request,
            payload.query,
            history,
            payload.uploaded_image_base64,
            filters,
            on_event,
            payload.model or DEFAULT_MODEL,
        )
    )
    task.add_done_callback(lambda _: events.put_nowait(finished))
    try:
        while True:
            if await request.is_disconnected():
                task.cancel()
                return
            try:
                item = await asyncio.wait_for(events.get(), timeout=12)
            except asyncio.TimeoutError:
                # SSE comments keep CloudFront and browsers from treating a long model or
                # database operation as an idle response.
                yield ": heartbeat\n\n"
                continue
            if item is finished:
                break
            event, data = item
            yield sse(event, data)

        result = await task

        for thumbnail in result.get("thumbnails_to_display", []):
            yield sse("thumbnail", thumbnail)

        yield sse("status", {"stage": "answering", "message": "Writing the answer"})
        yield sse("answer_start", {})
        candidate = result.get("final_answer") or "No answer was generated."
        chunks = stream_final_answer_request(payload.query, candidate, payload.model or DEFAULT_MODEL)
        complete_answer = ""
        for chunk in chunks:
            if await request.is_disconnected():
                return
            complete_answer += chunk
            yield sse("answer_chunk", {"text": chunk})

        yield sse("answer_end", {})
        await asyncio.to_thread(
            add_message,
            conversation_id,
            user_id,
            "assistant",
            complete_answer,
            [
                {
                    "sql_query": result.get("sql_query"),
                    "result_count": len(result.get("query_results", [])),
                    "results": dynamo_safe(result.get("query_results", [])[:10]),
                    **({"filters": filters} if filters_active else {}),
                }
            ],
        )
        yield sse(
            "done",
            {
                "conversation_id": conversation_id,
                "message_count": len(history) + 2,
            },
        )
    except (LimitReached, QuotaUnavailable) as exc:
        message = str(exc) if isinstance(exc, LimitReached) else "Usage limits are temporarily unavailable. Try again shortly."
        yield sse("error", {"message": message})
        yield sse("done", {"conversation_id": conversation_id, "failed": True})
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("Streaming chat failed")
        yield sse("error", {"message": "The assistant could not complete this request."})
        yield sse("done", {"conversation_id": conversation_id, "failed": True})


@app.get("/health")
@app.get("/api/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.post("/api/warmup")
async def warmup(user_id: str = Depends(authenticated_user)) -> Dict[str, Any]:
    """Pre-load models and database pools so the first chat request is not a cold one."""
    from src.services.warmup import warm_up

    return await asyncio.to_thread(warm_up)


async def warmup_events(request: Request) -> AsyncGenerator[str, None]:
    """Relay warmup progress as `status` events, with heartbeats while a step is slow."""
    loop = asyncio.get_running_loop()
    events: asyncio.Queue = asyncio.Queue()
    finished = object()

    def produce() -> None:
        try:
            for event in warm_up_events_request():
                loop.call_soon_threadsafe(events.put_nowait, event)
        except Exception:
            logger.exception("Streamed warmup failed")
            loop.call_soon_threadsafe(
                events.put_nowait,
                {"stage": "partial", "message": "The assistant is not fully loaded yet"},
            )

    task = asyncio.create_task(asyncio.to_thread(produce))
    task.add_done_callback(lambda _: events.put_nowait(finished))
    while True:
        if await request.is_disconnected():
            # The work carries on in its thread so the next request still benefits.
            return
        try:
            item = await asyncio.wait_for(events.get(), timeout=12)
        except asyncio.TimeoutError:
            yield ": heartbeat\n\n"
            continue
        if item is finished:
            return
        yield sse("status", item)


@app.post("/api/warmup/stream")
async def warmup_stream(request: Request, user_id: str = Depends(authenticated_user)) -> StreamingResponse:
    """Warm the container and wake the database, reporting progress as it happens."""
    return StreamingResponse(
        warmup_events(request),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@app.get("/api/filters", response_model=FilterOptions)
async def filter_options(user_id: str = Depends(authenticated_user)) -> Dict[str, Any]:
    """Shows and file types a chat request can be restricted to, with file counts."""
    return await asyncio.to_thread(filter_options_request)


@app.get("/api/models", response_model=ModelCatalog)
def models(user_id: str = Depends(authenticated_user)):
    return {"default": DEFAULT_MODEL, "models": [{"id": key, "label": MODELS[key][0]} for key in enabled_models()]}


@app.post("/api/chat", responses={429: {"description": "Chat quota reached"}, 503: {"description": "Quota storage unavailable"}})
async def chat(
    payload: ChatRequest,
    request: Request,
    user_id: str = Depends(authenticated_user),
    claims: dict = Depends(authenticated_claims),
) -> StreamingResponse:
    model = DEFAULT_MODEL if payload.model is None else payload.model
    if model not in enabled_models():
        raise HTTPException(422, "Unknown or disabled chat model")
    try:
        await asyncio.to_thread(admit_message, claims["sub"], model)
    except LimitReached as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": str(max(1, exc.reset - int(time.time())))}) from exc
    except QuotaUnavailable as exc:
        raise HTTPException(503, "Usage limits are temporarily unavailable. Try again shortly.") from exc
    return StreamingResponse(
        chat_events(request, payload, user_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@app.get("/api/conversations")
async def conversations(user_id: str = Depends(authenticated_user)) -> Dict[str, Any]:
    return {"conversations": await asyncio.to_thread(list_conversations, user_id, 50)}


@app.get("/api/conversations/{conversation_id}")
async def conversation(
    conversation_id: str, user_id: str = Depends(authenticated_user)
) -> Dict[str, Any]:
    item = await asyncio.to_thread(get_conversation, conversation_id, user_id)
    if not item:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"conversation": item}


@app.delete("/api/conversations/{conversation_id}")
async def remove_conversation(
    conversation_id: str, user_id: str = Depends(authenticated_user)
) -> Dict[str, str]:
    deleted = await asyncio.to_thread(delete_conversation, conversation_id, user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"message": "Conversation deleted"}


# Credential-based login for non-browser clients (the Blender add-on) that
# cannot perform a browser OAuth redirect.
@app.post("/api/auth")
async def auth(payload: CredentialsRequest) -> Dict[str, Any]:
    tokens = await asyncio.to_thread(authenticate_user, payload.email, payload.password)
    if not tokens:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {**tokens, "user_id": payload.email}


@app.post("/api/signup")
async def signup(payload: CredentialsRequest) -> Dict[str, Any]:
    result = await asyncio.to_thread(signup_user, payload.email, payload.password)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("message", "Sign-up failed"))
    response: Dict[str, Any] = {
        "message": result["message"],
        "user_confirmed": result.get("user_confirmed", False),
    }
    if result.get("tokens"):
        response.update(result["tokens"])
        response["user_id"] = payload.email
    return response


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
