# utils/downloader.py
import os
import json
import time
import logging
import asyncio
from pathlib import Path
from PIL import Image
import config

logger = logging.getLogger("Downloader")

# Cache directories
EMOJI_CACHE_DIR = config.WORKSPACE_DIR / config.EMOJI_CACHE_DIR_NAME
AVATAR_CACHE_DIR = config.WORKSPACE_DIR / config.AVATAR_CACHE_DIR_NAME
GIFT_CACHE_DIR = config.WORKSPACE_DIR / config.GIFT_CACHE_DIR_NAME
TEMP_MEDIA_DIR = config.WORKSPACE_DIR / config.TEMP_MEDIA_DIR_NAME

# Create directories during module initialization
for directory in [EMOJI_CACHE_DIR, AVATAR_CACHE_DIR, GIFT_CACHE_DIR, TEMP_MEDIA_DIR]:
    directory.mkdir(exist_ok=True)


def _get_dir_dirs():
    """Resolves current cache directory paths dynamically from config."""
    return {
        "temp_media": config.WORKSPACE_DIR / config.TEMP_MEDIA_DIR_NAME,
        "emoji_cache": config.WORKSPACE_DIR / config.EMOJI_CACHE_DIR_NAME,
        "avatar_cache": config.WORKSPACE_DIR / config.AVATAR_CACHE_DIR_NAME,
        "gift_cache": config.WORKSPACE_DIR / config.GIFT_CACHE_DIR_NAME,
    }


def _collect_dir_files(directory: Path) -> list:
    """Returns list of (path, mtime, size) for regular files directly inside directory."""
    items = []
    if not directory.exists():
        return items
    for entry in directory.iterdir():
        try:
            if not entry.is_file():
                continue
            st = entry.stat()
            items.append((entry, st.st_mtime, st.st_size))
        except OSError:
            continue
    return items


def _enforce_dir_limits(
    directory: Path,
    max_mb: int = 0,
    max_files: int = 0,
    max_age_seconds: int = 0,
    orphan_grace_seconds: int = 0,
    referenced_names: set = None,
    delete_zero_bytes: bool = True,
    now_ts: float = None,
    dry_run: bool = False,
) -> dict:
    """
    Cleans a cache directory by:
      1) Removing 0-byte corrupted/incomplete files (older than grace or 60s).
      2) Removing orphaned files not referenced by DB (if referenced_names provided) past orphan_grace_seconds.
      3) Removing files older than max_age_seconds.
      4) Evicting oldest files first until both max_files and max_mb are satisfied.
    Returns stats dict including list of removed absolute paths.
    """
    if now_ts is None:
        now_ts = time.time()

    files = _collect_dir_files(directory)
    total_before = sum(sz for _, _, sz in files)
    removed_paths = []
    freed_bytes = 0
    remaining = []

    def _try_remove(p: Path, sz: int):
        nonlocal freed_bytes
        if dry_run:
            removed_paths.append(str(p.resolve()))
            freed_bytes += sz
            return True
        try:
            p.unlink(missing_ok=True)
            removed_paths.append(str(p.resolve()))
            freed_bytes += sz
            return True
        except Exception as e:
            logger.debug(f"Failed to delete cache file {p}: {e}")
            return False

    # Pass 1: 0-byte, expired orphans, and TTL-expired files
    for p, mtime, sz in files:
        age = max(0.0, now_ts - mtime)
        is_zero = sz <= 0
        is_orphan = referenced_names is not None and p.name not in referenced_names

        should_delete = False
        if delete_zero_bytes and is_zero and age >= min(60, max(0, orphan_grace_seconds)):
            should_delete = True
        elif is_orphan and orphan_grace_seconds >= 0 and age >= orphan_grace_seconds:
            should_delete = True
        elif max_age_seconds > 0 and age >= max_age_seconds:
            should_delete = True

        if should_delete and _try_remove(p, sz):
            continue
        remaining.append((p, mtime, sz, is_orphan))

    # Pass 2: Enforce max_files and max_mb (evict oldest orphans past grace first, then oldest referenced;
    # never evict an in-flight orphan/0-byte file still inside orphan_grace_seconds).
    max_bytes = max_mb * 1024 * 1024 if max_mb and max_mb > 0 else 0
    grace_floor = max(0, orphan_grace_seconds)
    evictable = []
    protected = []
    for item in remaining:
        p, mtime, sz, is_orphan = item
        age = max(0.0, now_ts - mtime)
        if (is_orphan or (delete_zero_bytes and sz <= 0)) and age < grace_floor:
            protected.append((p, mtime, sz))
        else:
            evictable.append(item)

    evictable.sort(key=lambda item: (0 if item[3] else 1, item[1]))
    curr_bytes = sum(item[2] for item in evictable) + sum(item[2] for item in protected)
    curr_count = len(evictable) + len(protected)

    kept = list(protected)
    for p, mtime, sz, is_orphan in evictable:
        over_bytes = max_bytes > 0 and curr_bytes > max_bytes
        over_files = max_files > 0 and curr_count > max_files
        if (over_bytes or over_files) and _try_remove(p, sz):
            curr_bytes -= sz
            curr_count -= 1
            continue
        kept.append((p, mtime, sz))

    return {
        "directory": str(directory),
        "files_before": len(files),
        "files_after": len(kept),
        "bytes_before": total_before,
        "bytes_after": curr_bytes,
        "removed_count": len(removed_paths),
        "freed_bytes": freed_bytes,
        "removed_paths": removed_paths,
    }


def _deduplicate_old_avatars(avatar_dir: Path, dry_run: bool = False) -> dict:
    """Keeps only the newest avatar file per Telegram entity ID inside avatar_cache."""
    removed_paths = []
    freed_bytes = 0
    by_entity = {}
    for p, mtime, sz in _collect_dir_files(avatar_dir):
        parts = p.name.split("_")
        if len(parts) >= 3 and parts[0] == "avatar":
            entity_id = parts[1]
            by_entity.setdefault(entity_id, []).append((p, mtime, sz))

    for _, entries in by_entity.items():
        if len(entries) <= 1:
            continue
        entries.sort(key=lambda x: x[1], reverse=True)
        for p, _, sz in entries[1:]:
            if dry_run:
                removed_paths.append(str(p.resolve()))
                freed_bytes += sz
            else:
                try:
                    p.unlink(missing_ok=True)
                    removed_paths.append(str(p.resolve()))
                    freed_bytes += sz
                except Exception as e:
                    logger.debug(f"Failed to delete duplicate avatar {p}: {e}")
    return {"removed_count": len(removed_paths), "freed_bytes": freed_bytes, "removed_paths": removed_paths}


def _clean_workspace_root(now_ts: float = None, dry_run: bool = False) -> dict:
    """
    Cleans files directly inside config.WORKSPACE_DIR according to WORKSPACE_CLEANUP_* rules.
    Disabled by default (WORKSPACE_CLEANUP_ENABLED=false).
    Never deletes subdirectories, dotfiles, scripts/configs matched by WORKSPACE_CLEANUP_BLACKLIST,
    or files younger than WORKSPACE_CLEANUP_GRACE_SECONDS.
    """
    if now_ts is None:
        now_ts = time.time()

    ws_dir = config.WORKSPACE_DIR
    enabled = bool(getattr(config, "WORKSPACE_CLEANUP_ENABLED", False))
    if not enabled:
        return {
            "enabled": False,
            "directory": str(ws_dir),
            "files_before": 0,
            "files_after": 0,
            "bytes_before": 0,
            "bytes_after": 0,
            "removed_count": 0,
            "freed_bytes": 0,
            "removed_paths": [],
        }

    from utils import evaluate_rule_expression, matches_file_patterns, detect_mime_type

    rule = getattr(config, "WORKSPACE_CLEANUP_RULE", "")
    wl = getattr(config, "WORKSPACE_CLEANUP_WHITELIST", [])
    bl = getattr(config, "WORKSPACE_CLEANUP_BLACKLIST", [])
    max_mb = int(getattr(config, "WORKSPACE_CLEANUP_MAX_MB", 512) or 0)
    max_files = int(getattr(config, "WORKSPACE_CLEANUP_MAX_FILES", 200) or 0)
    max_age = int(getattr(config, "WORKSPACE_CLEANUP_MAX_AGE_SECONDS", 14 * 86400) or 0)
    grace = max(0, int(getattr(config, "WORKSPACE_CLEANUP_GRACE_SECONDS", 3600) or 0))

    all_files = _collect_dir_files(ws_dir)
    total_before = sum(sz for _, _, sz in all_files)
    removed_paths = []
    freed_bytes = 0

    def _try_rm(path_obj: Path, sz: int):
        nonlocal freed_bytes
        if dry_run:
            removed_paths.append(str(path_obj.resolve()))
            freed_bytes += sz
            return True
        try:
            path_obj.unlink(missing_ok=True)
            removed_paths.append(str(path_obj.resolve()))
            freed_bytes += sz
            return True
        except Exception as e:
            logger.debug(f"Failed to delete workspace file {path_obj}: {e}")
            return False

    eligible = []
    protected = []
    for path_obj, mtime, sz in all_files:
        name = path_obj.name
        age = max(0.0, now_ts - mtime)

        # Always skip hidden dotfiles
        if name.startswith("."):
            protected.append((path_obj, mtime, sz))
            continue

        # Blacklist protects scripts/configs/bot_avatar even if other rules match
        if bl and matches_file_patterns(name, bl):
            protected.append((path_obj, mtime, sz))
            continue

        # Whitelist (if set) restricts cleanup scope
        if wl and not matches_file_patterns(name, wl):
            protected.append((path_obj, mtime, sz))
            continue

        # Evaluate DSL rule
        ext = path_obj.suffix.lower().lstrip(".")
        mime = detect_mime_type(path_obj, fallback_mime="application/octet-stream")
        ctx = {
            "name": name,
            "path": str(path_obj),
            "ext": ext,
            "mime_type": (mime or "").lower(),
            "size_bytes": sz,
            "age_seconds": age,
        }
        if not evaluate_rule_expression(rule, ctx, default_result=False):
            protected.append((path_obj, mtime, sz))
            continue

        # Never touch files inside grace window
        if age < grace:
            protected.append((path_obj, mtime, sz))
            continue

        eligible.append((path_obj, mtime, sz, age))

    # Pass 1: age limit (TTL) on eligible files
    remaining = []
    for path_obj, mtime, sz, age in eligible:
        if max_age > 0 and age >= max_age:
            if _try_rm(path_obj, sz):
                continue
        remaining.append((path_obj, mtime, sz))

    # Pass 2: enforce max_files / max_mb across eligible files (oldest first)
    max_bytes = max_mb * 1024 * 1024 if max_mb > 0 else 0
    remaining.sort(key=lambda item: item[1])
    curr_bytes = sum(item[2] for item in remaining)
    curr_count = len(remaining)
    kept_eligible = []
    for path_obj, mtime, sz in remaining:
        over_bytes = max_bytes > 0 and curr_bytes > max_bytes
        over_files = max_files > 0 and curr_count > max_files
        if (over_bytes or over_files) and _try_rm(path_obj, sz):
            curr_bytes -= sz
            curr_count -= 1
            continue
        kept_eligible.append((path_obj, mtime, sz))

    final_bytes = curr_bytes + sum(item[2] for item in protected)
    final_count = len(kept_eligible) + len(protected)
    return {
        "enabled": True,
        "directory": str(ws_dir),
        "files_before": len(all_files),
        "files_after": final_count,
        "bytes_before": total_before,
        "bytes_after": final_bytes,
        "removed_count": len(removed_paths),
        "freed_bytes": freed_bytes,
        "removed_paths": removed_paths,
    }


def get_media_cache_stats() -> dict:
    """Returns disk usage stats for temp_media, emoji_cache, avatar_cache, gift_cache, and bot_workspace root."""
    dirs = _get_dir_dirs()
    stats = {}
    total_files = 0
    total_bytes = 0
    for name, d_path in dirs.items():
        files = _collect_dir_files(d_path)
        sz = sum(s for _, _, s in files)
        stats[name] = {
            "path": str(d_path),
            "files": len(files),
            "bytes": sz,
            "mb": round(sz / (1024 * 1024), 2),
        }
        total_files += len(files)
        total_bytes += sz
    ws_files = _collect_dir_files(config.WORKSPACE_DIR)
    ws_sz = sum(s for _, _, s in ws_files)
    stats["workspace_root"] = {
        "path": str(config.WORKSPACE_DIR),
        "files": len(ws_files),
        "bytes": ws_sz,
        "mb": round(ws_sz / (1024 * 1024), 2),
        "enabled": bool(getattr(config, "WORKSPACE_CLEANUP_ENABLED", False)),
    }
    stats["total"] = {
        "files": total_files,
        "bytes": total_bytes,
        "mb": round(total_bytes / (1024 * 1024), 2),
    }
    return stats


async def cleanup_media_storage(db=None, dry_run: bool = False, force: bool = False) -> dict:
    """
    Cleans old, orphaned, corrupted (0-byte), and over-limit media files across
    temp_media, emoji_cache, avatar_cache, and gift_cache.
    If db is provided and MEDIA_DB_CLEANUP_ON_EVICT is True, also prunes evicted/missing
    file paths from messages.media_info and cleans stale shared_memory media entries.
    """
    if not force and not getattr(config, "MEDIA_CLEANUP_ENABLED", True):
        return {"skipped": True, "reason": "MEDIA_CLEANUP_ENABLED is False"}

    dirs = _get_dir_dirs()
    now_ts = time.time()

    referenced_paths = set()
    referenced_names = None
    if db is not None and hasattr(db, "get_all_referenced_media_paths"):
        try:
            referenced_paths = await db.get_all_referenced_media_paths()
            referenced_names = {os.path.basename(p) for p in referenced_paths}
        except Exception as e:
            logger.warning(f"Failed to query referenced media paths from DB; skipping orphan pass: {e}")
            referenced_names = None

    # 1. Clean temp_media
    temp_res = _enforce_dir_limits(
        dirs["temp_media"],
        max_mb=int(getattr(config, "TEMP_MEDIA_MAX_MB", 2048) or 0),
        max_files=int(getattr(config, "TEMP_MEDIA_MAX_FILES", 2000) or 0),
        max_age_seconds=int(getattr(config, "TEMP_MEDIA_MAX_AGE_SECONDS", 7 * 86400) or 0),
        orphan_grace_seconds=int(getattr(config, "TEMP_MEDIA_ORPHAN_GRACE_SECONDS", 3600) or 0),
        referenced_names=referenced_names,
        delete_zero_bytes=True,
        now_ts=now_ts,
        dry_run=dry_run,
    )

    # 2. Clean emoji_cache
    emoji_res = _enforce_dir_limits(
        dirs["emoji_cache"],
        max_mb=int(getattr(config, "EMOJI_CACHE_MAX_MB", 100) or 0),
        max_files=0,
        max_age_seconds=int(getattr(config, "EMOJI_CACHE_MAX_AGE_SECONDS", 30 * 86400) or 0),
        orphan_grace_seconds=0,
        referenced_names=None,
        delete_zero_bytes=True,
        now_ts=now_ts,
        dry_run=dry_run,
    )

    # 3. Clean avatar_cache (deduplicate per user first, then TTL via AVATAR_CACHE_TIME and max_mb)
    avatar_dedup = _deduplicate_old_avatars(dirs["avatar_cache"], dry_run=dry_run)
    avatar_res = _enforce_dir_limits(
        dirs["avatar_cache"],
        max_mb=int(getattr(config, "AVATAR_CACHE_MAX_MB", 100) or 0),
        max_files=0,
        max_age_seconds=int(getattr(config, "AVATAR_CACHE_TIME", 86400) or 0),
        orphan_grace_seconds=0,
        referenced_names=None,
        delete_zero_bytes=True,
        now_ts=now_ts,
        dry_run=dry_run,
    )
    avatar_res["removed_count"] += avatar_dedup["removed_count"]
    avatar_res["freed_bytes"] += avatar_dedup["freed_bytes"]
    avatar_res["removed_paths"].extend(avatar_dedup["removed_paths"])

    # 4. Clean gift_cache
    gift_res = _enforce_dir_limits(
        dirs["gift_cache"],
        max_mb=int(getattr(config, "GIFT_CACHE_MAX_MB", 50) or 0),
        max_files=0,
        max_age_seconds=int(getattr(config, "GIFT_CACHE_MAX_AGE_SECONDS", 30 * 86400) or 0),
        orphan_grace_seconds=0,
        referenced_names=None,
        delete_zero_bytes=True,
        now_ts=now_ts,
        dry_run=dry_run,
    )

    # 5. Optionally clean root bot_workspace/ files matching WORKSPACE_CLEANUP_* rules
    ws_res = _clean_workspace_root(now_ts=now_ts, dry_run=dry_run)

    db_rows_pruned = 0
    shared_mem_pruned = 0
    if not dry_run and db is not None and getattr(config, "MEDIA_DB_CLEANUP_ON_EVICT", True):
        # Also drop dangling DB references to files that no longer exist on disk
        missing_refs = {p for p in referenced_paths if not Path(p).exists()}
        all_gone = set(temp_res["removed_paths"]) | missing_refs
        if all_gone and hasattr(db, "prune_media_info_paths"):
            try:
                db_rows_pruned = await db.prune_media_info_paths(all_gone)
            except Exception as e:
                logger.error(f"Failed to prune messages.media_info after cleanup: {e}")
        if hasattr(db, "prune_stale_media_shared_memory"):
            try:
                shared_mem_pruned = await db.prune_stale_media_shared_memory()
            except Exception as e:
                logger.error(f"Failed to prune stale shared_memory media entries: {e}")

    total_removed = (
        temp_res["removed_count"]
        + emoji_res["removed_count"]
        + avatar_res["removed_count"]
        + gift_res["removed_count"]
        + ws_res["removed_count"]
    )
    total_freed = (
        temp_res["freed_bytes"]
        + emoji_res["freed_bytes"]
        + avatar_res["freed_bytes"]
        + gift_res["freed_bytes"]
        + ws_res["freed_bytes"]
    )

    result = {
        "dry_run": dry_run,
        "temp_media": temp_res,
        "emoji_cache": emoji_res,
        "avatar_cache": avatar_res,
        "gift_cache": gift_res,
        "workspace_root": ws_res,
        "db_rows_pruned": db_rows_pruned,
        "shared_memory_pruned": shared_mem_pruned,
        "total_removed": total_removed,
        "total_freed_bytes": total_freed,
        "total_freed_mb": round(total_freed / (1024 * 1024), 2),
    }

    if total_removed > 0 or db_rows_pruned > 0 or shared_mem_pruned > 0:
        prefix = "[DRY-RUN] " if dry_run else ""
        logger.info(
            f"{prefix}Media cleanup finished: removed {total_removed} file(s) "
            f"({result['total_freed_mb']} MB), pruned {db_rows_pruned} DB media_info row(s), "
            f"{shared_mem_pruned} shared_memory entry(ies)."
        )
    return result


async def convert_webm_to_mp4(webm_path: str) -> str:
    """
    Converts animated .webm sticker or emoji (VP9 with transparency) to standard .mp4 (H.264)
    via ffmpeg for full compatibility with Google Gemini API.
    """
    path = Path(webm_path)
    out_path = path.with_suffix(".mp4")
    
    try:
        cmd = [
            config.FFMPEG_PATH, "-y",
            "-i", str(path),
            "-pix_fmt", "yuv420p",
            "-c:v", "libx264",
            "-an",  # disable audio since stickers and emojis do not have it
            str(out_path)
        ]
        
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=config.CONVERSION_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            await proc.wait()
            try:
                if out_path.exists():
                    out_path.unlink()
            except Exception:
                pass
            raise
        
        if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
            logger.info(f"WebM successfully converted to MP4: {out_path.name}")
            try:
                path.unlink() # Delete the original .webm from disk
            except Exception:
                pass
            return str(out_path.resolve())
        else:
            try:
                if out_path.exists():
                    out_path.unlink()
            except Exception:
                pass
            logger.warning(f"Failed to convert WebM via FFmpeg. Code: {proc.returncode}")
    except FileNotFoundError:
        logger.warning(
            f"Utility '{config.FFMPEG_PATH}' not found in the system. "
            "It is recommended to install it (e.g. 'pkg install ffmpeg' in Termux) so that the AI can play WebM!"
        )
    except asyncio.TimeoutError:
        logger.error(f"Timeout exceeded {config.CONVERSION_TIMEOUT} sec to transcode the animated sticker.")
    except Exception as e:
        logger.error(f"Error calling ffmpeg converter: {str(e)}")
        
    return None


async def convert_ogg_to_mp3(ogg_path: str) -> str:
    """
    Converts .ogg (Opus) voice message to standard .mp3 (H.264)
    via ffmpeg for 100% compatibility with all versions of Google Gemini API.
    """
    path = Path(ogg_path)
    out_path = path.with_suffix(".mp3")
    
    try:
        cmd = [
            config.FFMPEG_PATH, "-y",
            "-i", str(path),
            "-codec:a", "libmp3lame",
            "-qscale:a", "2",
            str(out_path)
        ]
        
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=config.CONVERSION_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            await proc.wait()
            try:
                if out_path.exists():
                    out_path.unlink()
            except Exception:
                pass
            raise
        
        if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
            logger.info(f"Voice message successfully converted to MP3: {out_path.name}")
            try:
                path.unlink() # Delete the original .ogg file
            except Exception:
                pass
            return str(out_path.resolve())
        else:
            try:
                if out_path.exists():
                    out_path.unlink()
            except Exception:
                pass
            logger.warning(f"Failed to convert OGG to MP3 via FFmpeg. Code: {proc.returncode}")
    except FileNotFoundError:
        logger.warning(f"Utility '{config.FFMPEG_PATH}' not found. Leaving voice message in OGG format.")
    except asyncio.TimeoutError:
        logger.error(f"Timeout exceeded {config.CONVERSION_TIMEOUT} sec to transcode the voice message.")
    except Exception as e:
        logger.error(f"Error calling ffmpeg for OGG conversion: {str(e)}")
        
    return None


def check_and_clean_corrupted_file(file_path: str, mime_type: str) -> bool:
    """
    Performs a deep integrity check on downloaded media files.
    If the file is corrupted or has zero size, deletes it from the disk.
    """
    path = Path(file_path)
    if not path.exists() or path.stat().st_size <= 0:
        try:
            if path.exists():
                path.unlink()
        except Exception:
            pass
        return False

    if "image" in mime_type:
        try:
            with Image.open(path) as img:
                img.verify()
            return True
        except Exception as e:
            logger.warning(f"Image {file_path} is corrupted: {str(e)}. Self-cleaning...")
            try:
                path.unlink()
            except Exception:
                pass
            return False

    elif "video" in mime_type or "audio" in mime_type:
        if path.stat().st_size < 128:
            logger.warning(f"File {file_path} is too small ({path.stat().st_size} bytes) for media. Deleting...")
            try:
                path.unlink()
            except Exception:
                pass
            return False

    return True


async def get_cached_premium_emoji(client, document_id: int, is_animated: bool = False) -> str:
    """
    Downloads and caches premium custom emojis (static .webp or animated .webm/.mp4).
    Animated emojis are automatically converted to standard .mp4 (H.264) for AI compatibility.
    """
    ext = "mp4" if is_animated else "webp"
    filename = f"emoji_{document_id}.{ext}"
    local_path = EMOJI_CACHE_DIR / filename

    if local_path.exists() and local_path.stat().st_size > 0:
        try:
            os.utime(local_path, None)
        except OSError:
            pass
        return str(local_path.resolve())

    try:
        from telethon.tl.functions.messages import GetCustomEmojiDocumentsRequest
        res = await client(GetCustomEmojiDocumentsRequest(document_id=[int(document_id)]))
        if res and len(res) > 0:
            doc_obj = res[0]
            
            if is_animated:
                logger.info(f"Downloading and converting animated premium emoji ID {document_id}...")
                temp_webm_path = EMOJI_CACHE_DIR / f"temp_{document_id}.webm"
                
                # Download the original animated WebM to a temporary file
                path = await client.download_media(doc_obj, file=str(temp_webm_path))
                if path and check_and_clean_corrupted_file(path, doc_obj.mime_type):
                    # Convert it to MP4
                    mp4_path = await convert_webm_to_mp4(path)
                    if mp4_path:
                        # Rename to canonical emoji_{id}.mp4
                        Path(mp4_path).rename(local_path)
                        logger.info(f"Animated emoji {document_id} successfully saved as MP4.")
                        return str(local_path.resolve())
                    else:
                        # Fallback case: if ffmpeg is missing, save the original WebM to avoid losing the file
                        fallback_webm = EMOJI_CACHE_DIR / f"emoji_{document_id}.webm"
                        Path(path).rename(fallback_webm)
                        return str(fallback_webm.resolve())
            else:
                logger.info(f"Downloading static premium emoji ID {document_id}...")
                path = await client.download_media(doc_obj, file=str(local_path))
                if path and check_and_clean_corrupted_file(path, doc_obj.mime_type):
                    return str(local_path.resolve())
    except Exception as e:
        logger.error(f"Failed to download custom emoji {document_id}: {str(e)}")
    
    return None


async def get_cached_avatar(client, entity, is_video: bool = False) -> str:
    """
    Downloads profile avatar (photo or video avatar .mp4).
    Automatically invalidates cache when a new photo_id is detected on Telegram servers.
    """
    entity_id = getattr(entity, "id", None)
    if not entity_id:
        return None

    # Extract unique server photo_id for precise cache invalidation
    photo_id = "no_photo"
    entity_photo = getattr(entity, "photo", None)
    if entity_photo:
        photo_id = getattr(entity_photo, "photo_id", "no_photo")

    ext = "mp4" if is_video else "jpg"
    # photo_id is included in the filename for 100% accurate cleanup upon update
    filename = f"avatar_{entity_id}_{photo_id}.{ext}"
    local_path = AVATAR_CACHE_DIR / filename

    if local_path.exists() and local_path.stat().st_size > 0:
        avatar_ttl = int(getattr(config, "AVATAR_CACHE_TIME", 86400) or 0)
        if avatar_ttl <= 0 or (time.time() - local_path.stat().st_mtime) < avatar_ttl:
            return str(local_path.resolve())

    # Before downloading a new avatar, clean up old cache files of the same user
    try:
        for old_file in AVATAR_CACHE_DIR.glob(f"avatar_{entity_id}_*.*"):
            old_file.unlink()
            logger.info(f"Old avatar cache {old_file.name} successfully deleted.")
    except Exception as e:
        logger.debug(f"Failed to clean up old avatar files: {str(e)}")

    try:
        logger.info(f"Downloading updated avatar for ID {entity_id} (photo_id: {photo_id})...")
        path = await client.download_profile_photo(entity, file=str(local_path), download_big=True)
        if path and check_and_clean_corrupted_file(path, "video/mp4" if is_video else "image/jpeg"):
            return str(local_path.resolve())
    except Exception as e:
        logger.debug(f"Failed to download avatar for ID {entity_id}: {str(e)}")
    
    return None


async def get_cached_gift_animation(client, gift_id: int) -> str:
    """Downloads and caches original Telegram gift animations."""
    filename = f"gift_{gift_id}.tgs"
    local_path = GIFT_CACHE_DIR / filename

    if local_path.exists() and local_path.stat().st_size > 0:
        try:
            os.utime(local_path, None)
        except OSError:
            pass
        return str(local_path.resolve())

    try:
        from telethon.tl.types import InputDocument
        doc_input = InputDocument(id=gift_id, access_hash=0, file_reference=b'')
        path = await client.download_media(doc_input, file=str(local_path))
        if path and check_and_clean_corrupted_file(path, "application/x-tgsticker"):
            return str(local_path.resolve())
    except Exception as e:
        logger.error(f"Failed to download gift {gift_id}: {str(e)}")
    
    return None


async def download_and_cache_media(
    client,
    message,
    is_private: bool,
    mentioned: bool,
    is_outgoing: bool = False,
    is_triggered: bool = None,
    trigger_states: set = None,
    chat_username: str = "",
    sender_username: str = "",
) -> str:
    """
    Universal extractor and downloader for regular attachments, voice messages, 
    video notes, albums, polls, and rich webpage articles.
    """
    if not message.media and not getattr(message, "grouped_id", None):
        return None

    downloaded_items = []

    async def process_single_media(target_media):
        if not target_media:
            return
        
        t_media_name = type(target_media).__name__
        mime_type = "application/octet-stream"
        file_size = 0

        media_id = None
        orig_filename = None

        if t_media_name == "MessageMediaPhoto":
            mime_type = "image/jpeg"
            media_id = getattr(target_media.photo, "id", None)
            orig_filename = f"photo_{media_id}.jpg" if media_id else None
            if getattr(target_media.photo, "sizes", None):
                file_size = target_media.photo.sizes[-1].size if hasattr(target_media.photo.sizes[-1], "size") else 1024 * 1024
        elif t_media_name == "MessageMediaDocument":
            doc = target_media.document
            media_id = getattr(doc, "id", None)
            file_size = getattr(doc, "size", 0)
            mime_type = getattr(doc, "mime_type", "application/octet-stream") or "application/octet-stream"

            from utils import detect_mime_type
            for attr in getattr(doc, "attributes", []):
                if type(attr).__name__ == "DocumentAttributeFilename" and getattr(attr, "file_name", None):
                    orig_filename = attr.file_name
                    detected = detect_mime_type(orig_filename, fallback_mime=mime_type)
                    if detected and detected != "application/octet-stream":
                        mime_type = detected
                    break
        else:
            return

        if file_size > config.MAX_FILE_SIZE:
            logger.warning(f"Attachment {t_media_name} skipped: size exceeds max file size limit.")
            return

        from utils import should_auto_save_file
        allow_save, save_reason = should_auto_save_file(
            message,
            is_private=is_private,
            mentioned=mentioned,
            mime_type=mime_type,
            file_size=file_size,
            filename=orig_filename or "",
            is_outgoing=is_outgoing,
            is_triggered=is_triggered,
            trigger_states=trigger_states,
            target_media=target_media,
            chat_username=chat_username,
            sender_username=sender_username,
        )
        if not allow_save:
            logger.info(f"Attachment {orig_filename or t_media_name} skipped by auto-save rule: {save_reason}")
            return

        # Deduplication check: if a file with the same Telegram ID has already been downloaded, download it without re-downloading
        local_cached_path = None
        if media_id:
            for existing in TEMP_MEDIA_DIR.glob(f"tg_{media_id}_*"):
                if existing.is_file() and check_and_clean_corrupted_file(str(existing), mime_type):
                    try:
                        os.utime(existing, None)
                    except OSError:
                        pass
                    local_cached_path = str(existing.resolve())
                    logger.info(f"Telegram media ID {media_id} found in cache: {existing.name}. Skipping re-download.")
                    break

        try:
            if local_cached_path:
                path = local_cached_path
            else:
                from utils import sanitize_filename
                if orig_filename:
                    clean_name = sanitize_filename(orig_filename)
                else:
                    import mimetypes
                    ext = mimetypes.guess_extension(mime_type)
                    if not ext or ext in [".bin", ".oga"]:
                        m_lower = (mime_type or "").lower()
                        if "video" in m_lower or "mp4" in m_lower:
                            ext = ".mp4"
                        elif "audio" in m_lower or "voice" in m_lower:
                            ext = ".ogg" if "ogg" in m_lower or "opus" in m_lower else ".mp3"
                        elif "image" in m_lower:
                            ext = ".png" if "png" in m_lower else ".jpg"
                        elif "pdf" in m_lower:
                            ext = ".pdf"
                        else:
                            ext = ".bin"
                    clean_name = f"{media_id}{ext}"

                dest_file = str(TEMP_MEDIA_DIR / f"tg_{media_id}_{clean_name}") if media_id else str(TEMP_MEDIA_DIR)
                path = await client.download_media(target_media, file=dest_file)

            if path and check_and_clean_corrupted_file(path, mime_type):
                from utils import detect_mime_type
                mime_type = detect_mime_type(path, fallback_mime=mime_type)
                if "webm" in mime_type or path.endswith(".webm"):
                    mp4_path = await convert_webm_to_mp4(path)
                    if mp4_path:
                        path = mp4_path
                        mime_type = "video/mp4"
                elif "ogg" in mime_type or path.endswith(".ogg"):
                    mp3_path = await convert_ogg_to_mp3(path)
                    if mp3_path:
                        path = mp3_path
                        mime_type = "audio/mpeg"

                downloaded_items.append({"path": path, "mime_type": mime_type})
        except Exception as e:
            logger.error(f"Error downloading single media item: {str(e)}")

    media_name = type(message.media).__name__ if message.media else ""

    if media_name == "MessageMediaPoll":
        poll_obj = message.media.poll
        if getattr(message.media, "attached_media", None):
            await process_single_media(message.media.attached_media)
        if getattr(message.media, "explanation_media", None):
            await process_single_media(message.media.explanation_media)
        if poll_obj and getattr(poll_obj, "media", None):
            await process_single_media(poll_obj.media)
        if poll_obj and getattr(poll_obj, "answers", None):
            for opt in poll_obj.answers:
                if getattr(opt, "media", None):
                    await process_single_media(opt.media)

    elif media_name == "MessageMediaWebPage":
        webpage = message.media.webpage
        if type(webpage).__name__ == "WebPage":
            if getattr(webpage, "photo", None):
                from telethon.tl import types as tl_types
                await process_single_media(tl_types.MessageMediaPhoto(photo=webpage.photo))
            if getattr(webpage, "document", None):
                from telethon.tl import types as tl_types
                await process_single_media(tl_types.MessageMediaDocument(document=webpage.document))

    elif message.media:
        await process_single_media(message.media)

    if not downloaded_items:
        return None

    if len(downloaded_items) == 1:
        return json.dumps(downloaded_items[0])
    
    return json.dumps({"items": downloaded_items})
