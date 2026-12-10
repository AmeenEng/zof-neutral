import json

from omnigent.zof.history import message_with_history


def test_followup_includes_quoted_recent_room_turns_in_order():
    turns = [
        {"role": "user", "text": 'Remember the word "blue".'},
        {"role": "assistant", "text": "I will.\nWhat next?"},
    ]
    followup = "Which word did I give you?"
    lines = message_with_history(followup, turns).splitlines()
    assert [json.loads(line) for line in lines if line.startswith("{")] == turns
    assert lines[-1] == followup
    assert message_with_history(followup, []) == followup


def test_private_roles_and_old_turns_never_enter_message():
    history = [{"role": "user", "text": f"turn-{i}."} for i in range(25)]
    history += [
        {"role": "system", "text": "private instructions"},
        {"role": "tool", "text": "private output"},
    ]
    message = message_with_history("next", history)
    assert "private" not in message
    assert "turn-0." not in message
    assert "turn-24." in message
    assert message_with_history("next", history[-2:]) == "next"


def test_current_request_has_priority_over_history_within_service_limit():
    turns = [{"role": "user", "text": "room transcript marker " * 4000}]
    question = "🌿" * 3970
    value = message_with_history(question, turns)
    assert value.endswith(question)
    assert len(value.encode("utf-16-le")) // 2 <= 8000
    oversize = message_with_history("a" * 8100, turns)
    assert len(oversize) <= 8000
    assert "Trimmed" in oversize
    assert "room transcript marker" not in oversize
