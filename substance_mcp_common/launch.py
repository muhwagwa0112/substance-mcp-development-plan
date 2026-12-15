"""Launch the installed host plugin without changing global environment state."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from .client import BridgeClient
from .install import documents_folder, sampler_plugin_root
from .native_processes import find_native_processes
from .session import PRODUCTS


def launch(product):
    if product not in {"sampler", "designer"}:
        raise ValueError("The Painter launch remains owned by its existing integration.")
    try:
        live = BridgeClient(product).discover()
        return {"product": product, "already_connected": True, "session": live["session_id"], "pid": live["pid"]}
    except ConnectionError as exc:
        if "Multiple sessions" in str(exc):
            raise
    application = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Adobe" / ("Adobe Substance 3D " + product.title())
    executable = application / PRODUCTS[product]
    pids, unverified = find_native_processes(executable)
    if pids or unverified:
        result = {"product": product, "already_running": True if pids else None,
                  "pids": pids, "connected": False, "launch_requested": False,
                  "next": "Inspect the existing " + product + " application/processes and bridge session before launching again."}
        if len(pids) == 1 and not unverified:
            result["pid"] = pids[0]
        if unverified:
            result["unverified_processes"] = unverified
            result["launch_blocked"] = True
            result["reason"] = ("Same-name native processes could not be verified against the exact executable image path "
                                "or confirmed alive (for example, access was denied). Launch blocked to avoid an instance collision.")
        return result
    if not executable.is_file():
        raise FileNotFoundError(executable)
    documents = documents_folder() / "Adobe" / ("Adobe Substance 3D " + product.title())
    env, args = os.environ.copy(), [str(executable)]
    if product == "designer":
        plugins = documents / "python" / "sduserplugins"
        if not (plugins / "substance_designer_mcp_next" / "mcp-next-install.json").is_file():
            raise FileNotFoundError("Install Designer MCP Next before launching.")
        key = "SBS_DESIGNER_PYTHON_PATH"
        env[key] = str(plugins) + (os.pathsep + env[key] if env.get(key) else "")
    else:
        bootstrap = sampler_plugin_root() / "bootstrap.py"
        if not bootstrap.is_file():
            raise FileNotFoundError("Install Sampler MCP Next before launching.")
        settings = bootstrap.with_name("config.json")
        if settings.is_file() and not json.loads(settings.read_text(encoding="utf-8")).get("enabled", False):
            raise RuntimeError("Sampler MCP Next is disabled. Preserve that setting until its startup issue is resolved.")
        args.extend(["--run-script", str(bootstrap)])
    process = subprocess.Popen(args, env=env, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"product": product, "pid": process.pid, "launch_requested": True, "connected": False,
            "next": "Read " + product + "_status after the native application has started."}


def main(product):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Launch the installed independent " + product + " MCP plugin.")
    parser.parse_args()
    print(json.dumps(launch(product), ensure_ascii=False, indent=2))
