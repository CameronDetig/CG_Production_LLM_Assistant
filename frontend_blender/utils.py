"""
Utility functions for CG Production Assistant addon.
Includes SSE parsing, image handling, and helper functions.
"""

import json
import base64
import os
import re
import tempfile
from typing import Generator, Tuple, List, Dict, Any, Optional


def parse_sse_line(line: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """
    Parse a single SSE line.
    
    Args:
        line: Raw SSE line
        
    Returns:
        Tuple of (event_type, data_dict) or (None, None) if not a data line
    """
    line = line.strip()
    if not line:
        return None, None
    
    if line.startswith('event:'):
        return line.split(':', 1)[1].strip(), None
    elif line.startswith('data:'):
        try:
            data = json.loads(line.split(':', 1)[1].strip())
            return None, data
        except json.JSONDecodeError:
            return None, None
    
    return None, None


def process_sse_events(lines: List[str]) -> Generator[Dict[str, Any], None, None]:
    """
    Process SSE event lines and yield parsed events.
    
    Args:
        lines: List of SSE lines
        
    Yields:
        Dict with 'event' and 'data' keys
    """
    current_event = None
    
    for line in lines:
        line = line.strip()
        if not line:
            continue
        
        if line.startswith('event:'):
            current_event = line.split(':', 1)[1].strip()
        elif line.startswith('data:'):
            try:
                data = json.loads(line.split(':', 1)[1].strip())
                yield {
                    'event': current_event,
                    'data': data
                }
            except json.JSONDecodeError:
                continue


def response_answer(events: List[Dict[str, Any]]) -> str:
    """The assistant's answer: the streamed `answer_chunk` text, without the pipeline steps."""
    return ''.join(
        event.get('data', {}).get('text', '')
        for event in events if event.get('event') == 'answer_chunk'
    ).strip()


def response_details(events: List[Dict[str, Any]]) -> str:
    """
    How the answer was produced (rewritten question, filters, SQL, retries, result count),
    one step per paragraph. Shown in the collapsible Details box, not in the answer.
    """
    steps = []
    for event in events:
        event_type = event.get('event')
        data = event.get('data', {})
        if event_type == 'enhanced_query':
            steps.append(f"Rewritten question: {data.get('query', '')}")
        elif event_type == 'filters':
            parts = []
            if data.get('shows'):
                parts.append("shows: " + ", ".join(data['shows']))
            if data.get('file_types'):
                parts.append("types: " + ", ".join(data['file_types']))
            if parts:
                steps.append(f"Searching only {'; '.join(parts)}")
        elif event_type == 'sql_query':
            attempt = data.get('attempt', 1)
            label = f"SQL query (attempt {attempt})" if attempt > 1 else "SQL query"
            steps.append(f"{label}:\n{data.get('query', '')}")
        elif event_type == 'retry_feedback':
            steps.append(f"Retrying: {data.get('feedback', '')}")
        elif event_type == 'query_results':
            steps.append(f"Found {data.get('count', 0)} results")
    return '\n\n'.join(steps)


def format_progress(events: List[Dict[str, Any]]) -> str:
    """
    Text for an in-progress assistant message: the answer streamed so far or, until it
    starts arriving, the current stage from the latest `status` event.
    """
    answer = response_answer(events)
    if answer:
        return answer
    stage = None
    for event in events:
        if event.get('event') == 'status':
            stage = event.get('data', {}).get('message')
    return f"{stage}..." if stage else "Thinking..."


def warmup_status_text(stage: str, message: str) -> str:
    """Status-line text for one `status` event from the warm-up stream."""
    if stage == 'ready':
        return "Ready"
    return message or "Warming up"


def waiting_for_warmup_text(status: str) -> str:
    """What the chat shows for a question sent while the assistant is still starting up."""
    doing = status or "Starting the server"
    return (
        f"The assistant is still starting up ({doing[0].lower()}{doing[1:]}). "
        "Your question will be sent as soon as it is ready."
    )


def format_chat_response(events: List[Dict[str, Any]]) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
    """
    Format SSE events into a chat response.
    
    Args:
        events: List of parsed SSE events
        
    Returns:
        Tuple of (answer_text, blend_files, conversation_id); see response_details for
        the pipeline steps
    """
    blend_files = []
    conversation_id = None

    for event in events:
        event_type = event.get('event')
        data = event.get('data', {})

        if event_type == 'query_results':
            results = data.get('results', [])
            # Extract blend files from results
            for result in results:
                if result.get('file_type') == 'blend' or (
                    result.get('file_name', '').endswith('.blend')
                ):
                    blend_files.append({
                        'name': result.get('file_name', 'unknown.blend'),
                        'file_path': result.get('file_path', ''),
                        'download_url': result.get('download_url', ''),
                        'thumbnail_url': result.get('thumbnail_url', ''),
                    })

        elif event_type == 'done':
            conversation_id = data.get('conversation_id')

    return response_answer(events), blend_files, conversation_id


def image_to_base64(image_path: str, max_size: int = 512) -> Optional[str]:
    """
    Load an image, resize it, and convert to base64.
    
    Args:
        image_path: Path to the image file
        max_size: Maximum dimension (width or height)
        
    Returns:
        Base64-encoded JPEG string, or None on error
    """
    try:
        # Try to use PIL if available (bundled with Blender)
        try:
            from PIL import Image
            from io import BytesIO
            
            img = Image.open(image_path)
            
            # Resize while maintaining aspect ratio
            img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
            
            # Convert to RGB if necessary (e.g., RGBA, P mode)
            if img.mode != 'RGB':
                img = img.convert('RGB')
            
            # Save to buffer
            buffer = BytesIO()
            img.save(buffer, format='JPEG', quality=85)
            image_bytes = buffer.getvalue()
            
            return base64.b64encode(image_bytes).decode('utf-8')
            
        except ImportError:
            # Fallback: read raw file and encode (no resize)
            with open(image_path, 'rb') as f:
                return base64.b64encode(f.read()).decode('utf-8')
    
    except Exception as e:
        print(f"Error converting image to base64: {e}")
        return None


def get_temp_image_path(prefix: str = "cg_assistant") -> str:
    """
    Get a temporary file path for saving images.
    
    Args:
        prefix: Prefix for the temp file
        
    Returns:
        Path to temp file
    """
    temp_dir = tempfile.gettempdir()
    return os.path.join(temp_dir, f"{prefix}_capture.png")


def format_filter_name(name: str) -> str:
    """Turn a database value such as 'cosmos_laundromat' into 'Cosmos Laundromat'."""
    return name.replace('_', ' ').title()


def truncate_text(text: str, max_length: int = 100) -> str:
    """
    Truncate text to a maximum length with ellipsis.
    
    Args:
        text: Text to truncate
        max_length: Maximum length
        
    Returns:
        Truncated text
    """
    if len(text) <= max_length:
        return text
    return text[:max_length - 3] + "..."


LEGACY_ANSWER_MARKER = "--- Answer ---"

# Average width of a sidebar label character in pixels at UI scale 1, rounded up so
# wrapped lines fit rather than get clipped.
_LABEL_CHAR_PIXELS = 6.5
_INLINE_MARKUP = [
    (re.compile(r'\*\*(.+?)\*\*'), r'\1'),
    (re.compile(r'__(.+?)__'), r'\1'),
    (re.compile(r'`([^`]*)`'), r'\1'),
    (re.compile(r'\[([^\]]+)\]\(([^)]+)\)'), r'\1 (\2)'),
]
_BULLET = re.compile(r'^(\s*)([-*+]|\d+[.)])\s+(.*)$')
_TABLE_SEPARATOR = re.compile(r'^\|?[\s:|-]+\|?$')


def label_chars(region_width: float, ui_scale: float = 1.0) -> int:
    """How many characters fit on one label in a sidebar region this many pixels wide."""
    usable = region_width - 50 * ui_scale  # panel margins, box padding and scrollbar
    return max(20, int(usable / (_LABEL_CHAR_PIXELS * ui_scale)))


def display_answer(content: str) -> str:
    """
    The answer part of a stored assistant message. Messages saved by older versions of the
    add-on kept the pipeline steps in front of a '--- Answer ---' line; drop those.
    """
    if LEGACY_ANSWER_MARKER in content:
        return content.rsplit(LEGACY_ANSWER_MARKER, 1)[1].strip()
    return content


def strip_inline_markdown(text: str) -> str:
    """Remove bold, code and link markup that Blender labels would show literally."""
    for pattern, replacement in _INLINE_MARKUP:
        text = pattern.sub(replacement, text)
    return text


def preview_text(content: str) -> str:
    """One-line plain-text summary of a message for the chat history list."""
    text = strip_inline_markdown(display_answer(content))
    text = re.sub(r'^\s*#+\s*', '', text, flags=re.MULTILINE)
    return ' '.join(text.split())


def _table_cells(line: str) -> List[str]:
    return [strip_inline_markdown(cell.strip()) for cell in line.strip().strip('|').split('|')]


def answer_lines(text: str, width: int) -> List[Dict[str, Any]]:
    """
    Lay out markdown-ish answer text as label lines for a Blender panel.

    Keeps the line structure (paragraphs, bullets, headings, tables, code) instead of
    collapsing it, removes markup labels would show literally, and wraps to `width`
    characters. Each item is {'kind': 'text' | 'heading' | 'blank', 'text': str,
    'indent': int}, or {'kind': 'table', 'rows': [[cell, ...], ...]} for a table that
    fits in `width`; wider tables become one wrapped text line per row.
    """
    items: List[Dict[str, Any]] = []

    def add_text(line: str, indent: int = 0, kind: str = 'text', first_prefix: str = ''):
        wrapped = wrap_text(first_prefix + line, max(10, width - 3 * indent))
        for i, part in enumerate(wrapped):
            # Continuation lines of a bullet line up under its text, not its marker.
            extra = 1 if first_prefix and i > 0 else 0
            items.append({'kind': kind, 'text': part, 'indent': indent + extra})

    def add_blank():
        if items and items[-1]['kind'] != 'blank':
            items.append({'kind': 'blank', 'text': '', 'indent': 0})

    lines = text.replace('\r\n', '\n').split('\n')
    i = 0
    in_code = False
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()

        if stripped.startswith('```'):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            for start in range(0, max(len(raw), 1), width):
                items.append({'kind': 'text', 'text': raw[start:start + width], 'indent': 1})
            i += 1
            continue

        if not stripped:
            add_blank()
            i += 1
            continue

        if stripped.startswith('|'):
            rows = []
            while i < len(lines) and lines[i].strip().startswith('|'):
                if not _TABLE_SEPARATOR.match(lines[i].strip()):
                    rows.append(_table_cells(lines[i]))
                i += 1
            columns = max(len(row) for row in rows) if rows else 0
            rows = [row + [''] * (columns - len(row)) for row in rows]
            widths = [max(len(row[c]) for row in rows) for c in range(columns)]
            if rows and sum(widths) + 3 * columns <= width:
                items.append({'kind': 'table', 'rows': rows})
            else:
                for row in rows:
                    add_text(' · '.join(cell for cell in row if cell))
            continue

        heading = re.match(r'^#{1,6}\s+(.*)$', stripped)
        if heading:
            add_blank()
            add_text(strip_inline_markdown(heading.group(1)), kind='heading')
            i += 1
            continue

        bullet = _BULLET.match(raw)
        if bullet and not re.match(r'^[-*_\s]{3,}$', stripped):
            indent = len(bullet.group(1).expandtabs(4)) // 2
            marker = bullet.group(2)
            prefix = '• ' if marker in '-*+' else f"{marker} "
            add_text(strip_inline_markdown(bullet.group(3)), indent=indent, first_prefix=prefix)
            i += 1
            continue

        if re.match(r'^[-*_]{3,}$', stripped):  # horizontal rule
            add_blank()
            i += 1
            continue

        add_text(strip_inline_markdown(stripped))
        i += 1

    while items and items[-1]['kind'] == 'blank':
        items.pop()
    return items or [{'kind': 'text', 'text': '', 'indent': 0}]


def wrap_text(text: str, width: int = 50) -> List[str]:
    """
    Wrap one line of text to a specified width (newlines are treated as spaces).

    Args:
        text: Text to wrap
        width: Maximum line width

    Returns:
        List of wrapped lines
    """
    words = text.split()
    lines = []
    current_line = []
    current_length = 0
    
    for word in words:
        if current_length + len(word) + 1 <= width:
            current_line.append(word)
            current_length += len(word) + 1
        else:
            if current_line:
                lines.append(' '.join(current_line))
            current_line = [word]
            current_length = len(word)
    
    if current_line:
        lines.append(' '.join(current_line))
    
    return lines if lines else ['']


def format_file_size(size_bytes: int) -> str:
    """
    Format file size in human-readable format.
    
    Args:
        size_bytes: Size in bytes
        
    Returns:
        Formatted size string
    """
    for unit in ['B', 'KB', 'MB', 'GB']:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} TB"
