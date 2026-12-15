"""Install only Designer's independent MCP host and optional Codex entry."""
import json
from substance_mcp_common.install import installer_main

LOADER_TOP = '''from pathlib import Path
import sys

_root = str(Path(__file__).resolve().parent)
if _root not in sys.path:
    sys.path.insert(0, _root)

def initializeSDPlugin():
    import designer_mcp_host
    return designer_mcp_host.start()

def uninitializeSDPlugin():
    import designer_mcp_host
    designer_mcp_host.stop()
'''

# Designer 16.x package-format plugins (with pluginInfo.json) add the plugin
# root folder itself to sys.path and import `<plugin_folder_name>`, which
# resolves `<plugin_root>/<plugin_folder_name>/__init__.py`.
LOADER_PACKAGE = '''from pathlib import Path
import sys

_root = str(Path(__file__).resolve().parent.parent)
if _root not in sys.path:
    sys.path.insert(0, _root)

def initializeSDPlugin():
    import designer_mcp_host
    return designer_mcp_host.start()

def uninitializeSDPlugin():
    import designer_mcp_host
    designer_mcp_host.stop()
'''


def loader_files():
    return {
        "__init__.py": LOADER_TOP,
        "substance_designer_mcp_next/__init__.py": LOADER_PACKAGE,
        "pluginInfo.json": json.dumps({
            "metadata_format_version": "1",
            "name": "Substance Designer MCP Next",
            "version": "0.1.0",
            "author": "MCP Next",
            "min_designer_version": "16.0.7",
            "platform": "any",
        }, indent=2),
    }


def main():
    installer_main("designer", loader_files())


if __name__ == "__main__":
    main()
