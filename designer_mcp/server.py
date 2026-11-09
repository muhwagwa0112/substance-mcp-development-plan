import asyncio
from designer_mcp_contract import tools
from substance_mcp_common.server import run_server

TOOLS = tools()


def main():
    asyncio.run(run_server("designer", TOOLS))


if __name__ == "__main__":
    main()
