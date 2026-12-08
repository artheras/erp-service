"""Tests for erp-service Streamable HTTP MCP transport."""
from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
import threading
import urllib.error
import urllib.request

import pytest

from erp_service.mcp_server import build_arg_parser, main as server_main, make_http_handler


def test_arg_parser_defaults_and_http_flags():
    d = build_arg_parser().parse_args([])
    assert d.transport == "stdio"
    h = build_arg_parser().parse_args(["--transport", "streamable-http", "--port", "9001"])
    assert h.transport == "streamable-http"
    assert h.port == 9001


def test_streamable_http_health_and_tools_list():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_http_handler())
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
            assert r.status == 200
            health = json.loads(r.read().decode())
            assert health["status"] == "ok"
            assert health["transport"] == "streamable-http"

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
            body = json.loads(r.read().decode())
            names = {tool["name"] for tool in body["result"]["tools"]}
            assert {"erp.warehouse.analyze", "erp.shipper.digest", "erp.inventory.plan"}.issubset(names)
    finally:
        srv.shutdown()
        srv.server_close()


def _status(url, payload=None, auth=None):
    headers = {"Content-Type": "application/json"}
    if auth is not None:
        headers["Authorization"] = auth
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers=headers,
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_streamable_http_bearer_auth():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_http_handler(auth_token="erp-secret"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    try:
        assert _status(base + "/healthz") == 401
        assert _status(base + "/mcp", rpc) == 401
        assert _status(base + "/mcp", rpc, "Bearer wrong") == 401
        assert _status(base + "/mcp", rpc, "erp-secret") == 401
        assert _status(base + "/healthz", auth="Bearer erp-secret") == 200
        assert _status(base + "/mcp", rpc, "Bearer erp-secret") == 200
    finally:
        srv.shutdown()
        srv.server_close()


def test_streamable_http_non_loopback_requires_token(monkeypatch):
    monkeypatch.delenv("ERP_SERVICE_BEARER_TOKEN", raising=False)
    assert build_arg_parser().parse_args([]).auth_token == ""
    with pytest.raises(SystemExit, match="Refusing to bind"):
        server_main(["--transport", "streamable-http", "--host", "0.0.0.0"])
    monkeypatch.setenv("ERP_SERVICE_BEARER_TOKEN", "env-secret")
    assert build_arg_parser().parse_args([]).auth_token == "env-secret"
