# core/command_manager.py
import os
import sys
import json
import re
import time
import shlex
import asyncio
import logging
import inspect
from typing import Dict, Any, Optional, List, Tuple, Union, Callable

import config
from permission_manager import permission_manager, RankLevel
from registry import registry, tag_block_registry, compile_custom_tool
from service_manager import service_manager
from utils import safe_serialize, matches_filter

logger = logging.getLogger("CommandManager")


class CLIArgs:
    """Parsed CLI arguments data structure."""
    def __init__(self, raw_cmd: str, command_name: str, positional: List[str], flags: Dict[str, Any], raw_tail: str):
        self.raw_cmd = raw_cmd
        self.command_name = command_name.lower().lstrip("/")
        self.positional = positional
        self.flags = flags
        self.raw_tail = raw_tail

    def has_flag(self, *flag_names: str) -> bool:
        """Checks if any of the given flag names exist in parsed flags."""
        for fn in flag_names:
            clean_fn = fn.lstrip("-").lower()
            if clean_fn in self.flags:
                return True
        return False

    def get_flag(self, flag_name: str, default: Any = None) -> Any:
        """Returns flag value or default."""
        clean_fn = flag_name.lstrip("-").lower()
        return self.flags.get(clean_fn, default)


def parse_cli_command(text: str) -> Optional[CLIArgs]:
    """
    Parses a command string into structured CLI arguments, flags, and tail parameters.
    Supports quotes, long flags (--flag, --key=val), short flags (-f, -abc), and positional args.
    """
    if not text or not text.strip().startswith("/"):
        return None

    text = text.strip()
    parts = text.split(maxsplit=1)
    cmd_name = parts[0][1:]
    
    if "@" in cmd_name:
        cmd_name = cmd_name.split("@")[0]

    tail = parts[1] if len(parts) > 1 else ""

    try:
        tokens = shlex.split(tail)
    except Exception:
        tokens = tail.split()

    positional = []
    flags = {}

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.startswith("--"):
            if "=" in tok:
                k, v = tok[2:].split("=", 1)
                flags[k.lower()] = v
            else:
                k = tok[2:].lower()
                if idx + 1 < len(tokens) and not tokens[idx + 1].startswith("-"):
                    flags[k] = tokens[idx + 1]
                    idx += 1
                else:
                    flags[k] = True
        elif tok.startswith("-") and len(tok) > 1 and not tok[1].isdigit():
            short_flags = tok[1:]
            for char in short_flags:
                flags[char.lower()] = True
        else:
            positional.append(tok)
        idx += 1

    return CLIArgs(
        raw_cmd=text,
        command_name=cmd_name,
        positional=positional,
        flags=flags,
        raw_tail=tail
    )


class CommandManager:
    """
    Central Command Router managing built-in and dynamic custom commands,
    CLI parsing, pipeline execution operators, active generation cancellation,
    and granular permissions validation.
    """
    def __init__(self, db_manager=None, client_instance=None, ai_manager_instance=None):
        self.db = db_manager
        self.client = client_instance
        self.ai_manager = ai_manager_instance
        self._active_tasks: Dict[int, Dict[str, Any]] = {}
        self._handlers: Dict[str, Callable] = {}
        self._linked_chats_cache: Dict[str, Optional[int]] = {}
        self._register_builtin_handlers()

    def bind_core_references(self, db_manager, client_instance, ai_manager_instance):
        """Binds core references required for execution context."""
        self.db = db_manager
        self.client = client_instance
        self.ai_manager = ai_manager_instance

    def register_generation_task(self, chat_id: int, task: asyncio.Task, user_id: int = None):
        """Tracks active AI generation task and its triggering user_id for cancellation rules."""
        self._active_tasks[int(chat_id)] = {
            "task": task,
            "user_id": user_id
        }

    def unregister_generation_task(self, chat_id: int):
        """Unregisters active AI generation task upon completion."""
        self._active_tasks.pop(int(chat_id), None)

    @staticmethod
    def _ids_match(id1: Any, id2: Any) -> bool:
        """Matches two Telegram entity IDs regardless of -100 prefix, string vs int type."""
        if id1 is None or id2 is None:
            return False
        s1 = str(id1).strip()
        s2 = str(id2).strip()
        if not s1 or not s2:
            return False
        if s1 == s2:
            return True
        clean1 = s1
        if clean1.startswith("-100"): clean1 = clean1[4:]
        elif clean1.startswith("-"): clean1 = clean1[1:]

        clean2 = s2
        if clean2.startswith("-100"): clean2 = clean2[4:]
        elif clean2.startswith("-"): clean2 = clean2[1:]

        return clean1 == clean2 and clean1 != ""

    async def get_linked_chat_id(self, chat_id: Union[int, str]) -> Optional[int]:
        """Resolves linked discussion/broadcast channel ID for a chat."""
        cid_str = str(chat_id).strip()
        if cid_str in self._linked_chats_cache:
            return self._linked_chats_cache[cid_str]

        linked_id = None
        if self.db:
            try:
                meta = await self.db.get_chat_meta(cid_str)
                if meta and meta.get("linked_chat_id"):
                    linked_id = meta["linked_chat_id"]
            except Exception:
                pass

        if not linked_id and self.client:
            try:
                from telethon.tl.functions.channels import GetFullChannelRequest
                target = int(cid_str) if cid_str.lstrip("-").isdigit() else cid_str
                full = await self.client(GetFullChannelRequest(channel=target))
                if full and hasattr(full, "full_chat"):
                    linked_id = getattr(full.full_chat, "linked_chat_id", None)
            except Exception:
                pass

        self._linked_chats_cache[cid_str] = linked_id
        return linked_id

    async def is_chat_admin(self, chat_id: Union[int, str], user_id: Union[int, str] = None, event: Any = None) -> bool:
        """
        Validates if user_id is an administrator in chat_id.
        Accurately distinguishes true anonymous admins (who send as the group itself)
        and linked channel admins from arbitrary users sending as their own channels.
        """
        if not chat_id:
            return False

        cid_str = str(chat_id).strip()
        is_group_or_channel = (
            cid_str.startswith("-") or
            getattr(event, "is_group", False) or
            getattr(event, "is_channel", False)
        )

        msg = getattr(event, "message", None) if event else None

        # 1. Anonymous admin posting on behalf of the group itself
        # Telegram servers strictly restrict posting as the group itself to admins with 'anonymous' right.
        if is_group_or_channel:
            if user_id is not None and self._ids_match(user_id, chat_id):
                return True
            if msg:
                from_id = getattr(msg, "from_id", None)
                if from_id is None:
                    return True
                ch_id = getattr(from_id, "channel_id", None)
                if ch_id is not None and self._ids_match(ch_id, chat_id):
                    return True

        # 2. Check if posting on behalf of the official linked channel
        if is_group_or_channel:
            linked_id = await self.get_linked_chat_id(chat_id)
            if linked_id:
                if user_id is not None and self._ids_match(user_id, linked_id):
                    return True
                if msg:
                    from_id = getattr(msg, "from_id", None)
                    if from_id:
                        ch_id = getattr(from_id, "channel_id", None)
                        if ch_id is not None and self._ids_match(ch_id, linked_id):
                            return True
                    fwd = getattr(msg, "fwd_from", None)
                    if fwd:
                        fwd_peer = getattr(fwd, "from_id", None) or getattr(fwd, "saved_from_peer", None)
                        if fwd_peer:
                            fwd_ch = getattr(fwd_peer, "channel_id", None)
                            if fwd_ch is not None and self._ids_match(fwd_ch, linked_id):
                                return True

        # 3. Regular user permission check via Telegram client
        if self.client and user_id is not None:
            try:
                target = int(cid_str) if cid_str.lstrip("-").isdigit() else cid_str
                user = int(str(user_id).strip()) if str(user_id).strip().lstrip("-").isdigit() else user_id
                perm = await self.client.get_permissions(target, user)
                if getattr(perm, "is_admin", False) or getattr(perm, "is_creator", False):
                    return True
            except Exception:
                pass

        return False

    async def cancel_generation(self, chat_id: int, user_id: int = None, purge: bool = False, force: bool = False, event: Any = None) -> Tuple[bool, str]:
        """Cancels active AI generation task with granular ownership & permission checks."""
        cid = int(chat_id)
        task_data = self._active_tasks.get(cid)
        if not task_data:
            return False, "No active AI generation running for this chat."

        task_user_id = task_data.get("user_id")
        task = task_data.get("task")

        if user_id and not force and task_user_id and not self._ids_match(user_id, task_user_id):
            is_bot_admin = await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN)
            is_chat_admin = await self.is_chat_admin(cid, user_id, event=event)

            if not is_bot_admin and not is_chat_admin:
                return False, "Permission denied: You can only stop your own generation or must be a chat/bot admin."

        canceled = False
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            canceled = True

        self._active_tasks.pop(cid, None)

        if purge and self.db:
            try:
                async with self.db.db.execute(
                    "DELETE FROM messages WHERE chat_id = ? AND role = 'model' ORDER BY id DESC LIMIT 1",
                    (str(cid),)
                ) :
                    pass
                await self.db.db.commit()
            except Exception as e:
                logger.error(f"Error purging uncommitted message for chat {cid}: {str(e)}")

        return canceled, "Active AI generation stopped."

    def _register_builtin_handlers(self):
        """Registers all built-in command handlers."""
        self._handlers["q"] = self._cmd_q
        self._handlers["stop"] = self._cmd_stop
        self._handlers["zapoi"] = self._cmd_stop
        self._handlers["unzapoi"] = self._cmd_stop
        self._handlers["send"] = self._cmd_send
        self._handlers["clear"] = self._cmd_clear
        self._handlers["delmsg"] = self._cmd_delmsg
        self._handlers["deletemsg"] = self._cmd_delmsg
        self._handlers["editmsg"] = self._cmd_editmsg
        self._handlers["admin"] = self._cmd_admin
        self._handlers["config"] = self._cmd_config
        self._handlers["prompt"] = self._cmd_prompt
        self._handlers["shell"] = self._cmd_shell
        self._handlers["telegram"] = self._cmd_telegram
        self._handlers["run"] = self._cmd_run
        self._handlers["sql"] = self._cmd_sql
        self._handlers["request"] = self._cmd_request
        self._handlers["log"] = self._cmd_log
        self._handlers["cleanup"] = self._cmd_cleanup
        self._handlers["thinking"] = self._cmd_thinking
        self._handlers["help"] = self._cmd_help
        self._handlers["message"] = self._cmd_message
        self._handlers["msg"] = self._cmd_message

        # Element Manager Commands
        self._handlers["command"] = self._cmd_element_command
        self._handlers["tool"] = self._cmd_element_tool
        self._handlers["tag"] = self._cmd_element_tag
        self._handlers["service"] = self._cmd_element_service
        self._handlers["cron"] = self._cmd_element_cron
        self._handlers["timer"] = self._cmd_element_timer
        self._handlers["trigger"] = self._cmd_element_trigger

    async def execute_pipeline(self, pipeline_text: str, user_id: int, chat_id: int, event=None) -> Optional[str]:
        """
        Executes a chain of commands or pipeline stages with operators (; , &&, ||, |).
        Pipes stdout/result from one stage as input/parameter to the next stage when '|' is used.
        Returns None for unrecognized commands to silently ignore external bot commands.
        """
        stages = re.split(r'(\s*(?:&&|\|\||\||;)\s*(?=/))', pipeline_text)
        
        last_result = ""
        last_success = True

        idx = 0
        while idx < len(stages):
            stage_cmd = stages[idx].strip()
            if not stage_cmd:
                idx += 1
                continue

            if stage_cmd in [";", "&&", "||", "|"]:
                op = stage_cmd
                idx += 1
                if idx >= len(stages):
                    break
                next_cmd = stages[idx].strip()

                if op == "&&" and not last_success:
                    idx += 1
                    continue
                if op == "||" and last_success:
                    idx += 1
                    continue
                if op == "|":
                    next_cmd = f"{next_cmd} {last_result.strip()}"

                stage_cmd = next_cmd

            if stage_cmd.startswith("/"):
                res = await self.execute_single_command(stage_cmd, user_id, chat_id, event)
                if res is None:
                    return None
            else:
                res = stage_cmd

            last_result = str(res) if res is not None else ""
            last_success = not (last_result.startswith("Error:") or "Permission denied" in last_result)
            idx += 1

        return last_result if last_result else None

    async def execute_single_command(self, text: str, user_id: int, chat_id: int, event=None) -> Optional[str]:
        """
        Parses and executes a single command string.
        Returns None if command is unknown to silently ignore commands intended for other Telegram bots.
        """
        cli_args = parse_cli_command(text)
        if not cli_args:
            return None

        cmd_name = cli_args.command_name

        if cmd_name in self._handlers:
            handler = self._handlers[cmd_name]
            return await handler(cli_args, user_id, chat_id, event)

        if self.db:
            try:
                custom_cmd = await self.db.get_custom_command(cmd_name)
                if custom_cmd:
                    code = custom_cmd["code"]
                    compiled_func = compile_custom_tool(cmd_name, code)
                    if inspect.iscoroutinefunction(compiled_func):
                        res = await compiled_func(cli_args=cli_args, user_id=user_id, chat_id=chat_id, event=event)
                    else:
                        res = compiled_func(cli_args=cli_args, user_id=user_id, chat_id=chat_id, event=event)
                    return str(res) if res is not None else ""
            except Exception as e:
                return f"Error executing custom command /{cmd_name}: {str(e)}"

        return None

    # --- USER COMMAND HANDLERS ---
    async def _cmd_q(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Quiet Send command (/q). Sends text without triggering AI generation."""
        no_save = args.has_flag("no-save", "n")
        msg_text = args.raw_tail

        for f in ["--no-save", "-n"]:
            msg_text = msg_text.replace(f, "").strip()

        if not msg_text:
            return "Usage: /q [--no-save / -n] [message text]"

        if self.db and not no_save:
            await self.db.save_message(str(chat_id), "user", msg_text, msg_id=getattr(event.message, "id", None) if event else None)

        return "Quiet message recorded (No AI trigger fired)."

    async def _cmd_stop(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Stop Generation command (/stop). Stops active AI generation task."""
        purge = args.has_flag("purge", "p")
        success, msg = await self.cancel_generation(chat_id, user_id=user_id, purge=purge, event=event)
        if success and purge:
            msg += " Uncommitted output purged."
        return msg

    async def _cmd_send(self, args: CLIArgs, user_id: int, chat_id: int, event) -> Optional[str]:
        """Instant Send command (/send). Cancels active generation and starts fresh query."""
        drop_previous = args.has_flag("drop-previous", "d")
        
        success, msg = await self.cancel_generation(chat_id, user_id=user_id, purge=drop_previous, event=event)
        if not success and "Permission denied" in msg:
            return f"Error: {msg}"

        msg_text = args.raw_tail
        for f in ["--drop-previous", "-d"]:
            msg_text = msg_text.replace(f, "").strip()

        if self.ai_manager:
            trigger_id = getattr(event.message, "id", None) if event else None
            asyncio.create_task(self.ai_manager.handle_query(str(chat_id), event.input_chat if event else None, trigger_msg_id=trigger_id))
            return None

        return "Error: AI Manager is not bound."

    async def _cmd_clear(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Clear chat context history (/clear [chat_id/@username])."""
        target_chat = str(chat_id)
        if args.positional:
            target_chat = args.positional[0]

        is_bot_admin = await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN)
        
        is_target_different = not self._ids_match(target_chat, chat_id)
        is_group_or_channel = (
            str(target_chat).startswith("-") or
            str(chat_id).startswith("-") or
            getattr(event, "is_group", False) or
            getattr(event, "is_channel", False)
        )

        if not is_bot_admin:
            if is_target_different or is_group_or_channel:
                is_chat_admin = await self.is_chat_admin(target_chat, user_id, event=event)
                if not is_chat_admin:
                    is_participant = False
                    if self.client:
                        try:
                            perm = await self.client.get_permissions(target_chat, user_id)
                            if getattr(perm, "is_admin", False) or getattr(perm, "is_creator", False):
                                is_chat_admin = True
                            elif not is_group_or_channel and getattr(perm, "participant", False):
                                is_participant = True
                        except Exception:
                            pass

                    if not is_chat_admin and not is_participant:
                        if is_group_or_channel:
                            return f"Permission denied: You must be a chat/bot admin to clear context history in group {target_chat}."
                        return f"Permission denied: You are not a participant or admin in chat {target_chat}."

        if self.db:
            await self.db.clear_chat_history(target_chat)
            return f"Context history for chat {target_chat} cleared successfully."

        return "Error: Database is not initialized."

    async def _cmd_delmsg(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Delete message from context history (/delmsg [msg_id] [chat_id])."""
        target_msg_id = None
        target_chat_id = str(chat_id)

        if event and event.message and event.message.is_reply:
            target_msg_id = event.message.reply_to.reply_to_msg_id
            if args.positional:
                target_chat_id = args.positional[0]
        elif args.positional:
            try:
                target_msg_id = int(args.positional[0])
                if len(args.positional) > 1:
                    target_chat_id = args.positional[1]
            except ValueError:
                return "Error: Invalid message ID specified."

        if not target_msg_id:
            return "Usage: Reply to a message with /delmsg or specify /delmsg [msg_id] [chat_id]"

        is_bot_admin = await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN)

        if self.db:
            async with self.db.db.execute(
                "SELECT role, text FROM messages WHERE chat_id = ? AND msg_id = ? LIMIT 1",
                (target_chat_id, target_msg_id)
            ) as cursor:
                row = await cursor.fetchone()

            if not row:
                return f"Error: Message #{target_msg_id} not found in database history for chat {target_chat_id}."

            msg_role, msg_text = row
            msg_meta = await self.db.get_msg_meta(target_chat_id, target_msg_id)

            is_own_content = False

            if msg_role == "user":
                if msg_meta and msg_meta.get("raw_meta"):
                    sender_data = msg_meta["raw_meta"].get("to_dict_raw", {})
                    sender_from = sender_data.get("from_id")
                    target_sender_id = None
                    if isinstance(sender_from, dict):
                        target_sender_id = sender_from.get("user_id") or sender_from.get("channel_id") or sender_from.get("chat_id")
                    elif sender_from is not None:
                        target_sender_id = str(sender_from)

                    if target_sender_id is not None and self._ids_match(target_sender_id, user_id):
                        is_own_content = True
            elif msg_role == "model":
                if msg_meta and msg_meta.get("meta_text"):
                    meta_text = msg_meta["meta_text"]
                    clean_u = str(user_id).replace("-100", "").replace("-", "")
                    if f"[ID: {user_id}]" in meta_text or f"user_id={user_id}" in meta_text or (clean_u and (f"[ID: {clean_u}]" in meta_text or f"user_id={clean_u}" in meta_text)):
                        is_own_content = True

            if not is_own_content and not is_bot_admin:
                is_chat_admin = await self.is_chat_admin(target_chat_id, user_id, event=event)

                if not is_chat_admin:
                    return "Permission denied: You can only delete your own content or must be a chat/bot admin."

            deleted = await self.db.delete_single_message(target_chat_id, target_msg_id)
            if deleted:
                return f"Message #{target_msg_id} deleted from context history for chat {target_chat_id}."
            return f"Error deleting message #{target_msg_id}."

        return "Error: Database is not initialized."

    async def _cmd_editmsg(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Edit message in context history (/editmsg [msg_id] <new_text>)."""
        target_msg_id = None
        target_chat_id = str(chat_id)
        new_text = ""

        if event and event.message and event.message.is_reply:
            target_msg_id = event.message.reply_to.reply_to_msg_id
            new_text = args.raw_tail
        elif args.positional:
            try:
                target_msg_id = int(args.positional[0])
                parts = args.raw_tail.split(maxsplit=1)
                new_text = parts[1] if len(parts) > 1 else ""
            except ValueError:
                return "Error: Invalid message ID specified."

        if not target_msg_id or not new_text:
            return "Usage: Reply to a message with /editmsg <new_text> or specify /editmsg [msg_id] <new_text>"

        is_bot_admin = await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN)

        if self.db:
            async with self.db.db.execute(
                "SELECT role, text FROM messages WHERE chat_id = ? AND msg_id = ? LIMIT 1",
                (target_chat_id, target_msg_id)
            ) as cursor:
                row = await cursor.fetchone()

            if not row:
                return f"Error: Message #{target_msg_id} not found in database history for chat {target_chat_id}."

            msg_role, orig_text = row
            msg_meta = await self.db.get_msg_meta(target_chat_id, target_msg_id)

            is_own_content = False

            if msg_role == "user":
                if msg_meta and msg_meta.get("raw_meta"):
                    sender_data = msg_meta["raw_meta"].get("to_dict_raw", {})
                    sender_from = sender_data.get("from_id")
                    target_sender_id = None
                    if isinstance(sender_from, dict):
                        target_sender_id = sender_from.get("user_id") or sender_from.get("channel_id") or sender_from.get("chat_id")
                    elif sender_from is not None:
                        target_sender_id = str(sender_from)

                    if target_sender_id is not None and self._ids_match(target_sender_id, user_id):
                        is_own_content = True
            elif msg_role == "model":
                if msg_meta and msg_meta.get("meta_text"):
                    meta_text = msg_meta["meta_text"]
                    clean_u = str(user_id).replace("-100", "").replace("-", "")
                    if f"[ID: {user_id}]" in meta_text or f"user_id={user_id}" in meta_text or (clean_u and (f"[ID: {clean_u}]" in meta_text or f"user_id={clean_u}" in meta_text)):
                        is_own_content = True

            if not is_own_content and not is_bot_admin:
                is_chat_admin = await self.is_chat_admin(target_chat_id, user_id, event=event)

                if not is_chat_admin:
                    return "Permission denied: You can only edit your own content or must be a chat/bot admin."

            await self.db.update_message_text(target_chat_id, target_msg_id, new_text)
            return f"Message #{target_msg_id} text in context updated for chat {target_chat_id}."

        return "Error: Database is not initialized."

    async def _cmd_message(self, args: CLIArgs, user_id: int, chat_id: int, event) -> Optional[str]:
        """Message command (/message or /msg). Delivers text with optional embedded XML tags."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied. Required rank: ADMIN (80+)."

        msg_text = args.raw_tail
        if not msg_text:
            return "Usage: /message <text_or_xml_action_tags>"

        target_reply_id = getattr(event.message, "id", None) if event else None

        if self.ai_manager and hasattr(self.ai_manager, "executor"):
            _, _ = await self.ai_manager.executor.execute_response(msg_text, event.input_chat if event else None, target_reply_id, str(chat_id))
            return None
        elif self.client:
            from utils import safe_telegram_html, send_message_safe
            formatted = safe_telegram_html(msg_text)
            await send_message_safe(self.client, chat_id, formatted, parse_mode="html", reply_to=target_reply_id)
            return None
        return "Error: Client is not initialized."

    async def _cmd_help(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Help command (/help). Displays available user and admin commands."""
        query = args.positional[0].lower() if args.positional else "all"

        user_cmds = [
            "/q [--no-save/-n] [text] — Send message without triggering AI response",
            "/stop [--purge/-p] — Stop active AI generation in current chat",
            "/send [--drop-previous/-d] [text] — Instant query to AI, resetting previous task",
            "/clear [chat_id/@username] — Clear chat context history",
            "/delmsg [msg_id] [chat_id] — Delete message from context history",
            "/editmsg [msg_id] <new_text> — Edit message text in context history",
            "/help [all/user/admin/command/category] — Display help catalog"
        ]

        admin_cmds = [
            "/admin [set/reset/info] [user_id/@username] [rank] — Manage user ranks & permissions",
            "/config [get/set/list/keys/reset_keys] [key] [value] — Inspect/update configuration or key pool",
            "/prompt [filename] [replace/insert_after/insert_before/delete] [pattern] [text] — Edit prompt files",
            "/message [text_with_xml_tags] — Execute XML action tags and deliver text",
            "/shell [command] — Execute bash/shell command in sandbox",
            "/telegram [method] [args_json] — Execute Telethon or raw TL action",
            "/run [code/file.py] — Execute Python script, attached .py file, or reply to .py file",
            "/sql [query] — Execute raw SQL query",
            "/request [method] [url] [json_data] — Send HTTP request",
            "/log [get/set] [lines/category/level] — Read or adjust log settings",
            "/cleanup [--dry-run/-n] [stats] — Clean old/unused media caches on disk and prune DB refs",
            "/thinking [status/list/set/reset/rules] [mode] [--global] — Manage thinking modes & switching rules",
            "/command /tool /tag /service /cron /timer /trigger — Manage system elements"
        ]

        is_admin = await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN)

        if query == "user":
            return "=== User Commands ===\n" + "\n".join(user_cmds)
        elif query == "admin" and is_admin:
            return "=== Admin Commands ===\n" + "\n".join(admin_cmds)
        elif query != "all":
            clean_cmd = query.lstrip("/")
            if clean_cmd in self._handlers:
                handler = self._handlers[clean_cmd]
                doc = getattr(handler, "__doc__", "No description available.")
                return f"=== Help for /{clean_cmd} ===\n{doc}"

            if self.db:
                custom_cmd = await self.db.get_custom_command(clean_cmd)
                if custom_cmd:
                    return f"=== Help for /{clean_cmd} (Custom) ===\nCategory: {custom_cmd['category']}\nHelp: {custom_cmd['help_text']}"

            return f"Command /{clean_cmd} not found in the help catalog."
        else:
            res = ["=== Baziliksina Commands Catalog ===", "\n--- User Commands ---"]
            res.extend(user_cmds)
            if is_admin:
                res.append("\n--- Admin Commands ---")
                res.extend(admin_cmds)
            return "\n".join(res)

    # --- ADMIN COMMAND HANDLERS ---
    async def _cmd_admin(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Admin rank manager command (/admin)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied. Required rank: ADMIN (80+)."

        if not args.positional:
            return "Usage: /admin [set/reset/info] [user_id/@username] [rank_number] [perms_json]"

        action = args.positional[0].lower()
        target_user = args.positional[1] if len(args.positional) > 1 else str(user_id)

        if action == "info":
            info = await permission_manager.get_user_rank_info(target_user)
            return f"Rank Info for '{target_user}':\n- Numerical Rank: {info['rank']}\n- Source: {info['source']}\n- Permissions: {info['permissions']}"

        elif action == "set":
            if len(args.positional) < 3:
                return "Usage: /admin set [user_id/@username] [rank_number] [perms_json]"
            try:
                new_rank = int(args.positional[2])
            except ValueError:
                return "Error: rank_number must be an integer (e.g. 80 for ADMIN, 50 for PRIORITY)."

            perms_list = None
            if len(args.positional) > 3:
                try: perms_list = json.loads(args.positional[3])
                except Exception: perms_list = [args.positional[3]]

            can_do, msg = await permission_manager.can_promote_or_demote(user_id, target_user, new_rank)
            if not can_do:
                return f"Error: {msg}"

            if self.db:
                await self.db.save_user_rank(target_user, new_rank, perms_list)
                return f"Success. Rank for '{target_user}' set to {new_rank}."

        elif action == "reset":
            if self.db:
                await self.db.delete_user_rank(target_user)
                return f"Success. Rank for '{target_user}' reset to default."

        return "Error: Invalid admin action. Choose 'set', 'reset', or 'info'."

    async def _cmd_config(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Config manager command (/config)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."

        if not args.positional:
            return "Usage: /config [get/set/list/keys/reset_keys] [key] [value]"

        action = args.positional[0].lower()
        if action in ["keys", "pool"]:
            if self.ai_manager and hasattr(self.ai_manager, "key_manager"):
                st = self.ai_manager.key_manager.get_pool_status()
                lines = [
                    "=== Gemini Key Pool Status ===",
                    f"- Total Keys: {st['total_keys']}",
                    f"- Active Ready: {st['active_ready_keys']}",
                    f"- On Cooldown: {st['cooldown_keys']}",
                    f"- Current Key: #{st['current_key_index']} (Acc #{st['current_account_index']}, Proj #{st['current_project_index']})",
                    f"- Current Model: {st['current_model']}",
                    f"- Rolling 60s Tokens (TPM): {st['current_key_60s_tokens']}",
                    f"- Rolling 60s Requests (RPM): {st['current_key_60s_requests']}",
                    f"- Valid Models: {', '.join(st['valid_models'])}",
                    f"- Consecutive 429: {st['consecutive_429']}"
                ]
                return "\n".join(lines)
            return "Error: AI Manager / Key Manager not bound."
        elif action in ["reset_keys", "reset_cooldowns"]:
            if self.ai_manager and hasattr(self.ai_manager, "key_manager"):
                cnt = self.ai_manager.key_manager.reset_all_cooldowns()
                return f"Success. Reset all {cnt} key/model cooldowns in pool."
            return "Error: AI Manager / Key Manager not bound."
        if action == "get" and len(args.positional) > 1:
            key = args.positional[1].upper()
            val = getattr(config, key, "Not Found")
            return f"Config '{key}': {val}"
        elif action == "set" and len(args.positional) > 2:
            key = args.positional[1].upper()
            val_str = args.positional[2]
            try: parsed_val = json.loads(val_str)
            except Exception: parsed_val = val_str

            setattr(config, key, parsed_val)
            if self.db:
                await self.db.save_setting(key, parsed_val)
            return f"Success. Config '{key}' updated to: {parsed_val}"
        elif action == "list":
            return f"Total active config parameters: {len(dir(config))}"

        return "Usage: /config [get/set/list] [key] [value]"

    async def _cmd_prompt(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Prompt file contextual editor command (/prompt)."""
        if not permission_manager.can_ai_perform("TAGS", "EDIT") and not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."

        if len(args.positional) < 2:
            return "Usage: /prompt [filename] [replace/insert_after/insert_before/delete] [pattern] [new_text]"

        filename = args.positional[0]
        operation = args.positional[1].lower()

        if not filename.endswith(".txt") or "/" in filename or "\\" in filename:
            return "Error: Invalid prompt filename."

        file_path = config.BASE_DIR / "config" / filename
        if not file_path.exists():
            return f"Error: Prompt file '{filename}' not found."

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            pattern = args.positional[2] if len(args.positional) > 2 else ""
            new_text = args.positional[3] if len(args.positional) > 3 else ""

            if operation == "replace":
                updated = re.sub(pattern, new_text, content)
            elif operation == "insert_after":
                updated = re.sub(rf"({re.escape(pattern)})", rf"\1\n{new_text}", content)
            elif operation == "insert_before":
                updated = re.sub(rf"({re.escape(pattern)})", rf"{new_text}\n\1", content)
            elif operation == "delete":
                updated = re.sub(pattern, "", content)
            else:
                return "Error: Unknown operation. Choose replace, insert_after, insert_before, delete."

            with open(file_path, "w", encoding="utf-8") as f:
                f.write(updated)

            return f"Success. Prompt file '{filename}' updated via operation '{operation}'."
        except Exception as e:
            return f"Error editing prompt file: {str(e)}"

    async def _cmd_shell(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Shell execution command (/shell)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        cmd_str = args.raw_tail
        if not cmd_str:
            return "Usage: /shell [command]"
        from tools import run_sandboxed_command
        return await run_sandboxed_command(command=cmd_str)

    async def _cmd_telegram(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Telegram action command (/telegram)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        if not args.positional:
            return "Usage: /telegram [method_name] [args_json]"
        method = args.positional[0]
        args_json = args.positional[1] if len(args.positional) > 1 else "{}"
        from tools import execute_telegram_action
        return await execute_telegram_action(method_name=method, args_json=args_json)

    async def _cmd_run(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Python execution command (/run). Supports direct code, attached .py file, reply to a .py file, or workspace file name."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        code_str = args.raw_tail

        msg = getattr(event, "message", None) if event else None

        target_msg_with_file = None
        if msg and msg.media and hasattr(msg.media, "document") and msg.media.document:
            target_msg_with_file = msg
        elif msg and msg.is_reply:
            try:
                reply_msg = await event.get_reply_message()
                if reply_msg and reply_msg.media and hasattr(reply_msg.media, "document") and reply_msg.media.document:
                    target_msg_with_file = reply_msg
            except Exception as r_err:
                logger.error(f"Error fetching reply message in /run: {str(r_err)}")

        if target_msg_with_file:
            try:
                from tools import save_file_from_telegram
                dl_res = await save_file_from_telegram(message_id=target_msg_with_file.id, filename="run_attached.py", chat_id=chat_id)
                if "Success" in dl_res:
                    attached_path = config.WORKSPACE_DIR / "run_attached.py"
                    if attached_path.exists():
                        with open(attached_path, "r", encoding="utf-8", errors="ignore") as f:
                            code_str = f.read()
            except Exception as dl_err:
                logger.error(f"Error reading attached code file in /run: {str(dl_err)}")

        if code_str and "\n" not in code_str.strip() and code_str.strip().endswith((".py", ".txt")):
            target_file = config.WORKSPACE_DIR / os.path.basename(code_str.strip())
            if target_file.exists():
                try:
                    with open(target_file, "r", encoding="utf-8", errors="ignore") as f:
                        code_str = f.read()
                except Exception as read_err:
                    return f"Error reading file '{target_file.name}': {str(read_err)}"

        if not code_str or not code_str.strip():
            return "Usage: /run [python code] OR attach a .py file with caption /run OR reply to a .py file with /run OR /run [filename.py]"

        from tools import execute_python_code
        return await execute_python_code(code=code_str)

    async def _cmd_sql(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """SQL query command (/sql)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        sql_str = args.raw_tail
        if not sql_str:
            return "Usage: /sql [query]"
        from tools import execute_sql_query
        return await execute_sql_query(sql=sql_str)

    async def _cmd_request(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """HTTP Request command (/request)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        if len(args.positional) < 2:
            return "Usage: /request [GET/POST/PUT/DELETE] [url] [json_data]"
        method = args.positional[0]
        url = args.positional[1]
        data = args.positional[2] if len(args.positional) > 2 else None
        from tools import send_http_request
        return await send_http_request(method=method, url=url, data_json=data)

    async def _cmd_log(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Log manager command (/log). Read or adjust log parameters and threshold levels."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        
        action = args.positional[0].lower() if args.positional else "get"

        if action == "get":
            limit = int(args.positional[1]) if len(args.positional) > 1 else 100
            filter_cat = args.positional[2].lower() if len(args.positional) > 2 else None
            filter_level = args.positional[3].upper() if len(args.positional) > 3 else None

            log_file = config.BASE_DIR / "bot.log"
            if not log_file.exists():
                return "Log file not found."

            with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()

            filtered = []
            for line in lines[-limit*2:]:
                if filter_cat and filter_cat not in line.lower():
                    continue
                if filter_level and filter_level not in line:
                    continue
                filtered.append(line)

            return "".join(filtered[-limit:]) if filtered else "No matching log entries found."

        elif action == "set":
            if len(args.positional) < 2:
                return "Usage: /log set [DEBUG/INFO/WARNING/ERROR] [logger_name]"
            new_level_str = args.positional[1].upper()
            target_logger_name = args.positional[2] if len(args.positional) > 2 else None

            level_map = {
                "DEBUG": logging.DEBUG,
                "INFO": logging.INFO,
                "WARNING": logging.WARNING,
                "ERROR": logging.ERROR,
                "CRITICAL": logging.CRITICAL
            }
            if new_level_str not in level_map:
                return "Error: Invalid log level. Choose DEBUG, INFO, WARNING, ERROR, CRITICAL."

            target_level = level_map[new_level_str]
            if target_logger_name:
                logging.getLogger(target_logger_name).setLevel(target_level)
                return f"Success. Log level for '{target_logger_name}' set to {new_level_str}."
            else:
                logging.getLogger().setLevel(target_level)
                return f"Success. Root log level set to {new_level_str}."

        return "Usage: /log [get/set] [lines/category/level]"

    # --- FULL ELEMENT MANAGERS (CRUD) ---
    async def _cmd_element_command(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Custom commands manager (/command)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        subcmd = args.positional[0].lower() if args.positional else "list"

        if subcmd == "list" and self.db:
            cmds = await self.db.get_all_custom_commands()
            return f"Custom Commands ({len(cmds)}):\n" + "\n".join([f"- /{c['name']} [{c['category']}]: {c['help_text'] or 'No help'}" for c in cmds])
        elif subcmd == "add" and len(args.positional) > 2 and self.db:
            name = args.positional[1]
            code = args.raw_tail.split(args.positional[1], 1)[1].strip()
            await self.db.save_custom_command(name, code, help_text="Custom command", category="general")
            return f"Success. Custom command /{name} added."
        elif subcmd == "delete" and len(args.positional) > 1 and self.db:
            name = args.positional[1]
            deleted = await self.db.delete_custom_command(name)
            return f"Success. Command /{name} deleted." if deleted else f"Error: Command /{name} not found."
        elif subcmd == "info" and len(args.positional) > 1 and self.db:
            cmd = await self.db.get_custom_command(args.positional[1])
            if cmd:
                return f"Command /{cmd['name']} Info:\n- Category: {cmd['category']}\n- Help: {cmd['help_text']}\n- Code:\n```python\n{cmd['code']}\n```"
            return f"Error: Command /{args.positional[1]} not found."

        return "Usage: /command [list/add/delete/info] [name] [code]"

    async def _cmd_element_tool(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Tools manager (/tool)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        subcmd = args.positional[0].lower() if args.positional else "list"

        if subcmd == "list":
            tools_list = registry.get_all_tools()
            return f"Registered Tools ({len(tools_list)}):\n" + "\n".join([f"- {t.name} [{t.category}] {'(Custom)' if t.is_custom else ''}" for t in tools_list])
        elif subcmd == "info" and len(args.positional) > 1:
            t = registry.get(args.positional[1])
            if t:
                return f"Tool '{t.name}':\n- Category: {t.category}\n- Description: {t.description}\n- Custom: {t.is_custom}"
            return f"Error: Tool '{args.positional[1]}' not found."
        elif subcmd == "delete" and len(args.positional) > 1 and self.db:
            name = args.positional[1]
            deleted = await self.db.delete_custom_tool(name)
            if deleted:
                registry.unregister(name)
                return f"Success. Custom tool '{name}' deleted."
            return f"Error: Tool '{name}' not found or is a protected root tool."

        return "Usage: /tool [list/info/delete] [name]"

    async def _cmd_element_tag(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Tags manager (/tag)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        subcmd = args.positional[0].lower() if args.positional else "list"

        if subcmd == "list":
            tags_list = tag_block_registry.get_all()
            return f"Registered Tags/Blocks ({len(tags_list)}):\n" + "\n".join([f"- <{t.name}> [{t.type}] {'(Custom)' if t.is_custom else ''}" for t in tags_list])
        elif subcmd == "info" and len(args.positional) > 1:
            t = tag_block_registry.get(args.positional[1])
            if t:
                return f"Tag/Block '<{t.name}>':\n- Type: {t.type}\n- Description: {t.description}\n- Custom: {t.is_custom}"
            return f"Error: Tag '<{args.positional[1]}>' not found."
        elif subcmd == "delete" and len(args.positional) > 1 and self.db:
            name = args.positional[1]
            deleted = await self.db.delete_custom_tag_block(name)
            if deleted:
                tag_block_registry.unregister(name)
                return f"Success. Custom tag '<{name}>' deleted."
            return f"Error: Tag '<{name}>' not found or is protected."

        return "Usage: /tag [list/info/delete] [name]"

    async def _cmd_element_service(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Services manager (/service)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        subcmd = args.positional[0].lower() if args.positional else "list"

        if subcmd == "list":
            services = service_manager.list_services()
            return f"Registered Services ({len(services)}):\n" + "\n".join([f"- {s['name']} [{s['status']}] {'(Custom)' if s['is_custom'] else ''}" for s in services])
        elif subcmd == "start" and len(args.positional) > 1:
            ok = await service_manager.start_service(args.positional[1])
            return f"Service '{args.positional[1]}' started." if ok else f"Error starting service '{args.positional[1]}'."
        elif subcmd == "stop" and len(args.positional) > 1:
            ok = await service_manager.stop_service(args.positional[1])
            return f"Service '{args.positional[1]}' stopped." if ok else f"Error stopping service '{args.positional[1]}'."
        elif subcmd == "add" and len(args.positional) > 2 and self.db:
            name = args.positional[1]
            code = args.raw_tail.split(args.positional[1], 1)[1].strip()
            await self.db.save_custom_service(name, code, description="Custom Service", status="stopped")
            service_manager.register_service(name, code, description="Custom Service", is_custom=True)
            return f"Success. Custom service '{name}' created."
        elif subcmd == "delete" and len(args.positional) > 1 and self.db:
            name = args.positional[1]
            await service_manager.stop_service(name)
            deleted = await self.db.delete_custom_service(name)
            return f"Success. Service '{name}' deleted." if deleted else f"Error: Service '{name}' not found."

        return "Usage: /service [list/start/stop/add/delete] [name] [code]"

    async def _cmd_element_cron(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Cron jobs manager (/cron)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        subcmd = args.positional[0].lower() if args.positional else "list"

        if subcmd == "list":
            cron_jobs = service_manager.list_cron_jobs()
            return f"Registered Cron Jobs ({len(cron_jobs)}):\n" + "\n".join([f"- {c['name']} [{c['schedule_spec']}] - Status: {c['status']}" for c in cron_jobs])
        elif subcmd == "start" and len(args.positional) > 1:
            ok = await service_manager.start_cron_job(args.positional[1])
            return f"Cron job '{args.positional[1]}' started." if ok else f"Error starting cron job '{args.positional[1]}'."
        elif subcmd == "stop" and len(args.positional) > 1:
            ok = await service_manager.stop_cron_job(args.positional[1])
            return f"Cron job '{args.positional[1]}' stopped." if ok else f"Error stopping cron job '{args.positional[1]}'."
        elif subcmd == "add" and len(args.positional) > 3 and self.db:
            name = args.positional[1]
            spec = args.positional[2]
            code = args.raw_tail.split(args.positional[2], 1)[1].strip()
            await self.db.save_custom_cron_job(name, spec, code, description="Custom Cron Job")
            service_manager.register_cron_job(name, spec, code, description="Custom Cron Job", is_custom=True)
            await service_manager.start_cron_job(name)
            return f"Success. Custom cron job '{name}' created and started."
        elif subcmd == "delete" and len(args.positional) > 1 and self.db:
            name = args.positional[1]
            await service_manager.stop_cron_job(name)
            deleted = await self.db.delete_custom_cron_job(name)
            return f"Success. Cron job '{name}' deleted." if deleted else f"Error: Cron job '{name}' not found."

        return "Usage: /cron [list/start/stop/add/delete] [name] [schedule_spec] [code]"

    async def _cmd_element_timer(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Timers manager (/timer)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        subcmd = args.positional[0].lower() if args.positional else "list"

        if subcmd == "list" and self.db:
            timers = await self.db.get_pending_timers()
            return f"Pending Timers ({len(timers)}):\n" + "\n".join([f"- ID {t[0]} | Chat: {t[1]} | Exec: {t[2]} | Task: {t[3]}" for t in timers])
        elif subcmd == "add" and len(args.positional) > 2 and self.db:
            delay = int(args.positional[1])
            desc = args.positional[2]
            code = args.positional[3] if len(args.positional) > 3 else None
            await self.db.add_timer(str(chat_id), delay, desc, code)
            return f"Success. Timer created for {delay}s."
        elif subcmd == "delete" and len(args.positional) > 1 and self.db:
            t_id = int(args.positional[1])
            await self.db.delete_timer(t_id)
            return f"Success. Timer {t_id} deleted."

        return "Usage: /timer [list/add/delete] [delay_seconds/id] [description] [code]"

    async def _cmd_cleanup(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Clean old, orphaned, and over-limit media caches (/cleanup [stats] [--dry-run/-n])."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."

        from downloader import cleanup_media_storage, get_media_cache_stats
        subcmd = args.positional[0].lower() if args.positional else "run"
        if subcmd == "stats":
            st = get_media_cache_stats()
            lines = ["=== Media Cache Disk Usage ==="]
            for name in ["temp_media", "emoji_cache", "avatar_cache", "gift_cache"]:
                info = st[name]
                lines.append(f"- {name}: {info['files']} files ({info['mb']} MB)")
            ws_info = st.get("workspace_root")
            if ws_info:
                ws_state = "enabled" if ws_info.get("enabled") else "disabled"
                lines.append(f"- workspace_root ({ws_state}): {ws_info['files']} files ({ws_info['mb']} MB)")
            lines.append(f"- Cache Total: {st['total']['files']} files ({st['total']['mb']} MB)")
            return "\n".join(lines)

        dry_run = args.has_flag("dry-run", "n") or subcmd == "dry-run"
        res = await cleanup_media_storage(db=self.db, dry_run=dry_run, force=True)
        mode_label = "DRY-RUN" if dry_run else "DONE"
        lines = [f"=== Media Cleanup ({mode_label}) ==="]
        for bucket in ["temp_media", "emoji_cache", "avatar_cache", "gift_cache"]:
            b = res[bucket]
            freed_mb = round(b["freed_bytes"] / (1024 * 1024), 2)
            lines.append(f"- {bucket}: -{b['removed_count']} files ({freed_mb} MB freed, {b['files_after']} left)")
        ws_b = res.get("workspace_root", {})
        if ws_b.get("enabled"):
            ws_freed = round(ws_b["freed_bytes"] / (1024 * 1024), 2)
            lines.append(f"- workspace_root: -{ws_b['removed_count']} files ({ws_freed} MB freed, {ws_b['files_after']} left)")
        else:
            lines.append("- workspace_root: skipped (WORKSPACE_CLEANUP_ENABLED=false)")
        lines.extend([
            f"- Total: -{res['total_removed']} files ({res['total_freed_mb']} MB freed)",
            f"- DB media_info rows pruned: {res['db_rows_pruned']}",
            f"- DB shared_memory entries pruned: {res['shared_memory_pruned']}",
        ])
        return "\n".join(lines)

    async def _cmd_thinking(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Inspect or switch AI thinking modes (/thinking [status/list/set/reset/rules] [mode] [--global])."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."

        from thinking_manager import (
            build_thinking_config,
            load_thinking_profiles,
            parse_thinking_rules,
        )

        subcmd = args.positional[0].lower() if args.positional else "status"
        profiles = load_thinking_profiles()
        overrides = getattr(self.ai_manager, "_chat_thinking_overrides", {}) if self.ai_manager else {}
        chat_key = str(chat_id)

        if subcmd in ("status", "info"):
            enabled = getattr(config, "THINKING_ENABLED", True)
            default_mode = getattr(config, "THINKING_MODE", "") or getattr(config, "THINKING_LEVEL", "high")
            chat_ov = overrides.get(chat_key)
            rules = parse_thinking_rules()
            lines = [
                "=== Thinking Mode Status ===",
                f"- Enabled: {enabled}",
                f"- Default mode: {default_mode}",
                f"- Fallback mode: {getattr(config, 'THINKING_FALLBACK_MODE', '') or 'none'}",
                f"- Include thoughts: {getattr(config, 'THINKING_INCLUDE_THOUGHTS', False)}",
                f"- This chat override: {chat_ov or 'none'}",
                f"- Active rules count: {len(rules)}",
            ]
            return "\n".join(lines)

        if subcmd in ("list", "modes"):
            lines = ["=== Available Thinking Modes ==="]
            for name, spec in sorted(profiles.items()):
                lines.append(
                    f"- {name}: enabled={spec.get('enabled', True)}, "
                    f"level={spec.get('level')}, budget={spec.get('budget')}, "
                    f"include_thoughts={spec.get('include_thoughts')}"
                )
            return "\n".join(lines)

        if subcmd == "rules":
            if len(args.positional) > 1:
                tail_after_sub = args.raw_tail.strip()
                if tail_after_sub.lower().startswith("rules"):
                    new_rules = tail_after_sub[5:].strip()
                else:
                    new_rules = " ".join(args.positional[1:]).strip()
                if len(new_rules) >= 2 and new_rules[0] == new_rules[-1] and new_rules[0] in ("\"", "'"):
                    new_rules = new_rules[1:-1]
                setattr(config, "THINKING_RULES", new_rules)
                if self.db:
                    await self.db.save_setting("THINKING_RULES", new_rules)
                parsed = parse_thinking_rules(new_rules)
                return f"Success. THINKING_RULES updated ({len(parsed)} rule(s))."
            rules = parse_thinking_rules()
            if not rules:
                return "THINKING_RULES is empty."
            lines = ["=== Active Thinking Rules (first match wins) ==="]
            for idx, (cond, mode) in enumerate(rules, 1):
                lines.append(f"{idx}. {cond} => {mode}")
            return "\n".join(lines)

        if subcmd in ("reset", "clear"):
            if args.has_flag("global", "g"):
                overrides.clear()
                setattr(config, "THINKING_MODE", "")
                if self.db:
                    await self.db.save_setting("THINKING_MODE", "")
                return "Success. Global thinking mode & all chat overrides reset."
            if self.ai_manager and hasattr(self.ai_manager, "_chat_thinking_overrides"):
                self.ai_manager._chat_thinking_overrides.pop(chat_key, None)
            return f"Success. Thinking override cleared for chat {chat_key}."

        # Allow /thinking set <mode> [--global] OR shorthand /thinking <mode> [--global]
        target_mode = args.positional[1].lower() if (subcmd == "set" and len(args.positional) > 1) else subcmd
        if target_mode == "set":
            return "Usage: /thinking set <mode> [--global] | /thinking [status/list/reset/rules]"

        if target_mode not in profiles:
            try:
                int(target_mode)
            except ValueError:
                return f"Error: Unknown thinking mode '{target_mode}'. Use /thinking list to inspect modes."

        if args.has_flag("global", "g"):
            setattr(config, "THINKING_MODE", target_mode)
            if self.db:
                await self.db.save_setting("THINKING_MODE", target_mode)
            preview = build_thinking_config(target_mode)
            return f"Success. Global THINKING_MODE set to '{target_mode}' ({preview})."

        if self.ai_manager and hasattr(self.ai_manager, "_chat_thinking_overrides"):
            self.ai_manager._chat_thinking_overrides[chat_key] = target_mode
            preview = build_thinking_config(target_mode)
            return f"Success. Chat {chat_key} thinking override set to '{target_mode}' ({preview})."
        return "Error: AI Manager not bound."

    async def _cmd_element_trigger(self, args: CLIArgs, user_id: int, chat_id: int, event) -> str:
        """Triggers manager (/trigger)."""
        if not await permission_manager.has_permission(user_id, required_rank=RankLevel.ADMIN):
            return "Error: Permission denied."
        subcmd = args.positional[0].lower() if args.positional else "list"

        if subcmd == "list" and self.db:
            triggers = await self.db.get_active_triggers(str(chat_id))
            return f"Active Triggers ({len(triggers)}):\n" + "\n".join([f"- ID {t[0]} | Type: {t[1]} | Val: {t[2]} | Task: {t[3]}" for t in triggers])
        elif subcmd == "add" and len(args.positional) > 3 and self.db:
            t_type = args.positional[1]
            t_val = args.positional[2]
            desc = args.positional[3]
            code = args.positional[4] if len(args.positional) > 4 else None
            await self.db.add_trigger(str(chat_id), t_type, t_val, desc, code)
            return "Success. Trigger added."
        elif subcmd == "delete" and len(args.positional) > 1 and self.db:
            t_id = int(args.positional[1])
            await self.db.delete_trigger(t_id)
            return f"Success. Trigger {t_id} deleted."

        return "Usage: /trigger [list/add/delete] [type] [value] [description] [code]"


# Global singleton instance
command_manager = CommandManager()
