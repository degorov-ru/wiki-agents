"""Chat digests through the Kontora model table (task "pereskaz": Qwen4 Max, then Neon low).

Reuses Kontora's scripts/razbor/modeli.py: model versions, limits and the call log
(.cmc/models/calls.jsonl) live there. Without Kontora this engine just fails and the
next memory engine is tried.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from time import time


KONTORA_DIR = Path(os.environ.get("CMC_KONTORA_DIR", str(Path.home() / "AI Projects" / "Контора")))
KONTORA_TASK = os.environ.get("CMC_KONTORA_TASK", "pereskaz")
KONTORA_TIMEOUT = int(os.environ.get("CMC_KONTORA_TIMEOUT", "900"))
UV_BIN = os.environ.get("CMC_UV_BIN") or shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")

# Child: prompt on stdin, one JSON line on stdout. Limit errors keep the "rate limit" marker
# so model_client cools the engine down until the reported reset.
_CHILD = r"""
import json, sys
sys.path.insert(0, "scripts/razbor")
import modeli
task, timeout = sys.argv[1], int(sys.argv[2])
schema = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else None
try:
    out = modeli.ask(task, sys.stdin.read(), schema=schema, timeout=timeout)
    text = json.dumps(out, ensure_ascii=False) if isinstance(out, (dict, list)) else str(out)
    print(json.dumps({"ok": True, "text": text, "model": modeli.last_model, "note": modeli.last_note}))
except modeli.LimitError as e:
    reset = f" Try again at {e.reset:%H:%M}." if e.reset else ""
    print(json.dumps({"ok": False, "error": f"rate limit: {e}{reset}"}))
"""


def run_kontora(
    prompt: str,
    cwd: Path,
    *,
    timeout: int | None = None,
    task: str | None = None,
    engine_name: str = "qwen",
    json_schema: dict | None = None,
) -> dict:
    timeout = timeout or KONTORA_TIMEOUT
    use_task = task or KONTORA_TASK
    started = time()
    base = {"engine": engine_name, "model": use_task}
    if not (KONTORA_DIR / "scripts" / "razbor" / "modeli.py").is_file():
        return {**base, "ok": False, "error": f"Kontora model table not found in {KONTORA_DIR}"}
    env = os.environ.copy()
    env["CMC_DISABLED"] = "1"
    schema_path = ""
    try:
        if json_schema is not None:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8", delete=False) as tf:
                json.dump(json_schema, tf, ensure_ascii=False)
                schema_path = tf.name
        proc = subprocess.run(
            [UV_BIN, "run", "--directory", str(KONTORA_DIR), "python", "-c", _CHILD,
             use_task, str(timeout), schema_path],
            input=prompt, capture_output=True, text=True, timeout=timeout * 2 + 60, env=env,
        )
    except subprocess.TimeoutExpired:
        return {**base, "ok": False, "error": f"timeout after {timeout * 2 + 60}s"}
    except OSError as exc:
        return {**base, "ok": False, "error": str(exc)[-500:]}
    finally:
        if schema_path:
            try:
                Path(schema_path).unlink(missing_ok=True)
            except OSError:
                pass
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {**base, "ok": False, "error": (proc.stderr or proc.stdout or "empty response")[-500:]}
    text = str(data.get("text") or "").strip()
    ok = bool(data.get("ok")) and bool(text)
    return {
        **base,
        "ok": ok,
        "model": data.get("model") or use_task,
        "text": text,
        "duration_s": round(time() - started, 1),
        "error": None if ok else str(data.get("error") or "empty Kontora response")[-500:],
    }


def _kontora_python() -> Path | None:
    py = KONTORA_DIR / ".venv" / "bin" / "python"
    return py if py.is_file() else None


def kontora_session_context(project_dir: Path, *, timeout: float = 3.0) -> str:
    """Inject open Kontora tasks ONLY for explicitly bound IP client workspaces. Fast, 0 tokens, fail-open."""
    py = _kontora_python()
    bridge = KONTORA_DIR / "scripts" / "memory" / "project_bridge.py"
    if py is None or not bridge.is_file():
        return ""
    env = os.environ.copy()
    env["CMC_DISABLED"] = "1"
    try:
        proc = subprocess.run(
            [str(py), "-m", "scripts.memory.project_bridge", "hook-context", str(project_dir)],
            cwd=str(KONTORA_DIR), capture_output=True, text=True, timeout=timeout, env=env, check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def kontora_notify_after_flush(project_dir: Path) -> None:
    """Detached background check after a new daily digest is saved. No-op for non-client folders."""
    py = _kontora_python()
    bridge = KONTORA_DIR / "scripts" / "memory" / "project_bridge.py"
    if py is None or not bridge.is_file():
        return
    env = os.environ.copy()
    env["CMC_DISABLED"] = "1"
    env["CLAUDE_INVOKED_BY"] = "kontora_after_flush"
    try:
        subprocess.Popen(
            [str(py), "-m", "scripts.memory.project_bridge", "hook-after-flush", str(project_dir)],
            cwd=str(KONTORA_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env, start_new_session=True,
        )
    except Exception:
        pass
