"""Wait until the project's pending chat digests reach daily/, then print the
fresh table of contents of today's chats.

Run by the agent at chat start when SessionStart says memory is still being
written. Usage: wait_memory.py <project_dir> [timeout_seconds]
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from pending import flushes_running  # noqa: E402


def _fresh_index(project_dir: Path) -> str:
    spec = importlib.util.spec_from_file_location(
        "cmc_session_start", SCRIPTS.parent / "hooks" / "session-start.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._read_recent_daily(project_dir / "daily", 30)


def main() -> int:
    project_dir = Path(sys.argv[1]).expanduser().resolve()
    timeout = int(sys.argv[2]) if len(sys.argv) > 2 else 120
    start = time.time()
    running = flushes_running(project_dir)
    started = list(running)
    while running and time.time() - start < timeout:
        time.sleep(2)
        running = flushes_running(project_dir)
    waited = int(time.time() - start)
    if running:
        print(f"Память дописывается дольше {timeout} с ({len(running)} шт.). "
              "Daily может быть неполным: скажи об этом Диме.")
    elif any(ctx.exists() for ctx in started):
        print(f"Память обновлена не полностью ({waited} с): пересказ части чатов не получился, "
              "повтор будет позже. Daily может быть неполным: скажи об этом Диме.")
    else:
        print(f"Память обновлена за {waited} с.")
    print("\nСвежее оглавление сегодняшних чатов (вместо того, что было при старте):\n")
    print(_fresh_index(project_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
