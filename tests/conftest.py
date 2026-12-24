from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def outside_tmux(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's own tmux, and its local mode, out of the tests."""

    for name in ("TMUX", "TMUX_PANE", "TMUX_OPENER_LOCAL_MODE"):
        monkeypatch.delenv(name, raising=False)
