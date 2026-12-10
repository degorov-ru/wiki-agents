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
        assert "## Ждёт подтверждения\n- 2026-12-08 · новое\n\n## Открытые предложения\n\n## История" in changes[p]
    with pytest.raises(ValueError):
        c._guard_current_state({p: MOD.replace("### Не используем", "### Ждёт подтверждения\n- x\n\n### Не используем")
                                .replace("- банк", "- другой банк")}, {p: MOD})


def test_skeleton_adds_missing_sections_without_touching_current(monkeypatch):
    c = _compile(monkeypatch, True)
    ofis = MOD.replace("## История", "## Подробности\n- x\n\n## История")
    out = c.ensure_module_skeleton(ofis)
    heads = [l for l in out.splitlines() if l.startswith("## ")]
    assert heads == ["## Сейчас", "## Подробности", "## Ждёт подтверждения", "## Открытые предложения", "## История"]
    assert c._CURRENT_RE.search(out).group(0) == c._CURRENT_RE.search(ofis).group(0)
    assert c.ensure_module_skeleton(out) == out


def test_new_module_gets_skeleton(monkeypatch):
    c = _compile(monkeypatch, True)
    p = "wiki/concepts/modul-new.md"
    changes = {p: "---\ntitle: N\n---\n# N\n\n## Сейчас\n- a\n"}
    c._guard_current_state(changes, {})
    assert [l for l in changes[p].splitlines() if l.startswith("## ")] == [
        "## Сейчас", "## Ждёт подтверждения", "## Открытые предложения", "## История"]


def test_rule_says_append_only(monkeypatch):
    c = _compile(monkeypatch, True)
    assert "never create, move or rename sections" in c._module_rule()


def test_audit_error_drops_only_that_article(monkeypatch):
    c = _compile(monkeypatch, True)
    prop = {"result": "changes", "changes": [{"path": "wiki/concepts/a.md", "content": "A"},
                                             {"path": "wiki/concepts/b.md", "content": "B"}]}
    audit = {"errors": ["`wiki/concepts/a.md`: неверная дата"], "warnings": [], "preexisting": []}
    p, a = c._drop_rejected_articles(prop, audit)
    assert [x["path"] for x in p["changes"]] == ["wiki/concepts/b.md"]
    assert a["errors"] == [] and a["dropped"][0]["article"] == "wiki/concepts/a.md"
    audit2 = {"errors": ["что-то не так в целом"], "warnings": [], "preexisting": []}
    p2, a2 = c._drop_rejected_articles(prop, audit2)
    assert a2["errors"] and len(p2["changes"]) == 2
