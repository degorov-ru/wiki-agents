import importlib
import pytest


def _compile(monkeypatch, on):
    import compile as c
    monkeypatch.setattr(c, "CONFIRM_DECISIONS", on)
    return c


BASE = "---\ntitle: M\n---\n# M\n\n## Сейчас\n- старое решение\n\n## История\n- 1\n"


def test_guard_blocks_current_section(monkeypatch):
    c = _compile(monkeypatch, True)
    p = "wiki/concepts/modul-dengi.md"
    with pytest.raises(ValueError):
        c._guard_current_state({p: BASE.replace("старое", "новое")}, {p: BASE})


def test_guard_allows_other_sections(monkeypatch):
    c = _compile(monkeypatch, True)
    p = "wiki/concepts/modul-dengi.md"
    new = BASE + "\n## Ждёт подтверждения\n- 2026-12-08 · новое\n"
    c._guard_current_state({p: new}, {p: BASE})
    c._guard_current_state({"wiki/concepts/other.md": BASE.replace("старое", "x")},
                           {"wiki/concepts/other.md": BASE})


def test_guard_off_by_default(monkeypatch):
    c = _compile(monkeypatch, False)
    p = "wiki/concepts/modul-dengi.md"
    c._guard_current_state({p: BASE.replace("старое", "новое")}, {p: BASE})
    assert "rewrite its current-state" in c._module_rule()


MOD = ("---\ntitle: M\n---\n# M\n\n## Сейчас\n### Используем\n- банк\n\n### Не используем сейчас\n- CRM\n\n"
       "## История\n- 1\n")


def test_pending_inside_current_is_moved_out(monkeypatch):
    c = _compile(monkeypatch, True)
    p = "wiki/concepts/modul-dengi.md"
    for head in ("## Ждёт подтверждения", "### Ждёт подтверждения"):
        changes = {p: MOD.replace("### Не используем", f"{head}\n- 2026-12-08 · новое\n\n### Не используем")}
        c._guard_current_state(changes, {p: MOD})
        assert c._CURRENT_RE.search(changes[p]).group(0) == c._CURRENT_RE.search(MOD).group(0)
        assert "## Ждёт подтверждения\n- 2026-12-08 · новое\n\n## История" in changes[p]
    with pytest.raises(ValueError):
        c._guard_current_state({p: MOD.replace("### Не используем", "### Ждёт подтверждения\n- x\n\n### Не используем")
                                .replace("- банк", "- другой банк")}, {p: MOD})
