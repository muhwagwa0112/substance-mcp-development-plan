"""Designer domain protocol. The common package owns transport and core tools."""
from substance_mcp_common.protocol import spec, REF, STRING, BOOL, OBJECT


def tools():
    from .domain import TOOLS
    return list(TOOLS)
