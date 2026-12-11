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
try:
    text = modeli.ask(task, sys.stdin.read(), timeout=timeout)
    print(json.dumps({"ok": True, "text": text, "model": modeli.last_model, "note": modeli.last_note}))
except modeli.LimitError as e:
    reset = f" Try again at {e.reset:%H:%M}." if e.reset else ""
    print(json.dumps({"ok": False, "error": f"rate limit: {e}{reset}"}))
"""


def run_kontora(prompt: str, cwd: Path, *, timeout: int | None = None) -> dict:
    timeout = timeout or KONTORA_TIMEOUT
    started = time()
    base = {"engine": "qwen", "model": KONTORA_TASK}
    if not (KONTORA_DIR / "scripts" / "razbor" / "modeli.py").is_file():
        return {**base, "ok": False, "error": f"Kontora model table not found in {KONTORA_DIR}"}
    env = os.environ.copy()
    env["CMC_DISABLED"] = "1"
    try:
        proc = subprocess.run(
            [UV_BIN, "run", "--directory", str(KONTORA_DIR), "python", "-c", _CHILD,
             KONTORA_TASK, str(timeout)],
            input=prompt, capture_output=True, text=True, timeout=timeout * 2 + 60, env=env,
        )
    except subprocess.TimeoutExpired:
        return {**base, "ok": False, "error": f"timeout after {timeout * 2 + 60}s"}
    except OSError as exc:
        return {**base, "ok": False, "error": str(exc)[-500:]}
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {**base, "ok": False, "error": (proc.stderr or proc.stdout or "empty response")[-500:]}
    text = str(data.get("text") or "").strip()
    ok = bool(data.get("ok")) and bool(text)
    return {
        **base,
        "ok": ok,
        "model": data.get("model") or KONTORA_TASK,
        "text": text,
        "duration_s": round(time() - started, 1),
        "error": None if ok else str(data.get("error") or "empty Kontora response")[-500:],
    }
