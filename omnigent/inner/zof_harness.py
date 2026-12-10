"""Sessions-native Zof harness, with a transport bound only on the Neutral server."""

from typing import Any

from fastapi import FastAPI
from starlette.responses import Response

from omnigent.inner.zof_executor import ChatTransport, ZofExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.server.schemas import CreateResponseRequest


class ZofHarness(ExecutorAdapter):
    def __init__(self, transport: ChatTransport | None = None) -> None:
        super().__init__(executor_factory=lambda: ZofExecutor(transport), harness_label="Zof")

    async def answer(self, session_id: str, inputs: list[dict[str, Any]]) -> Response:
        """Start an isolated stream with the server-authorized room history."""
        return await self._start_or_inject_turn(
            CreateResponseRequest(model="zof", input=inputs, stream=True),
            session_id=session_id,
        )


def create_app() -> FastAPI:
    return ZofHarness().build()
