"""The registered Zof harness remains runnable when its discovery is off."""

from __future__ import annotations

import pytest
from fastapi import FastAPI

from omnigent.harness_plugins import (
    harness_capabilities,
    harness_catalog,
    harness_modules,
    valid_harnesses,
)


def test_zof_harness_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOF_TENANT_ID", "test-tenant")
    monkeypatch.setenv("ZOF_COPILOT_URL", "https://copilot.example")
    assert "zof" in valid_harnesses()
    assert harness_modules()["zof"] == "omnigent.inner.zof_harness"
    row = next(row for row in harness_catalog() if row["id"] == "zof")
    assert row["label"] == "Zof"
    capabilities = harness_capabilities()["zof"]
    assert capabilities.streaming
    assert not capabilities.subagents

    monkeypatch.delenv("ZOF_COPILOT_URL")
    assert "zof" not in {row["id"] for row in harness_catalog()}
    assert "zof" in harness_modules()


def test_zof_harness_app() -> None:
    from omnigent.inner.zof_harness import create_app

    assert isinstance(create_app(), FastAPI)
