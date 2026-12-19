"""
Memory flush agent - extracts important knowledge from conversation context.

Spawned by session-end.py or pre-compact.py as a background process. Reads
pre-extracted conversation context from a .md file, uses Grok
to decide what's worth saving, and appends the result to that project's
daily log.

Usage:
    uv run python flush.py <context_file.md> <session_id> <project_dir>
"""

from __future__ import annotations

# Pin the project dir before importing config (it reads env at import).
import os
import sys

os.environ["CLAUDE_INVOKED_BY"] = "memory_flush"

if len(sys.argv) >= 4:
    os.environ["CMC_PROJECT_DIR"] = sys.argv[3]

import hashlib
import re
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

TOOL_ROOT = Path(__file__).resolve().parent.parent
if (TOOL_ROOT / ".disabled-by-codex").exists() or os.environ.get("CMC_DISABLED") == "1":
    sys.exit(0)

from config import (
    DAILY_DIR,
    FLUSH_LOG_FILE,
    FLUSH_STATE_FILE,
    PROJECT_DIR,
    STATE_DIR,
    ensure_state_dir,
    memory_enabled,
)
from memory_contract import redact_sensitive
from model_client import is_limit_error
from pending import defer_limit_retry, project_lock
from path_safety import append_text, atomic_write_text

ensure_state_dir()

logging.basicConfig(
    filename=None if FLUSH_LOG_FILE.is_symlink() else str(FLUSH_LOG_FILE),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def load_flush_state() -> dict:
    if FLUSH_STATE_FILE.exists():
        try:
            return json.loads(FLUSH_STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_flush_state(state: dict) -> None:
    atomic_write_text(FLUSH_STATE_FILE, json.dumps(state))


def append_to_daily_log(content: str, section: str = "Session", session_id: str = "unknown",
                        event_key: str | None = None) -> bool:
    """Legacy free-form entry (kept for tools that still write one)."""
    today = datetime.now(timezone.utc).astimezone()
    daily_date = os.environ.get("CMC_DAILY_DATE", today.strftime("%Y-%m-%d"))
    identity = f"{daily_date}\0{event_key or content}"
    event_id = f"m-{daily_date.replace('-', '')}-{hashlib.sha256(identity.encode()).hexdigest()[:10]}"
    entry = (
        f"### {event_id} | {section} ({today.strftime('%H:%M')})\n\n"
        f"**Session:** `{session_id}`  \n"
        f"**Evidence:** model summary; original transcript may be unavailable\n\n"
        f"{content}\n\n"
    )
    return _edit_daily(daily_date, lambda text: None if event_id in text else text + entry)


def _daily_path(daily_date: str) -> Path:
    return DAILY_DIR / f"{daily_date}.md"


def _edit_daily(daily_date: str, change) -> bool:
    """Apply change(text) -> new text|None to a daily log under the daily lock."""
    log_path = _daily_path(daily_date)
    lock_path = STATE_DIR / "daily.lock"
    if log_path.is_symlink() or lock_path.is_symlink():
        raise ValueError("unsafe daily log path")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock:
        if sys.platform != "win32":
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        else:
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            if not log_path.exists():
                DAILY_DIR.mkdir(parents=True, exist_ok=True)
                log_path.write_text(f"# Daily Log: {daily_date}\n\n", encoding="utf-8")
            text = log_path.read_text(encoding="utf-8")
            new = change(text)
            if new is None or new == text:
                return False
            atomic_write_text(log_path, new)
        finally:
            if sys.platform != "win32":
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            else:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    return True


# --- per-chat digest -------------------------------------------------------

LOOKBACK_DAYS = 14
TAIL_LINES = 10


def _chat_id(flush_id: str) -> tuple[str, str]:
    """(chat id, agent) from the flush id: 'codex-<id>' for Codex, bare id for Claude."""
    for agent in ("codex", "hermes"):
        if flush_id.startswith(agent + "-"):
            return flush_id[len(agent) + 1:], agent
    return flush_id, "claude"


def _markers(chat_id: str) -> tuple[str, str]:
    return f"<!-- chat:{chat_id} -->", f"<!-- /chat:{chat_id} -->"


def _section(text: str, chat_id: str) -> str | None:
    start, end = _markers(chat_id)
    i = text.find(start)
    if i < 0:
        return None
    j = text.find(end, i)
    return text[i:j if j >= 0 else len(text)]


def _previous_section(chat_id: str, daily_date: str) -> tuple[str, str] | None:
    """Latest earlier day that has this chat: (date, section)."""
    day = datetime.strptime(daily_date, "%Y-%m-%d")
    from datetime import timedelta
    for back in range(1, LOOKBACK_DAYS + 1):
        d = (day - timedelta(days=back)).strftime("%Y-%m-%d")
        path = _daily_path(d)
        if path.is_file() and not path.is_symlink():
            sec = _section(path.read_text(encoding="utf-8"), chat_id)
            if sec:
                return d, sec
    return None


def _bullets(section: str) -> list[str]:
    import re
    return [line for line in section.splitlines() if re.match(r"- \d\d:\d\d ", line)]


def _split_title(context: str) -> tuple[str, str]:
    title = ""
    kept = []
    for line in context.splitlines():
        if line.startswith("**Chat title:**"):
            title = line[len("**Chat title:**"):].strip()
        else:
            kept.append(line)
    return title, "\n".join(kept).strip()


DIGEST_RULES = """You turn a chunk of a work chat into a short timestamped digest for the daily log.
The chat is between Dima (the user) and an AI agent. Write in Russian.

Output format, nothing else:
ABOUT: <1-2 sentences: what problem Dima came with and what is being solved>   (only if asked below)
EARLIER: <2-4 sentences: decisions, open proposals and status from the previous days>   (only if asked below)
- HH:MM Дима: <gist of his message>
- HH:MM Агент: <gist of the agent message>

Who is who (critical):
- "User" turns are Dima. "Assistant" turns are the agent ("Агент").
- "Other agent" turns are messages another agent sent into this chat. Write them as
  "Другой агент", never as Дима. They are tasks or reports, not Dima's decisions.
- Never put an agent idea into a Дима line. If Dima only says "да"/"делай"/"согласен",
  write what he agreed to, e.g. "Дима: согласен с вариантом X (выжимка по репликам)".

What to keep:
- Every decision, agreement, refusal, condition, correction, number, date, name, path,
  amount and deadline. Keep exact values.
- If Dima says an earlier statement was wrong, write the line as
  "Дима: поправка: <what was wrong> -> <correct version>".
- Agent lines: at most 2 short sentences: key finding, proposal (marked as such), what it
  did, what it asked. Keep numbers. Drop its explanations and reasoning.
- Other agent lines: one sentence with the task.
- Dima lines: his own words, nearly verbatim. Only drop filler words and fix obvious
  voice-typing errors. Never rephrase his decision, condition or reason into your words.
- Keep the reason for every decision and refusal (his or the agent's), in a few words.
- A one-off request is not a standing rule unless Dima says "всегда", "запомни",
  "впредь" or similar. Do not infer preferences from his tone.
- Merge several consecutive turns of one speaker into one line. Use the time of the first.

What to drop: greetings, "ок", "продолжай", progress chatter, command output, code,
repetitions of what the recent digest already says.

Do not repeat lines that are already in the recent digest below.
If the chunk has at least one Dima ("User") message, never answer FLUSH_OK: write his line.
If an agent completed a task, changed code/data, closed items, or reported results (even in a chat started by "Other agent" with no Dima message), never answer FLUSH_OK: write the agent's result line.
Only a chunk with no Dima message and only empty/progress chatter may be answered exactly: FLUSH_OK
"""


def run_flush(context: str, recent: str = "", ask_about: bool = False, earlier: str = "",
              skip: str | None = None) -> tuple[str, dict]:
    """Ask the memory model for a timestamped digest of the new chat turns."""
    context, redacted = redact_sensitive(context)
    asks = []
    if ask_about:
        asks.append("This is the first record of this chat: write the ABOUT line.")
    if earlier:
        asks.append("The chat continues from an earlier day: write the EARLIER line from the "
                    "previous digest below.")
    prompt = DIGEST_RULES + "\n" + ("\n".join(asks) or "Do not write ABOUT or EARLIER lines.")
    if earlier:
        prompt += "\n\n## Previous days digest (data)\n" + earlier
    if recent:
        prompt += "\n\n## Recent digest of this chat (data, already saved)\n" + recent
    prompt += "\n\n## New chat turns (data)\n" + context

    from model_client import run_text_prompt

    result = run_text_prompt(prompt, PROJECT_DIR, max_turns=2, prefer=_engine_for(_AGENT), skip=skip)
    if not result.get("ok"):
        return "", result
    if redacted:
        result["redacted"] = True
    return str(result.get("text") or ""), result


# Digests go to Qwen4 Max, then Neon low, via the Kontora model table (Dima's decision 10.12, kontora#62).
# If that fails, the configured engines (Haiku, Luna) still save the chat.
AGENT_ENGINES = {"claude": "qwen", "codex": "qwen", "hermes": "qwen"}
_AGENT = "claude"


def _engine_for(agent: str) -> str | None:
    return AGENT_ENGINES.get(agent)


def _parse_digest(text: str) -> tuple[str, str, list[str]]:
    about = earlier = ""
    lines: list[str] = []
    for raw in text.strip().splitlines():
        line = raw.strip()
        if line.upper().startswith("ABOUT:"):
            about = line[6:].strip()
        elif line.upper().startswith("EARLIER:"):
            earlier = line[8:].strip()
        elif re.match(r"- \d\d:\d\d ", line):
            lines.append(line)
    return about, earlier, lines


def write_digest(chat_id: str, agent: str, daily_date: str, title: str, about: str,
                 earlier: str, prev_date: str | None, lines: list[str]) -> bool:
    start, end = _markers(chat_id)
    body = "\n".join(lines) + "\n"

    def change(text: str) -> str:
        i = text.find(start)
        if i >= 0:
            j = text.find(end, i)
            if j < 0:
                return text.rstrip("\n") + "\n" + body + end + "\n"
            return text[:j] + body + text[j:]
        resume = {"codex": "codex resume", "hermes": "hermes сессия"}.get(agent, "claude --resume")
        head = f"## Чат: {title or about[:80] or chat_id}\n\n"
        meta = [f"- Исходный чат: {agent}, `{resume} {chat_id}`"]
        if prev_date:
            meta.append(f"- Начат {prev_date}, выжимка за тот день: daily/{prev_date}.md")
        if about:
            meta.append(f"- О чём: {about}")
        if earlier:
            meta.append(f"- Ранее: {earlier}")
        return (text.rstrip("\n") + "\n\n" + start + "\n" + head + "\n".join(meta) + "\n\n"
                + body + end + "\n")

    return _edit_daily(daily_date, change)


def flush_digest(context: str, flush_id: str) -> tuple[bool, dict]:
    """Digest new turns and add them to this chat's section of today's daily log."""
    global _AGENT
    chat_id, agent = _chat_id(flush_id)
    _AGENT = agent
    daily_date = os.environ.get("CMC_DAILY_DATE", datetime.now().astimezone().strftime("%Y-%m-%d"))
    title, context = _split_title(context)
    if not context:
        return False, {"ok": True, "text": "FLUSH_OK"}
    today_path = _daily_path(daily_date)
    current = _section(today_path.read_text(encoding="utf-8"), chat_id) if today_path.is_file() else None
    prev = None if current else _previous_section(chat_id, daily_date)
    recent = "\n".join(_bullets(current or (prev[1] if prev else ""))[-TAIL_LINES:])
    response, result = run_flush(
        context, recent=recent, ask_about=current is None and prev is None,
        earlier=prev[1] if prev else "")
    if not result.get("ok") or response.strip() == "FLUSH_OK":
        return False, result
    about, earlier, lines = _parse_digest(response)
    if not lines and "**User" in context:
        # Off-format answer (the model replied to the chat instead of digesting it):
        # retry once with the next engine, otherwise keep the input for a later retry.
        response, result = run_flush(
            context, recent=recent, ask_about=current is None and prev is None,
            earlier=prev[1] if prev else "", skip=result.get("engine"))
        about, earlier, lines = _parse_digest(response) if result.get("ok") else ("", "", [])
        if not lines:
            return False, {**result, "ok": False, "error": "digest not in the expected format"}
    if not lines and current is not None:
        return False, result
    return write_digest(chat_id, agent, daily_date, title, about, earlier,
                        prev[0] if prev else None, lines), result


def maybe_trigger_compilation() -> None:
    """Delegate to maybe_compile.trigger_if_due (shared by SessionStart too)."""
    try:
        from maybe_compile import trigger_if_due
        status = trigger_if_due()
        logging.info("maybe_compile: %s", status)
    except Exception as e:
        logging.error("maybe_compile failed: %s", e)


def main():
    # ponytail: serialize per-project model flushes; per-item locks if throughput matters.
    with project_lock(PROJECT_DIR, "flush"):
        _main_locked()


def _remove_context(context_file: Path) -> None:
    with project_lock(PROJECT_DIR):
        context_file.unlink(missing_ok=True)
        context_file.with_suffix(".retry.json").unlink(missing_ok=True)


def _main_locked():
    if (STATE_DIR / "purge-paused").exists():
        return
    if len(sys.argv) < 3:
        logging.error("Usage: %s <context_file.md> <session_id> [project_dir]", sys.argv[0])
        sys.exit(1)

    context_file = Path(sys.argv[1])
    session_id = sys.argv[2]

    try:
        safe_context = context_file.resolve().is_relative_to(STATE_DIR.resolve())
    except OSError:
        safe_context = False
    if not safe_context or not context_file.is_file():
        logging.error("Context must be a regular file inside the project .cmc directory")
        return

    logging.info(
        "flush.py started for session %s in project %s, context: %s",
        session_id, PROJECT_DIR, context_file,
    )

    if not memory_enabled():
        logging.info("SKIP: memory not enabled for project %s (no wiki/ dir)", PROJECT_DIR)
        _remove_context(context_file)
        return

    if not context_file.exists():
        logging.error("Context file not found: %s", context_file)
        return

    context = context_file.read_text(encoding="utf-8").strip()
    if not context:
        logging.info("Context file is empty, skipping")
        _remove_context(context_file)
        return

    # Dedupe by CONTENT hash, not session_id+time window: per-turn capture flushes
    # the same session repeatedly with DIFFERENT deltas, so a time window would
    # drop real content. A content hash skips only exact repeats (e.g. a SessionEnd
    # flush racing a SessionStart recovery of the same buffer).
    content_hash = hashlib.sha256(context.encode("utf-8")).hexdigest()[:16]
    state = load_flush_state()
    recent_hashes = state.get("recent_hashes", [])
    if not isinstance(recent_hashes, list):
        recent_hashes = []
    if content_hash in recent_hashes:
        logging.info("Skipping duplicate flush (content hash %s)", content_hash)
        _remove_context(context_file)
        return

    logging.info(
        "Flushing session %s: %d chars (hash %s)", session_id, len(context), content_hash
    )

    saved, result = flush_digest(context, session_id)

    # FLUSH_OK / FLUSH_ERROR go to the log file only: writing them into the
    # daily log changes its hash and re-triggers compilation after every
    # session, even when nothing of value was saved.
    if not result.get("ok"):
        logging.error("Result: FLUSH_ERROR: %s", result.get("error"))
        if result.get("rate_limited") or is_limit_error(result.get("error")):
            defer_limit_retry(context_file, PROJECT_DIR, result.get("retry_after"))
            logging.info("Deferred context until limit resets: %s", context_file)
        else:
            logging.info("Keeping context for retry: %s", context_file)
        maybe_trigger_compilation()
        return
    logging.info("Result: %s engine=%s", "saved to chat digest" if saved else "FLUSH_OK",
                 result.get("engine", "unknown"))

    recent_hashes.append(content_hash)
    save_flush_state(
        {
            "recent_hashes": recent_hashes[-50:],
            "last_session_id": session_id,
            "timestamp": time.time(),
        }
    )
    _remove_context(context_file)

    if saved:
        try:
            from kontora_client import kontora_notify_after_flush
            kontora_notify_after_flush(PROJECT_DIR)
        except Exception:
            pass
    maybe_trigger_compilation()
    logging.info("Flush complete for session %s", session_id)


if __name__ == "__main__":
    main()
