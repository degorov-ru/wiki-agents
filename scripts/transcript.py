"""Shared incremental reader for Claude Code and Antigravity JSONL transcripts.

Claude transcripts are append-only, so a monotonic BYTE OFFSET is a reliable
"already captured up to here" cursor — no dependency on per-line uuids (some lines
are queue-operations with no uuid/message). Every memory hook (Stop / SessionEnd /
PreCompact) reads turns through here so they share one cursor and never double
count. The turn formatting matches the historical session-end extractor so daily
entries stay consistent.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from path_safety import atomic_write_text

_T3_RELAY = re.compile(r"^\[T3 Code: the agent in T3 thread [^\]]*\]\s*")
_OTHER_AGENT = re.compile(
    r"^(Another Claude session sent a message|<agent-message\b|Delegated task node:)")
_SERVICE_BLOCK = re.compile(
    r"<(system-reminder|local-command-stdout|local-command-caveat|command-name|"
    r"command-message|command-args|task-notification)\b[^>]*>.*?</\1>", re.S)
# Whole messages that are machinery, not conversation.
_SERVICE_MESSAGE = re.compile(
    r"^(This session is being continued from a previous conversation|"
    r"Base directory for this skill:|Context handoff \(|Caveat: The messages below)")
USER_MAX = 4000
AGENT_MAX = 1500


def _clip(text: str, limit: int) -> str:
    """Keep the start and the end (where conclusions and questions usually are)."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half].rstrip()}\n[...сокращено {len(text) - limit} знаков...]\n{text[-half:].lstrip()}"


def _local_time(ts: object) -> str:
    if not isinstance(ts, str) or not ts:
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except ValueError:
        return ""


def format_turn(label: str, text: str, ts: object = None) -> str | None:
    """One transcript turn as `**Label [HH:MM]:** text`.

    Service inserts (hook context, system reminders) are dropped, and a message
    another agent relayed through T3 is labelled as an agent, never as the user.
    """
    text = _SERVICE_BLOCK.sub("", text).strip()
    if not text or _SERVICE_MESSAGE.match(text):
        return None
    if label == "User" and _T3_RELAY.match(text):
        label, text = "Other agent", _T3_RELAY.sub("", text, count=1).strip()
    elif label == "User" and _OTHER_AGENT.match(text):
        label = "Other agent"
    text = _clip(text, USER_MAX if label == "User" else AGENT_MAX)
    hhmm = _local_time(ts)
    return f"**{label}{f' [{hhmm}]' if hhmm else ''}:** {text}\n"


def _turn_from_entry(entry: dict) -> str | None:
    if entry.get("type") == "custom-title" and isinstance(entry.get("customTitle"), str):
        return f"**Chat title:** {entry['customTitle'].strip()}\n"
    msg = entry.get("message")
    if isinstance(msg, dict):
        role = msg.get("role", "")
        content = msg.get("content", "")
    else:
        role = entry.get("role", "")
        content = entry.get("content", "")
        if entry.get("type") == "USER_INPUT" and entry.get("source") == "USER_EXPLICIT":
            role = "user"
        elif entry.get("type") == "PLANNER_RESPONSE" and entry.get("source") == "MODEL":
            role = "assistant"

    if role not in ("user", "assistant"):
        return None

    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        content = "\n".join(parts)

    if isinstance(content, str) and content.strip():
        return format_turn("User" if role == "user" else "Assistant", content, entry.get("timestamp"))
    return None


def read_new_turns(transcript_path: Path, since_offset: int) -> tuple[str, int, int]:
    """Return (turns_md, new_offset, n_turns) for COMPLETE JSONL lines after
    ``since_offset``.

    Only advances past newline-terminated lines, so a transcript being written
    concurrently never yields a half-written record. If the file is smaller than
    ``since_offset`` (rotated/truncated) the cursor resets to 0.
    """
    try:
        size = transcript_path.stat().st_size
    except OSError:
        return "", since_offset, 0

    start = since_offset if 0 <= since_offset <= size else 0
    if start >= size:
        return "", start, 0

    with transcript_path.open("rb") as f:
        f.seek(start)
        raw = f.read()

    nl = raw.rfind(b"\n")
    if nl == -1:
        return "", start, 0  # no complete line yet
    consumed = raw[: nl + 1]
    new_offset = start + len(consumed)

    turns: list[str] = []
    for line in consumed.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        turn = _turn_from_entry(entry) if isinstance(entry, dict) else None
        if turn:
            turns.append(turn)

    return "\n".join(turns), new_offset, len(turns)


def load_offset(state_file: Path, transcript_path: str) -> int:
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    entry = data.get(transcript_path) if isinstance(data, dict) else None
    if isinstance(entry, dict):
        try:
            return int(entry.get("offset", 0))
        except (TypeError, ValueError):
            return 0
    return 0


def save_offset(state_file: Path, transcript_path: str, offset: int, session_id: str) -> None:
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, json.JSONDecodeError):
        data = {}
    data[transcript_path] = {"offset": int(offset), "session_id": session_id}
    if len(data) > 200:  # bound the state file
        for key in list(data.keys())[:-200]:
            del data[key]
    state_file.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(state_file, json.dumps(data))
