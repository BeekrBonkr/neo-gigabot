"""B-02: the module's when node describes its events without a "Starts on:" prefix."""
from utils.automations import builtins, module_graph


def test_module_when_node_has_no_starts_on_prefix():
    for key in builtins.BUILTINS:
        for spec in (module_graph.node_types()[module_graph.event_type(key)], module_graph.triggers()[module_graph.event_type(key)]):
            assert not spec["help"].startswith("Starts on"), key
            assert spec["help"][:1].isupper() and spec["help"].endswith("."), key
