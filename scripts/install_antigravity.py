"""Enable project memory for Antigravity and existing T3 Code Antigravity profiles."""

import json
import shlex
import shutil
from pathlib import Path

from path_safety import atomic_write_text


def main() -> None:
    home = Path.home()
    source = Path(__file__).resolve().parents[1]
    runtime = home / ".agents/wiki-agents"
    python = runtime / ".venv/bin/python"
    uv = shutil.which("uv")
    if not python.is_file() or uv is None:
        raise SystemExit("Install wiki-agents and uv before enabling Antigravity memory.")

    hook = runtime / "hooks/antigravity-memory.py"
    command = f'PATH={shlex.quote(str(Path(uv).parent))}:"$PATH" {shlex.join([str(python), str(hook)])}'
    definition = {
        event: [{"type": "command", "command": f"{command} {event}", "timeout": 10}]
        for event in ("SessionStart", "Stop")
    }
    profiles = home / ".t3/userdata/providers/antigravity"
    configs = [home / ".gemini/config/hooks.json"]
    configs.extend(
        data_dir.parent / "config/hooks.json"
        for data_dir in sorted(profiles.glob("*/antigravity-acp")) if data_dir.is_dir()
    )
    updates = {}
    for path in configs:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(data, dict):
            raise ValueError(f"Expected an object in {path}")
        entry = data.get("wiki-agents", {})
        data["wiki-agents"] = {**entry, **definition}
        updates[path] = json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    for target in (runtime / "scripts/transcript.py", hook):
        atomic_write_text(target, (source / target.relative_to(runtime)).read_text(encoding="utf-8"))
    for path, content in updates.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, content)
        print(path)


if __name__ == "__main__":
    main()
