# erp-service

Standalone Warehouse ERP & Logistics analysis service and MCP server extracted from `aria-code`.

## Features

- **Read-only Warehouse ERP Client** (`erp_service.client.WarehouseERPClient`) for fetching connectors, inbounds, SKUs, and storage locations.
- **5-Agent Warehouse Analysis Team** (`erp_service.agents.workflow.run_warehouse_analysis`):
  - `warehouse_logistics_cost`
  - `warehouse_fulfillment_leadtime`
  - `warehouse_inventory_health`
  - `warehouse_inbound_exceptions`
  - `warehouse_logistics_sync`
- **MCP Server (`erp-service-mcp`)**: Exposes `erp.warehouse.analyze`, `erp.warehouse.snapshot`, `erp.inventory.plan`, `erp.carriers.score`, and `erp.freight.audit` over stdio JSON-RPC 2.0 for `aria-code`.

## Verifiable receipts

Successful read-only MCP tool results include a top-level `receipt` object with
`schema_version` (`service.receipt.v1`), `service`, `tool`, `generated_at`,
`canonical_payload_sha256`, `input_sha256`, and `read_only: true`.
`canonical_payload_sha256` is the SHA-256 of the canonical JSON form (sorted
keys, compact separators, UTF-8) of every other top-level field of the result.
`erp_service.receipt.verify_receipt(result)` recomputes that hash and returns
`False` if any output field changed. Existing result fields are preserved.
Receipts are attached at the MCP boundary, so library callers and the local
freight-review `approval_sha256` stay unchanged. A receipt shows that an output
is unchanged; it does not authenticate the upstream ERP, file, or caller-supplied
data. Failed tool results (`success: false`) are returned without a receipt.

## Installation & Testing

```bash
pip install -e .
pytest -q
```

## Connecting from `aria-code`

Add the server to your `.mcp.json` or `~/.aria/mcp.json`:

```json
{
  "mcpServers": {
    "erp-service": {
      "command": "erp-service-mcp",
      "env": {
        "WAREHOUSE_ERP_BASE_URL": "https://erp.example.com",
        "WAREHOUSE_ERP_TOKEN": "..."
      }
    }
  }
}
```

## Try a freight audit without an ERP account

Launch `erp-service-mcp`, send an MCP `initialize` request, then call
`erp.freight.audit` from your MCP client with
`{"file_path":"/absolute/path/to/erp-service/examples/waybills.csv"}`.
The synthetic file produces total spend of 250.00 in the source units, 50%
on-time across the two known delivery outcomes (one unknown), and one billing
weight anomaly (DEMO-001). The anomaly is a prompt to check the contract or
dimensional weight, not proof of overcharging.

Supply either `waybills` or a CSV/JSON `file_path`. Use a single currency per
input; the service does not do FX conversion. `total_cost` is required and
must be finite and non-negative; use zero only for an explicitly free
shipment. Omitting delivery status excludes that row from the on-time
denominator. Unknown nonblank statuses and malformed costs or weights stop the
audit with the input row and field rather than being treated as late or zero.

### Compare freight to a local contract rate card

`erp.freight.reconcile_contract` is a separate read-only local stdio tool; the existing `erp.freight.audit` remains the spend and anomaly summary. Both files are resolved inside the MCP server’s working directory. From an installed checkout:

```sh
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"erp.freight.reconcile_contract","arguments":{"contract_file":"examples/sample-rate-card.json","file_path":"examples/contract-waybills.csv"}}}' | erp-service-mcp
```

A versioned JSON rate card provides an exact carrier, service, lane, currency and billed weight unit match. Its dates cover an inclusive `effective_from` and exclusive `effective_to`; the waybill supplies its service date explicitly. Expected freight is base price plus rate per billed kg × billed kg plus the declared fixed surcharge. The comparison uses exact decimals and preserves separate currencies, with no inferred rates, weights, taxes, or FX. Unmatched, inactive, and overlapping rate rules are reported without an expected charge.

Each result carries the waybill row, tariff JSON pointer for a unique match, contract version, and fingerprints for both inputs. A difference beyond the supplied tolerance is a review lead, not a finding of overcharging or an instruction to pay. The synthetic example produces one +GBP 4 review lead, two within tolerance, and three unresolved rows with different reasons (no match, overlapping rates, and no active rate). The tool does not contact carriers, change ERP records, or pay invoices. It is not exposed over Streamable HTTP.

### Local freight review and Excel

Install this package and a matching pair of Aria Code's `aria-runtime` and
`aria-native` binaries with Rust XLSX export support. In a local folder
containing the two input files, run:

```sh
erp-freight-review preview --contract sample-rate-card.json --waybills contract-waybills.csv --output review.xlsx
# Review the rows, then copy approval_sha256 from the preview:
erp-freight-review export --contract sample-rate-card.json --waybills contract-waybills.csv --output review.xlsx --approve <approval_sha256> --aria-runtime /path/to/aria-runtime
```

Export recomputes the preview and refuses changed inputs or an existing output.
Before the workbook is delivered, export also checks it: if any amount cell is
stored as an Excel number, or any sheet contains a formula, the export fails
and no output file is left behind. That check rejects older Go writers such as
the installed Aria 0.171.0, which do not honor the requested text format.
The workbook contains source fingerprints, record numbers, rate-card pointers,
and exact decimal values as text. Rows without one active rate remain unpriced.
This local workflow does not call a model, upload reports, or initiate payment.
