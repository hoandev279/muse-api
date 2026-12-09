from __future__ import annotations

from pathlib import Path

import pytest

from muse.config import load_config
from muse.ui.context import AppContext


class FakeReferenceStore:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_shutdown_runs_all_cleanup_callbacks_and_closes_store(tmp_path: Path) -> None:
    events: list[str] = []
    store = FakeReferenceStore()
    context = AppContext(
        config=load_config(Path("config.example.toml")),
        root=tmp_path,
        reference_store=store,
    )

    async def async_cleanup() -> None:
        events.append("async")

    def failing_cleanup() -> None:
        events.append("failing")
        raise RuntimeError("cleanup failure")

    context.on_cleanup(async_cleanup)
    context.on_cleanup(failing_cleanup)

    await context.shutdown()

    assert events == ["failing", "async"]
    assert store.closed
    assert context.cleanup_callbacks == []


def test_context_uses_persistent_asset_library_under_project_root(tmp_path: Path) -> None:
    context = AppContext(
        config=load_config(Path("config.example.toml")),
        root=tmp_path,
    )

    assert context.asset_library.root == (tmp_path / "asset_library").resolve()


def test_change_listener_can_be_unsubscribed(tmp_path: Path) -> None:
    context = AppContext(
        config=load_config(Path("config.example.toml")),
        root=tmp_path,
    )
    calls: list[str] = []
    unsubscribe = context.on_change(lambda: calls.append("called"))

    context.notify()
    unsubscribe()
    context.notify()

    assert calls == ["called"]
