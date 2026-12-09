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
