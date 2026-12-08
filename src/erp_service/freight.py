"""Standalone waybill freight audit helper for warehouse_logistics_cost."""

from __future__ import annotations

from collections import defaultdict
import math
from typing import Any, Dict, List

from erp_service.logistics.records import flag, load_records, number


def tool_analyze_logistics_data(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        waybills, source = load_records(params, "waybills")
        validated = [
            (w, number(w, "total_cost", row, required=True),
             flag(w, "is_on_time", row), number(w, "actual_weight_kg", row),
             number(w, "billed_weight_kg", row))
            for row, w in enumerate(waybills, 1)
        ]
    except (OSError, ValueError, TypeError) as exc:
        return {"success": False, "error": str(exc)}

    total_spend = 0.0
    known_on_time = 0
    known_total = 0
    anomalies: List[Dict[str, Any]] = []
    by_carrier: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "total_spend": 0.0, "on_time": 0, "known": 0}
    )

    for w, cost, is_ot, actual_w, billed_w in validated:
        carrier = str(w.get("carrier") or "").strip() or "Unknown"
        total_spend += cost
        c_stat = by_carrier[carrier]
        c_stat["count"] += 1
        c_stat["total_spend"] += cost

        if is_ot is not None:
            known_total += 1
            c_stat["known"] += 1
            if is_ot:
                known_on_time += 1
                c_stat["on_time"] += 1

        if actual_w is not None and actual_w > 0 and billed_w is not None and billed_w > actual_w * 1.2:
            anomalies.append(
                {
                    "waybill_no": w.get("waybill_no"),
                    "carrier": carrier,
                    "actual_weight_kg": actual_w,
                    "billed_weight_kg": billed_w,
                }
            )

    if not math.isfinite(total_spend):
        return {"success": False, "error": "Total freight spend exceeds the supported numeric range"}

    overall_rate = round(100.0 * known_on_time / known_total, 2) if known_total else None
    carrier_metrics = [
        {
            "carrier": name,
            "count": st["count"],
            "total_spend": round(st["total_spend"], 2),
            "on_time_rate": round(100.0 * st["on_time"] / st["known"], 2) if st["known"] else None,
        }
        for name, st in sorted(by_carrier.items())
    ]
    return {
        "success": True,
        "source": source,
        "data": {
            "data_source": source,
            "total_waybills": len(waybills),
            "total_freight_spend": round(total_spend, 2),
            "overall_on_time_rate": overall_rate,
            "known_delivery_count": known_total,
            "unknown_delivery_count": len(validated) - known_total,
            "carrier_metrics": carrier_metrics,
            "billing_anomalies": anomalies,
        },
    }
