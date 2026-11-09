"""Bounded source-library metadata discovery; the worker never calls sd/Qt."""
from pathlib import Path
import threading
from xml.etree import ElementTree

from substance_mcp_common.errors import HostError, PreconditionError
from .codec import sdk


def source_resources(path, cancelled):
    records, elements, resources = [], [], []
    for event, element in ElementTree.iterparse(path, events=("start", "end")):
        if cancelled.is_set():
            return None
        if event == "start":
            parent = elements[-1] if elements else None
            elements.append(element)
            if parent is not None and parent.tag == "content" and element.tag in ("graph", "function", "group"):
                resources.append({"element": element, "kind": element.tag, "identifier": "", "label": "", "description": "", "category": "", "tags": ""})
            continue
        parent = elements[-2] if len(elements) > 1 else None
        if resources:
            current = resources[-1]
            if parent is current["element"] and element.tag == "identifier":
                current["identifier"] = element.get("v", "")
            elif (parent is not None and parent.tag == "attributes" and len(elements) > 2
                  and elements[-3] is current["element"] and element.tag in ("label", "description", "category", "tags")):
                current[element.tag] = element.get("v", "")
            if element is current["element"]:
                if current["kind"] in ("graph", "function"):
                    record = {k: v for k, v in current.items() if k != "element"}
                    record["resource_path"] = "/".join(r["identifier"] for r in resources if r["identifier"])
                    records.append(record)
                resources.pop()
        elements.pop()
        element.clear()
    return records


class LibraryIndex:
    def op_library_load(self, args):
        path = self.file_path(args["path"], exists=True)
        if not self.installed_library_path(path) or Path(path).suffix.lower() not in (".sbs", ".sbsar"):
            raise PreconditionError("installed_library_path", "Select an SBS/SBSAR inside the SDK's actual default resources directory.")
        manager = self.app.getPackageMgr()
        existing = next((p for p in manager.getPackages()
                         if p.getFilePath() and Path(p.getFilePath()).resolve() == Path(path).resolve()), None)
        package = existing if existing is not None else manager.loadUserPackage(path, False, False)
        if package is None:
            raise HostError("library_load_failed", "Native library loading returned no package.")
        # The SDK only offers loadUserPackage. It changes the native user set;
        # rotate the common epoch before publishing any new opaque reference.
        self.ctx.sync_document()
        return {"package": self.package_info(package),
                "resources": [self.resource_info(r) for r in package.getChildrenResources(True)],
                "already_loaded": existing is not None, "adapter_editable": False,
                "native_load_route": "loadUserPackage(updatePackages=False,reloadIfModified=False)",
                "execution_verified": False}

    def queue_library_search(self, root, query, loaded, definitions, args):
        from PySide6.QtCore import QTimer
        if not root.is_dir():
            raise PreconditionError("library_directory_missing", "The SDK's default library path is not an existing directory.", {"path": str(root)})
        files = sorted(p for p in root.rglob("*.sbs") if p.is_file())
        compiled = sorted(str(p) for p in root.rglob("*.sbsar") if p.is_file())
        stop = threading.Event()
        state = {"done": False, "completed": 0, "matches": [], "errors": [], "cancelled": False}
        cache = getattr(self, "_library_metadata_cache", None)
        if cache is None:
            cache = self._library_metadata_cache = {}
        limit, offset = args.get("limit", 100), args.get("offset", 0)
        if type(limit) is not int or not 1 <= limit <= 500 or type(offset) is not int or offset < 0:
            raise PreconditionError("library_page", "Use nonnegative offset and limit from 1 to 500.")
        job = self.ctx.jobs.create("designer_library_search")
        timer = QTimer()
        timer.setInterval(100)
        self._timers.append(timer)
        def cleanup():
            stop.set()
            timer.stop()
            timer.deleteLater()
            if timer in self._timers:
                self._timers.remove(timer)
        job.add_cleanup(cleanup)
        def cancel():
            stop.set()
            return True
        job.set_cancel(cancel)
        def scan():
            try:
                for path in files:
                    if stop.is_set():
                        state["cancelled"] = True
                        return
                    try:
                        stat = path.stat()
                        key = (str(path), stat.st_size, stat.st_mtime_ns)
                        records = cache.get(key)
                        if records is None:
                            records = source_resources(path, stop)
                            if records is None:
                                state["cancelled"] = True
                                return
                            after = path.stat()
                            if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                                raise RuntimeError("Library source changed while it was being indexed.")
                            cache[key] = records
                        for record in records:
                            searchable = " ".join([str(path)] + [str(record[k]) for k in ("resource_path", "label", "description", "tags", "category")]).casefold()
                            if query in searchable:
                                state["matches"].append({**record, "package_path": str(path), "state": "source_metadata_not_native_loaded"})
                    except Exception as exc:
                        state["errors"].append({"path": str(path), "error": type(exc).__name__, "message": str(exc)})
                    state["completed"] += 1
            finally:
                state["done"] = True
        def poll():
            try:
                self.ctx.sync_document(fingerprint=False)
                if job.state == "queued":
                    job.start()
                if job.state not in ("running", "cancelling"):
                    return
                job.update(state["completed"] / max(1, len(files)), {"source_files_indexed": state["completed"], "source_files_total": len(files)})
                if not state["done"]:
                    return
                result = {"loaded_resources": loaded, "definitions": definitions, "library_root": str(root),
                          "source_files_indexed": state["completed"], "source_files_total": len(files), "total": len(state["matches"]),
                          "items": state["matches"][offset:offset + limit], "offset": offset,
                          "next_offset": offset + limit if offset + limit < len(state["matches"]) else None,
                          "compiled_packages_require_native_load": compiled,
                          "errors": state["errors"], "native_execution_verified": False,
                          "scope": "actual_source_resource_metadata; load_package_then_select_exact_native_resource_for_instantiation"}
                if state["cancelled"] or stop.is_set():
                    job.finish("cancelled", result)
                elif state["errors"]:
                    job.fail("library_index_failed", "Some library files could not be indexed; partial discoveries are retained.", result)
                else:
                    job.succeed(result)
            except Exception as exc:
                job.fail(getattr(exc, "code", "library_index_failed"), str(exc), getattr(exc, "data", None))
        timer.timeout.connect(poll)
        timer.start()
        threading.Thread(target=scan, name="designer-library-metadata", daemon=True).start()
        return job.accepted({"cancellable": True, "source_files_total": len(files), "scope": "file_metadata_only; worker_never_calls_sd_or_Qt"})
