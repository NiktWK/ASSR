"""Runtime settings shared by the bot, the orchestrator and the secretary tool.

Currently: per-role context-compaction thresholds (tokens) and the spare fallback
model. The file is re-read on every check, so a change made in the bot applies to
the next turn without a restart. A threshold of 0 (or a missing role) disables
automatic compaction for that role; a missing fallback model disables the switch.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
RUN_DIR = PROJECT / "run"
SETTINGS_FILE = RUN_DIR / "settings.json"

DEFAULT_COMPACT = {
    "controller": 150_000,
    "researcher": 200_000,
    "developer": 200_000,
    "tester": 200_000,
    "secretary": 150_000,
}
COMPACT_ROLES = tuple(DEFAULT_COMPACT)
MIN_TOKENS = 10_000
MAX_TOKENS = 2_000_000

FALLBACK_AFTER_DEFAULT = 600
FALLBACK_AFTER_MIN = 30
FALLBACK_AFTER_MAX = 7_200
FALLBACK_PROFILES = (
    "controller-plan",
    "controller-build",
    "researcher-plan",
    "researcher-build",
    "developer-plan",
    "developer-build",
    "tester-plan",
    "tester-build",
)


def load() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _stored_compact() -> dict:
    compact = load().get("compact")
    return compact if isinstance(compact, dict) else {}


def _normalize(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if MIN_TOKENS <= number <= MAX_TOKENS else 0


def compact_thresholds() -> dict[str, int]:
    """role -> token threshold (0 = off); defaults fill the gaps."""
    stored = _stored_compact()
    result = dict(DEFAULT_COMPACT)
    for role in COMPACT_ROLES:
        if role in stored:
            result[role] = _normalize(stored[role])
    return result


def compact_threshold(role: str) -> int:
    return compact_thresholds().get(role, 0)


def expand_targets(target: str) -> list[str] | None:
    target = (target or "").strip().lower()
    if target in COMPACT_ROLES:
        return [target]
    if target in ("all", "*"):
        return list(COMPACT_ROLES)
    return None


def validate_tokens(value) -> int | None:
    """None when invalid; 0 means "off"."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number == 0:
        return 0
    if MIN_TOKENS <= number <= MAX_TOKENS:
        return number
    return None


def _save(data: dict) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
    os.replace(tmp, SETTINGS_FILE)


def set_compact(target: str, value) -> list[str]:
    roles = expand_targets(target)
    if not roles:
        raise ValueError(f"неизвестная роль «{target}»")
    number = validate_tokens(value)
    if number is None:
        raise ValueError(f"порог: 0 (выключить) или {MIN_TOKENS}…{MAX_TOKENS} токенов")
    data = load()
    compact = data.get("compact")
    if not isinstance(compact, dict):
        compact = {}
    for role in roles:
        compact[role] = number
    data["compact"] = compact
    _save(data)
    return roles


def _stored_fallback() -> dict:
    fallback = load().get("fallback")
    return fallback if isinstance(fallback, dict) else {}


_FALLBACK_OFF = ("off", "none", "выкл")


def _clean_fallback(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or value.lower() in _FALLBACK_OFF:
        return None
    return value


def _validate_fallback_model(value: str) -> str:
    provider, sep, name = value.partition("/")
    if not sep or not provider or not name:
        raise ValueError("модель должна быть в формате provider/model")
    return value


def fallback_model() -> str | None:
    """Global spare model (default for profiles without an override)."""
    return _clean_fallback(_stored_fallback().get("model"))


def fallback_overrides() -> dict[str, str | None]:
    """profile -> own spare model; None means explicitly disabled."""
    models = _stored_fallback().get("models")
    if not isinstance(models, dict):
        return {}
    return {str(name): _clean_fallback(value) for name, value in models.items()}


def fallback_for(profile: str) -> str | None:
    """Spare model for a profile: explicit override, else the global default."""
    models = _stored_fallback().get("models")
    if isinstance(models, dict) and profile in models:
        return _clean_fallback(models.get(profile))
    return fallback_model()


def validate_fallback_after(value) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if FALLBACK_AFTER_MIN <= number <= FALLBACK_AFTER_MAX else None


def fallback_after() -> int:
    """Seconds without activity before the spare model is used."""
    number = validate_fallback_after(_stored_fallback().get("after"))
    return number if number is not None else FALLBACK_AFTER_DEFAULT


def set_fallback(model: str | None, after=None, profiles: list[str] | None = None) -> dict:
    """Set/clear the global spare (``profiles=None``) or per-profile overrides.

    An empty/off model clears the global value or removes profile overrides (they
    then inherit the global default). ``after`` is kept when omitted, so clearing
    the model does not lose the timeout.
    """
    data = load()
    fallback = data.get("fallback")
    if not isinstance(fallback, dict):
        fallback = {}
    value = _clean_fallback(model)
    if profiles is None:
        if value is None:
            fallback.pop("model", None)
        else:
            fallback["model"] = _validate_fallback_model(value)
    else:
        models = fallback.get("models")
        if not isinstance(models, dict):
            models = {}
        for profile in profiles:
            name = str(profile).strip()
            if not name:
                continue
            if name not in FALLBACK_PROFILES:
                raise ValueError(f"неизвестный профиль «{name}»")
            if value is None:
                models.pop(name, None)
            else:
                models[name] = _validate_fallback_model(value)
        if models:
            fallback["models"] = models
        else:
            fallback.pop("models", None)
    if after is not None:
        number = validate_fallback_after(after)
        if number is None:
            raise ValueError(
                f"таймаут: {FALLBACK_AFTER_MIN}…{FALLBACK_AFTER_MAX} секунд"
            )
        fallback["after"] = number
    if fallback:
        data["fallback"] = fallback
    else:
        data.pop("fallback", None)
    _save(data)
    return {
        "model": fallback_model(),
        "after": fallback_after(),
        "models": fallback_overrides(),
    }


def format_tokens(value: int | None) -> str:
    if not value:
        return "выкл"
    if value >= 1000:
        return f"{value / 1000:g}k"
    return str(value)
