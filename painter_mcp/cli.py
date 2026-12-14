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
    parser.add_argument("--timeout", type=float, default=120, help="Total wait budget in seconds")
    parser.add_argument("--rpc-timeout", type=float, default=30, help="Per-RPC timeout in seconds (bounded by remaining budget)")
    args = parser.parse_args()
    raw = Path(args.json[1:]).read_text(encoding="utf-8") if args.json.startswith("@") else args.json
    session_env = os.environ.get("PAINTER_MCP_SESSION")
    client = BridgeClient(session_env)
    values = json.loads(raw)
    total_deadline = time.monotonic() + max(0.1, args.timeout)
    initial_rpc_timeout = min(max(0.1, args.rpc_timeout), max(0.1, args.timeout))
    if args.operation == "painter_window_capture":
        from substance_mcp_common.graphics_capture import call
        response = call("painter", client, args.operation, values)
    elif args.operation in {"painter_exchange_write", "painter_exchange_import"}:
        from substance_mcp_common.exchange_tools import call
        response = call("painter", client, args.operation, values)
    else:
        response = client.call(args.operation, values, timeout=initial_rpc_timeout, deadline_monotonic=total_deadline)
        if args.operation == "painter_capabilities":
            from substance_mcp_common.exchange_tools import add_capabilities
            response = add_capabilities("painter", response)
            from substance_mcp_common.graphics_capture import add_capabilities as capture_capabilities
            response = capture_capabilities("painter", response)
    print(json.dumps(response, ensure_ascii=False, indent=2))
    if response.get("status") not in {"success", "accepted"}:
        sys.exit(1)
    if args.wait and response.get("status") == "accepted":
        job_id = response.get("job_id") or (response.get("data") or {}).get("job_id")
        request_id = response.get("request_id")
        while True:
            remaining = total_deadline - time.monotonic()
            if remaining <= 0:
                break
            poll_timeout = min(max(0.1, args.rpc_timeout), remaining)
            poll = client.call("painter_job_get", {"job_id": job_id}, timeout=poll_timeout, deadline_monotonic=total_deadline)
            data = poll.get("data", {})
            if poll.get("status") != "success" or data.get("state") in {"succeeded", "failed", "cancelled", "outcome_unknown"}:
                print(json.dumps(poll, ensure_ascii=False, indent=2))
                if poll.get("status") != "success" or data.get("state") != "succeeded":
                    sys.exit(1)
                return
            sleep_for = min(0.25, max(0.0, total_deadline - time.monotonic()))
            if sleep_for > 0:
                time.sleep(sleep_for)
        print(json.dumps({
            "status": "poll_timeout",
            "product": "painter",
            "session": session_env,
            "request_id": request_id,
            "job_id": job_id,
            "changes_applied": "unknown",
            "message": "Job may still be running; query its ID without resubmitting.",
        }, ensure_ascii=False, indent=2))
        sys.exit(2)


if __name__ == "__main__":
    main()
