"""Isolated unit tests for Common Execution & Deployment (R01-R15, C01-C07)."""
import hashlib
import json
import os
from pathlib import Path
import struct
import time
import pytest

from substance_mcp_common import MAX_FRAME
from substance_mcp_common.artifacts import (
    atomic_publish_file,
    prepare_artifact_set,
    publish_artifact_set,
    reconcile_publication,
    verify_staged_set,
)
from substance_mcp_common.build_info import (
    contract_hash,
    package_build_info,
    verify_runtime_pair,
)
from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.exchange import (
    MAX_MANIFEST_BYTES,
    artifact,
    read_manifest,
    write_manifest,
)
from substance_mcp_common.exchange_tools import call as exchange_call
from substance_mcp_common.graphics_capture import _evaluate_capture_evidence
from substance_mcp_common.install import (
    install as common_install,
    restore as common_restore,
    uninstall as common_uninstall,
)
from substance_mcp_common.output_spec import (
    compare_output_set,
    inspect_image_header,
    normalize_output_spec,
    observe_artifact,
)
from substance_mcp_common.protocol import core_tools, spec, validate_result_envelope
from substance_mcp_common.request_ledger import (
    Envelope,
    RequestLedger,
    extract_original_response,
)
from substance_mcp_common.runtime import Context, Registry
from substance_mcp_common.sat import (
    build_sbsrender_argv,
    format_numeric_option,
    parse_sbsrender_info_stream,
    resolve_baker_write_set,
    resolve_render_expected_outputs,
    strict_json_loads,
)
from substance_mcp_common.validation import audit_schema_keywords
from substance_mcp_common.wire import FrameTooLargeError, encode_frame, shrink_oversized_response
from substance_mcp_common.workflow_store import WorkflowStore
from substance_mcp_common.workflows import execute_ready_stage, resume_run
from painter_mcp import install as painter_installer


class FakeAdapter:
    def __init__(self, product="designer"):
        self.product = product
        self.doc_key = "doc-1"
        self.fp_state = {"v": 1}
        self.busy = False
        self.project_open = True
        self.host_version = "16.1.0"
        self.write_calls = 0
        self.tools = [
            spec(product + "_write_op", "Mutating test op", {"mode": {"type": "string"}}, mutates=True),
            spec(product + "_read_op", "Read test op", {"k": {"type": "string"}}, mutates=False, busy_safe=True),
        ]
        self.handlers = {
            product + "_write_op": self.op_write,
            product + "_read_op": self.op_read,
        }

    def document_key(self):
        return self.doc_key

    def fingerprint(self):
        return self.fp_state

    def status(self):
        return {"host_version": self.host_version, "project_open": self.project_open, "busy": self.busy}

    def op_read(self, ctx, args):
        return {"echo": args.get("k"), "rev": ctx.revision}

    def op_write(self, ctx, args):
        self.write_calls += 1
        mode = args.get("mode", "ok")
        if mode == "ok":
            self.fp_state["v"] += 1
            return {"done": True}
        if mode == "noop":
            return Envelope("success", changes_applied=False, effect_scope="none", data={"noop": True})
        if mode == "accepted":
            job = ctx.jobs.create("async_test")
            job.start()
            return job.accepted({"started": True})
        if mode == "partial":
            return Envelope("partial_failure", changes_applied="unknown",
                            error={"code": "half_done", "message": "partial"}, data={"partial": True})
        if mode == "unknown":
            return Envelope("outcome_unknown", changes_applied="unknown",
                            error={"code": "lost", "message": "unknown"}, data={"lost": True})
        if mode == "unsupported":
            return Envelope("unsupported", changes_applied=False,
                            error={"code": "no_api", "message": "unsupported"})
        if mode == "removed":
            return Envelope("removed_in_host", changes_applied=False,
                            error={"code": "removed", "message": "removed"})
        if mode == "raise":
            raise RuntimeError("boom after native entry")
        if mode == "reenter":
            # Nested reentrant mutation must be blocked before side effect.
            return ctx.registry.dispatch({
                "request_id": "nested-req",
                "operation": self.product + "_write_op",
                "args": {"mode": "ok"},
                "deadline": time.time() + 30,
            })
        return {"mode": mode}


def _make_png(path: Path, width=4, height=4, bit_depth=8, color_type=6):
    # Minimal valid PNG header (signature + IHDR) for header inspector tests.
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    chunk = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"
    path.write_bytes(sig + chunk + b"\x00\x00\x00\x00IEND\xaeB`\x82")


# ---------------- R01: request_get preserves caller ID across all statuses ----------------

@pytest.mark.parametrize("mode,expected_status", [
    ("ok", "success"),
    ("accepted", "accepted"),
    ("partial", "partial_failure"),
    ("unknown", "outcome_unknown"),
    ("unsupported", "unsupported"),
    ("removed", "removed_in_host"),
    ("raise", "partial_failure"),
])
def test_r01_request_get_preserves_lookup_id(mode, expected_status):
    adapter = FakeAdapter("designer")
    ctx = Context("designer", adapter, "sess-1")
    ctx.sync_document()
    reg = Registry(ctx)

    req_a = {"request_id": "req-A-" + mode, "operation": "designer_write_op",
             "args": {"mode": mode}, "deadline": time.time() + 30}
    resp_a = reg.dispatch(req_a)
    assert resp_a["request_id"] == req_a["request_id"]
    assert resp_a["status"] == expected_status

    # Query req_a using req_b — outer request_id MUST stay req_b!
    req_b = {"request_id": "req-B-" + mode, "operation": "designer_request_get",
             "args": {"request_id": req_a["request_id"]}, "deadline": time.time() + 30}
    resp_b = reg.dispatch(req_b)
    assert resp_b["request_id"] == req_b["request_id"]
    assert resp_b["status"] == "success"
    assert resp_b["changes_applied"] is False
    validate_result_envelope(resp_b, operation="designer_request_get")
    original = extract_original_response(resp_b)
    assert original["request_id"] == req_a["request_id"]
    assert original["status"] == expected_status
    assert resp_b["data"]["original_observed_revision"] == resp_a["observed_revision"]
    if expected_status == "accepted":
        assert original["job_id"] == resp_a["job_id"]
    # Write happened only once even after lookup.
    assert adapter.write_calls == 1


# ---------------- R02: Write quota separated from reads/control & job receipt retained ----------------

def test_r02_quota_boundary_and_job_receipt_recovery():
    adapter = FakeAdapter("designer")
    ctx = Context("designer", adapter, "sess-quota")
    ctx.sync_document()
    reg = Registry(ctx)
    reg.ledger = RequestLedger(max_writes=3, max_reads=16, max_job_receipts=300)

    # 10 reads do NOT consume write quota.
    for i in range(10):
        r = reg.dispatch({"request_id": f"rd-{i}", "operation": "designer_read_op",
                          "args": {"k": str(i)}, "deadline": time.time() + 30})
        assert r["status"] == "success"
    assert reg.ledger.write_count == 0

    # Fill 3 writes (boundary 2, 3, then 4th rejected).
    for i in range(3):
        r = reg.dispatch({"request_id": f"wr-{i}", "operation": "designer_write_op",
                          "args": {"mode": "ok"}, "deadline": time.time() + 30})
        assert r["status"] == "success"
    assert reg.ledger.write_count == 3

    # 4th write rejected with session_write_limit and does NOT grow ledger!
    for attempt in range(3):
        rej = reg.dispatch({"request_id": f"wr-over-{attempt}", "operation": "designer_write_op",
                            "args": {"mode": "ok"}, "deadline": time.time() + 30})
        assert rej["status"] == "error"
        assert rej["error"]["code"] == "session_write_limit"
        assert reg.ledger.write_count == 3

    # Control/recovery requests STILL succeed after write limit reached!
    st = reg.dispatch({"request_id": "ctrl-status", "operation": "designer_status", "args": {}, "deadline": time.time() + 30})
    assert st["status"] == "success"
    lk = reg.dispatch({"request_id": "ctrl-lookup", "operation": "designer_request_get",
                       "args": {"request_id": "wr-0"}, "deadline": time.time() + 30})
    assert lk["status"] == "success"
    assert extract_original_response(lk)["request_id"] == "wr-0"

    # 258 jobs -> first job receipt is STILL recoverable via job_get and request_get!
    first_job_id = None
    for j in range(258):
        job = ctx.jobs.create("batch")
        if j == 0:
            first_job_id = job.id
            reg.ledger.bind_job("wr-0", first_job_id)
        job.start()
        job.succeed({"idx": j})
    assert first_job_id not in ctx.jobs.items  # pruned from live 256 table
    snap = ctx.jobs.get(first_job_id).snapshot()
    assert snap["job_id"] == first_job_id and snap["state"] == "succeeded" and snap["data"]["idx"] == 0
    lk2 = reg.dispatch({"request_id": "ctrl-lookup-job", "operation": "designer_request_get",
                        "args": {"request_id": "wr-0"}, "deadline": time.time() + 30})
    assert lk2["data"]["job_receipt"]["job_id"] == first_job_id


# ---------------- R03: Reentrant mutation blocked & durable workflow intent/reconcile ----------------

def test_r03_reentrant_write_blocked_and_workflow_store(tmp_path):
    adapter = FakeAdapter("designer")
    ctx = Context("designer", adapter, "sess-reenter")
    ctx.sync_document()
    reg = Registry(ctx)

    resp = reg.dispatch({"request_id": "outer-1", "operation": "designer_write_op",
                         "args": {"mode": "reenter"}, "deadline": time.time() + 30})
    assert resp["status"] == "success"
    inner = resp["data"]
    assert inner["status"] == "error"
    assert inner["error"]["code"] == "reentrant_mutation_blocked"
    assert adapter.write_calls == 1

    # Durable WorkflowStore: intent committed -> crash -> resume NEVER auto-replays!
    store = WorkflowStore(tmp_path / "wf.sqlite")
    plan = [{"stage_id": "s1", "kind": "export", "operation": "designer_write_op", "args": {"mode": "ok"}}]
    run = store.prepare_run("designer", {"in": "a.sbs"}, "spec-v1", plan)
    att = store.claim_stage(run["run_id"], "s1", "owner-1")
    store.record_intent(att["attempt_id"], "req-crash-1", "dig-1", {"doc": "d1"}, native_session="s1")

    class CrashAdapter:
        submitted = 0
        def submit(self, *a, **kw):
            self.submitted += 1
            return {"status": "success"}

    ca = CrashAdapter()
    res = resume_run(store, ca, run["run_id"])
    assert res.state == "blocked_unknown"
    assert ca.submitted == 0  # MUST NOT auto-replay committed intent!

    # request_not_observed is NOT proof of no-effect.
    rec = store.reconcile(att["attempt_id"], {"request_not_observed": True})
    assert rec["state"] == "blocked_unknown"
    store.close()


# ---------------- R04: Oversized response (>16 MiB) shrinks to recoverable receipt ----------------

def test_r04_oversized_frame_shrink():
    big = {"request_id": "req-big", "status": "success", "changes_applied": True,
           "observed_revision": 7, "job_id": "job-99", "data": ["x" * 1024] * 20000}
    with pytest.raises(FrameTooLargeError) as exc_info:
        encode_frame(big)
    receipt = shrink_oversized_response(big, exc_info.value.total_bytes, MAX_FRAME)
    encoded = encode_frame(receipt)
    assert len(encoded) < MAX_FRAME
    assert receipt["request_id"] == "req-big"
    assert receipt["job_id"] == "job-99"
    assert receipt["changes_applied"] is True
    assert receipt["data"]["truncated_receipt"] is True
    assert receipt["data"]["total_bytes"] == exc_info.value.total_bytes


# ---------------- R05: Effect normalization & resync guard ----------------

def test_r05_noop_preserves_revision_and_unknown_requires_resync():
    adapter = FakeAdapter("designer")
    ctx = Context("designer", adapter, "sess-eff")
    ctx.sync_document()
    reg = Registry(ctx)
    rev0 = ctx.revision

    noop = reg.dispatch({"request_id": "noop-1", "operation": "designer_write_op",
                         "args": {"mode": "noop"}, "deadline": time.time() + 30})
    assert noop["status"] == "success"
    assert noop["changes_applied"] is False
    assert ctx.revision == rev0  # confirmed no-op MUST NOT bump revision!

    unk = reg.dispatch({"request_id": "unk-1", "operation": "designer_write_op",
                        "args": {"mode": "unknown"}, "deadline": time.time() + 30})
    assert unk["changes_applied"] == "unknown"
    assert ctx.resync_required is True
    assert ctx.revision > rev0

    # Subsequent write blocked until status resyncs!
    blocked = reg.dispatch({"request_id": "after-unk", "operation": "designer_write_op",
                            "args": {"mode": "ok"}, "deadline": time.time() + 30})
    assert blocked["status"] == "error"
    assert blocked["error"]["code"] == "resync_required"

    st = reg.dispatch({"request_id": "resync-status", "operation": "designer_status", "args": {}, "deadline": time.time() + 30})
    assert st["status"] == "success"
    assert ctx.resync_required is False

    ok = reg.dispatch({"request_id": "after-resync", "operation": "designer_write_op",
                       "args": {"mode": "ok"}, "deadline": time.time() + 30})
    assert ok["status"] == "success"


# ---------------- R06: Job cancellation & finish cleanup lifecycle ----------------

def test_r06_job_cancel_once_cleanup_once_and_encode_failure():
    adapter = FakeAdapter("designer")
    ctx = Context("designer", adapter, "sess-job")
    ctx.sync_document()
    reg = Registry(ctx)

    cancel_calls = 0
    cleanup_calls = 0

    def do_cancel():
        nonlocal cancel_calls
        cancel_calls += 1
        return True

    def do_cleanup():
        nonlocal cleanup_calls
        cleanup_calls += 1

    job = ctx.jobs.create("work", cancel=do_cancel, operation="designer_write_op")
    job.add_cleanup(do_cleanup)
    job.start()
    assert job.snapshot()["can_cancel"] is True

    # Cancel twice: callback invoked at most ONCE!
    s1 = job.cancel()
    s2 = job.cancel()
    assert cancel_calls == 1
    assert s1["state"] == "cancelling"
    assert s2["state"] == "cancelling"
    assert s2["can_cancel"] is False

    # Finish with unserializable data -> still transitions to failed, runs cleanup once, clears _cancel!
    job.finish("succeeded", data={"bad": float("nan")})
    snap = job.snapshot()
    assert snap["state"] == "failed"
    assert snap["operation_state"] == "succeeded"
    assert snap["error"]["code"] == "job_result_encode_failed"
    assert snap["can_cancel"] is False
    assert cleanup_calls == 1
    assert "designer_write_op" not in reg.evidence

    # Late start/finish cannot flip terminal state!
    job.start()
    job.finish("succeeded", data={"late": True})
    assert job.state == "failed"


# ---------------- R07: Capture evidence separation ----------------

def test_r07_capture_evidence_layers():
    before = {"session": "s1", "document": "d1", "revision": 3, "idle": True, "content_witness": "abc", "resync_required": False}
    after = dict(before)
    ev = _evaluate_capture_evidence(before, after, diagnostic=False)
    assert ev["comparison_eligible"] is True
    assert ev["renderer_completion_established"] is False

    busy_ev = _evaluate_capture_evidence({**before, "idle": False}, {**after, "idle": False}, diagnostic=False)
    assert busy_ev["comparison_eligible"] is False
    assert "host_not_idle" in busy_ev["ineligible_reasons"]

    diag_ev = _evaluate_capture_evidence(before, after, diagnostic=True)
    assert diag_ev["comparison_eligible"] is False
    assert diag_ev["evidence_role"] == "diagnostic_reference_only"


# ---------------- R08: Tool/handler map, schema audit, evidence scoping ----------------

def test_r08_schema_audit_and_build_info():
    for product in ("designer", "sampler"):
        for tool in core_tools(product):
            assert audit_schema_keywords(tool["inputSchema"]) == []
    assert audit_schema_keywords({"type": "string", "format": "uri"}) == ["schema.format"]
    b1 = package_build_info("designer", descriptors=core_tools("designer"))
    b2 = dict(b1, contract_hash="0" * 64)
    assert verify_runtime_pair(b1, b1)["compatible"] is True
    assert verify_runtime_pair(b1, b2)["compatible"] is False


# ---------------- R09, R10, R11: Exchange I/O collision, 4 MiB write limit, O(1) per-file hash, independent readback ----------------

def test_r09_r10_r11_exchange_safety_and_cost(tmp_path):
    tex1 = tmp_path / "albedo.png"
    tex2 = tmp_path / "roughness.png"
    _make_png(tex1)
    _make_png(tex2)
    f1 = artifact(tex1, "texture", usage="baseColor")
    f2 = artifact(tex2, "texture", usage="roughness")
    source = {"product": "designer", "host_version": "16.1.0"}
    material = {"model": None, "channels": None, "physical_size": None,
                "normal_convention": None, "resolution": None, "uv_tiles": None}

    # R09: Input/output collision rejected!
    json_in = tmp_path / "collision.json"
    json_in.write_text('{"x":1}', encoding="utf-8")
    f_json = artifact(json_in, "editable_source")
    with pytest.raises(PreconditionError) as exc:
        write_manifest(json_in, source=source, material=material, files=[f_json], overwrite=True)
    assert exc.value.code == "exchange_io_collision"

    # R09: Normal write + no-clobber rejection
    manifest_path = tmp_path / "handoff.json"
    res = write_manifest(manifest_path, source=source, material=material, files=[f1, f2], overwrite=False)
    assert res["publish_method"] == "atomic_hardlink"
    with pytest.raises(PreconditionError) as exc2:
        write_manifest(manifest_path, source=source, material=material, files=[f1, f2], overwrite=False)
    assert exc2.value.code == "overwrite_required"

    # R10 + R11: Sampler archive import without catalog verification MUST NOT report verified=True!
    arch = tmp_path / "mat.sbsar"
    arch.write_bytes(b"SBSAR_DUMMY_BYTES_1234567890")
    f_arch = artifact(arch, "material_archive")
    m2 = tmp_path / "arch_handoff.json"
    write_manifest(m2, source=source, material=material, files=[f_arch], overwrite=False)

    class MockSamplerClient:
        _pinned_mock = True
        def __init__(self, catalog_has_id):
            self.catalog_has_id = catalog_has_id
            self.rev = 1
        def call(self, op, args, **kw):
            if op == "sampler_status":
                return {"status": "success", "observed_revision": self.rev,
                        "data": {"session": "s-1", "revision": self.rev, "host_version": "6.1.0", "document": "d-1"}}
            if op == "sampler_resources_import":
                self.rev += 1
                return {"status": "success", "observed_revision": self.rev, "data": [{"id": "res-42"}]}
            if op == "sampler_catalog":
                items = [{"id": "res-42"}] if self.catalog_has_id else [{"id": "other-99"}]
                return {"status": "success", "observed_revision": self.rev, "data": {"resources": items}}
            return {"status": "error", "error": {"code": "unexpected", "message": op}}

    r_missing = exchange_call("sampler", MockSamplerClient(False), "sampler_exchange_import", {"path": str(m2)})
    assert r_missing["status"] == "success"
    assert r_missing["data"]["receiver_import_verified"] is False
    assert r_missing["data"]["verification"]["source_target_matched"] is False

    r_ok = exchange_call("sampler", MockSamplerClient(True), "sampler_exchange_import", {"path": str(m2)})
    assert r_ok["data"]["receiver_import_verified"] is True
    assert r_ok["data"]["verification"]["independent_readback_verified"] is True
    assert r_ok["data"]["verification"]["material_applied"] is False

    # R11: 16 files in manifest, selecting 2 -> pre-import hashes ONLY 2 files (not 16*2=32!)
    many_files = []
    for i in range(16):
        p = tmp_path / f"tex_{i:02d}.png"
        _make_png(p)
        many_files.append(artifact(p, "texture", usage=f"u{i}"))
    m16 = tmp_path / "m16.json"
    write_manifest(m16, source=source, material=material, files=many_files)

    class MockPainterClient:
        _pinned_mock = True
        rev = 1
        def call(self, op, args, **kw):
            if op == "painter_status":
                return {"status": "success", "observed_revision": self.rev,
                        "data": {"session": "p-1", "revision": self.rev, "host_version": "12.2.1", "document": "d-1"}}
            if op == "painter_resource_import":
                self.rev += 1
                h = "h-" + Path(args["file_path"]).stem
                return {"status": "success", "observed_revision": self.rev,
                        "data": {"ref": {"handle": h}, "url": "project://" + h}}
            if op == "painter_resource_get":
                h = args["resource"]["handle"]
                return {"status": "success", "observed_revision": self.rev,
                        "data": {"ref": {"handle": h}, "url": "project://" + h, "usage": "TEXTURE"}}
            return {"status": "error", "error": {"code": "unexpected", "message": op}}

    r16 = exchange_call("painter", MockPainterClient(), "painter_exchange_import",
                        {"path": str(m16), "indices": [0, 5], "target": "project"})
    assert r16["status"] == "success"
    stats = r16["data"]["verification_stats"]
    assert stats["initial_files_hashed"] == 16
    assert stats["pre_import_files_hashed"] == 2  # NOT 32!


# ---------------- R12 & R13: Ownership-strict Painter & Common install/rollback/restore ----------------

def test_r12_r13_painter_installer_preserves_user_files_and_rolls_back(tmp_path):
    fake_src = tmp_path / "src"
    for pkg in ("painter_mcp_contract", "painter_mcp_host", "substance_mcp_common"):
        (fake_src / pkg).mkdir(parents=True)
        (fake_src / pkg / "__init__.py").write_text(f"# {pkg} v1\n", encoding="utf-8")

    py_root = tmp_path / "painter_python"
    unrelated = py_root / "modules" / "painter_mcp_host" / "user_custom_script.py"
    unrelated.parent.mkdir(parents=True)
    unrelated_bytes = b"# user private script\n"
    unrelated.write_bytes(unrelated_bytes)

    codex_cfg = tmp_path / "config.toml"
    codex_cfg.write_text("[mcp_servers.other]\ncommand = 'echo'\n", encoding="utf-8")

    # 1. Mid-install failure rolls back newly created files and config!
    with pytest.raises(RuntimeError):
        painter_installer.install(codex_cfg, source_root=fake_src, python_root=py_root, _inject_fail_after="config")
    assert not (py_root / "plugins" / "painter_mcp_next.py").exists()
    assert "substance-painter-next" not in codex_cfg.read_text(encoding="utf-8")
    assert unrelated.read_bytes() == unrelated_bytes

    # 2. Clean install does NOT adopt unrelated user file!
    res = painter_installer.install(codex_cfg, source_root=fake_src, python_root=py_root)
    manifest = json.loads((py_root / "painter_mcp_next_install.json").read_text(encoding="utf-8"))
    assert "modules/painter_mcp_host/user_custom_script.py" not in manifest["files"]
    assert "substance-painter-next" in codex_cfg.read_text(encoding="utf-8")

    # 3. Uninstall removes owned files and leaves unrelated user file untouched byte-for-byte!
    un = painter_installer.uninstall(python_root=py_root)
    assert unrelated.is_file() and unrelated.read_bytes() == unrelated_bytes
    assert not (py_root / "plugins" / "painter_mcp_next.py").exists()
    assert un["config"]["removed"] is True
    assert "[mcp_servers.other]" in codex_cfg.read_text(encoding="utf-8")

    # 4. Re-install, update to v2, then restore v1 backup -> v2-only files removed and v1 content restored!
    painter_installer.install(codex_cfg, source_root=fake_src, python_root=py_root)
    (fake_src / "painter_mcp_host" / "v2_only.py").write_text("# v2 only\n", encoding="utf-8")
    (fake_src / "painter_mcp_host" / "__init__.py").write_text("# v2\n", encoding="utf-8")
    res_v2 = painter_installer.install(codex_cfg, source_root=fake_src, python_root=py_root)
    assert (py_root / "modules" / "painter_mcp_host" / "v2_only.py").is_file()
    rest = painter_installer.restore_backup(res_v2["backup"], python_root=py_root)
    assert not (py_root / "modules" / "painter_mcp_host" / "v2_only.py").exists()
    assert (py_root / "modules" / "painter_mcp_host" / "__init__.py").read_text(encoding="utf-8") == "# painter_mcp_host v1\n"
    assert unrelated.read_bytes() == unrelated_bytes


# ---------------- Pure SAT + OutputSpec + Artifacts tests ----------------

def test_sat_validation_and_artifact_publish(tmp_path):
    with pytest.raises(PreconditionError):
        strict_json_loads('{"x": 1e999}')
    with pytest.raises(PreconditionError):
        format_numeric_option(True, "projection.max_depth")
    assert format_numeric_option(0.25, "projection.max_depth") == "0.25"

    # Streaming info parser preserves G1 even with >1 MiB filler between G1 and G2 (DS-04).
    huge = "GRAPH-URL pkg://g1\nOUTPUT basecolor\n" + (" " * (1024 * 1024 + 50)) + "\nGRAPH-URL pkg://g2\nOUTPUT roughness\n"
    parsed = parse_sbsrender_info_stream(huge)
    assert parsed["inventory_complete"] is True
    assert [g["graph_url"] for g in parsed["graphs"]] == ["pkg://g1", "pkg://g2"]

    # Artifact set atomic publish + no-clobber race detection
    out_dir = tmp_path / "out"
    spec_obj = normalize_output_spec({
        "entries": [
            {"key": "base", "relative_path": "mat_base.png", "width": 4, "height": 4, "bit_depth": 8, "channels": 4},
            {"key": "rough", "relative_path": "mat_rough.png", "width": 4, "height": 4, "bit_depth": 16, "channels": 1},
        ]
    })
    aset = prepare_artifact_set(out_dir, spec_obj.entries, overwrite=False, spec=spec_obj)
    _make_png(aset.items[0].stage_path, width=4, height=4, bit_depth=8, color_type=6)
    _make_png(aset.items[1].stage_path, width=4, height=4, bit_depth=16, color_type=0)
    comp = verify_staged_set(aset)
    assert comp.matched is True

    # Simulate race: another process creates mat_rough.png before publish!
    _make_png(out_dir / "mat_rough.png", width=8, height=8)
    pub = publish_artifact_set(aset, rollback_on_failure=True)
    assert pub.status == "failed"
    # mat_base.png was rolled back, external mat_rough.png was preserved untouched!
    assert not (out_dir / "mat_base.png").exists()
    assert inspect_image_header(out_dir / "mat_rough.png")["width"] == 8


def test_window_target_describe_falls_back_to_visible_top_level_window(monkeypatch):
    from substance_mcp_common import window_target

    class FakeUser:
        def GetAncestor(self, hwnd, flag):
            assert flag == 2
            return hwnd + 100

    class FakeWidget:
        def __init__(self, visible, hwnd, dpr=1.0, top=None):
            self._visible = visible
            self._hwnd = hwnd
            self._dpr = dpr
            self._top = top

        def isVisible(self):
            return self._visible

        def winId(self):
            return self._hwnd

        def devicePixelRatio(self):
            return self._dpr

        def window(self):
            return self._top if self._top is not None else self

    monkeypatch.setattr(window_target, "_api", lambda: FakeUser())
    monkeypatch.setattr(
        window_target,
        "_native",
        lambda user, hwnd, pid: {"hwnd": hwnd, "pid": pid, "window_bounds": [0, 0, 1920, 1080]},
    )

    # Designer 16.1.0 HomeScreen case: SDK main window is hidden (page 1 of QStackedWidget)
    # while its owning top-level QStackedWidget (page 0 HomeScreen) is visible.
    top_stack = FakeWidget(visible=True, hwnd=42, dpr=1.25)
    hidden_editor = FakeWidget(visible=False, hwnd=99, dpr=1.0, top=top_stack)
    res_home = window_target.describe(hidden_editor)
    assert res_home["qt_hwnd"] == 42
    assert res_home["hwnd"] == 142
    assert res_home["editor_widget_visible"] is False
    assert res_home["device_pixel_ratio"] == 1.25

    # Editor workspace case: SDK main window itself is visible.
    visible_editor = FakeWidget(visible=True, hwnd=99, dpr=1.5, top=top_stack)
    res_ed = window_target.describe(visible_editor)
    assert res_ed["qt_hwnd"] == 99
    assert res_ed["hwnd"] == 199
    assert res_ed["editor_widget_visible"] is True

    # Both hidden -> still fails cleanly with window_capture_unavailable.
    hidden_both = FakeWidget(visible=False, hwnd=1, top=FakeWidget(visible=False, hwnd=2))
    with pytest.raises(PreconditionError) as err:
        window_target.describe(hidden_both)
    assert err.value.code == "window_capture_unavailable"
