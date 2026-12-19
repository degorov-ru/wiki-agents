"""
SessionStart hook - inject the current project's access registry and wiki index.

What it does:

  1. Determines the project directory ($CLAUDE_PROJECT_DIR or cwd).
  2. If the project has a legacy ai-memory/ folder but no wiki/, migrates
     it to wiki/ before reading.
  3. If wiki/ is missing, initializes the project memory scaffold.
  4. Reads ACCESS.md when present, then wiki/index.md and the most recent daily
     log, budgets them against MAX_TOTAL_CHARS, and outputs additionalContext.

The hook itself does NO API calls and finishes in well under a second.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# Recursion guard: skip when running inside an Agent SDK session spawned by
# flush.py / compile.py — otherwise inner sessions re-trigger compilation.
if os.environ.get("CLAUDE_INVOKED_BY"):
    sys.exit(0)

_TOOL_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_TOOL_ROOT / "scripts"))
from path_safety import memory_project
if (_TOOL_ROOT / ".disabled-by-codex").exists() or os.environ.get("CMC_DISABLED") == "1":
    sys.exit(0)


def _safe_dir(path: Path, parent: Path) -> Path | None:
    if path.is_symlink() or not path.is_dir():
        return None
    resolved = path.resolve()
    return resolved if resolved.is_relative_to(parent.resolve()) else None


def _safe_file(path: Path, root: Path) -> Path | None:
    safe_root = _safe_dir(root, root.parent)
    if safe_root is None or path.is_symlink() or not path.is_file():
        return None
    resolved = path.resolve()
    return resolved if resolved.is_relative_to(safe_root) else None


def _config_int(name: str, default: int) -> int:
    val = os.environ.get(f"CMC_{name}")
    if val:
        try:
            return int(val)
        except ValueError:
            pass
    return default


def _load_project_config(project_dir: Path) -> dict:
    cfg_path = project_dir / ".cmc-config.json"
    if _safe_file(cfg_path, project_dir) is None:
        return {}
    try:
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _budget(project_dir: Path) -> tuple[int, int, int]:
    cfg = _load_project_config(project_dir)
    max_index = int(cfg.get("max_index_chars", _config_int("MAX_INDEX_CHARS", 4_000)))
    max_log_lines = int(cfg.get("max_log_lines", _config_int("MAX_LOG_LINES", 30)))
    max_total = int(cfg.get("max_total_chars", _config_int("MAX_TOTAL_CHARS", 9_000)))
    return max_index, max_log_lines, max_total


def _read_recent_daily(daily_dir: Path, max_lines: int) -> str:
    if _safe_dir(daily_dir, daily_dir.parent) is None:
        return "(no recent daily log)"
    logs = [path for path in sorted(daily_dir.glob("*.md"))
            if _safe_file(path, daily_dir) is not None]
    if logs:
        text = logs[-1].read_text(encoding="utf-8")
        if "<!-- chat:" in text:
            return _day_index(text, f"daily/{logs[-1].name}")
        lines = text.splitlines()
        tail = lines[-max_lines:] if len(lines) > max_lines else lines
        return "\n".join(tail)
    return "(no recent daily log)"


DAY_INDEX_MAX_CHARS = 5_000
DIMA_LINES_PER_CHAT = 3


def _day_index(text: str, rel: str) -> str:
    """Table of contents of the day's per-chat digests.

    Each chat: title, what it is about, Dima's latest lines. Details and reasons
    stay in the chat's section; the agent opens it only when its task touches it.
    """
    import re

    chats = []
    for m in re.finditer(r"<!-- chat:([^ ]+) -->\n(.*?)<!-- /chat:\1 -->", text, re.S):
        body = m.group(2)
        title = next((l[len("## Чат: "):] for l in body.splitlines() if l.startswith("## Чат: ")), m.group(1))
        about = next((l.split(": ", 1)[1] for l in body.splitlines()
                      if l.startswith(("- О чём: ", "- Ранее: "))), "")
        dima = [l for l in body.splitlines() if re.match(r"- \d\d:\d\d Дима: ", l)]
        chats.append([title, about[:200], [l[:220] for l in dima[-DIMA_LINES_PER_CHAT:]]])

    def render() -> str:
        out = [f"Сегодняшние чаты ({len(chats)}). Подробности, причины и решения: раздел чата в `{rel}`. "
               "Открой его, только если твоя задача касается этой темы."]
        for title, about, dima in chats:
            out.append(f"\n### {title}" + (f"\n{about}" if about else ""))
            out.extend(dima)
        return "\n".join(out)

    rendered = render()
    for chat in chats:  # oldest chats lose Dima lines first
        if len(rendered) <= DAY_INDEX_MAX_CHARS:
            break
        chat[2] = []
        rendered = render()
    return rendered[:DAY_INDEX_MAX_CHARS]


def _maybe_trigger_compilation(project_dir: Path) -> None:
    """Wake-on-resume: spawn the compile trigger as a detached background job.

    The SessionStart hook must return quickly (it blocks chat start), so we
    just fire-and-forget. maybe_compile.py decides for itself whether the
    hour threshold and pending-work checks are satisfied.
    """
    tool_root = Path(__file__).resolve().parent.parent
    script = tool_root / "scripts" / "maybe_compile.py"
    if not script.exists():
        return

    cmd = [
        "uv", "run",
        "--directory", str(tool_root),
        "python", str(script),
    ]

    env = os.environ.copy()
    env["CMC_PROJECT_DIR"] = str(project_dir)

    kwargs: dict = {"env": env, "cwd": str(tool_root)}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except Exception:
        pass


def _maybe_recover_pending(project_dir: Path, new_chat: bool = False) -> bool:
    """Flush raw-capture buffers waiting in .cmc/pending/. Detached flush.py
    jobs (CLAUDE_INVOKED_BY set), so this returns immediately and cannot recurse.

    A new chat flushes every buffer, however fresh: chats in T3 and similar apps
    never send SessionEnd, so their last turns would otherwise wait there and the
    new chat would read a stale daily log. Returns True when flushes are running
    and the agent must wait for them (see wait_memory.py)."""
    try:
        scripts = Path(__file__).resolve().parent.parent / "scripts"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        from pending import flush_all_now, flushes_running, recover_orphans

        if not new_chat:
            recover_orphans(project_dir)
            return False
        flush_all_now(project_dir)
        return bool(flushes_running(project_dir))
    except Exception:
        return False


def _wait_note(project_dir: Path) -> str:
    import shlex

    script = Path(__file__).resolve().parent.parent / "scripts" / "wait_memory.py"
    cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {shlex.quote(str(project_dir))}"
    return (
        "## ВНИМАНИЕ: память проекта ещё записывается\n\n"
        "Прошлые чаты этого проекта прямо сейчас дописываются в daily. "
        "Оглавление «Recent Daily Log» ниже может быть устаревшим, по нему не отвечай.\n\n"
        "Первым делом, до любых других действий:\n"
        "1. Напиши Диме одной строкой: «Проверяю память проекта, подожди немного».\n"
        f"2. Выполни команду (ждёт до 2 минут): `{cmd}`\n"
        "3. Дальше работай по её выводу: там свежее оглавление сегодняшних чатов."
    )


def _maybe_migrate_ai_memory(project_dir: Path) -> str | None:
    """If ai-memory/ exists and wiki/ doesn't, run the migration script."""
    ai_memory = project_dir / "ai-memory"
    wiki = project_dir / "wiki"
    if ai_memory.is_symlink() or wiki.is_symlink():
        return "(migration refused: managed path is a symlink)"
    if not ai_memory.is_dir() or wiki.exists():
        return None

    tool_root = Path(__file__).resolve().parent.parent
    migrate_script = tool_root / "scripts" / "migrate_ai_memory.py"
    if not migrate_script.exists():
        return None

    try:
        result = subprocess.run(
            ["uv", "run", "--directory", str(tool_root), "python", str(migrate_script), str(project_dir)],
            capture_output=True, text=True, timeout=20,
        )
        if result.returncode == 0:
            return "(legacy ai-memory/ was just migrated to wiki/)"
        return f"(ai-memory migration failed: {result.stderr.strip()[:200]})"
    except Exception as e:
        return f"(ai-memory migration error: {e})"


def _auto_init_roots() -> list[Path]:
    """Directories whose CHILDREN are allowed to get an auto-created wiki/.

    Configured via auto-init-roots.json in the tool root (a JSON array of
    paths) or the CMC_AUTO_INIT_ROOTS env var (colon-separated). Projects
    outside these roots can still opt in manually via scripts/init_project.py —
    an existing wiki/ is always honored regardless of this list.
    """
    env_val = os.environ.get("CMC_AUTO_INIT_ROOTS")
    if env_val:
        return [Path(p).expanduser().resolve() for p in env_val.split(":") if p.strip()]

    cfg_path = Path(__file__).resolve().parent.parent / "auto-init-roots.json"
    try:
        roots = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(roots, list):
            return [Path(p).expanduser().resolve() for p in roots]
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return []


def _allowed_to_auto_init(project_dir: Path) -> bool:
    for root in _auto_init_roots():
        if project_dir != root and root in project_dir.parents:
            return True
    return False


def _maybe_init_project(project_dir: Path) -> str | None:
    """Create the memory scaffold for projects that do not have wiki/ yet."""
    if (project_dir / "wiki").is_symlink():
        return "(memory refused: wiki is a symlink)"
    if (project_dir / "wiki").exists():
        return None

    # Avoid accidentally creating vaults in broad shell locations.
    if project_dir == project_dir.home() or project_dir == Path("/"):
        return "(wiki not initialized in home/root directory)"

    # Auto-init is restricted to children of the configured roots; everywhere
    # else memory stays opt-in (run scripts/init_project.py manually).
    if not _allowed_to_auto_init(project_dir):
        return None

    tool_root = Path(__file__).resolve().parent.parent
    init_script = tool_root / "scripts" / "init_project.py"
    if not init_script.exists():
        return "(wiki missing and init_project.py was not found)"

    try:
        result = subprocess.run(
            ["uv", "run", "--directory", str(tool_root), "python", str(init_script), str(project_dir)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode == 0:
            return "(project memory was initialized automatically)"
        return f"(project memory init failed: {result.stderr.strip()[:200]})"
    except Exception as e:
        return f"(project memory init error: {e})"


def _discover_project_dir(hook_input: dict | None = None) -> Path:
    val = os.environ.get("CLAUDE_PROJECT_DIR") or (hook_input or {}).get("cwd")
    if isinstance(val, str) and val:
        return Path(val).expanduser().resolve()
    return Path(os.getcwd()).resolve()


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "\n…(truncated)"


def build_context(project_dir: Path, new_chat: bool = False) -> str:
    project_dir = memory_project(project_dir)
    today = datetime.now(timezone.utc).astimezone()
    max_index, max_log_lines, max_total = _budget(project_dir)

    parts: list[str] = [
        f"## Project\n{project_dir}",
        f"## Today\n{today.strftime('%A, %B %d, %Y')}",
    ]

    if (project_dir / ".cmc" / "purge-paused").exists():
        parts.append("## Memory\n\n(paused: controlled purge is incomplete)")
        return "\n\n---\n\n".join(parts)

    migration_note = _maybe_migrate_ai_memory(project_dir)
    if migration_note:
        parts.append(f"## Migration\n{migration_note}")

    init_note = _maybe_init_project(project_dir)
    if init_note:
        parts.append(f"## Memory Init\n{init_note}")

    wiki_dir = project_dir / "wiki"
    daily_dir = project_dir / "daily"
    index_file = wiki_dir / "index.md"
    access_file = project_dir / "ACCESS.md"

    if _safe_file(access_file, project_dir) is not None:
        access = access_file.read_text(encoding="utf-8")
        parts.append(f"## Access Registry\n\n{_truncate(access, 4_000)}")

    try:
        from kontora_client import kontora_session_context
        k_ctx = kontora_session_context(project_dir)
        if k_ctx:
            parts.append(k_ctx)
    except Exception:
        pass

    safe_wiki = _safe_dir(wiki_dir, project_dir)
    if safe_wiki is None:
        parts.append(
            "## Wiki\n\n(no wiki: memory is opt-in for this directory — "
            "run scripts/init_project.py from claude-memory-compiler to enable)"
        )
    else:
        if _safe_file(index_file, wiki_dir) is not None:
            idx = index_file.read_text(encoding="utf-8")
            parts.append(f"## Wiki Index\n\n{_truncate(idx, max_index)}")
        else:
            parts.append("## Wiki Index\n\n(empty - no articles compiled yet)")

        recent = _read_recent_daily(daily_dir, max_log_lines)
        parts.append(f"## Recent Daily Log\n\n{recent}")

        # Flush raw-capture buffers left without SessionEnd. Detached, does not
        # block startup; on a new chat the agent waits for them (wait note).
        if _maybe_recover_pending(project_dir, new_chat):
            parts.insert(2, _wait_note(project_dir))

        # Wake-on-resume: fire-and-forget compile if past the configured
        # hour and any daily log is pending. Detached, does not block startup.
        _maybe_trigger_compilation(project_dir)

    context = "\n\n---\n\n".join(parts)
    return _truncate(context, max_total)


COMPACT_DIGEST_MAX_CHARS = 6_000
COMPACT_DIMA_MESSAGES = 15
COMPACT_DIMA_MSG_CHARS = 1_200
COMPACT_AGENT_REPLIES = 3
COMPACT_AGENT_MSG_CHARS = 1_500
COMPACT_TRANSCRIPT_MAX_CHARS = 12_000


def _own_chat_digest(project_dir: Path, session_id: str) -> str:
    """This chat's own section from the newest daily log that has it."""
    import re

    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", session_id or ""):
        return ""
    daily_dir = project_dir / "daily"
    if _safe_dir(daily_dir, daily_dir.parent) is None:
        return ""
    start, end = f"<!-- chat:{session_id} -->", f"<!-- /chat:{session_id} -->"
    for path in sorted(daily_dir.glob("*.md"), reverse=True)[:7]:
        if _safe_file(path, daily_dir) is None:
            continue
        text = path.read_text(encoding="utf-8")
        i = text.find(start)
        if i < 0:
            continue
        j = text.find(end, i)
        body = text[i + len(start): j if j > 0 else None].strip()
        if len(body) > COMPACT_DIGEST_MAX_CHARS:  # keep the newest lines
            body = "…\n" + body[-COMPACT_DIGEST_MAX_CHARS:]
        return f"(из `daily/{path.name}`)\n\n{body}"
    return ""


def _message_text(entry: dict) -> str:
    msg = entry.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    blocks = [b for b in content if isinstance(b, dict)]
    if any(b.get("type") == "tool_result" for b in blocks):
        return ""
    return "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()


def _recent_turns(transcript_path: str) -> str:
    """Dima's latest messages verbatim and the agent's latest replies.

    Read straight from the transcript: the digest in daily/ can lag behind by
    minutes, the user's own words never do.
    """
    path = Path(transcript_path or "")
    if not transcript_path or path.is_symlink() or not path.is_file():
        return ""
    dima: list[str] = []
    agent: list[str] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(entry, dict) or entry.get("isMeta") or entry.get("isCompactSummary"):
                    continue
                kind = entry.get("type")
                if kind not in ("user", "assistant"):
                    continue
                text = _message_text(entry)
                if not text or (kind == "user" and text.startswith("<")):
                    continue
                stamp = str(entry.get("timestamp") or "")
                try:
                    when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime("%d.%m %H:%M")
                except ValueError:
                    when = ""
                if kind == "user":
                    dima.append(f"- {when} Дима: {text[:COMPACT_DIMA_MSG_CHARS]}")
                else:
                    agent.append(f"- {when} Агент: {text[:COMPACT_AGENT_MSG_CHARS]}")
    except OSError:
        return ""
    parts = []
    if dima:
        parts.append("Последние сообщения Димы дословно:\n" + "\n".join(dima[-COMPACT_DIMA_MESSAGES:]))
    if agent:
        parts.append("Последние ответы агента:\n" + "\n".join(agent[-COMPACT_AGENT_REPLIES:]))
    text = "\n\n".join(parts)
    if len(text) > COMPACT_TRANSCRIPT_MAX_CHARS:
        text = "…\n" + text[-COMPACT_TRANSCRIPT_MAX_CHARS:]
    return text


def build_compact_context(project_dir: Path, hook_input: dict) -> str:
    """Extra context after auto-compaction: this chat's own memory.

    The compaction summary is lossy. Without this block the agent sees only the
    day's table of contents and does not know which chat in it is its own.
    """
    project_dir = memory_project(project_dir)
    if _safe_dir(project_dir / "wiki", project_dir) is None:
        return ""
    if (project_dir / ".cmc" / "purge-paused").exists():
        return ""
    digest = _own_chat_digest(project_dir, str(hook_input.get("session_id") or ""))
    turns = _recent_turns(str(hook_input.get("transcript_path") or ""))
    if not digest and not turns:
        return ""
    out = [
        "## Этот чат после сжатия контекста\n\n"
        "Контекст только что сжат: выше лишь краткая сводка, детали потеряны. "
        "Ниже память именно этого чата. Перед ответом сверься с ней. "
        "Если ответ опирается на конкретный документ, файл или переписку, открой именно его, "
        "а не пересказывай по сводке. Остальное заново не перечитывай."
    ]
    if digest:
        out.append(f"### Пересказ этого чата в daily\n\n{digest}")
    if turns:
        out.append(f"### Из переписки этого чата\n\n{turns}")
    return "\n\n".join(out)


def _read_hook_input() -> dict:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        data = json.loads(sys.stdin.read() or "{}")
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError, OSError):
        return {}


def main() -> None:
    hook_input = _read_hook_input()
    project_dir = _discover_project_dir(hook_input)
    # Only a really new chat waits for other chats' digests. T3 ends the session
    # after every reply and resumes it on the next message ("resume"); treating
    # that as a new chat made each message wait for its own digest.
    context = build_context(project_dir, new_chat=hook_input.get("source") not in ("compact", "resume"))
    if hook_input.get("source") == "resume":
        # The resumed chat already holds the memory block from its start;
        # build_context above still ran its background housekeeping.
        context = "\n\n---\n\n".join(context.split("\n\n---\n\n")[:2]) + (
            "\n\n(Продолжение чата: блок памяти уже загружен в начале. "
            "Свежее оглавление сегодняшних чатов: daily/ за сегодня.)"
        )
    if hook_input.get("source") == "compact":
        try:
            extra = build_compact_context(project_dir, hook_input)
        except Exception:
            extra = ""
        if extra:
            context = f"{extra}\n\n---\n\n{context}"

    output = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }
    print(json.dumps(output))


if __name__ == "__main__":
    main()
