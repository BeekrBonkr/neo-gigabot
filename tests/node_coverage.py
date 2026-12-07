"""Which test shows what each node type does (owner, 2026-12-06).

test_node_catalog.py test_every_node_type_has_a_test checks that every type in
model.TRIGGERS ("events"), model.CONDITIONS, model.STEPS ("actions"), graph.OPERATORS
and builtins.BUILTINS ("modules") is listed here, and that each test named exists.

Adding a node type: write a test that shows its effect (a message sent, a role given,
the right answer), then add a line here. A type that truly can't be faked goes in
UNTESTABLE with the reason, never skipped silently."""

from __future__ import annotations

CAT = "test_node_catalog.py"
EV = "test_node_events.py"


def _cases(test, keys):
    return {key: f"{CAT}::{test}[{key}]" for key in keys}


COVERED: dict[str, dict[str, str | list[str]]] = {"events": {}, "conditions": {}, "actions": {}, "operators": {}, "modules": {}}

COVERED["actions"].update(_cases("test_action_effect", (
    "send_message", "reply", "dm_member", "react", "delete_message", "pin_message", "unpin_message", "edit_message", "remove_reactions",
    "create_thread", "publish_message", "add_role", "remove_role", "set_nickname", "lock", "unlock", "slowmode", "purge", "rename_channel",
    "warn_member", "remove_timeout", "move_voice", "voice_mute", "disconnect_voice", "set_topic", "send_to_log", "timeout_member", "kick_member")))
COVERED["actions"].update(_cases("test_music_block_effect", (
    "music_join", "music_play", "music_control", "music_volume", "music_loop", "music_autoplay", "music_leave")))
COVERED["actions"].update(_cases("test_flow_block_effect", (
    "if", "wait", "wait_until", "run_automation", "fire_signal", "set_variable", "change_variable", "stop", "block_command")))
COVERED["actions"]["run_command"] = ["test_automations_run_command.py::test_a_command_runs_with_its_options_and_its_own_permission_check",
                                     "test_automations_run_command.py::test_what_each_kind_of_command_does_when_an_automation_runs_it"]

COVERED["conditions"].update(_cases("test_condition_says_yes_and_no", (
    "has_role", "lacks_role", "account_age", "member_age", "is_bot", "is_boosting", "in_channel", "not_in_channel", "message_text",
    "message_has", "message_length", "time_between", "weekday", "variable", "command_option", "chance")))

OPS = "test_automations_operators.py"
COVERED["operators"].update(_cases("test_operator_output", ("and", "or", "not", "find_member", "find_channel")))
COVERED["operators"].update({
    **{gate: f"{OPS}::test_logic_gates" for gate in ("xor", "nand", "nor", "xnor")},
    "compare": f"{OPS}::test_compare", "math": f"{OPS}::test_math",
    **{op: f"{OPS}::test_text_operators" for op in ("join", "text_length", "text_test", "text_replace", "text_case", "letter_of", "split_part")},
    **{op: f"{OPS}::test_time_operators" for op in ("time_now", "time_part", "time_format", "time_since", "time_add")},
    "number": f"{OPS}::test_number_block_gives_its_number",
    "get_variable": "test_automations_variables.py::test_get_variable_gives_the_declared_type_into_a_wire",
    "member_info": "test_automations_sensing.py::test_member_info_reads_the_events_member",
    "message_info": "test_automations_sensing.py::test_info_reads_a_wired_target_and_a_missing_one_gives_empty_values",
    **{op: "test_automations_sensing.py::test_server_channel_and_role_info" for op in ("server_info", "channel_info", "role_info")},
    "find_role": "test_automations_sensing.py::test_find_by_mention_id_or_name",
    "music_info": "test_automations_music.py::test_the_music_info_block_reads_the_voice_connection_and_the_queue",
})

# Events: the automations cog's listener (or the hook its feature calls) runs an automation with the event's variables.
COVERED["events"].update({key: f"{EV}::test_event_runs_an_automation_with_its_variables[{key}]" for key in (
    "message_sent", "message_edited", "message_deleted", "reaction_added", "reaction_removed", "member_join", "member_leave", "role_added",
    "role_removed", "boost_start", "boost_stop", "nickname_changed", "timeout_started", "timeout_ended", "voice_join", "voice_leave", "voice_move",
    "member_banned", "member_unbanned", "thread_created", "channel_created", "channel_deleted", "bot_online", "command_used", "case_recorded",
    "form_submitted", "suggestion_posted", "music_track_started", "music_track_skipped", "music_queue_ended", "music_queue_cleared", "music_left")})
COVERED["events"].update({"button_pressed": f"{EV}::test_event_button_pressed", "command_before": f"{EV}::test_event_command_before",
                          "schedule": f"{EV}::test_event_schedule", "signal_received": f"{CAT}::test_flow_block_effect[fire_signal]"})

# Module spots ("builtin:<module>:<spot>" events) and the modules themselves: every spot through the engine, and from the
# module's own code (test_node_events.py DRIVERS has one driver per module; a module without one fails there by name).
SPOT_TESTS = [f"{EV}::test_module_spot_effect", f"{EV}::test_module_reaches_its_spots"]


def _spots():
    from utils.automations import builtins

    return builtins.BUILTINS


for _key, _spec in _spots().items():
    COVERED["modules"][_key] = SPOT_TESTS
    for _socket in _spec["sockets"]:
        COVERED["events"][f"builtin:{_key}:{_socket}"] = SPOT_TESTS

# type -> why it can't be faked (shown in the guard's message; keep it short and true)
COVERED["actions"]["toggle_role"] = [f"{CAT}::test_toggle_role_effect", f"{CAT}::test_toggle_role_dry_run_says_which_way"]

COVERED["actions"]["cooldown"] = [f"{CAT}::test_cooldown_effect", f"{CAT}::test_cooldown_for_the_whole_server_and_its_left_output",
                                  f"{CAT}::test_cooldown_dry_run_does_not_start_it"]

COVERED["actions"]["temp_role"] = [f"{CAT}::test_temp_role_effect", f"{CAT}::test_temp_role_given_again_extends_or_keeps",
                                   f"{CAT}::test_temp_role_never_takes_back_a_role_it_did_not_give"]

COVERED["actions"]["create_channel"] = [f"{CAT}::test_create_channel_effect", f"{CAT}::test_create_channel_voice_and_category",
                                        f"{CAT}::test_create_channel_output_survives_a_wait"]

COVERED["actions"]["delete_channel"] = [f"{CAT}::test_delete_channel_effect", f"{CAT}::test_delete_channel_needs_the_publisher_to_be_able_to_delete_that_channel",
                                        f"{CAT}::test_delete_channel_dry_run_deletes_nothing"]

UNTESTABLE: dict[str, dict[str, str]] = {}

TAGS = "test_automations_tags.py"
COVERED["events"]["tag_used"] = [f"{TAGS}::test_a_tag_used_runs_its_automation_with_the_tags_variables",
                                 f"{TAGS}::test_only_these_tags_leaves_other_tags_alone",
                                 f"{TAGS}::test_a_tag_with_its_reply_off_posts_nothing_and_still_runs_its_automations"]
COVERED["events"]["tag_before"] = [f"{TAGS}::test_a_tag_about_to_run_can_block_it"]
COVERED["actions"]["run_tag"] = [f"{TAGS}::test_the_run_a_tag_block_posts_the_tag_and_sets_off_automations_that_take_bot_actions",
                                 f"{TAGS}::test_the_run_a_tag_block_says_when_the_tag_is_gone"]

FORMS = "test_automations_form_nodes.py"  # forms in automations (owner, 2026-12-07)
COVERED["events"].update({
    "form_before": f"{FORMS}::test_about_to_send_can_refuse_the_answers",
    "form_decided": [f"{FORMS}::test_staff_deciding_fires_the_decided_event_with_its_outcome", f"{FORMS}::test_an_automation_approves_and_the_decided_event_follows"],
    "form_ticket": f"{FORMS}::test_ticket_changes_fire_with_their_state",
    "form_open_changed": f"{FORMS}::test_a_form_opening_or_closing_is_seen_within_a_minute",
})
COVERED["actions"].update({
    "decide_response": f"{FORMS}::test_an_automation_approves_and_the_decided_event_follows",
    "set_form_open": f"{FORMS}::test_open_close_and_post_button_blocks",
    "post_form_button": f"{FORMS}::test_open_close_and_post_button_blocks",
    "post_answers": f"{FORMS}::test_post_the_answers_in_a_channel_or_a_dm",
})
COVERED["operators"].update({"form_info": f"{FORMS}::test_form_info_and_form_history", "form_member": f"{FORMS}::test_form_info_and_form_history"})
