import asyncio
import json
import os
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, CallToolResult, ToolAnnotations
from painter_mcp_contract import tools
from .client import BridgeClient
from substance_mcp_common.exchange_tools import tools as exchange_tools, call as exchange_call, add_capabilities
from substance_mcp_common.protocol import RESULT_SCHEMA
from substance_mcp_common.graphics_capture import tools as capture_tools, call as capture_call, add_capabilities as capture_capabilities


async def run():
    server = Server("substance-painter-mcp-next")
    client = BridgeClient(os.environ.get("PAINTER_MCP_SESSION"))
    catalog = {item["name"]: item for item in tools() + exchange_tools("painter") + capture_tools("painter")}
    external_evidence = set()

    @server.list_tools()
    async def list_tools():
        return [Tool(name=name, description=item["description"], inputSchema=item["inputSchema"],
                     outputSchema=item.get("outputSchema", RESULT_SCHEMA),
                     annotations=ToolAnnotations(readOnlyHint=not item["mutates"], openWorldHint=False))
                for name, item in catalog.items()]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name not in catalog:
            raise ValueError("Unknown Painter tool.")
        if name == "painter_window_capture":
            result = await asyncio.to_thread(capture_call, "painter", client, name, arguments or {})
            if result.get("status") == "success":
                external_evidence.add(name)
        elif name in {"painter_exchange_write", "painter_exchange_import"}:
            result = await asyncio.to_thread(exchange_call, "painter", client, name, arguments or {})
            if result.get("status") == "success":
                external_evidence.add(name)
        else:
            result = await asyncio.to_thread(client.call, name, arguments or {})
            if name == "painter_capabilities":
                result = add_capabilities("painter", result, external_evidence)
                result = capture_capabilities("painter", result, external_evidence)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False))],
                              structuredContent=result, isError=result.get("status") not in {"success", "accepted"})

    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main():
    asyncio.run(run())


if __name__ == "__main__":
    main()
