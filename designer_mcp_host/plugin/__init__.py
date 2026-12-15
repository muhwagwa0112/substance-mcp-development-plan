"""Plugin-manager entry, copied by the product installer into sduserplugins.

The installer must make designer_mcp_host, designer_mcp_contract and
substance_mcp_common importable in Designer's embedded interpreter.
"""


def initializeSDPlugin():
    from designer_mcp_host import start
    return start()


def uninitializeSDPlugin():
    from designer_mcp_host import stop
    stop()
