"""Loops between automations are refused (owner, 2026-12-06): Call automation, Run a tag and Broadcast
can't be used to make an automation set itself off again."""

from __future__ import annotations

from utils.automations import loops


def rule(trigger, options=None, *nodes):
    return {"v": 2, "trigger": {"type": trigger, "options": options or {}},
            "nodes": [{"id": f"n{i}", "type": t, "options": o} for i, (t, o) in enumerate(nodes)], "links": []}


def entry(id_, name, r):
    return {"id": id_, "name": name, "published": True, "builtin": "", "rule": r}


def test_an_automation_that_calls_itself():
    found = loops.problems([], 5, rule("message_sent", {}, ("run_automation", {"automation": "5"})))
    assert found and found[0]["node"] == "n0" and "calls itself" in found[0]["message"]


def test_a_tag_automation_that_runs_its_own_tag_or_every_tag():
    assert loops.problems([], None, rule("tag_used", {"tags": ["rules"]}, ("run_tag", {"tag": "rules"})))
    assert loops.problems([], None, rule("tag_used", {}, ("run_tag", {"tag": "faq"})))  # every tag includes faq
    assert not loops.problems([], None, rule("tag_used", {"tags": ["rules"]}, ("run_tag", {"tag": "faq"})))


def test_round_trips_through_other_automations():
    others = [entry(2, "Faq helper", rule("tag_used", {"tags": ["faq"]}, ("run_tag", {"tag": "rules"}))),
              entry(3, "Relay", rule("signal_received", {"signal": "ping"}, ("run_automation", {"automation": "7"})))]
    tag_loop = loops.problems(others, 7, rule("tag_used", {"tags": ["rules"]}, ("send_message", {}), ("run_tag", {"tag": "faq"})))
    assert tag_loop[0]["node"] == "n1" and "\"Faq helper\" runs /tag rules" in tag_loop[0]["message"]
    signal_loop = loops.problems(others, 7, rule("message_sent", {}, ("fire_signal", {"signal": "ping"})))
    assert signal_loop and "\"Relay\" calls this automation" in signal_loop[0]["message"]


def test_drafts_of_others_and_chains_that_end_are_fine():
    unpublished = {**entry(2, "Draft", rule("tag_used", {"tags": ["faq"]}, ("run_tag", {"tag": "rules"}))), "published": False}
    assert not loops.problems([unpublished], 7, rule("tag_used", {"tags": ["rules"]}, ("run_tag", {"tag": "faq"})))
    chain = [entry(2, "B", rule("signal_received", {"signal": "go"}, ("send_message", {})))]
    assert not loops.problems(chain, 7, rule("message_sent", {}, ("fire_signal", {"signal": "go"})))
