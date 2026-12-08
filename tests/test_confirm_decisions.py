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
