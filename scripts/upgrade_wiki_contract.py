"""Apply the current wiki-memory contract to initialized projects."""

from __future__ import annotations

import argparse
from pathlib import Path

from init_project import CONTRADICTIONS_TEMPLATE


START = "<!-- memory-contract:start -->"
END = "<!-- memory-contract:end -->"
BLOCK = f"""{START}
## Wiki memory contract

- Treat `daily/` and `sources/` as append-only evidence; never rewrite them during compilation.
- Keep current verified state in wiki articles. Keep chronology in source files and `wiki/log.md`.
- Every material claim must be traceable to an existing `daily/` or `sources/` path.
- Never silently overwrite conflicting claims. Preserve both sourced versions in
  `wiki/contradictions.md` until evidence resolves them.
- Compile only changed sources and affected pages. Record created, updated, skipped,
  and conflicting items in `wiki/log.md`.
- Run wiki lint for missing provenance, missing sources, broken links, stale pages,
  orphans, and contradictions.
{END}
"""


def upgrade(project: Path) -> list[str]:
    changed = []
    guide = project / "AGENT_GUIDE.md"
    if not guide.exists():
        guide = project / "AGENTS.md"
    if not guide.exists():
        raise FileNotFoundError(f"No agent guide in {project}")

    content = guide.read_text(encoding="utf-8")
    if START in content and END in content:
        before, rest = content.split(START, 1)
        _, after = rest.split(END, 1)
        updated = before.rstrip() + "\n\n" + BLOCK + after.lstrip("\n")
    else:
        updated = content.rstrip() + "\n\n" + BLOCK
    if updated != content:
        guide.write_text(updated, encoding="utf-8")
        changed.append(guide.name)

    contradictions = project / "wiki" / "contradictions.md"
    if not contradictions.exists():
        contradictions.write_text(CONTRADICTIONS_TEMPLATE, encoding="utf-8")
        changed.append("wiki/contradictions.md")
    return changed


def initialized_projects(roots: list[Path]) -> list[Path]:
    return sorted(
        config.parent
        for root in roots
        if root.is_dir()
        for config in root.glob("*/.cmc-config.json")
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("roots", nargs="+", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    projects = initialized_projects(args.roots)
    for project in projects:
        if args.dry_run:
            print(project)
            continue
        changed = upgrade(project)
        print(f"{project}: {', '.join(changed) if changed else 'unchanged'}")
    print(f"Projects: {len(projects)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
