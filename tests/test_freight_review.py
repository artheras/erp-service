import csv
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from erp_service import freight_review as cli

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
RATE, WAYBILLS = "sample-rate-card.json", "contract-waybills.csv"
ARGS = ["--contract", RATE, "--waybills", WAYBILLS, "--output", "review.xlsx"]


@pytest.fixture(autouse=True)
def demo(tmp_path, monkeypatch):
    for name in (RATE, WAYBILLS):
        shutil.copyfile(EXAMPLES / name, tmp_path / name)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def preview(capsys):
    cli.main(["preview", *ARGS])
    return json.loads(capsys.readouterr().out)


def test_preview_then_export_preserves_exact_evidence(capsys, demo, monkeypatch):
    p = preview(capsys)
    assert not (demo / "review.xlsx").exists()
    assert p["review"]["data"]["counts"]["review_required"] == 1
    assert preview(capsys)["approval_sha256"] == p["approval_sha256"]

    def render(runtime, workbook, workspace, output):
        assert runtime == "local-worker"
        sheet, evidence = workbook["sheets"]
        assert all(c["format"] == "text" for c in sheet["columns"])
        first, _, no_match, overlap, _, expired = sheet["rows"]
        assert first[14:16] == ["32.5000", "4.0000"]
        assert first[18] == "/rates/0"
        assert all(row[14:16] == [None, None] for row in (no_match, overlap, expired))
        assert overlap[21] == "/rates/1, /rates/2"
        assert dict(evidence["rows"])["Review approval"] == p["approval_sha256"]
        (workspace / output).write_bytes(b"mock workbook")

    monkeypatch.setattr(cli, "_render", render)
    cli.main(["export", *ARGS, "--approve", p["approval_sha256"], "--aria-runtime", "local-worker"])
    assert json.loads(capsys.readouterr().out)["exported"]
    assert (demo / "review.xlsx").read_bytes() == b"mock workbook"
    assert not list(demo.glob(".erp-review-*"))
    with pytest.raises(SystemExit):
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"]])
    assert (demo / "review.xlsx").read_bytes() == b"mock workbook"


@pytest.mark.parametrize("change", ["contract", "waybill", "output", "approval"])
def test_mismatched_confirmation_never_calls_writer(change, capsys, demo, monkeypatch):
    p = preview(capsys)
    args = ARGS.copy()
    token = p["approval_sha256"]
    if change in {"contract", "waybill"}:
        path = demo / (RATE if change == "contract" else WAYBILLS)
        path.write_bytes(path.read_bytes().replace(b"Parcel A", b"Parcel Z", 1))
    elif change == "output":
        args[-1] = "other.xlsx"
    else:
        token = "wrong"

    def called(*_):
        pytest.fail("writer was called without matching approval")

    monkeypatch.setattr(cli, "_render", called)
    with pytest.raises(SystemExit, match="2"):
        cli.main(["export", *args, "--approve", token])
    assert "preview and review" in capsys.readouterr().err
    assert not list(demo.glob("*.xlsx"))


def test_existing_concurrent_target_is_never_overwritten(capsys, demo, monkeypatch):
    p = preview(capsys)

    def render(runtime, workbook, workspace, output):
        (workspace / output).write_bytes(b"mock workbook")
        (workspace / "review.xlsx").write_bytes(b"other process")

    monkeypatch.setattr(cli, "_render", render)
    with pytest.raises(SystemExit):
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"]])
    assert (demo / "review.xlsx").read_bytes() == b"other process"
    assert not list(demo.glob(".erp-review-*"))


def test_writer_failure_leaves_no_artifact(capsys, demo, monkeypatch):
    p = preview(capsys)

    def render(runtime, workbook, workspace, output):
        (workspace / output).write_bytes(b"partial")
        raise ValueError("writer failure")

    monkeypatch.setattr(cli, "_render", render)
    with pytest.raises(SystemExit):
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"]])
    assert not (demo / "review.xlsx").exists()
    assert not list(demo.glob(".erp-review-*"))


@pytest.mark.parametrize("name", ["../review.xlsx", "folder/review.xlsx", "CON.xlsx", "review.csv"])
def test_reject_unsafe_output(name, capsys):
    with pytest.raises(SystemExit):
        cli.main(["preview", *ARGS[:-1], name])
    assert "new simple .xlsx filename" in capsys.readouterr().err


@pytest.mark.skipif(not os.getenv("ERP_TEST_ARIA_RUNTIME"), reason="requires matching Aria Code runtime and Rust worker")
def test_installed_cli_exports_real_replayable_workbook(demo):
    runtime = os.environ["ERP_TEST_ARIA_RUNTIME"]
    # A formula-shaped waybill ID must remain text in the real workbook.
    bill = demo / WAYBILLS
    bill.write_bytes(bill.read_bytes().replace(b"DEMO-001", b"=1+1", 1))

    def run(*args):
        return subprocess.run([sys.executable, "-m", "erp_service.freight_review", *args],
                              check=True, capture_output=True, encoding="utf-8", timeout=40)

    p = json.loads(run("preview", *ARGS).stdout)
    run("export", *ARGS, "--approve", p["approval_sha256"], "--aria-runtime", runtime)
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(demo / "review.xlsx") as archive:
        def cells(number):
            xml = ET.fromstring(archive.read(f"xl/worksheets/sheet{number}.xml"))
            assert not xml.findall(".//x:f", ns)
            return {c.attrib["r"]: c.findtext("x:is/x:t", namespaces=ns)
                    for c in xml.findall(".//x:c", ns)}

        rows, evidence = cells(1), cells(2)

    with bill.open(encoding="utf-8", newline="") as f:
        waybills = list(csv.DictReader(f))
    raw_contract = (demo / RATE).read_bytes()
    rates = json.loads(raw_contract)["rates"]
    assert rows["A2"] == "=1+1"
    assert rows["P2"] == "4.0000"
    assert p["approval_sha256"] in evidence.values()
    assert hashlib.sha256(raw_contract).hexdigest() in evidence.values()
    assert hashlib.sha256(bill.read_bytes()).hexdigest() in evidence.values()
    for row in range(2, 8):
        pointer = rows.get(f"S{row}")
        if not pointer:
            assert rows.get(f"O{row}") is None and rows.get(f"P{row}") is None
            continue
        waybill = waybills[int(rows[f"B{row}"]) - 1]
        tariff = rates[int(pointer.split("/")[-1])]
        expected = (Decimal(tariff["base_amount"])
                    + Decimal(tariff["per_billed_kg"]) * Decimal(waybill["billed_weight_kg"])
                    + Decimal(tariff["fixed_surcharge"]))
        assert Decimal(rows[f"O{row}"]) == expected
        assert Decimal(rows[f"P{row}"]) == Decimal(waybill["total_cost"]) - expected
