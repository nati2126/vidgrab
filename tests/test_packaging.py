"""The installer leaves the dev packages out, so the app mustn't need them."""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent
# Import name -> the dependency that brings it, where the names differ.
BROUGHT_BY = {"PIL": "pillow", "pydantic": "fastapi", "starlette": "fastapi", "yt_dlp": "yt-dlp"}


def test_everything_the_app_imports_is_a_runtime_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = {re.match(r"[\w.-]+", d)[0].lower() for d in project["dependencies"]}
    imported = set()
    for path in (ROOT / "vidgrab").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level:
                imported.add(node.module.split(".")[0])
    third_party = imported - sys.stdlib_module_names - {"vidgrab"}
    assert {BROUGHT_BY.get(m, m) for m in third_party} <= declared
