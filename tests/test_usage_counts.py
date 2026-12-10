from types import SimpleNamespace

from utils import usage_counts
from utils.automations import hooks
from utils.db import connect


def _rows(storage):
    with connect(storage) as connection:
        return {(r["guild_id"], r["module"], r["event"]): r["n"] for r in connection.execute("SELECT * FROM usage_counts")}


def test_counts_build_up_in_memory_and_are_written_together(storage):
    usage_counts.flush(storage)
    usage_counts.bump(storage, 7, "welcome", "acted")
    usage_counts.bump(storage, 7, "welcome", "acted")
    usage_counts.bump(storage, 8, "starboard", "acted")
    usage_counts.bump(storage, None, "welcome", "acted")      # no server: not counted
    assert usage_counts.flush(storage) == 2
    assert _rows(storage) == {(7, "welcome", "acted"): 2, (8, "starboard", "acted"): 1}
    usage_counts.bump(storage, 7, "welcome", "acted")
    usage_counts.flush(storage)
    assert _rows(storage)[(7, "welcome", "acted")] == 3


def test_a_module_acting_is_counted_through_its_after_spot(storage, monkeypatch):
    usage_counts.flush(storage)
    monkeypatch.setattr(hooks, "_send", lambda *a, **k: None)
    bot = SimpleNamespace(storage_path=storage)
    hooks.after(bot, SimpleNamespace(id=9), "automod")
    hooks.after(bot, SimpleNamespace(id=9), "music", "skipped")
    hooks.form_submitted(bot, SimpleNamespace(id=9, get_member=lambda uid: None), {"kind": "appeal", "options": {"anonymous": True}}, 1)
    usage_counts.flush(storage)
    assert _rows(storage) == {(9, "automod", "acted"): 1, (9, "music", "skipped"): 1, (9, "forms", "submitted_appeal"): 1}
