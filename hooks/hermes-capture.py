"""Capture Hermes Agent conversations into the project's per-chat daily digest.

Called by a Hermes plugin after every LLM turn (detached, cheap). Reads new
user/assistant messages from Hermes' state.db (read-only) since the last
cursor, appends them to .cmc/pending/hermes-<session>.md, then flushes buffers
that have been idle for 10 minutes through the shared flush.py path.

Usage: hermes-capture.py <project_dir> [<state.db>]
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

if os.environ.get("CLAUDE_INVOKED_BY"):
    sys.exit(0)

TOOL_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_ROOT / "scripts"))
if (TOOL_ROOT / ".disabled-by-codex").exists() or os.environ.get("CMC_DISABLED") == "1":
    sys.exit(0)

from path_safety import append_text, atomic_write_text, managed_dir, validate_layout  # noqa: E402
from pending import project_lock, recover_orphans, valid_session_id  # noqa: E402
from transcript import format_turn  # noqa: E402

IDLE_SECONDS = 600


def capture(project: Path, db: Path) -> int:
    project = validate_layout(project, create_state=True)
    if not managed_dir(project, "wiki").is_dir():
        return 0
    state_dir = managed_dir(project, ".cmc")
    cursor_file = state_dir / "hermes-capture-state.json"
    try:
        last = int(json.loads(cursor_file.read_text()).get("last_id", 0))
    except (OSError, ValueError):
        last = None
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        if last is None:  # first run: start from now, do not replay history
            last = con.execute("select coalesce(max(id),0) from messages").fetchone()[0]
            rows = []
        else:
            rows = con.execute(
                "select id, session_id, role, content, timestamp from messages "
                "where id > ? and role in ('user','assistant') and active = 1 order by id",
                (last,)).fetchall()
    finally:
        con.close()
    n = 0
    with project_lock(project):
        pending = state_dir / "pending"
        pending.mkdir(exist_ok=True)
        for mid, sid, role, content, ts in rows:
            last = max(last, mid)
            chat = f"hermes-{sid}"
            if not content or not valid_session_id(chat):
                continue
            iso = datetime.fromtimestamp(ts, timezone.utc).isoformat()
            turn = format_turn("User" if role == "user" else "Assistant", content, iso)
            if turn:
                append_text(pending / f"{chat}.md", turn + "\n")
                n += 1
        atomic_write_text(cursor_file, json.dumps({"last_id": last}))
    return n


def main() -> int:
    if len(sys.argv) < 2:
        return 1
    project = Path(sys.argv[1]).expanduser().resolve()
    db = Path(sys.argv[2] if len(sys.argv) > 2 else "~/.hermes/state.db").expanduser()
    if not db.is_file():
        return 0
    capture(project, db)
    recover_orphans(project, IDLE_SECONDS)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
