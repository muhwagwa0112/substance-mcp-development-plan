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
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    client = BridgeClient(product, os.environ.get(product.upper() + "_MCP_SESSION"))
    raw = Path(args.json[1:]).read_text(encoding="utf-8") if args.json.startswith("@") else args.json
    values = json.loads(raw)
    if args.operation == product + "_window_capture":
        from .graphics_capture import call
        result = call(product, client, args.operation, values)
    elif args.operation in {product + "_exchange_write", product + "_exchange_import"}:
        from .exchange_tools import call
        result = call(product, client, args.operation, values)
    else:
        result = client.call(args.operation, values)
        if args.operation == product + "_capabilities":
            from .exchange_tools import add_capabilities
            result = add_capabilities(product, result)
            from .graphics_capture import add_capabilities as capture_capabilities
            result = capture_capabilities(product, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") not in {"success", "accepted"}:
        sys.exit(1)
    if args.wait and result["status"] == "accepted":
        job_id, end = result["job_id"], time.monotonic() + args.timeout
        while time.monotonic() < end:
            result = client.call(product + "_job_get", {"job_id": job_id})
            job = result.get("data", {})
            if result.get("status") != "success" or job.get("state") not in {"queued", "running", "cancelling"}:
                print(json.dumps(result, ensure_ascii=False, indent=2))
                if result.get("status") != "success" or job.get("state") != "succeeded":
                    sys.exit(1)
                return
            time.sleep(.2)
        print(json.dumps({"status": "poll_timeout", "job_id": job_id, "message": "Read the existing job; do not resubmit."}))
        sys.exit(2)
