import asyncio
import json
from pathlib import Path

import pytest

from erp_service.mcp_server import handle_request


def audit(arguments):
    reply = asyncio.run(handle_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "erp.freight.audit", "arguments": arguments},
    }))
    return reply["result"]["isError"], json.loads(reply["result"]["content"][0]["text"])


def test_documented_freight_audit_csv():
    path = Path(__file__).resolve().parents[1] / "examples" / "waybills.csv"
    error, result = audit({"file_path": str(path)})
    assert not error
    data = result["data"]
    assert data["total_freight_spend"] == 250
    assert data["overall_on_time_rate"] == 50
    assert (data["known_delivery_count"], data["unknown_delivery_count"]) == (2, 1)
    assert [row["waybill_no"] for row in data["billing_anomalies"]] == ["DEMO-001"]


@pytest.mark.parametrize(
    "bad, field",
    [
        ({"total_cost": ""}, "total_cost"),
        ({"total_cost": "1,000"}, "total_cost"),
        ({"total_cost": "NaN"}, "total_cost"),
        ({"is_on_time": "pending"}, "is_on_time"),
        ({"billed_weight_kg": "unknown"}, "billed_weight_kg"),
    ],
)
def test_freight_audit_reports_bad_row_instead_of_silently_changing_totals(bad, field):
    valid = {"total_cost": "10", "is_on_time": "true", "billed_weight_kg": "2"}
    error, result = audit({"waybills": [valid, {**valid, **bad}]})
    assert error
    assert result["success"] is False
    assert f"Row 2: {field}" in result["error"]


def test_freight_audit_rejects_conflicting_input_sources():
    error, result = audit({"waybills": [{"total_cost": 1}], "file_path": "ignore-me.csv"})
    assert error
    assert "either" in result["error"]


def test_freight_audit_does_not_serialize_nonfinite_aggregate():
    error, result = audit({"waybills": [{"total_cost": 1e308}, {"total_cost": 1e308}]})
    assert error
    assert "numeric range" in result["error"]
