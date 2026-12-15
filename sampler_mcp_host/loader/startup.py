"""Pass this fixed file to Sampler --run-script for first activation."""
from pathlib import Path
import sys

_plugin_root = Path(__file__).resolve().parent
if not (_plugin_root / "sampler_mcp_host").is_dir():
    _plugin_root = Path(__file__).resolve().parents[2]
if str(_plugin_root) not in sys.path:
    sys.path.insert(0, str(_plugin_root))

from sampler_mcp_host import phases
phases.configure(_plugin_root)
phases.record("loader.entry", source="bootstrap")
phases.record("native.module_import.begin")
import substance_sampler
phases.record("native.module_import.end")


def initialize():
    # --run-script starts only the transport. QML type registration belongs to
    # the installed UI plugin loader, not the early application bootstrap.
    phases.record("scheduler.callback.enter", source="bootstrap")
    from sampler_mcp_host.startup import request_start
    return request_start(register_qml=False, source="bootstrap")


phases.record("native.run_in_main_thread.begin", source="bootstrap")
substance_sampler.run_in_main_thread(initialize)
phases.record("native.run_in_main_thread.end", source="bootstrap")
