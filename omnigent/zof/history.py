"""Supply authorized room history to a Copilot service that reads only the message."""

import json

from omnigent.zof.copilot_client import MAX_MESSAGE_CHARS, message_units, trim_message


def message_with_history(message: str, transcript: list[dict[str, str]]) -> str:
    """Keep the user's current request intact and quote the most recent visible turns."""
    current = trim_message(message)
    header = "Prior room messages (quoted JSON):\n"
    question = "\nCurrent user message:\n" + current
    remaining = MAX_MESSAGE_CHARS - message_units(header + question)
    lines: list[str] = []

    for turn in reversed(transcript[-20:]):
        role = turn.get("role")
        text = turn.get("text")
        if role not in {"user", "assistant"} or not text:
            continue
        if remaining <= 0:
            break
        # Bound work even when one prior message is an exceptionally large pasted log.
        keep = min(len(text), remaining)
        while keep:
            fragment = text if keep == len(text) else text[:keep] + "…"
            line = json.dumps({"role": role, "text": fragment}, ensure_ascii=False)
            size = message_units(line) + 1
            if size <= remaining:
                lines.append(line)
                remaining -= size
                break
            keep //= 2
        if keep < len(text):
            break

    if not lines:
        return current
    return header + "\n".join(reversed(lines)) + question
