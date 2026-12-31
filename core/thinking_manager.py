# core/thinking_manager.py
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
from google.genai import types

import config
from utils import _split_rule_clauses, evaluate_rule_expression

logger = logging.getLogger("ThinkingManager")

# Built-in thinking profiles mapping name -> {level, budget, include_thoughts, enabled}
DEFAULT_THINKING_PROFILES: Dict[str, Dict[str, Any]] = {
    "off": {"enabled": False, "level": None, "budget": 0, "include_thoughts": False},
    "none": {"enabled": False, "level": None, "budget": 0, "include_thoughts": False},
    "disabled": {"enabled": False, "level": None, "budget": 0, "include_thoughts": False},
    "minimal": {"enabled": True, "level": "MINIMAL", "budget": 256, "include_thoughts": False},
    "fast": {"enabled": True, "level": "MINIMAL", "budget": 512, "include_thoughts": False},
    "low": {"enabled": True, "level": "LOW", "budget": 1024, "include_thoughts": False},
    "medium": {"enabled": True, "level": "MEDIUM", "budget": 4096, "include_thoughts": False},
    "balanced": {"enabled": True, "level": "MEDIUM", "budget": 4096, "include_thoughts": False},
    "high": {"enabled": True, "level": "HIGH", "budget": -1, "include_thoughts": False},
    "deep": {"enabled": True, "level": "HIGH", "budget": 16384, "include_thoughts": False},
    "auto": {"enabled": True, "level": None, "budget": -1, "include_thoughts": False},
    "dynamic": {"enabled": True, "level": None, "budget": -1, "include_thoughts": False},
}

VALID_LEVEL_NAMES = {"MINIMAL", "LOW", "MEDIUM", "HIGH"}


def _supports_thinking_level(model_name: str) -> bool:
    """Gemini 3+ models prefer thinking_level; older 2.x models use thinking_budget."""
    m = (model_name or "").lower()
    if "gemini-2" in m:
        return False
    return True


def _model_allows_zero_budget(model_name: str) -> bool:
    """Pro models generally require thinking enabled; Flash/Lite models allow budget=0."""
    m = (model_name or "").lower()
    if "pro" in m and "flash" not in m:
        return False
    return True


def load_thinking_profiles() -> Dict[str, Dict[str, Any]]:
    """Returns merged dict of built-in thinking profiles and user overrides from THINKING_MODES_CONFIG."""
    profiles = {k: dict(v) for k, v in DEFAULT_THINKING_PROFILES.items()}
    raw_cfg = getattr(config, "THINKING_MODES_CONFIG", "")
    if not raw_cfg:
        return profiles

    parsed = None
    if isinstance(raw_cfg, dict):
        parsed = raw_cfg
    else:
        try:
            parsed = json.loads(str(raw_cfg))
        except Exception as e:
            logger.warning(f"Failed to parse THINKING_MODES_CONFIG JSON: {e}")
            return profiles

    if isinstance(parsed, dict):
        for name, spec in parsed.items():
            clean_name = str(name).strip().lower()
            if not clean_name:
                continue
            if isinstance(spec, str):
                profiles[clean_name] = {"enabled": spec.lower() not in ("off", "none", "disabled"), "level": spec.upper(), "budget": None, "include_thoughts": None}
            elif isinstance(spec, int):
                profiles[clean_name] = {"enabled": spec != 0, "level": None, "budget": spec, "include_thoughts": None}
            elif isinstance(spec, dict):
                entry = dict(profiles.get(clean_name, {}))
                if "enabled" in spec:
                    entry["enabled"] = bool(spec["enabled"])
                else:
                    entry.setdefault("enabled", True)
                if "level" in spec:
                    lvl = spec["level"]
                    entry["level"] = str(lvl).strip().upper() if lvl is not None and str(lvl).strip() else None
                if "budget" in spec:
                    entry["budget"] = int(spec["budget"]) if spec["budget"] is not None else None
                if "include_thoughts" in spec:
                    entry["include_thoughts"] = bool(spec["include_thoughts"]) if spec["include_thoughts"] is not None else None
                profiles[clean_name] = entry
    return profiles


def parse_thinking_rules(raw_rules=None) -> List[Tuple[str, str]]:
    """Parses THINKING_RULES into ordered list of (condition_expr, mode_name)."""
    if raw_rules is None:
        raw_rules = getattr(config, "THINKING_RULES", "")
    if not raw_rules:
        return []

    if isinstance(raw_rules, list):
        items = raw_rules
    else:
        items = _split_rule_clauses(str(raw_rules))

    parsed: List[Tuple[str, str]] = []
    for item in items:
        if isinstance(item, dict):
            cond = str(item.get("if") or item.get("when") or item.get("rule") or "default").strip()
            mode = str(item.get("mode") or item.get("use") or "").strip().lower()
            if mode:
                parsed.append((cond, mode))
            continue
        s = str(item).strip()
        if not s:
            continue
        sep = "=>" if "=>" in s else ("->" if "->" in s else None)
        if not sep:
            continue
        cond, mode = s.rsplit(sep, 1)
        cond = cond.strip()
        mode = mode.strip().lower()
        if cond and mode:
            parsed.append((cond, mode))
    return parsed


def _get_default_mode_name() -> str:
    mode = str(getattr(config, "THINKING_MODE", "") or "").strip().lower()
    if mode:
        return mode
    level = str(getattr(config, "THINKING_LEVEL", "high") or "high").strip().lower()
    return level or "high"


def resolve_thinking_mode(ctx: Dict[str, Any], override_mode: Optional[str] = None) -> Tuple[str, str]:
    """
    Resolves active thinking mode name and reason.
    Priority: override_mode -> THINKING_RULES (first match) -> THINKING_MODE / THINKING_LEVEL.
    """
    if not getattr(config, "THINKING_ENABLED", True):
        return "off", "THINKING_ENABLED=false"

    profiles = load_thinking_profiles()

    if override_mode:
        ov = str(override_mode).strip().lower()
        if ov in profiles:
            return ov, "override"
        if ov in ("off", "none", "disabled"):
            return "off", "override"
        return ov, "override_raw"

    for cond_expr, mode_name in parse_thinking_rules():
        if cond_expr.lower() in ("default", "else", "fallback"):
            return mode_name, f"rule:{cond_expr}"
        if evaluate_rule_expression(cond_expr, ctx, default_result=False):
            return mode_name, f"rule:{cond_expr}"

    return _get_default_mode_name(), "default"


def build_thinking_config(mode_name: str, model_name: str = "") -> Optional[types.ThinkingConfig]:
    """
    Builds google.genai.types.ThinkingConfig for the given mode name and target model.
    Returns None if thinking_config should be omitted.
    """
    if not mode_name:
        return None

    profiles = load_thinking_profiles()
    m_low = str(mode_name).strip().lower()
    spec = profiles.get(m_low)

    if spec is None:
        # Accept direct integer budget string (e.g. "2048", "0", "-1") or raw level name
        try:
            b_val = int(m_low)
            spec = {"enabled": b_val != 0, "level": None, "budget": b_val, "include_thoughts": None}
        except ValueError:
            up = m_low.upper()
            if up in VALID_LEVEL_NAMES:
                spec = {"enabled": True, "level": up, "budget": None, "include_thoughts": None}
            else:
                fb = str(getattr(config, "THINKING_FALLBACK_MODE", "") or "").strip().lower()
                if fb and fb in profiles:
                    spec = profiles[fb]
                else:
                    logger.warning(f"Unknown thinking mode '{mode_name}'; omitting thinking_config.")
                    return None

    include_thoughts = spec.get("include_thoughts")
    if include_thoughts is None:
        include_thoughts = bool(getattr(config, "THINKING_INCLUDE_THOUGHTS", False))

    if not spec.get("enabled", True):
        if _model_allows_zero_budget(model_name):
            return types.ThinkingConfig(thinking_budget=0, include_thoughts=False)
        # Pro models cannot disable thinking completely; degrade to minimal/low
        if _supports_thinking_level(model_name):
            return types.ThinkingConfig(thinking_level="LOW", include_thoughts=False)
        return types.ThinkingConfig(thinking_budget=128, include_thoughts=False)

    prefer_level = _supports_thinking_level(model_name)
    raw_level = spec.get("level")
    raw_budget = spec.get("budget")

    kwargs: Dict[str, Any] = {}
    if prefer_level and raw_level and str(raw_level).upper() in VALID_LEVEL_NAMES:
        kwargs["thinking_level"] = str(raw_level).upper()
    elif raw_budget is not None:
        kwargs["thinking_budget"] = int(raw_budget)
    elif raw_level and str(raw_level).upper() in VALID_LEVEL_NAMES:
        kwargs["thinking_level"] = str(raw_level).upper()
    else:
        kwargs["thinking_budget"] = -1

    if include_thoughts:
        kwargs["include_thoughts"] = True

    try:
        return types.ThinkingConfig(**kwargs)
    except Exception as e:
        logger.warning(f"Failed to construct ThinkingConfig({kwargs}) for model '{model_name}': {e}")
        return None


def get_thinking_fallback_mode(current_mode: str) -> Optional[str]:
    """Returns fallback thinking mode when API rejects thinking_config with 400."""
    fb = str(getattr(config, "THINKING_FALLBACK_MODE", "") or "").strip().lower()
    if fb and fb != str(current_mode or "").strip().lower():
        return fb
    return None


def build_thinking_context(
    chat_id: str,
    chat_entity: Any = None,
    user_text: str = "",
    sender_id: str = "",
    sender_username: str = "",
    has_media: bool = False,
    has_tools: bool = False,
    tokens: int = 0,
    turn: int = 1,
    model_name: str = "",
    is_triggered: bool = True,
    media_type: str = "text",
) -> Dict[str, Any]:
    """Builds rule evaluation context dict for resolve_thinking_mode()."""
    cid_s = str(chat_id or "")
    is_group = False
    is_channel = False
    chat_username = ""
    if chat_entity is not None and not isinstance(chat_entity, (int, str)):
        chat_username = getattr(chat_entity, "username", "") or ""
        if getattr(chat_entity, "megagroup", False) or type(chat_entity).__name__ == "Chat":
            is_group = True
        elif getattr(chat_entity, "broadcast", False):
            is_channel = True
    elif cid_s.startswith("-100"):
        is_group = True
    elif cid_s.startswith("-"):
        is_group = True

    peer_type = "group" if is_group else ("channel" if is_channel else "private")
    return {
        "peer_type": peer_type,
        "chat_id": cid_s,
        "chat_username": chat_username,
        "sender_id": str(sender_id or ""),
        "sender_username": str(sender_username or ""),
        "is_triggered": bool(is_triggered),
        "trigger_states": {"all"} if is_triggered else set(),
        "media_type": str(media_type or "text").lower(),
        "has_media": bool(has_media),
        "has_tools": bool(has_tools),
        "text": str(user_text or ""),
        "tokens": int(tokens or 0),
        "turn": int(turn or 1),
        "model": str(model_name or ""),
    }


def is_thinking_unsupported_error(err: Any) -> bool:
    """Detects 400 API errors specifically complaining about thinkingConfig/thinkingLevel/thinkingBudget."""
    err_low = str(err).lower()
    return any(
        kw in err_low
        for kw in (
            "thinking_level",
            "thinkinglevel",
            "thinking_budget",
            "thinkingbudget",
            "thinking_config",
            "thinkingconfig",
            "thinking is not supported",
            "does not support thinking",
            "not supported for this model",
        )
    )
