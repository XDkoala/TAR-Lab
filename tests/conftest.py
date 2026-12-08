"""Shared fixtures: no test reads or writes the user's real research memory or their group's."""

import pytest


@pytest.fixture(autouse=True)
def _private_memory(tmp_path_factory: pytest.TempPathFactory,
                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TARLAB_MEMORY_DIR", str(tmp_path_factory.mktemp("memory") / "m"))
    monkeypatch.delenv("TARLAB_GROUP_MEMORY_DIR", raising=False)
    monkeypatch.setenv("TARLAB_USER", "tester")
