"""Bridge Antigravity App, IDE, CLI and T3 Code's Antigravity provider to project memory."""

import json
import logging
import os
import runpy
import sys
from pathlib import Path
from uuid import UUID

TOOL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_ROOT / "scripts"))

from path_safety import contained_file, managed_dir, memory_project
from pending import capture_to_buffer, flush_session


def handle(event: str, payload: dict) -> dict:
    workspaces = payload.get("workspacePaths")
    if not isinstance(workspaces, list) or not workspaces:
        return {}
    paths = [Path(value) for value in workspaces if isinstance(value, str)]
    if len(paths) != len(workspaces) or any(not path.is_absolute() for path in paths):
        return {}
    projects = {memory_project(path) for path in paths}
    if len(projects) != 1:
        return {}
    project = projects.pop()
    if not all(managed_dir(project, name).is_dir() for name in ("wiki", "daily")):
        return {}

    if event == "SessionStart":
        context = runpy.run_path(str(TOOL_ROOT / "hooks" / "session-start.py"))["build_context"](project, new_chat=True)
        return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}

    if payload.get("fullyIdle") is False or (project / ".cmc" / "purge-paused").exists():
        return {}
    raw_id = payload.get("conversationId")
    transcript_path = payload.get("transcriptPath")
    if not isinstance(raw_id, str) or not isinstance(transcript_path, str) or not transcript_path:
        return {}
    conversation_id = str(UUID(raw_id))
    home = Path.home()
    roots = [home / ".gemini" / app for app in ("antigravity", "antigravity-cli", "antigravity-ide")]
    roots.extend((home / ".t3/userdata/providers/antigravity").glob("*/antigravity-acp"))
    path = Path(transcript_path).expanduser()
    for root in roots:
        logs = root / "brain" / conversation_id / ".system_generated/logs"
        if path.parent == logs and path.name in {"transcript.jsonl", "transcript_full.jsonl"}:
            transcript = contained_file(path, root)
            session = f"antigravity-{conversation_id}"
            capture_to_buffer(project, session, transcript)
            flush_session(project, session)
            break
    return {}


if __name__ == "__main__":
    output = {}
    if (not os.environ.get("CLAUDE_INVOKED_BY") and os.environ.get("CMC_DISABLED") != "1"
            and not (TOOL_ROOT / ".disabled-by-codex").exists()):
        try:
            payload = json.load(sys.stdin)
            if isinstance(payload, dict):
                output = handle(sys.argv[1], payload)
        except (ValueError, OSError, RuntimeError):
            logging.exception("Antigravity memory hook failed")
    print(json.dumps(output))
