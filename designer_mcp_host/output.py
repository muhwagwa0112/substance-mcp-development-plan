import hashlib
from pathlib import Path
import shutil
import tempfile
import uuid

from substance_mcp_common.errors import PreconditionError, HostError
from substance_mcp_common.output_spec import inspect_image_header
from .codec import sdk, cls_name, plain_vector, vector, number
from .base import NATIVE_ERRORS, package_key


def _sha256_path(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _probe_file(path: Path) -> dict:
    exists = path.exists() or path.is_symlink()
    is_symlink = path.is_symlink()
    is_file = path.is_file() and not is_symlink
    if not is_file:
        return {
            "exists": exists,
            "is_file": False,
            "is_symlink": is_symlink,
            "bytes": 0,
            "mtime_ns": None,
            "sha256": None,
        }
    st = path.stat()
    return {
        "exists": True,
        "is_file": True,
        "is_symlink": False,
        "bytes": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "sha256": _sha256_path(path) if st.st_size > 0 else None,
    }


def _format_alias(fmt: str | None) -> str | None:
    if not fmt:
        return None
    f = fmt.lower().lstrip(".")
    return {"jpg": "jpeg", "jif": "jpeg", "jpe": "jpeg", "tif": "tiff", "targa": "tga"}.get(f, f)


def _classify_post_error(prior: dict, after: dict) -> str:
    if not prior["exists"] and after["exists"]:
        return "written_despite_error"
    if prior["exists"] and not after["exists"]:
        return "deleted_despite_error"
    if prior["exists"] and after["exists"]:
        if after["sha256"] != prior["sha256"] or after["bytes"] != prior["bytes"]:
            return "modified_despite_error"
    return "unchanged"


class Outputs:
    def texture_info(self, texture):
        return {"ref": self.ref(texture, "texture"), "size": plain_vector(texture.getSize()),
                "pixel_format": texture.getPixelFormat().name, "bytes_per_pixel": texture.getBytesPerPixel()}

    def output_texture(self, node, output):
        prop = self.prop(node, output, "Output")
        value = node.getPropertyValue(prop)
        if value is None or cls_name(value) != "SDValueTexture" or value.get() is None:
            raise PreconditionError("texture_unavailable", "Output has no native texture; compute the owning compositing graph first.", {"output": output})
        return value.get()

    def queue_job(self, kind, work):
        from PySide6.QtCore import QTimer
        job = self.ctx.jobs.create(kind)
        timer = QTimer()
        timer.setSingleShot(True)
        self._timers.append(timer)
        def cleanup():
            timer.stop()
            timer.deleteLater()
            if timer in self._timers:
                self._timers.remove(timer)
        job.add_cleanup(cleanup)
        def execute():
            try:
                self.ctx.sync_document(fingerprint=False)
                if job.document != self.ctx.document_id or job.state != "queued":
                    return
                job.start()
                result = work(job)
                self.ctx._fingerprint = None
                job.succeed(result)
            except NATIVE_ERRORS as exc:
                self.ctx._fingerprint = None
                job.fail(getattr(exc, "code", "native_job_failed"), str(exc), getattr(exc, "data", None))
        timer.timeout.connect(execute)
        timer.start(0)
        return job.accepted({"thread": "host_main", "cancellable": False,
                             "limitation": "Synchronous native work can block Designer and job polling until it returns."})

    def op_compute(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        def work(job):
            self.validate_reference(graph, "graph")
            graph.compute()
            outputs = []
            for node in self.nodes_native(graph):
                if any(node.getIdentifier() == n.getIdentifier() for n in graph.getOutputNodes()):
                    for prop in node.getProperties(sdk("sdproperty", "SDPropertyCategory").Output) or []:
                        value = node.getPropertyValue(prop)
                        if value is not None and cls_name(value) == "SDValueTexture" and value.get() is not None:
                            outputs.append({"node": self.ref(node, "node"), "output": prop.getId(), "texture": self.texture_info(value.get())})
            return {"computed": True, "outputs": outputs, "viewer_result_verified": False}
        return self.queue_job("designer_compute", work)

    def op_node_texture(self, args):
        return self.texture_info(self.output_texture(self.node(args["node"]), args["output"]))

    def save_texture(
        self,
        texture,
        path,
        color_space="",
        *,
        expected_width=None,
        expected_height=None,
        expected_bit_depth=None,
        expected_format=None,
        state_sink=None,
    ):
        target = Path(path)
        prior = _probe_file(target)
        record = {
            "path": str(target),
            "stage": "pending",
            "prior_exists": prior["exists"],
            "prior_sha256": prior["sha256"],
            "prior_bytes": prior["bytes"],
            "ownership": "preexisting" if prior["exists"] else "job_created",
            "metadata_errors": [],
        }
        if state_sink is not None:
            state_sink.update(record)

        try:
            texture.save(path, color_space)
        except NATIVE_ERRORS as exc:
            after = _probe_file(target)
            outcome = _classify_post_error(prior, after)
            record.update(
                stage="unknown" if outcome != "unchanged" else "failed_unchanged",
                file_outcome=outcome,
                bytes=after["bytes"],
                sha256=after["sha256"],
                after=after,
            )
            if state_sink is not None:
                state_sink.update(record)
            raise HostError(
                getattr(exc, "code", "texture_save_failed"),
                str(exc),
                {
                    "path": path,
                    "file_record": dict(record),
                    "file_outcome": outcome,
                    "changes_applied": outcome != "unchanged",
                    "files": [dict(record)] if outcome in ("written_despite_error", "modified_despite_error") else [],
                },
            ) from exc

        after = _probe_file(target)
        if not after["is_file"] or after["bytes"] <= 0:
            record.update(stage="missing", bytes=after["bytes"], sha256=None, after=after)
            if state_sink is not None:
                state_sink.update(record)
            raise HostError(
                "texture_output_missing",
                "Native texture save produced no nonempty output file.",
                {"path": path, "file_record": dict(record), "changes_applied": False},
            )

        # D05: Detect silent native no-op leaving an existing nonempty file untouched.
        if (
            prior["exists"]
            and prior["sha256"] is not None
            and after["sha256"] == prior["sha256"]
            and after["bytes"] == prior["bytes"]
            and after["mtime_ns"] == prior["mtime_ns"]
        ):
            record.update(
                stage="unchanged",
                native_save_noop=True,
                bytes=after["bytes"],
                sha256=after["sha256"],
            )
            if state_sink is not None:
                state_sink.update(record)
            raise HostError(
                "texture_save_noop",
                "Native texture save left existing nonempty file completely unchanged.",
                {"path": path, "file_record": dict(record), "changes_applied": False},
            )

        # DS-02: Immediately record written state before any header/metadata work.
        record.update(stage="written", bytes=after["bytes"], sha256=after["sha256"])
        if state_sink is not None:
            state_sink.update(record)

        # D05: Verify encoded image header independently of native compute buffer format.
        header = inspect_image_header(target)
        spec_mismatches = []
        if not header.get("header_verified"):
            spec_mismatches.append({"reason": "header_unverified", "reader": header.get("reader"), "errors": list(header.get("errors") or ())})
        ext_fmt = _format_alias(expected_format or target.suffix.lstrip("."))
        obs_fmt = _format_alias(header.get("file_format"))
        if ext_fmt and obs_fmt and ext_fmt != obs_fmt:
            spec_mismatches.append({"reason": "format_mismatch", "expected": ext_fmt, "observed": obs_fmt})
        if expected_width is not None and header.get("width") is not None and header["width"] != expected_width:
            spec_mismatches.append({"reason": "width_mismatch", "expected": expected_width, "observed": header["width"]})
        if expected_height is not None and header.get("height") is not None and header["height"] != expected_height:
            spec_mismatches.append({"reason": "height_mismatch", "expected": expected_height, "observed": header["height"]})
        if expected_bit_depth is not None and header.get("bit_depth") is not None and header["bit_depth"] != expected_bit_depth:
            spec_mismatches.append({"reason": "bit_depth_mismatch", "expected": expected_bit_depth, "observed": header["bit_depth"]})

        if spec_mismatches:
            record.update(stage="written_unverified", header=header, spec_mismatches=spec_mismatches)
            if state_sink is not None:
                state_sink.update(record)
            raise HostError(
                "texture_verification_failed",
                "Saved texture header did not match expected specification.",
                {
                    "path": path,
                    "file_record": dict(record),
                    "spec_mismatches": spec_mismatches,
                    "changes_applied": True,
                    "files": [dict(record)],
                },
            )

        record.update(stage="verified", header=header)
        if state_sink is not None:
            state_sink.update(record)

        # DS-02: Decouple secondary texture_info metadata lookup from saved file tracking.
        texture_meta = None
        metadata_errors = []
        try:
            texture_meta = self.texture_info(texture)
        except NATIVE_ERRORS as meta_exc:
            metadata_errors.append({
                "field": "texture_info",
                "code": getattr(meta_exc, "code", type(meta_exc).__name__),
                "message": str(meta_exc),
            })

        result = {
            "path": path,
            "stage": "verified",
            "bytes": after["bytes"],
            "sha256": after["sha256"],
            "prior_exists": prior["exists"],
            "prior_sha256": prior["sha256"],
            "ownership": record["ownership"],
            "texture": texture_meta,
            "compute_buffer_format": texture_meta.get("pixel_format") if isinstance(texture_meta, dict) else None,
            "compute_buffer_size": texture_meta.get("size") if isinstance(texture_meta, dict) else None,
            "header": header,
            "file_encoding": header.get("file_format") or target.suffix.lower().lstrip("."),
            "file_bit_depth": header.get("bit_depth"),
            "file_channels": header.get("channels"),
            "file_sample_type": header.get("sample_type"),
            "file_dimensions": [header.get("width"), header.get("height")] if header.get("width") is not None else None,
            "destination_color_space": color_space or None,
            "conversion": "none" if not color_space else "native_color_transform",
            "metadata_errors": metadata_errors,
        }
        if state_sink is not None:
            state_sink.update(result)
        return result

    def op_texture_save(self, args):
        texture = self.resolve(args["texture"], "texture")
        path = self.file_path(args["path"], overwrite=args.get("overwrite", False))
        return self.save_texture(texture, path, args.get("color_space", ""))

    def op_texture_load(self, args):
        path = self.file_path(args["path"], exists=True)
        texture = sdk("sdtexture", "SDTexture").sFromFile(path)
        if texture is None:
            raise PreconditionError("texture_load_failed", "Native image loader returned no texture.")
        return self.texture_info(texture)

    def export_specs(self, graph, args):
        outputs = args["outputs"]
        if not outputs:
            raise PreconditionError("outputs_required", "Specify at least one exact output node/port/path.")
        jobs, paths = [], set()
        allowed = {"node", "output", "path", "color_space", "graph", "expected_bit_depth", "expected_width", "expected_height", "expected_format"}
        for item in outputs:
            if not isinstance(item, dict) or set(item) - allowed or {"node", "output", "path"} - set(item):
                raise PreconditionError("invalid_export", "Each output requires node, output and path; optional color_space.")
            item_graph = self.require_comp(self.graph(item["graph"])) if "graph" in item else graph
            node = self.node(item["node"], item_graph)
            self.prop(node, item["output"], "Output")
            if not isinstance(item.get("color_space", ""), str):
                raise PreconditionError("invalid_color_space", "color_space must be a string.")
            path = self.file_path(item["path"], overwrite=args.get("overwrite", False))
            normalized = str(Path(path).resolve()).casefold()
            if normalized in paths:
                raise PreconditionError("duplicate_output_path", "Two outputs (including across graphs) cannot collide on the same file.", {"path": path})
            paths.add(normalized)
            jobs.append((
                item_graph,
                node,
                item["output"],
                path,
                item.get("color_space", ""),
                {
                    "expected_bit_depth": item.get("expected_bit_depth"),
                    "expected_width": item.get("expected_width"),
                    "expected_height": item.get("expected_height"),
                    "expected_format": item.get("expected_format"),
                },
            ))
        exchange = args.get("exchange", {})
        if set(exchange) - {"normal_convention", "physical_size", "notes"}:
            raise PreconditionError("unknown_exchange_metadata", "Use normal_convention, physical_size and/or notes; output usages are read from the graph.")
        return jobs

    def op_export_outputs(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        entries = self.export_specs(graph, args)

        def work(job):
            overwrite = bool(args.get("overwrite", False))
            ledger = []
            backups = {}  # index -> (backup_path, prior_sha256, target_path)
            backup_root = None
            for idx, (item_graph, node, output, path, color_space, expect) in enumerate(entries):
                prior = _probe_file(Path(path))
                ledger.append({
                    "index": idx,
                    "path": path,
                    "output": output,
                    "stage": "not_attempted",
                    "prior_exists": prior["exists"],
                    "prior_sha256": prior["sha256"],
                    "ownership": "preexisting" if prior["exists"] else "job_created",
                    "metadata_errors": [],
                })
            completed = []
            metadata_errors = []
            computed_graphs = set()
            try:
                for idx, (item_graph, node, output, path, color_space, expect) in enumerate(entries):
                    rec = ledger[idx]
                    self.validate_reference(item_graph, "graph")
                    g_key = id(item_graph)
                    if g_key not in computed_graphs:
                        item_graph.compute()
                        computed_graphs.add(g_key)
                    self.validate_reference(node, "node")
                    # Re-check overwrite guard right before write.
                    self.file_path(path, overwrite=overwrite)
                    target_path = Path(path)
                    prior_now = _probe_file(target_path)
                    if prior_now["exists"] and overwrite:
                        if backup_root is None:
                            backup_root = Path(tempfile.mkdtemp(prefix=".designer-export-bak-"))
                        bak_path = backup_root / f"{idx}_{target_path.name}.bak"
                        shutil.copy2(target_path, bak_path)
                        backups[idx] = (bak_path, prior_now["sha256"], target_path)
                    texture = self.output_texture(node, output)
                    entry = self.save_texture(
                        texture,
                        path,
                        color_space,
                        expected_width=expect["expected_width"],
                        expected_height=expect["expected_height"],
                        expected_bit_depth=expect["expected_bit_depth"],
                        expected_format=expect["expected_format"],
                        state_sink=rec,
                    )
                    # DS-02: Append written/verified file IMMEDIATELY before secondary metadata queries.
                    completed.append(entry)
                    if entry.get("metadata_errors"):
                        metadata_errors.extend({"index": idx, "path": path, **e} for e in entry["metadata_errors"])

                    # Secondary metadata decoupled from file write tracking.
                    try:
                        entry["node_id"] = node.getIdentifier()
                    except NATIVE_ERRORS as meta_exc:
                        err = {"index": idx, "path": path, "field": "node_id", "code": getattr(meta_exc, "code", type(meta_exc).__name__), "message": str(meta_exc)}
                        entry["metadata_errors"].append(err)
                        metadata_errors.append(err)
                    try:
                        entry["annotations"] = [p for p in self.properties_info(node, "Annotation")]
                    except NATIVE_ERRORS as meta_exc:
                        err = {"index": idx, "path": path, "field": "annotations", "code": getattr(meta_exc, "code", type(meta_exc).__name__), "message": str(meta_exc)}
                        entry["metadata_errors"].append(err)
                        metadata_errors.append(err)
                    entry["output"] = output
                    rec.update(entry)
                    job.update((idx + 1) / len(entries), {"exported": completed})
            except NATIVE_ERRORS as exc:
                # Restore backups for overwritten preexisting files and verify SHA-256; keep newly created files isolated/reported.
                restored_backups = []
                restore_errors = []
                for idx, (bak_path, prior_sha, target_path) in backups.items():
                    if ledger[idx]["stage"] in ("written", "verified", "written_unverified", "unknown"):
                        try:
                            shutil.copy2(bak_path, target_path)
                            actual_sha = _sha256_path(target_path)
                            verified_match = actual_sha == prior_sha
                            restored_backups.append({
                                "path": str(target_path),
                                "prior_sha256": prior_sha,
                                "restored_sha256": actual_sha,
                                "hash_verified": verified_match,
                            })
                            if verified_match:
                                ledger[idx]["stage"] = "restored_from_backup"
                            else:
                                restore_errors.append(f"backup_hash_mismatch:{target_path}")
                        except OSError as rb_exc:
                            restore_errors.append(f"backup_restore_failed:{target_path}:{rb_exc}")
                written_list = [r for r in ledger if r["stage"] in ("written", "verified", "written_unverified")]
                unknown_list = [r for r in ledger if r["stage"] == "unknown"]
                not_attempted_list = [r for r in ledger if r["stage"] == "not_attempted"]
                has_disk_changes = bool(written_list) or bool(restore_errors)
                changes_applied = "unknown" if (unknown_list or restore_errors) else has_disk_changes
                if backup_root is not None:
                    shutil.rmtree(backup_root, ignore_errors=True)
                raise HostError(
                    getattr(exc, "code", "export_failed"),
                    str(exc),
                    {
                        "changes_applied": changes_applied,
                        "files": completed or written_list,
                        "completed": [r["path"] for r in written_list],
                        "unknown": [r["path"] for r in unknown_list],
                        "not_attempted": [r["path"] for r in not_attempted_list],
                        "file_ledger": ledger,
                        "restored_backups": restored_backups,
                        "restore_errors": restore_errors,
                        "metadata_errors": metadata_errors,
                        "recovery": "Existing overwritten files were restored from backup with hash verification; newly created job files are isolated and reported.",
                        "native_compute_may_have_run": bool(computed_graphs),
                    },
                ) from exc
            finally:
                if backup_root is not None and backup_root.exists():
                    shutil.rmtree(backup_root, ignore_errors=True)

            if metadata_errors:
                raise HostError(
                    "export_metadata_failed",
                    "All output files were saved and verified, but secondary metadata readback failed.",
                    {
                        "changes_applied": True,
                        "files": completed,
                        "completed": [r["path"] for r in ledger if r["stage"] in ("written", "verified")],
                        "unknown": [],
                        "not_attempted": [],
                        "file_ledger": ledger,
                        "metadata_errors": metadata_errors,
                        "recovery": "Saved output files remain intact on disk; inspect metadata_errors before retry.",
                    },
                )

            return {
                "files": completed,
                "file_ledger": ledger,
                "graph": self.graph_context(graph),
                "exchange": args.get("exchange", {}),
                "exchange_metadata_state": "caller_declared_normal_convention_and_physical_size; no implicit channel conversion",
                "material_semantics_verified": False,
            }

        return self.queue_job("designer_export_outputs", work)

    def op_thumbnail(self, args):
        from PySide6.QtCore import QTimer
        graph = self.require_comp(self.graph(args["graph"]))
        path = self.file_path(args["path"], overwrite=args.get("overwrite", False)) if "path" in args else None
        generator = sdk("sbs.sdsbsgraphthumbnailgenerator", "SDSBSGraphThumbnailGenerator").sNew()
        job = self.ctx.jobs.create("designer_thumbnail")
        timer = QTimer()
        timer.setInterval(100)
        self._timers.append(timer)
        state = {"started": False, "cancel_requested": False}
        def cleanup():
            timer.stop()
            if state["started"] and not generator.isFinished():
                generator.cancel()
            timer.deleteLater()
            if timer in self._timers:
                self._timers.remove(timer)
        job.add_cleanup(cleanup)
        def cancel():
            state["cancel_requested"] = True
            if state["started"]:
                generator.cancel()
            else:
                job.finish("cancelled", {"cancelled_before_start": True})
            return True
        job.set_cancel(cancel)
        def poll():
            try:
                self.ctx.sync_document(fingerprint=False)
                if job.document != self.ctx.document_id or job.state in ("succeeded", "failed", "cancelled", "outcome_unknown"):
                    return
                if not state["started"]:
                    self.validate_reference(graph, "graph")
                    job.start()
                    state["started"] = True
                    generator.generateThumbnail(graph)
                if not generator.isFinished():
                    return
                if state["cancel_requested"]:
                    job.finish("cancelled", {"native_cancel_requested": True})
                    return
                error = generator.getLastError()
                if error:
                    raise HostError("thumbnail_failed", error)
                icon = graph.getIcon()
                if icon is None:
                    raise HostError("thumbnail_missing", "Generator finished without a graph icon.")
                saved = self.save_texture(icon, path) if path else None
                self.ctx._fingerprint = None
                job.succeed({"icon": self.texture_info(icon), "file": saved, "viewer_3d_verified": False})
            except NATIVE_ERRORS as exc:
                job.fail(getattr(exc, "code", "thumbnail_failed"), str(exc))
        timer.timeout.connect(poll)
        timer.start()
        return job.accepted({"cancellable": True, "result_kind": "graph_thumbnail_not_viewer_capture"})

    @staticmethod
    def verify_sbsar_archive(source_graphs: list[dict], inventory: dict | None) -> dict:
        """Verify actual SBSAR archive contents against source graphs via cli_info inventory (D05).

        Never equates a nonempty file with verified archive contents; refuses comparison
        whenever inventory_complete is False.
        """
        if inventory is None:
            return {
                "archive_content_verified": False,
                "material_usage_verified": False,
                "state": "unverified_no_inventory",
                "missing_graphs": [],
                "missing_outputs": [],
            }
        if not inventory.get("inventory_complete"):
            return {
                "archive_content_verified": False,
                "material_usage_verified": False,
                "state": "inventory_incomplete_refused",
                "missing_graphs": [],
                "missing_outputs": [],
            }
        inv_graphs = {
            g.get("url") or g.get("graph_url"): g
            for g in inventory.get("graphs", [])
        }
        missing_graphs = []
        missing_outputs = []
        unverified_usages = []
        for sg in source_graphs:
            if not sg.get("exposed", True):
                continue
            url = sg["url"]
            matched_g = inv_graphs.get(url)
            if matched_g is None:
                # Also allow matching by suffix path after pkg://
                norm = url.replace("pkg://", "").lstrip("/")
                matched_g = next(
                    (g for u, g in inv_graphs.items() if u and u.replace("pkg://", "").lstrip("/") == norm),
                    None,
                )
            if matched_g is None:
                missing_graphs.append(url)
                continue
            inv_outputs = {
                (o["identifier"] if isinstance(o, dict) else str(o).split()[0]): (o.get("usage_text") if isinstance(o, dict) else None)
                for o in matched_g.get("outputs", [])
            }
            for out_node in sg.get("outputs", []):
                out_id = out_node.get("identifier") if isinstance(out_node, dict) else str(out_node)
                if out_id and out_id not in inv_outputs:
                    missing_outputs.append({"graph": url, "output": out_id})
                elif out_id and not inv_outputs.get(out_id):
                    unverified_usages.append({"graph": url, "output": out_id, "usage": "unknown"})
        verified = not missing_graphs and not missing_outputs
        return {
            "archive_content_verified": verified,
            "material_usage_verified": verified and not unverified_usages,
            "state": "verified" if verified else "archive_mismatch",
            "missing_graphs": missing_graphs,
            "missing_outputs": missing_outputs,
            "unverified_usages": unverified_usages,
        }

    def op_publish_sbsar(self, args):
        package = self.resolve(args["package"], "package")
        self.editable(package)
        if not package.getFilePath() or package.isModified():
            raise PreconditionError("saved_clean_package_required", "Save the SBS package before publishing its exact saved state.")
        self.file_path(package.getFilePath(), exists=True, suffix=".sbs")
        path = self.file_path(args["path"], suffix=".sbsar", overwrite=args.get("overwrite", False))

        def work(job):
            self.validate_reference(package, "package")
            if package.isModified():
                raise PreconditionError("package_changed", "Package changed after publish was queued; save it again.")
            exporter = sdk("sbs.sdsbsarexporter", "SDSBSARExporter").sNew()
            exporter.setCompressionMode(sdk("sbs.sdsbsarexporter", "SDCompressionMode")[args.get("compression", "Auto")])
            for key, method, default in (
                ("icon", exporter.setIconEnabled, True),
                ("expose_output_size", exporter.setExposeOutputSize, True),
                ("expose_pixel_size", exporter.setExposePixelSize, False),
                ("expose_random_seed", exporter.setExposeRandomSeed, True),
            ):
                method(args.get(key, default))
            self.file_path(path, overwrite=args.get("overwrite", False))

            target = Path(path)
            prior = _probe_file(target)
            file_record = {
                "path": path,
                "stage": "pending",
                "prior_exists": prior["exists"],
                "prior_sha256": prior["sha256"],
                "ownership": "preexisting" if prior["exists"] else "job_created",
            }
            try:
                exporter.exportPackageToSBSAR(package, path)
            except NATIVE_ERRORS as exc:
                after = _probe_file(target)
                outcome = _classify_post_error(prior, after)
                file_record.update(
                    stage="unknown" if outcome != "unchanged" else "failed_unchanged",
                    file_outcome=outcome,
                    bytes=after["bytes"],
                    sha256=after["sha256"],
                )
                raise HostError(
                    getattr(exc, "code", "sbsar_publish_failed"),
                    str(exc),
                    {
                        "changes_applied": outcome != "unchanged",
                        "file_record": file_record,
                        "files": [file_record] if outcome in ("written_despite_error", "modified_despite_error") else [],
                    },
                ) from exc

            after = _probe_file(target)
            if not after["is_file"] or after["bytes"] <= 0:
                file_record.update(stage="missing", bytes=after["bytes"], sha256=None)
                raise HostError(
                    "sbsar_output_missing",
                    "Native publisher returned without a nonempty SBSAR file.",
                    {"changes_applied": False, "file_record": file_record},
                )
            if (
                prior["exists"]
                and prior["sha256"] is not None
                and after["sha256"] == prior["sha256"]
                and after["bytes"] == prior["bytes"]
                and after["mtime_ns"] == prior["mtime_ns"]
            ):
                file_record.update(stage="unchanged", native_save_noop=True, bytes=after["bytes"], sha256=after["sha256"])
                raise HostError(
                    "sbsar_publish_noop",
                    "Native publisher left existing nonempty SBSAR file unchanged.",
                    {"changes_applied": False, "file_record": file_record},
                )

            # DS-02: Mark written BEFORE secondary post-process metadata reads.
            file_record.update(stage="written", bytes=after["bytes"], sha256=after["sha256"])

            metadata_errors = []
            source_info = None
            source_graphs = []
            try:
                source_info = self.package_info(package)
            except NATIVE_ERRORS as meta_exc:
                metadata_errors.append({"field": "package_info", "code": getattr(meta_exc, "code", type(meta_exc).__name__), "message": str(meta_exc)})
            try:
                graphs = [r for r in package.getChildrenResources(True) if isinstance(r, sdk("sbs.sdsbscompgraph", "SDSBSCompGraph"))]
                source_graphs = [
                    {
                        "url": g.getUrl(),
                        "exposed": g.getExposedInSBSAR(),
                        "outputs": [self.node_info(n, g, True) for n in g.getOutputNodes()],
                    }
                    for g in graphs
                ]
            except NATIVE_ERRORS as meta_exc:
                metadata_errors.append({"field": "source_graphs", "code": getattr(meta_exc, "code", type(meta_exc).__name__), "message": str(meta_exc)})

            if metadata_errors:
                raise HostError(
                    "sbsar_postprocess_failed",
                    "SBSAR file was written to disk, but secondary post-process metadata inspection failed.",
                    {
                        "changes_applied": True,
                        "files": [file_record],
                        "file_record": file_record,
                        "source": source_info,
                        "source_graphs": source_graphs,
                        "metadata_errors": metadata_errors,
                        "archive_content_verified": False,
                        "receiver_import_verified": False,
                    },
                )

            # D05: Never mark archive_content_verified=True from file size alone.
            verification = self.verify_sbsar_archive(source_graphs, None)
            return {
                "path": path,
                "stage": "written",
                "bytes": after["bytes"],
                "sha256": after["sha256"],
                "file_record": file_record,
                "source": source_info,
                "source_graphs": source_graphs,
                "archive_verification": verification,
                "archive_content_verified": verification["archive_content_verified"],
                "material_usage_verified": verification["material_usage_verified"],
                "receiver_import_verified": False,
            }

        return self.queue_job("designer_publish_sbsar", work)

    def op_color_info(self, args):
        engine = self.app.getColorManagementEngine()
        models = sdk("sdmaterialmodeldescription", "SDMaterialModelDescription").sGetAllMaterialModelDescriptions()
        return {"engine": None if engine is None else {"name": engine.getName(), "working": engine.getWorkingColorSpaceName(),
                    "raw": engine.getRawColorSpaceName(), "spaces": [v.get() for v in engine.getColorSpaces() or []],
                    "ocio_config": engine.getOCIOConfigFileName(), "lab_conversion": engine.canConvertLabColorToWorkingColorSpace()},
                "material_models": [{"identifier": m.getIdentifier().get(), "label": m.getLabel().get()} for m in models]}

    def op_color_convert(self, args):
        api = sdk("sdcolorspace", "SDColorSpace")
        value = args["value"]
        if type(value) in (int, float):
            return {"value": api.sConvert(number(value, "double"), args["source"], args["destination"])}
        if isinstance(value, list) and len(value) in (3, 4):
            native = vector(value, "ColorRGB" if len(value) == 3 else "ColorRGBA")
            method = api.sConvertColorRGB if len(value) == 3 else api.sConvertColorRGBA
            return {"value": plain_vector(method(native, args["source"], args["destination"]))}
        raise PreconditionError("invalid_color", "Use a scalar or RGB/RGBA list.")

    def op_color_engine_convert(self, args):
        if args["mode"] not in ("working_to_display", "lab_to_working"):
            raise PreconditionError("color_conversion_mode", "Use working_to_display or lab_to_working.")
        engine = self.app.getColorManagementEngine()
        if engine is None:
            raise PreconditionError("color_engine_unavailable", "Designer has no active color management engine.")
        value = vector(args["value"], "ColorRGB")
        if args["mode"] == "working_to_display":
            converted = engine.convertWorkingColorSpaceToDisplayColorSpace(value)
        else:
            if not engine.canConvertLabColorToWorkingColorSpace():
                raise PreconditionError("lab_conversion_unavailable", "The active engine does not support Lab-to-working conversion.")
            converted = engine.convertLabColorSpaceToWorkingColorSpace(value)
        return {"value": plain_vector(converted), "mode": args["mode"], "engine": engine.getName(),
                "working_color_space": engine.getWorkingColorSpaceName(),
                "display_color_space": None, "display_color_space_state": "no_public_display_name_getter",
                "document_modified": False, "file_conversion_performed": False}

    def _interop_load_generation(self, package):
        pkg_id = package_key(package)
        lifetimes = getattr(self, "_package_lifetimes", {})
        if pkg_id not in lifetimes:
            lifetimes[pkg_id] = str(uuid.uuid4())
        return pkg_id, lifetimes[pkg_id]

    def op_interop_status(self, args):
        manager = self.app.getAppInteropMgr()
        if manager is None:
            return {"available": False, "fallback": "Export SBS/SBSAR/textures explicitly."}
        result = {
            "available": True,
            "enabled": manager.isEnabled(),
            "painter_installed": manager.isPainterInstalled(),
            "sampler_installed": manager.isSamplerInstalled(),
            "stager_installed": manager.isStagerInstalled(),
            "bridge_installed": manager.isBridgeInstalled(),
            "save_sbs_before_sending": manager.saveSBSBeforePublishingOrSending(),
            "last_error": manager.getLastErrorMessage(),
            "receiver_confirmed": False,
            "receiver_import_verified": False,
        }
        if "package" in args:
            package = self.resolve(args["package"], "package")
            pkg_id, load_gen = self._interop_load_generation(package)
            result["has_been_sent"] = manager.hasPackageBeenSent(package)
            result["load_generation"] = load_gen
            result["history"] = list(self._sent.get((pkg_id, load_gen), []))
        return result

    def op_interop_send(self, args):
        import time
        package = self.resolve(args["package"], "package")
        self.editable(package)
        manager = self.app.getAppInteropMgr()
        if manager is None or not manager.isEnabled():
            raise PreconditionError("interop_unavailable", "Native interop is unavailable/disabled; use explicit SBS/SBSAR/texture export.")
        destination = args["destination"]
        installed = {
            "painter": manager.isPainterInstalled,
            "sampler": manager.isSamplerInstalled,
            "stager": manager.isStagerInstalled,
            "bridge": manager.isBridgeInstalled,
        }
        if destination in installed and not installed[destination]():
            raise PreconditionError("receiver_not_installed", "Interop does not report the target app installed.")
        if destination == "resend" and not manager.hasPackageBeenSent(package):
            raise PreconditionError("not_sent", "Package has no native send history.")
        source_path = package.getFilePath()
        if not source_path or package.isModified():
            raise PreconditionError("saved_clean_package_required", "Save the package before send to avoid implicit save dialogs.")
        methods = {
            "painter": manager.sendPackageToPainter,
            "sampler": manager.sendPackageToSampler,
            "stager": manager.sendPackageToStager,
            "player": manager.sendPackageToPlayer,
            "bridge": manager.showPackageInBridge,
            "resend": manager.resendPackage,
        }
        pkg_id, load_gen = self._interop_load_generation(package)
        source_digest = _sha256_path(Path(source_path))
        request_id = getattr(self, "_current_request_id", None) or str(uuid.uuid4())

        previous = manager.getLastErrorMessage() or ""
        methods[destination](package)
        current = manager.getLastErrorMessage() or ""

        if not current:
            error_attribution = "none"
        elif current != previous:
            error_attribution = "attributed_error"
        else:
            # DS-08: Repeated identical non-empty last_error cannot be attributed cleanly;
            # never silently treat as success and forbid auto-retransmission.
            error_attribution = "error_attribution_unknown"

        composite_key = (pkg_id, load_gen, source_digest, destination, request_id)
        record = {
            "send_key": [str(pkg_id), load_gen, source_digest, destination, request_id],
            "package_id": str(pkg_id),
            "package_uid": package.getUID(),
            "load_generation": load_gen,
            "digest": source_digest,
            "source_path": source_path,
            "destination": destination,
            "request_id": request_id,
            "time": time.time(),
            "dispatch_returned": True,
            "native_call_returned": True,
            "has_been_sent": manager.hasPackageBeenSent(package),
            "last_error": current,
            "previous_error": previous,
            "error_changed": current != previous,
            "error_attribution": error_attribution,
            "receiver_confirmed": False,
            "receiver_import_verified": False,
            "auto_retransmit_allowed": error_attribution == "none",
        }
        self._sent.setdefault((pkg_id, load_gen), []).append(record)
        sent_index = getattr(self, "_sent_index", None)
        if sent_index is None:
            sent_index = {}
            self._sent_index = sent_index
        sent_index[composite_key] = record

        if error_attribution == "attributed_error":
            raise HostError("interop_send_error", current, record)
        if error_attribution == "error_attribution_unknown":
            return {
                "status": "outcome_unknown",
                "changes_applied": "unknown",
                "effect_scope": "unknown",
                "error": {
                    "code": "interop_error_attribution_unknown",
                    "message": "Non-empty last_error repeated identically after dispatch; error attribution is unknown. Do not auto-retransmit.",
                    "data": record,
                },
                "data": record,
                "dispatch_returned": True,
                "error_attribution": "error_attribution_unknown",
                "receiver_confirmed": False,
                "auto_retransmit_allowed": False,
            }
        return record
