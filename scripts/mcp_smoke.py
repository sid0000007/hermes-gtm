"""Start the MCP server exactly as Hermes does (command + args from Hermes' config) and call
its tools over stdio. Uses the test database so real CRM data is never touched."""
from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from daccotta.hermes_bridge import mcp_command


async def main(db_url: str) -> int:
    cmd, args = mcp_command()
    params = StdioServerParameters(command=cmd, args=args, env={**os.environ, "DATABASE_URL": db_url})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = sorted(t.name for t in (await session.list_tools()).tools)
            print("tools:", ", ".join(tools))

            async def call(name, **kw):
                res = await session.call_tool(name, kw)
                data = res.structured_content or json.loads(res.content[0].text)
                return data.get("result", data) if isinstance(data, dict) else data

            made = await call("lead_create", company_name="Smoke Test Co", website="smoke-test.example")
            print("lead_create:", {k: made[k] for k in ("created",)}, "id", made["lead"]["id"])
            print("stage_set:", await call("stage_set", lead_id=made["lead"]["id"], stage="qualified", reason="smoke"))
            print("pipeline_report:", await call("pipeline_report"))

            import csv, tempfile
            with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="") as f:
                csv.writer(f).writerows([["Company", "Website", "Industry", "Employees", "Full Name", "Title", "Email", "Notes"],
                                         ["Smoke Salon", "smoke-salon.example", "Salon", "12", "Asha K", "Owner",
                                          "asha@smoke-salon.example", "bookings by phone and whatsapp, manual"],
                                         ["Smoke Salon Pvt Ltd", "https://smoke-salon.example", "", "", "", "", "", ""]])
            pv = await call("import_preview", path=f.name)
            print("import_preview:", pv["rows"], "rows; mapping:", pv["mapping"])
            imp = await call("import_leads", path=f.name, save_mapping=False)
            print("import_leads:", {k: imp[k] for k in ("leads_created", "duplicate_rows_merged", "qualified")})
            print("top_leads:", [(l["company"]["name"], l["score"]) for l in (await call("top_leads", limit=3))["leads"]])
            os.unlink(f.name)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1])))
