"""Rebuild one day's per-chat digest from the original chat transcripts.

For days logged in the old free-form format, or when a digest went wrong. Reads
Claude Code and Codex transcripts of the project, keeps only turns of that day,
and digests them chat by chat through flush.py. The old log is kept as
daily/<date>.md.old-format next to it; nothing is deleted.

Usage: rebuild_daily.py <project_dir> <YYYY-MM-DD> [--apply]
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

CHUNK_CHARS = 30_000


def _claude_dir(project: Path) -> Path:
    return Path.home() / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(project))


def _local_day(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")


def claude_chats(project: Path, day: str) -> list[tuple[str, str, float]]:
    from transcript import _turn_from_entry
    chats = []
    for f in sorted(_claude_dir(project).glob("*.jsonl")):
        turns, title, first = [], "", None
        for line in f.open(encoding="utf-8", errors="replace"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "custom-title":
                title = e.get("customTitle") or title
                continue
            ts = e.get("timestamp")
            if not isinstance(ts, str) or _local_day(ts) != day:
                continue
            turn = _turn_from_entry(e)
            if turn:
                turns.append(turn)
                first = first or datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        if turns and any(t.startswith("**User") for t in turns):
            head = f"**Chat title:** {title}\n" if title else ""
            chats.append((f.stem, head + "\n".join(turns), first))
    return chats


def codex_chats(project: Path, day: str) -> list[tuple[str, str, float]]:
    from transcript import format_turn
    chats = []
    root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
    for f in sorted(root.rglob("*.jsonl")) if root.is_dir() else []:
        lines = f.open(encoding="utf-8", errors="replace")
        try:
            meta = json.loads(next(lines)).get("payload", {})
        except (StopIteration, ValueError):
            continue
        if Path(str(meta.get("cwd", ""))).resolve() != project or not meta.get("id"):
            continue
        turns, first = [], None
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            p, ts = e.get("payload") or {}, e.get("timestamp")
            if not isinstance(ts, str) or _local_day(ts) != day:
                continue
            kind = {"user_message": "User", "agent_message": "Assistant"}.get(p.get("type"))
            turn = format_turn(kind, str(p.get("message") or ""), ts) if kind else None
            if turn:
                turns.append(turn)
                first = first or datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        if turns and any(t.startswith("**User") for t in turns):
            chats.append((f"codex-{meta['id']}", "\n".join(turns), first))
    return chats


def _chunks(text: str) -> list[str]:
    out, cur = [], ""
    for turn in re.split(r"\n(?=\*\*(?:User|Assistant|Other agent)[ :\[])", text):
        if cur and len(cur) + len(turn) > CHUNK_CHARS:
            out.append(cur)
            cur = ""
        cur += turn + "\n"
    return out + ([cur] if cur.strip() else [])


def main() -> int:
    project = Path(sys.argv[1]).expanduser().resolve()
    day, apply = sys.argv[2], "--apply" in sys.argv
    os.environ["CMC_PROJECT_DIR"] = str(project)
    os.environ["CMC_DAILY_DATE"] = day
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    chats = claude_chats(project, day) + codex_chats(project, day)
    # Scripted runs open with the same prompt every time; a person does not.
    from collections import Counter
    def opening(text: str) -> str:
        m = re.search(r"\*\*User[^*]*\*\* (.{0,100})", text)
        return m.group(1) if m else ""
    seen = Counter(opening(c[1]) for c in chats)
    chats = sorted((c for c in chats if seen[opening(c[1])] < 3), key=lambda c: c[2])
    total = sum(len(c[1]) for c in chats)
    print(f"{len(chats)} chats, {total} chars")
    if not apply:
        return 0
    sys.argv = sys.argv[:1]  # flush.py reads a project dir from argv[3]
    import flush
    log = project / "daily" / f"{day}.md"
    old = log.with_name(f"{day}.md.old-format")
    if log.exists():
        if old.exists():
            log.unlink()
        else:
            log.rename(old)
    failed = 0
    for chat_id, text, _ in chats:
        for chunk in _chunks(text):
            saved, result = flush.flush_digest(chunk, chat_id)
            if not result.get("ok"):
                failed += 1
                print(f"FAILED {chat_id}: {result.get('error')}")
        print(f"done {chat_id}")
    if not log.exists() and old.exists():
        old.rename(log)  # nothing was rebuilt: keep the old log
        print("nothing rebuilt, old log restored")
    print(f"failed chunks: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
