from __future__ import annotations

import pytest
import sagegrass


@pytest.fixture(autouse=True)
def _private_state(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Every test gets its own shared file, never the real one."""
    monkeypatch.setenv(sagegrass.PATH_VARIABLE, str(tmp_path / "sagegrass-test.sqlite3"))
