"""The library stands alone: no Oatgrass, no third-party imports, no printing."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import sagegrass

SRC = Path(sagegrass.__file__).resolve().parent


def _imported_top_level_modules() -> set[str]:
    names: set[str] = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def test_library_imports_only_the_standard_library() -> None:
    imported = _imported_top_level_modules() - {"__future__"}
    outside = {name for name in imported if name not in sys.stdlib_module_names}
    assert outside == set(), f"non-standard-library imports: {sorted(outside)}"


def test_importing_the_library_loads_no_oatgrass_module() -> None:
    code = "import sys, sagegrass; print(any(m == 'oatgrass' or m.startswith('oatgrass.') for m in sys.modules))"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "False"


def test_library_never_prints() -> None:
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"
        ]
        assert calls == [], f"print() in {path.name}"


def test_client_id_is_validated_and_defaults_to_a_neutral_name(monkeypatch) -> None:
    from sagegrass import identity

    monkeypatch.setattr(identity, "_client_id", identity.DEFAULT_CLIENT_ID)
    assert sagegrass.client_id() == "unnamed-script"
    sagegrass.set_client_id("mytool/1.2")
    assert sagegrass.client_id() == "mytool/1.2"
    for bad in ("", "   ", "x" * 101):
        with pytest.raises(ValueError):
            sagegrass.set_client_id(bad)


def test_importing_the_library_touches_no_file(tmp_path) -> None:
    code = "import sys, sagegrass; print(sagegrass.state_path().parent.exists())"
    env = {"PATH": "", sagegrass.PATH_VARIABLE: str(tmp_path / "new" / "s.sqlite3")}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env)
    assert result.stdout.strip() == "False"
