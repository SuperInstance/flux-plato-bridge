"""Tests for the flux-plato-bridge module.

The tests exercise the bridge against a local stub PLATO server and against a
closed port, so nothing here reaches the public network.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from bridge import FluxPlatoBridge, TileContext, demo, main

# A port nothing listens on: connections are refused immediately.
UNREACHABLE_URL = "http://127.0.0.1:1"


class _StubPlatoHandler(BaseHTTPRequestHandler):
    """Minimal stand-in for the PLATO knowledge gate."""

    def _send_json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("/status"):
            self._send_json({"status": "ok"})
            return
        self._send_json({
            "question": "What is the fleet status?",
            "answer": "10 services up, 2 vessels active",
            "agent": "oracle1",
            "timestamp": 1700000000.0,
        })

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        self.server.received.append(json.loads(raw))
        self._send_json({"ok": True})

    def log_message(self, *args):
        """Silence the default stderr access log."""


@pytest.fixture
def plato():
    """Run a stub PLATO gate on an ephemeral localhost port."""
    server = HTTPServer(("127.0.0.1", 0), _StubPlatoHandler)
    server.received = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _url(server):
    host, port = server.server_address[0], server.server_address[1]
    return f"http://{host}:{port}"


def _tile(room="knowledge", tile_id=42, question="abc", answer="de", agent="oracle1"):
    return TileContext(
        room=room,
        tile_id=tile_id,
        question=question,
        answer=answer,
        agent=agent,
        timestamp=1700000000.0,
    )


def test_read_tile_returns_tile_from_plato(plato):
    bridge = FluxPlatoBridge(plato_url=_url(plato))

    tile = bridge.read_tile("knowledge", 42)

    assert tile is not None
    assert tile.room == "knowledge"
    assert tile.tile_id == 42
    assert tile.question == "What is the fleet status?"
    assert tile.answer == "10 services up, 2 vessels active"
    assert tile.agent == "oracle1"


def test_read_tile_populates_cache(plato):
    bridge = FluxPlatoBridge(plato_url=_url(plato))

    bridge.read_tile("knowledge", 42)

    assert "knowledge:42" in bridge.tile_cache


def test_read_tile_falls_back_to_cache_when_plato_unreachable(plato):
    bridge = FluxPlatoBridge(plato_url=_url(plato))
    first = bridge.read_tile("knowledge", 7)

    bridge.plato_url = UNREACHABLE_URL
    second = bridge.read_tile("knowledge", 7)

    assert second is first


def test_read_tile_returns_none_when_unreachable_and_not_cached():
    bridge = FluxPlatoBridge(plato_url=UNREACHABLE_URL)

    assert bridge.read_tile("knowledge", 1) is None
    assert bridge.tile_cache == {}


def test_write_tile_posts_payload_to_plato(plato):
    bridge = FluxPlatoBridge(plato_url=_url(plato))

    assert bridge.write_tile("knowledge", "q?", "a!", agent="tester") is True
    assert plato.received == [{
        "question": "q?",
        "answer": "a!",
        "agent": "tester",
        "room": "knowledge",
    }]


def test_write_tile_returns_false_and_logs_when_unreachable():
    bridge = FluxPlatoBridge(plato_url=UNREACHABLE_URL)

    assert bridge.write_tile("knowledge", "q?", "a!") is False
    assert bridge.execution_log[-1]["action"] == "write_tile"
    assert "error" in bridge.execution_log[-1]


def test_tile_to_bytecode_encodes_tile_metadata(plato):
    from flux_isa import ISADecoder

    bridge = FluxPlatoBridge(plato_url=_url(plato))
    tile = _tile(tile_id=42, question="abc", answer="de")

    bytecode = bridge.tile_to_bytecode(tile)

    assert len(bytecode) % 4 == 0
    instructions = ISADecoder().decode_sequence(bytecode)
    assert len(instructions) == 6
    # Five immediates land in R0..R4, in order: room, tile, agent, q_len, a_len.
    assert [i.operand_a for i in instructions[:5]] == [0, 1, 2, 3, 4]
    # MOVI Rd, imm16 encodes the low byte in operand_b and the high byte in operand_c.
    assert instructions[1].operand_b == 42
    assert instructions[1].operand_c == 0
    assert instructions[3].operand_b == len("abc")
    assert instructions[4].operand_b == len("de")
    # The program ends with a single PLATO_WRITE.
    assert instructions[5].opcode == 0xB1


def test_execute_from_tile_runs_the_generated_program(plato):
    bridge = FluxPlatoBridge(plato_url=_url(plato))
    tile = _tile()

    result = bridge.execute_from_tile(tile)

    assert result["tile"] is tile
    assert result["steps_executed"] == 6
    assert result["tiles_submitted"] == 1
    assert "registers" in result["vm_state"]


def test_search_and_execute_only_matches_requested_room(plato):
    bridge = FluxPlatoBridge(plato_url=_url(plato))
    bridge.read_tile("knowledge", 1)
    bridge.read_tile("archive", 2)

    results = bridge.search_and_execute("knowledge", "fleet")

    assert len(results) == 1
    assert results[0]["tile"].room == "knowledge"


def test_get_bridge_stats_reports_cache_and_log_sizes(plato):
    bridge = FluxPlatoBridge(plato_url=_url(plato))
    bridge.read_tile("knowledge", 3)

    stats = bridge.get_bridge_stats()

    assert stats["cache_size"] == 1
    assert stats["execution_count"] == 0
    assert stats["plato_url"] == _url(plato)


def test_sync_status_true_when_plato_reachable(plato):
    bridge = FluxPlatoBridge(plato_url=_url(plato))

    assert bridge.sync_status() is True


def test_sync_status_false_when_plato_unreachable():
    bridge = FluxPlatoBridge(plato_url=UNREACHABLE_URL)

    assert bridge.sync_status() is False


def test_demo_runs_against_the_bridge_it_is_given(plato, capsys):
    bridge = FluxPlatoBridge(plato_url=_url(plato))

    demo(bridge)

    out = capsys.readouterr().out
    assert "FLUX" in out
    assert "PLATO reachable: True" in out


def test_main_entry_point_invokes_demo(monkeypatch):
    calls = []
    monkeypatch.setattr("bridge.demo", lambda *args, **kwargs: calls.append(True))

    main()

    assert calls == [True]
