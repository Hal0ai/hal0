"""``hal0-pi-setup`` decides it is on a hal0 box from an OPEN route (#4184, ADR-0065 section 5).

Its probe used to be the ADMIN MCP mount, which stops answering a keyless
caller from the box once rule 1 is enforced. ``GET /api/health`` is OPEN.
"""

from __future__ import annotations

from pathlib import Path

from hal0.security.exposure import AuthClass, classify

SCRIPT = Path(__file__).resolve().parents[2] / "installer" / "hal0-pi-setup"


def _detection_block() -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("# ── Detect environment")
    end = text.index("MCP_JSON=", start)
    return text[start:end]


def test_the_probe_is_the_open_health_route() -> None:
    block = _detection_block()
    assert "http://127.0.0.1:8080/api/health" in block
    assert "/mcp/" not in block
    assert classify("GET", "/api/health") is AuthClass.OPEN
