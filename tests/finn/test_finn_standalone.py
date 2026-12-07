"""The finn core is standard library only; only mcp_server imports mcp (and the analysts levels code); no other project is imported."""
import ast
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
SRC = Path(__file__).resolve().parents[2] / "src"
FORBIDDEN = {"trading", "ledger", "datafeeder", "newsfeeder", "eventhub", "registrar", "agentic_trading", "desk", "finnproxy", "httpx"}


def test_no_module_imports_another_project_or_httpx():
    bad = []
    for path in (SRC / "finn").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            bad += [f"{path.name}: {n}" for n in names if n.split(".")[0] in FORBIDDEN]
    assert bad == []


def test_core_modules_import_without_httpx_or_mcp():
    mods = ["finn", "finn.cli", "finn.client", "finn.config", "finn.writes", "finn.poll", "finn.status", "finn.fit", "finn.size", "finn.w7", "finn.roles",
            "finn.contract", "finn.untrusted", "finn.localhub", "finn.portfolio", "finn.hubthesis", "finn.adapter"]
    code = ("import sys\nclass Block:\n    def find_spec(self, name, path=None, target=None):\n        if name.split('.')[0] in ('mcp', 'httpx'):\n"
            "            raise ImportError('blocked ' + name)\nsys.meta_path.insert(0, Block())\nimport " + ", ".join(mods) + "\nprint('ok')\n")
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env={"PYTHONPATH": str(SRC)})
    assert out.stdout.strip() == "ok", out.stderr
