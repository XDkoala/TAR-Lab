"""Keep tests away from the user's real research memory and SMTP account."""

import os

import pytest


@pytest.fixture(autouse=True)
def _private_memory(tmp_path_factory: pytest.TempPathFactory,
                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TARLAB_MEMORY_DIR", str(tmp_path_factory.mktemp("memory") / "m"))
    monkeypatch.setenv("TARLAB_EMAIL_ENV", os.devnull)
    for name in tuple(os.environ):
        if name.startswith("TARLAB_SMTP_"):
            monkeypatch.delenv(name)
