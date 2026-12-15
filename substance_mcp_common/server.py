import asyncio
import json
import os
from .build_info import package_build_info, verify_runtime_pair
from .client import BridgeClient
from .exchange_tools import add_capabilities, call as exchange_call, tools as exchange_tools
from .graphics_capture import add_capabilities as capture_capabilities, call as capture_call, tools as capture_tools
from .protocol import RESULT_SCHEMA, core_tools
from .validation import audit_schema_keywords


def build_catalog(product, tools):
    """Build deterministic tool catalog verifying uniqueness and supported schema keywords (R08)."""
    catalog = {}
    for descriptor in core_tools(product) + list(tools) + exchange_tools(product) + capture_tools(product):
        name = descriptor["name"]
        if name in catalog:
            raise ValueError("Duplicate MCP operation: " + name)
        unsupported = audit_schema_keywords(descriptor.get("inputSchema", {}))
        if unsupported:
            raise ValueError(f"Unsupported schema keywords in {name}: {unsupported}")
        catalog[name] = descriptor
    return catalog


async def run_server(product, tools):
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
    server = Server("substance-" + product + "-mcp-next")
    client = BridgeClient(product, os.environ.get(product.upper() + "_MCP_SESSION"))
    catalog = build_catalog(product, tools)
    host_descriptors = [d for d in core_tools(product) + list(tools)]
    external_build = package_build_info(product, descriptors=host_descriptors)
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
                if result.get("status") == "success" and isinstance(result.get("data"), dict):
                    host_build = result["data"].get("build_info")
                    result["data"]["runtime_pair"] = verify_runtime_pair(external_build, host_build)
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False, allow_nan=False))],
                              structuredContent=result, isError=result.get("status") not in {"success", "accepted"})

    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
