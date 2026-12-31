"""Per-turn raw capture buffers + batched hand-off to flush.py (the Grok step).

Design: the Stop hook captures raw turn-deltas into .cmc/pending/<session>.md with
NO LLM call (loop-free hot path). Grok summarization runs batched —
at SessionEnd / PreCompact (flush this session's buffer) and at SessionStart
(recover buffers orphaned by an abrupt close). Every flush.py spawn carries
CLAUDE_INVOKED_BY so Claude hooks no-op for detached memory jobs.
"""

from __future__ import annotations

import os
import json
import re
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import time
from types import SimpleNamespace

TOOL_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = TOOL_ROOT / "scripts"
FLUSH_SCRIPT = SCRIPTS_DIR / "flush.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from transcript import load_offset, read_new_turns, save_offset  # noqa: E402
from path_safety import atomic_write_text, contained_file, managed_dir, validate_layout  # noqa: E402


def compile_retry_delay(entry: dict) -> int:
    if (entry.get("stage") == "coverage"
            and str(entry.get("error", "")).startswith("source coverage not verified:")):
        return 30 * 60
    return 6 * 60 * 60


@contextmanager
def project_lock(project_dir: Path, name: str = "pending"):
    project_dir = validate_layout(project_dir, create_state=True)
    state = managed_dir(project_dir, ".cmc")
    lock_path = state / f"{name}.lock"
    if lock_path.is_symlink():
        raise ValueError("unsafe project lock")
    with lock_path.open("a+") as lock:
        if sys.platform == "win32":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if sys.platform == "win32":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def valid_session_id(session_id: str) -> bool:
    return bool(isinstance(session_id, str) and session_id != "unknown"
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}", session_id))


def _ts() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S-%f")


def _pending_dir(project_dir: Path) -> Path:
    state = managed_dir(validate_layout(project_dir, create_state=True), ".cmc")
    pending = state / "pending"
    if pending.is_symlink() or (pending.exists() and not pending.is_dir()):
        raise ValueError("unsafe pending directory")
    if pending.exists() and not pending.resolve().is_relative_to(state.resolve()):
        raise ValueError("pending directory escapes project state")
    return pending


def _capture_intent(project_dir: Path) -> Path:
    return project_dir / ".cmc" / "capture-intent.json"


def _recover_capture(project_dir: Path) -> None:
    intent = _capture_intent(project_dir)
    if not intent.exists():
        return
    state_dir = project_dir / ".cmc"
    if state_dir.is_symlink() or intent.is_symlink():
        raise RuntimeError("unsafe capture intent")
    data = json.loads(intent.read_text(encoding="utf-8"))
    session_id = data.get("session_id")
    payload_text = data.get("payload")
    old_size = data.get("old_size")
    new_offset = data.get("new_offset")
    transcript = data.get("transcript")
    expected = f".cmc/pending/{session_id}.md"
    if (not valid_session_id(session_id) or data.get("buffer") != expected
            or not isinstance(payload_text, str) or not isinstance(old_size, int)
            or old_size < 0 or not isinstance(new_offset, int) or new_offset < 0
            or not isinstance(transcript, str)):
        raise RuntimeError("invalid capture intent")
    pending = state_dir / "pending"
    buf = pending / f"{session_id}.md"
    if pending.is_symlink() or buf.is_symlink():
        raise RuntimeError("unsafe capture buffer")
    payload = payload_text.encode()
    buf.parent.mkdir(parents=True, exist_ok=True)
    current = buf.stat().st_size if buf.exists() else 0
    if current == old_size:
        with buf.open("ab") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    elif current < old_size or buf.read_bytes()[old_size:] != payload:
        raise RuntimeError("capture buffer changed during recovery")
    save_offset(state_dir / "claude-capture-state.json", transcript, new_offset, session_id)
    intent.unlink()


def capture_to_buffer(project_dir: Path, session_id: str, transcript_path: str | Path) -> int:
    """Append the new turns (since the shared cursor) to this session's raw buffer.

    No LLM. Returns the number of new turns captured (0 if nothing new).
    """
    if not valid_session_id(session_id):
        return 0
    project_dir = validate_layout(project_dir, create_state=True)
    state_dir = managed_dir(project_dir, ".cmc")
    transcript = Path(transcript_path)
    if transcript.is_symlink() or not transcript.is_file():
        raise ValueError("transcript must be a regular non-symlink file")
    capture_state = state_dir / "claude-capture-state.json"
    tp = str(transcript_path)

    with project_lock(project_dir):
        if (state_dir / "purge-paused").exists():
            return 0
        _recover_capture(project_dir)
        offset = load_offset(capture_state, tp)
        turns, new_offset, n = read_new_turns(Path(transcript_path), offset)
        if n:
            pending = _pending_dir(project_dir)
            pending.mkdir(parents=True, exist_ok=True)
            buf = pending / f"{session_id}.md"
            payload = turns + "\n"
            intent = _capture_intent(project_dir)
            atomic_write_text(intent, json.dumps({
                "buffer": str(buf.relative_to(project_dir)), "payload": payload,
                "old_size": buf.stat().st_size if buf.exists() else 0,
                "transcript": tp, "new_offset": new_offset, "session_id": session_id,
            }))
            _recover_capture(project_dir)
        else:
            save_offset(capture_state, tp, new_offset, session_id)
    return n


def _spawn_flush(context_file: Path, flush_id: str, project_dir: Path):
    cmd = [
        "uv", "run", "--directory", str(TOOL_ROOT),
        "python", str(FLUSH_SCRIPT),
        str(context_file), flush_id, str(project_dir),
    ]
    env = os.environ.copy()
    # Marker inherited by detached memory jobs.
    env["CLAUDE_INVOKED_BY"] = "memory_flush"
    env["CMC_PROJECT_DIR"] = str(project_dir)
    # T3 Code SIGKILLs every process carrying this marker when a Claude chat closes,
    # even after the double fork below. The flush must outlive the chat.
    env.pop("T3CODE_CLAUDE_CLI", None)

    if sys.platform == "win32":
        return subprocess.Popen(
            cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS)
    return SimpleNamespace(pid=_spawn_orphan(cmd, env))


def _spawn_orphan(cmd: list[str], env: dict) -> int | None:
    """Start cmd as a grandchild re-parented to launchd/init (double fork).

    A plain start_new_session child is still a descendant of the hook. Claude Code
    cancels a slow SessionEnd hook and kills its whole process tree, so the flush
    died mid-call and the chat's last turns stayed out of daily/ until the next
    chat. After the double fork the flush is no longer in that tree."""
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            os.setsid()
            proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.write(write_fd, str(proc.pid).encode())
        finally:
            os._exit(0)
    os.close(write_fd)
    os.waitpid(pid, 0)
    with os.fdopen(read_fd, "rb") as pipe:
        data = pipe.read()
    if not data:
        raise OSError("flush spawn failed")
    return int(data)


def claim_flush(context_file: Path, flush_id: str, project_dir: Path, now: bool = False) -> bool:
    """Called under pending.lock; retain failures, stop after three attempts.

    now=True (a new chat is waiting) skips the retry delay of a dead worker."""
    project_dir = validate_layout(project_dir, create_state=True)
    state_dir = managed_dir(project_dir, ".cmc")
    try:
        context_file = contained_file(context_file, state_dir).resolve()
    except ValueError:
        return False
    allowed = context_file.parent == state_dir / "pending" or (
        context_file.parent == state_dir and context_file.name.startswith("codex-flush-")
    )
    if not allowed or (state_dir / "purge-paused").exists():
        return False
    receipt = context_file.with_suffix(".retry.json")
    if receipt.is_symlink():
        return False
    try:
        state = json.loads(receipt.read_text())
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError):
        return False
    if not isinstance(state, dict):
        return False
    attempts = state.get("attempts", 0)
    retry_after = state.get("retry_after", 0)
    limit_deferred = bool(state.get("limit_deferred"))
    if not isinstance(attempts, int) or not 0 <= attempts < 3 or not isinstance(retry_after, (int, float)):
        return False
    if time() < retry_after:
        if not now:
            return False
        if limit_deferred:
            try:
                from model_client import any_engine_ready
                if not any_engine_ready():
                    return False
            except Exception:
                return False
    pid = state.get("pid")
    if isinstance(pid, int) and pid > 0 and sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            pass
        except PermissionError:
            return False
    stable_flush_id = state.get("flush_id") or flush_id
    if not valid_session_id(stable_flush_id):
        return False
    state = {"attempts": attempts + 1, "retry_after": time() + 600 * 2 ** attempts,
             "flush_id": stable_flush_id}
    atomic_write_text(receipt, json.dumps(state))
    try:
        proc = _spawn_flush(context_file, stable_flush_id, project_dir)
    except OSError:
        return False
    if isinstance(getattr(proc, "pid", None), int):
        state["pid"] = proc.pid
        atomic_write_text(receipt, json.dumps(state))
    return True


def defer_limit_retry(context_file: Path, project_dir: Path, retry_after: float | None = None) -> None:
    """Rate-limit failures should wait for reset instead of burning fatal retry attempts."""
    project_dir = validate_layout(project_dir, create_state=True)
    state_dir = managed_dir(project_dir, ".cmc")
    try:
        context_file = contained_file(context_file, state_dir).resolve()
    except ValueError:
        return
    receipt = context_file.with_suffix(".retry.json")
    if receipt.is_symlink():
        return
    with project_lock(project_dir):
        if not context_file.exists():
            return
        try:
            state = json.loads(receipt.read_text())
            if not isinstance(state, dict):
                state = {}
        except (OSError, ValueError):
            state = {}
        attempts = state.get("attempts", 1)
        if not isinstance(attempts, int):
            attempts = 1
        now_ts = time()
        wait_until = retry_after if isinstance(retry_after, (int, float)) and retry_after > now_ts else now_ts + 1800
        new_state = {
            "attempts": max(0, attempts - 1),
            "retry_after": wait_until,
            "limit_deferred": True,
            "flush_id": state.get("flush_id") or context_file.name.split(".")[0],
        }
        atomic_write_text(receipt, json.dumps(new_state))


def flush_session(project_dir: Path, session_id: str) -> bool:
    """Hand THIS session's pending buffer to flush.py (batched Grok summary).

    Renames the buffer to a .flushing.md sentinel first, so a crash mid-flush
    leaves the data for SessionStart recovery; flush.py unlinks it on success.
    """
    if not valid_session_id(session_id):
        return False
    with project_lock(project_dir):
        _recover_capture(project_dir)
        buf = _pending_dir(project_dir) / f"{session_id}.md"
        if not buf.exists() or buf.stat().st_size == 0:
            return False
        flushing = buf.with_name(f"{session_id}.{_ts()}.flushing.md")
        buf.rename(flushing)
        return claim_flush(flushing, session_id, project_dir)


def recover_orphans(project_dir: Path, min_age_seconds: int = 600) -> int:
    """Flush buffers left by sessions that ended without SessionEnd.

    Skips fresh buffers, claimed workers, and exhausted retries. Failed buffers
    remain available for inspection after three attempts.
    """
    with project_lock(project_dir):
        _recover_capture(project_dir)
        return _recover_orphans(project_dir, min_age_seconds)


def _recover_orphans(project_dir: Path, min_age_seconds: int, now: bool = False) -> int:
    pending = _pending_dir(project_dir)
    if not pending.exists():
        return 0
    spawned = 0
    for buf in list(pending.glob("*.md")):
        is_flushing = buf.name.endswith(".flushing.md")
        try:
            if buf.stat().st_size == 0:
                continue
            age = time() - buf.stat().st_mtime
        except OSError:
            continue
        if not is_flushing and age < min_age_seconds:
            continue  # likely an active session's buffer — leave it
        sid = buf.name.split(".")[0]
        target = buf if is_flushing else buf.with_name(f"{sid}.{_ts()}.flushing.md")
        try:
            if target != buf:
                buf.rename(target)
        except OSError:
            continue
        spawned += claim_flush(target, sid, project_dir, now=now)
    return spawned


def flush_all_now(project_dir: Path) -> int:
    """New chat start: hand EVERY waiting buffer of the project to flush.py,
    however fresh, so the new chat reads a complete daily log."""
    with project_lock(project_dir):
        _recover_capture(project_dir)
        return _recover_orphans(project_dir, 0, now=True)


def flushes_running(project_dir: Path) -> list[Path]:
    """Context files whose flush.py worker is still alive."""
    state = managed_dir(validate_layout(project_dir, create_state=True), ".cmc")
    files = list((state / "pending").glob("*.flushing.md")) + list(state.glob("codex-flush-*.md"))
    running = []
    for ctx in files:
        try:
            pid = json.loads(ctx.with_suffix(".retry.json").read_text()).get("pid")
        except (OSError, ValueError, AttributeError):
            continue
        if not isinstance(pid, int) or pid <= 0:
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass
        running.append(ctx)
    return running


def stalled_flushes(project_dir: Path) -> tuple[list[Path], list[Path]]:
    """Pending context files with no live worker: (waiting_for_limit, failed)."""
    state = managed_dir(validate_layout(project_dir, create_state=True), ".cmc")
    live = set(flushes_running(project_dir))
    files = list((state / "pending").glob("*.flushing.md")) + list(state.glob("codex-flush-*.md"))
    limit_waiting: list[Path] = []
    failed: list[Path] = []
    for ctx in files:
        if ctx in live:
            continue
        try:
            meta = json.loads(ctx.with_suffix(".retry.json").read_text())
        except (OSError, ValueError):
            meta = {}
        if isinstance(meta, dict) and meta.get("limit_deferred"):
            limit_waiting.append(ctx)
        else:
            failed.append(ctx)
    return limit_waiting, failed
