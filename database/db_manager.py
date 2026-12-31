# database/db_manager.py
import config
import json
import sqlite3
import aiosqlite
import logging
import base64
import time
from datetime import datetime, date
from typing import Any, List, Dict, Optional
from google.genai import types

logger = logging.getLogger("Database")
DB_PATH = config.SAFE_DB_DIR / config.DB_NAME

def clean_for_json(obj):
    """Recursively cleans data and converts non-serializable types into a JSON-compatible format."""
    if isinstance(obj, dict):
        if "inline_data" in obj:
            if isinstance(obj["inline_data"], dict):
                obj["inline_data"]["data"] = None
        return {k: clean_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [clean_for_json(v) for v in obj]
    elif isinstance(obj, bytes):
        return base64.b64encode(obj).decode("utf-8")
    elif isinstance(obj, (datetime, date)):
        return obj.isoformat()
    elif hasattr(obj, "model_dump"):
        return clean_for_json(obj.model_dump())
    elif hasattr(obj, "__dict__"):
        return clean_for_json(obj.__dict__)
    return obj

def content_to_dict(content) -> dict:
    if hasattr(content, "model_dump"):
        data = content.model_dump()
    else:
        data = dict(content)
    for part in (data.get("parts") or []):
        if part.get("inline_data") and "data" in part["inline_data"]:
            part["inline_data"]["data"] = None
    return clean_for_json(data)

def dict_to_content(data: dict) -> types.Content:
    def restore_bytes(obj):
        if isinstance(obj, dict):
            new_dict = {}
            for k, v in obj.items():
                if k in ["thought_signature", "thoughtSignature", "thought"] and isinstance(v, str):
                    try:
                        new_dict[k] = base64.b64decode(v)
                    except Exception as b_err:
                        logger.error(f"Base64 decoding error for {k}: {str(b_err)}")
                        new_dict[k] = v
                else:
                    new_dict[k] = restore_bytes(v)
            return new_dict
        elif isinstance(obj, list):
            return [restore_bytes(v) for v in obj]
        return obj

    restored_data = restore_bytes(data)
    if "parts" not in restored_data or restored_data["parts"] is None:
        restored_data["parts"] = []
    return types.Content.model_validate(restored_data)

def normalize_chat_id(chat_id) -> str:
    if chat_id is None:
        return ""
    cid_str = str(chat_id).strip()
    import re
    if "channel_id=" in cid_str:
        m = re.search(r'channel_id=(-?\d+)', cid_str)
        if m:
            val = m.group(1)
            return f"-100{val.replace('-', '')}" if not val.startswith("-100") else val
    if "chat_id=" in cid_str:
        m = re.search(r'chat_id=(-?\d+)', cid_str)
        if m:
            val = m.group(1)
            return f"-{val.replace('-', '')}" if not val.startswith("-") else val
    if "user_id=" in cid_str:
        m = re.search(r'user_id=(-?\d+)', cid_str)
        if m:
            return m.group(1)
    if hasattr(chat_id, "channel_id"):
        return f"-100{abs(chat_id.channel_id)}"
    if hasattr(chat_id, "chat_id"):
        return f"-{abs(chat_id.chat_id)}"
    if hasattr(chat_id, "user_id"):
        return str(chat_id.user_id)
    return cid_str


class DBManager:
    def __init__(self):
        self.db = None

    async def connect(self):
        self.db = await aiosqlite.connect(DB_PATH)
        await self.db.execute(f"PRAGMA journal_mode={config.SQLITE_JOURNAL_MODE};")
        await self.db.execute("PRAGMA foreign_keys=ON;")
        await self._init_db()
        logger.info(f"SQLite DB connection successfully established. File: {DB_PATH}")

    async def _init_db(self):
        async with self.db.cursor() as cursor:
            # 1. Main message history table
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT,
                    raw_content_json TEXT DEFAULT NULL,
                    media_info TEXT DEFAULT NULL,
                    msg_id INTEGER DEFAULT NULL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 2. Secondary message metadata
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS msgs_meta (
                    chat_id TEXT NOT NULL,
                    msg_id INTEGER NOT NULL,
                    meta_text TEXT DEFAULT NULL,
                    raw_meta_json TEXT DEFAULT NULL,
                    PRIMARY KEY (chat_id, msg_id)
                )
            """)

            # 3. Summaries
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS summaries (
                    chat_id TEXT PRIMARY KEY,
                    summary TEXT
                )
            """)

            # 4. Shared end-to-end AI memory
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS shared_memory (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)

            # 5. Timers
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS timers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    execute_at INTEGER NOT NULL,
                    action_description TEXT NOT NULL,
                    code_to_execute TEXT DEFAULT NULL
                )
            """)

            # 6. Auto-wake triggers
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS triggers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    value TEXT NOT NULL,
                    action_description TEXT NOT NULL,
                    code_to_execute TEXT DEFAULT NULL
                )
            """)

            # 7. User metadata
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS users_meta (
                    id TEXT PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    phone TEXT DEFAULT NULL,
                    bio TEXT DEFAULT NULL,
                    premium INTEGER DEFAULT 0,
                    verified INTEGER DEFAULT 0,
                    scam INTEGER DEFAULT 0,
                    fake INTEGER DEFAULT 0,
                    birthday TEXT DEFAULT NULL,
                    emoji_status_id TEXT DEFAULT NULL,
                    avatar_path TEXT DEFAULT NULL,
                    raw_meta_json TEXT DEFAULT NULL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 8. Chat metadata
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS chats_meta (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    username TEXT DEFAULT NULL,
                    type TEXT NOT NULL,
                    bio TEXT DEFAULT NULL,
                    description TEXT DEFAULT NULL,
                    photo_path TEXT DEFAULT NULL,
                    linked_chat_id TEXT DEFAULT NULL,
                    raw_meta_json TEXT DEFAULT NULL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 9. API keys tracking
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS api_keys (
                    key_value TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    key_type TEXT DEFAULT NULL,
                    owner TEXT DEFAULT NULL,
                    status TEXT DEFAULT 'active',
                    exhausted_at INTEGER DEFAULT NULL,
                    last_used_at INTEGER DEFAULT NULL,
                    models_json TEXT DEFAULT NULL,
                    raw_info_json TEXT DEFAULT NULL
                )
            """)

            # 10. Custom AI tools
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS custom_tools (
                    name TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    description TEXT DEFAULT NULL,
                    code TEXT NOT NULL,
                    parameters_schema TEXT DEFAULT NULL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 11. Custom XML tags & blocks
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS custom_tags_blocks (
                    name TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    description TEXT DEFAULT NULL,
                    code TEXT NOT NULL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 12. Settings overrides
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)

            # 13. Dynamic Web Sites
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS dynamic_sites (
                    name TEXT PRIMARY KEY,
                    status TEXT DEFAULT 'active',
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER DEFAULT NULL,
                    config_json TEXT NOT NULL,
                    modules_json TEXT NOT NULL
                )
            """)

            # 14. User Ranks & Dynamic Permissions (NEW)
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_ranks (
                    user_id_or_name TEXT PRIMARY KEY,
                    rank INTEGER NOT NULL,
                    permissions_json TEXT DEFAULT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 15. Custom Dynamic Commands (NEW)
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS custom_commands (
                    name TEXT PRIMARY KEY,
                    help_text TEXT DEFAULT NULL,
                    category TEXT DEFAULT 'general',
                    code TEXT NOT NULL,
                    parameters_schema TEXT DEFAULT NULL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 16. Custom Background Services (NEW)
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS custom_services (
                    name TEXT PRIMARY KEY,
                    description TEXT DEFAULT NULL,
                    code TEXT NOT NULL,
                    status TEXT DEFAULT 'stopped',
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 17. Custom Cron Jobs (NEW)
            await cursor.execute("""
                CREATE TABLE IF NOT EXISTS custom_cron_jobs (
                    name TEXT PRIMARY KEY,
                    schedule_spec TEXT NOT NULL,
                    description TEXT DEFAULT NULL,
                    code TEXT NOT NULL,
                    status TEXT DEFAULT 'active',
                    last_run INTEGER DEFAULT NULL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # --- INDEXES FOR QUERY OPTIMIZATION ---
            await cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_msg ON messages(chat_id, msg_id)")
            await cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp)")
            await cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_meta_username ON users_meta(username)")
            await cursor.execute("CREATE INDEX IF NOT EXISTS idx_chats_meta_username ON chats_meta(username)")
            await cursor.execute("CREATE INDEX IF NOT EXISTS idx_timers_execute ON timers(execute_at)")
            await cursor.execute("CREATE INDEX IF NOT EXISTS idx_api_keys_provider ON api_keys(provider)")
            await cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_ranks_rank ON user_ranks(rank)")

        await self.db.commit()

    async def save_message(self, chat_id: str, role: str, text: str = None, media_info: str = None, msg_id: int = None, content_obj: types.Content = None):
        chat_id = normalize_chat_id(chat_id)
        if content_obj:
            raw_json = json.dumps(content_to_dict(content_obj))
            role = content_obj.role
            if not text:
                text_parts = [p.text for p in content_obj.parts if p.text]
                text = "\n".join(text_parts) if text_parts else None
        else:
            parts = []
            if text:
                parts.append(types.Part.from_text(text=text))
            new_content = types.Content(role=role, parts=parts)
            raw_json = json.dumps(content_to_dict(new_content))

        await self.db.execute("""
            INSERT INTO messages (chat_id, role, text, raw_content_json, media_info, msg_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (str(chat_id), role, text, raw_json, media_info, msg_id))
        await self.db.commit()

    async def save_msg_meta(self, chat_id: str, msg_id: int, meta_text: str = None, raw_meta_dict: dict = None):
        chat_id = normalize_chat_id(chat_id)
        raw_json = json.dumps(clean_for_json(raw_meta_dict)) if raw_meta_dict else None
        await self.db.execute("""
            INSERT INTO msgs_meta (chat_id, msg_id, meta_text, raw_meta_json)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                meta_text = excluded.meta_text,
                raw_meta_json = excluded.raw_meta_json
        """, (str(chat_id), int(msg_id), meta_text, raw_json))
        await self.db.commit()

    async def get_msg_meta(self, chat_id: str, msg_id: int) -> Optional[dict]:
        chat_id = normalize_chat_id(chat_id)
        async with self.db.execute("SELECT meta_text, raw_meta_json FROM msgs_meta WHERE chat_id = ? AND msg_id = ?", (str(chat_id), int(msg_id))) as cursor:
            row = await cursor.fetchone()
            if row:
                return {
                    "meta_text": row[0],
                    "raw_meta": json.loads(row[1]) if row[1] else {}
                }
            return None

    async def update_message_text(self, chat_id: str, msg_id: int, new_text: str, new_media_info: str = None):
        chat_id = normalize_chat_id(chat_id)

        async with self.db.execute(
            "SELECT role, raw_content_json FROM messages WHERE chat_id = ? AND msg_id = ? LIMIT 1",
            (str(chat_id), int(msg_id))
        ) as cursor:
            row = await cursor.fetchone()

        new_raw_json = None
        if row:
            role, raw_json = row
            if raw_json:
                try:
                    data = json.loads(raw_json)
                    if "parts" in data and isinstance(data["parts"], list):
                        updated = False
                        for p in data["parts"]:
                            if isinstance(p, dict) and "text" in p and p["text"] is not None:
                                p["text"] = new_text
                                updated = True
                                break
                        if not updated:
                            data["parts"].insert(0, {"text": new_text})
                        new_raw_json = json.dumps(data, ensure_ascii=False)
                except Exception:
                    pass
            if not new_raw_json:
                new_content = types.Content(role=role, parts=[types.Part.from_text(text=new_text)])
                new_raw_json = json.dumps(content_to_dict(new_content), ensure_ascii=False)

        await self.db.execute(
            "UPDATE messages SET text = ?, raw_content_json = ?, media_info = ? WHERE chat_id = ? AND msg_id = ?",
            (new_text, new_raw_json, new_media_info, str(chat_id), int(msg_id))
        )
        await self.db.commit()

    async def get_history(self, chat_id: str, limit: int = None, max_db_id: int = None) -> list:
        chat_id = normalize_chat_id(chat_id)
        if limit is None: limit = config.MESSAGES_LIMIT
        async with self.db.execute("SELECT summary FROM summaries WHERE chat_id = 'global'") as cursor:
            row = await cursor.fetchone()
        
        history = []
        if row and row[0]:
            summary_content = types.Content(
                role="user",
                parts=[types.Part.from_text(text=f"[System summary of past global events in all chats]: {row[0]}")]
            )
            history.append((summary_content, None))
            
            ack_content = types.Content(
                role="model",
                parts=[types.Part.from_text(text="Understood the end-to-end context of previous conversations with everyone. Continuing communication.")]
            )
            history.append((ack_content, None))

        local_limit = max(config.CONTEXT_LOCAL_MIN_LIMIT, int(limit * config.CONTEXT_LOCAL_RATIO))
        global_limit = max(0, limit - local_limit)

        local_query = """
            SELECT m.role, m.text, m.raw_content_json, m.media_info, meta.meta_text, COALESCE(m.msg_id, m.id), m.chat_id, m.timestamp
            FROM messages m
            LEFT JOIN msgs_meta meta ON m.chat_id = meta.chat_id AND m.msg_id = meta.msg_id
            WHERE m.chat_id = ?
        """
        params_local = [str(chat_id)]
        if max_db_id is not None:
            local_query += " AND m.id <= ?"
            params_local.append(max_db_id)
        local_query += " ORDER BY m.id DESC LIMIT ?"
        params_local.append(local_limit)

        async with self.db.execute(local_query, tuple(params_local)) as cursor:
            local_rows = await cursor.fetchall()

        other_query = """
            SELECT m.role, m.text, m.raw_content_json, m.media_info, meta.meta_text, COALESCE(m.msg_id, m.id), m.chat_id, m.timestamp
            FROM messages m
            LEFT JOIN msgs_meta meta ON m.chat_id = meta.chat_id AND m.msg_id = meta.msg_id
            WHERE m.chat_id != ?
        """
        params_other = [str(chat_id)]
        if max_db_id is not None:
            other_query += " AND m.id <= ?"
            params_other.append(max_db_id)
        other_query += " ORDER BY m.id DESC LIMIT ?"
        params_other.append(global_limit)

        async with self.db.execute(other_query, tuple(params_other)) as cursor:
            other_rows = await cursor.fetchall()

        other_rows.reverse()
        local_rows.reverse()

        if other_rows:
            header_content = types.Content(
                role="user",
                parts=[types.Part.from_text(text="[System notification: Recent activity in other chats for your awareness]")]
            )
            history.append((header_content, None))
            
            for role, text, raw_json, media_info, meta_text, msg_db_id, m_chat_id, msg_timestamp in other_rows:
                prefix = f"[Chat: {m_chat_id} | Message ID: {msg_db_id or 'unknown'} | Date: {msg_timestamp}]\n"
                if meta_text:
                    prefix += f"{meta_text}\n"
                full_text = f"{prefix}{text or ''}".strip()
                
                if raw_json:
                    try:
                        content_obj = dict_to_content(json.loads(raw_json))
                        if content_obj.parts:
                            for part in content_obj.parts:
                                if part.text:
                                    part.text = f"{prefix}{part.text}".strip()
                                    break
                        history.append((content_obj, media_info))
                        continue
                    except Exception as e:
                        logger.error(f"Failed to deserialize other raw_json: {str(e)}")
                
                parts = [types.Part.from_text(text=full_text)]
                history.append((types.Content(role=role, parts=parts), media_info))

        if local_rows:
            header_content = types.Content(
                role="user",
                parts=[types.Part.from_text(text=f"[System notification: Active conversation thread for the current chat: '{chat_id}']")]
            )
            history.append((header_content, None))
            
            for role, text, raw_json, media_info, meta_text, msg_db_id, m_chat_id, msg_timestamp in local_rows:
                prefix = f"[Chat: {m_chat_id} | Message ID: {msg_db_id or 'unknown'} | Date: {msg_timestamp}]\n"
                if meta_text:
                    prefix += f"{meta_text}\n"
                full_text = f"{prefix}{text or ''}".strip()
                
                if raw_json:
                    try:
                        content_obj = dict_to_content(json.loads(raw_json))
                        if content_obj.parts:
                            for part in content_obj.parts:
                                if part.text:
                                    part.text = f"{prefix}{part.text}".strip()
                                    break
                        history.append((content_obj, media_info))
                        continue
                    except Exception as e:
                        logger.error(f"Failed to deserialize local raw_json: {str(e)}")
                
                parts = [types.Part.from_text(text=full_text)]
                history.append((types.Content(role=role, parts=parts), media_info))

        return history

    @staticmethod
    def _extract_media_paths(media_info_str: Optional[str]) -> List[str]:
        if not media_info_str:
            return []
        try:
            data = json.loads(media_info_str)
            items = data.get("items") if isinstance(data, dict) and isinstance(data.get("items"), list) else [data]
            paths = []
            for item in items:
                if isinstance(item, dict) and item.get("path"):
                    paths.append(str(item["path"]))
            return paths
        except Exception:
            return []

    async def get_all_referenced_media_paths(self) -> set:
        """Returns normalized absolute paths and basenames of all media currently referenced in messages.media_info."""
        import os
        refs = set()
        async with self.db.execute("SELECT media_info FROM messages WHERE media_info IS NOT NULL") as cursor:
            rows = await cursor.fetchall()
        for (media_info_str,) in rows:
            for p in self._extract_media_paths(media_info_str):
                refs.add(os.path.normpath(p))
        return refs

    async def _delete_unreferenced_media_files(self, candidate_paths: List[str]) -> int:
        """Deletes candidate media files from the configured temp_media dir if no DB row still references them."""
        if not candidate_paths:
            return 0
        import os
        from pathlib import Path
        temp_dir = (config.WORKSPACE_DIR / config.TEMP_MEDIA_DIR_NAME).resolve()
        still_referenced = await self.get_all_referenced_media_paths()
        still_ref_basenames = {os.path.basename(p) for p in still_referenced}
        deleted = 0
        seen = set()
        for raw_p in candidate_paths:
            norm_p = os.path.normpath(str(raw_p))
            if norm_p in seen:
                continue
            seen.add(norm_p)
            if norm_p in still_referenced or os.path.basename(norm_p) in still_ref_basenames:
                continue
            try:
                p_obj = Path(raw_p)
                if not p_obj.exists() or not p_obj.is_file():
                    continue
                resolved = p_obj.resolve()
                if resolved.parent != temp_dir and temp_dir not in resolved.parents:
                    continue
                resolved.unlink()
                deleted += 1
            except Exception as e:
                logger.debug(f"Failed to delete unreferenced media file {raw_p}: {e}")
        return deleted

    async def prune_media_info_paths(self, removed_paths: set) -> int:
        """Removes evicted/missing file paths from messages.media_info so DB stays consistent with disk."""
        if not removed_paths:
            return 0
        import os
        removed_norm = {os.path.normpath(str(p)) for p in removed_paths}
        removed_names = {os.path.basename(p) for p in removed_norm}
        updated = 0
        async with self.db.execute("SELECT id, media_info FROM messages WHERE media_info IS NOT NULL") as cursor:
            rows = await cursor.fetchall()
        for row_id, media_info_str in rows:
            try:
                data = json.loads(media_info_str)
            except Exception:
                continue
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                orig_items = data["items"]
                kept_items = [
                    it for it in orig_items
                    if not (
                        isinstance(it, dict)
                        and it.get("path")
                        and (
                            os.path.normpath(str(it["path"])) in removed_norm
                            or os.path.basename(str(it["path"])) in removed_names
                        )
                    )
                ]
                if len(kept_items) != len(orig_items):
                    new_val = json.dumps({**data, "items": kept_items}, ensure_ascii=False) if kept_items else None
                    await self.db.execute("UPDATE messages SET media_info = ? WHERE id = ?", (new_val, row_id))
                    updated += 1
            elif isinstance(data, dict) and data.get("path"):
                p_str = str(data["path"])
                if os.path.normpath(p_str) in removed_norm or os.path.basename(p_str) in removed_names:
                    await self.db.execute("UPDATE messages SET media_info = NULL WHERE id = ?", (row_id,))
                    updated += 1
        if updated:
            await self.db.commit()
        return updated

    async def prune_stale_media_shared_memory(self, max_entries: int = None) -> int:
        """Prunes stale/excess Google File URI & media summary cache entries from shared_memory."""
        if max_entries is None:
            max_entries = int(getattr(config, "SHARED_MEMORY_MEDIA_CACHE_MAX", 500) or 0)
        deleted = 0
        # 1. Remove orphaned Google File URI reverse mappings (https://generativelanguage... -> mime)
        async with self.db.execute(
            "SELECT key, value FROM shared_memory WHERE key LIKE ? OR key LIKE ?",
            ("google_file_uri_%", "https://generativelanguage.googleapis.com/%")
        ) as cursor:
            rows = await cursor.fetchall()

        uri_mappings = []
        reverse_keys = set()
        for k, v in rows:
            if k.startswith("google_file_uri_"):
                uri_mappings.append((k, v))
            elif k.startswith("https://generativelanguage.googleapis.com/"):
                reverse_keys.add(k)

        referenced_uris = {v for _, v in uri_mappings if v}
        orphan_uris = [k for k in reverse_keys if k not in referenced_uris]
        for ok in orphan_uris:
            await self.db.execute("DELETE FROM shared_memory WHERE key = ?", (ok,))
            deleted += 1

        # 2. Enforce cap on google_file_uri_* entries (rowid oldest first)
        if max_entries > 0:
            async with self.db.execute(
                "SELECT rowid, key, value FROM shared_memory WHERE key LIKE ? ORDER BY rowid DESC",
                ("google_file_uri_%",)
            ) as cursor:
                g_rows = await cursor.fetchall()
            if len(g_rows) > max_entries:
                for _, k, v in g_rows[max_entries:]:
                    await self.db.execute("DELETE FROM shared_memory WHERE key = ?", (k,))
                    deleted += 1
                    if v and str(v).startswith("https://generativelanguage.googleapis.com/"):
                        await self.db.execute("DELETE FROM shared_memory WHERE key = ?", (v,))
                        deleted += 1

            async with self.db.execute(
                "SELECT rowid, key FROM shared_memory WHERE key LIKE ? ORDER BY rowid DESC",
                ("media_summary_%",)
            ) as cursor:
                s_rows = await cursor.fetchall()
            if len(s_rows) > max_entries:
                for _, k in s_rows[max_entries:]:
                    await self.db.execute("DELETE FROM shared_memory WHERE key = ?", (k,))
                    deleted += 1

        if deleted:
            await self.db.commit()
        return deleted

    async def clear_history_for_summarization(self, chat_id: str, keep_last_n: int = None):
        if keep_last_n is None: keep_last_n = config.SUMMARIZATION_KEEP_LIMIT
        async with self.db.execute("""
            SELECT id FROM messages 
            ORDER BY id DESC LIMIT ?
        """, (keep_last_n,)) as cursor:
            rows = await cursor.fetchall()
            
        if not rows:
            return
        
        min_id_to_keep = rows[-1][0]
        candidate_paths = []
        async with self.db.execute(
            "SELECT media_info FROM messages WHERE id < ? AND media_info IS NOT NULL",
            (min_id_to_keep,)
        ) as cursor:
            for (mi,) in await cursor.fetchall():
                candidate_paths.extend(self._extract_media_paths(mi))

        await self.db.execute("DELETE FROM messages WHERE id < ?", (min_id_to_keep,))
        await self.db.commit()
        if candidate_paths:
            await self._delete_unreferenced_media_files(candidate_paths)

    async def clear_chat_history(self, chat_id: str):
        chat_id = normalize_chat_id(chat_id)
        candidate_paths = []
        async with self.db.execute(
            "SELECT media_info FROM messages WHERE chat_id = ? AND media_info IS NOT NULL",
            (str(chat_id),)
        ) as cursor:
            for (mi,) in await cursor.fetchall():
                candidate_paths.extend(self._extract_media_paths(mi))

        await self.db.execute("DELETE FROM messages WHERE chat_id = ?", (str(chat_id),))
        await self.db.execute("DELETE FROM msgs_meta WHERE chat_id = ?", (str(chat_id),))
        await self.db.execute("DELETE FROM summaries WHERE chat_id = ?", (str(chat_id),))
        await self.db.commit()
        if candidate_paths:
            await self._delete_unreferenced_media_files(candidate_paths)

    async def delete_single_message(self, chat_id: str, msg_id: int) -> bool:
        chat_id = normalize_chat_id(chat_id)
        async with self.db.execute("SELECT media_info FROM messages WHERE chat_id = ? AND msg_id = ?", (str(chat_id), int(msg_id))) as cursor:
            rows = await cursor.fetchall()
        if not rows:
            return False
        candidate_paths = []
        for (mi,) in rows:
            candidate_paths.extend(self._extract_media_paths(mi))
        await self.db.execute("DELETE FROM messages WHERE chat_id = ? AND msg_id = ?", (str(chat_id), int(msg_id)))
        await self.db.execute("DELETE FROM msgs_meta WHERE chat_id = ? AND msg_id = ?", (str(chat_id), int(msg_id)))
        await self.db.commit()
        if candidate_paths:
            await self._delete_unreferenced_media_files(candidate_paths)
        return True

    async def update_summary(self, chat_id: str, summary_text: str):
        await self.db.execute(
            "INSERT INTO summaries (chat_id, summary) VALUES ('global', ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET summary = excluded.summary",
            (summary_text,)
        )
        await self.db.commit()

    # --- GLOBAL MEMORY METHODS ---
    async def get_memory(self, key: str) -> Optional[str]:
        async with self.db.execute("SELECT value FROM shared_memory WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None

    async def set_memory(self, key: str, value: str):
        await self.db.execute(
            "INSERT INTO shared_memory (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value)
        )
        await self.db.commit()

    # --- PERSISTENT TIMER METHODS ---
    async def add_timer(self, chat_id: str, delay_seconds: int, action_description: str, code_to_execute: str = None):
        execute_at = int(time.time()) + delay_seconds
        await self.db.execute(
            "INSERT INTO timers (chat_id, execute_at, action_description, code_to_execute) VALUES (?, ?, ?, ?)",
            (str(chat_id), execute_at, action_description, code_to_execute)
        )
        await self.db.commit()

    async def get_pending_timers(self) -> list:
        async with self.db.execute("SELECT id, chat_id, execute_at, action_description, code_to_execute FROM timers") as cursor:
            return await cursor.fetchall()

    async def delete_timer(self, timer_id: int):
        await self.db.execute("DELETE FROM timers WHERE id = ?", (timer_id,))
        await self.db.commit()

    # --- WAKE TRIGGER METHODS ---
    async def add_trigger(self, chat_id: str, trigger_type: str, value: str, action_description: str, code_to_execute: str = None):
        await self.db.execute(
            "INSERT INTO triggers (chat_id, type, value, action_description, code_to_execute) VALUES (?, ?, ?, ?, ?)",
            (str(chat_id), trigger_type, value, action_description, code_to_execute)
        )
        await self.db.commit()

    async def get_active_triggers(self, chat_id: str) -> list:
        async with self.db.execute("SELECT id, type, value, action_description, code_to_execute FROM triggers WHERE chat_id = ?", (str(chat_id),)) as cursor:
            return await cursor.fetchall()

    async def delete_trigger(self, trigger_id: int):
        await self.db.execute("DELETE FROM triggers WHERE id = ?", (trigger_id,))
        await self.db.commit()

    # --- USER & CHAT META ---
    async def save_user_meta(self, user_id: str, meta_dict: dict):
        keys = ["id", "username", "first_name", "last_name", "phone", "bio", "premium", "verified", "scam", "fake", "birthday", "emoji_status_id", "avatar_path", "raw_meta_json"]
        vals = [meta_dict.get(k) for k in keys]
        
        idx_raw = keys.index("raw_meta_json")
        if isinstance(vals[idx_raw], dict):
            vals[idx_raw] = json.dumps(clean_for_json(vals[idx_raw]))

        placeholders = ", ".join(["?"] * len(keys))
        updates = ", ".join([f"{k} = excluded.{k}" for k in keys if k != "id"])
        
        sql = f"""
            INSERT INTO users_meta ({", ".join(keys)}) VALUES ({placeholders})
            ON CONFLICT(id) DO UPDATE SET {updates}, timestamp = CURRENT_TIMESTAMP
        """
        await self.db.execute(sql, vals)
        await self.db.commit()

    async def get_user_meta(self, user_id: str) -> Optional[dict]:
        async with self.db.execute("SELECT * FROM users_meta WHERE id = ?", (str(user_id),)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            res = dict(zip(cols, row))
            if res.get("raw_meta_json"):
                try:
                    res["raw_meta"] = json.loads(res["raw_meta_json"])
                except Exception:
                    res["raw_meta"] = {}
            return res

    async def save_chat_meta(self, chat_id: str, meta_dict: dict):
        keys = ["id", "title", "username", "type", "bio", "description", "photo_path", "linked_chat_id", "raw_meta_json"]
        vals = [meta_dict.get(k) for k in keys]
        
        idx_raw = keys.index("raw_meta_json")
        if isinstance(vals[idx_raw], dict):
            vals[idx_raw] = json.dumps(clean_for_json(vals[idx_raw]))

        placeholders = ", ".join(["?"] * len(keys))
        updates = ", ".join([f"{k} = excluded.{k}" for k in keys if k != "id"])
        
        sql = f"""
            INSERT INTO chats_meta ({", ".join(keys)}) VALUES ({placeholders})
            ON CONFLICT(id) DO UPDATE SET {updates}, timestamp = CURRENT_TIMESTAMP
        """
        await self.db.execute(sql, vals)
        await self.db.commit()

    async def get_chat_meta(self, chat_id: str) -> Optional[dict]:
        async with self.db.execute("SELECT * FROM chats_meta WHERE id = ?", (str(chat_id),)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            res = dict(zip(cols, row))
            if res.get("raw_meta_json"):
                try:
                    res["raw_meta"] = json.loads(res["raw_meta_json"])
                except Exception:
                    res["raw_meta"] = {}
            return res

    async def save_key_meta(self, key_value: str, provider: str, key_type: str = None, owner: str = None, status: str = "active", exhausted_at: int = None, last_used_at: int = None, models_json: str = None, raw_info_json: str = None):
        await self.db.execute("""
            INSERT INTO api_keys (key_value, provider, key_type, owner, status, exhausted_at, last_used_at, models_json, raw_info_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key_value) DO UPDATE SET
                status = excluded.status,
                exhausted_at = excluded.exhausted_at,
                last_used_at = excluded.last_used_at,
                models_json = COALESCE(excluded.models_json, models_json),
                raw_info_json = COALESCE(excluded.raw_info_json, raw_info_json),
                owner = COALESCE(excluded.owner, owner),
                key_type = COALESCE(excluded.key_type, key_type)
        """, (key_value, provider, key_type, owner, status, exhausted_at, last_used_at, models_json, raw_info_json))
        await self.db.commit()

    async def get_key_meta(self, key_value: str) -> Optional[dict]:
        async with self.db.execute("SELECT * FROM api_keys WHERE key_value = ?", (key_value,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))

    async def get_keys_by_provider(self, provider: str) -> list:
        async with self.db.execute("SELECT * FROM api_keys WHERE provider = ?", (provider,)) as cursor:
            rows = await cursor.fetchall()
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in rows]

    async def update_keys_status_by_owner(self, owner: str, status: str, exhausted_at: int = None):
        await self.db.execute(
            "UPDATE api_keys SET status = ?, exhausted_at = ? WHERE owner = ?",
            (status, exhausted_at, owner)
        )
        await self.db.commit()

    # --- CUSTOM TOOLS, TAGS & BLOCKS ---
    async def save_custom_tool(self, name: str, category: str, description: str, code: str, parameters_schema: str = None):
        await self.db.execute("""
            INSERT INTO custom_tools (name, category, description, code, parameters_schema)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                category = excluded.category,
                description = excluded.description,
                code = excluded.code,
                parameters_schema = COALESCE(excluded.parameters_schema, parameters_schema)
        """, (name, category, description, code, parameters_schema))
        await self.db.commit()

    async def get_custom_tool(self, name: str) -> Optional[dict]:
        async with self.db.execute("SELECT * FROM custom_tools WHERE name = ?", (name,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))

    async def get_all_custom_tools(self) -> list:
        async with self.db.execute("SELECT * FROM custom_tools") as cursor:
            rows = await cursor.fetchall()
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in rows]

    async def delete_custom_tool(self, name: str) -> bool:
        async with self.db.execute("SELECT 1 FROM custom_tools WHERE name = ?", (name,)) as cursor:
            exists = await cursor.fetchone()
        if not exists:
            return False
        await self.db.execute("DELETE FROM custom_tools WHERE name = ?", (name,))
        await self.db.commit()
        return True

    async def save_custom_tag_block(self, name: str, type_str: str, description: str, code: str):
        await self.db.execute("""
            INSERT INTO custom_tags_blocks (name, type, description, code)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                type = excluded.type,
                description = excluded.description,
                code = excluded.code
        """, (name, type_str, description, code))
        await self.db.commit()

    async def get_custom_tag_block(self, name: str) -> Optional[dict]:
        async with self.db.execute("SELECT * FROM custom_tags_blocks WHERE name = ?", (name,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))

    async def get_all_custom_tags_blocks(self) -> list:
        async with self.db.execute("SELECT * FROM custom_tags_blocks") as cursor:
            rows = await cursor.fetchall()
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in rows]

    async def delete_custom_tag_block(self, name: str) -> bool:
        async with self.db.execute("SELECT 1 FROM custom_tags_blocks WHERE name = ?", (name,)) as cursor:
            exists = await cursor.fetchone()
        if not exists:
            return False
        await self.db.execute("DELETE FROM custom_tags_blocks WHERE name = ?", (name,))
        await self.db.commit()
        return True

    # --- DYNAMIC USER RANKS (NEW) ---
    async def save_user_rank(self, user_id_or_name: str, rank: int, permissions_list: list = None):
        perms_str = json.dumps(permissions_list) if permissions_list else None
        await self.db.execute("""
            INSERT INTO user_ranks (user_id_or_name, rank, permissions_json)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id_or_name) DO UPDATE SET
                rank = excluded.rank,
                permissions_json = COALESCE(excluded.permissions_json, permissions_json),
                updated_at = CURRENT_TIMESTAMP
        """, (str(user_id_or_name), int(rank), perms_str))
        await self.db.commit()

    async def get_user_rank(self, user_id_or_name: str) -> Optional[dict]:
        async with self.db.execute("SELECT user_id_or_name, rank, permissions_json FROM user_ranks WHERE user_id_or_name = ?", (str(user_id_or_name),)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return {
                "user_id_or_name": row[0],
                "rank": row[1],
                "permissions": json.loads(row[2]) if row[2] else []
            }

    async def delete_user_rank(self, user_id_or_name: str) -> bool:
        async with self.db.execute("SELECT 1 FROM user_ranks WHERE user_id_or_name = ?", (str(user_id_or_name),)) as cursor:
            exists = await cursor.fetchone()
        if not exists:
            return False
        await self.db.execute("DELETE FROM user_ranks WHERE user_id_or_name = ?", (str(user_id_or_name),))
        await self.db.commit()
        return True

    # --- CUSTOM COMMANDS MANAGEMENT (NEW) ---
    async def save_custom_command(self, name: str, code: str, help_text: str = None, category: str = "general", parameters_schema: str = None):
        clean_name = name.lstrip("/").lower()
        await self.db.execute("""
            INSERT INTO custom_commands (name, help_text, category, code, parameters_schema)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                help_text = COALESCE(excluded.help_text, help_text),
                category = excluded.category,
                code = excluded.code,
                parameters_schema = COALESCE(excluded.parameters_schema, parameters_schema)
        """, (clean_name, help_text, category, code, parameters_schema))
        await self.db.commit()

    async def get_custom_command(self, name: str) -> Optional[dict]:
        clean_name = name.lstrip("/").lower()
        async with self.db.execute("SELECT * FROM custom_commands WHERE name = ?", (clean_name,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))

    async def get_all_custom_commands(self) -> list:
        async with self.db.execute("SELECT * FROM custom_commands") as cursor:
            rows = await cursor.fetchall()
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in rows]

    async def delete_custom_command(self, name: str) -> bool:
        clean_name = name.lstrip("/").lower()
        async with self.db.execute("SELECT 1 FROM custom_commands WHERE name = ?", (clean_name,)) as cursor:
            exists = await cursor.fetchone()
        if not exists:
            return False
        await self.db.execute("DELETE FROM custom_commands WHERE name = ?", (clean_name,))
        await self.db.commit()
        return True

    # --- CUSTOM SERVICES MANAGEMENT (NEW) ---
    async def save_custom_service(self, name: str, code: str, description: str = None, status: str = "stopped"):
        await self.db.execute("""
            INSERT INTO custom_services (name, description, code, status)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                description = COALESCE(excluded.description, description),
                code = excluded.code,
                status = excluded.status
        """, (name, description, code, status))
        await self.db.commit()

    async def get_custom_service(self, name: str) -> Optional[dict]:
        async with self.db.execute("SELECT * FROM custom_services WHERE name = ?", (name,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))

    async def get_all_custom_services(self) -> list:
        async with self.db.execute("SELECT * FROM custom_services") as cursor:
            rows = await cursor.fetchall()
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in rows]

    async def delete_custom_service(self, name: str) -> bool:
        async with self.db.execute("SELECT 1 FROM custom_services WHERE name = ?", (name,)) as cursor:
            exists = await cursor.fetchone()
        if not exists:
            return False
        await self.db.execute("DELETE FROM custom_services WHERE name = ?", (name,))
        await self.db.commit()
        return True

    # --- CUSTOM CRON JOBS MANAGEMENT (NEW) ---
    async def save_custom_cron_job(self, name: str, schedule_spec: str, code: str, description: str = None, status: str = "active"):
        await self.db.execute("""
            INSERT INTO custom_cron_jobs (name, schedule_spec, description, code, status)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                schedule_spec = excluded.schedule_spec,
                description = COALESCE(excluded.description, description),
                code = excluded.code,
                status = excluded.status
        """, (name, schedule_spec, description, code, status))
        await self.db.commit()

    async def get_custom_cron_job(self, name: str) -> Optional[dict]:
        async with self.db.execute("SELECT * FROM custom_cron_jobs WHERE name = ?", (name,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cursor.description]
            return dict(zip(cols, row))

    async def get_all_custom_cron_jobs(self) -> list:
        async with self.db.execute("SELECT * FROM custom_cron_jobs") as cursor:
            rows = await cursor.fetchall()
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in rows]

    async def update_cron_last_run(self, name: str, timestamp_int: int):
        await self.db.execute("UPDATE custom_cron_jobs SET last_run = ? WHERE name = ?", (timestamp_int, name))
        await self.db.commit()

    async def delete_custom_cron_job(self, name: str) -> bool:
        async with self.db.execute("SELECT 1 FROM custom_cron_jobs WHERE name = ?", (name,)) as cursor:
            exists = await cursor.fetchone()
        if not exists:
            return False
        await self.db.execute("DELETE FROM custom_cron_jobs WHERE name = ?", (name,))
        await self.db.commit()
        return True

    # --- SETTINGS & SITES ---
    async def get_all_settings(self) -> dict:
        async with self.db.execute("SELECT key, value FROM settings") as cursor:
            rows = await cursor.fetchall()
            return {row[0]: row[1] for row in rows}

    async def save_setting(self, key: str, value: Any):
        val_str = json.dumps(value) if not isinstance(value, str) else value
        await self.db.execute("""
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (key, val_str))
        await self.db.commit()

    async def delete_setting(self, key: str):
        await self.db.execute("DELETE FROM settings WHERE key = ?", (key,))
        await self.db.commit()

    async def save_dynamic_site(self, name: str, config_dict: dict, modules_list: list, expires_at: int = None, status: str = 'active'):
        created_at = int(time.time())
        config_str = json.dumps(config_dict, ensure_ascii=False)
        modules_str = json.dumps(modules_list, ensure_ascii=False)
        await self.db.execute("""
            INSERT INTO dynamic_sites (name, status, created_at, expires_at, config_json, modules_json)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                status = excluded.status,
                expires_at = COALESCE(excluded.expires_at, expires_at),
                config_json = excluded.config_json,
                modules_json = excluded.modules_json
        """, (name, status, created_at, expires_at, config_str, modules_str))
        await self.db.commit()

    async def get_dynamic_site(self, name: str) -> Optional[dict]:
        async with self.db.execute("SELECT name, status, created_at, expires_at, config_json, modules_json FROM dynamic_sites WHERE name = ?", (name,)) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return {
                "name": row[0],
                "status": row[1],
                "created_at": row[2],
                "expires_at": row[3],
                "config_json": row[4],
                "modules_json": row[5]
            }

    async def get_all_dynamic_sites(self) -> list:
        async with self.db.execute("SELECT name, status, created_at, expires_at, config_json, modules_json FROM dynamic_sites") as cursor:
            rows = await cursor.fetchall()
            return [{
                "name": r[0],
                "status": r[1],
                "created_at": r[2],
                "expires_at": r[3],
                "config_json": r[4],
                "modules_json": r[5]
            } for r in rows]

    async def delete_dynamic_site(self, name: str) -> bool:
        async with self.db.execute("SELECT 1 FROM dynamic_sites WHERE name = ?", (name,)) as cursor:
            exists = await cursor.fetchone()
        if not exists:
            return False
        await self.db.execute("DELETE FROM dynamic_sites WHERE name = ?", (name,))
        await self.db.commit()
        return True

    async def commit(self):
        """Commits the current transaction on the active aiosqlite connection."""
        if self.db:
            await self.db.commit()

    async def close(self):
        if self.db:
            await self.db.close()
            logger.info("DB connection successfully closed.")
