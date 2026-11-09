"""Use the same authenticated bridge from a shell without an MCP client."""
import argparse
import json
import os
import sys
import time
from pathlib import Path
from .client import BridgeClient


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("operation")
    parser.add_argument("--json", default="{}", help="JSON arguments, or @absolute-path to a JSON file")
    parser.add_argument("--wait", action="store_true", help="Poll an accepted job until terminal state")
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    raw = Path(args.json[1:]).read_text(encoding="utf-8") if args.json.startswith("@") else args.json
    client = BridgeClient(os.environ.get("PAINTER_MCP_SESSION"))
    values = json.loads(raw)
    if args.operation == "painter_window_capture":
        from substance_mcp_common.graphics_capture import call
        response = call("painter", client, args.operation, values)
    elif args.operation in {"painter_exchange_write", "painter_exchange_import"}:
        from substance_mcp_common.exchange_tools import call
        response = call("painter", client, args.operation, values)
    else:
        response = client.call(args.operation, values)
        if args.operation == "painter_capabilities":
            from substance_mcp_common.exchange_tools import add_capabilities
            response = add_capabilities("painter", response)
            from substance_mcp_common.graphics_capture import add_capabilities as capture_capabilities
            response = capture_capabilities("painter", response)
    print(json.dumps(response, ensure_ascii=False, indent=2))
    if response.get("status") not in {"success", "accepted"}:
        sys.exit(1)
    if args.wait and response.get("status") == "accepted":
        end = time.monotonic() + args.timeout
        while time.monotonic() < end:
            response = client.call("painter_job_get", {"job_id": response.get("job_id") or response.get("data", {}).get("job_id")})
            data = response.get("data", {})
            if response.get("status") != "success" or data.get("state") in {"succeeded", "failed", "cancelled", "outcome_unknown"}:
                print(json.dumps(response, ensure_ascii=False, indent=2))
                if response.get("status") != "success" or data.get("state") != "succeeded":
                    sys.exit(1)
                return
            time.sleep(0.25)
        print(json.dumps({"status": "poll_timeout", "message": "Job may still be running; query its ID."}))
        sys.exit(2)


if __name__ == "__main__":
    main()
