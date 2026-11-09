"""One fixed reload entry, including migration from older product roots."""
import importlib
import sys


def install_reload_entrypoint():
    # An older root can still call its old static reload loop once. Its new
    # Adapter installs this entry so the next named reload also refreshes root.
    root = sys.modules.get("designer_mcp_host")
    if root is not None:
        root.reload_installed = reload_installed


def reload_installed():
    root = importlib.import_module("designer_mcp_host")
    root.stop()
    importlib.invalidate_caches()
    root = importlib.reload(root)
    return root._reload_dependencies_and_start()
