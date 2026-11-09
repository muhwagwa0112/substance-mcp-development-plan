from pathlib import Path

from substance_mcp_common.errors import PreconditionError, HostError
from .codec import sdk, cls_name, plain_vector, vector, number
from .base import NATIVE_ERRORS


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

    def save_texture(self, texture, path, color_space=""):
        texture.save(path, color_space)
        target = Path(path)
        if not target.is_file() or not target.stat().st_size:
            raise HostError("texture_output_missing", "Native texture save produced no nonempty output file.", {"path": path})
        return {"path": path, "bytes": target.stat().st_size, "texture": self.texture_info(texture),
                "destination_color_space": color_space or None, "conversion": "none" if not color_space else "native_color_transform",
                "file_encoding": target.suffix.lower()[1:], "file_bit_depth": "encoder_selected_by_native_save; native buffer format is reported separately"}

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
        allowed = {"node", "output", "path", "color_space"}
        for item in outputs:
            if not isinstance(item, dict) or set(item) - allowed or {"node", "output", "path"} - set(item):
                raise PreconditionError("invalid_export", "Each output requires node, output and path; optional color_space.")
            node = self.node(item["node"], graph)
            self.prop(node, item["output"], "Output")
            if not isinstance(item.get("color_space", ""), str):
                raise PreconditionError("invalid_color_space", "color_space must be a string.")
            path = self.file_path(item["path"], overwrite=args.get("overwrite", False))
            normalized = str(Path(path).resolve()).casefold()
            if normalized in paths:
                raise PreconditionError("duplicate_output_path", "Two outputs cannot overwrite the same file.")
            paths.add(normalized)
            jobs.append((node, item["output"], path, item.get("color_space", "")))
        exchange = args.get("exchange", {})
        if set(exchange) - {"normal_convention", "physical_size", "notes"}:
            raise PreconditionError("unknown_exchange_metadata", "Use normal_convention, physical_size and/or notes; output usages are read from the graph.")
        return jobs

    def op_export_outputs(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        entries = self.export_specs(graph, args)
        def work(job):
            completed = []
            try:
                self.validate_reference(graph, "graph")
                graph.compute()
                for i, (node, output, path, color_space) in enumerate(entries):
                    self.validate_reference(node, "node")
                    # Do not overwrite an intervening external file creation.
                    self.file_path(path, overwrite=args.get("overwrite", False))
                    texture = self.output_texture(node, output)
                    entry = self.save_texture(texture, path, color_space)
                    entry.update(node_id=node.getIdentifier(), output=output,
                                 annotations=[p for p in self.properties_info(node, "Annotation")])
                    completed.append(entry)
                    job.update((i + 1) / len(entries), {"exported": completed})
            except NATIVE_ERRORS as exc:
                raise HostError(getattr(exc, "code", "export_failed"), str(exc),
                    {"changes_applied": bool(completed), "files": completed, "recovery": "Completed output files are retained; inspect before retry.", "native_compute_may_have_run": True}) from exc
            return {"files": completed, "graph": self.graph_context(graph), "exchange": args.get("exchange", {}),
                    "exchange_metadata_state": "caller_declared_normal_convention_and_physical_size; no implicit channel conversion",
                    "material_semantics_verified": False}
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
            for key, method, default in (("icon", exporter.setIconEnabled, True), ("expose_output_size", exporter.setExposeOutputSize, True),
                    ("expose_pixel_size", exporter.setExposePixelSize, False), ("expose_random_seed", exporter.setExposeRandomSeed, True)):
                method(args.get(key, default))
            self.file_path(path, overwrite=args.get("overwrite", False))
            exporter.exportPackageToSBSAR(package, path)
            if not Path(path).is_file() or not Path(path).stat().st_size:
                raise HostError("sbsar_output_missing", "Native publisher returned without a nonempty SBSAR file.")
            graphs = [r for r in package.getChildrenResources(True) if isinstance(r, sdk("sbs.sdsbscompgraph", "SDSBSCompGraph"))]
            return {"path": path, "bytes": Path(path).stat().st_size, "source": self.package_info(package),
                    "source_graphs": [{"url": g.getUrl(), "exposed": g.getExposedInSBSAR(),
                        "outputs": [self.node_info(n, g, True) for n in g.getOutputNodes()]} for g in graphs],
                    "archive_content_verified": False, "receiver_import_verified": False}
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

    def op_interop_status(self, args):
        manager = self.app.getAppInteropMgr()
        if manager is None:
            return {"available": False, "fallback": "Export SBS/SBSAR/textures explicitly."}
        result = {"available": True, "enabled": manager.isEnabled(), "painter_installed": manager.isPainterInstalled(),
                  "sampler_installed": manager.isSamplerInstalled(), "stager_installed": manager.isStagerInstalled(), "bridge_installed": manager.isBridgeInstalled(),
                  "save_sbs_before_sending": manager.saveSBSBeforePublishingOrSending(), "last_error": manager.getLastErrorMessage(),
                  "receiver_import_verified": False}
        if "package" in args:
            package = self.resolve(args["package"], "package")
            result["has_been_sent"] = manager.hasPackageBeenSent(package)
            result["history"] = list(self._sent.get(package.getUID(), []))
        return result

    def op_interop_send(self, args):
        import time
        package = self.resolve(args["package"], "package")
        self.editable(package)
        manager = self.app.getAppInteropMgr()
        if manager is None or not manager.isEnabled():
            raise PreconditionError("interop_unavailable", "Native interop is unavailable/disabled; use explicit SBS/SBSAR/texture export.")
        destination = args["destination"]
        installed = {"painter": manager.isPainterInstalled, "sampler": manager.isSamplerInstalled, "stager": manager.isStagerInstalled, "bridge": manager.isBridgeInstalled}
        if destination in installed and not installed[destination]():
            raise PreconditionError("receiver_not_installed", "Interop does not report the target app installed.")
        if destination == "resend" and not manager.hasPackageBeenSent(package):
            raise PreconditionError("not_sent", "Package has no native send history.")
        if not package.getFilePath() or package.isModified():
            raise PreconditionError("saved_clean_package_required", "Save the package before send to avoid implicit save dialogs.")
        methods = {"painter": manager.sendPackageToPainter, "sampler": manager.sendPackageToSampler,
                   "stager": manager.sendPackageToStager, "player": manager.sendPackageToPlayer,
                   "bridge": manager.showPackageInBridge, "resend": manager.resendPackage}
        previous = manager.getLastErrorMessage()
        methods[destination](package)
        current = manager.getLastErrorMessage()
        result = {"package_uid": package.getUID(), "source_path": package.getFilePath(), "destination": destination,
                  "time": time.time(), "native_call_returned": True, "has_been_sent": manager.hasPackageBeenSent(package),
                  "last_error": current, "error_changed": current != previous, "receiver_import_verified": False}
        self._sent.setdefault(package.getUID(), []).append(result)
        if current and current != previous:
            raise HostError("interop_send_error", current, result)
        return result
