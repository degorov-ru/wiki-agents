"""Configured memory-engine dispatcher."""

from __future__ import annotations

import json
import os
import math
import subprocess
from time import monotonic, time
from pathlib import Path

from memory_contract import redact_sensitive


TOOL_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = TOOL_ROOT / "engine.json"
ENGINES = ("haiku", "luna", "grok")
COOLDOWN_PATH = TOOL_ROOT / ".engine-cooldown.json"
LIMIT_COOLDOWN_S = int(os.environ.get("CMC_LIMIT_COOLDOWN_S", str(3 * 60 * 60)))
LIMIT_MARKERS = ("usage limit", "rate limit", "quota", "too many requests")


MODELS_REGISTRY = Path(os.environ.get("CMC_MODELS_REGISTRY", str(Path.home() / ".agents" / "models.json")))
ENGINE_PROVIDER = {"haiku": "claude", "luna": "codex", "grok": "grok"}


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


def _remember_limit(engine: str, error: str, cwd: Path) -> None:
    """Engine hit its usage limit: skip it until the cooldown ends, count hits."""
    data = _cooldowns()
    entry = data.get(engine) if isinstance(data.get(engine), dict) else {}
    entry = {"until": time() + LIMIT_COOLDOWN_S, "hits": int(entry.get("hits", 0)) + 1,
             "last_error": error[-200:]}
    data[engine] = entry
    try:
        tmp = COOLDOWN_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(COOLDOWN_PATH)
        from alerts import notify
        notify(cwd, f"{engine}-limit", f"limit hit #{entry['hits']}, skipped for {LIMIT_COOLDOWN_S // 60} min: {error}")
    except Exception:
        pass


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
    for engine in (prefer, primary, fallback, *ENGINES):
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
    for engine in chain:
        result = _attempt(engine, prompt, cwd, max_turns, tools, json_schema)
        if result.get("ok"):
            break
        error = str(result.get("error") or "unknown error")
        errors.append(f"{engine}: {error}")
        if any(marker in error.lower() for marker in LIMIT_MARKERS):
            _remember_limit(engine, error, cwd)
    if errors and len(errors) < len(chain):
        result["fallback_from"] = chain[0]
        result["primary_error"] = errors[0]
    if not result.get("ok"):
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
