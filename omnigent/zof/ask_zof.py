"""Advisory Zof tool. Session and actor come from the server's authorized turn."""

from pydantic import BaseModel, ConfigDict, Field

from omnigent.zof.copilot_client import (
    ADVISORY_NOTICE,
    ZofCopilotError,
    chat_sync,
    load_settings,
    trim_message,
)

ASK_ZOF_DESCRIPTION = (
    "Call when the user addresses @zof for an opinion, explanation or review. "
    'Pass a git diff the user supplied. For "@zof review this" in a Claude SDK workspace, '
    "omit the diff so the host can supply its current tracked changes. "
    'Do not call for "@Zof, check this" on a change post. '
    "That requests recorded verification, which posts its own result in the thread."
)


class AskZofArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request: str = Field(min_length=1)
    diff: str = ""
    files: list[str] = Field(default_factory=list)


def ask_zof_schema() -> dict[str, object]:
    return {
        "name": "ask_zof",
        "description": ASK_ZOF_DESCRIPTION,
        "parameters": AskZofArguments.model_json_schema(),
    }


def format_advisory_request(request: str, diff: str, files: list[str] | None) -> str:
    message = request
    if diff:
        message += "\n\n--- diff ---\n" + diff
    if files:
        message += "\n\n--- files ---\n" + "\n".join(files)
    return message


async def ask_zof(
    request: str,
    diff: str = "",
    files: list[str] | None = None,
    *,
    session_id: str,
    actor_id: str,
) -> str:
    settings = load_settings()
    if settings is None:
        return ZofCopilotError("not_configured").user_message
    message = format_advisory_request(request, diff, files)
    try:
        answer = await chat_sync(
            settings,
            conversation_id=f"neutral:{session_id}",
            actor_id=actor_id,
            message=trim_message(message),
            context={"source": "zof-neutral", "via": "ask_zof"},
        )
    except ZofCopilotError as exc:
        return exc.user_message
    return f"{answer}\n\n{ADVISORY_NOTICE}"
