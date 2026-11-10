"""Standalone: nothing imports another project; the core runs without httpx and mcp."""
import ast
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
SRC = Path(__file__).resolve().parents[1] / "src"
PKG = SRC / "analysts"
FORBIDDEN = {"trading", "ledger", "datafeeder", "newsfeeder", "eventhub", "registrar", "agentic_trading"}


def test_no_module_imports_another_project():
    offenders = []
    for path in PKG.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            offenders += [f"{path.name}: {n}" for n in names if n.split(".")[0] in FORBIDDEN]
    assert offenders == []


def test_core_modules_import_without_httpx_or_mcp():
    code = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in ('mcp', 'httpx'):\n"
        "            raise ImportError('blocked ' + name)\n"
        "sys.meta_path.insert(0, Block())\n"
        "import analysts, analysts.config, analysts.clock, analysts.errors, analysts.thesis, analysts.store, analysts.cli, analysts.contract, analysts.waker, analysts.wakerd, analysts.waker_store\n"
        "print('ok')\n")
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env={"PYTHONPATH": str(SRC)})
    assert out.stdout.strip() == "ok", out.stderr


def test_the_package_has_no_order_or_broker_code():
    modules = {p.stem for p in PKG.glob("*.py")}
    assert not modules & {"orders", "broker", "brokers", "executor", "trade", "gatekeeper"}


def test_the_network_guard_blocks_non_loopback_hosts():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(RuntimeError, match="network access blocked"):
        s.connect(("192.0.2.1", 80))
    s.close()


def test_the_network_guard_allows_loopback():
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    c = socket.socket()
    c.connect(srv.getsockname())
    c.close()
    srv.close()


def test_no_source_file_or_skill_keeps_the_dropped_engine_path():
    root = Path(__file__).resolve().parents[1]
    text = "\n".join(p.read_text().lower() for p in list(PKG.glob("*.py")) + list((root / "skills").glob("*/SKILL.md")))
    for word in ("gatekeeper", "engine proposal", "accepted_real", "accepted_simulated", "operator propose", "agree_with_changes", "in_counsel"):
        assert word not in text, word
