"""External-process, exact-window Windows Graphics Capture. No Adobe imports."""
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

from .errors import PreconditionError
from .protocol import spec, STRING, BOOL
from .validation import validate


def tools(product):
    return [spec(product + "_window_capture",
        "Save a real GPU frame of this connected host's own main window using Windows Graphics Capture. "
        "Pins the native HWND/PID/session/document and rejects changes before publication. "
        "OS capture border and access restrictions remain enabled. Other overlapping windows are excluded. "
        "This is a window frame, not proof of renderer completion or color accuracy. Explicit diagnostic:true avoids native RPC for an unresponsive host, using its discovered verified process's unique visible main window; document/revision are then unknown.",
        {"path": STRING, "overwrite": BOOL, "diagnostic": BOOL,
         "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 30}}, ["path"],
        mutates=True, requires_project=False)]


def add_capabilities(product, result, observed=()):
    if result.get("status") == "success":
        data = result.setdefault("data", {})
        data.setdefault("operations", []).extend({"id": item["name"], "route": "external_windows_graphics_capture",
            "implementation_state": "implemented", "runtime_state": "observed_success" if item["name"] in observed else "unprobed",
            "mutates": True, "input_schema": item["inputSchema"]} for item in tools(product))
        data["window_capture"] = {"target": "connected_host_own_hwnd", "capture_border": True,
            "renderer_completion_established": False, "runtime_evidence_scope": "this_external_process"}
    return result


def _window_owner(hwnd, pid):
    if os.name != "nt":
        raise PreconditionError("window_capture_platform", "Windows Graphics Capture requires Windows.")
    user = ctypes.WinDLL("user32", use_last_error=True)
    for name in ("IsWindow", "IsWindowVisible", "IsIconic"):
        getattr(user, name).argtypes = [wintypes.HWND]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    owner = wintypes.DWORD()
    user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    if not user.IsWindow(hwnd) or not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd) or owner.value != pid:
        raise PreconditionError("capture_target_changed", "The connected host's visible window identity is no longer valid.")


def _evaluate_capture_evidence(before, after, diagnostic):
    """Separate window identity, document generation, content observation, and render completion (R07)."""
    if diagnostic:
        return {
            "window_identity_verified": True,
            "document_generation_verified": False,
            "content_observation_verified": False,
            "renderer_completion_established": False,
            "comparison_eligible": False,
            "evidence_role": "diagnostic_reference_only",
            "ineligible_reasons": ["diagnostic_mode"],
        }
    reasons = []
    doc_verified = (
        before.get("session") == after.get("session")
        and before.get("document") == after.get("document")
        and before.get("revision") == after.get("revision")
        and type(before.get("revision")) is int
        and not before.get("resync_required", False)
        and not after.get("resync_required", False)
    )
    if not doc_verified:
        reasons.append("document_generation_unverified_or_stale")
    idle = bool(before.get("idle", False)) and bool(after.get("idle", False))
    if not idle:
        reasons.append("host_not_idle")
    content_verified = (
        before.get("content_witness") is not None
        and after.get("content_witness") is not None
        and before.get("content_witness") == after.get("content_witness")
    )
    if not content_verified:
        reasons.append("content_witness_missing_or_changed")
    comparison_eligible = doc_verified and idle and content_verified
    return {
        "window_identity_verified": True,
        "document_generation_verified": doc_verified,
        "content_observation_verified": content_verified,
        "renderer_completion_established": False,
        "comparison_eligible": comparison_eligible,
        "evidence_role": "visual_comparison_candidate" if comparison_eligible else "reference_only",
        "ineligible_reasons": reasons,
    }


def call(product, client, operation, args):
    response = {"request_id": str(uuid.uuid4()), "status": "success", "changes_applied": False, "warnings": []}
    temporary = None
    published = False
    try:
        validate(tools(product)[0]["inputSchema"], args)
        target_path = Path(args["path"]).expanduser().resolve()
        if target_path.suffix.casefold() != ".png":
            raise PreconditionError("capture_path_invalid", "Choose a PNG output path.")
        if target_path.exists() and not args.get("overwrite", False):
            raise PreconditionError("overwrite_required", "The output already exists; choose another path or explicitly allow overwrite.")
        if not target_path.parent.is_dir():
            raise PreconditionError("capture_directory_missing", "The output directory must already exist.")
        info = client.discover()
        if product == "painter":
            from painter_mcp.client import BridgeClient
            pinned = BridgeClient(info["session_id"])
        else:
            from .client import BridgeClient
            pinned = BridgeClient(product, info["session_id"])

        diagnostic = bool(args.get("diagnostic", False))

        def target():
            if diagnostic:
                if "expected_revision" in args:
                    raise PreconditionError("capture_revision_unavailable", "Diagnostic capture cannot honor a native document revision.")
                current = pinned.discover()
                if current["pid"] != info["pid"] or current["session_id"] != info["session_id"]:
                    raise PreconditionError("capture_target_changed", "The discovered host process session changed.")
                from .window_target import describe_process
                return {**describe_process(info["pid"]), "session": info["session_id"]}
            value = pinned.call(product + "_window_target", {})
            if value.get("status") != "success":
                raise PreconditionError("capture_target_unavailable", "The native host did not return its own window.", value)
            data = value["data"]
            if data.get("session") != info["session_id"] or data.get("pid") != info["pid"]:
                raise PreconditionError("capture_target_changed", "The window does not belong to the pinned host process session.")
            if data.get("resync_required"):
                raise PreconditionError("stale_document_state", "Document state is stale after an uncertain edit; re-acquire target after status resync.")
            _window_owner(data["hwnd"], data["pid"])
            return data

        before = target()
        if args.get("expected_revision", before["revision"]) != before["revision"]:
            raise PreconditionError("revision_conflict", "The host revision differs from the requested capture target.")
        descriptor, temporary = tempfile.mkstemp(prefix=".substance-capture-", suffix=".png", dir=target_path.parent)
        os.close(descriptor)
        timeout = args.get("timeout_seconds", 10)
        child = subprocess.run([sys.executable, "-m", "substance_mcp_common.graphics_capture"],
            input=json.dumps({"hwnd": before["hwnd"], "pid": before["pid"], "path": temporary, "timeout": timeout}),
            capture_output=True, text=True, encoding="utf-8", timeout=timeout + 5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            captured = json.loads(child.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise PreconditionError("capture_worker_failed", "The native capture helper did not return a frame result.",
                                    {"exit_code": child.returncode, "stderr": child.stderr[-2000:]})
        if child.returncode or captured.get("status") != "success":
            raise PreconditionError("window_capture_failed", "The OS window capture did not complete.", captured)
        after = target()
        if after != before:
            raise PreconditionError("capture_target_changed", "The host window, document or revision changed during capture; the frame was not published.")
        dimensions = {(bounds[2] - bounds[0], bounds[3] - bounds[1]) for bounds in
                      (before["window_bounds"], before.get("visible_frame_bounds")) if bounds is not None}
        if (captured["frame"]["width"], captured["frame"]["height"]) not in dimensions:
            raise PreconditionError("capture_geometry_mismatch", "The native frame dimensions do not match the observed window bounds.")
        payload = Path(temporary).read_bytes()
        evidence = _evaluate_capture_evidence(before, after, diagnostic)
        metadata = {
            "path": str(target_path),
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "frame": captured["frame"],
            "target": before,
            "backend": "Windows.Graphics.Capture/CreateForWindow",
            "capture_border": True,
            "cursor_included": False,
            "other_windows_included": False,
            "color_space": None,
            "document_mutated": False,
            "native_document_state_verified": not diagnostic and evidence["document_generation_verified"],
            **evidence,
        }
        if args.get("overwrite", False):
            os.replace(temporary, target_path)
        else:
            os.link(temporary, target_path)
        published = True
        response.update(data=metadata, changes_applied=True, effect_scope="file")
        if type(before["revision"]) is int:
            response["observed_revision"] = before["revision"]
    except Exception as exc:
        response.update(status="error", changes_applied=published, effect_scope="file" if published else "none",
            error={"code": "overwrite_required" if isinstance(exc, FileExistsError) else getattr(exc, "code", type(exc).__name__),
                   "message": str(exc), "data": getattr(exc, "data", None)})
    finally:
        if temporary:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError as exc:
                response["warnings"].append({"code": "capture_temporary_cleanup_failed", "path": str(temporary), "message": str(exc)})
    return response


def _worker(values):
    # Native binary dependencies stay outside the embedded Adobe Python process.
    import threading
    import cv2
    from windows_capture import WindowsCapture
    _window_owner(values["hwnd"], values["pid"])
    capture = WindowsCapture(cursor_capture=False, draw_border=True, window_hwnd=values["hwnd"])
    arrived, state = threading.Event(), {}

    @capture.event
    def on_frame_arrived(frame, capture_control):
        try:
            if not state:
                if frame.width <= 0 or frame.height <= 0 or frame.width * frame.height > 32_000_000:
                    raise ValueError("The native frame dimensions are outside the supported capture size.")
                state.update(pixels=frame.frame_buffer.copy(), width=frame.width, height=frame.height,
                             timespan=frame.timespan)
        except Exception as exc:
            state["error"] = str(exc)
        finally:
            capture_control.stop()
            arrived.set()

    @capture.event
    def on_closed():
        arrived.set()

    control = capture.start_free_threaded()
    if not arrived.wait(values["timeout"]):
        control.stop()
        raise TimeoutError("No native window frame arrived before the capture deadline.")
    control.wait()
    if "error" in state or "pixels" not in state:
        raise RuntimeError(state.get("error", "The window closed before a frame arrived."))
    pixels = state.pop("pixels")
    okay, encoded = cv2.imencode(".png", pixels)
    if not okay:
        raise RuntimeError("The native frame could not be encoded as PNG.")
    decoded = cv2.imdecode(encoded, cv2.IMREAD_UNCHANGED)
    if decoded is None or decoded.shape != pixels.shape or not (decoded == pixels).all():
        raise RuntimeError("PNG readback does not reproduce the captured frame bytes.")
    _window_owner(values["hwnd"], values["pid"])
    with open(values["path"], "wb") as stream:
        stream.write(encoded.tobytes())
        stream.flush()
        os.fsync(stream.fileno())
    return {"status": "success", "frame": {**state, "pixel_format": "BGRA8", "png_readback_equal": True}}


if __name__ == "__main__":
    try:
        outcome = _worker(json.loads(sys.stdin.read()))
    except Exception as failure:
        print(json.dumps({"status": "error", "error": {"code": type(failure).__name__, "message": str(failure)}}))
        sys.exit(1)
    print(json.dumps(outcome))
