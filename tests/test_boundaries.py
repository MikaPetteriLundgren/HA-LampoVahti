"""docs/DESIGN.md §5.1: api.py and models.py must not import Home Assistant."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).parent.parent / "custom_components" / "lampovahti"


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


@pytest.mark.parametrize("module", ["api.py", "models.py", "const.py"])
def test_module_does_not_import_home_assistant(module: str) -> None:
    imported = _imported_modules(PACKAGE / module)
    assert not {m for m in imported if m.split(".")[0] == "homeassistant"}
