"""Configured memory-engine dispatcher."""

from __future__ import annotations

import json
import os
import math
import re
import subprocess
from datetime import datetime, timedelta
from time import monotonic, time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from memory_contract import redact_sensitive


TOOL_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = TOOL_ROOT / "engine.json"
ENGINES = ("haiku", "luna", "grok", "qwen", "kontora")
# Engines tried only when asked for by name (prefer/engine/fallback), never as a generic tail.
OPT_IN_ENGINES = ("qwen", "kontora")
COOLDOWN_PATH = TOOL_ROOT / ".engine-cooldown.json"
LIMIT_COOLDOWN_S = int(os.environ.get("CMC_LIMIT_COOLDOWN_S", str(3 * 60 * 60)))
BILLING_COOLDOWN_S = int(os.environ.get("CMC_BILLING_COOLDOWN_S", str(24 * 60 * 60)))
BILLING_MARKERS = (
    "can't use your", "plan has ended", "payment is past due",
    "settings/billing", "credit balance is too low", "insufficient_quota",
    "402 payment required",
)
LIMIT_MARKERS = (
    "usage limit", "usage_limit", "rate limit", "rate_limit",
    "5-hour limit", "weekly limit", "quota", "too many requests",
    '"api_error_status":429', "status 429",
)
LIMIT_RETRY_BUFFER_S = 120


def is_billing_error(error: str | None) -> bool:
    if not error:
        return False
    low = str(error).lower()
    return any(marker in low for marker in BILLING_MARKERS)


def is_limit_error(error: str | None) -> bool:
    if not error:
        return False
    if is_billing_error(error):
        return True
    low = str(error).lower()
    return any(marker in low for marker in LIMIT_MARKERS)


def parse_limit_reset(error: str | None, now: float | None = None) -> float | None:
    """Parse provider reset timestamp from a limit error message (+buffer)."""
    if not error:
        return None
    text = str(error)
    now_ts = time() if now is None else now
    if is_billing_error(text):
        return now_ts + BILLING_COOLDOWN_S
    now_dt = datetime.fromtimestamp(now_ts).astimezone()

    # Claude: "You've hit your 5-hour limit · resets 11:30pm (America/Buenos_Aires)"
    m = re.search(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)(?:\s*\(([^)]+)\))?", text, re.I)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        ampm = m.group(3).lower()
        tz_name = (m.group(4) or "").strip()
        if 1 <= hour <= 12 and 0 <= minute <= 59:
            hour24 = (hour % 12) + (12 if ampm == "pm" else 0)
            tz = now_dt.tzinfo
            if tz_name:
                try:
                    tz = ZoneInfo(tz_name)
                except ZoneInfoNotFoundError:
                    pass
            ref = datetime.fromtimestamp(now_ts, tz=tz)
            cand = ref.replace(hour=hour24, minute=minute, second=0, microsecond=0)
            if cand.timestamp() <= now_ts:
                cand += timedelta(days=1)
            reset_ts = cand.timestamp() + LIMIT_RETRY_BUFFER_S
            if now_ts < reset_ts <= now_ts + 8 * 86400:
                return reset_ts

    # Codex: "try again at Dec 10th, 2026 4:45 AM"
    m = re.search(r"try again at\s+([A-Z][a-z]{2})\s+(\d{1,2})(?:st|nd|rd|th)?,\s+(\d{4})\s+(\d{1,2}:\d{2}\s*[AP]M)", text)
    if m:
        try:
            cand = datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)} {m.group(4)}", "%b %d %Y %I:%M %p")
            reset_ts = cand.replace(tzinfo=now_dt.tzinfo).timestamp() + LIMIT_RETRY_BUFFER_S
            if now_ts < reset_ts <= now_ts + 8 * 86400:
                return reset_ts
        except ValueError:
            pass

    # Codex short: "try again at 4:45 AM"
    m = re.search(r"try again at\s+(\d{1,2}:\d{2}\s*[AP]M)", text, re.I)
    if m:
        try:
            parsed = datetime.strptime(m.group(1).upper(), "%I:%M %p")
            cand = now_dt.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
            if cand.timestamp() <= now_ts:
                cand += timedelta(days=1)
            reset_ts = cand.timestamp() + LIMIT_RETRY_BUFFER_S
            if now_ts < reset_ts <= now_ts + 8 * 86400:
                return reset_ts
        except ValueError:
            pass
    return None


def any_engine_ready() -> bool:
    """True when at least one enabled memory engine is not on cooldown."""
    try:
        primary, fallback = load_engines()
    except ValueError:
        return True
    chain = [e for e in (primary, fallback, *ENGINES) if e in ENGINES and (e in (primary, fallback) or e not in OPT_IN_ENGINES) and not _disabled(e)]
    if not chain:
        return False
    return any(not _cooling(e) for e in chain)


MODELS_REGISTRY = Path(os.environ.get("CMC_MODELS_REGISTRY", str(Path.home() / ".agents" / "models.json")))
ENGINE_PROVIDER = {"haiku": "claude", "luna": "codex", "grok": "grok", "qwen": "go", "kontora": "kontora"}


def _disabled(engine: str) -> bool:
    """Switched off in the shared model registry (`models off <name>`)."""
    try:
        data = json.loads(MODELS_REGISTRY.read_text(encoding="utf-8"))
        entry = data.get(ENGINE_PROVIDER.get(engine, engine))
        return isinstance(entry, dict) and entry.get("enabled") is False
    except (OSError, ValueError, AttributeError):
        return False


def _cooldowns() -> dict:
    try:
        data = json.loads(COOLDOWN_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cooling(engine: str) -> bool:
    entry = _cooldowns().get(engine)
    return isinstance(entry, dict) and float(entry.get("until", 0)) > time()


def _remember_limit(engine: str, error: str, cwd: Path) -> float:
    """Engine hit its usage limit: skip it until reset or cooldown ends, count hits."""
    data = _cooldowns()
    entry = data.get(engine) if isinstance(data.get(engine), dict) else {}
    until = parse_limit_reset(error) or (time() + LIMIT_COOLDOWN_S)
    entry = {"until": until, "hits": int(entry.get("hits", 0)) + 1,
             "last_error": error[-200:]}
    data[engine] = entry
    try:
        tmp = COOLDOWN_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(COOLDOWN_PATH)
        from alerts import notify
        mins = max(1, int((until - time()) // 60))
        notify(cwd, f"{engine}-limit", f"limit hit #{entry['hits']}, skipped for {mins} min: {error}")
    except Exception:
        pass
    return until


def wiki_context_allowed(project: Path) -> bool:
    try:
        saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        projects = saved.get("wiki_context_projects", [])
        engines = saved.get("wiki_context_engines", [])
        selected = {engine for engine in load_engines() if engine}
        roots = saved.get("wiki_context_roots", [])
        resolved = project.resolve()
        registered = isinstance(projects, list) and str(resolved) in projects
        if isinstance(roots, list):
            registered = registered or any(
                isinstance(root, str) and not Path(root).is_symlink()
                and resolved != Path(root).resolve()
                and resolved.is_relative_to(Path(root).resolve())
                for root in roots
            )
        return (registered and isinstance(engines, list) and selected.issubset(engines))
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def load_engines() -> tuple[str, str | None]:
    try:
        saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError("memory engine is not configured") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("memory engine configuration is invalid") from exc
    if not isinstance(saved, dict) or not isinstance(saved.get("engine"), str):
        raise ValueError("memory engine configuration is invalid")
    primary = os.environ.get("CMC_ENGINE", saved["engine"])
    fallback = os.environ.get("CMC_FALLBACK_ENGINE", saved.get("fallback") or "") or None
    if primary not in ENGINES or fallback not in (*ENGINES, None):
        raise ValueError(f"Unknown memory engine: {primary!r}/{fallback!r}")
    return primary, fallback if fallback != primary else None


def _run(engine: str, prompt: str, cwd: Path, max_turns: int, tools: tuple[str, ...], json_schema: dict | None = None) -> dict:
    if tools:
        raise ValueError("memory models cannot receive tools")
    if engine == "grok":
        from grok_client import run_text_prompt as run_grok
        return run_grok(prompt, cwd, max_turns=max_turns, tools=tools, fallback=False, json_schema=json_schema)
    if engine == "qwen":
        from kontora_client import run_kontora
        return run_kontora(prompt, cwd)
    if engine == "kontora":
        from kontora_client import run_kontora
        return run_kontora(prompt, cwd, task="wiki-sborka", engine_name="kontora", json_schema=json_schema)
    if engine == "luna":
        from luna_client import run_luna
        return run_luna(prompt, cwd, writable=False)
    from claude_client import run_haiku
    return run_haiku(prompt, cwd, writable=False, max_turns=max_turns, json_schema=json_schema)


def engine_chain(prefer: str | None = None, prefer_fallback: bool = False, skip: str | None = None) -> list[str]:
    """Engines to try in order: preferred, configured primary and fallback, then the rest.

    Any engine whose subscription lapsed simply fails and the next one is tried, so
    memory keeps working while at least one CLI is signed in.
    """
    primary, fallback = load_engines()
    if prefer_fallback and fallback:
        primary, fallback = fallback, primary
    chain: list[str] = []
    tail = tuple(engine for engine in ENGINES if engine not in OPT_IN_ENGINES)
    for engine in (prefer, primary, fallback, *tail):
        if engine in ENGINES and engine not in chain and engine != skip and not _disabled(engine):
            chain.append(engine)
    ready = [engine for engine in chain if not _cooling(engine)]
    return ready or chain


def run_text_prompt(prompt: str, cwd: Path, *, max_turns: int = 2, tools: tuple[str, ...] = (), json_schema: dict | None = None, prefer_fallback: bool = False, prefer: str | None = None, skip: str | None = None) -> dict:
    from alerts import notify

    prompt, redacted = redact_sensitive(prompt)
    chain = engine_chain(prefer, prefer_fallback, skip)
    errors: list[str] = [] if chain else [f"all memory engines are switched off in {MODELS_REGISTRY}"]
    result: dict = {} if chain else {"ok": False, "error": errors[0]}
    limit_resets: list[float] = []
    for engine in chain:
        result = _attempt(engine, prompt, cwd, max_turns, tools, json_schema)
        if result.get("ok"):
            break
        error = str(result.get("error") or "unknown error")
        errors.append(f"{engine}: {error}")
        if is_limit_error(error):
            limit_resets.append(_remember_limit(engine, error, cwd))
    if errors and len(errors) < len(chain):
        result["fallback_from"] = chain[0]
        result["primary_error"] = errors[0]
    if not result.get("ok"):
        if limit_resets:
            result["rate_limited"] = True
            result["retry_after"] = min(limit_resets)
        notify(cwd, "Memory", "; ".join(errors))
    result["redacted"] = redacted
    return result


def _attempt(engine: str, prompt: str, cwd: Path, max_turns: int, tools: tuple[str, ...], json_schema: dict | None = None) -> dict:
    started = monotonic()
    try:
        kwargs = {"json_schema": json_schema} if json_schema is not None else {}
        result = _run(engine, prompt, cwd, max_turns, tools, **kwargs)
        if not isinstance(result, dict):
            raise ValueError("adapter returned invalid result")
        result = dict(result)
    except subprocess.TimeoutExpired:
        result = {"ok": False, "error": "adapter timeout"}
    except Exception:
        result = {"ok": False, "error": "adapter failure"}
    text = result.get("text")
    result["text"] = text if isinstance(text, str) else ""
    result["ok"] = result.get("ok") is True and bool(result["text"].strip())
    result["engine"] = engine
    result.setdefault("model", engine)
    result.setdefault("duration_s", round(monotonic() - started, 3))
    cost = result.get("cost_usd")
    result["cost_usd"] = cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0 else None
    result["cost_known"] = result["cost_usd"] is not None
    result["error"] = None if result["ok"] else str(result.get("error") or "empty adapter response")[:500]
    result["error_kind"] = None if result["ok"] else ("timeout" if "timeout" in result["error"].lower() else "adapter_error")
    return result
