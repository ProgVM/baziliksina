# utils/utils.py
import json
import logging
import re
import mimetypes
import zipfile
from datetime import datetime, date
from pathlib import Path
from typing import Union, Optional

logger = logging.getLogger("Utils")

GEMINI_SUPPORTED_MIME_TYPES = {
    # Images
    "image/png", "image/jpeg", "image/jpg", "image/webp", "image/heic", "image/heif",
    # Audio
    "audio/wav", "audio/mp3", "audio/mpeg", "audio/aiff", "audio/aac", "audio/ogg",
    "audio/flac", "audio/m4a", "audio/x-m4a", "audio/mp4", "audio/amr",
    # Video
    "video/mp4", "video/mpeg", "video/quicktime", "video/mov", "video/x-msvideo",
    "video/avi", "video/x-flv", "video/webm", "video/x-ms-wmv", "video/wmv", "video/3gpp",
    # Documents, Code & Archives
    "application/pdf", "application/zip", "application/x-zip-compressed", "application/x-zip",
    "text/plain", "text/html", "text/css", "text/javascript",
    "text/x-python", "application/x-python-code", "text/markdown", "text/csv",
    "text/rtf", "text/xml", "text/tsv", "application/json", "text/x-c", "text/x-java"
}


def get_file_content_hash(file_path: Union[str, Path]) -> str:
    """Computes a SHA-256 hash based on the raw content of the file for precise deduplication."""
    p = Path(file_path)
    if not p.exists() or not p.is_file():
        import hashlib
        return hashlib.sha256(str(file_path).encode('utf-8')).hexdigest()
    import hashlib
    hasher = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    except Exception:
        return hashlib.sha256(str(file_path).encode('utf-8')).hexdigest()


def is_gemini_supported_mime(mime_type: str) -> bool:
    """Checks whether the given MIME type is supported by Google Gemini for multimodal ingestion."""
    if not mime_type:
        return False
    norm = str(mime_type).lower().strip()
    if norm in ["application/octet-stream", "media", "binary", "none", "null"]:
        return False
    if norm in GEMINI_SUPPORTED_MIME_TYPES:
        return True
    if norm.startswith("text/"):
        return True
    if norm.startswith("image/") and norm not in ["image/vnd.dwg", "image/x-xcf"]:
        return norm in GEMINI_SUPPORTED_MIME_TYPES
    if norm.startswith("audio/"):
        return norm in GEMINI_SUPPORTED_MIME_TYPES
    if norm.startswith("video/"):
        return norm in GEMINI_SUPPORTED_MIME_TYPES
    return False


def detect_mime_type(file_path: Union[str, Path], fallback_mime: str = None) -> str:
    """
    Robustly detects the MIME type of a file by examining extension,
    ZIP validity, and file binary headers (magic bytes).
    """
    if not file_path:
        return fallback_mime or "application/octet-stream"

    p_str = str(file_path)

    # 1. Check by extension
    ext_mapping = {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif", ".heic": "image/heic",
        ".heif": "image/heif", ".mp4": "video/mp4", ".webm": "video/webm",
        ".mov": "video/quicktime", ".avi": "video/x-msvideo", ".mkv": "video/mp4",
        ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav",
        ".m4a": "audio/x-m4a", ".flac": "audio/flac", ".aac": "audio/aac",
        ".pdf": "application/pdf", ".zip": "application/zip",
        ".txt": "text/plain", ".json": "application/json",
        ".csv": "text/csv", ".tsv": "text/tsv", ".md": "text/markdown",
        ".py": "text/x-python", ".html": "text/html", ".css": "text/css",
        ".js": "text/javascript", ".xml": "text/xml"
    }

    ext = Path(p_str).suffix.lower()
    if ext in ext_mapping:
        return ext_mapping[ext]

    # 2. Check if file is on disk and inspect magic bytes / zip validity
    p = Path(p_str)
    if p.exists() and p.is_file():
        try:
            if zipfile.is_zipfile(p):
                return "application/zip"
        except Exception:
            pass

        try:
            with open(p, "rb") as f:
                header = f.read(512)
            if header:
                if header.startswith(b"\xff\xd8\xff"):
                    return "image/jpeg"
                if header.startswith(b"\x89PNG\r\n\x1a\n"):
                    return "image/png"
                if header.startswith(b"GIF87a") or header.startswith(b"GIF89a"):
                    return "image/gif"
                if header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"WEBP":
                    return "image/webp"
                if header.startswith(b"%PDF-"):
                    return "application/pdf"
                if header.startswith(b"PK\x03\x04") or header.startswith(b"PK\x05\x06") or header.startswith(b"PK\x07\x08"):
                    return "application/zip"
                if header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xff and (header[1] & 0xe0) == 0xe0):
                    return "audio/mpeg"
                if header.startswith(b"OggS"):
                    return "audio/ogg"
                if header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"WAVE":
                    return "audio/wav"
                if header.startswith(b"fLaC"):
                    return "audio/flac"
                if header.startswith(b"\x1aE\xdf\xa3"):
                    return "video/webm"
                if len(header) >= 8 and header[4:8] == b"ftyp":
                    return "video/mp4"

                # Check for readable text/json
                try:
                    text_sample = header.decode("utf-8")
                    if chr(0) not in text_sample:
                        st = text_sample.strip()
                        if st.startswith("{") or st.startswith("["):
                            return "application/json"
                        return "text/plain"
                except Exception:
                    pass
        except Exception:
            pass

    guessed, _ = mimetypes.guess_type(p_str)
    if guessed and guessed != "application/octet-stream":
        return guessed

    if fallback_mime and fallback_mime not in ["application/octet-stream", "media"]:
        return fallback_mime

    return fallback_mime or "application/octet-stream"


def split_message_chunks(text: str, max_length: int = 4000) -> list:
    """
    Splits a long message text into safe chunks under max_length characters,
    preserving paragraph and line boundaries.
    """
    if not text or len(text) <= max_length:
        return [text] if text else []

    chunks = []
    lines = text.split("\n")
    current_chunk = []
    current_length = 0

    for line in lines:
        line_len = len(line) + 1
        if line_len > max_length:
            words = line.split(" ")
            for word in words:
                word_len = len(word) + 1
                if current_length + word_len > max_length:
                    if current_chunk:
                        chunks.append("\n".join(current_chunk))
                        current_chunk = []
                        current_length = 0
                    while len(word) > max_length:
                        chunks.append(word[:max_length])
                        word = word[max_length:]
                    if word:
                        current_chunk.append(word)
                        current_length = len(word)
                else:
                    if current_chunk and current_chunk[-1]:
                        current_chunk[-1] += " " + word
                    else:
                        current_chunk.append(word)
                    current_length += word_len
        else:
            if current_length + line_len > max_length:
                chunks.append("\n".join(current_chunk))
                current_chunk = [line]
                current_length = line_len
            else:
                current_chunk.append(line)
                current_length += line_len

    if current_chunk:
        chunks.append("\n".join(current_chunk))

    return [c for c in chunks if c.strip()]


async def send_message_safe(client, chat_entity, text: str, parse_mode="html", reply_to=None, **kwargs) -> list:
    """
    Safely sends a message of arbitrary length by automatically splitting
    it into chunks under 4000 characters to prevent Telegram MessageTooLongError.
    """
    chunks = split_message_chunks(text, max_length=4000)
    sent_messages = []
    current_reply = reply_to

    for chunk in chunks:
        res = await client.send_message(chat_entity, chunk, parse_mode=parse_mode, reply_to=current_reply, **kwargs)
        sent_messages.append(res)
        if hasattr(res, "id"):
            current_reply = res.id

    return sent_messages


def matches_filter(val: str, whitelist: list, blacklist: list, default_allow: bool = True) -> bool:
    """
    Universal checker for whitelists and blacklists supporting wildcards/keywords.
    Keywords: 'all', 'any', '*', 'none', 'nothing', 'empty', 'null'.
    """
    val_str = str(val).strip()
    if not val_str:
        return default_allow

    if isinstance(whitelist, str):
        whitelist = [p.strip() for p in whitelist.split(",") if p.strip()]
    if isinstance(blacklist, str):
        blacklist = [p.strip() for p in blacklist.split(",") if p.strip()]

    w_list = [str(w).strip().lower() for w in whitelist if str(w).strip()] if whitelist else []
    b_list = [str(b).strip().lower() for b in blacklist if str(b).strip()] if blacklist else []

    if not w_list and not b_list:
        return True

    if b_list:
        if any(b in ["all", "any", "*"] for b in b_list):
            return False
            
        b_active = [b for b in b_list if b not in ["none", "nothing", "empty", "null"]]
        if b_active:
            for pattern in b_active:
                try:
                    pattern_regex = r"\b" + re.escape(pattern) + r"\b"
                    if re.search(pattern_regex, val_str, re.IGNORECASE):
                        return False
                except Exception:
                    if pattern in val_str.lower():
                        return False

    if w_list:
        if any(w in ["all", "any", "*"] for w in w_list):
            return True
            
        if all(w in ["none", "nothing", "empty", "null"] for w in w_list):
            return False
            
        w_active = [w for w in w_list if w not in ["none", "nothing", "empty", "null"]]
        if w_active:
            matched = False
            for pattern in w_active:
                try:
                    pattern_regex = r"\b" + re.escape(pattern) + r"\b"
                    if re.search(pattern_regex, val_str, re.IGNORECASE):
                        matched = True
                        break
                except Exception:
                    if pattern in val_str.lower():
                        matched = True
                        break
            if not matched:
                return False

    return True


class TelegramJSONEncoder(json.JSONEncoder):
    """A custom JSON encoder that converts any Telegram data types into a serializable format."""
    def default(self, obj):
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        if isinstance(obj, bytes):
            return obj.hex()
        if isinstance(obj, set):
            return list(obj)
        if isinstance(obj, Path):
            return str(obj.resolve())
        if hasattr(obj, "to_dict"):
            try:
                return obj.to_dict()
            except Exception:
                pass
        if hasattr(obj, "__dict__"):
            return {k: v for k, v in obj.__dict__.items() if not k.startswith("_")}
        return super().default(obj)


def safe_serialize(obj) -> str:
    """Safely serializes complex objects and dictionaries into a JSON string."""
    try:
        return json.dumps(obj, cls=TelegramJSONEncoder, ensure_ascii=False)
    except Exception as e:
        logger.error(f"JSON serialization error: {str(e)}")
        return "{}"


def safe_deserialize(json_str: str) -> dict:
    """Safely decodes a JSON string into a dictionary."""
    if not json_str:
        return {}
    try:
        return json.loads(json_str)
    except Exception:
        return {}


def sanitize_filename(name: str) -> str:
    """Sanitizes a string for use as a safe filename on disk."""
    cleaned = re.sub(r'[\\/*?:"<>|]', "", name)
    return cleaned.replace(" ", "_")[:100]


async def wait_for_google_file_active(gemini_client, file_name: str, timeout_seconds: int = None) -> bool:
    """
    Periodically queries the Google Files API to wait until the specified file 
    transitions from 'PROCESSING' to 'ACTIVE' status. Returns True if successful.
    """
    import asyncio
    from config import GOOGLE_UPLOAD_TIMEOUT
    
    if timeout_seconds is None:
        timeout_seconds = int(GOOGLE_UPLOAD_TIMEOUT) if GOOGLE_UPLOAD_TIMEOUT else 30
        
    log = logging.getLogger("Utils")
    attempts = 0
    try:
        file_info = await gemini_client.aio.files.get(name=file_name)
        while file_info.state.name == "PROCESSING" and attempts < timeout_seconds:
            log.info(f"File '{file_info.display_name}' is still processing in Google cloud. Waiting... ({attempts+1}/{timeout_seconds})")
            await asyncio.sleep(1.0)
            file_info = await gemini_client.aio.files.get(name=file_name)
            attempts += 1
        if file_info.state.name == "ACTIVE":
            return True
        log.warning(f"Google file processing finished with state: {file_info.state.name}")
    except Exception as e:
        log.error(f"Error while waiting for Google file state: {str(e)}")
    return False


def markdown_to_telegram_html(text: str) -> str:
    """
    Comprehensive converter that translates arbitrary Markdown, MarkdownV2, and Rich Text
    formatting syntax into standard Telegram-compatible HTML tags.
    """
    if not text:
        return text

    # 0. Protect existing HTML tags from being altered by markdown regexes
    placeholders = {}
    def _save_block(m):
        key = f"\x00HTMLTAG{len(placeholders)}\x00"
        placeholders[key] = m.group(0)
        return key

    text = re.sub(r'<(pre|code|blockquote|tg-spoiler|tg-emoji|emoji|a|details|summary)\b[^>]*>.*?</\1>', _save_block, text, flags=re.DOTALL | re.IGNORECASE)

    # 1. Code blocks with optional language specifier: ```python\ncode```
    def _repl_code_block(m):
        lang = m.group(1).strip() if m.group(1) else ""
        code = m.group(2)
        if lang:
            return f'<pre><code class="language-{lang}">{code}</code></pre>'
        return f'<pre>{code}</pre>'

    text = re.sub(r'```([a-zA-Z0-9_+-]*)\n?(.*?)```', _repl_code_block, text, flags=re.DOTALL)

    # 2. Inline code: `code`
    text = re.sub(r'`([^`\n]+)`', r'<code>\1</code>', text)

    # 3. Spoilers: ||text||
    text = re.sub(r'\|\|(.*?)\|\|', r'<tg-spoiler>\1</tg-spoiler>', text, flags=re.DOTALL)

    # 4. Expandable / Collapsible blockquotes: **> text OR ||> text
    def _repl_expandable_blockquote(m):
        content = m.group(1).strip()
        return f'<blockquote expandable>{content}</blockquote>'

    text = re.sub(r'(?:^\*\*>\s*|^\|>\s*)([^\n]+(?:\n[^\n]+)*)', _repl_expandable_blockquote, text, flags=re.MULTILINE)

    # 5. Standard blockquotes: > text
    def _repl_blockquote(m):
        content = m.group(1).strip()
        return f'<blockquote>{content}</blockquote>'

    text = re.sub(r'(?:^>\s*)([^\n]+(?:\n[^\n]+)*)', _repl_blockquote, text, flags=re.MULTILINE)

    # 6. Markdown links: [text](url)
    text = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'<a href="\2">\1</a>', text)

    # 7. Custom emoji tags: ![emoji](tg://emoji?id=123) or <emoji id="123">
    text = re.sub(r'!\[([^\]]*)\]\(tg://emoji\?id=(\d+)\)', r'<tg-emoji emoji-id="\2">\1</tg-emoji>', text)
    text = re.sub(r'<emoji\s+id=["\']?(\d+)["\']?\s*>(.*?)</emoji>', r'<tg-emoji emoji-id="\1">\2</tg-emoji>', text)

    # 8. Bold text: **text**
    text = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', text, flags=re.DOTALL)

    # 9. Italic text: __text__ or *text* (word-boundary safe to avoid eating math multiplication '*' or underscores)
    text = re.sub(r'(?<!\w)__([^\s_](?:.*?[^\s_])?)__(?!\w)', r'<i>\1</i>', text, flags=re.DOTALL)
    text = re.sub(r'(?<![\w*])\*([^\s*](?:.*?[^\s*])?)\*(?![\w*])', r'<i>\1</i>', text)
    text = re.sub(r'(?<!\w)_([^\s_](?:.*?[^\s_])?)_(?!\w)', r'<i>\1</i>', text)

    # 10. Strikethrough: ~~text~~
    text = re.sub(r'~~(.*?)~~', r'<s>\1</s>', text, flags=re.DOTALL)

    # Restore protected HTML tags
    for k, v in placeholders.items():
        text = text.replace(k, v)

    return text


def safe_telegram_html(text: str) -> str:
    """
    Safely converts Markdown syntax to Telegram HTML tags and sanitizes HTML entities,
    preserving all rich text elements supported by Telegram (bold, italic, underline,
    strikethrough, spoiler, tg-emoji, emoji, code, pre, blockquote, details, sub, sup, mark).
    Supports hyphenated tags (tg-emoji, tg-spoiler) and avoids double-escaping valid HTML entities.
    """
    if not text:
        return text

    # First convert Markdown to valid Telegram HTML tags
    text = markdown_to_telegram_html(text)

    # Supported Telegram HTML tags catalog
    allowed_tags = {
        'b', 'strong', 'i', 'em', 'u', 'ins', 's', 'strike', 'del', 
        'span', 'tg-spoiler', 'a', 'tg-emoji', 'emoji', 'code', 'pre', 'blockquote',
        'details', 'summary', 'sub', 'sup', 'mark', 'time', 'aside', 'cite'
    }
    
    # Tag regex supporting hyphens in tag names (e.g. tg-emoji, tg-spoiler)
    tag_pattern = re.compile(r'<(/?)(\b[a-zA-Z0-9_-]+)([^>]*)>')
    
    def escape_text_chunk(s: str) -> str:
        # Escape & only if not already a valid HTML entity
        s = re.sub(r'&(?!(?:[a-zA-Z]+|#\d+|#x[0-9a-fA-F]+);)', '&amp;', s)
        s = s.replace('<', '&lt;').replace('>', '&gt;')
        return s

    parts = []
    last_idx = 0
    
    for match in tag_pattern.finditer(text):
        start, end = match.span()
        before_text = text[last_idx:start]
        parts.append(escape_text_chunk(before_text))
        
        tag_name = match.group(2).lower()
        
        if tag_name in allowed_tags:
            parts.append(match.group(0))
        else:
            parts.append(escape_text_chunk(match.group(0)))
            
        last_idx = end
        
    after_text = text[last_idx:]
    parts.append(escape_text_chunk(after_text))
    
    return ''.join(parts)


def matches_advanced_filter(message_or_event, me, whitelist: list, blacklist: list, is_trigger_fired: bool = False, default_allow: bool = True) -> bool:
    """
    An advanced, unified filter evaluation engine that processes structured prefix rules
    (peer:, type:, trigger:, user:, chat:, text:, caption:) and standard text regex matches.
    """
    from parser import get_media_type_description
    from telethon.tl import types as tl_types

    msg = message_or_event.message if hasattr(message_or_event, "message") else message_or_event
    if not msg:
        return default_allow

    if msg.sender_id == me.id and not whitelist and not blacklist:
        return default_allow

    # 1. Resolve text and caption states
    text_content = msg.message or ""
    is_caption = msg.media is not None
    
    # 2. Extract message type
    m_type = (get_media_type_description(msg) or "text").lower()
    if "voice" in m_type:
        m_type_norm = "voice"
    elif "video note" in m_type:
        m_type_norm = "video"
    elif "file" in m_type or "document" in m_type:
        m_type_norm = "document"
    elif "todo" in m_type or "list" in m_type:
        m_type_norm = "list"
    else:
        m_type_norm = m_type

    # 3. Standardize peer type
    is_private = getattr(message_or_event, 'is_private', False) or (msg.is_private if hasattr(msg, 'is_private') else isinstance(msg.peer_id, tl_types.PeerUser))
    is_group = getattr(message_or_event, 'is_group', False) or (msg.is_group if hasattr(msg, 'is_group') else isinstance(msg.peer_id, tl_types.PeerChat))
    is_channel = getattr(message_or_event, 'is_channel', False) or (msg.is_channel if hasattr(msg, 'is_channel') else isinstance(msg.peer_id, tl_types.PeerChannel))
    
    peer_type = "private" if is_private else ("group" if is_group else "channel")

    # 4. Resolve sender and chat IDs/usernames
    sender_id = str(msg.sender_id) if msg.sender_id else ""
    chat_id = str(msg.chat_id) if msg.chat_id else ""
    
    sender_username = ""
    chat_username = ""
    if hasattr(msg, "sender") and msg.sender and getattr(msg.sender, "username", None):
        sender_username = f"@{msg.sender.username.lower()}"
    if hasattr(message_or_event, "chat") and message_or_event.chat and getattr(message_or_event.chat, "username", None):
        chat_username = f"@{message_or_event.chat.username.lower()}"

    # 5. Standardize trigger details
    trigger_state = "trigger:none"
    if is_trigger_fired:
        trigger_state = "trigger:all"
        t_lower = text_content.lower()
        
        first_name_val = (me.first_name or "").lower()
        last_name_val = (me.last_name or "").lower()
        full_name_val = f"{first_name_val} {last_name_val}".strip()
        
        if first_name_val and first_name_val in t_lower:
            trigger_state = "trigger:first_name"
        elif last_name_val and last_name_val in t_lower:
            trigger_state = "trigger:last_name"
        elif full_name_val and full_name_val in t_lower:
            trigger_state = "trigger:full_name"
        elif me.username and f"@{me.username.lower()}" in t_lower:
            trigger_state = "trigger:username"
        elif getattr(message_or_event, "mentioned", False):
            trigger_state = "trigger:mentioned"
        elif msg.is_reply:
            trigger_state = "trigger:reply_to_me"

    def matches_rule(rule_item: str) -> bool:
        r = rule_item.strip().lower()
        if not r:
            return False
        if r in ["all", "any", "*"]:
            return True
        if r == "none":
            return False
        if r.startswith("peer:"):
            p_val = r.split(":", 1)[1]
            return peer_type == p_val or (p_val == "group" and is_group) or (p_val == "channel" and is_channel) or (p_val == "private" and is_private)
        if r.startswith("type:"):
            return m_type_norm == r.split(":", 1)[1]
        if r.startswith("user:") or r.startswith("sender:"):
            u_val = r.split(":", 1)[1]
            return sender_id == u_val or (sender_username and u_val == sender_username)
        if r.startswith("chat:"):
            c_val = r.split(":", 1)[1]
            return chat_id == c_val or (chat_username and c_val == chat_username)
        if r.startswith("trigger:"):
            t_val = r.split(":", 1)[1]
            if t_val == "all": return is_trigger_fired
            if t_val == "none": return not is_trigger_fired
            if t_val in ["name", "first_name"] and trigger_state in ["trigger:name", "trigger:first_name"]:
                return True
            return trigger_state == f"trigger:{t_val}"
        if r.startswith("text:"):
            t_val = r.split(":", 1)[1]
            if is_caption: return False
            try: return bool(re.search(t_val, text_content, re.IGNORECASE))
            except Exception: return t_val in text_content.lower()
        if r.startswith("caption:"):
            c_val = r.split(":", 1)[1]
            if not is_caption: return False
            try: return bool(re.search(c_val, text_content, re.IGNORECASE))
            except Exception: return c_val in text_content.lower()
        if r.replace("-", "").isdigit():
            return r in [sender_id, chat_id]
        if r.startswith("@"):
            return r in [sender_username, chat_username]
        try: return bool(re.search(rule_item, text_content, re.IGNORECASE))
        except Exception: return r in text_content.lower()

    if isinstance(whitelist, str):
        whitelist = [p.strip() for p in whitelist.split(",") if p.strip()]
    if isinstance(blacklist, str):
        blacklist = [p.strip() for p in blacklist.split(",") if p.strip()]

    w_list = [str(w).strip() for w in whitelist if str(w).strip()] if whitelist else []
    b_list = [str(b).strip() for b in blacklist if str(b).strip()] if blacklist else []

    if b_list:
        for b_rule in b_list:
            if matches_rule(b_rule):
                return False

    if w_list:
        for w_rule in w_list:
            if matches_rule(w_rule):
                return True
        return False
    return default_allow


async def should_process_message_event(event, me, action_type="save", db=None) -> bool:
    """
    Evaluates whether an incoming or outgoing message event should be processed
    (either 'save' to DB or 'generate' / trigger AI response) based on config.
    """
    import config
    from parser import get_media_type_description

    if not event or not event.message:
        return False

    is_outgoing = event.sender_id == me.id

    # 1. Base Save / Trigger Flags Checks
    if action_type == "save":
        if is_outgoing:
            if not config.SAVE_OUTGOING_NEW_MESSAGES:
                logger.info(f"[Message {event.message.id}] Skipping save: SAVE_OUTGOING_NEW_MESSAGES is disabled.")
                return False
        else:
            if not config.SAVE_INCOMING_MESSAGES:
                logger.info(f"[Message {event.message.id}] Skipping save: SAVE_INCOMING_MESSAGES is disabled.")
                return False
    elif action_type == "trigger":
        if is_outgoing:
            if not config.TRIGGER_ON_OUTGOING_NEW_MESSAGES:
                logger.info(f"[Message {event.message.id}] Skipping trigger: TRIGGER_ON_OUTGOING_NEW_MESSAGES is disabled.")
                return False
        else:
            if not config.TRIGGER_ON_INCOMING:
                logger.info(f"[Message {event.message.id}] Skipping trigger: TRIGGER_ON_INCOMING is disabled.")
                return False

        # 2. Check Allowed Message Types
        m_type_raw = get_media_type_description(event.message) or "text"
        m_type_lower = m_type_raw.lower()
        
        if "voice" in m_type_lower:
            m_type_norm = "voice"
        elif "video note" in m_type_lower or m_type_lower == "video note":
            m_type_norm = "video"
        elif "file" in m_type_lower or "document" in m_type_lower:
            m_type_norm = "document"
        elif "todo" in m_type_lower or "list" in m_type_lower:
            m_type_norm = "list"
        else:
            m_type_norm = m_type_lower

        allowed_types_lower = [t.lower().strip() for t in config.ALLOWED_MESSAGE_TYPES]
        if m_type_norm not in allowed_types_lower:
            logger.info(f"[Message {event.message.id}] Skipping: Media type '{m_type_raw}' (normalized to '{m_type_norm}') is not allowed in ALLOWED_MESSAGE_TYPES.")
            return False

    # 3. Check Chat Whitelist / Blacklist Restrictions
    chat_id = int(event.chat_id)
    if config.CHAT_BLACKLIST and chat_id in config.CHAT_BLACKLIST:
        logger.info(f"[Message {event.message.id}] Skipping: Chat {chat_id} is in CHAT_BLACKLIST.")
        return False
    if config.CHAT_WHITELIST and chat_id not in config.CHAT_WHITELIST:
        logger.info(f"[Message {event.message.id}] Skipping: Chat {chat_id} is not in CHAT_WHITELIST.")
        return False

    # 4. Check Message Whitelist / Blacklist
    text_content = event.message.message or ""

    is_triggered = False
    text_lower = text_content.lower()
    first_name_val = (me.first_name or "").lower()
    last_name_val = (me.last_name or "").lower()
    full_name_val = f"{first_name_val} {last_name_val}".strip()
    
    is_private = event.is_private
    if is_private:
        is_triggered = True
    else:
        if first_name_val and first_name_val in text_lower:
            is_triggered = True
        elif last_name_val and last_name_val in text_lower:
            is_triggered = True
        elif full_name_val and full_name_val in text_lower:
            is_triggered = True
        elif me.username and f"@{me.username.lower()}" in text_lower:
            is_triggered = True
        elif getattr(event, "mentioned", False):
            is_triggered = True
        elif event.message.is_reply:
            is_triggered = True

    whitelist = config.MSG_SAVE_WHITELIST if action_type == "save" else config.MSG_GEN_WHITELIST
    blacklist = config.MSG_SAVE_BLACKLIST if action_type == "save" else config.MSG_GEN_BLACKLIST

    if not matches_advanced_filter(event, me, whitelist, blacklist, is_trigger_fired=is_triggered, default_allow=True):
        logger.info(f"[Message {event.message.id}] Skipping: Message text matches blacklist or doesn't match whitelist.")
        return False

    if event.message.media:
        file_id = "unknown"
        if hasattr(event.message.media, "document") and event.message.media.document:
            file_id = str(event.message.media.document.id)
        elif hasattr(event.message.media, "photo") and event.message.media.photo:
            file_id = str(event.message.media.photo.id)
        if not matches_filter(file_id, config.INCOMING_FILE_WHITELIST, config.INCOMING_FILE_BLACKLIST):
            logger.info(f"[Message {event.message.id}] Skipping: File attachment ID {file_id} matches blacklist or doesn't match whitelist.")
            return False

    # 5. Additional Generation Triggers check
    if action_type == "trigger" and not is_outgoing:
        is_group = event.is_group or (event.is_channel and getattr(event.chat, 'megagroup', False))
        is_channel = event.is_channel and not getattr(event.chat, 'megagroup', False)

        if config.AI_RESPONSE_MODE == "private_only" and not is_private:
            logger.info(f"[Message {event.message.id}] Skipping trigger: Private-only mode, but chat is not private.")
            return False
        elif config.AI_RESPONSE_MODE == "group_only" and not is_group:
            logger.info(f"[Message {event.message.id}] Skipping trigger: Group-only mode, but chat is not a group.")
            return False
        elif config.AI_RESPONSE_MODE == "channel_only" and not is_channel:
            logger.info(f"[Message {event.message.id}] Skipping trigger: Channel-only mode, but chat is not a channel.")
            return False

        if is_private:
            triggered = True
        else:
            triggered = False
            has_name_trigger = False
            if "name" in config.AI_RESPONSE_TRIGGERS or "first_name" in config.AI_RESPONSE_TRIGGERS:
                if first_name_val and first_name_val in text_lower:
                    has_name_trigger = True
            if "last_name" in config.AI_RESPONSE_TRIGGERS:
                if last_name_val and last_name_val in text_lower:
                    has_name_trigger = True
            if "full_name" in config.AI_RESPONSE_TRIGGERS:
                if full_name_val and full_name_val in text_lower:
                    has_name_trigger = True
            if has_name_trigger:
                triggered = True
            if "username" in config.AI_RESPONSE_TRIGGERS and me.username:
                if f"@{me.username.lower()}" in text_lower:
                    triggered = True
            if "mentioned" in config.AI_RESPONSE_TRIGGERS and event.mentioned:
                triggered = True
            if "reply_to_me" in config.AI_RESPONSE_TRIGGERS and event.message.is_reply:
                if event.message.reply_to and db:
                    reply_to_msg_id = event.message.reply_to.reply_to_msg_id
                    async with db.db.execute(
                        "SELECT role FROM messages WHERE chat_id = ? AND msg_id = ? LIMIT 1",
                        (str(event.chat_id), reply_to_msg_id)
                    ) as cursor:
                        row = await cursor.fetchone()
                    if row and row[0] == "model":
                        triggered = True
                else:
                    triggered = True
            if config.AI_RESPONSE_TRIGGERS and not triggered:
                logger.info(f"[Message {event.message.id}] Skipping trigger: Message did not fire any of the active triggers: {config.AI_RESPONSE_TRIGGERS}")
                return False

    return True


def should_process_reaction_event(emoji_or_id: str, actor_id: int, bot_id: int, is_add: bool) -> bool:
    """
    Evaluates whether a reaction update event should be logged or triggered
    based on active whitelists, blacklists, and save/trigger settings.
    """
    import config
    is_outgoing = actor_id == bot_id

    if is_outgoing:
        if is_add and not config.SAVE_OUTGOING_REACTION_ADD: return False
        if not is_add and not config.SAVE_OUTGOING_REACTION_REMOVE: return False
    else:
        if is_add and not config.SAVE_INCOMING_REACTION_ADD: return False
        if not is_add and not config.SAVE_INCOMING_REACTION_REMOVE: return False

    if config.REACTION_BLACKLIST and emoji_or_id in config.REACTION_BLACKLIST: return False
    if config.REACTION_WHITELIST and emoji_or_id not in config.REACTION_WHITELIST: return False

    return True


def load_feedback_template(section_name: str, default_text: str) -> str:
    """
    Loads a specific notification section from config/feedback_prompt.txt dynamically.
    """
    import config
    path = config.BASE_DIR / "config" / "feedback_prompt.txt"
    if not path.exists():
        return default_text
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        match = re.search(r'\[{}\]\s*\n(.*?)(?=\n\[|\Z)'.format(re.escape(section_name)), content, re.DOTALL)
        if match:
            return match.group(1).strip()
    except Exception:
        pass
    return default_text


def get_all_project_modules() -> dict:
    """Dynamically traverses the project root directory and registers all available Python modules in execution sandboxes."""
    import sys
    import importlib
    
    modules = {}
    base_dir = Path(__file__).resolve().parent.parent
    
    subdirs = [p for p in base_dir.iterdir() if p.is_dir() and not p.name.startswith((".", "_")) and p.name not in ["bot_workspace", "emoji_cache", "avatar_cache", "gift_cache", "temp_media", "venv"]]
    
    for sub_path in subdirs:
        for file_path in sub_path.glob("**/*.py"):
            if file_path.name.startswith("_") or "pycache" in str(file_path):
                continue
            module_name = file_path.parent.name if file_path.name == "__init__.py" else file_path.stem
            try:
                if module_name in sys.modules:
                    modules[module_name] = sys.modules[module_name]
                else:
                    mod = importlib.import_module(module_name)
                    if mod:
                        modules[module_name] = mod
            except Exception:
                pass
    return modules


async def should_send_read_acknowledge(message_or_event, me, db=None, is_trigger_fired: bool = False) -> bool:
    import config
    return matches_advanced_filter(message_or_event, me, config.READ_ACK_WHITELIST, config.READ_ACK_BLACKLIST, is_trigger_fired=is_trigger_fired, default_allow=True)


def _split_rule_clauses(raw_rule: str) -> list:
    """Splits a rule string into OR clauses separated by ; (or newlines), ignoring escaped semicolons."""
    if not raw_rule:
        return []
    parts = []
    buf = []
    escaped = False
    for ch in str(raw_rule):
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            buf.append(ch)
            continue
        if ch in (";", "\n"):
            clause = "".join(buf).strip()
            if clause:
                parts.append(clause)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_rule_atoms(clause: str) -> list:
    """Splits an AND clause into atoms separated by , or +, while keeping commas inside ext:a,b or {n,m} regex."""
    atoms = []
    buf = []
    brace_depth = 0
    paren_depth = 0
    bracket_depth = 0
    escaped = False
    i = 0
    s = str(clause)
    n = len(s)
    while i < n:
        ch = s[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            buf.append(ch)
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
        elif ch == "}" and brace_depth > 0:
            brace_depth -= 1
        elif ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1

        if brace_depth == 0 and paren_depth == 0 and bracket_depth == 0:
            if ch == "+":
                atom = "".join(buf).strip()
                if atom:
                    atoms.append(atom)
                buf = []
                i += 1
                continue
            if ch == ",":
                current = "".join(buf).strip().lower()
                # If inside a multi-value prefix like ext:jpg,png or type:photo,sticker without a following key:, keep together
                rest = s[i + 1:].strip()
                rest_head = rest.split(":", 1)[0].lstrip("!").strip().lower() if ":" in rest else ""
                known_keys = {
                    "peer", "chat", "user", "sender", "trigger", "type", "mime", "ext",
                    "max_mb", "min_mb", "max_size", "min_size", "name", "regex", "text",
                    "caption", "outgoing", "has_text", "has_media", "has_tools", "min_len",
                    "max_len", "min_tokens", "max_tokens", "min_turn", "max_turn", "model",
                    "min_age", "max_age", "path",
                }
                is_list_val = current.lstrip("!").startswith(("ext:", "type:", "mime:", "peer:", "chat:", "user:", "sender:", "trigger:"))
                if is_list_val and rest_head not in known_keys and rest.lstrip("!").lower() not in ("all", "any", "*", "none", "default"):
                    buf.append(ch)
                    i += 1
                    continue
                atom = "".join(buf).strip()
                if atom:
                    atoms.append(atom)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        atoms.append(tail)
    return atoms


def _eval_rule_atom(atom: str, ctx: dict) -> bool:
    """Evaluates a single DSL atom (with optional leading ! negation) against a context dict."""
    import fnmatch
    raw = str(atom).strip()
    if not raw:
        return True
    negated = False
    while raw.startswith("!"):
        negated = not negated
        raw = raw[1:].strip()
    if not raw:
        return False

    low = raw.lower()
    if low in ("all", "any", "*", "default"):
        res = True
    elif low in ("none", "nothing", "false", "0", "never"):
        res = False
    elif ":" not in raw:
        text_val = str(ctx.get("text") or "")
        name_val = str(ctx.get("name") or "")
        is_simple_glob = (
            any(ch in raw for ch in ("*", "?"))
            and not any(ch in raw for ch in ("\\", "(", ")", "^", "$", "+", "|", "{", "}"))
        )
        if is_simple_glob and name_val:
            res = fnmatch.fnmatch(name_val.lower(), low)
        else:
            hay = f"{text_val}\n{name_val}".strip()
            try:
                res = bool(re.search(raw, hay, re.IGNORECASE))
            except Exception:
                res = (fnmatch.fnmatch(name_val.lower(), low) if name_val else False) or (low in hay.lower())
    else:
        key, val = raw.split(":", 1)
        key = key.strip().lower()
        val_raw = val.strip()
        val_low = val_raw.lower()
        val_items = [v.strip().lower() for v in val_low.split(",") if v.strip()]

        if key == "peer":
            peer = str(ctx.get("peer_type") or "").lower()
            res = peer in val_items
        elif key == "chat":
            c_id = str(ctx.get("chat_id") or "").lower()
            c_user = str(ctx.get("chat_username") or "").lower()
            c_user_at = c_user if not c_user or c_user.startswith("@") else f"@{c_user}"
            res = any(v in (c_id, c_user, c_user_at, c_user.lstrip("@")) for v in val_items if v)
        elif key in ("user", "sender"):
            u_id = str(ctx.get("sender_id") or "").lower()
            u_user = str(ctx.get("sender_username") or "").lower()
            u_user_at = u_user if not u_user or u_user.startswith("@") else f"@{u_user}"
            res = any(v in (u_id, u_user, u_user_at, u_user.lstrip("@")) for v in val_items if v)
        elif key == "trigger":
            is_trig = bool(ctx.get("is_triggered", False))
            t_states = {str(s).lower() for s in (ctx.get("trigger_states") or [])}
            res = False
            for v in val_items:
                if v in ("all", "any", "*", "true"):
                    res = res or is_trig
                elif v in ("none", "false"):
                    res = res or (not is_trig)
                elif v in ("name", "first_name"):
                    res = res or ("name" in t_states or "first_name" in t_states)
                else:
                    res = res or (v in t_states)
        elif key == "type":
            m_type = str(ctx.get("media_type") or "").lower()
            res = m_type in val_items
        elif key == "mime":
            mime = str(ctx.get("mime_type") or "").lower()
            res = any(
                (v.endswith("/") and mime.startswith(v))
                or (v.endswith("/*") and mime.startswith(v[:-1]))
                or fnmatch.fnmatch(mime, v)
                or mime == v
                or (v in mime if "/" not in v else False)
                for v in val_items
            )
        elif key == "ext":
            ext = str(ctx.get("ext") or "").lower().lstrip(".")
            norm_exts = [v.lstrip(".") for v in val_items]
            res = bool(ext) and ext in norm_exts
        elif key == "name":
            name = str(ctx.get("name") or "")
            name_low = name.lower()
            res = False
            for item in [x.strip() for x in val_raw.split(",") if x.strip()]:
                if any(ch in item for ch in ("*", "?", "[")):
                    if fnmatch.fnmatch(name_low, item.lower()):
                        res = True
                        break
                else:
                    try:
                        if re.search(item, name, re.IGNORECASE):
                            res = True
                            break
                    except Exception:
                        if item.lower() in name_low:
                            res = True
                            break
        elif key in ("regex", "text"):
            text_val = str(ctx.get("text") or "")
            try:
                res = bool(re.search(val_raw, text_val, re.IGNORECASE))
            except Exception:
                res = val_low in text_val.lower()
        elif key == "caption":
            is_cap = bool(ctx.get("is_caption", False))
            text_val = str(ctx.get("text") or "")
            if not is_cap:
                res = False
            else:
                try:
                    res = bool(re.search(val_raw, text_val, re.IGNORECASE))
                except Exception:
                    res = val_low in text_val.lower()
        elif key == "model":
            model = str(ctx.get("model") or "").lower()
            res = any(
                (v in model) or (fnmatch.fnmatch(model, v))
                for v in val_items
            )
            if not res:
                try:
                    res = bool(re.search(val_raw, model, re.IGNORECASE))
                except Exception:
                    pass
        elif key in ("max_mb", "min_mb"):
            sz_mb = float(ctx.get("size_bytes") or 0) / (1024 * 1024)
            try:
                bound = float(val_low)
                res = sz_mb <= bound if key == "max_mb" else sz_mb >= bound
            except ValueError:
                res = False
        elif key in ("max_size", "min_size"):
            sz = float(ctx.get("size_bytes") or 0)
            try:
                bound = float(val_low)
                res = sz <= bound if key == "max_size" else sz >= bound
            except ValueError:
                res = False
        elif key in ("min_age", "max_age"):
            age = float(ctx.get("age_seconds") or 0)
            try:
                bound = float(val_low)
                res = age >= bound if key == "min_age" else age <= bound
            except ValueError:
                res = False
        elif key in ("min_len", "max_len"):
            length = len(str(ctx.get("text") or ""))
            try:
                bound = int(val_low)
                res = length >= bound if key == "min_len" else length <= bound
            except ValueError:
                res = False
        elif key in ("min_tokens", "max_tokens"):
            tok = int(ctx.get("tokens") or 0)
            try:
                bound = int(val_low)
                res = tok >= bound if key == "min_tokens" else tok <= bound
            except ValueError:
                res = False
        elif key in ("min_turn", "max_turn"):
            turn = int(ctx.get("turn") or 0)
            try:
                bound = int(val_low)
                res = turn >= bound if key == "min_turn" else turn <= bound
            except ValueError:
                res = False
        elif key in ("outgoing", "has_text", "has_media", "has_tools"):
            want = val_low in ("true", "1", "yes", "on")
            res = bool(ctx.get(key, False)) == want
        elif key == "path":
            p_val = str(ctx.get("path") or "").lower()
            res = any(fnmatch.fnmatch(p_val, v) or v in p_val for v in val_items)
        else:
            res = False

    return (not res) if negated else res


def evaluate_rule_expression(rule_expr, ctx: dict, default_result: bool = True) -> bool:
    """
    Evaluates a flexible DSL rule expression against ctx.
    Clauses separated by ; or newline are OR-ed; atoms inside a clause separated by + or , are AND-ed.
    Supports ! negation on any atom.
    """
    if rule_expr is None:
        return default_result
    if isinstance(rule_expr, bool):
        return rule_expr
    if isinstance(rule_expr, (list, tuple)):
        rule_str = ";".join(str(x) for x in rule_expr if str(x).strip())
    else:
        rule_str = str(rule_expr).strip()

    if not rule_str:
        return default_result
    low = rule_str.lower()
    if low in ("all", "any", "*"):
        return True
    if low in ("none", "nothing", "false", "0", "never"):
        return False

    clauses = _split_rule_clauses(rule_str)
    if not clauses:
        return default_result
    for clause in clauses:
        atoms = _split_rule_atoms(clause)
        if not atoms:
            continue
        if all(_eval_rule_atom(a, ctx) for a in atoms):
            return True
    return False


def matches_file_patterns(filename: str, patterns) -> bool:
    """Matches filename against glob/substring/regex patterns list (comma-separated string or list)."""
    import fnmatch
    if not patterns:
        return False
    if isinstance(patterns, str):
        p_list = [x.strip() for x in patterns.split(",") if x.strip()]
    else:
        p_list = [str(x).strip() for x in patterns if str(x).strip()]
    if not p_list:
        return False
    name = str(filename or "")
    name_low = name.lower()
    for pat in p_list:
        pat_low = pat.lower()
        if pat_low in ("all", "any", "*"):
            return True
        if pat_low in ("none", "nothing", "empty", "null"):
            continue
        if pat_low.startswith("ext:"):
            ext_val = Path(name).suffix.lower().lstrip(".")
            if ext_val and ext_val in [e.strip().lstrip(".") for e in pat_low[4:].split(",") if e.strip()]:
                return True
        elif any(ch in pat for ch in ("*", "?", "[")):
            if fnmatch.fnmatch(name_low, pat_low):
                return True
        else:
            if name_low == pat_low or pat_low in name_low:
                return True
    return False


def should_auto_save_file(
    message,
    is_private: bool = False,
    mentioned: bool = False,
    mime_type: str = "",
    file_size: int = 0,
    filename: str = "",
    is_outgoing: bool = False,
    is_triggered: bool = None,
    trigger_states: set = None,
    target_media=None,
    chat_id: str = "",
    sender_id: str = "",
    chat_username: str = "",
    sender_username: str = "",
    rule_override=None,
) -> tuple:
    """
    Evaluates AUTO_SAVE_FILE_RULE (+ AUTO_SAVE_FILE_WHITELIST / AUTO_SAVE_FILE_BLACKLIST)
    for a Telegram media attachment. Returns (allowed: bool, reason: str).
    """
    import config

    rule = getattr(config, "AUTO_SAVE_FILE_RULE", "all") if rule_override is None else rule_override
    wl = getattr(config, "AUTO_SAVE_FILE_WHITELIST", [])
    bl = getattr(config, "AUTO_SAVE_FILE_BLACKLIST", [])

    # Fast path when completely unrestricted
    rule_s = str(rule).strip().lower() if rule is not None else "all"
    if rule_s in ("all", "any", "*", "") and not wl and not bl:
        return True, "unrestricted"

    is_group = bool(getattr(message, "is_group", False)) and not is_private
    is_channel = bool(getattr(message, "is_channel", False)) and not is_group and not is_private
    peer_type = "private" if is_private else ("group" if is_group else "channel")

    if not chat_id and message is not None:
        chat_id = str(getattr(message, "chat_id", "") or "")
    if not sender_id and message is not None:
        sender_id = str(getattr(message, "sender_id", "") or "")
    if not sender_username and message is not None:
        s_obj = getattr(message, "sender", None)
        sender_username = getattr(s_obj, "username", "") or ""
    if not chat_username and message is not None:
        c_obj = getattr(message, "chat", None)
        chat_username = getattr(c_obj, "username", "") or ""

    text_content = (getattr(message, "message", "") or "") if message is not None else ""
    is_reply = bool(getattr(message, "is_reply", False)) if message is not None else False
    trig_states = {str(s).lower() for s in (trigger_states or set())}
    if is_private:
        trig_states.add("private")
    if mentioned:
        trig_states.add("mentioned")
    if is_reply:
        trig_states.add("reply_to_me")
    if is_triggered is None:
        is_triggered = bool(is_private or mentioned or is_reply or trig_states)
    if is_triggered:
        trig_states.add("all")

    m_type_raw = ""
    media_obj = target_media if target_media is not None else (getattr(message, "media", None) if message is not None else None)
    if media_obj is not None:
        m_name = type(media_obj).__name__
        if m_name == "MessageMediaPhoto":
            m_type_raw = "album" if (message is not None and getattr(message, "grouped_id", None)) else "photo"
        elif m_name == "MessageMediaPoll":
            m_type_raw = "poll"
        elif m_name == "MessageMediaWebPage":
            m_type_raw = "webpage"
        elif m_name == "MessageMediaDocument":
            mime_l = (mime_type or "").lower()
            doc = getattr(media_obj, "document", None)
            attrs = [type(a).__name__ for a in (getattr(doc, "attributes", None) or [])]
            if "DocumentAttributeSticker" in attrs or "webp" in mime_l and "sticker" in (filename or "").lower():
                m_type_raw = "sticker"
            elif "DocumentAttributeAnimated" in attrs or "gif" in mime_l:
                m_type_raw = "gif"
            elif "DocumentAttributeAudio" in attrs:
                is_voice = any(getattr(a, "voice", False) for a in (getattr(doc, "attributes", None) or []) if type(a).__name__ == "DocumentAttributeAudio")
                m_type_raw = "voice" if is_voice else "audio"
            elif "DocumentAttributeVideo" in attrs:
                m_type_raw = "video"
            elif mime_l.startswith("audio/"):
                m_type_raw = "audio"
            elif mime_l.startswith("video/"):
                m_type_raw = "video"
            elif mime_l.startswith("image/"):
                m_type_raw = "photo"
            else:
                m_type_raw = "document"
        else:
            m_type_raw = m_name.lower()

    ext = Path(filename).suffix.lower().lstrip(".") if filename else ""
    if not ext and mime_type:
        _guessed_ext = mimetypes.guess_extension(str(mime_type).split(";", 1)[0].strip().lower())
        if _guessed_ext:
            ext = _guessed_ext.lstrip(".").lower()
    ctx = {
        "peer_type": peer_type,
        "chat_id": str(chat_id),
        "chat_username": str(chat_username),
        "sender_id": str(sender_id),
        "sender_username": str(sender_username),
        "is_triggered": is_triggered,
        "trigger_states": trig_states,
        "media_type": m_type_raw,
        "mime_type": (mime_type or "").lower(),
        "ext": ext,
        "size_bytes": int(file_size or 0),
        "name": filename or "",
        "text": text_content,
        "is_caption": bool(text_content),
        "outgoing": bool(is_outgoing),
        "has_text": bool(text_content.strip()),
    }

    if bl:
        if evaluate_rule_expression(bl, ctx, default_result=False):
            return False, "matched AUTO_SAVE_FILE_BLACKLIST"

    if wl:
        if not evaluate_rule_expression(wl, ctx, default_result=False):
            return False, "did not match AUTO_SAVE_FILE_WHITELIST"

    if not evaluate_rule_expression(rule, ctx, default_result=True):
        return False, f"did not match AUTO_SAVE_FILE_RULE ({rule})"

    return True, "allowed"
