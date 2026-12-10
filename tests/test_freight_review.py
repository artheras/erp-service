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
from xml.sax.saxutils import escape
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


def _col_letters(index):
    letters = ""
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def fake_workbook(path, sheets, formula_at=None):
    """Write a minimal xlsx. Cell specs: ("text", v) inline string, ("shared", v), ("number", v), None blank."""
    shared = []
    workbook_sheets, rels, files = [], [], {}
    for n, (name, rows) in enumerate(sheets, start=1):
        xml = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
        for r, row in enumerate(rows, start=1):
            xml.append(f'<row r="{r}">')
            for c, spec in enumerate(row, start=1):
                ref = f"{_col_letters(c)}{r}"
                if spec is None:
                    xml.append(f'<c r="{ref}" s="42"/>')
                    continue
                kind, value = spec
                if formula_at == (name, ref):
                    xml.append(f'<c r="{ref}"><f>{escape(value.lstrip("="))}</f></c>')
                elif kind == "text":
                    xml.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(value)}</t></is></c>')
                elif kind == "shared":
                    shared.append(value)
                    xml.append(f'<c r="{ref}" t="s"><v>{len(shared) - 1}</v></c>')
                else:
                    xml.append(f'<c r="{ref}"><v>{escape(value)}</v></c>')
            xml.append("</row>")
        xml.append("</sheetData></worksheet>")
        files[f"xl/worksheets/sheet{n}.xml"] = "".join(xml)
        workbook_sheets.append(f'<sheet name="{escape(name)}" sheetId="{n}" r:id="rId{n}"/>')
        rels.append(f'<Relationship Id="rId{n}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{n}.xml"/>')
    files["xl/workbook.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
        + "".join(workbook_sheets) + "</sheets></workbook>")
    files["xl/_rels/workbook.xml.rels"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rels) + "</Relationships>")
    if shared:
        files["xl/sharedStrings.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + "".join(f"<si><t>{escape(v)}</t></si>" for v in shared) + "</sst>")
    with ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)


def review_rows(amount_kind="text", waybill="DEMO-001"):
    header = [("text", h) for h in cli.COLUMNS]
    priced = {"Waybill": waybill, "Input record": "1", "Billed weight": "10.25", "Billed amount": "36.50",
              "Base": "12.00", "Per billed kg": "2.00", "Fixed surcharge": "0", "Expected amount": "32.5000",
              "Difference": "4.0000", "Tolerance": "0.05", "Status": "review_required"}
    unpriced = {"Waybill": "DEMO-003", "Input record": "3", "Billed weight": "10.00",
                "Billed amount": "40.00", "Status": "unmatched_rate"}
    rows = [header]
    for record in (priced, unpriced):
        row = []
        for h in cli.COLUMNS:
            if h not in record:
                row.append(None)
            elif h in cli.AMOUNT_COLUMNS:
                row.append((amount_kind, record[h]))
            else:
                row.append(("text", record[h]))
        rows.append(row)
    return rows


def fake_writer(amount_kind="text", formula_at=None, evidence_formula=False):
    def render(runtime, workbook, workspace, output):
        sheets = [("Freight review", review_rows(amount_kind)),
                  ("Review evidence", [[("text", "Field"), ("text", "Value")],
                                       [("text", "Review approval"), ("text", "0" * 64)]])]
        target = formula_at
        if evidence_formula:
            target = ("Review evidence", "B2")
        fake_workbook(workspace / output, sheets, formula_at=target)
    return render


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
        fake_writer()(runtime, workbook, workspace, output)

    monkeypatch.setattr(cli, "_render", render)
    cli.main(["export", *ARGS, "--approve", p["approval_sha256"], "--aria-runtime", "local-worker"])
    assert json.loads(capsys.readouterr().out)["exported"]
    delivered = (demo / "review.xlsx").read_bytes()
    assert delivered[:2] == b"PK"
    assert not list(demo.glob(".erp-review-*"))
    with pytest.raises(SystemExit):
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"]])
    assert (demo / "review.xlsx").read_bytes() == delivered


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
        fake_writer()(runtime, workbook, workspace, output)
        (workspace / "review.xlsx").write_bytes(b"other process")

    monkeypatch.setattr(cli, "_render", render)
    with pytest.raises(SystemExit):
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"]])
    assert (demo / "review.xlsx").read_bytes() == b"other process"
    assert not list(demo.glob(".erp-review-*"))


@pytest.mark.parametrize("amount_kind", ["text", "shared"])
def test_text_amounts_are_delivered(amount_kind, capsys, demo, monkeypatch):
    p = preview(capsys)
    monkeypatch.setattr(cli, "_render", fake_writer(amount_kind))
    cli.main(["export", *ARGS, "--approve", p["approval_sha256"], "--aria-runtime", "local-worker"])
    assert json.loads(capsys.readouterr().out)["exported"] is True
    assert (demo / "review.xlsx").is_file()
    assert not list(demo.glob(".erp-review-*"))


def test_numeric_amount_cells_are_refused_and_not_delivered(capsys, demo, monkeypatch):
    p = preview(capsys)
    monkeypatch.setattr(cli, "_render", fake_writer("number"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"], "--aria-runtime", "local-worker"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "not delivered" in err
    assert "amount cells are stored as Excel numbers, not exact text" in err
    assert "Rust XLSX writer" in err and "aria-runtime and aria-native" in err
    assert "0.171.0" in err
    assert not (demo / "review.xlsx").exists()
    assert not list(demo.glob(".erp-review-*"))


@pytest.mark.parametrize("where", ["review", "evidence"])
def test_formula_cells_are_refused_and_not_delivered(where, capsys, demo, monkeypatch):
    p = preview(capsys)
    if where == "review":
        monkeypatch.setattr(cli, "_render", fake_writer("text", formula_at=("Freight review", "A2")))
    else:
        monkeypatch.setattr(cli, "_render", fake_writer("text", evidence_formula=True))
    with pytest.raises(SystemExit) as exc:
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"], "--aria-runtime", "local-worker"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "not delivered" in err and "it contains Excel formulas" in err
    assert "Rust XLSX writer" in err
    assert not (demo / "review.xlsx").exists()
    assert not list(demo.glob(".erp-review-*"))


def test_unreadable_workbook_is_refused(capsys, demo, monkeypatch):
    p = preview(capsys)

    def render(runtime, workbook, workspace, output):
        (workspace / output).write_bytes(b"not a zip")

    monkeypatch.setattr(cli, "_render", render)
    with pytest.raises(SystemExit) as exc:
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"], "--aria-runtime", "local-worker"])
    assert exc.value.code == 2
    assert "could not be checked and was not delivered" in capsys.readouterr().err
    assert not (demo / "review.xlsx").exists()


def test_rejected_workbook_leaves_a_file_created_meanwhile_untouched(capsys, demo, monkeypatch):
    p = preview(capsys)

    def render(runtime, workbook, workspace, output):
        fake_writer("number")(runtime, workbook, workspace, output)
        (workspace / "review.xlsx").write_bytes(b"other process")

    monkeypatch.setattr(cli, "_render", render)
    with pytest.raises(SystemExit) as exc:
        cli.main(["export", *ARGS, "--approve", p["approval_sha256"], "--aria-runtime", "local-worker"])
    assert exc.value.code == 2
    assert "not delivered" in capsys.readouterr().err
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
