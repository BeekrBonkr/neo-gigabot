"""{math:...} in an automation's text: a sum worked out when it runs, never with eval."""

from __future__ import annotations

import pytest

from utils.automations import graph, variables
from utils.automations.variables import MathError, calculate, format_number, render

VALUES = {"server.members": "1,204", "member.name": "Sam", "var.score": "7", "local.n": "2.5"}


@pytest.mark.parametrize("expression, answer", [
    ("server.members - 4", "1200"), ("1 + 2 * 3", "7"), ("(1 + 2) * 3", "9"), ("-2^2", "-4"), ("2^3^2", "512"), ("2^-1", "0.5"),
    ("10 / 0", "0"), ("7 % 3", "1"), ("round(7 / 3, 2)", "2.33"), ("max(1, var.score, 3)", "7"), ("min(local.n, 9)", "2.5"),
    ("var.missing + 1", "1"), ("member.var.points * 2", "0"), ("floor(2.7) + ceil(0.2) + abs(-3) + sqrt(16)", "10"), ("1/3", "0.333333"),
])
def test_sums(expression, answer):
    assert format_number(calculate(expression, VALUES)) == answer


@pytest.mark.parametrize("expression, why", [
    ("member.name + 1", "isn't a number"), ("nobody + 1", "isn't a variable"), ("1 +", "too early"), ("(1", "isn't closed"),
    ("__import__(1)", "There is no"), ("2 ^ 1000", "at most 100"), ("10^20", "too big"), ("1; 2", "can't be used"), ("round", "needs brackets"),
    ("min(1)", "takes 2 to 10"), ("", "Write a sum"), ("-" * 40 + "1", "inside each other"), ("1 2", "wrong place"),
])
def test_bad_sums_say_why(expression, why):
    with pytest.raises(MathError, match=why):
        calculate(expression, VALUES)


def test_render_fills_in_sums_and_leaves_broken_ones_as_written():
    assert render("We have {math:server.members + 1} now; {math:1 +} stays", VALUES) == "We have 1205 now; {math:1 +} stays"
    assert render("{math:member.name}", VALUES) == "{math:member.name}"


def test_saving_flags_a_sum_that_can_never_work_but_not_unknown_names():
    def check(text):
        rule = {"v": 2, "trigger": {"type": "message_sent", "options": {}},
                "nodes": [{"id": "s", "type": "send_message", "options": {"content": text}}],
                "links": [{"from": "trigger", "port": "next", "to": "s", "toPort": "in"}]}
        return [p for p in graph.check(rule)[1] if p["node"] == "s"]
    assert check("Members: {math:server.members * 2}") == []
    assert check("{math:anything.at_all + 1}") == []  # which variables exist depends on the run
    found = check("Oops {math:(1 + 2}")
    assert len(found) == 1 and found[0]["field"] == "content" and "isn't closed" in found[0]["message"]


def test_math_is_a_helper():
    assert "math" in variables.HELPERS


# ---------- numbers past what a float holds (audit 4 F-167) ----------

BIG = "9" * 400  # a number literal too big for a float (it reads as infinity)


def test_saving_a_sum_with_a_huge_number_reports_it_instead_of_crashing():
    from test_audit3_engine import flow, g, send

    for text in (f"{{math:floor({BIG})}}", f"{{math:{BIG} % 2}}"):
        rule_ = g([send("s", text)], [flow("trigger", "s")])
        _cleaned, problems = graph.check(rule_)  # must not raise
        assert any(p["node"] == "s" for p in problems)


def test_a_sum_that_overflows_at_run_time_stays_as_written():
    assert render("{math:floor(var.x / 0.1)}", {"var.x": "1e308"}) == "{math:floor(var.x / 0.1)}"
    assert render("{math:var.x % 0.5 + floor(var.x * 0.1)}", {"var.x": "1e308"}) == "{math:var.x % 0.5 + floor(var.x * 0.1)}"
    assert variables.math_problems("{math:floor(x / 0.1)}") == []

