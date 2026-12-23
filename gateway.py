#!/usr/bin/env python3
"""Local Anthropic-compatible gateway for Ollama Cloud.

Claude Desktop speaks the Anthropic Messages API. Ollama Cloud speaks the
Ollama API. This server translates between the two protocols while keeping the
real Ollama API key in the local .env file. It uses one Ollama account, because
Ollama allows one account per person, and paces that account across the week.
"""

import datetime
import hashlib
import hmac
import json
import logging
import math
import os
import re
import signal
import sys
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


ROOT = os.path.dirname(os.path.abspath(__file__))
LOG = logging.getLogger("ollama-gateway")
MAX_BODY_BYTES = 50 * 1024 * 1024


def load_dotenv(path):
    """Load a small, dependency-free subset of .env syntax."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value


load_dotenv(os.path.join(ROOT, ".env"))


class GatewayError(Exception):
    def __init__(self, status, message, error_type="api_error"):
        super().__init__(message)
        self.status = int(status)
        self.message = message
        self.error_type = error_type


class Config:
    def __init__(self):
        self.host = os.getenv("GATEWAY_HOST", "127.0.0.1")
        self.port = int(os.getenv("GATEWAY_PORT", "15721"))
        self.gateway_api_key = os.getenv("GATEWAY_API_KEY", "ollama")
        self.ollama_api_key = os.getenv("OLLAMA_API_KEY", "")
        self.ollama_base_url = os.getenv("OLLAMA_BASE_URL", "https://ollama.com").rstrip("/")
        self.request_timeout = int(os.getenv("OLLAMA_TIMEOUT_SECONDS", "600"))
        self.model_cache_seconds = int(os.getenv("MODEL_CACHE_SECONDS", "300"))
        self.exhausted_statuses = {
            int(s.strip())
            for s in os.getenv("EXHAUSTED_STATUS", "402,429").split(",")
            if s.strip()
        }
        self.exhausted_patterns = [
            p.strip().lower()
            for p in os.getenv(
                "EXHAUSTED_BODY_PATTERNS", "quota,usage limit,insufficient,exhausted"
            ).split(",")
            if p.strip()
        ]
        # How long to pause after Ollama itself reports a quota error. Kept short
        # because a 429 can also be a brief concurrency limit.
        self.quota_cooldown_seconds = int(os.getenv("QUOTA_COOLDOWN_SECONDS", "300"))
        # Daily cap: clamp(remaining_weekly / days_left, DYNAMIC_CAP_MIN,
        # DYNAMIC_CAP_MAX). days_left comes from the reset anchor in reset_file
        # and is rounded up to match Ollama's "N days remaining" display.
        # Without an anchor the cap is the fixed MAX_DAILY_USAGE_FRACTION.
        self.usage_poll_seconds = int(os.getenv("USAGE_POLL_SECONDS", "60"))
        # The daily cap resets at local midnight. DAILY_RESET_TZ is an IANA
        # timezone name; empty = system local tz.
        self.daily_reset_tz = os.getenv("DAILY_RESET_TZ", "")
        self.max_daily_usage_fraction = float(
            os.getenv("MAX_DAILY_USAGE_FRACTION", "0.14")
        )
        self.reset_file = os.getenv(
            "OLLAMA_RESET_FILE",
            os.path.expanduser("~/.ollama-gateway/reset.json"),
        )
        # Weekly usage at the last local midnight, so a restart does not hand
        # out a fresh daily budget. Contains no key text.
        self.baseline_file = os.getenv(
            "OLLAMA_BASELINE_FILE",
            os.path.expanduser("~/.ollama-gateway/daily-usage.json"),
        )
        self.dynamic_cap_min = float(os.getenv("DYNAMIC_CAP_MIN", "0.02"))
        self.dynamic_cap_max = float(os.getenv("DYNAMIC_CAP_MAX", "0.5"))
        # After a reset anchor passes, auto-advance it +7 days if True
        # (assume a fixed weekly cadence). Self-correction will still push the
        # anchor forward if usage does not actually drop on the reset day.
        self.reset_auto_advance = os.getenv("RESET_AUTO_ADVANCE", "1") == "1"
        self.route_overrides = {
            "claude-sonnet-4-6": os.getenv("OLLAMA_SONNET_MODEL", "kimi-k2.7-code"),
            "claude-opus-4-8": os.getenv("OLLAMA_OPUS_MODEL", "deepseek-v4-pro"),
            "claude-haiku-4-5-20251001": os.getenv("OLLAMA_HAIKU_MODEL", "gpt-oss:20b"),
        }

        if not self.gateway_api_key:
            raise GatewayError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "GATEWAY_API_KEY must not be empty.",
                "configuration_error",
            )
        if not self.ollama_api_key:
            raise GatewayError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "OLLAMA_API_KEY must not be empty. Put your Ollama key in .env.",
                "configuration_error",
            )


def _parse_iso_utc(text):
    """Parse an ISO-8601 timestamp (with trailing Z or offset) to epoch seconds.

    Returns None if the text is blank or unparseable. Ollama's usage endpoint
    uses "...Z" UTC; reset.json is written the same way.
    """
    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    # Python's fromisoformat gained Z support in 3.11; normalize for older.
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        import datetime as _dt
        return _dt.datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _format_iso_utc(epoch):
    """Format epoch seconds as an ISO-8601 UTC string with trailing Z."""
    if epoch is None:
        return None
    import datetime as _dt
    try:
        return _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _read_json_object(path):
    """Read a JSON object; a missing, corrupt or non-object file gives {}."""
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_json(path, payload):
    """Atomically write JSON. Best effort: a write failure never raises."""
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        pass


class ResetAnchor:
    """The account's next weekly-limit reset, persisted to a JSON file.

    The file holds ``{"reset_at": "<ISO-8601 UTC>"}``. The gateway uses
    ``days_left = ceil((reset_at - now) / 86400)`` to compute a dynamic daily
    cap (ceil matches Ollama's "N days remaining" display, which rounds partial
    days up). Ollama does not expose a reset timestamp, so the anchor is seeded
    by the user and then **self-corrected** from observed usage:

    - If ``weekly.usage`` *drops* before the anchor (the real window reset
      sooner than expected), the anchor is pulled forward to now and (if
      auto-advance is on) +7 days is added.
    - If now passes the anchor and usage has *not* dropped, the anchor is
      pushed +1 day at a time until usage drops, then auto-advanced +7 days.

    Missing/empty file -> no anchor -> callers fall back to the fixed
    MAX_DAILY_USAGE_FRACTION. File access is lock-protected and best-effort: a
    read/write error never raises.
    """

    SECONDS_PER_DAY = 86400

    def __init__(self, config, clock=time.time):
        self.config = config
        self._clock = clock  # wall-clock (time.time), NOT monotonic
        self._lock = threading.Lock()
        self._anchor = None  # epoch seconds
        self._last_usage = None  # last seen weekly.usage, for drop detection
        self._load()

    def _load(self):
        raw = _read_json_object(getattr(self.config, "reset_file", None))
        self._anchor = _parse_iso_utc(raw.get("reset_at"))

    def _save(self):
        _write_json(
            getattr(self.config, "reset_file", None),
            {"reset_at": _format_iso_utc(self._anchor)},
        )

    def days_left(self):
        """Whole-day count until the reset, rounded up, or None without an anchor.

        Returns 0 only once the reset has passed.
        """
        with self._lock:
            anchor = self._anchor
        if anchor is None:
            return None
        remaining_seconds = anchor - self._clock()
        if remaining_seconds <= 0:
            return 0
        return int(math.ceil(remaining_seconds / self.SECONDS_PER_DAY))

    def anchor_iso(self):
        with self._lock:
            return _format_iso_utc(self._anchor)

    def observe(self, weekly_usage):
        """Feed the latest weekly.usage so the anchor can self-correct.

        Detects a usage *drop* (rolloff) and advances the anchor; also handles
        a passed anchor with no drop by pushing it forward a day. No-op without
        an anchor.
        """
        if weekly_usage is None:
            return
        auto = getattr(self.config, "reset_auto_advance", True)
        week = 7 * self.SECONDS_PER_DAY
        now = self._clock()
        with self._lock:
            anchor = self._anchor
            prev = self._last_usage
            self._last_usage = weekly_usage
            if anchor is None:
                return
            dropped = prev is not None and weekly_usage < prev - 0.005
            passed = now >= anchor
            if dropped and passed:
                # Rolloff happened on/after the anchor -> reset landed. Advance.
                self._anchor = anchor + week if auto else now
            elif dropped:
                # Rolloff BEFORE the anchor -> real reset was earlier than seeded.
                self._anchor = now + week if auto else now
            elif passed:
                # Anchor passed but usage hasn't dropped -> reset is later than
                # seeded. Nudge +1 day; keep nudging on subsequent observes.
                self._anchor = anchor + self.SECONDS_PER_DAY
            else:
                return
            self._save()


class UsageBudget:
    """Paces one Ollama Cloud account across its weekly limit.

    Ollama allows one account per person, so the gateway uses exactly one API
    key. The budget answers one question before each request: may this account
    still spend today?

    - Daily cap: today's usage (since local midnight) may not exceed
      clamp(remaining / days_left, MIN, MAX), or MAX_DAILY_USAGE_FRACTION
      without a reset anchor (see ResetAnchor).
    - Quota errors: if Ollama itself answers with a quota error (402/429), the
      gateway stops sending requests until the cooldown is over.

    If Ollama reports no weekly usage, the daily cap is inactive and requests
    pass. The API key is never exposed through snapshot().
    """

    def __init__(self, config, usage_client=None, reset_anchor=None,
                 wall_clock=time.time):
        self.config = config
        self.usage_client = usage_client
        self.reset_anchor = reset_anchor
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self.exhausted_at = None  # wall-clock time of the last quota error
        self.last_error = None
        self.weekly_usage = None
        self.daily_cap = None
        self.daily_capped = False
        # {"date": "YYYY-MM-DD" (local), "usage": <weekly usage at midnight>},
        # persisted so a restart does not hand out a fresh daily budget.
        self.baseline = None
        self._load_baseline()

    # ---- daily baseline (resets at local midnight) ----

    def _tz(self):
        """The timezone for the midnight reset (config or system local)."""
        name = getattr(self.config, "daily_reset_tz", "") or ""
        if name:
            try:
                import zoneinfo
                return zoneinfo.ZoneInfo(name)
            except Exception:
                pass
        return datetime.datetime.now().astimezone().tzinfo

    def _local_date(self, epoch):
        return datetime.datetime.fromtimestamp(epoch, self._tz()).strftime("%Y-%m-%d")

    def _next_midnight_epoch(self, epoch):
        local = datetime.datetime.fromtimestamp(epoch, self._tz())
        midnight = (local + datetime.timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return midnight.timestamp()

    def _load_baseline(self):
        raw = _read_json_object(getattr(self.config, "baseline_file", None))
        usage = raw.get("usage")
        # A baseline from another day is stale; refresh() seeds a new one.
        if raw.get("date") == self._local_date(self._wall_clock()) and _is_number(usage):
            self.baseline = {"date": raw["date"], "usage": float(usage)}

    def _save_baseline(self):
        _write_json(getattr(self.config, "baseline_file", None), self.baseline)

    # ---- budget ----

    def _cap_for(self, weekly_usage):
        """clamp(remaining / days_left, MIN, MAX), or the fixed fallback."""
        fallback = getattr(self.config, "max_daily_usage_fraction", 0.14)
        cap_min = getattr(self.config, "dynamic_cap_min", 0.02)
        cap_max = getattr(self.config, "dynamic_cap_max", 0.5)
        days_left = self.reset_anchor.days_left() if self.reset_anchor else None
        if days_left is None:
            return fallback
        remaining = max(0.0, 1.0 - weekly_usage)
        # days_left is 0 once the reset has passed: spend whatever remains.
        return max(cap_min, min(cap_max, remaining / max(1, days_left)))

    def _spent_today(self):
        if self.weekly_usage is None or self.baseline is None:
            return None
        return max(0.0, self.weekly_usage - self.baseline["usage"])

    def refresh(self):
        """Read the weekly usage and update the daily cap.

        Failed fetches are swallowed (UsageClient returns the last cached value
        or None), so a flaky usage endpoint never blocks requests.
        """
        if self.usage_client is None:
            return
        usage = self.usage_client.get()
        if usage is None:
            return
        with self._lock:
            # Compute the cap BEFORE feeding the anchor, so it reflects the
            # current (pre-correction) reset time.
            self.daily_cap = self._cap_for(usage)
            self.weekly_usage = usage
            today = self._local_date(self._wall_clock())
            if (
                self.baseline is None
                or self.baseline["date"] != today
                or usage < self.baseline["usage"] - 0.005  # weekly rolloff
            ):
                self.baseline = {"date": today, "usage": usage}
                self._save_baseline()
            self.daily_capped = self._spent_today() >= self.daily_cap
        if self.reset_anchor is not None:
            self.reset_anchor.observe(usage)

    def _cooldown_until(self):
        if self.exhausted_at is None:
            return None
        return self.exhausted_at + self.config.quota_cooldown_seconds

    def _clear_expired_cooldown(self):
        until = self._cooldown_until()
        if until is not None and self._wall_clock() >= until:
            self.exhausted_at = None
            self.last_error = None

    def check(self):
        """Raise GatewayError if the account may not be used right now."""
        with self._lock:
            self._clear_expired_cooldown()
            if self.exhausted_at is not None:
                raise quota_error()
            if self.daily_capped:
                raise GatewayError(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "Today's Ollama Cloud budget is used up. It resets at midnight. "
                    "To spend more per day, raise DYNAMIC_CAP_MAX or "
                    "MAX_DAILY_USAGE_FRACTION.",
                    "daily_budget_reached",
                )

    def mark_exhausted(self, status, message):
        with self._lock:
            self.exhausted_at = self._wall_clock()
            self.last_error = {"status": int(status), "snippet": (message or "")[:200]}

    def snapshot(self):
        with self._lock:
            self._clear_expired_cooldown()
            now = self._wall_clock()
            reset_at = self.reset_anchor.anchor_iso() if self.reset_anchor else None
            hours_until_weekly = None
            if reset_at is not None:
                hours_until_weekly = round(
                    max(0.0, (_parse_iso_utc(reset_at) - now) / 3600.0), 1)
            cap = self.daily_cap
            if cap is None:
                cap = getattr(self.config, "max_daily_usage_fraction", 0.14)
            return {
                "status": "exhausted" if self.exhausted_at is not None else "active",
                "cooldown_until": self._cooldown_until(),
                "last_error": self.last_error,
                "weekly_usage": self.weekly_usage,
                "remaining": (
                    None if self.weekly_usage is None
                    else max(0.0, 1.0 - self.weekly_usage)
                ),
                "daily_usage": self._spent_today(),
                "daily_cap": cap,
                "daily_capped": self.daily_capped,
                "days_left": self.reset_anchor.days_left() if self.reset_anchor else None,
                "reset_at": reset_at,
                "hours_until_daily_reset": round(
                    (self._next_midnight_epoch(now) - now) / 3600.0, 1),
                "hours_until_weekly_reset": hours_until_weekly,
            }


def upstream_error(status, payload):
    message = "Ollama Cloud request failed"
    try:
        decoded = json.loads(payload.decode("utf-8", errors="replace"))
        if isinstance(decoded.get("error"), str):
            message = decoded["error"]
        elif isinstance(decoded.get("error"), dict):
            message = decoded["error"].get("message", message)
        elif decoded.get("message"):
            message = str(decoded["message"])
    except (ValueError, AttributeError):
        text = payload.decode("utf-8", errors="replace").strip()
        if text:
            message = text[:500]

    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return GatewayError(
            HTTPStatus.BAD_GATEWAY,
            "Ollama Cloud rejected OLLAMA_API_KEY (upstream status %s)." % status,
            "upstream_authentication_error",
        )
    return GatewayError(status, message[:1000], "upstream_api_error")


class UsageClient:
    """Reads the account's weekly usage fraction from OLLAMA_BASE_URL/api/usage.

    Ollama Cloud exposes ``GET /api/usage`` (Bearer-authed with the Ollama key)
    returning ``{"limits":{"weekly":{"usage":<0.0-1.0>, ...}, ...}}``. The
    result is cached for USAGE_POLL_SECONDS so we don't hit the upstream on
    every request. On any error the cached value is kept (stale data is safer
    than no data) and the next try also waits for USAGE_POLL_SECONDS, because
    the menu-bar app polls /usage every few seconds. The key is never logged.
    """

    # Well below the menu-bar app's 4 s poll timeout, so a slow usage endpoint
    # neither looks like a dead gateway nor holds up a message for long.
    TIMEOUT_SECONDS = 3

    def __init__(self, config, clock=time.monotonic, opener=urlopen):
        self.config = config
        self._clock = clock
        self._opener = opener
        self._lock = threading.Lock()
        self._usage = None
        self._fetched_at = None

    def _fetch(self):
        request = Request(
            self.config.ollama_base_url + "/api/usage",
            method="GET",
            headers={
                "Authorization": "Bearer " + self.config.ollama_api_key,
                "Accept": "application/json",
                "User-Agent": "ollama-claude-desktop-gateway/1.0",
            },
        )
        with self._opener(request, timeout=self.TIMEOUT_SECONDS) as response:
            payload = json.load(response)
        usage = (payload or {}).get("limits", {}).get("weekly", {}).get("usage")
        return float(usage) if _is_number(usage) else None

    def get(self):
        """Return the weekly usage fraction, refreshing it if stale.

        Returns None if usage was never fetched successfully. Never raises.
        """
        now = self._clock()
        poll = getattr(self.config, "usage_poll_seconds", 60)
        with self._lock:
            if self._fetched_at is not None and now - self._fetched_at < poll:
                return self._usage
        # Fetch outside the lock; a race just re-fetches harmlessly.
        try:
            usage = self._fetch()
        except Exception:
            with self._lock:
                self._fetched_at = now
                return self._usage
        with self._lock:
            self._usage = usage
            self._fetched_at = now
        return usage


class OllamaClient:
    def __init__(self, config):
        self.config = config
        self._models = None
        self._models_at = 0.0
        self._model_lock = threading.Lock()

    def _open(self, path, method="GET", body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(
            self.config.ollama_base_url + path,
            method=method,
            data=data,
            headers={
                "Authorization": "Bearer " + self.config.ollama_api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "ollama-claude-desktop-gateway/1.0",
            },
        )
        try:
            return urlopen(request, timeout=self.config.request_timeout)
        except HTTPError as exc:
            payload = exc.read()
            raise upstream_error(exc.code, payload) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise GatewayError(
                HTTPStatus.BAD_GATEWAY,
                "Could not reach Ollama Cloud: %s" % getattr(exc, "reason", exc),
                "upstream_connection_error",
            ) from exc

    def list_models(self, force=False):
        with self._model_lock:
            fresh = time.monotonic() - self._models_at < self.config.model_cache_seconds
            if self._models is not None and fresh and not force:
                return list(self._models)
            response = self._open("/api/tags")
            try:
                payload = json.load(response)
            finally:
                response.close()
            models = payload.get("models", [])
            self._models = [item for item in models if item.get("model") or item.get("name")]
            self._models_at = time.monotonic()
            return list(self._models)

    def chat(self, body):
        response = self._open("/api/chat", method="POST", body=body)
        try:
            return json.load(response)
        finally:
            response.close()

    def chat_stream(self, body):
        response = self._open("/api/chat", method="POST", body=body)

        def chunks():
            try:
                for raw_line in response:
                    line = raw_line.strip()
                    if line:
                        yield json.loads(line.decode("utf-8"))
            finally:
                response.close()

        return chunks()


def model_name(item):
    return item.get("model") or item.get("name")


def direct_alias(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "model"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:6]
    return "claude-ollama-%s-%s" % (slug, digest)


def anthropic_family_tier(name):
    """Choose Claude Desktop's picker tier for an Ollama model.

    This is UI routing metadata, not a claim that the model is made by Anthropic.
    """
    lowered = name.lower()
    if any(marker in lowered for marker in ("397b", "675b", "120b", "pro", "ultra", "glm-5.2", "minimax-m3")):
        return "opus"
    if any(marker in lowered for marker in ("20b", "30b", "nano", "flash")):
        return "haiku"
    return "sonnet"


class ModelRegistry:
    """Expose Claude-looking aliases while retaining access to every cloud model."""

    def __init__(self, client, config):
        self.client = client
        self.config = config
        self._aliases = {}

    def _build(self, force=False):
        upstream = self.client.list_models(force=force)
        available = {model_name(item): item for item in upstream}
        aliases = {}

        for alias, target in self.config.route_overrides.items():
            if target in available:
                aliases[alias] = target
            else:
                LOG.warning("Configured route %s -> %s is not available", alias, target)

        for name in available:
            aliases[direct_alias(name)] = name

        self._aliases = aliases
        return upstream, aliases

    def resolve(self, requested):
        upstream, aliases = self._build()
        available = {model_name(item) for item in upstream}
        if requested in aliases:
            return aliases[requested]
        if requested in available:
            return requested
        upstream, aliases = self._build(force=True)
        available = {model_name(item) for item in upstream}
        if requested in aliases:
            return aliases[requested]
        if requested in available:
            return requested
        raise GatewayError(
            HTTPStatus.BAD_REQUEST,
            "Unknown model '%s'. Call GET /v1/models for available aliases." % requested,
            "invalid_request_error",
        )

    def list_for_anthropic(self, force=False):
        upstream, aliases = self._build(force=force)
        metadata = {model_name(item): item for item in upstream}
        records = []
        route_labels = {
            "claude-sonnet-4-6": "Sonnet route",
            "claude-opus-4-8": "Opus route",
            "claude-haiku-4-5-20251001": "Haiku route",
        }
        ordered_aliases = list(self.config.route_overrides) + sorted(
            alias for alias in aliases if alias not in self.config.route_overrides
        )
        for alias in ordered_aliases:
            target = aliases.get(alias)
            if not target:
                continue
            item = metadata.get(target, {})
            label = route_labels.get(alias, "direct")
            records.append(
                {
                    "id": alias,
                    "display_name": "Ollama: %s (%s)" % (target, label),
                    "created_at": item.get("modified_at", "2026-01-01T00:00:00Z"),
                    "type": "model",
                    "anthropic_family_tier": (
                        alias.split("-")[1]
                        if alias in self.config.route_overrides
                        else anthropic_family_tier(target)
                    ),
                    "is_family_default": alias in self.config.route_overrides,
                }
            )
        return records


def flatten_text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (int, float, bool)):
        return str(content)
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text", ""))
        return json.dumps(content, ensure_ascii=False)
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, dict) and block.get("type") == "image":
                parts.append("[image returned by tool]")
            elif block is not None:
                parts.append(json.dumps(block, ensure_ascii=False))
        return "\n".join(part for part in parts if part)
    return str(content)


def system_text(system):
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "\n\n".join(
            str(block.get("text", ""))
            for block in system
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def translate_messages(messages):
    translated = []
    tool_names = {}

    for message in messages:
        role = message.get("role")
        content = message.get("content", "")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list):
            raise GatewayError(HTTPStatus.BAD_REQUEST, "Message content must be a string or list.", "invalid_request_error")

        if role in ("system", "developer"):
            translated.append({"role": "system", "content": flatten_text(blocks)})
            continue

        if role in ("tool", "function"):
            outgoing = {"role": "tool", "content": flatten_text(blocks)}
            tool_name = message.get("name") or message.get("tool_name")
            if tool_name:
                outgoing["tool_name"] = tool_name
            translated.append(outgoing)
            continue

        if role in ("assistant", "ai"):
            texts = []
            thinking = []
            calls = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text":
                    texts.append(str(block.get("text", "")))
                elif kind in ("thinking", "redacted_thinking"):
                    if block.get("thinking"):
                        thinking.append(str(block["thinking"]))
                elif kind == "tool_use":
                    tool_id = block.get("id")
                    name = block.get("name")
                    if tool_id and name:
                        tool_names[tool_id] = name
                    calls.append(
                        {
                            "function": {
                                "name": name,
                                "arguments": block.get("input", {}),
                            }
                        }
                    )
            outgoing = {"role": "assistant", "content": "\n".join(texts)}
            if thinking:
                outgoing["thinking"] = "\n".join(thinking)
            if calls:
                outgoing["tool_calls"] = calls
            translated.append(outgoing)
            continue

        if role not in ("user", "human"):
            LOG.warning("Unsupported message role: %r", role)
            raise GatewayError(
                HTTPStatus.BAD_REQUEST,
                "Unsupported message role '%s'." % role,
                "invalid_request_error",
            )

        texts = []
        images = []
        tool_messages = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text", "")))
            elif kind == "image":
                source = block.get("source", {})
                if source.get("type") != "base64" or not source.get("data"):
                    raise GatewayError(
                        HTTPStatus.BAD_REQUEST,
                        "Only base64 image inputs are supported by this gateway.",
                        "invalid_request_error",
                    )
                images.append(source["data"])
            elif kind == "tool_result":
                tool_id = block.get("tool_use_id", "")
                result = flatten_text(block.get("content"))
                if block.get("is_error"):
                    result = "Tool error: " + result
                tool_message = {"role": "tool", "content": result}
                if tool_id in tool_names:
                    tool_message["tool_name"] = tool_names[tool_id]
                tool_messages.append(tool_message)
            elif kind in ("document", "search_result"):
                texts.append(flatten_text(block))

        translated.extend(tool_messages)
        if texts or images or not tool_messages:
            outgoing = {"role": "user", "content": "\n".join(texts)}
            if images:
                outgoing["images"] = images
            translated.append(outgoing)

    return translated


def translate_tools(tools, tool_choice):
    translated = []
    requested_name = None
    if isinstance(tool_choice, dict):
        if tool_choice.get("type") == "none":
            return []
        if tool_choice.get("type") == "tool":
            requested_name = tool_choice.get("name")

    for tool in tools or []:
        if tool.get("type") not in (None, "custom"):
            continue
        name = tool.get("name")
        if not name or (requested_name and name != requested_name):
            continue
        translated.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
                },
            }
        )
    return translated


def to_ollama_request(payload, registry):
    requested_model = payload.get("model")
    if not requested_model:
        raise GatewayError(HTTPStatus.BAD_REQUEST, "model is required", "invalid_request_error")
    messages = translate_messages(payload.get("messages", []))
    system = system_text(payload.get("system"))
    if system:
        messages.insert(0, {"role": "system", "content": system})

    body = {
        "model": registry.resolve(requested_model),
        "messages": messages,
        "stream": bool(payload.get("stream", False)),
    }
    tools = translate_tools(payload.get("tools"), payload.get("tool_choice"))
    if tools:
        body["tools"] = tools

    options = {}
    if payload.get("max_tokens") is not None:
        options["num_predict"] = int(payload["max_tokens"])
    for name in ("temperature", "top_p", "top_k"):
        if payload.get(name) is not None:
            options[name] = payload[name]
    if payload.get("stop_sequences"):
        options["stop"] = payload["stop_sequences"]
    if options:
        body["options"] = options

    output_format = payload.get("output_config", {}).get("format")
    if isinstance(output_format, dict):
        if output_format.get("type") == "json_schema" and output_format.get("schema"):
            body["format"] = output_format["schema"]
        elif output_format.get("type") == "json_object":
            body["format"] = "json"
    return body


def parse_arguments(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            return {"value": value}
    return {}


def tool_content_blocks(tool_calls):
    blocks = []
    for call in tool_calls or []:
        function = call.get("function", {})
        blocks.append(
            {
                "type": "tool_use",
                "id": "toolu_" + uuid.uuid4().hex,
                "name": function.get("name", "unknown_tool"),
                "input": parse_arguments(function.get("arguments", {})),
            }
        )
    return blocks


def stop_reason(response, has_tools):
    if has_tools:
        return "tool_use"
    reason = response.get("done_reason")
    if reason in ("length", "max_tokens"):
        return "max_tokens"
    return "end_turn"


def anthropic_response(response, requested_model):
    message = response.get("message", {})
    content = []
    text = message.get("content") or ""
    if text:
        content.append({"type": "text", "text": text})
    tools = tool_content_blocks(message.get("tool_calls"))
    content.extend(tools)
    if not content:
        content.append({"type": "text", "text": ""})
    return {
        "id": "msg_" + uuid.uuid4().hex,
        "type": "message",
        "role": "assistant",
        "model": requested_model,
        "content": content,
        "stop_reason": stop_reason(response, bool(tools)),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(response.get("prompt_eval_count") or 0),
            "output_tokens": int(response.get("eval_count") or 0),
        },
    }


def is_exhausted(exc, config):
    """True if a GatewayError from the upstream looks like a quota/usage failure."""
    if exc.status in config.exhausted_statuses:
        return True
    if 400 <= exc.status < 500:
        message = (exc.message or "").lower()
        if any(pattern and pattern in message for pattern in config.exhausted_patterns):
            return True
    return False


def quota_error():
    return GatewayError(
        HTTPStatus.SERVICE_UNAVAILABLE,
        "The Ollama Cloud quota is used up. The gateway tries again after the "
        "cooldown (QUOTA_COOLDOWN_SECONDS).",
        "quota_exhausted",
    )


class GatewayApp:
    def __init__(self, config, client=None, usage_client=None, reset_anchor=None):
        self.config = config
        self.budget = UsageBudget(
            config,
            usage_client=usage_client or UsageClient(config),
            reset_anchor=reset_anchor or ResetAnchor(config),
        )
        self.client = client or OllamaClient(config)
        self.registry = ModelRegistry(self.client, config)

    def _within_budget(self, call):
        self.budget.refresh()
        self.budget.check()
        try:
            return call()
        except GatewayError as exc:
            if is_exhausted(exc, self.config):
                self.budget.mark_exhausted(exc.status, exc.message)
                raise quota_error() from exc
            raise

    def chat(self, body):
        return self._within_budget(lambda: self.client.chat(body))

    def chat_stream(self, body):
        return self._within_budget(lambda: self.client.chat_stream(body))


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OllamaClaudeGateway/1.0"
    app = None

    def log_request(self, code="-", size="-"):
        # Never log headers, bodies, query values, or malformed request lines.
        path = urlparse(getattr(self, "path", "")).path[:200]
        LOG.info("%s %s %s -> %s", self.client_address[0], getattr(self, "command", "?"), path, code)

    def log_error(self, _fmt, *_args):
        LOG.warning("%s rejected a malformed HTTP request", self.client_address[0])

    def log_message(self, _fmt, *_args):
        pass

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Expose-Headers", "request-id")

    def _json(self, status, payload, request_id=None):
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("request-id", request_id or "req_" + uuid.uuid4().hex)
        if self.close_connection:
            self.send_header("Connection", "close")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(encoded)

    def _error(self, error):
        # Authentication may be rejected before a POST body is consumed. Closing
        # prevents those bytes from being parsed as a second HTTP request.
        self.close_connection = True
        self._json(
            error.status,
            {"type": "error", "error": {"type": error.error_type, "message": error.message}},
        )

    def _authorized(self):
        expected = self.app.config.gateway_api_key
        bearer = self.headers.get("Authorization", "")
        if bearer.lower().startswith("bearer "):
            candidate = bearer[7:].strip()
        else:
            candidate = self.headers.get("x-api-key", "").strip()
        return bool(candidate) and hmac.compare_digest(candidate, expected)

    def _require_auth(self):
        if not self._authorized():
            raise GatewayError(HTTPStatus.UNAUTHORIZED, "Invalid gateway API key.", "authentication_error")

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise GatewayError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length.", "invalid_request_error") from exc
        if length <= 0:
            raise GatewayError(HTTPStatus.BAD_REQUEST, "A JSON request body is required.", "invalid_request_error")
        if length > MAX_BODY_BYTES:
            raise GatewayError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body is too large.", "invalid_request_error")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise GatewayError(HTTPStatus.BAD_REQUEST, "Request body must be valid JSON.", "invalid_request_error") from exc

    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Content-Length", "0")
        self._cors_headers()
        self.end_headers()

    def do_HEAD(self):
        if urlparse(self.path).path not in ("/", "/health"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Length", "0")
        self._cors_headers()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path in ("/", "/health"):
                self._json(
                    HTTPStatus.OK,
                    {"status": "ok", "service": "ollama-claude-desktop-gateway", "version": "1.0"},
                )
                return
            self._require_auth()
            if path == "/usage":
                self.app.budget.refresh()
                self._json(HTTPStatus.OK, self.app.budget.snapshot())
                return
            if path == "/v1/models":
                query = parse_qs(urlparse(self.path).query)
                try:
                    limit = max(1, min(1000, int(query.get("limit", [1000])[0])))
                except ValueError:
                    limit = 1000
                models = self.app.registry.list_for_anthropic()[:limit]
                self._json(
                    HTTPStatus.OK,
                    {
                        "data": models,
                        "has_more": False,
                        "first_id": models[0]["id"] if models else None,
                        "last_id": models[-1]["id"] if models else None,
                    },
                )
                return
            if path.startswith("/v1/models/"):
                model_id = path[len("/v1/models/") :]
                models = self.app.registry.list_for_anthropic()
                found = next((item for item in models if item["id"] == model_id), None)
                if not found:
                    raise GatewayError(HTTPStatus.NOT_FOUND, "Model not found.", "not_found_error")
                self._json(HTTPStatus.OK, found)
                return
            raise GatewayError(HTTPStatus.NOT_FOUND, "Endpoint not found.", "not_found_error")
        except GatewayError as exc:
            self._error(exc)
        except Exception:
            LOG.exception("Unhandled GET failure")
            self._error(GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal gateway error."))

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        request_id = "req_" + uuid.uuid4().hex
        try:
            self._require_auth()
            payload = self._read_json()
            if path == "/v1/messages/count_tokens":
                text = system_text(payload.get("system"))
                for message in payload.get("messages", []):
                    text += "\n" + flatten_text(message.get("content"))
                self._json(HTTPStatus.OK, {"input_tokens": max(1, (len(text) + 3) // 4)}, request_id)
                return
            if path != "/v1/messages":
                raise GatewayError(HTTPStatus.NOT_FOUND, "Endpoint not found.", "not_found_error")

            upstream_body = to_ollama_request(payload, self.app.registry)
            if payload.get("stream"):
                chunks = self.app.chat_stream(upstream_body)
                self._stream(chunks, payload["model"], request_id)
            else:
                response = self.app.chat(upstream_body)
                self._json(HTTPStatus.OK, anthropic_response(response, payload["model"]), request_id)
        except GatewayError as exc:
            self._error(exc)
        except BrokenPipeError:
            LOG.info("Client disconnected from request %s", request_id)
        except Exception:
            LOG.exception("Unhandled POST failure for request %s", request_id)
            try:
                self._error(GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal gateway error."))
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _sse(self, event, payload):
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(("event: %s\ndata: %s\n\n" % (event, data)).encode("utf-8"))
        self.wfile.flush()

    def _stream(self, chunks, requested_model, request_id):
        message_id = "msg_" + uuid.uuid4().hex
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("request-id", request_id)
        self._cors_headers()
        self.end_headers()
        self.close_connection = True

        self._sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": message_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": requested_model,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        )

        block_index = 0
        text_open = False
        had_block = False
        used_tool = False
        final_chunk = {}
        try:
            for chunk in chunks:
                final_chunk = chunk
                message = chunk.get("message", {})
                text = message.get("content") or ""
                if text:
                    if not text_open:
                        self._sse(
                            "content_block_start",
                            {"type": "content_block_start", "index": block_index, "content_block": {"type": "text", "text": ""}},
                        )
                        text_open = True
                        had_block = True
                    self._sse(
                        "content_block_delta",
                        {"type": "content_block_delta", "index": block_index, "delta": {"type": "text_delta", "text": text}},
                    )
                elif message.get("thinking"):
                    # Keep Claude's SSE connection active without exposing private
                    # reasoning traces that Ollama returns separately from content.
                    self._sse("ping", {"type": "ping"})

                calls = message.get("tool_calls") or []
                if calls:
                    if text_open:
                        self._sse("content_block_stop", {"type": "content_block_stop", "index": block_index})
                        block_index += 1
                        text_open = False
                    for call in calls:
                        function = call.get("function", {})
                        tool_id = "toolu_" + uuid.uuid4().hex
                        self._sse(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": block_index,
                                "content_block": {"type": "tool_use", "id": tool_id, "name": function.get("name", "unknown_tool"), "input": {}},
                            },
                        )
                        arguments = json.dumps(parse_arguments(function.get("arguments", {})), ensure_ascii=False, separators=(",", ":"))
                        self._sse(
                            "content_block_delta",
                            {"type": "content_block_delta", "index": block_index, "delta": {"type": "input_json_delta", "partial_json": arguments}},
                        )
                        self._sse("content_block_stop", {"type": "content_block_stop", "index": block_index})
                        block_index += 1
                        had_block = True
                        used_tool = True
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception:
            LOG.exception("Ollama stream failed for request %s", request_id)
            self._sse(
                "error",
                {"type": "error", "error": {"type": "upstream_api_error", "message": "Ollama stream ended unexpectedly."}},
            )
            return

        if text_open:
            self._sse("content_block_stop", {"type": "content_block_stop", "index": block_index})
        elif not had_block:
            self._sse(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            )
            self._sse("content_block_stop", {"type": "content_block_stop", "index": 0})

        self._sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason(final_chunk, used_tool), "stop_sequence": None},
                # Ollama's final streaming chunk carries both counts; include
                # input_tokens so clients (Claude Code's session usage) report
                # input tokens instead of 0.
                "usage": {
                    "input_tokens": int(final_chunk.get("prompt_eval_count") or 0),
                    "output_tokens": int(final_chunk.get("eval_count") or 0),
                },
            },
        )
        self._sse("message_stop", {"type": "message_stop"})


def make_handler(app):
    class BoundGatewayHandler(GatewayHandler):
        pass

    BoundGatewayHandler.app = app
    return BoundGatewayHandler


def main():
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        config = Config()
        app = GatewayApp(config)
        models = app.registry.list_for_anthropic(force=True)
        server = ThreadingHTTPServer((config.host, config.port), make_handler(app))
    except GatewayError as exc:
        LOG.error(exc.message)
        return 1
    except OSError as exc:
        LOG.error("Could not start gateway: %s", exc)
        return 1

    def stop_server(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, stop_server)
    signal.signal(signal.SIGTERM, stop_server)
    LOG.info("Gateway listening on http://%s:%s", config.host, config.port)
    LOG.info("Discovered %s Claude-compatible Ollama routes", len(models))
    try:
        server.serve_forever()
    finally:
        server.server_close()
        LOG.info("Gateway stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
