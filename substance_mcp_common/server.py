import asyncio
import json
import os
from .client import BridgeClient
from .protocol import core_tools, RESULT_SCHEMA
from .exchange_tools import tools as exchange_tools, call as exchange_call, add_capabilities
from .graphics_capture import tools as capture_tools, call as capture_call, add_capabilities as capture_capabilities


async def run_server(product, tools):
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import Tool, TextContent, CallToolResult, ToolAnnotations
    server = Server("substance-" + product + "-mcp-next")
    client = BridgeClient(product, os.environ.get(product.upper() + "_MCP_SESSION"))
    catalog = {}
    external_evidence = set()
    for descriptor in core_tools(product) + list(tools) + exchange_tools(product) + capture_tools(product):
        if descriptor["name"] in catalog:
            raise ValueError("Duplicate MCP operation: " + descriptor["name"])
        catalog[descriptor["name"]] = descriptor

    @server.list_tools()
    async def list_tools():
        return [Tool(name=name, description=item["description"], inputSchema=item["inputSchema"],
                     outputSchema=item.get("outputSchema", RESULT_SCHEMA),
                     annotations=ToolAnnotations(readOnlyHint=not item["mutates"], openWorldHint=False))
                for name, item in catalog.items()]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name not in catalog:
            raise ValueError("Unknown " + product + " operation.")
        if name == product + "_window_capture":
            result = await asyncio.to_thread(capture_call, product, client, name, arguments or {})
            if result.get("status") == "success":
                external_evidence.add(name)
        elif name in {product + "_exchange_write", product + "_exchange_import"}:
            result = await asyncio.to_thread(exchange_call, product, client, name, arguments or {})
            if result.get("status") == "success":
                external_evidence.add(name)
        else:
            result = await asyncio.to_thread(client.call, name, arguments or {})
            if name == product + "_capabilities":
                result = add_capabilities(product, result, external_evidence)
                result = capture_capabilities(product, result, external_evidence)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False))],
                              structuredContent=result, isError=result.get("status") not in {"success", "accepted"})

    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
