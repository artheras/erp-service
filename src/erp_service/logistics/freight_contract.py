"""Local evidence-linked comparison of billed freight against a versioned rate card."""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import date
from decimal import Decimal, localcontext
import hashlib
import io
import json
from pathlib import Path
import re
import stat
from typing import Any

TOOL_NAME = "erp.freight.reconcile_contract"
DESCRIPTION = "Compare billed waybills to one versioned local rate card; return discrepancy evidence for review. Stdio only."
SCHEMA = {
    "type": "object",
    "properties": {
        "contract_file": {"type": "string", "description": "Rate-card JSON inside the MCP working directory"},
        "file_path": {"type": "string", "description": "Waybill CSV/JSON inside the MCP working directory"},
        "waybills": {"type": "array", "items": {"type": "object"}, "maxItems": 250},
    },
    "required": ["contract_file"],
    "oneOf": [{"required": ["file_path"]}, {"required": ["waybills"]}],
    "additionalProperties": False,
}
MATCH_FIELDS = ("carrier", "service", "origin", "destination", "currency", "weight_unit")
DECIMAL_VALUE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,6})?\Z")
MAX_BYTES = 1 << 20
MAX_WAYBILLS = 250
MAX_RATES = 1000


def _unique_fields(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _json(raw):
    try:
        return json.loads(raw.decode("utf-8-sig"), parse_float=Decimal, object_pairs_hook=_unique_fields)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Use valid UTF-8 JSON") from None


def _file(value, suffixes, label, workspace):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a local path")
    try:
        path = (workspace / value).resolve(strict=True)
        path.relative_to(workspace)
    except (ValueError, OSError, RuntimeError):
        raise ValueError(f"{label} must be an existing file inside the MCP working directory") from None
    if path.suffix.lower() not in suffixes:
        raise ValueError(f"{label} has an unsupported extension")
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError(f"{label} must be a regular file no larger than 1 MiB")
        with path.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except OSError:
        raise ValueError(f"{label} cannot be read") from None
    if len(raw) > MAX_BYTES:
        raise ValueError(f"{label} exceeds 1 MiB")
    return path, raw


def _field(record, name, location):
    value = record.get(name)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120:
        raise ValueError(f"{location}: {name} must be 1–120 characters of text")
    value = value.strip()
    if name == "currency" and not re.fullmatch(r"[A-Z]{3}", value):
        raise ValueError(f"{location}: currency must be a three-letter uppercase code")
    if name == "weight_unit" and value != "kg":
        raise ValueError(f"{location}: weight_unit must be kg; no unit is inferred or converted")
    return value


def _amount(record, name, location):
    value = record.get(name)
    if type(value) is int or isinstance(value, Decimal):
        value = str(value)
    if not isinstance(value, str) or not DECIMAL_VALUE.fullmatch(value.strip()):
        raise ValueError(f"{location}: {name} must be a non-negative decimal (12 integer, 6 fractional digits maximum)")
    return Decimal(value.strip())


def _day(record, name, location):
    raw = _field(record, name, location)
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    raise ValueError(f"{location}: {name} must be a valid YYYY-MM-DD date")


def _rate_card(filename, workspace):
    path, raw = _file(filename, {".json"}, "contract_file", workspace)
    doc = _json(raw)
    if not isinstance(doc, dict) or type(doc.get("schema_version")) is not int or doc["schema_version"] != 1:
        raise ValueError("Contract schema_version must be 1")
    info = {"file": path.name, "sha256": hashlib.sha256(raw).hexdigest(),
            "contract_id": _field(doc, "contract_id", "Contract"), "version": _field(doc, "version", "Contract")}
    rates = doc.get("rates")
    if not isinstance(rates, list) or not 1 <= len(rates) <= MAX_RATES:
        raise ValueError("Contract must contain 1–1000 rate rows")
    index = defaultdict(list)
    for pos, rate in enumerate(rates):
        pointer = f"/rates/{pos}"
        if not isinstance(rate, dict):
            raise ValueError(f"{pointer}: expected an object")
        key = tuple(_field(rate, name, pointer) for name in MATCH_FIELDS)
        start, end = (_day(rate, name, pointer) for name in ("effective_from", "effective_to"))
        if start >= end:
            raise ValueError(f"{pointer}: effective_from must be before exclusive effective_to")
        numbers = tuple(_amount(rate, name, pointer) for name in
                        ("base_amount", "per_billed_kg", "fixed_surcharge", "tolerance_amount"))
        index[key].append((pointer, start, end, *numbers))
    return info, index


def _waybills(params, workspace):
    if ("waybills" in params) == ("file_path" in params):
        raise ValueError("Provide either waybills or file_path, not both")
    if "file_path" not in params:
        rows = params["waybills"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_WAYBILLS:
            raise ValueError("Provide 1–250 waybills")
        try:
            raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise ValueError("Use valid JSON waybills") from None
        source = "caller-supplied waybills"
    else:
        path, raw = _file(params["file_path"], {".json", ".csv"}, "file_path", workspace)
        source = f"file:{path.name}"
        if path.suffix.lower() == ".json":
            doc = _json(raw)
            rows = doc.get("waybills") if isinstance(doc, dict) else doc
        else:
            try:
                handle = io.StringIO(raw.decode("utf-8-sig"), newline="")
                reader = csv.DictReader(handle, strict=True)
                fields = reader.fieldnames or []
                if not fields or not all(fields) or len(fields) != len(set(fields)):
                    raise ValueError("Missing or duplicate CSV column")
                rows = []
                for pos, row in enumerate(reader, 1):
                    if None in row or any(v is None for v in row.values()):
                        raise ValueError(f"Waybill row {pos}: CSV fields do not match the header")
                    if pos > MAX_WAYBILLS:
                        raise ValueError("Provide 1–250 waybills")
                    rows.append(row)
            except (UnicodeError, csv.Error):
                raise ValueError("Use a valid UTF-8 CSV file") from None
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_WAYBILLS:
        raise ValueError("Provide 1–250 waybills")
    if len(raw) > MAX_BYTES:
        raise ValueError("Waybill input exceeds 1 MiB")
    return rows, source, hashlib.sha256(raw).hexdigest()


def tool_reconcile_freight_contract(params: dict, *, workspace: Path | None = None) -> dict[str, Any]:
    if not isinstance(params, dict) or set(params) - {"contract_file", "file_path", "waybills"}:
        raise ValueError("Unsupported freight reconciliation arguments")
    root = (workspace or Path.cwd()).resolve()
    info, rates = _rate_card(params.get("contract_file"), root)
    waybills, source, waybill_hash = _waybills(params, root)
    rows = []
    seen = set()
    counts = Counter()
    with localcontext() as context:
        context.prec = 40  # Exact for the validated operand lengths.
        for pos, row in enumerate(waybills, 1):
            location = f"Waybill row {pos}"
            if not isinstance(row, dict):
                raise ValueError(f"{location}: expected an object")
            identifier = _field(row, "waybill_no", location)
            if identifier in seen:
                raise ValueError(f"{location}: duplicate waybill_no; reconcile split charges before importing")
            seen.add(identifier)
            key = tuple(_field(row, name, location) for name in MATCH_FIELDS)
            service_day = _day(row, "service_date", location)
            weight = _amount(row, "billed_weight_kg", location)
            actual = _amount(row, "total_cost", location)
            candidates = rates.get(key, ())
            matching = [item for item in candidates if item[1] <= service_day < item[2]]
            evidence = {
                "waybill": {"source": source, "data_row": pos, "waybill_no": identifier},
                "match": dict(zip(MATCH_FIELDS, key)),
                "service_date": service_day.isoformat(),
                "billed_weight": format(weight, "f"),
                "billed_amount": format(actual, "f"),
            }
            if len(matching) != 1:
                status = "ambiguous_rate" if matching else "no_active_rate" if candidates else "unmatched_rate"
                evidence["candidate_tariff_pointers"] = [item[0] for item in (matching or candidates)][:20]
                evidence["candidate_count"] = len(matching or candidates)
            else:
                pointer, start, end, base, per_kg, surcharge, tolerance = matching[0]
                expected = base + per_kg * weight + surcharge
                difference = actual - expected
                status = "review_required" if abs(difference) > tolerance else "within_tolerance"
                evidence.update({
                    "tariff_pointer": pointer,
                    "effective_from": start.isoformat(), "effective_to_exclusive": end.isoformat(),
                    "base_amount": format(base, "f"), "per_billed_kg": format(per_kg, "f"),
                    "fixed_surcharge": format(surcharge, "f"), "tolerance_amount": format(tolerance, "f"),
                    "expected_amount": format(expected, "f"), "difference_amount": format(difference, "f"),
                })
            evidence["status"] = status
            rows.append(evidence)
            counts[status] += 1
    return {"success": True, "source": source, "data": {
        "contract": info, "waybills_sha256": waybill_hash, "waybill_count": len(rows),
        "counts": {k: counts[k] for k in ("within_tolerance", "review_required", "unmatched_rate", "no_active_rate", "ambiguous_rate")},
        "rows": rows,
        "method": "expected = base_amount + per_billed_kg × billed_weight + fixed_surcharge; difference = billed minus expected",
        "limitation": "Review leads, not proof of overcharging. Uses supplied billed kg and fixed surcharge only; no inferred weight, taxes, rounding rule, FX or cross-currency totals.",
    }}
