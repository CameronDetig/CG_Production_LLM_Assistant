"""
Operator definitions for CG Production Assistant addon.
Handles user interactions and API calls.
"""

import bpy
import os
import tempfile
import threading
import time
import queue
import webbrowser
import urllib.request
from bpy.props import StringProperty, BoolProperty
from bpy.types import Operator

from .properties import set_model_catalog
from .api_client import get_api_client, reset_api_client, APIClient
from .utils import (
    image_to_base64, format_chat_response, format_progress, get_temp_image_path,
    response_details, waiting_for_warmup_text, warmup_status_text,
)

# True while a warm-up request is running. Kept here, not on the scene, so a .blend saved
# mid-warm-up cannot reopen with the flag stuck on.
_warmup_running = False
# How long a question waits for warm-up before it is sent regardless.
WARMUP_WAIT_LIMIT_SECONDS = 30


# ============================================================================
# Authentication Operators
# ============================================================================

class CG_OT_Login(Operator):
    """Log in to the CG Production Assistant backend"""
    bl_idname = "cg_assistant.login"
    bl_label = "Login"
    bl_description = "Authenticate with the backend"
    
    _timer = None
    _client = None
    
    def modal(self, context, event):
        if event.type == 'TIMER':
            response = self._client.get_response()
            if response:
                status, result = response
                props = context.scene.cg_assistant
                prefs = context.preferences.addons[__package__].preferences
                
                if status == 'success' and result.success:
                    # Store token and user info
                    prefs.auth_token = result.data.get('id_token', '')
                    prefs.user_email = result.data.get('user_id', props.login_email)
                    props.is_authenticated = True
                    props.auth_status = f"Logged in as {prefs.user_email}"
                    props.login_password = ""  # Clear password
                    
                    # Load conversations
                    bpy.ops.cg_assistant.refresh_conversations()
                    bpy.ops.cg_assistant.refresh_filters('INVOKE_DEFAULT')
                    bpy.ops.cg_assistant.warm_up('INVOKE_DEFAULT')
                else:
                    error_msg = result.error if hasattr(result, 'error') else str(result)
                    props.auth_status = f"Login failed: {error_msg}"
                    props.is_authenticated = False
                
                props.is_loading = False
                self.cancel(context)
                return {'FINISHED'}
        
        return {'PASS_THROUGH'}
    
    def invoke(self, context, event):
        props = context.scene.cg_assistant
        
        if not props.login_email or not props.login_password:
            self.report({'WARNING'}, "Please enter email and password")
            return {'CANCELLED'}
        
        props.is_loading = True
        props.auth_status = "Logging in..."
        
        self._client = get_api_client(context)
        self._client.authenticate_async(props.login_email, props.login_password)
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        wm.modal_handler_add(self)
        
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


class CG_OT_DemoLogin(Operator):
    """Quick login with demo account"""
    bl_idname = "cg_assistant.demo_login"
    bl_label = "Demo Login"
    bl_description = "Login with the demo account"
    
    _timer = None
    _client = None
    
    def modal(self, context, event):
        if event.type == 'TIMER':
            response = self._client.get_response()
            if response:
                status, result = response
                props = context.scene.cg_assistant
                prefs = context.preferences.addons[__package__].preferences
                
                if status == 'success' and result.success:
                    prefs.auth_token = result.data.get('id_token', '')
                    prefs.user_email = result.data.get('user_id', prefs.demo_email)
                    props.is_authenticated = True
                    props.auth_status = f"Logged in as {prefs.user_email}"
                    
                    # Load conversations
                    bpy.ops.cg_assistant.refresh_conversations()
                    bpy.ops.cg_assistant.refresh_filters('INVOKE_DEFAULT')
                    bpy.ops.cg_assistant.warm_up('INVOKE_DEFAULT')
                else:
                    error_msg = result.error if hasattr(result, 'error') else str(result)
                    props.auth_status = f"Demo login failed: {error_msg}"
                
                props.is_loading = False
                self.cancel(context)
                return {'FINISHED'}
        
        return {'PASS_THROUGH'}
    
    def invoke(self, context, event):
        props = context.scene.cg_assistant
        prefs = context.preferences.addons[__package__].preferences
        
        props.is_loading = True
        props.auth_status = "Logging in with demo account..."
        
        self._client = get_api_client(context)
        self._client.authenticate_async(prefs.demo_email, prefs.demo_password)
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        wm.modal_handler_add(self)
        
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


class CG_OT_Logout(Operator):
    """Log out from the CG Production Assistant"""
    bl_idname = "cg_assistant.logout"
    bl_label = "Logout"
    bl_description = "Log out from the backend"
    
    def execute(self, context):
        props = context.scene.cg_assistant
        prefs = context.preferences.addons[__package__].preferences
        
        # Clear authentication
        prefs.auth_token = ""
        prefs.user_email = ""
        props.is_authenticated = False
        props.auth_status = "Logged out"
        
        # Clear conversations
        context.scene.cg_conversations.clear()
        props.current_conversation_id = ""
        
        # Clear chat history
        context.scene.cg_chat_history.clear()
        
        # Clear search filters
        context.scene.cg_filter_shows.clear()
        context.scene.cg_filter_file_types.clear()
        props.filters_status = ""
        props.backend_status = ""
        
        # Reset API client
        reset_api_client()
        
        return {'FINISHED'}


# ============================================================================
# Conversation Operators
# ============================================================================

class CG_OT_RefreshConversations(Operator):
    """Refresh the conversations list"""
    bl_idname = "cg_assistant.refresh_conversations"
    bl_label = "Refresh Conversations"
    bl_description = "Reload conversations from the server"
    
    _timer = None
    _client = None
    
    def modal(self, context, event):
        if event.type == 'TIMER':
            response = self._client.get_response()
            if response:
                status, result = response
                props = context.scene.cg_assistant
                
                if status == 'success' and result.success:
                    conversations = result.data.get('conversations', [])
                    
                    # Clear and rebuild conversations list
                    context.scene.cg_conversations.clear()
                    for conv in conversations:
                        item = context.scene.cg_conversations.add()
                        item.conversation_id = conv.get('conversation_id', '')
                        item.title = conv.get('title', 'Untitled')
                
                props.is_loading = False
                self.cancel(context)
                return {'FINISHED'}
        
        return {'PASS_THROUGH'}
    
    def invoke(self, context, event):
        props = context.scene.cg_assistant
        
        if not props.is_authenticated:
            self.report({'WARNING'}, "Please log in first")
            return {'CANCELLED'}
        
        props.is_loading = True
        
        self._client = get_api_client(context)
        self._client.get_conversations_async()
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        wm.modal_handler_add(self)
        
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


class CG_OT_LoadConversation(Operator):
    """Load a conversation"""
    bl_idname = "cg_assistant.load_conversation"
    bl_label = "Load Conversation"
    bl_description = "Load the selected conversation"
    
    conversation_id: StringProperty()
    
    _timer = None
    _client = None
    
    def modal(self, context, event):
        if event.type == 'TIMER':
            response = self._client.get_response()
            if response:
                status, result = response
                props = context.scene.cg_assistant
                
                if status == 'success' and result.success:
                    conversation = result.data.get('conversation', {})
                    messages = conversation.get('messages', [])
                    
                    # Clear and rebuild chat history
                    context.scene.cg_chat_history.clear()
                    for msg in messages:
                        item = context.scene.cg_chat_history.add()
                        item.role = msg.get('role', 'user')
                        item.content = msg.get('content', '') or ''
                    props.chat_history_index = max(0, len(context.scene.cg_chat_history) - 1)

                    props.current_conversation_id = self.conversation_id
                
                props.is_loading = False
                self.cancel(context)
                return {'FINISHED'}
        
        return {'PASS_THROUGH'}
    
    def invoke(self, context, event):
        props = context.scene.cg_assistant
        
        if not self.conversation_id:
            # Get from selected index
            if props.conversation_index < len(context.scene.cg_conversations):
                self.conversation_id = context.scene.cg_conversations[props.conversation_index].conversation_id
        
        if not self.conversation_id:
            self.report({'WARNING'}, "No conversation selected")
            return {'CANCELLED'}
        
        props.is_loading = True
        
        self._client = get_api_client(context)
        self._client.get_conversation_async(self.conversation_id)
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        wm.modal_handler_add(self)
        
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


class CG_OT_NewConversation(Operator):
    """Start a new conversation"""
    bl_idname = "cg_assistant.new_conversation"
    bl_label = "New Conversation"
    bl_description = "Start a new conversation"
    
    def execute(self, context):
        props = context.scene.cg_assistant
        
        # Clear current conversation
        props.current_conversation_id = ""
        context.scene.cg_chat_history.clear()
        context.scene.cg_blend_files.clear()
        props.message_input = ""
        props.current_response = ""
        
        return {'FINISHED'}


class CG_OT_DeleteConversation(Operator):
    """Delete the selected conversation"""
    bl_idname = "cg_assistant.delete_conversation"
    bl_label = "Delete Conversation"
    bl_description = "Delete the selected conversation"
    
    _timer = None
    _client = None
    _conversation_id = ""
    
    def modal(self, context, event):
        if event.type == 'TIMER':
            response = self._client.get_response()
            if response:
                status, result = response
                props = context.scene.cg_assistant
                
                if status == 'success' and result.success:
                    # Clear if current conversation was deleted
                    if props.current_conversation_id == self._conversation_id:
                        props.current_conversation_id = ""
                        context.scene.cg_chat_history.clear()
                    
                    # Refresh conversations list
                    bpy.ops.cg_assistant.refresh_conversations()
                else:
                    error_msg = result.error if hasattr(result, 'error') else str(result)
                    self.report({'ERROR'}, f"Failed to delete: {error_msg}")
                
                props.is_loading = False
                self.cancel(context)
                return {'FINISHED'}
        
        return {'PASS_THROUGH'}
    
    def invoke(self, context, event):
        props = context.scene.cg_assistant
        
        if props.conversation_index >= len(context.scene.cg_conversations):
            self.report({'WARNING'}, "No conversation selected")
            return {'CANCELLED'}
        
        self._conversation_id = context.scene.cg_conversations[props.conversation_index].conversation_id
        
        if not self._conversation_id:
            self.report({'WARNING'}, "Invalid conversation")
            return {'CANCELLED'}
        
        props.is_loading = True
        
        self._client = get_api_client(context)
        self._client.delete_conversation_async(self._conversation_id)
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        wm.modal_handler_add(self)
        
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


# ============================================================================
# Chat Operators
# ============================================================================

def selected_filters(scene):
    """Checked show and file type names, in the shape the chat API expects."""
    return {
        'shows': [item.name for item in scene.cg_filter_shows if item.selected],
        'file_types': [item.name for item in scene.cg_filter_file_types if item.selected],
    }


def _replace_filter_items(collection, options):
    """Rebuild a filter list from the server, keeping what the user had checked."""
    previously_selected = {item.name for item in collection if item.selected}
    collection.clear()
    for option in options:
        item = collection.add()
        item.name = option.get('name', '')
        item.file_count = option.get('file_count', 0)
        item.selected = item.name in previously_selected


class CG_OT_RefreshFilters(Operator):
    """Reload the shows and asset types the search can be limited to"""
    bl_idname = "cg_assistant.refresh_filters"
    bl_label = "Refresh Filters"
    bl_description = "Reload the list of shows and asset types from the server"
    
    _timer = None
    _queue = None
    
    def modal(self, context, event):
        if event.type == 'TIMER':
            try:
                result = self._queue.get_nowait()
            except queue.Empty:
                return {'PASS_THROUGH'}
            
            props = context.scene.cg_assistant
            if getattr(result, 'success', False):
                _replace_filter_items(context.scene.cg_filter_shows, result.data.get('shows', []))
                _replace_filter_items(context.scene.cg_filter_file_types, result.data.get('file_types', []))
                props.filters_status = ""
            else:
                props.filters_status = f"Could not load filters: {getattr(result, 'error', result)}"
            
            self.cancel(context)
            # Redraw the sidebar so the new checkboxes appear without a mouse move
            for area in context.screen.areas if context.screen else []:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
            return {'FINISHED'}
        
        return {'PASS_THROUGH'}
    
    def execute(self, context):
        return self.invoke(context, None)
    
    def invoke(self, context, event):
        props = context.scene.cg_assistant
        
        if not props.is_authenticated:
            self.report({'WARNING'}, "Please log in first")
            return {'CANCELLED'}
        
        props.filters_status = "Loading filters..."
        
        # Uses its own queue and thread instead of the shared async client: this runs
        # alongside the conversation refresh after login, and two requests sharing one
        # response queue would hand each operator the other's result.
        client = get_api_client(context).client
        self._queue = queue.Queue()
        result_queue = self._queue
        
        def fetch():
            try:
                result_queue.put(client.get_filters())
            except Exception as error:
                result_queue.put(str(error))
        
        threading.Thread(target=fetch, daemon=True).start()
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        wm.modal_handler_add(self)
        
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


class CG_OT_WarmUp(Operator):
    """Start the assistant's server and wake its database ahead of the first question"""
    bl_idname = "cg_assistant.warm_up"
    bl_label = "Warm Up Assistant"
    bl_description = "Start the assistant's server and wake its database so the first answer is faster"
    
    _timer = None
    _queue = None
    
    def modal(self, context, event):
        global _warmup_running
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        
        props = context.scene.cg_assistant
        finished = False
        changed = False
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            changed = True
            if kind == 'models':
                selected = props.chat_model
                set_model_catalog(payload)
                ids = {item['id'] for item in payload['models']}
                props.chat_model = selected if selected in ids else payload['default']
            elif kind == 'event':
                name, data = payload
                if name == 'status':
                    props.backend_status = warmup_status_text(data.get('stage', ''), data.get('message', ''))
            else:
                finished = True
                # Best effort: a failed warm-up only means the first answer is slower.
                if not getattr(payload, 'success', False):
                    props.backend_status = ""
        
        if changed:
            for area in context.screen.areas if context.screen else []:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
        if finished:
            _warmup_running = False
            self.cancel(context)
            return {'FINISHED'}
        return {'PASS_THROUGH'}
    
    def execute(self, context):
        return self.invoke(context, None)
    
    def invoke(self, context, event):
        global _warmup_running
        props = context.scene.cg_assistant
        
        if not props.is_authenticated or _warmup_running:
            return {'CANCELLED'}
        
        _warmup_running = True
        props.backend_status = "Starting the server"
        
        # Own queue and thread, like the filter refresh: this runs alongside other requests
        # after login and must not share the async client's single response queue.
        client = get_api_client(context).client
        self._queue = queue.Queue()
        result_queue = self._queue
        
        def warm():
            try:
                catalog = client.get_models()
                if catalog.success:
                    result_queue.put(('models', catalog.data))
                result = client.warmup_stream(
                    on_event=lambda name, data: result_queue.put(('event', (name, data))))
            except Exception as error:
                result = str(error)
            result_queue.put(('done', result))
        
        threading.Thread(target=warm, daemon=True).start()
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.2, window=context.window)
        wm.modal_handler_add(self)
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


class CG_OT_ClearFilters(Operator):
    """Untick every show and asset type so the search covers everything"""
    bl_idname = "cg_assistant.clear_filters"
    bl_label = "Clear Filters"
    bl_description = "Search all shows and asset types"
    
    def execute(self, context):
        for item in context.scene.cg_filter_shows:
            item.selected = False
        for item in context.scene.cg_filter_file_types:
            item.selected = False
        return {'FINISHED'}


class CG_OT_SendMessage(Operator):
    """Send a message to the assistant"""
    bl_idname = "cg_assistant.send_message"
    bl_label = "Send Message"
    bl_description = "Send your message to the assistant"
    
    _timer = None
    _client = None
    _response_queue = None
    _thread = None
    _accumulated_text = ""
    _events = None
    _progress = None
    # Request held back while the assistant warms up, and when to stop waiting for it.
    _pending_request = None
    _send_deadline = 0.0

    def _start_request(self):
        self._client.chat_stream_async(**self._pending_request)
        self._pending_request = None

    def _show_progress(self, context):
        """Apply events the request thread has queued; bpy data is only touched here."""
        changed = False
        while True:
            try:
                event, data = self._events.get_nowait()
            except queue.Empty:
                break
            self._progress.append({'event': event, 'data': data})
            if event == 'status':
                context.scene.cg_assistant.loading_stage = data.get('message', '')
            changed = True
        if not changed:
            return
        if len(context.scene.cg_chat_history) > 0:
            message = context.scene.cg_chat_history[-1]
            message.content = format_progress(self._progress)
            message.details = response_details(self._progress)
        for area in context.screen.areas if context.screen else []:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
    
    def modal(self, context, event):
        if event.type == 'TIMER':
            props = context.scene.cg_assistant
            
            if self._pending_request is not None:
                # Each backend instance serves one request at a time, so a question sent
                # during warm-up would start a second, cold one. Hold it and say why.
                if _warmup_running and time.monotonic() < self._send_deadline:
                    waiting = waiting_for_warmup_text(props.backend_status)
                    if len(context.scene.cg_chat_history) > 0 and context.scene.cg_chat_history[-1].content != waiting:
                        context.scene.cg_chat_history[-1].content = waiting
                        for area in context.screen.areas if context.screen else []:
                            if area.type == 'VIEW_3D':
                                area.tag_redraw()
                    return {'PASS_THROUGH'}
                if len(context.scene.cg_chat_history) > 0:
                    context.scene.cg_chat_history[-1].content = "Thinking..."
                props.loading_stage = ""
                self._start_request()
                return {'PASS_THROUGH'}
            
            self._show_progress(context)
            
            # Check for response
            response = self._client.get_response()
            if response:
                status, result = response
                
                if status == 'success' and result.success:
                    # Parse and process the response
                    events = result.data.get('events', [])

                    # The answer goes in the message; the pipeline steps go in its Details box
                    answer, blend_files, conv_id = format_chat_response(events)

                    if len(context.scene.cg_chat_history) > 0:
                        message = context.scene.cg_chat_history[-1]
                        message.content = answer or "The assistant returned no answer."
                        message.details = response_details(events)
                    
                    # Update conversation ID
                    if conv_id:
                        props.current_conversation_id = conv_id
                        # Refresh conversations to show new one
                        bpy.ops.cg_assistant.refresh_conversations()
                    
                    # Store blend files
                    context.scene.cg_blend_files.clear()
                    for bf in blend_files:
                        item = context.scene.cg_blend_files.add()
                        item.name = bf.get('name', '')
                        item.file_path = bf.get('file_path', '')
                        item.download_url = bf.get('download_url', '')
                        item.thumbnail_url = bf.get('thumbnail_url', '')
                else:
                    error_msg = result.error if hasattr(result, 'error') else str(result)
                    if len(context.scene.cg_chat_history) > 0:
                        message = context.scene.cg_chat_history[-1]
                        message.content = f"Error: {error_msg}"
                        message.details = response_details(self._progress)
                
                props.is_loading = False
                props.loading_stage = ""
                props.has_image_attached = False
                props.captured_image_path = ""
                self.cancel(context)
                return {'FINISHED'}
        
        return {'PASS_THROUGH'}
    
    def invoke(self, context, event):
        props = context.scene.cg_assistant
        
        if not props.message_input.strip() and not props.has_image_attached:
            self.report({'WARNING'}, "Please enter a message or attach an image")
            return {'CANCELLED'}
        
        if not props.is_authenticated:
            self.report({'WARNING'}, "Please log in first")
            return {'CANCELLED'}
        
        # Add user message to history
        user_msg = context.scene.cg_chat_history.add()
        user_msg.role = "user"
        user_msg.content = props.message_input or "Find similar images"
        
        # Add placeholder for assistant response
        assistant_msg = context.scene.cg_chat_history.add()
        assistant_msg.role = "assistant"
        assistant_msg.content = "Thinking..."
        # Show the new reply (and its progress) instead of whichever message was selected
        props.chat_history_index = len(context.scene.cg_chat_history) - 1

        props.is_loading = True
        props.loading_stage = ""
        
        # Prepare image if attached
        image_base64 = None
        if props.has_image_attached and props.captured_image_path:
            image_base64 = image_to_base64(props.captured_image_path)
        
        # Send request. Progress events arrive on the request thread and are applied to
        # the UI by the modal timer (bpy data must not be touched from other threads).
        self._events = queue.Queue()
        self._progress = []
        self._client = get_api_client(context)
        self._pending_request = dict(
            query=props.message_input or "Find similar images to the uploaded image",
            conversation_id=props.current_conversation_id if props.current_conversation_id else None,
            image_base64=image_base64,
            filters=selected_filters(context.scene),
            model=props.chat_model if props.chat_model != "DEFAULT" else None,
            on_event=lambda event, data: self._events.put((event, data))
        )
        if _warmup_running:
            # Sent by the modal timer once warm-up finishes; the chat says so meanwhile.
            self._send_deadline = time.monotonic() + WARMUP_WAIT_LIMIT_SECONDS
            assistant_msg.content = waiting_for_warmup_text(props.backend_status)
            props.loading_stage = "Waiting for the assistant to start"
        else:
            self._start_request()
        
        # Clear input
        props.message_input = ""
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        wm.modal_handler_add(self)
        
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


# ============================================================================
# Image Operators
# ============================================================================

class CG_OT_UploadImage(Operator):
    """Upload an image for visual search"""
    bl_idname = "cg_assistant.upload_image"
    bl_label = "Upload Image"
    bl_description = "Select an image file to attach to your query"
    
    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.png;*.jpg;*.jpeg;*.bmp;*.tiff", options={'HIDDEN'})
    
    def execute(self, context):
        props = context.scene.cg_assistant
        
        if os.path.exists(self.filepath):
            props.captured_image_path = self.filepath
            props.has_image_attached = True
            self.report({'INFO'}, f"Image attached: {os.path.basename(self.filepath)}")
        else:
            self.report({'ERROR'}, "File not found")
        
        return {'FINISHED'}
    
    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}


class CG_OT_CaptureViewport(Operator):
    """Capture the current viewport for visual search"""
    bl_idname = "cg_assistant.capture_viewport"
    bl_label = "Capture Viewport"
    bl_description = "Render the current viewport and attach to your query"
    
    def execute(self, context):
        props = context.scene.cg_assistant
        
        # Store original render settings
        scene = context.scene
        original_filepath = scene.render.filepath
        original_file_format = scene.render.image_settings.file_format
        original_res_x = scene.render.resolution_x
        original_res_y = scene.render.resolution_y
        original_res_percentage = scene.render.resolution_percentage
        
        try:
            # Set up for viewport render
            temp_path = get_temp_image_path("cg_viewport")
            scene.render.filepath = temp_path
            scene.render.image_settings.file_format = 'PNG'
            scene.render.resolution_x = 512
            scene.render.resolution_y = 512
            scene.render.resolution_percentage = 100
            
            # Render viewport
            bpy.ops.render.opengl(write_still=True)
            
            # Store path
            props.captured_image_path = temp_path + ".png"  # Blender adds extension
            props.has_image_attached = True
            
            self.report({'INFO'}, "Viewport captured")
            
        except Exception as e:
            self.report({'ERROR'}, f"Failed to capture viewport: {str(e)}")
            return {'CANCELLED'}
        
        finally:
            # Restore original settings
            scene.render.filepath = original_filepath
            scene.render.image_settings.file_format = original_file_format
            scene.render.resolution_x = original_res_x
            scene.render.resolution_y = original_res_y
            scene.render.resolution_percentage = original_res_percentage
        
        return {'FINISHED'}


class CG_OT_ClearImage(Operator):
    """Clear the attached image"""
    bl_idname = "cg_assistant.clear_image"
    bl_label = "Clear Image"
    bl_description = "Remove the attached image"
    
    def execute(self, context):
        props = context.scene.cg_assistant
        props.captured_image_path = ""
        props.has_image_attached = False
        return {'FINISHED'}


# ============================================================================
# Blend File Operators
# ============================================================================

class CG_OT_OpenBlendFile(Operator):
    """Download and open a .blend file"""
    bl_idname = "cg_assistant.open_blend_file"
    bl_label = "Open Blend File"
    bl_description = "Download and open this .blend file in Blender"
    
    file_url: StringProperty()
    file_name: StringProperty()
    
    _timer = None
    _thread = None
    _download_path = ""
    _download_complete = False
    _download_error = ""
    
    def modal(self, context, event):
        if event.type == 'TIMER':
            if self._download_complete:
                self.cancel(context)
                
                if self._download_error:
                    self.report({'ERROR'}, self._download_error)
                    return {'CANCELLED'}
                
                # Open the downloaded file
                try:
                    bpy.ops.wm.open_mainfile(filepath=self._download_path)
                    self.report({'INFO'}, f"Opened: {self.file_name}")
                except Exception as e:
                    self.report({'ERROR'}, f"Failed to open file: {str(e)}")
                
                return {'FINISHED'}
        
        return {'PASS_THROUGH'}
    
    def invoke(self, context, event):
        # Check for unsaved changes
        if bpy.data.is_dirty:
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)
    
    def execute(self, context):
        if not self.file_url:
            self.report({'ERROR'}, "No download URL available")
            return {'CANCELLED'}
        
        # Set up download path
        temp_dir = tempfile.gettempdir()
        self._download_path = os.path.join(temp_dir, self.file_name)
        
        # Start download in background thread
        def download():
            try:
                urllib.request.urlretrieve(self.file_url, self._download_path)
                self._download_complete = True
            except Exception as e:
                self._download_error = str(e)
                self._download_complete = True
        
        self._thread = threading.Thread(target=download, daemon=True)
        self._thread.start()
        
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        wm.modal_handler_add(self)
        
        self.report({'INFO'}, f"Downloading {self.file_name}...")
        
        return {'RUNNING_MODAL'}
    
    def cancel(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


class CG_OT_OpenInBrowser(Operator):
    """Open a URL in the web browser"""
    bl_idname = "cg_assistant.open_in_browser"
    bl_label = "Open in Browser"
    bl_description = "Open this URL in your web browser"
    
    url: StringProperty()
    
    def execute(self, context):
        if self.url:
            webbrowser.open(self.url)
        return {'FINISHED'}


class CG_OT_CopyFilePath(Operator):
    """Copy file path to clipboard"""
    bl_idname = "cg_assistant.copy_file_path"
    bl_label = "Copy Path"
    bl_description = "Copy the file path to clipboard"
    
    path: StringProperty()
    
    def execute(self, context):
        if self.path:
            context.window_manager.clipboard = self.path
            self.report({'INFO'}, "Path copied to clipboard")
        return {'FINISHED'}


# ============================================================================
# UI State Operators
# ============================================================================

class CG_OT_ToggleLoginPanel(Operator):
    """Toggle the login panel visibility"""
    bl_idname = "cg_assistant.toggle_login_panel"
    bl_label = "Toggle Login"
    bl_description = "Show or hide the login form"
    
    def execute(self, context):
        props = context.scene.cg_assistant
        props.show_login_panel = not props.show_login_panel
        return {'FINISHED'}


# ============================================================================
# Registration
# ============================================================================

classes = [
    CG_OT_Login,
    CG_OT_DemoLogin,
    CG_OT_Logout,
    CG_OT_RefreshConversations,
    CG_OT_LoadConversation,
    CG_OT_NewConversation,
    CG_OT_DeleteConversation,
    CG_OT_RefreshFilters,
    CG_OT_WarmUp,
    CG_OT_ClearFilters,
    CG_OT_SendMessage,
    CG_OT_UploadImage,
    CG_OT_CaptureViewport,
    CG_OT_ClearImage,
    CG_OT_OpenBlendFile,
    CG_OT_OpenInBrowser,
    CG_OT_CopyFilePath,
    CG_OT_ToggleLoginPanel,
]


def register():
    """Register operator classes."""
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    """Unregister operator classes."""
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
