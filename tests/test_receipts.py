"""Unified verifiable SHA-256 receipts on read-only MCP tool outputs."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from pathlib import Path
import shutil

import pytest

from erp_service import freight_review, mcp_server, receipt
from erp_service.freight import tool_analyze_logistics_data
from erp_service.logistics.freight_contract import TOOL_NAME, tool_reconcile_freight_contract
from erp_service.logistics.inventory import tool_plan_inventory_policy

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
RATE = "sample-rate-card.json"
BILL = "contract-waybills.csv"

WAYBILLS = [
    {"waybill_no": "WB-1", "carrier": "DHL", "total_cost": 120.0, "is_on_time": True},
    {"waybill_no": "WB-2", "carrier": "DHL", "total_cost": 80.0, "is_on_time": False},
]
SKUS = [
    {"sku": "A100", "on_hand": 5, "daily_demand": [4, 5, 6, 5, 4, 5, 5], "lead_time_days": 5},
]


def call(name, arguments):
    reply = asyncio.run(
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
    )
    payload = json.loads(reply["result"]["content"][0]["text"])
    return reply["result"]["isError"], payload


def _fake_erp(monkeypatch):
    class _FakeClient:
        async def fetch_snapshot(self, warehouse_id):
            return {
                "warehouse_id": warehouse_id,
                "connectors": [{"name": "4PX", "delay_minutes": 5, "failed_jobs": 0}],
                "inbounds": [],
                "skus": [],
                "locations": [],
            }

    monkeypatch.setattr(mcp_server.WarehouseERPClient, "from_env", classmethod(lambda cls: _FakeClient()))


def _assert_receipt(payload, tool):
    rec = payload["receipt"]
    assert rec["schema_version"] == "service.receipt.v1"
    assert rec["service"] == "erp-service"
    assert rec["tool"] == tool
    assert rec["read_only"] is True
    assert rec["algorithm"] == "sha256"
    assert rec["canonical_form"] == "sorted keys, compact separators, UTF-8"
    assert len(rec["canonical_payload_sha256"]) == 64
    assert rec["generated_at"]
    assert rec["input_sha256"] is None or len(rec["input_sha256"]) == 64
    assert receipt.verify_receipt(payload) is True


def test_canonical_hash_is_deterministic_and_key_order_independent():
    payload = {"b": [1, 2, {"z": 1, "a": "\u00e9"}], "a": {"y": None, "x": 1.5}}
    reordered = json.loads(json.dumps({"a": {"x": 1.5, "y": None}, "b": [1, 2, {"a": "\u00e9", "z": 1}]}))
    assert receipt.canonical(payload) == receipt.canonical(reordered)
    assert receipt.payload_sha256(payload) == receipt.payload_sha256(reordered)
    first = receipt.attach_receipt(payload, service="erp-service", tool="t", generated_at="2026-01-01T00:00:00+00:00")
    second = receipt.attach_receipt(reordered, service="erp-service", tool="t", generated_at="2026-02-02T00:00:00+00:00")
    assert first["receipt"]["canonical_payload_sha256"] == second["receipt"]["canonical_payload_sha256"]
    assert receipt.payload_sha256(first) == receipt.payload_sha256(payload)


def test_canonical_json_rejects_nan():
    with pytest.raises(ValueError):
        receipt.canonical({"n": float("nan")})


def test_freight_audit_carries_receipt_and_keeps_existing_fields():
    error, payload = call("erp.freight.audit", {"waybills": WAYBILLS})
    assert error is False
    _assert_receipt(payload, "erp.freight.audit")
    assert payload["success"] is True
    assert payload["data"]["total_freight_spend"] == 200.0
    assert payload["data"]["overall_on_time_rate"] == 50.0
    direct = tool_analyze_logistics_data({"waybills": WAYBILLS})
    assert "receipt" not in direct
    assert payload["data"] == direct["data"]
    assert payload["receipt"]["input_sha256"] == receipt.sha256_hex(receipt.canonical({"waybills": WAYBILLS}))


def test_same_freight_audit_inputs_give_same_payload_hash():
    first = call("erp.freight.audit", {"waybills": WAYBILLS})[1]
    second = call("erp.freight.audit", {"waybills": WAYBILLS})[1]
    assert first["receipt"]["canonical_payload_sha256"] == second["receipt"]["canonical_payload_sha256"]
    assert first["receipt"]["input_sha256"] == second["receipt"]["input_sha256"]


def test_inventory_plan_and_snapshot_carry_receipts(monkeypatch):
    _fake_erp(monkeypatch)
    error, inventory = call("erp.inventory.plan", {"skus": SKUS})
    assert error is False
    _assert_receipt(inventory, "erp.inventory.plan")
    assert inventory["success"] is True
    assert inventory["data"]["items"][0]["sku"] == "A100"

    error, snapshot = call("erp.warehouse.snapshot", {"warehouse_id": "WH-CN-01"})
    assert error is False
    _assert_receipt(snapshot, "erp.warehouse.snapshot")
    assert snapshot["warehouse_id"] == "WH-CN-01"
    assert snapshot["connectors"][0]["name"] == "4PX"

    error, analysis = call("erp.warehouse.analyze", {"warehouse_id": "WH-CN-01"})
    assert error is False
    _assert_receipt(analysis, "erp.warehouse.analyze")
    assert analysis["warehouse_id"] == "WH-CN-01"
    assert analysis["result"]["final_signal"]
    assert analysis["snapshot_counts"]["connectors"] == 1


def test_shipper_digest_receipt_keeps_owner_isolation():
    error, payload = call(
        "erp.shipper.digest",
        {
            "owner_id": "ACME",
            "skus": [
                {"owner_id": "ACME", "sku": "A100", "on_hand": 5, "daily_demand": [4, 5, 6, 5, 4, 5, 5], "lead_time_days": 5},
                {"owner_id": "BETA", "sku": "B100", "on_hand": 1, "daily_demand": [8, 8, 8, 8, 8, 8, 8], "lead_time_days": 5},
            ],
        },
    )
    assert error is False
    _assert_receipt(payload, "erp.shipper.digest")
    assert payload["owner_id"] == "ACME"
    assert payload["scope"]["owner_id"] == "ACME"
    assert [item["sku"] for item in payload["inventory"]["items"]] == ["A100"]
    tampered = copy.deepcopy(payload)
    tampered["owner_id"] = "BETA"
    assert receipt.verify_receipt(tampered) is False


def test_reconcile_contract_receipt_and_file_hashes(tmp_path, monkeypatch):
    folder = tmp_path / "work"
    folder.mkdir()
    for name in (RATE, BILL):
        shutil.copy2(EXAMPLES / name, folder / name)
    monkeypatch.chdir(folder)
    error, payload = call(TOOL_NAME, {"contract_file": RATE, "file_path": BILL})
    assert error is False
    _assert_receipt(payload, TOOL_NAME)
    data = payload["data"]
    assert data["contract"]["sha256"] == hashlib.sha256((folder / RATE).read_bytes()).hexdigest()
    assert data["waybills_sha256"] == hashlib.sha256((folder / BILL).read_bytes()).hexdigest()
    assert data["counts"]["review_required"] == 1
    direct = tool_reconcile_freight_contract({"contract_file": RATE, "file_path": BILL}, workspace=folder)
    assert "receipt" not in direct
    assert payload["data"] == direct["data"]


def test_freight_review_approval_hash_ignores_mcp_receipts(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "work"
    folder.mkdir()
    for name in (RATE, BILL):
        shutil.copy2(EXAMPLES / name, folder / name)
    monkeypatch.chdir(folder)
    freight_review.main(["preview", "--contract", RATE, "--waybills", BILL, "--output", "review.xlsx"])
    preview = json.loads(capsys.readouterr().out)
    assert "receipt" not in preview["review"]
    first = preview["approval_sha256"]
    freight_review.main(["preview", "--contract", RATE, "--waybills", BILL, "--output", "review.xlsx"])
    again = json.loads(capsys.readouterr().out)
    assert again["approval_sha256"] == first
    error, mcp_payload = call(TOOL_NAME, {"contract_file": RATE, "file_path": BILL})
    assert error is False
    assert mcp_payload["receipt"]["schema_version"] == "service.receipt.v1"
    assert preview["review"]["data"] == mcp_payload["data"]


def test_tampering_with_any_output_field_fails_verification():
    payload = call("erp.freight.audit", {"waybills": WAYBILLS})[1]
    for key in [k for k in payload if k != "receipt"]:
        tampered = copy.deepcopy(payload)
        value = tampered[key]
        if isinstance(value, bool):
            tampered[key] = not value
        elif isinstance(value, (int, float)):
            tampered[key] = value + 1
        elif isinstance(value, str):
            tampered[key] = value + "x"
        elif isinstance(value, list):
            tampered[key] = value + ["tampered"]
        elif isinstance(value, dict):
            tampered[key] = {**value, "tampered": True}
        else:
            tampered[key] = "tampered"
        assert receipt.verify_receipt(tampered) is False, key
    nested = copy.deepcopy(payload)
    nested["data"]["total_freight_spend"] = 1
    assert receipt.verify_receipt(nested) is False
    removed = copy.deepcopy(payload)
    removed.pop("data")
    assert receipt.verify_receipt(removed) is False
    added = copy.deepcopy(payload)
    added["extra"] = 1
    assert receipt.verify_receipt(added) is False
    forged = copy.deepcopy(payload)
    forged["data"]["total_freight_spend"] = 1
    forged["receipt"]["canonical_payload_sha256"] = "0" * 64
    assert receipt.verify_receipt(forged) is False


def test_missing_or_malformed_receipt_does_not_verify():
    payload = call("erp.freight.audit", {"waybills": WAYBILLS})[1]
    bare = {k: v for k, v in payload.items() if k != "receipt"}
    assert receipt.verify_receipt(bare) is False
    assert receipt.verify_receipt(None) is False
    bad = copy.deepcopy(payload)
    bad["receipt"]["schema_version"] = "other"
    assert receipt.verify_receipt(bad) is False
    bad = copy.deepcopy(payload)
    bad["receipt"]["canonical_payload_sha256"] = "not-a-hash"
    assert receipt.verify_receipt(bad) is False


def test_failed_tool_results_have_no_receipt():
    error, payload = call("erp.freight.audit", {"waybills": [{"total_cost": "NaN"}]})
    assert error is True
    assert payload["success"] is False
    assert "receipt" not in payload
    error, inventory = call("erp.inventory.plan", {})
    assert error is True
    assert inventory["success"] is False
    assert "receipt" not in inventory
    direct = tool_plan_inventory_policy({})
    assert direct["success"] is False
    assert "receipt" not in direct


def test_carriers_score_carries_receipt():
    error, payload = call(
        "erp.carriers.score",
        {
            "waybills": [
                {
                    "carrier": "DHL",
                    "total_cost": 10,
                    "origin": "SHA",
                    "destination": "LAX",
                    "billed_weight_kg": 2,
                    "is_on_time": True,
                }
            ],
            "min_shipments": 1,
        },
    )
    assert error is False
    _assert_receipt(payload, "erp.carriers.score")
    assert payload["success"] is True
    assert payload["data"]["scope"]["mode"] == "single_tenant"
