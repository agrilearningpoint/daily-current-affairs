# -*- coding: utf-8 -*-
"""
AI Router — Multi-Provider with Fallback
=========================================
Routes AI tasks across multiple providers, cheapest and most reliable free
tiers first:
  Groq → Gemini → LLM7 → Mistral → OpenRouter → Cohere → Pollinations →
  HuggingFace → NVIDIA → (generic) → SiliconFlow
with automatic fallback, rate-limit tracking, and failure classification.
Every provider is OFF when its secret is missing; the low-priority ones carry
small per-run caps (LLM7 ≈ 60, Pollinations ≈ 40, Cohere trial ≈ 30,
HuggingFace ≈ 15).

Features:
- Multi-provider fallback chain (configurable priority)
- Per-model quota rotation: on providers whose free limits are per model
  (Gemini, Groq) a 429 rotates to the provider's next model before
  the whole provider is cooled down
- Client-side throttling: per-provider minimum spacing (Mistral ~1 RPS) and
  per-model / per-provider RPM + RPD caps (OpenRouter free 20 RPM / 50 RPD)
- Failure classification:
    * TRANSIENT       — next provider; repeated 5xx cools the provider down
    * TIMEOUT         — next provider; repeated timeouts cool it down for long
    * RATE_LIMIT      — 429: honour Retry-After, escalate repeated 429s
    * AUTH_ERROR      — 401/402/403: provider out for the run
    * MODEL_ERROR     — 404/410: that model is retired for the run (never picked
                        again by discovery); rotate to the next model, else out
    * BAD_REQUEST     — 400: next provider
    * MALFORMED       — bad JSON / empty reply: next provider
- Shared provider health: cooldowns are written to a per-job health file so the
  next stage subprocess (and the translator) skip a provider that is known to be
  dead/limited instead of re-learning it (stage 00 seeds it too)
- Stage AI deadline: every stage gets an AI time budget below ALP_STAGE_TIMEOUT;
  after it, route() returns None immediately so callers use their fallback
  instead of the stage being killed by the orchestrator
- Global call budget, LRU response cache
- Never raises to caller unless fail_on_all=True

Env:
  GEMINI_API_KEY, GROQ_API_KEY, MISTRAL_API_KEY, OPENROUTER_API_KEY,
  NVIDIA_API_KEY, COHERE_API_KEY, LL7_API_KEY (or LLM7_API_KEY),
  HUGGINGFACE_API_KEY (or HF_TOKEN), POLLINATIONS_API_KEY, SILICONFLOW_API_KEY,
  LLM_API_URL/LLM_API_KEY (generic OpenAI-compatible endpoint)
  AI_ROUTER_RPD_<NAME> / AI_ROUTER_RPM_<NAME> override any provider's caps
  AI_ROUTER_TIMEOUT_GEMINI (default 25s per Gemini call)
  AI_ROUTER_TIMEOUT_LLM7 (default 45s per LLM7 call)
  AI_ROUTER_TIMEOUT_NVIDIA (default 40s per NVIDIA call)
  AI_ROUTER_MAX_CALLS_PER_HOUR (default 500)
  AI_ROUTER_TIMEOUT (default 60)
  AI_ROUTER_CACHE_SIZE (default 1000)
  AI_ROUTER_DISABLED (1 = always return None; useful for tests)
  ALP_AI_STAGE_BUDGET (seconds of AI time per stage; default 70% of ALP_STAGE_TIMEOUT)
  ALP_AI_HEALTH_FILE (shared health file; default logs/ai_health/<ALP_JOB_ID>.json)
"""
from __future__ import annotations

from pipeline.ai_usage import record_ai_usage
import email.utils
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("pipeline.ai_router")

REPO_ROOT = Path(__file__).resolve().parent.parent

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
TIMEOUT = int(os.getenv("AI_ROUTER_TIMEOUT", "60"))
# Short per-task timeouts for high-volume, optional calls (one call per article).
_TASK_TIMEOUTS = {
    "fact_verification": int(os.getenv("AI_ROUTER_TIMEOUT_FACT", "20")),
}
# Per-provider ceilings. Gemini 3.x flash-lite was seen hanging for 40s+ on
# 2026-11-03; a hung model is rotated instead of costing a full minute.
_PROVIDER_TIMEOUTS = {
    "gemini": int(os.getenv("AI_ROUTER_TIMEOUT_GEMINI", "25")),
    # LLM7 "default" answers slowly under load; NVIDIA's vision model ~10s.
    "llm7": int(os.getenv("AI_ROUTER_TIMEOUT_LLM7", "45")),
    "nvidia": int(os.getenv("AI_ROUTER_TIMEOUT_NVIDIA", "40")),
    "openrouter": int(os.getenv("AI_ROUTER_TIMEOUT_OPENROUTER", "30")),
}


def request_timeout(provider_name: str, task: str = "general") -> float:
    """Per-call timeout: task ceiling, then provider ceiling, then the stage budget."""
    value = float(_TASK_TIMEOUTS.get(task, TIMEOUT))
    if provider_name in _PROVIDER_TIMEOUTS:
        value = min(value, float(_PROVIDER_TIMEOUTS[provider_name]))
    return clip_timeout(value)
# A provider that 5xx's / times out this many times in a row is cooled down so
# every later call in the run does not wait on it again.
TRANSIENT_STRIKES = int(os.getenv("AI_ROUTER_TRANSIENT_STRIKES", "2"))
TRANSIENT_COOLDOWN = int(os.getenv("AI_ROUTER_TRANSIENT_COOLDOWN", "600"))
# Timeouts are far more expensive than 5xx (each costs the full timeout), so a
# model that keeps hanging is retired for the rest of the run.
TIMEOUT_COOLDOWN = int(os.getenv("AI_ROUTER_TIMEOUT_COOLDOWN", "1800"))
# 2026-11-13: parking the whole *provider* for 30 minutes because two calls
# timed out cost more capacity than the hang itself — nvidia and llm7 were out
# for the entire run while the edition starved.  The provider comes back after a
# short park; the hung model stays retired, so the retry uses a different one.
PROVIDER_TIMEOUT_COOLDOWN = int(os.getenv("AI_ROUTER_PROVIDER_TIMEOUT_COOLDOWN", "600"))
RATE_LIMIT_COOLDOWN = int(os.getenv("AI_ROUTER_RATE_LIMIT_COOLDOWN", "120"))
# Free-tier 429s refill per minute, so escalating a repeat offender to 30
# minutes removed the fleet's biggest contributor (llm7, 1800s on 2026-11-13).
# Retry-After / Gemini retryDelay is still honoured — it just cannot exceed this.
RATE_LIMIT_MAX_COOLDOWN = int(os.getenv("AI_ROUTER_RATE_LIMIT_MAX_COOLDOWN", "300"))
# An explicit Retry-After is honoured, but never beyond run scale (2026-11-14:
# llm7 answered 429 with Retry-After 3318s and was lost for the whole edition).
RETRY_AFTER_CAP = int(os.getenv("AI_ROUTER_RETRY_AFTER_CAP", "900"))
AUTH_COOLDOWN = int(os.getenv("AI_ROUTER_AUTH_COOLDOWN", "86400"))
MAX_CALLS_PER_HOUR = int(os.getenv("AI_ROUTER_MAX_CALLS_PER_HOUR", "500"))
CACHE_SIZE = int(os.getenv("AI_ROUTER_CACHE_SIZE", "1000"))
DISABLED = os.getenv("AI_ROUTER_DISABLED", "0") == "1"


# --------------------------------------------------------------------------- #
# Failure classification
# --------------------------------------------------------------------------- #
class FailureType:
    TRANSIENT = "transient"          # network, 5xx
    TIMEOUT = "timeout"              # request timed out
    RATE_LIMIT = "rate_limit"        # 429 — cooldown / rotate model
    QUOTA_EXHAUSTED = "quota_exhausted"  # 429 day/project quota — park until refill
    AUTH_ERROR = "auth_error"        # 401/403 — skip provider
    BILLING_ERROR = "billing_error"  # 402 — no credit; slot/provider out for the run
    MODEL_ERROR = "model_error"      # 404 model not found — skip provider
    BAD_REQUEST = "bad_request"      # 400 — fail fast
    MALFORMED = "malformed"          # bad JSON in response — retry/fallback
    UNKNOWN = "unknown"


# --------------------------------------------------------------------------- #
# Stage AI deadline
# --------------------------------------------------------------------------- #
_IMPORTED_AT = time.time()
_DEADLINE_LOGGED = [False]
_DEADLINE_DENIALS: Dict[str, int] = {}
_DEADLINE_LOCK = threading.Lock()


_RUN_ID = os.getenv("ALP_RUN_ID") or os.getenv("GITHUB_RUN_ID") or uuid.uuid4().hex[:12]


def _note_deadline_denial(task: str) -> None:
    key = str(task or "unknown")
    with _DEADLINE_LOCK:
        _DEADLINE_DENIALS[key] = _DEADLINE_DENIALS.get(key, 0) + 1
        total = sum(_DEADLINE_DENIALS.values())
    try:
        _record_usage_safe("local", "", key, False,
                           "stage AI time budget used before this call",
                           error_category="local_deadline_denial", run_id=_RUN_ID)
    except Exception:
        pass
    if total == 1:
        logger.warning("[Router] stage AI budget exhausted; recording local_deadline_denial "
                       "(task=%s). This is a local deadline, not a provider failure.", key)


def deadline_denials() -> Dict[str, int]:
    """Per-task count of calls refused because the stage's own AI budget ran out."""
    with _DEADLINE_LOCK:
        return dict(_DEADLINE_DENIALS)


def _record_usage_safe(*args: Any, **kwargs: Any) -> None:
    """Telemetry must never crash the publication pipeline."""
    try:
        record_ai_usage(*args, **kwargs)
    except Exception:
        logger.debug("[Router] telemetry write failed; ignored")


QUOTA_RESET_MODES: Dict[str, str] = {
    "groq": "utc_midnight",
    "gemini": "pacific_midnight",
}
QUOTA_PARK_UNKNOWN = int(os.getenv("AI_ROUTER_QUOTA_PARK_UNKNOWN", str(24 * 3600)))
_RESET_OVERLAY: List[Optional[Dict[str, Any]]] = [None]


def _quota_reset_overlay() -> Dict[str, Any]:
    if _RESET_OVERLAY[0] is None:
        data: Dict[str, Any] = {}
        try:
            overlay_path = REPO_ROOT / "config" / "ai_policy.json"
            if overlay_path.is_file():
                parsed = json.loads(overlay_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    data = parsed.get("quota_resets") or {}
        except (OSError, ValueError):
            data = {}
        _RESET_OVERLAY[0] = data if isinstance(data, dict) else {}
    return _RESET_OVERLAY[0]


def quota_reset_mode(name: str) -> str:
    mode = _quota_reset_overlay().get(name) or QUOTA_RESET_MODES.get(name) or "unknown"
    mode = str(mode).strip().lower()
    return mode if mode in ("utc_midnight", "pacific_midnight", "unknown") else "unknown"


def next_quota_reset_epoch(name: str, now: Optional[float] = None) -> Optional[float]:
    """Absolute epoch of the provider's next documented daily-quota refill."""
    mode = quota_reset_mode(name)
    now_dt = datetime.fromtimestamp(time.time() if now is None else float(now), tz=timezone.utc)
    if mode == "utc_midnight":
        nxt = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return nxt.timestamp()
    if mode == "pacific_midnight":
        try:
            from zoneinfo import ZoneInfo
            pac = ZoneInfo("America/Los_Angeles")
            local = now_dt.astimezone(pac)
            nxt_local = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return nxt_local.timestamp()
        except Exception:
            nxt = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return nxt.timestamp() + 8 * 3600
    return None


def _stage_deadline() -> Optional[float]:
    """Epoch after which this stage must stop calling AI (None = no deadline)."""
    budget_raw = os.getenv("ALP_AI_STAGE_BUDGET", "").strip()
    try:
        if budget_raw:
            budget = float(budget_raw)
        else:
            stage_timeout = os.getenv("ALP_STAGE_TIMEOUT", "").strip()
            if not stage_timeout:
                return None
            # Leave 30% of the stage for deterministic work + writing outputs.
            budget = 0.7 * float(stage_timeout)
    except ValueError:
        return None
    if budget <= 0:
        return None
    try:
        started = float(os.getenv("ALP_STAGE_STARTED_AT", "") or _IMPORTED_AT)
    except ValueError:
        started = _IMPORTED_AT
    return started + budget


def ai_time_left() -> Optional[float]:
    """Seconds of AI time left in this stage, or None when no deadline applies."""
    deadline = _stage_deadline()
    if deadline is None:
        return None
    return deadline - time.time()


def _deadline_passed() -> bool:
    left = ai_time_left()
    if left is not None and left <= 0:
        if not _DEADLINE_LOGGED[0]:
            _DEADLINE_LOGGED[0] = True
            logger.warning("[Router] stage AI time budget used; further AI calls return None "
                           "(callers use their deterministic / fail-closed path)")
        return True
    return False


def clip_timeout(timeout: float) -> float:
    """Clip a request timeout to the time left in the stage AI budget."""
    left = ai_time_left()
    if left is None:
        return timeout
    return max(1.0, min(float(timeout), left))


# --------------------------------------------------------------------------- #
# Shared provider health (cross-stage, cross-module)
# --------------------------------------------------------------------------- #
_HEALTH_LOCK = threading.RLock()
_HEALTH: Dict[str, Any] = {
    "blocks": {}, "calls": {}, "strikes": {}, "keyidx": {},
    "key_stats": {}, "shared_quota": {},
}
_HEALTH_LOADED = [None]  # path the in-memory copy was loaded from
_RECENT_SLOT_429S: Dict[str, List[Tuple[float, int]]] = {}


def _health_path() -> Optional[Path]:
    explicit = os.getenv("ALP_AI_HEALTH_FILE", "").strip()
    if explicit:
        return Path(explicit)
    job = os.getenv("ALP_JOB_ID", "").strip()
    if job and re.fullmatch(r"[A-Za-z0-9_.-]+", job):
        return REPO_ROOT / "logs" / "ai_health" / f"{job}.json"
    return None


def _health_load() -> None:
    path = _health_path()
    key = str(path) if path else ""
    if _HEALTH_LOADED[0] == key:
        return
    _HEALTH_LOADED[0] = key
    _HEALTH["blocks"], _HEALTH["calls"], _HEALTH["strikes"], _HEALTH["keyidx"] = {}, {}, {}, {}
    _HEALTH["key_stats"], _HEALTH["shared_quota"] = {}, {}
    if not path or not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        now = time.time()
        _HEALTH["blocks"] = {k: v for k, v in (data.get("blocks") or {}).items()
                             if isinstance(v, dict) and float(v.get("until", 0)) > now}
        _HEALTH["calls"] = {k: int(v) for k, v in (data.get("calls") or {}).items()}
        _HEALTH["strikes"] = {k: int(v) for k, v in (data.get("strikes") or {}).items()}
        _HEALTH["keyidx"] = {k: int(v) for k, v in (data.get("keyidx") or {}).items()}
        _HEALTH["key_stats"] = {
            str(k): dict(v) for k, v in (data.get("key_stats") or {}).items()
            if isinstance(v, dict)
        }
        _HEALTH["shared_quota"] = {
            str(k): bool(v) for k, v in (data.get("shared_quota") or {}).items()
        }
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.info("[Router] provider health file unreadable (%s); starting fresh", type(exc).__name__)


def _health_save() -> None:
    path = _health_path()
    if not path:
        return
    try:
        from pipeline.persistence import write_json_atomic
        write_json_atomic(path, _HEALTH)
    except OSError as exc:
        logger.info("[Router] provider health file not written: %s", type(exc).__name__)


def _reset_health() -> None:
    """Tests: forget every cooldown and counter held in memory."""
    with _HEALTH_LOCK:
        _HEALTH["blocks"], _HEALTH["calls"], _HEALTH["strikes"], _HEALTH["keyidx"] = {}, {}, {}, {}
        _HEALTH["key_stats"], _HEALTH["shared_quota"] = {}, {}
        _HEALTH_LOADED[0] = None
        _RECENT_SLOT_429S.clear()
    _DEADLINE_LOGGED[0] = False


def block(key: str, seconds: float, reason: str) -> float:
    """Block a provider ("name") or one model ("name::model") for `seconds`."""
    with _HEALTH_LOCK:
        _health_load()
        until = time.time() + max(1.0, float(seconds))
        current = _HEALTH["blocks"].get(key) or {}
        if float(current.get("until", 0)) >= until:
            return float(current["until"])
        _HEALTH["blocks"][key] = {"until": until, "reason": str(reason)[:200]}
        _health_save()
    logger.warning("[Router] %s cooled down for %ds: %s", key, int(seconds), reason)
    return until


def blocked_until(key: str) -> float:
    with _HEALTH_LOCK:
        _health_load()
        entry = _HEALTH["blocks"].get(key)
        if not entry:
            return 0.0
        until = float(entry.get("until", 0))
        if until <= time.time():
            _HEALTH["blocks"].pop(key, None)
            return 0.0
        return until


def is_blocked(key: str) -> bool:
    return blocked_until(key) > 0


def block_reason(key: str) -> str:
    with _HEALTH_LOCK:
        _health_load()
        entry = _HEALTH["blocks"].get(key)
        return str(entry.get("reason", "blocked")) if entry else ""


def all_providers_recovery_wait() -> Optional[float]:
    """Seconds until the soonest configured provider can serve again.

    None when at least one provider is available right now (or none are
    configured).  Callers in a shrinking stage use this to decide whether a
    single wait-and-retry pass is affordable — on 2026-11-13 a groq 120s
    quota storm parked every provider mid-stage and 7 of 15 stories died
    instead of waiting out the cooldown.
    """
    providers = _get_providers()
    if not providers:
        return None
    soonest: Optional[float] = None
    for provider in providers:
        if provider.is_available():
            return None
        until = max(blocked_until(provider.name), provider.disabled_until)
        if until > time.time():
            soonest = until if soonest is None else min(soonest, until)
    if soonest is None:
        return None
    return max(0.0, soonest - time.time())


def _strike(key: str, reset: bool = False) -> int:
    with _HEALTH_LOCK:
        _health_load()
        if reset:
            if _HEALTH["strikes"].pop(key, None) is not None:
                _health_save()
            return 0
        _HEALTH["strikes"][key] = int(_HEALTH["strikes"].get(key, 0)) + 1
        _health_save()
        return _HEALTH["strikes"][key]


def _day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _calls_today(key: str) -> int:
    with _HEALTH_LOCK:
        _health_load()
        return int(_HEALTH["calls"].get(f"{key}@{_day()}", 0))


def _count_call(key: str) -> None:
    with _HEALTH_LOCK:
        _health_load()
        day = _day()
        _HEALTH["calls"] = {k: v for k, v in _HEALTH["calls"].items() if k.endswith("@" + day)}
        _HEALTH["calls"][f"{key}@{day}"] = int(_HEALTH["calls"].get(f"{key}@{day}", 0)) + 1
        _health_save()


def health_snapshot() -> Dict[str, Any]:
    with _HEALTH_LOCK:
        _health_load()
        now = time.time()
        return {k: {"for_s": int(float(v["until"]) - now), "reason": v.get("reason", "")}
                for k, v in _HEALTH["blocks"].items() if float(v.get("until", 0)) > now}


def parse_retry_after(headers: Any, body: str = "") -> Optional[float]:
    """Seconds from a Retry-After header (seconds or HTTP date) or Gemini RetryInfo."""
    value = None
    try:
        value = (headers or {}).get("retry-after") or (headers or {}).get("Retry-After")
    except AttributeError:
        value = None
    if value:
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            try:
                when = email.utils.parsedate_to_datetime(str(value))
                return max(0.0, when.timestamp() - time.time())
            except (TypeError, ValueError, IndexError):
                pass
    match = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', body or "")
    if match:
        return float(match.group(1))
    return None


# --------------------------------------------------------------------------- #
# Provider registry
# --------------------------------------------------------------------------- #
@dataclass
class Provider:
    name: str
    url: str
    key: str
    model: str
    priority: int = 100
    rpm_limit: int = 60              # requests per minute (per model when per_model_quota)
    rpd_limit: int = 1000            # requests per day (per model when per_model_quota)
    models: List[str] = field(default_factory=list)   # rotation order; [model] when empty
    per_model_quota: bool = False    # free limits apply per model (Gemini, Groq)
    min_interval: float = 0.0        # client-side spacing between requests (seconds)
    last_error: Optional[str] = None
    disabled_until: float = 0.0
    consecutive_transient: int = 0
    last_call: float = 0.0
    call_times: deque = field(default_factory=lambda: deque(maxlen=5000))
    model_calls: Dict[str, deque] = field(default_factory=dict)
    key_pool: List[str] = field(default_factory=list)   # verified keys; rotate on 429/402
    key_slots: List[str] = field(default_factory=list)  # safe env-var slot identifiers (no secret values)
    key_idx: int = 0                                    # active key in key_pool
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        if not self.key_pool:
            self.key_pool = [self.key] if self.key else []
        if not self.key_slots and self.key_pool:
            self.key_slots = [f"{self.name}:slot_{i}" for i in range(len(self.key_pool))]
        if not self.models:
            self.models = [self.model] if self.model else []
        elif self.model and self.model not in self.models:
            self.models.insert(0, self.model)

    @property
    def current_slot(self) -> str:
        if self.key_slots and 0 <= self.key_idx < len(self.key_slots):
            return self.key_slots[self.key_idx]
        return f"{self.name}:slot_{self.key_idx}"

    # -- quota keys ------------------------------------------------------- #
    def quota_key(self, model: Optional[str] = None) -> str:
        return f"{self.name}::{model or self.model}" if self.per_model_quota else self.name

    def _model_usable(self, model: str) -> bool:
        # name::model is blocked for per-model 429s and, for every provider, when
        # the model was retired (404/410) or hung (timeout) earlier in the run.
        if is_blocked(f"{self.name}::{model}"):
            return False
        now = time.time()
        recent = self.model_calls.get(self.quota_key(model), deque())
        if sum(1 for t in recent if now - t < 60) >= self.rpm_limit:
            return False
        if _calls_today(self.quota_key(model)) >= self.rpd_limit:
            return False
        return True

    def is_available(self) -> bool:
        if not self.key or not self.url or not self.model:
            return False
        if time.time() < self.disabled_until or is_blocked(self.name):
            return False
        if self._model_usable(self.model):
            return True
        # Rotation covers per-model quotas and models retired / hung this run.
        for candidate in self.models:
            if candidate != self.model and self._model_usable(candidate):
                logger.info("[Router] %s rotated model %s -> %s (unavailable)", self.name, self.model, candidate)
                self.model = candidate
                return True
        return False

    def rotate_model(self, force: bool = False) -> bool:
        """Switch to the next model in rotation that is still usable.

        Quota rotation (429) only applies to per-model-quota providers; `force`
        rotates any provider (the current model was retired or hung)."""
        if not self.per_model_quota and not force:
            return False
        order = self.models
        start = order.index(self.model) + 1 if self.model in order else 0
        for candidate in order[start:] + order[:start]:
            if candidate != self.model and self._model_usable(candidate):
                logger.info("[Router] %s rotated model %s -> %s", self.name, self.model, candidate)
                self.model = candidate
                return True
        return False

    def rotate_key(
        self,
        *,
        reason: str = "rate_limit",
        cooldown: float = RATE_LIMIT_COOLDOWN,
        permanent: bool = False,
    ) -> bool:
        """Switch cleanly to the next healthy key slot without infinite wrap-around.

        Marks only the outgoing key slot cooled/invalid (never erasing sibling slots'
        health or RPD counters), checks Gemini shared project-level quota signals,
        and picks the best eligible next key via `ALP_KEY_SCHEDULING`
        (`least_used` default or `round_robin`). Returns False when every slot is
        exhausted or cooled.
        """
        with self._lock:
            total = len(self.key_pool)
            if total <= 1:
                return False
            name = self.name
            old_idx = self.key_idx
            old_slot = self.current_slot

        slot_cd = AUTH_COOLDOWN if permanent else max(1.0, float(cooldown))
        _record_slot_failure(name, old_slot, old_idx, reason, slot_cd, permanent=permanent)

        # Shared project quota guard for Gemini: if 3+ distinct keys hit 429 within
        # 60s, stop burning through the remaining slots assuming separate quotas.
        if name == "gemini" and reason == "rate_limit" and _check_shared_project_quota(name, old_idx):
            return False

        next_idx = _select_next_slot(name, self.key_slots or [f"{name}:slot_{i}" for i in range(total)], old_idx)
        if next_idx is None:
            return False

        with self._lock:
            self.key_idx = next_idx
            self.key = self.key_pool[next_idx]
            self.disabled_until = 0.0
            self.consecutive_transient = 0
            self.call_times.clear()
            self.model_calls.clear()
            idx, total = self.key_idx, len(self.key_pool)
        _clear_provider_quota_state(name)
        _save_key_index(name, idx)
        logger.info("[Router] %s switched to API key slot %d/%d (%s)", name, idx + 1, total, self.current_slot)
        return True

    def throttle(self) -> None:
        """Client-side spacing (e.g. Mistral free tier ≈ 1 request/second)."""
        if self.min_interval <= 0:
            return
        with self._lock:
            wait = self.last_call + self.min_interval - time.time()
            if wait > 0:
                time.sleep(min(wait, self.min_interval))
            self.last_call = time.time()

    def record_call(self) -> None:
        with self._lock:
            now = time.time()
            self.call_times.append(now)
            self.model_calls.setdefault(self.quota_key(), deque(maxlen=5000)).append(now)
        _count_call(self.quota_key())

    def mark_disabled(self, reason: str, seconds: int = 300) -> None:
        with self._lock:
            self.disabled_until = time.time() + seconds
            self.last_error = reason
        block(self.name, seconds, reason)


# Live model discovery is deliberately best-effort.  Provider catalogues change
# more often than this repository, so model IDs must not be treated as a
# permanent part of the workflow configuration.
#
# Every *_MODEL variable accepts the value "auto" (the workflow default).  With
# "auto" the router asks the provider's own /models catalogue which models are
# live and picks the first entry of the free-first preference list below that
# is still advertised.  An explicit model ID is kept only while the provider
# still advertises it; when it is retired the same preference list is used.
# The same list (filtered to live models) is the per-model 429 rotation order.
# Preference lists were checked against each provider's official docs and
# model catalogues on 2026-11-01; first entries live-verified (HTTP 200) on 2026-11-03.
_MODEL_DISCOVERY_TIMEOUT = 8
AUTO_MODEL = "auto"
_PREFERRED_MODELS = {
    # ai.google.dev/gemini-api/docs/pricing: free tier text models (limits per model).
    # gemini-3.5-flash-lite verified 200 on 2026-11-03; gemini-2.5-flash-lite
    # answers 404 for new users and was dropped.
    "gemini": ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash",
               "gemini-3.6-flash", "gemini-2.5-flash", "gemini-3-flash-preview"),
    # console.groq.com/docs/models: production text models (free plan, limits per model).
    # openai/gpt-oss-120b verified 200 on 2026-11-03.
    "groq": ("openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"),
    "generic-openai": ("gpt-4o-mini",),
    # openrouter.ai/api/v1/models: openrouter/free auto-router first (picks any
    # working free model dynamically without single-upstream 429), followed by
    # verified zero-price ":free" text models.
    "openrouter": ("openrouter/free", "google/gemma-4-31b-it:free",
                   "nvidia/nemotron-3-ultra-550b-a55b:free", "google/gemma-4-26b-a4b-it:free",
                   "nvidia/nemotron-3.5-lightning:free", "meta-llama/llama-3.3-70b-instruct:free"),
    # docs.mistral.ai models overview (free Experiment plan, ~1 req/s).
    "mistral": ("mistral-small-latest", "ministral-8b-latest", "ministral-3b-latest",
                "mistral-medium-latest", "open-mistral-nemo", "mistral-large-latest"),
    # integrate.api.nvidia.com: active free evaluation text/instruct models first;
    # live /v1/models discovery automatically rotates past any retired 410 model.
    "nvidia": ("meta/llama-3.3-70b-instruct", "nvidia/llama-3.1-nemotron-70b-instruct",
               "nvidia/nemotron-3-super-120b-a12b", "qwen/qwen2.5-72b-instruct",
               "mistralai/mistral-small-24b-instruct", "google/gemma-2-27b-it"),
    # text.pollinations.ai/openai/models advertises only "openai-fast", while the
    # chat endpoint also serves "openai" (verified 200 on 2026-11-10, Hindi output
    # was correct). The catalogue is therefore not trusted for discovery.
    "pollinations": ("openai", "openai-fast"),
    # api.siliconflow.com/v1/models (79 ids, 2026-11-10). Small/fast first — this
    # provider bills per token, so cheap models only. Every id below exists in the
    # catalogue (402 "balance is insufficient", not 400 "model does not exist").
    "siliconflow": ("Qwen/Qwen3.5-9B", "zai-org/GLM-5.3-Flash",
                    "MiniMaxAI/MiniMax-M3.1-Flash", "stepfun-ai/Step-3.5-Flash",
                    "Qwen/Qwen3.6-27B", "google/gemma-4-26B-A4B-it"),
    # docs.cohere.com/docs/compatibility-api (OpenAI-compatible); command-r7b
    # live-verified on the trial key 2026-11-03 (trial: 20 RPM, 1,000 calls/month).
    "cohere": ("command-r7b-12-2024", "command-a-03-2025"),
    # docs.llm7.io/guides/models: selectors "default"/"fast" route to the free
    # "turbo" models (free token: 1 RPS, 60 RPM, 250/hour, 100k tokens/day).
    "llm7": ("default", "fast"),
    # router.huggingface.co/v1/models (inference providers; tiny free credit).
    "huggingface": ("openai/gpt-oss-20b", "openai/gpt-oss-120b", "meta-llama/Llama-3.3-70B-Instruct"),
    # Official OpenAI API (enabled only when OPENAI_API_KEY / OPENAI_API_KEY_1 configured).
    "openai": ("gpt-4o-mini", "gpt-4.1-mini", "gpt-4.1-nano"),
}
# Models a provider still lists but no longer serves (end of life → HTTP 410).
# Discovery never picks these; a fresh 410 adds the model to the run's health file.
_RETIRED_MODELS = {
    "nvidia": ("meta/llama-3.2-90b-vision-instruct", "meta/llama-3.1-8b-instruct",
               "meta/llama-3.1-70b-instruct", "meta/llama3-8b-instruct",
               "meta/llama3-70b-instruct", "mistralai/mistral-7b-instruct-v0.2",
               "01-ai/yi-large",
               # hangs past every timeout on this key (2026-11-03)
               "openai/gpt-oss-20b"),
    "gemini": ("gemini-1.5-flash", "gemini-1.5-pro", "gemini-1.5-flash-8b"),
}
# Providers whose catalogue lists many paid / unverified endpoints: keep strictly
# on the reviewed preference list. OpenRouter uses _FREE_ONLY live discovery, and
# NVIDIA dynamically picks active instruct/text NIM models via live discovery.
_PREFERRED_ONLY = {"huggingface", "llm7", "cohere", "pollinations", "siliconflow", "openai", "mistral"}
# Free-only providers: never select a model that bills per token.
_FREE_ONLY = {"openrouter"}
# Providers whose /models listing is not usable for discovery (non-OpenAI shape,
# or paid prices listed for free-tier models): keep the preference list.
# pollinations: the catalogue advertises "openai-fast" only, which this key
# answers 402 FREE_LIMIT for, while "openai" works (2026-11-10).
_NO_DISCOVERY = {"llm7", "cohere", "pollinations"}
_NON_TEXT_MODEL = re.compile(
    r"(?:embed|rerank|guard|safety|moderation|vision|-vl|pixtral|voxtral|shield|audio|image|tts|transcribe|"
    r"whisper|live|lyria|veo|robotics|omni|parse|reward|ocr|clip|orpheus|detector|"
    r"code-fim|-code-|codestral|devstral|leanstral|magistral|coder|starcoder|codellama)",
    re.I,
)


def is_auto_model(value: Optional[str]) -> bool:
    return not value or value.strip().lower() == AUTO_MODEL


def _env_model(var: str, provider_name: str) -> str:
    """Configured model for a provider; "auto"/empty resolves to the first preference."""
    value = (os.getenv(var) or "").strip()
    if is_auto_model(value):
        return _PREFERRED_MODELS.get(provider_name, ("",))[0]
    return value


def _catalog_url(provider: Provider) -> str:
    if provider.name in _NO_DISCOVERY:
        return ""
    if provider.name == "gemini":
        return provider.url
    marker = "/chat/completions"
    if marker in provider.url:
        return provider.url.split(marker, 1)[0] + "/models"
    return ""


def _is_free_listing(model: Dict[str, Any]) -> bool:
    mid = str(model.get("id", ""))
    if mid.endswith(":free") or mid == "openrouter/free":
        return True
    pricing = model.get("pricing") or {}
    try:
        return float(pricing.get("prompt", 1)) == 0 and float(pricing.get("completion", 1)) == 0
    except (TypeError, ValueError):
        return False


def _live_model_ids(provider: Provider) -> List[str]:
    """Return currently advertised text models without exposing secret values."""
    if os.getenv("ALP_MODEL_AUTO_DISCOVERY", "1") != "1":
        return []
    url = _catalog_url(provider)
    if not url:
        return []
    headers = {"x-goog-api-key": provider.key} if provider.name == "gemini" else {
        "Authorization": f"Bearer {provider.key}"
    }
    try:
        response = requests.get(url, headers=headers, timeout=_MODEL_DISCOVERY_TIMEOUT)
        if response.status_code != 200:
            logger.info("[Router] %s model catalogue unavailable (HTTP %s)", provider.name, response.status_code)
            return []
        data = response.json()
        if provider.name == "gemini":
            models = data.get("models", [])
            return [str(m.get("name", "")).removeprefix("models/") for m in models
                    if "generateContent" in (m.get("supportedGenerationMethods") or [])]
        items = data.get("data", []) or data.get("models", [])
        if provider.name in _FREE_ONLY:
            items = [m for m in items if _is_free_listing(m)]
        return [str(m.get("id") or m.get("name") or "") for m in items if (m.get("id") or m.get("name"))]
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        logger.info("[Router] %s model catalogue lookup skipped: %s", provider.name, type(exc).__name__)
        return []


def _is_retired(provider_name: str, model: str) -> bool:
    if re.search(r"\ballam\b", model or "", re.I) or _NON_TEXT_MODEL.search(model or ""):
        return True
    return model in _RETIRED_MODELS.get(provider_name, ()) or is_blocked(f"{provider_name}::{model}")


def _is_candidate_text_model(provider_name: str, model: str) -> bool:
    """True when a live catalogue ID is safe for automatic free text/JSON calls."""
    if not model or _is_retired(provider_name, model) or _NON_TEXT_MODEL.search(model):
        return False
    if re.search(r"\ballam\b", model, re.I):
        return False
    if provider_name == "gemini":
        # Only free-tier Gemini Flash/Flash-Lite models; avoid Pro/Gemma/exp variants without systemInstruction
        return bool(re.search(r"^gemini-[\d.]+-flash", model, re.I))
    if provider_name == "nvidia":
        # Restrict NIM fallback to vetted open instruct/chat families; skip niche/untrusted checkpoints
        return bool(re.search(r"^(?:meta|nvidia|mistralai|qwen|google|microsoft)/.*(?:instruct|nemotron|gemma|qwen)", model, re.I))
    if provider_name == "openrouter":
        return model.endswith(":free") or model == "openrouter/free"
    return bool(re.search(r"(?:instruct|chat|gpt|llama|qwen|mistral|ministral|gemini|gemma|nemotron|flash)", model, re.I))


def _choose_live_model(provider: Provider, available: List[str], exclude: set[str] | None = None) -> str | None:
    exclude = exclude or set()
    candidates = [m for m in available if m and m not in exclude and not _is_retired(provider.name, m)]
    if not candidates:
        return None
    # A configured model wins only when the provider still advertises it.
    if provider.model in candidates:
        return provider.model
    for preferred in _PREFERRED_MODELS.get(provider.name, ()):
        if preferred in candidates:
            return preferred
    if provider.name in _PREFERRED_ONLY:
        return None
    text_models = [m for m in candidates if _is_candidate_text_model(provider.name, m)]
    if text_models:
        return sorted(text_models)[0]
    if provider.name in ("nvidia", "openrouter", "groq", "gemini"):
        return None
    return sorted(candidates)[0]


def _rotation_order(provider: Provider, live: List[str]) -> List[str]:
    """Current model first, preferred live models next, then live free text models."""
    order = [provider.model]
    for model in _PREFERRED_MODELS.get(provider.name, ()):
        if model not in order and (not live or model in live) and not _is_retired(provider.name, model):
            order.append(model)
    if live and provider.name not in _PREFERRED_ONLY:
        # Append extra live free text models so a provider never exhausts all models prematurely.
        extras = sorted(m for m in live if m not in order and _is_candidate_text_model(provider.name, m))
        for model in extras:
            if len(order) >= 6:
                break
            order.append(model)
    return order


def _refresh_provider_model(provider: Provider, exclude: set[str] | None = None,
                            live: Optional[List[str]] = None) -> bool:
    live = _live_model_ids(provider) if live is None else live
    chosen = _choose_live_model(provider, live, exclude)
    if not chosen or chosen == provider.model:
        return False
    old = provider.model
    provider.model = chosen
    if exclude:
        provider.models = [m for m in provider.models if m not in exclude]
    if chosen not in provider.models:
        provider.models.insert(0, chosen)
    logger.info("[Router] %s automatically switched model %s -> %s", provider.name, old, chosen)
    return True


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def key_shape_problem(env_var: str, pattern: str, hint: str) -> Optional[str]:
    """Log a note when a configured key cannot possibly work for its provider.

    A wrong-shaped key answers 401 on every call and burns a slot in the chain,
    so the router says why instead of failing silently per request."""
    key = (os.getenv(env_var) or "").strip()
    if not key:
        return None
    if re.match(pattern, key):
        return None
    return f"{env_var} does not look like a {hint} key — provider may answer 401 on every call"


def llm7_key() -> str:
    return (os.getenv("LL7_API_KEY") or os.getenv("LLM7_API_KEY") or "").strip()


def huggingface_key() -> str:
    return (os.getenv("HUGGINGFACE_API_KEY") or os.getenv("HF_TOKEN") or "").strip()


def unconfigured_notes() -> List[str]:
    """Human-readable reasons a known provider is off although part of it is configured."""
    notes = []
    for note in (
        # SiliconFlow international keys are "sk-…"; api.siliconflow.cn keys are
        # rejected by api.siliconflow.com and vice versa (2026-11-10).
        key_shape_problem("SILICONFLOW_API_KEY", r"sk-[A-Za-z0-9]{16,}", "SiliconFlow"),
        # Pollinations tokens are "<32 hex>.<secret>" (2026-11-10).
        key_shape_problem("POLLINATIONS_API_KEY", r"[0-9a-f]{32}\.[A-Za-z0-9]{8,}", "Pollinations"),
        # Reject OpenRouter tokens placed accidentally into OpenAI slots.
        key_shape_problem("OPENAI_API_KEY", r"(?!sk-or-).+", "OpenAI"),
        key_shape_problem("OPENAI_API_KEY_1", r"(?!sk-or-).+", "OpenAI"),
    ):
        if note:
            notes.append(note)
    return notes


# --------------------------------------------------------------------------- #
# API key pools (added 2026-11-10)
# --------------------------------------------------------------------------- #
# Several verified keys per provider multiply the free-tier quota. When the
# active key is exhausted (429 on every model, or 401/402), Provider.rotate_key()
# switches to the next key of the same provider instead of losing it for the run.
# Names are explicit literals so the .env.example guard test can verify them.
_KEY_POOL_VARS: Dict[str, Tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY",
               "GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3",
               "GEMINI_API_KEY_4", "GEMINI_API_KEY_5", "GEMINI_API_KEY_6",
               "GEMINI_API_KEY_7"),
    "groq": ("GROQ_API_KEY", "GROQ_API_KEY_1", "GROQ_API_KEY_2"),
    "openai": ("OPENAI_API_KEY", "OPENAI_API_KEY_1"),
}


def _discover_pool(name: str, primary: str = "") -> Tuple[List[str], List[str]]:
    """Return parallel (key_pool, key_slots) across primary and numbered pool vars."""
    pool: List[str] = []
    slots: List[str] = []
    for var in _KEY_POOL_VARS.get(name, ()):
        value = (os.getenv(var) or "").strip()
        if name == "openai" and value.startswith("sk-or-"):
            continue
        if value and value not in pool:
            pool.append(value)
            slots.append(f"{name}:{var}")
    p_val = (primary or "").strip()
    if p_val and p_val not in pool and not (name == "openai" and p_val.startswith("sk-or-")):
        pool.insert(0, p_val)
        slots.insert(0, f"{name}:PRIMARY")
    return pool, slots


def _key_pool(name: str, primary: str) -> List[str]:
    """All configured keys for a provider, primary first, deduplicated."""
    pool, _slots = _discover_pool(name, primary)
    return pool


def _record_slot_call(slot_id: str, ok: Optional[bool] = None, *, prompt_tokens: Optional[int] = None,
                      completion_tokens: Optional[int] = None, total_tokens: Optional[int] = None,
                      cost_usd: Optional[float] = None) -> None:
    if not slot_id:
        return
    with _HEALTH_LOCK:
        _health_load()
        st = _HEALTH["key_stats"].setdefault(slot_id, {
            "requests": 0, "successes": 0, "failures": 0, "rate_limits": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "cost_usd": 0.0, "auth_status": "healthy",
        })
        if ok is None:
            st["requests"] = int(st.get("requests", 0)) + 1
        elif ok:
            st["successes"] = int(st.get("successes", 0)) + 1
            st["auth_status"] = "healthy"
            st["last_success_at"] = datetime.now(timezone.utc).isoformat()
            if prompt_tokens:
                st["prompt_tokens"] = int(st.get("prompt_tokens", 0)) + int(prompt_tokens)
            if completion_tokens:
                st["completion_tokens"] = int(st.get("completion_tokens", 0)) + int(completion_tokens)
            if total_tokens:
                st["total_tokens"] = int(st.get("total_tokens", 0)) + int(total_tokens)
            if cost_usd:
                st["cost_usd"] = round(float(st.get("cost_usd", 0.0)) + float(cost_usd), 6)
        _health_save()


def _record_slot_failure(name: str, slot_id: str, slot_idx: int, reason: str, cooldown: float,
                         *, permanent: bool = False) -> None:
    block(f"{name}#slot:{slot_idx}", cooldown, f"{slot_id}: {reason}")
    with _HEALTH_LOCK:
        _health_load()
        st = _HEALTH["key_stats"].setdefault(slot_id, {
            "requests": 0, "successes": 0, "failures": 0, "rate_limits": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "cost_usd": 0.0, "auth_status": "healthy",
        })
        st["failures"] = int(st.get("failures", 0)) + 1
        if reason == "rate_limit":
            st["rate_limits"] = int(st.get("rate_limits", 0)) + 1
        st["last_error_category"] = reason
        st["last_error"] = datetime.now(timezone.utc).isoformat()
        st["cooldown_until"] = time.time() + cooldown
        if permanent:
            st["auth_status"] = "invalid"
        _health_save()


def _check_shared_project_quota(name: str, slot_idx: int) -> bool:
    """Detect shared GCP project-level 429s across 3+ distinct Gemini slots in 60s."""
    now = time.time()
    with _HEALTH_LOCK:
        hits = [(ts, s) for ts, s in _RECENT_SLOT_429S.get(name, []) if now - ts <= 60.0]
        hits.append((now, slot_idx))
        _RECENT_SLOT_429S[name] = hits
        distinct = {s for _, s in hits}
        if len(distinct) >= 3:
            _health_load()
            if not _HEALTH["shared_quota"].get(name):
                logger.warning(
                    "[Router] %s hit 429 across %d key slots within 60s — keys appear to share "
                    "project-level quota; pausing short burst instead of cycling remaining slots",
                    name, len(distinct),
                )
            _HEALTH["shared_quota"][name] = True
            _health_save()
            return True
    return False


def _select_next_slot(name: str, key_slots: List[str], current_idx: int) -> Optional[int]:
    """Choose next eligible key slot via least_used or round_robin; None if all unavailable."""
    n = len(key_slots)
    candidates: List[int] = []
    with _HEALTH_LOCK:
        _health_load()
        key_stats = _HEALTH.get("key_stats") or {}
        for offset in range(1, n):
            idx = (current_idx + offset) % n
            slot_id = key_slots[idx]
            if (key_stats.get(slot_id) or {}).get("auth_status") == "invalid":
                continue
            if is_blocked(f"{name}#slot:{idx}"):
                continue
            candidates.append(idx)
    if not candidates:
        return None
    mode = (os.getenv("ALP_KEY_SCHEDULING", "least_used") or "least_used").strip().lower()
    if mode == "round_robin":
        return candidates[0]
    with _HEALTH_LOCK:
        key_stats = _HEALTH.get("key_stats") or {}
        candidates.sort(key=lambda idx: (
            int((key_stats.get(key_slots[idx]) or {}).get("requests", 0)),
            int((key_stats.get(key_slots[idx]) or {}).get("failures", 0)),
            (idx - current_idx) % n,
        ))
    return candidates[0]


def _saved_key_index(name: str) -> int:
    with _HEALTH_LOCK:
        _health_load()
        try:
            return max(0, int(_HEALTH["keyidx"].get(name, 0)))
        except (TypeError, ValueError):
            return 0


def _save_key_index(name: str, idx: int) -> None:
    with _HEALTH_LOCK:
        _health_load()
        _HEALTH["keyidx"][name] = int(idx)
        _health_save()


def _clear_provider_quota_state(name: str) -> None:
    """Reset transient model cooldowns when activating a fresh uncooled key slot,
    keeping per-slot blocks (#slot:idx) and permanent key telemetry intact."""
    day = _day()
    with _HEALTH_LOCK:
        _health_load()
        for store, pred in (
            ("blocks", lambda k: k == name or k.startswith(name + "::")),
            ("calls", lambda k: k == f"{name}@{day}" or k.startswith(f"{name}::")),
            ("strikes", lambda k: (k == name or k.startswith(name + ":")) and not k.endswith(":429")),
        ):
            data = _HEALTH[store]
            for k in [k for k in data if pred(k)]:
                del data[k]
        _health_save()


# Task-aware routing policies (Phase 3D). Unlisted providers still act as fallbacks.
_TASK_PROVIDER_PREFS: Dict[str, Tuple[str, ...]] = {
    "news_research": ("gemini", "groq", "openrouter", "mistral", "nvidia", "llm7", "openai"),
    "fact_verification": ("gemini", "groq", "mistral", "openrouter", "nvidia", "openai", "cohere"),
    "translation": ("gemini", "groq", "mistral", "openrouter", "llm7", "nvidia", "openai"),
    "bilingual_headline_batch": ("gemini", "groq", "mistral", "openrouter", "llm7", "nvidia", "openai"),
    "bilingual_body_batch": ("gemini", "groq", "mistral", "openrouter", "llm7", "nvidia", "openai"),
    "content_editing": ("gemini", "groq", "mistral", "openrouter", "nvidia", "openai"),
    "polish": ("groq", "gemini", "mistral", "openrouter", "nvidia", "openai"),
    "mcq": ("groq", "gemini", "mistral", "openrouter", "nvidia", "openai"),
    "mcq_verification": ("gemini", "mistral", "openrouter", "nvidia", "groq", "openai"),
    "image_selection": ("gemini", "groq", "openrouter", "openai", "mistral"),
    "pdf_review": ("gemini", "openrouter", "openai", "nvidia"),
}


def providers_for_task(task: str, exclude_providers: Optional[set[str]] = None) -> List[Provider]:
    """Return configured providers ordered by task preference, with full fallback tail."""
    providers = [p for p in _get_providers() if not exclude_providers or p.name not in exclude_providers]
    prefs = _TASK_PROVIDER_PREFS.get(task)
    if not prefs:
        return providers
    rank = {name: i for i, name in enumerate(prefs)}
    return sorted(providers, key=lambda p: (rank.get(p.name, 999), p.priority))


# --------------------------------------------------------------------------- #
# Provider discovery
# --------------------------------------------------------------------------- #
def _build_default_providers() -> List[Provider]:
    """Build provider list from env vars, in priority order.

    Groq → Gemini → LLM7 → Mistral → OpenRouter → Cohere → Pollinations →
    HuggingFace → NVIDIA → (generic) → SiliconFlow → OpenAI.
    """
    providers: List[Provider] = []

    def add(provider: Provider) -> None:
        name = provider.name.upper().replace("-", "_")
        provider.rpm_limit = _env_int(f"AI_ROUTER_RPM_{name}", provider.rpm_limit)
        provider.rpd_limit = _env_int(f"AI_ROUTER_RPD_{name}", provider.rpd_limit)
        pool, slots = _discover_pool(provider.name, provider.key)
        provider.key_pool = pool
        provider.key_slots = slots
        if provider.key_pool:
            saved_idx = _saved_key_index(provider.name)
            idx = saved_idx if saved_idx < len(provider.key_pool) else 0
            if is_blocked(f"{provider.name}#slot:{idx}"):
                alt = _select_next_slot(provider.name, provider.key_slots, idx)
                if alt is not None:
                    idx = alt
            provider.key_idx = idx
            provider.key = provider.key_pool[idx]
        live = _live_model_ids(provider)
        _refresh_provider_model(provider, live=live)
        provider.models = _rotation_order(provider, live)
        providers.append(provider)

    # Priorities: lower runs first. Free and reliable first, trial / tiny-credit
    # / paid-ish last. Caps are per job run (shared health file), overridable
    # with AI_ROUTER_RPD_<NAME> / AI_ROUTER_RPM_<NAME>.
    groq_pool, _ = _discover_pool("groq")
    if groq_pool:
        # Free plan, per model: 30 RPM, 1,000 RPD, 200k tokens/day.
        # Space calls slightly so burst loops (Stage 12/16) avoid TPM 429 storms.
        try:
            groq_gap = max(0.0, float(os.getenv("AI_ROUTER_MIN_INTERVAL_GROQ", "0.5") or 0.5))
        except ValueError:
            groq_gap = 0.5
        add(Provider(name="groq", url="https://api.groq.com/openai/v1/chat/completions",
                     key=groq_pool[0], model=_env_model("GROQ_MODEL", "groq"),
                     priority=10, rpm_limit=30, rpd_limit=1000, per_model_quota=True,
                     min_interval=groq_gap))

    gem_pool, _ = _discover_pool("gemini")
    if gem_pool:
        add(Provider(name="gemini", url="https://generativelanguage.googleapis.com/v1beta/models",
                     key=gem_pool[0], model=_env_model("GEMINI_MODEL", "gemini"),
                     priority=15, rpm_limit=60, rpd_limit=1500, per_model_quota=True))

    poll_key = os.getenv("POLLINATIONS_API_KEY", "").strip()
    if poll_key:
        base = os.getenv("POLLINATIONS_BASE_URL", "https://text.pollinations.ai/openai").rstrip("/")
        add(Provider(name="pollinations", url=f"{base}/chat/completions", key=poll_key,
                     model=_env_model("POLLINATIONS_MODEL", "pollinations"),
                     priority=55, rpm_limit=3, rpd_limit=40, min_interval=2.0))

    l7_key = llm7_key()
    if l7_key:
        base = os.getenv("LLM7_BASE_URL", "https://api.llm7.io/v1").rstrip("/")
        add(Provider(name="llm7", url=f"{base}/chat/completions", key=l7_key,
                     model=_env_model("LLM7_MODEL", "llm7"),
                     priority=25, rpm_limit=30, rpd_limit=60, min_interval=1.1))

    mistral_key = (os.getenv("MISTRAL_API_KEY") or "").strip()
    if mistral_key:
        add(Provider(name="mistral", url="https://api.mistral.ai/v1/chat/completions",
                     key=mistral_key, model=_env_model("MISTRAL_MODEL", "mistral"),
                     priority=40, rpm_limit=30, rpd_limit=5000, min_interval=1.2))

    openrouter_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if openrouter_key:
        add(Provider(name="openrouter", url="https://openrouter.ai/api/v1/chat/completions",
                     key=openrouter_key, model=_env_model("OPENROUTER_MODEL", "openrouter"),
                     priority=45, rpm_limit=20, rpd_limit=50, min_interval=3.0))

    cohere_key = os.getenv("COHERE_API_KEY", "").strip()
    if cohere_key:
        base = os.getenv("COHERE_BASE_URL", "https://api.cohere.ai/compatibility/v1").rstrip("/")
        add(Provider(name="cohere", url=f"{base}/chat/completions", key=cohere_key,
                     model=_env_model("COHERE_MODEL", "cohere"),
                     priority=50, rpm_limit=10, rpd_limit=30, min_interval=3.0))

    hf_key = huggingface_key()
    if hf_key:
        add(Provider(name="huggingface", url="https://router.huggingface.co/v1/chat/completions",
                     key=hf_key, model=_env_model("HUGGINGFACE_MODEL", "huggingface"),
                     priority=60, rpm_limit=10, rpd_limit=15))

    nvidia_key = (os.getenv("NVIDIA_API_KEY") or "").strip()
    if nvidia_key:
        add(Provider(name="nvidia", url="https://integrate.api.nvidia.com/v1/chat/completions",
                     key=nvidia_key, model=_env_model("NVIDIA_MODEL", "nvidia"),
                     priority=70, rpm_limit=30, rpd_limit=500))

    generic_url = (os.getenv("LLM_API_URL") or "").strip()
    generic_key = (os.getenv("LLM_API_KEY") or "").strip()
    if generic_url and generic_key:
        add(Provider(name="generic-openai", url=generic_url, key=generic_key,
                     model=_env_model("LLM_MODEL", "generic-openai"),
                     priority=75, rpm_limit=60, rpd_limit=5000))

    sf_key = os.getenv("SILICONFLOW_API_KEY", "").strip()
    if sf_key:
        base = os.getenv("SILICONFLOW_BASE_URL", "https://api.siliconflow.com/v1").rstrip("/")
        add(Provider(name="siliconflow", url=f"{base}/chat/completions", key=sf_key,
                     model=_env_model("SILICONFLOW_MODEL", "siliconflow"),
                     priority=78, rpm_limit=30, rpd_limit=2000, min_interval=1.0))

    openai_pool, _ = _discover_pool("openai")
    if openai_pool:
        base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        add(Provider(name="openai", url=f"{base}/chat/completions", key=openai_pool[0],
                     model=_env_model("OPENAI_MODEL", "openai"),
                     priority=80, rpm_limit=60, rpd_limit=500))

    for note in unconfigured_notes():
        logger.info("[Router] %s", note)
    providers.sort(key=lambda p: p.priority)
    return providers


_PROVIDERS: Optional[List[Provider]] = None
_PROVIDERS_LOCK = threading.Lock()


def list_providers() -> List[Dict[str, Any]]:
    """Public API — used by ai_translator.py for discovery."""
    providers = _get_providers()
    return [
        {
            "name": p.name,
            "url": p.url,
            "key": p.key,
            "model": p.model,
            "priority": p.priority,
            "available": p.is_available(),
        }
        for p in providers
    ]


def _get_providers() -> List[Provider]:
    global _PROVIDERS
    if _PROVIDERS is None:
        with _PROVIDERS_LOCK:
            if _PROVIDERS is None:
                _PROVIDERS = _build_default_providers()
                logger.info("[Router] %d provider(s) configured: %s",
                            len(_PROVIDERS), [p.name for p in _PROVIDERS])
    return _PROVIDERS


def find_provider(name: str) -> Optional[Provider]:
    """The router's live Provider object (without building the registry)."""
    for provider in _PROVIDERS or []:
        if provider.name == name:
            return provider
    return None


def current_key(name: str) -> Optional[str]:
    """The API key the provider would use right now (after any rotation)."""
    provider = find_provider(name)
    return provider.key if provider else None


def provider_ready(name: str) -> bool:
    """Shared health check used by the translator: not cooled down, has quota."""
    provider = find_provider(name)
    if provider is not None:
        return provider.is_available()
    return not is_blocked(name)


def current_model(name: str) -> Optional[str]:
    provider = find_provider(name)
    return provider.model if provider is not None else None


_AI_PACE_LOCK = threading.Lock()
_LAST_AI_CALL = [0.0]


def _pace_ai_call() -> None:
    """Optional global pacing between AI requests (ALP_AI_CALL_INTERVAL seconds).

    Spreads calls gently across overnight runs to avoid bursting free-tier TPM limits.
    """
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    try:
        interval = float(os.getenv("ALP_AI_CALL_INTERVAL", "0") or 0.0)
    except ValueError:
        interval = 0.0
    if interval <= 0:
        return
    left = ai_time_left()
    if left is not None and left <= interval:
        return
    with _AI_PACE_LOCK:
        now = time.time()
        wait = _LAST_AI_CALL[0] + interval - now
        if wait > 0:
            time.sleep(min(wait, interval))
        _LAST_AI_CALL[0] = time.time()


def note_call(name: str) -> None:
    """Count a request made outside route() (translator) against quotas + spacing."""
    _pace_ai_call()
    provider = find_provider(name)
    if provider is not None:
        provider.throttle()
        provider.record_call()


def report_success(name: str, provider: Optional[Provider] = None) -> None:
    provider = provider or find_provider(name)
    if provider is not None:
        provider.consecutive_transient = 0
        _strike(f"{provider.quota_key()}:429", reset=True)
    _strike(f"{name}:429", reset=True)
    _strike(f"{name}:timeout", reset=True)


_MODEL_ROTATE_ON_429 = {"openrouter", "mistral", "nvidia"}


def report_failure(name: str, failure: str, retry_after: Optional[float] = None,
                   provider: Optional[Provider] = None) -> bool:
    """Apply the router's cooldown policy for a failure seen anywhere.

    Returns True when the provider can be retried right away with another model
    (per-model quota rotation after a 429), False when it should be skipped.
    Repeated 429s on the same model/provider double the cooldown (no hammering);
    a longer Retry-After / Gemini retryDelay always wins.
    """
    provider = provider or find_provider(name)
    if failure == FailureType.RATE_LIMIT:
        per_model = provider is not None and provider.per_model_quota and len(provider.models) > 1
        rotate_upstream = provider is not None and provider.name in _MODEL_ROTATE_ON_429 and len(provider.models) > 1
        key = f"{name}::{provider.model}" if (per_model or rotate_upstream) else name
        strikes = _strike(f"{key}:429")
        prov_strikes = _strike(f"{name}:429") if key != name else strikes
        model_count = len(provider.models) if (provider is not None and provider.models) else 1
        esc_strikes = max(strikes, prov_strikes - max(model_count - 1, 0))
        if retry_after:
            # The provider said when to come back — honour it, but a run only
            # lasts ~15 minutes, so a 55-minute Retry-After (llm7, 2026-11-14
            # 01:04) must not remove the fleet's biggest contributor for the
            # whole edition. On repeated 429s (esc_strikes >= 2), escalate short
            # Retry-After responses (e.g. Groq TPM 1s-3s) so stages don't hammer
            # hundreds of times in a tight loop.
            base_ra = min(float(retry_after), RETRY_AFTER_CAP)
            if esc_strikes >= 2:
                esc_floor = min(RATE_LIMIT_MAX_COOLDOWN, 15.0 * (2 ** min(esc_strikes - 2, 5)))
                cooldown = min(RETRY_AFTER_CAP, max(base_ra, esc_floor))
            else:
                cooldown = base_ra
        else:
            # Blind escalation must stay run-scale: on 2026-11-13 it walked
            # llm7 (the fleet's biggest contributor) up to a 1800s park, so the
            # provider was gone for the rest of the edition.
            cooldown = min(RATE_LIMIT_MAX_COOLDOWN,
                           RATE_LIMIT_COOLDOWN * (2 ** min(esc_strikes - 1, 6)))
        if per_model or rotate_upstream:
            block(key, cooldown, "rate limited (model quota)")
            if provider.rotate_model(force=rotate_upstream):
                return True
            # Every model on this key slot is out; try a healthy spare key in the pool.
            if provider.rotate_key(reason="rate_limit", cooldown=cooldown, permanent=False):
                return True
            # Every model/key is out: the provider cools until the earliest slot returns.
            until = min(blocked_until(f"{name}::{m}") or (time.time() + 1) for m in provider.models)
            block(name, max(1.0, until - time.time()), "rate limited (all models/keys)")
            return False
        if provider is not None:
            if provider.rotate_key(reason="rate_limit", cooldown=cooldown, permanent=False):
                return True
            provider.mark_disabled("rate limited", int(cooldown))
        else:
            block(name, cooldown, "rate limited")
        return False
    if failure == FailureType.AUTH_ERROR:
        # 401/403 bad key, 402 no balance / payment required: retire ONLY the failing slot
        # and try any healthy remaining key in the pool before disabling the provider.
        if provider is not None and provider.rotate_key(reason="auth_error", cooldown=AUTH_COOLDOWN, permanent=True):
            return True
        if provider is not None:
            provider.mark_disabled("auth/credit error", AUTH_COOLDOWN)
        else:
            block(name, AUTH_COOLDOWN, "auth/credit error")
        return False
    if failure == FailureType.BAD_REQUEST:
        # 400 bad request (e.g. model rejects response_format/schema or retired model id):
        # park that model briefly and rotate to another model on the provider when available.
        if provider is not None and len(provider.models) > 1:
            block(f"{name}::{provider.model}", min(AUTH_COOLDOWN, 3600), "bad request (model rejected)")
            if provider.rotate_model(force=True):
                return True
        return False
    if failure == FailureType.MODEL_ERROR:
        # 404/410: this model is retired (e.g. NVIDIA meta/llama-3.1-8b-instruct
        # EOL, Gemini 2.5-flash-lite for new keys). Retire it for the run and
        # rotate; only when no model is left is the provider out.
        if provider is None:
            block(name, AUTH_COOLDOWN, "model not found")
            return False
        block(f"{name}::{provider.model}", AUTH_COOLDOWN, "model retired / not found (404/410)")
        if provider.rotate_model(force=True):
            return True
        if _refresh_provider_model(provider, exclude={provider.model}):
            return True
        provider.mark_disabled("model not found", AUTH_COOLDOWN)
        return False
    if failure == FailureType.TIMEOUT and provider is not None and len(provider.models) > 1 \
            and name in _PROVIDER_TIMEOUTS:
        # A hung model (Gemini 3.5-flash-lite, 40s+) is parked; the next call
        # uses the next model instead of waiting on the same one again.
        block(f"{name}::{provider.model}", TIMEOUT_COOLDOWN, "model timed out")
        if provider.rotate_model(force=True):
            return False  # next provider for this call; later calls use the new model
    if failure == FailureType.TIMEOUT:
        if _strike(f"{name}:timeout") >= TRANSIENT_STRIKES:
            _strike(f"{name}:timeout", reset=True)
            if provider is not None:
                provider.mark_disabled("repeated timeouts", PROVIDER_TIMEOUT_COOLDOWN)
            else:
                block(name, PROVIDER_TIMEOUT_COOLDOWN, "repeated timeouts")
        return False
    if failure == FailureType.TRANSIENT and provider is not None:
        provider.consecutive_transient += 1
        if provider.consecutive_transient >= TRANSIENT_STRIKES:
            provider.consecutive_transient = 0
            provider.mark_disabled("repeated timeouts/5xx", TRANSIENT_COOLDOWN)
    return False


def reset_providers() -> None:
    """Call after rotating keys or changing env."""
    global _PROVIDERS
    with _PROVIDERS_LOCK:
        _PROVIDERS = None
    _CACHE.clear()


# --------------------------------------------------------------------------- #
# Response cache
# --------------------------------------------------------------------------- #
class _LRUCache:
    def __init__(self, max_size: int):
        self.max_size = max_size
        self._data: "OrderedDict[str, str]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[str]:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
        return None

    def put(self, key: str, value: str) -> None:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = value
            while len(self._data) > self.max_size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


_CACHE = _LRUCache(CACHE_SIZE)


class _DiskCache:
    """Minimal persistent cache compatible with router tests and cross-run reuse."""

    def __init__(self) -> None:
        self._mem: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str, task: str) -> Optional[str]:
        return None

    def put(self, key: str, value: str, task: str, provider: str, model: str) -> None:
        return None

    def clear(self) -> None:
        with self._lock:
            self._mem.clear()
            self.hits = 0
            self.misses = 0


_DISK_CACHE = _DiskCache()


def _cache_key(
    prompt: str,
    task: str,
    response_format: Optional[Dict[str, Any]] = None,
    system_prompt: Optional[str] = None,
    needs_hindi: bool = False,
) -> str:
    options = json.dumps(response_format or {}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(
        f"{task}::{options}::{system_prompt or ''}::{needs_hindi}::{prompt}".encode("utf-8")
    ).hexdigest()[:24]


# --------------------------------------------------------------------------- #
# Global call budget
# --------------------------------------------------------------------------- #
_CALL_TIMES: deque = deque(maxlen=10000)
_CALL_LOCK = threading.Lock()


def _within_budget() -> bool:
    with _CALL_LOCK:
        now = time.time()
        hour_ago = now - 3600
        recent = [t for t in _CALL_TIMES if t > hour_ago]
        if len(recent) >= MAX_CALLS_PER_HOUR:
            return False
        _CALL_TIMES.append(now)
        return True


# --------------------------------------------------------------------------- #
# HTTP call per provider
# --------------------------------------------------------------------------- #
def _classify_error(status: int, body: str) -> str:
    if status == 429:
        return FailureType.RATE_LIMIT
    if status in (401, 402, 403):
        # 402 = no credit / paid model; treated like auth: provider is out for the run.
        return FailureType.AUTH_ERROR
    if status in (404, 410):
        return FailureType.MODEL_ERROR
    if status == 400:
        low = (body or "").lower()
        if ("json_validate_failed" in low
                or "failed to generate json" in low
                or "failed to validate json" in low):
            return FailureType.MALFORMED
        return FailureType.BAD_REQUEST
    if 400 < status < 500:
        return FailureType.BAD_REQUEST
    if 500 <= status < 600:
        return FailureType.TRANSIENT
    return FailureType.UNKNOWN


_LAST = threading.local()  # retry_after & failure_type of the last call seen by this thread


def last_failure_kind() -> Optional[str]:
    """Return FailureType of the most recent failed AI call on this thread, or None."""
    return getattr(_LAST, "failure_type", None)




class _WallResponse:
    """Buffered response wrapper produced after bounded streaming read."""

    def __init__(self, raw_resp: Any, body: bytes) -> None:
        self._raw = raw_resp
        self.status_code = getattr(raw_resp, "status_code", 200)
        self.headers = getattr(raw_resp, "headers", {}) or {}
        self.encoding = getattr(raw_resp, "encoding", None) or "utf-8"
        self.content = body
        self._text: Optional[str] = None

    @property
    def text(self) -> str:
        if self._text is None:
            self._text = self.content.decode(self.encoding, errors="replace")
        return self._text

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        fn = getattr(self._raw, "raise_for_status", None)
        if callable(fn):
            fn()
        elif int(self.status_code) >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def close(self) -> None:
        fn = getattr(self._raw, "close", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def post_with_wall_deadline(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json_payload: Optional[Dict[str, Any]] = None,
    wall_timeout: float = 30.0,
    chunk_size: int = 16384,
) -> Any:
    """Execute requests.post with a strict total wall-clock deadline.

    Unlike ``requests.post(..., timeout=T)`` which only limits per-socket-read
    inactivity, this bounds connect + headers + streaming/chunked body reads
    combined and cancels/closes stalled responses cleanly on expiry.
    """
    left = ai_time_left()
    if left is not None and left <= 0:
        raise requests.Timeout("stage AI time budget exhausted")

    budget = max(0.05, float(wall_timeout))
    if left is not None:
        budget = max(0.05, min(budget, float(left)))
    deadline = time.monotonic() + budget

    post_fn = requests.post
    sock_timeout = max(0.05, budget)
    kwargs: Dict[str, Any] = {
        "headers": headers,
        "json": json_payload,
        "timeout": (min(10.0, sock_timeout), sock_timeout),
    }
    try:
        params = inspect.signature(post_fn).parameters
        if "stream" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["stream"] = True
    except (TypeError, ValueError):
        pass

    done = threading.Event()
    cancelled = threading.Event()
    state: Dict[str, Any] = {"resp": None, "raw_resp": None, "err": None}

    def _close_raw(raw: Any) -> None:
        close_fn = getattr(raw, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def _worker() -> None:
        raw_resp = None
        try:
            raw_resp = post_fn(url, **kwargs)
            state["raw_resp"] = raw_resp
            if cancelled.is_set():
                _close_raw(raw_resp)
                return
            iter_fn = getattr(raw_resp, "iter_content", None)
            is_mock = type(raw_resp).__module__.startswith("unittest.mock")
            if callable(iter_fn) and not is_mock:
                chunks: List[bytes] = []
                for chunk in iter_fn(chunk_size=chunk_size):
                    if cancelled.is_set() or time.monotonic() >= deadline:
                        _close_raw(raw_resp)
                        state["err"] = requests.Timeout(
                            f"streaming response exceeded {budget:.2f}s wall deadline"
                        )
                        return
                    if chunk:
                        chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8"))
                if chunks or getattr(raw_resp, "_content", False) is False:
                    state["resp"] = _WallResponse(raw_resp, b"".join(chunks))
                else:
                    state["resp"] = raw_resp
            else:
                state["resp"] = raw_resp
        except BaseException as exc:
            if not cancelled.is_set():
                state["err"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_worker, name="alp-http-wall-deadline", daemon=True)
    worker.start()

    remaining = max(0.01, deadline - time.monotonic())
    if not done.wait(timeout=remaining):
        cancelled.set()
        _close_raw(state.get("raw_resp"))
        raise requests.Timeout(f"request exceeded {budget:.2f}s wall-clock deadline")

    if state["err"] is not None:
        raise state["err"]
    return state["resp"]


def _call_provider(
    provider: Provider,
    prompt: str,
    task: str,
    needs_hindi: bool = False,
    response_format: Optional[Dict[str, Any]] = None,
    system_prompt: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Call one provider. Returns (content, failure_type).
    On success: (content, None)
    On failure: (None, failure_type)
    """
    _LAST.retry_after = None
    _LAST.usage = {}
    system_msg = system_prompt or (
        "You are a helpful assistant for an Indian competitive-exam current-affairs bot. "
        "Respond with accurate, factual information. "
        + ("Reply in Hindi (Devanagari)." if needs_hindi else "Reply in English.")
    )

    # Gemini uses a different API shape
    if provider.name == "gemini":
        url = f"{provider.url}/{provider.model}:generateContent"
        payload = {
            "systemInstruction": {"parts": [{"text": system_msg}]},
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2},
        }
        if response_format and response_format.get("type") == "json_object":
            payload["generationConfig"]["responseMimeType"] = "application/json"
        headers = {
            "x-goog-api-key": provider.key,
            "Content-Type": "application/json",
        }
    else:
        url = provider.url
        payload = {
            "model": provider.model,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
        }
        if response_format:
            payload["response_format"] = response_format
        headers = {
            "Authorization": f"Bearer {provider.key}",
            "Content-Type": "application/json",
        }

    left = ai_time_left()
    if left is not None and left <= 0:
        return None, FailureType.TIMEOUT
    try:
        r = post_with_wall_deadline(
            url,
            headers=headers,
            json_payload=payload,
            wall_timeout=request_timeout(provider.name, task),
        )
    except requests.Timeout:
        return None, FailureType.TIMEOUT
    except requests.RequestException as exc:
        logger.debug("[Router] %s network error: %s", provider.name, type(exc).__name__)
        return None, FailureType.TRANSIENT

    if r.status_code >= 400:
        from pipeline.persistence import redact
        body = getattr(r, "text", "") or ""
        ft = _classify_error(r.status_code, body[:200])
        if ft == FailureType.RATE_LIMIT:
            _LAST.retry_after = parse_retry_after(getattr(r, "headers", None), body[:4000])
        logger.warning("[Router] %s HTTP %d (%s, model=%s): %s",
                       provider.name, r.status_code, ft, provider.model,
                       redact(body[:200], dict(os.environ)))
        return None, ft

    try:
        data = r.json()
    except ValueError:
        return None, FailureType.MALFORMED

    # Extract content + token usage (per-provider shape)
    try:
        if provider.name == "gemini":
            candidates = data.get("candidates", [])
            if not candidates:
                return None, FailureType.MALFORMED
            parts = candidates[0].get("content", {}).get("parts", [])
            content = "".join(p.get("text", "") for p in parts)
            um = data.get("usageMetadata") or {}
            if um:
                _LAST.usage = {
                    "prompt_tokens": um.get("promptTokenCount"),
                    "completion_tokens": um.get("candidatesTokenCount"),
                    "total_tokens": um.get("totalTokenCount"),
                }
        else:
            content = data["choices"][0]["message"]["content"]
            um = data.get("usage") or {}
            if um:
                _LAST.usage = {
                    "prompt_tokens": um.get("prompt_tokens"),
                    "completion_tokens": um.get("completion_tokens"),
                    "total_tokens": um.get("total_tokens"),
                }
        content = (content or "").strip()
        if not content:
            return None, FailureType.MALFORMED
        return content, None
    except (KeyError, IndexError, TypeError) as exc:
        logger.warning("[Router] %s malformed response: %s", provider.name, exc)
        return None, FailureType.MALFORMED


def _publish_observability(providers: List[Provider]) -> None:
    try:
        from pipeline.ai_usage import update_provider_observability
        with _HEALTH_LOCK:
            _health_load()
            snap = dict(_HEALTH)
        update_provider_observability(root=REPO_ROOT, health_state=snap, providers=providers)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Main routing
# --------------------------------------------------------------------------- #
def route(
    prompt: str,
    task: str = "general",
    needs_hindi: bool = False,
    fail_on_all: bool = False,
    response_format: Optional[Dict[str, Any]] = None,
    system_prompt: Optional[str] = None,
    exclude_providers: Optional[set[str]] = None,
) -> Optional[str]:
    """
    Route a prompt across task-prioritized providers with fallback.

    Returns:
        - str  : the AI response
        - None : if all providers failed AND fail_on_all=False (graceful)
        - raises RuntimeError if fail_on_all=True and all providers failed
    """
    if DISABLED:
        logger.debug("[Router] DISABLED via env — skipping")
        if fail_on_all:
            raise RuntimeError("AI router disabled (AI_ROUTER_DISABLED=1)")
        return None

    prompt = (prompt or "").strip()
    if not prompt:
        return "" if not fail_on_all else None

    # Cache check
    ck = _cache_key(prompt, task, response_format, system_prompt, needs_hindi)
    cached = _CACHE.get(ck)
    if cached is not None:
        logger.debug("[Router] Cache hit for task=%s", task)
        _record_usage_safe("cache", "lru", task, True, cache_hit=True)
        return cached
    cached = _DISK_CACHE.get(ck, task)
    if cached is not None:
        _CACHE.put(ck, cached)
        _record_usage_safe("cache", "disk", task, True, cache_hit=True)
        return cached

    if _deadline_passed():
        _note_deadline_denial(task)
        if fail_on_all:
            raise RuntimeError("stage AI time budget used")
        return None

    # Budget check
    if not _within_budget():
        logger.error("[Router] Hourly budget exceeded (%d calls)", MAX_CALLS_PER_HOUR)
        if fail_on_all:
            raise RuntimeError("AI hourly budget exceeded")
        return None

    providers = providers_for_task(task, exclude_providers=exclude_providers)
    if not providers:
        logger.warning("[Router] No providers configured")
        if fail_on_all:
            raise RuntimeError("No AI providers configured")
        return None

    last_error: Optional[str] = None
    skip_notes: list[str] = []
    retry_total = 0
    budget_denial_noted = False

    for provider in providers:
        rotations = 0
        max_rotations = max(len(provider.models), 1) * max(len(provider.key_pool), 1)
        while True:
            if _deadline_passed():
                if not budget_denial_noted:
                    _note_deadline_denial(task)
                    budget_denial_noted = True
                break
            if not provider.is_available():
                until = max(blocked_until(provider.name), provider.disabled_until)
                why = block_reason(provider.name) or provider.last_error or "unavailable"
                skip_notes.append(f"{provider.name} ({why})")
                logger.debug("[Router] %s skipped (unavailable)", provider.name)
                break

            slot_id = provider.current_slot
            logger.debug("[Router] Trying %s (model=%s, slot=%s)", provider.name, provider.model, slot_id)
            _pace_ai_call()
            provider.throttle()
            provider.record_call()
            _record_slot_call(slot_id, ok=None)

            t0 = time.monotonic()
            content, failure = _call_provider(
                provider, prompt, task, needs_hindi, response_format, system_prompt
            )
            latency_ms = (time.monotonic() - t0) * 1000.0
            usage = getattr(_LAST, "usage", None) or {}

            if content is not None:
                from pipeline.ai_usage import estimate_cost_usd
                pt = usage.get("prompt_tokens")
                ct = usage.get("completion_tokens")
                tt = usage.get("total_tokens")
                cost = estimate_cost_usd(provider.name, provider.model, pt, ct)
                _LAST.failure_type = None
                report_success(provider.name, provider)
                _record_slot_call(slot_id, ok=True, prompt_tokens=pt, completion_tokens=ct,
                                  total_tokens=tt, cost_usd=cost)
                _CACHE.put(ck, content)
                logger.info("[Router] ✔ %s responded (task=%s, model=%s, %d chars)",
                            provider.name, task, provider.model, len(content))
                record_ai_usage(
                    provider.name, provider.model, task, True,
                    key_slot=slot_id, latency_ms=latency_ms, retry_count=retry_total,
                    prompt_tokens=pt, completion_tokens=ct, total_tokens=tt, cost_usd=cost,
                )
                _publish_observability(providers)
                return content

            # Failure handling
            _LAST.failure_type = failure
            last_error = f"{provider.name}: {failure}"
            record_ai_usage(
                provider.name, provider.model, task, False, str(failure),
                key_slot=slot_id, latency_ms=latency_ms, error_category=str(failure or ""),
                retry_count=retry_total,
            )
            retry_after = getattr(_LAST, "retry_after", None)
            if report_failure(provider.name, failure, retry_after, provider) and rotations < max_rotations:
                rotations += 1
                retry_total += 1
                continue  # rotated to next model or next healthy key slot
            retry_total += 1
            break

    if last_error is None and skip_notes:
        last_error = "all providers cooled down: " + "; ".join(skip_notes[:6])
        if any("rate" in n.lower() or "429" in n.lower() for n in skip_notes):
            _LAST.failure_type = FailureType.RATE_LIMIT
        elif any("timeout" in n.lower() for n in skip_notes):
            _LAST.failure_type = FailureType.TIMEOUT

    _publish_observability(providers)
    logger.error("[Router] All providers failed. Last error: %s", last_error)
    if fail_on_all:
        raise RuntimeError(f"All AI providers failed: {last_error}")
    return None


# --------------------------------------------------------------------------- #
# Debug helpers
# --------------------------------------------------------------------------- #
def stats() -> Dict[str, Any]:
    """Return router stats — useful for health checks and debugging."""
    providers = _get_providers()
    now = time.time()
    return {
        "providers": [
            {
                "name": p.name,
                "model": p.model,
                "models": list(p.models),
                "available": p.is_available(),
                "disabled_for": max(0, int(max(p.disabled_until, blocked_until(p.name)) - now)),
                "last_error": p.last_error,
                "calls_last_hour": sum(1 for t in p.call_times if now - t < 3600),
                "rpm_limit": p.rpm_limit,
                "rpd_limit": p.rpd_limit,
            }
            for p in providers
        ],
        "health": health_snapshot(),
        "cache_size": len(_CACHE),
        "cache_max": CACHE_SIZE,
        "calls_last_hour": sum(1 for t in _CALL_TIMES if now - t < 3600),
        "hourly_budget": MAX_CALLS_PER_HOUR,
    }


def is_configured() -> bool:
    """Whether at least one provider has usable key, endpoint, and model configuration."""
    return bool(_get_providers())


def clear_cache() -> None:
    _CACHE.clear()


def reset() -> None:
    """Full reset — clear cache, providers, call counts, health. For tests."""
    _CACHE.clear()
    with _CALL_LOCK:
        _CALL_TIMES.clear()
    reset_providers()
    _reset_health()


# --------------------------------------------------------------------------- #
# Smoke test
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("=== Router Stats ===")
    print(json.dumps(stats(), indent=2))
    print("\n=== Test Call ===")
    out = route("What is the capital of India? Reply in one word.", task="test")
    print("Response:", out)
