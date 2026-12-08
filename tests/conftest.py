"""Shared fixtures: no test reads or writes the user's real research memory."""

import pytest


@pytest.fixture(autouse=True)
def _private_memory(tmp_path_factory: pytest.TempPathFactory,
                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TARLAB_MEMORY_DIR", str(tmp_path_factory.mktemp("memory") / "m"))
