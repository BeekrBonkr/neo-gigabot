"""B-19: a rule keeps the key of the template it was started from, so the editor can reset to it."""
from utils.automations import graph, templates


def _rule():
    t = next(iter(templates.TEMPLATES.values())) if isinstance(templates.TEMPLATES, dict) else templates.TEMPLATES[0]
    rule = graph.to_v2(t["rule"]) if t["rule"].get("v") != graph.VERSION else t["rule"]
    return t, rule


def test_a_template_key_survives_cleaning_and_junk_is_dropped():
    t, rule = _rule()
    kept, _ = graph.check({**rule, "template": t["key"]})
    assert kept["template"] == t["key"]
    for junk in ("Bad Key", "x" * 60, 5, "", "../etc"):
        cleaned, _ = graph.check({**rule, "template": junk})
        assert "template" not in cleaned
