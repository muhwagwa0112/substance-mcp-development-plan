import asyncio
import json
import os
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, CallToolResult, ToolAnnotations
from painter_mcp_contract import tools
from .client import BridgeClient
from substance_mcp_common.build_info import package_build_info, verify_runtime_pair
from substance_mcp_common.exchange_tools import tools as exchange_tools, call as exchange_call, add_capabilities
from substance_mcp_common.protocol import RESULT_SCHEMA
from substance_mcp_common.graphics_capture import tools as capture_tools, call as capture_call, add_capabilities as capture_capabilities
from substance_mcp_common.validation import audit_schema_keywords


def build_catalog():
    catalog = {}
    for item in tools() + exchange_tools("painter") + capture_tools("painter"):
        name = item["name"]
        if name in catalog:
            raise ValueError("Duplicate Painter MCP operation: " + name)
        unsupported = audit_schema_keywords(item.get("inputSchema", {}))
        if unsupported:
            raise ValueError(f"Unsupported schema keywords in {name}: {unsupported}")
        catalog[name] = item
    return catalog


async def run():
    server = Server("substance-painter-mcp-next")
    client = BridgeClient(os.environ.get("PAINTER_MCP_SESSION"))
    catalog = build_catalog()
    external_build = package_build_info("painter", descriptors=tools())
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
                if result.get("status") == "success" and isinstance(result.get("data"), dict):
                    result["data"]["runtime_pair"] = verify_runtime_pair(external_build, result["data"].get("build_info"))
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False))],
                              structuredContent=result, isError=result.get("status") not in {"success", "accepted"})

    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main():
    asyncio.run(run())


if __name__ == "__main__":
    main()
