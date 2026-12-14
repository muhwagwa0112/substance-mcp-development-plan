"""Explicit package dependency observation and the public native reload route."""
from pathlib import Path

from substance_mcp_common.errors import PreconditionError, HostError
from .base import package_key, NATIVE_ERRORS
from .packages import verify_sbs_backup


class Dependencies:
    def dependency_state(self, package, recursive=True):
        result, seen = [], {package_key(package)}
        def visit(owner, depth):
            if depth > 32:
                raise PreconditionError("dependency_depth", "Package dependencies exceed depth 32.")
            try:
                deps = list(owner.getDependencies() or [])
            except NATIVE_ERRORS as exc:
                result.append({
                    "owner_uid": owner.getUID(),
                    "depth": depth,
                    "unreadable": True,
                    "error": str(exc),
                })
                return
            for dependency in deps:
                native = dependency.getPackage()
                path = dependency.getFilePath()
                resolved_path = native.getFilePath() if native is not None else None
                file = Path(resolved_path or path) if resolved_path or path else None
                exists = bool(file is not None and file.is_absolute() and file.is_file())
                record = {"owner_uid": owner.getUID(), "depth": depth, "declared_path": path,
                          "loaded": native is not None, "resolved_path": resolved_path,
                          "file_exists": exists, "package": self.package_info(native) if native is not None else None}
                if exists:
                    stat = file.stat()
                    record["disk"] = {"bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}
                result.append(record)
                if recursive and native is not None and package_key(native) not in seen:
                    seen.add(package_key(native))
                    visit(native, depth + 1)
        visit(package, 0)
        return result

    def compare_package_with_backup(self, package, backup_path):
        """Compare live package identifiers and dependencies against an isolated .sbs copy (DS-07)."""
        live_ids = sorted(
            r.getIdentifier() for r in (package.getChildrenResources(True) or [])
            if getattr(r, "getIdentifier", None) and r.getIdentifier()
        )
        live_deps = sorted(
            d.getFilePath() for d in (package.getDependencies() or [])
            if d.getFilePath()
        )
        check = verify_sbs_backup(
            backup_path,
            expected_identifiers=live_ids,
            expected_dependencies=live_deps,
        )
        backup_ids = set(check.get("observed_identifiers") or ())
        live_id_set = set(live_ids)
        return {
            "backup_valid": check["valid_recovery_basis"],
            "identifiers_match": live_id_set == backup_ids,
            "added_in_live": sorted(live_id_set - backup_ids),
            "removed_from_live": sorted(backup_ids - live_id_set),
            "verification": check,
        }

    def op_package_dependencies(self, args):
        package = self.resolve(args["package"], "package")
        return {"package": self.package_info(package),
                "dependencies": self.dependency_state(package, args.get("recursive", True)),
                "mutation_route": "package_dependencies_update reloads the saved owning source with updatePackages=True; no dependency path setter exists in this SDK"}

    def op_package_dependencies_update(self, args):
        package = self.resolve(args["package"], "package")
        self.editable(package)
        path = self.file_path(package.getFilePath(), exists=True, suffix=".sbs")
        before = self.dependency_state(package)
        for dependency in before:
            if dependency["package"] is not None:
                dependency["package"].pop("ref", None)
        dirty = [self.package_info(p) for p in self.app.getPackageMgr().getPackages()
                 if p.isModified() and (package_key(p) == package_key(package)
                    or any(d["package"] and d["package"]["uid"] == p.getUID() for d in before))]
        if dirty:
            raise PreconditionError("unsaved_dependency_changes", "Save the owner and modified loaded dependencies before updating from disk.",
                                    {"packages": dirty})
        uid = package.getUID()
        updated = self.app.getPackageMgr().loadUserPackage(path, True, True)
        # The native loader can emit lifecycle callbacks or change user packages.
        # Publish only references from the resulting common document epoch.
        self.ctx.sync_document()
        if updated is None:
            raise HostError("dependency_update_failed", "Native package loader returned no package.")
        if updated.getUID() != uid:
            raise HostError("package_identity_changed", "The package on disk has a different UID; inspect the loaded document before editing.",
                            {"before_uid": uid, "after": self.package_info(updated)})
        after = self.dependency_state(updated)
        return {"package": self.package_info(updated), "before": before, "after": after,
                "native_call_returned": True, "update_packages": True, "reload_if_modified": True,
                "source_content_changed": "not_inferred_from_loader_success",
                "files_written_by_adapter": False, "references_may_require_refresh": True}
