import argparse
import json
import os
from pathlib import Path
import sys
import time
from .client import BridgeClient


def main(product):
    # Windows pipe encoding can otherwise be cp949 even for native Unicode
    # names. Configure this CLI process only; do not change system settings.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("operation")
    parser.add_argument("--json", default="{}")
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--timeout", type=float, default=120, help="Total wait budget in seconds.")
    parser.add_argument("--rpc-timeout", type=float, default=30, help="Per-RPC timeout in seconds (bounded by remaining budget).")
    args = parser.parse_args()
    session_env = os.environ.get(product.upper() + "_MCP_SESSION")
    client = BridgeClient(product, session_env)
    raw = Path(args.json[1:]).read_text(encoding="utf-8") if args.json.startswith("@") else args.json
    values = json.loads(raw)
    total_deadline = time.monotonic() + max(0.1, args.timeout)
    initial_rpc_timeout = min(max(0.1, args.rpc_timeout), max(0.1, args.timeout))
    if args.operation == product + "_window_capture":
        from .graphics_capture import call
        result = call(product, client, args.operation, values)
    elif args.operation in {product + "_exchange_write", product + "_exchange_import"}:
        from .exchange_tools import call
        result = call(product, client, args.operation, values)
    else:
        result = client.call(args.operation, values, timeout=initial_rpc_timeout, deadline_monotonic=total_deadline)
        if args.operation == product + "_capabilities":
            from .exchange_tools import add_capabilities
            result = add_capabilities(product, result)
            from .graphics_capture import add_capabilities as capture_capabilities
            result = capture_capabilities(product, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") not in {"success", "accepted"}:
        sys.exit(1)
    if args.wait and result["status"] == "accepted":
        job_id = result.get("job_id") or (result.get("data") or {}).get("job_id")
        request_id = result.get("request_id")
        while True:
            remaining = total_deadline - time.monotonic()
            if remaining <= 0:
                break
            poll_timeout = min(max(0.1, args.rpc_timeout), remaining)
            poll = client.call(product + "_job_get", {"job_id": job_id}, timeout=poll_timeout, deadline_monotonic=total_deadline)
            job = poll.get("data", {})
            if poll.get("status") != "success" or job.get("state") not in {"queued", "running", "cancelling"}:
                print(json.dumps(poll, ensure_ascii=False, indent=2))
                if poll.get("status") != "success" or job.get("state") != "succeeded":
                    sys.exit(1)
                return
            sleep_for = min(0.2, max(0.0, total_deadline - time.monotonic()))
            if sleep_for > 0:
                time.sleep(sleep_for)
        print(json.dumps({
            "status": "poll_timeout",
            "product": product,
            "session": session_env,
            "request_id": request_id,
            "job_id": job_id,
            "changes_applied": "unknown",
            "message": "Read the existing job; do not resubmit.",
        }, ensure_ascii=False, indent=2))
        sys.exit(2)
