"""Preview a local freight review and export the confirmed snapshot through Aria Code."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from erp_service.logistics.freight_contract import tool_reconcile_freight_contract

TITLE = "Freight contract review"
PROFILE = "erp.freight.review.v1"
NEW_WORKBOOK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.xlsx\Z")
RESERVED_WINDOWS_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                          *(f"LPT{i}" for i in range(1, 10))}
COLUMNS = (
    "Waybill", "Input record", "Service date", "Carrier", "Service", "Origin", "Destination",
    "Currency", "Weight unit", "Billed weight", "Billed amount", "Base", "Per billed kg",
    "Fixed surcharge", "Expected amount", "Difference", "Tolerance", "Status", "Rate pointer",
    "Effective from", "Effective to (exclusive)", "Candidate pointers", "Candidate count",
)


def _output_name(name):
    if not NEW_WORKBOOK.fullmatch(name) or Path(name).stem.upper() in RESERVED_WINDOWS_NAMES:
        raise ValueError("Output must be a new simple .xlsx filename in the current workspace")
    return name


def _sheet(name, columns, rows):
    # Excel uses binary floating point; the approved values must remain exact.
    # Explicit text also prevents IDs or carrier names from becoming formulas.
    return {"name": name, "columns": [{"header": c, "format": "text"} for c in columns], "rows": rows}


def _workbook(review, approval):
    data = review["data"]
    rate = data["contract"]
    evidence = [
        ["Review approval", approval],
        ["Meaning", "Operator approved this export, not the authenticity of the source or payment."],
        ["Waybill source", review["source"]],
        ["Waybill SHA-256", data["waybills_sha256"]],
        ["Rate card", rate["file"]],
        ["Rate-card SHA-256", rate["sha256"]],
        ["Contract ID", rate["contract_id"]],
        ["Contract version", rate["version"]],
        ["Method", data["method"]],
        ["Limitation", data["limitation"]],
        ["Record numbering", "Input records are 1-based data records, excluding the CSV header."],
        ["Decimal columns", "Saved as exact text so that Excel cannot round the approved values."],
        *[[label, str(count)] for label, count in data["counts"].items()],
    ]
    rows = []
    for row in data["rows"]:
        match, waybill = row["match"], row["waybill"]
        rows.append([
            waybill["waybill_no"], str(waybill["data_row"]), row["service_date"],
            match["carrier"], match["service"], match["origin"], match["destination"],
            match["currency"], match["weight_unit"], row["billed_weight"], row["billed_amount"],
            row.get("base_amount"), row.get("per_billed_kg"), row.get("fixed_surcharge"),
            row.get("expected_amount"), row.get("difference_amount"), row.get("tolerance_amount"),
            row["status"], row.get("tariff_pointer"), row.get("effective_from"),
            row.get("effective_to_exclusive"), ", ".join(row.get("candidate_tariff_pointers", [])) or None,
            str(row["candidate_count"]) if "candidate_count" in row else None,
        ])
    return {"title": TITLE, "sheets": [_sheet("Freight review", COLUMNS, rows),
                                       _sheet("Review evidence", ["Field", "Value"], evidence)]}


def _preview(workspace, contract, waybills, output):
    review = tool_reconcile_freight_contract(
        {"contract_file": contract, "file_path": waybills}, workspace=workspace
    )
    preview = {"profile": PROFILE, "workspace": str(workspace), "output": output, "review": review}
    canonical = json.dumps(preview, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    preview["approval_sha256"] = hashlib.sha256(canonical.encode("ascii")).hexdigest()
    return preview


def _render(runtime, workbook, workspace, output):
    command = shutil.which(runtime or "aria-runtime")
    if not command:
        raise ValueError("Install Aria Code and pass the installed aria-runtime path via --aria-runtime")
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "aria.report.xlsx", "arguments": {**workbook, "output_path": output}}}
    cp = subprocess.run(
        [str(Path(command).resolve()), "mcp"], cwd=workspace,
        input=(json.dumps(req) + "\n").encode("ascii"), capture_output=True, timeout=30,
    )
    if cp.returncode:
        raise ValueError("Aria Code XLSX process failed; check the installed runtime and matching worker")
    try:
        response = json.loads(cp.stdout)
        if response.get("id") != 1:
            raise ValueError
        result = response["result"]
        payload = json.loads(result["content"][0]["text"])
    except (KeyError, ValueError, IndexError, AttributeError, TypeError):
        raise ValueError("Aria Code did not return an XLSX tool result; check the runtime version") from None
    if result.get("isError") or payload.get("success") is not True:
        detail = str(payload.get("error", "check the installed runtime and matching worker"))
        raise ValueError("Aria Code XLSX export failed: " + " ".join(detail.split())[:500])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "export"):
        cmd = sub.add_parser(action)
        cmd.add_argument("--contract", required=True, help="Rate-card JSON in the current workspace")
        cmd.add_argument("--waybills", required=True, help="Waybill CSV/JSON in the current workspace")
        cmd.add_argument("--output", required=True, help="New .xlsx filename in the current workspace")
        if action == "export":
            cmd.add_argument("--approve", required=True, help="Exact digest from preview, after manual review")
            cmd.add_argument("--aria-runtime", help="Path to the installed Aria Code aria-runtime")
    args = parser.parse_args(argv)
    try:
        output = _output_name(args.output)
        workspace = Path.cwd().resolve()
        target = workspace / output
        if target.exists() or target.is_symlink():
            raise ValueError("Output already exists; choose a new filename")
        preview = _preview(workspace, args.contract, args.waybills, output)
        if args.action == "preview":
            print(json.dumps(preview, indent=2))
            return
        approval = preview["approval_sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", args.approve) or not hmac.compare_digest(args.approve, approval):
            raise ValueError("Approval does not match; preview and review the current inputs and output again")
        with tempfile.TemporaryDirectory(prefix=".erp-review-", dir=workspace) as temporary:
            staged = Path(temporary) / "report.xlsx"
            _render(args.aria_runtime, _workbook(preview["review"], approval), workspace,
                    str(staged.relative_to(workspace)))
            if not staged.is_file() or staged.is_symlink():
                raise ValueError("Aria Code did not create the staged workbook")
            staged.chmod(0o600)
            try:
                os.link(staged, target)
            except FileExistsError:
                raise ValueError("Output already exists; choose a new filename") from None
            except OSError:
                raise ValueError("Cannot publish safely; use a local filesystem that supports hard links") from None
        print(json.dumps({"output": output, "approval_sha256": approval, "exported": True}))
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        parser.exit(2, f"erp-freight-review: {exc}\n")


if __name__ == "__main__":
    main()
