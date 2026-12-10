"""Neutral integration with the Zof Copilot service."""

from omnigent.errors import ErrorCode, OmnigentError

DIRECT_RESPONSE_PREFIX = "zof_speaker_"


def reject_direct_response_id(response_id: str) -> None:
    if response_id.strip().startswith(DIRECT_RESPONSE_PREFIX):
        raise OmnigentError("This response ID is reserved for Zof", code=ErrorCode.INVALID_INPUT)
