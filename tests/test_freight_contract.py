import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import urllib.request

import pytest

from erp_service.logistics.freight_contract import TOOL_NAME, tool_reconcile_freight_contract
from erp_service.mcp_server import make_http_handler

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
RATE = "sample-rate-card.json"
BILL = "contract-waybills.csv"


def call(args):
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": TOOL_NAME, "arguments": args}}


@pytest.fixture
def workspace(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    for name in (RATE, BILL):
        shutil.copy2(EXAMPLES / name, folder / name)
    return folder


def test_real_stdio_reconciles_only_unique_active_rates(workspace):
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        call({"contract_file": RATE, "file_path": BILL}),
    ]
    # Simulate a legacy Windows pipe code page; the server must still use UTF-8.
    result = subprocess.run(
        [sys.executable, "-m", "erp_service.mcp_server"], cwd=workspace,
        input="".join(json.dumps(line) + "\n" for line in messages),
        capture_output=True, encoding="utf-8", timeout=15,
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
    )
    assert result.returncode == 0, result.stderr
    listing, reply = map(json.loads, result.stdout.splitlines())
    assert TOOL_NAME in {tool["name"] for tool in listing["result"]["tools"]}
    assert not reply["result"]["isError"], reply
    data = json.loads(reply["result"]["content"][0]["text"])["data"]
    assert data["contract"]["sha256"] == hashlib.sha256((workspace / RATE).read_bytes()).hexdigest()
    assert data["waybills_sha256"] == hashlib.sha256((workspace / BILL).read_bytes()).hexdigest()
    assert data["contract"]["version"] == "2026-12-demo"
    assert data["counts"] == {"review_required": 1, "within_tolerance": 2,
                              "unmatched_rate": 1, "ambiguous_rate": 1, "no_active_rate": 1}
    lead, tolerance, no_currency, overlap, jpy, inactive = data["rows"]
    assert lead["waybill"]["data_row"] == 1 and lead["tariff_pointer"] == "/rates/0"
    assert lead["expected_amount"] == "32.5000" and lead["difference_amount"] == "4.0000"
    assert tolerance["status"] == "within_tolerance"
    assert overlap["candidate_tariff_pointers"] == ["/rates/1", "/rates/2"]
    assert inactive["candidate_tariff_pointers"] == ["/rates/0", "/rates/4"]
    assert all("expected_amount" not in row for row in (no_currency, overlap, inactive))
    assert jpy["match"]["currency"] == "JPY" and jpy["fixed_surcharge"] == "100"
    assert "total_freight_spend" not in data
    assert "×" in data["method"]
    assert "not proof" in data["limitation"]


def _inline(**change):
    return {"waybill_no": "DEMO", "carrier": "Parcel A", "service": "standard", "origin": "SHA",
            "destination": "LON", "currency": "GBP", "weight_unit": "kg", "service_date": "2026-12-01",
            "billed_weight_kg": "10.25", "total_cost": "36.50", **change}


def test_paths_cannot_leave_workspace_and_input_modes_are_exclusive(workspace):
    outside = workspace.parent / RATE
    shutil.copy2(workspace / RATE, outside)
    with pytest.raises(ValueError, match="inside the MCP working directory"):
        tool_reconcile_freight_contract({"contract_file": str(outside), "file_path": BILL}, workspace=workspace)
    with pytest.raises(ValueError, match="not both"):
        tool_reconcile_freight_contract({"contract_file": RATE, "file_path": BILL, "waybills": [_inline()]}, workspace=workspace)


@pytest.mark.parametrize("change, diagnostic", [
    ({"service_date": "2026-02-30"}, "service_date"),
    ({"currency": ""}, "currency"),
    ({"weight_unit": "lb"}, "weight_unit"),
    ({"total_cost": 36.5}, "total_cost"),
])
def test_no_guessed_date_currency_unit_or_float(workspace, change, diagnostic):
    with pytest.raises(ValueError, match=diagnostic):
        tool_reconcile_freight_contract({"contract_file": RATE, "waybills": [_inline(**change)]}, workspace=workspace)


def test_duplicate_invoice_and_overlapping_versions_are_not_summed(workspace):
    with pytest.raises(ValueError, match="duplicate waybill_no"):
        tool_reconcile_freight_contract({"contract_file": RATE, "waybills": [_inline(), _inline()]}, workspace=workspace)
    result = tool_reconcile_freight_contract({"contract_file": RATE,
             "waybills": [_inline(service_date="2026-11-30", total_cost="31.50")]}, workspace=workspace)["data"]
    assert result["rows"][0]["tariff_pointer"] == "/rates/4"


def test_malformed_input_shape_rejected(workspace):
    bad = workspace / "bad.csv"
    bad.write_text("waybill_no,currency,currency\nA,GBP,USD\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate CSV column"):
        tool_reconcile_freight_contract({"contract_file": RATE, "file_path": "bad.csv"}, workspace=workspace)
    bad.write_text("waybill_no,currency\nA,GBP,USD\n", encoding="utf-8")
    with pytest.raises(ValueError, match="CSV fields do not match"):
        tool_reconcile_freight_contract({"contract_file": RATE, "file_path": "bad.csv"}, workspace=workspace)
    oversized = workspace / "large.json"
    oversized.write_bytes(b" " * ((1 << 20) + 1))
    with pytest.raises(ValueError, match="no larger than 1 MiB"):
        tool_reconcile_freight_contract({"contract_file": RATE, "file_path": "large.json"}, workspace=workspace)


def test_http_does_not_disclose_or_dispatch_local_contract_tool(workspace):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_http_handler(auth_token="fixture-only"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def send(msg):
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/mcp",
                                     data=json.dumps(msg).encode(), headers={"Authorization": "Bearer fixture-only"})
        with opener.open(req, timeout=5) as r:
            return json.load(r)

    try:
        listing = send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in listing["result"]["tools"]}
        assert TOOL_NAME not in names and "erp.freight.audit" in names
        refused = send(call({"contract_file": str(workspace / RATE), "file_path": str(workspace / BILL)}))
        assert refused["result"]["isError"] and "stdio only" in refused["result"]["content"][0]["text"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
