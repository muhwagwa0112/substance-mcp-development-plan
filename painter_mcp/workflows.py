"""Pure durable workflow orchestration for Painter material authoring pipelines (P07).

Connects substance_mcp_common.workflow_store.WorkflowStore, execute_ready_stage/resume_run,
MaterialOutputSpec, and staged artifact publication to Painter's low-level MCP tools.
Never mutates the original source .spp project; always works on an explicit clone,
saves to a distinct target path, verifies reopen/readback, and supports crash-safe resume.
"""
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import time

from substance_mcp_common.artifacts import (
    prepare_artifact_set,
    publish_artifact_set,
    verify_staged_set,
)
from substance_mcp_common.errors import PreconditionError
from substance_mcp_common.output_spec import (
    MaterialOutputSpec,
    normalize_output_spec,
)
from substance_mcp_common.workflow_store import WorkflowStore
from substance_mcp_common.workflows import RunResult, execute_ready_stage, resume_run


def _canonical_path(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PreconditionError("invalid_workflow_path", "Workflow path must be a non-empty string.")
    resolved = Path(value).expanduser().resolve()
    return os.path.normcase(os.path.normpath(str(resolved)))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _spec_digest(spec: MaterialOutputSpec) -> str:
    payload = {
        "product": spec.product,
        "material_model": spec.material_model,
        "entries": [
            {
                "key": e.key, "relative_path": e.relative_path, "required": e.required,
                "width": e.width, "height": e.height, "sample_type": e.sample_type,
                "bit_depth": e.bit_depth, "channels": e.channels, "usage": e.usage,
                "color_role": e.color_role, "file_format": e.file_format,
                "texture_set": e.texture_set, "udim": e.udim,
            }
            for e in spec.entries
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MaterialRecipeTemplate:
    name: str
    style: str
    texture_set: str
    palette: tuple = ((0.5, 0.5, 0.5),)
    physical_scale_cm: float = 100.0
    macro_variation: dict = field(default_factory=dict)
    meso_variation: dict = field(default_factory=dict)
    micro_variation: dict = field(default_factory=dict)
    roughness_range: tuple[float, float] = (0.2, 0.8)
    normal_height_range: tuple[float, float] = (-0.5, 0.5)
    directionality: str = "isotropic"
    wear_edge_dirt_masks: dict = field(default_factory=dict)
    udim_tiles: tuple[int, ...] = ()
    seed: int = 0
    resources: tuple[str, ...] = ()
    parameters: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict) -> "MaterialRecipeTemplate":
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            raise PreconditionError("invalid_recipe_template", "recipe_template must be a dict or MaterialRecipeTemplate.")
        return cls(
            name=str(raw.get("name", "")).strip(),
            style=str(raw.get("style", "")).strip(),
            texture_set=str(raw.get("texture_set", "")).strip(),
            palette=tuple(tuple(c) for c in (raw.get("palette") or ((0.5, 0.5, 0.5),))),
            physical_scale_cm=float(raw.get("physical_scale_cm", 100.0)),
            macro_variation=dict(raw.get("macro_variation") or {}),
            meso_variation=dict(raw.get("meso_variation") or {}),
            micro_variation=dict(raw.get("micro_variation") or {}),
            roughness_range=tuple(raw.get("roughness_range", (0.2, 0.8))),
            normal_height_range=tuple(raw.get("normal_height_range", (-0.5, 0.5))),
            directionality=str(raw.get("directionality", "isotropic")),
            wear_edge_dirt_masks=dict(raw.get("wear_edge_dirt_masks") or {}),
            udim_tiles=tuple(int(t) for t in (raw.get("udim_tiles") or ())),
            seed=int(raw.get("seed", 0)),
            resources=tuple(raw.get("resources") or ()),
            parameters=dict(raw.get("parameters") or {}),
        )

    def referenced_resources(self) -> list[str]:
        urls = list(self.resources)
        for mask_cfg in self.wear_edge_dirt_masks.values():
            if isinstance(mask_cfg, dict) and isinstance(mask_cfg.get("resource"), str):
                urls.append(mask_cfg["resource"])
        return list(dict.fromkeys(urls))

    def validate(self, catalog=None) -> None:
        if not self.name or not self.style or not self.texture_set:
            raise PreconditionError("invalid_recipe_template", "MaterialRecipeTemplate requires non-empty name, style, and texture_set.")
        if not math.isfinite(self.physical_scale_cm) or self.physical_scale_cm <= 0:
            raise PreconditionError("invalid_recipe_template", "physical_scale_cm must be a positive finite number.")
        if (len(self.roughness_range) != 2 or not all(math.isfinite(v) for v in self.roughness_range)
                or not (0.0 <= self.roughness_range[0] <= self.roughness_range[1] <= 1.0)):
            raise PreconditionError("invalid_recipe_template", "roughness_range must be [lo, hi] within [0.0, 1.0].")
        if (len(self.normal_height_range) != 2 or not all(math.isfinite(v) for v in self.normal_height_range)
                or self.normal_height_range[0] > self.normal_height_range[1]):
            raise PreconditionError("invalid_recipe_template", "normal_height_range must be ordered finite [lo, hi].")
        if self.directionality not in {"isotropic", "anisotropic_u", "anisotropic_v", "gravity"}:
            raise PreconditionError("invalid_recipe_template", f"Unsupported directionality: {self.directionality}")
        if catalog is not None:
            missing = [url for url in self.referenced_resources() if url not in catalog]
            if missing:
                raise PreconditionError(
                    "unknown_catalog_resource",
                    "MaterialRecipeTemplate references resources not present in the verified runtime catalog.",
                    {"missing_resources": missing},
                )

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "style": self.style,
            "texture_set": self.texture_set,
            "palette": [list(c) for c in self.palette],
            "physical_scale_cm": self.physical_scale_cm,
            "macro_variation": dict(self.macro_variation),
            "meso_variation": dict(self.meso_variation),
            "micro_variation": dict(self.micro_variation),
            "roughness_range": list(self.roughness_range),
            "normal_height_range": list(self.normal_height_range),
            "directionality": self.directionality,
            "wear_edge_dirt_masks": dict(self.wear_edge_dirt_masks),
            "udim_tiles": list(self.udim_tiles),
            "seed": self.seed,
            "resources": list(self.resources),
            "parameters": dict(self.parameters),
        }


@dataclass(frozen=True)
class PainterMaterialWorkflowConfig:
    source_project_path: str
    work_dir: str
    save_as_path: str
    output_dir: str
    output_spec: MaterialOutputSpec | dict
    recipe_template: MaterialRecipeTemplate | dict
    import_resources: tuple[dict, ...] = ()
    bake_request: dict | None = None
    export_config: dict | None = None
    preview_dir: str | None = None
    overwrite_outputs: bool = False
    overwrite_save_as: bool = False
    catalog_resources: frozenset[str] | None = None

    def normalized(self) -> dict:
        src = Path(self.source_project_path).expanduser().resolve()
        if not src.is_file() or src.suffix.lower() != ".spp":
            raise PreconditionError("source_project_missing", f"Source .spp project does not exist: {src}")
        save_dst = Path(self.save_as_path).expanduser().resolve()
        if save_dst.suffix.lower() != ".spp":
            raise PreconditionError("invalid_save_as_path", "save_as_path must be an absolute .spp path.")
        if _canonical_path(str(src)) == _canonical_path(str(save_dst)):
            raise PreconditionError(
                "source_project_mutation_forbidden",
                "save_as_path must differ from source_project_path; the original source .spp is never mutated.",
                {"source_project_path": str(src), "save_as_path": str(save_dst)},
            )
        work = Path(self.work_dir).expanduser().resolve()
        clone_path = (work / f"{src.stem}.working_clone.spp").resolve()
        if _canonical_path(str(clone_path)) == _canonical_path(str(src)):
            raise PreconditionError("source_project_mutation_forbidden", "Working clone path collides with source_project_path.")
        if _canonical_path(str(clone_path)) == _canonical_path(str(save_dst)):
            raise PreconditionError("workflow_path_collision", "Working clone path must differ from final save_as_path.")
        out_dir = Path(self.output_dir).expanduser().resolve()
        prev_dir = Path(self.preview_dir).expanduser().resolve() if self.preview_dir else None
        if prev_dir is not None and _canonical_path(str(prev_dir)) == _canonical_path(str(out_dir)):
            raise PreconditionError("workflow_path_collision", "preview_dir must be separate from final map output_dir.")

        template = MaterialRecipeTemplate.from_dict(self.recipe_template)
        template.validate(catalog=self.catalog_resources)
        spec = normalize_output_spec(self.output_spec)
        source_sha = _sha256_file(src)

        return {
            "source_project_path": str(src),
            "source_sha256": source_sha,
            "work_dir": str(work),
            "clone_path": str(clone_path),
            "save_as_path": str(save_dst),
            "output_dir": str(out_dir),
            "preview_dir": str(prev_dir) if prev_dir else None,
            "recipe_template": template.to_dict(),
            "import_resources": list(self.import_resources),
            "bake_request": dict(self.bake_request) if self.bake_request else None,
            "export_config": dict(self.export_config) if self.export_config else None,
            "overwrite_outputs": bool(self.overwrite_outputs),
            "overwrite_save_as": bool(self.overwrite_save_as),
            "spec_digest": _spec_digest(spec),
            "spec": spec,
            "template_obj": template,
        }


def clone_source_project(source_path: str, clone_path: str, *, overwrite: bool = False) -> dict:
    """Copy source .spp to working clone without ever mutating source_path."""
    src = Path(source_path).expanduser().resolve()
    dst = Path(clone_path).expanduser().resolve()
    if _canonical_path(str(src)) == _canonical_path(str(dst)):
        raise PreconditionError("source_project_mutation_forbidden", "Refusing to clone source .spp onto itself.")
    if not src.is_file():
        raise PreconditionError("source_project_missing", f"Source project missing: {src}")
    if dst.exists() and not overwrite:
        raise PreconditionError("clone_already_exists", f"Working clone already exists: {dst}")
    src_sha = _sha256_file(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    dst_sha = _sha256_file(dst)
    if dst_sha != src_sha:
        raise PreconditionError("clone_copy_mismatch", "Working clone digest differs from source .spp.")
    return {
        "source_path": str(src),
        "source_sha256": src_sha,
        "clone_path": str(dst),
        "clone_sha256": dst_sha,
        "bytes": dst.stat().st_size,
    }


def build_owned_material_recipe(template: MaterialRecipeTemplate, stack_ref: dict,
                                *, catalog=None) -> tuple[dict, dict]:
    """Build an owned top-level group painter_layer_recipe and reproducibility receipt (P07)."""
    template = MaterialRecipeTemplate.from_dict(template)
    template.validate(catalog=catalog)
    group_name = f"MCP Material: {template.name}"
    base_color = list(template.palette[0]) if template.palette else [0.5, 0.5, 0.5]
    rough_mid = 0.5 * (template.roughness_range[0] + template.roughness_range[1])

    steps = [
        {
            "id": "owned_group",
            "operation": "painter_layer_create",
            "args": {
                "kind": "group",
                "position": {"stack": stack_ref, "where": "top"},
                "properties": {"name": group_name},
            },
        },
        {
            "id": "base_fill",
            "operation": "painter_layer_create",
            "args": {
                "kind": "fill",
                "position": {
                    "node": {"$result": {"step": "owned_group", "path": ["nodes", 0, "ref"]}},
                    "where": "inside",
                    "node_stack": "Substack",
                },
                "properties": {"name": f"{template.name}_base"},
            },
        },
    ]

    # Attach optional catalog-verified wear/edge/dirt masks inside the owned group.
    for mask_kind in sorted(template.wear_edge_dirt_masks.keys()):
        mask_cfg = template.wear_edge_dirt_masks[mask_kind]
        layer_step = f"mask_layer_{mask_kind}"
        steps.append({
            "id": layer_step,
            "operation": "painter_layer_create",
            "args": {
                "kind": "fill",
                "position": {
                    "node": {"$result": {"step": "owned_group", "path": ["nodes", 0, "ref"]}},
                    "where": "inside",
                    "node_stack": "Substack",
                },
                "properties": {"name": f"{template.name}_{mask_kind}"},
            },
        })
        steps.append({
            "id": f"add_mask_{mask_kind}",
            "operation": "painter_mask_add",
            "args": {
                "node": {"$result": {"step": layer_step, "path": ["nodes", 0, "ref"]}},
                "background": "black",
            },
        })
        if isinstance(mask_cfg, dict) and mask_cfg.get("resource"):
            steps.append({
                "id": f"gen_{mask_kind}",
                "operation": "painter_effect_create",
                "args": {
                    "kind": "generator",
                    "position": {
                        "node": {"$result": {"step": layer_step, "path": ["nodes", 0, "ref"]}},
                        "where": "inside",
                        "node_stack": "Mask",
                    },
                    "resource": mask_cfg["resource"],
                },
            })

    recipe_args = {"on_failure": "cleanup_created", "steps": steps}
    receipt = {
        "owned_group_name": group_name,
        "template_name": template.name,
        "style": template.style,
        "seed": template.seed,
        "physical_scale_cm": template.physical_scale_cm,
        "directionality": template.directionality,
        "base_color": base_color,
        "roughness_range": list(template.roughness_range),
        "roughness_midpoint": rough_mid,
        "normal_height_range": list(template.normal_height_range),
        "macro_variation": dict(template.macro_variation),
        "meso_variation": dict(template.meso_variation),
        "micro_variation": dict(template.micro_variation),
        "resource_ids": template.referenced_resources(),
        "native_parameters": dict(template.parameters),
        "texture_set": template.texture_set,
        "udim_tiles": list(template.udim_tiles),
        "step_count": len(steps),
    }
    return recipe_args, receipt


class PainterWorkflowAdapter:
    """Adapter connecting pure WorkflowStore stages to a Painter MCP client."""

    def __init__(self, client, normalized_cfg: dict, *, poll_interval: float = 0.05):
        self.client = client
        self.cfg = normalized_cfg
        self.poll_interval = poll_interval
        self._session_id = None
        self._state = {}  # runtime observations passed between stages

    def _call(self, operation: str, args: dict | None = None, *, request_id: str | None = None):
        call_args = dict(args or {})
        try:
            if request_id is not None:
                return self.client.call(operation, call_args, request_id=request_id)
        except TypeError:
            pass
        return self.client.call(operation, call_args)

    def _await_if_accepted(self, resp: dict, deadline_monotonic: float | None = None) -> dict:
        if resp.get("status") != "accepted":
            return resp
        job_id = resp.get("job_id")
        while True:
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return {
                    "status": "outcome_unknown",
                    "job_id": job_id,
                    "changes_applied": "unknown",
                    "error": {"code": "workflow_job_deadline", "message": f"Deadline expired waiting for Painter job {job_id}."},
                }
            poll = self.poll_job(job_id, deadline_monotonic=deadline_monotonic)
            if poll.get("status") != "success":
                return {
                    "status": "outcome_unknown",
                    "job_id": job_id,
                    "changes_applied": "unknown",
                    "error": poll.get("error") or {"code": "poll_failed", "message": "Job polling failed."},
                }
            job = poll.get("data") or {}
            st = job.get("state")
            if st == "succeeded":
                return {"status": "success", "job_id": job_id, "changes_applied": True, "data": job.get("data")}
            if st in ("failed", "cancelled", "outcome_unknown"):
                return {
                    "status": "outcome_unknown" if st == "outcome_unknown" else "error",
                    "job_id": job_id,
                    "changes_applied": "unknown",
                    "data": job,
                    "error": job.get("error") or {"code": "job_" + st, "message": f"Painter job ended with state {st}."},
                }
            if self.poll_interval > 0:
                time.sleep(self.poll_interval)

    def current_session(self):
        if self._session_id is not None:
            return self._session_id
        resp = self._call("painter_status", {})
        if resp.get("status") == "success" and isinstance(resp.get("data"), dict):
            self._session_id = resp["data"].get("session")
        return self._session_id

    def poll_job(self, job_id, *, deadline_monotonic=None):
        return self._call("painter_job_get", {"job_id": job_id})

    def submit(self, operation: str, args: dict, *, request_id=None, deadline_monotonic=None) -> dict:
        if operation == "workflow_clone_source":
            info = clone_source_project(args["source_path"], args["clone_path"], overwrite=True)
            self._state["clone"] = info
            return {"status": "success", "changes_applied": True, "data": info}

        if operation == "workflow_open_clone":
            status = self._call("painter_status", {})
            if status.get("status") == "success" and (status.get("data") or {}).get("project_open"):
                cur_path = (status.get("data") or {}).get("path")
                if cur_path and _canonical_path(cur_path) == _canonical_path(args["path"]):
                    return {"status": "success", "changes_applied": False, "data": status.get("data")}
                closed = self._call("painter_project_close", {"discard_changes": True})
                if closed.get("status") != "success":
                    return closed
            opened = self._call("painter_project_open", {"path": args["path"]}, request_id=request_id)
            return self._await_if_accepted(opened, deadline_monotonic=deadline_monotonic)

        if operation == "workflow_import_resources":
            imported = []
            for item in args.get("resources", []):
                res = self._call("painter_resource_import", item)
                if res.get("status") != "success":
                    return res
                ref = (res.get("data") or {}).get("ref")
                readback = self._call("painter_resource_get", {"resource": ref}) if ref else None
                if readback is None or readback.get("status") != "success":
                    return {
                        "status": "error", "changes_applied": "unknown",
                        "error": {"code": "resource_readback_failed", "message": "Imported resource could not be read back."},
                        "data": {"imported": imported, "failed": item},
                    }
                imported.append({"import": res.get("data"), "readback": readback.get("data")})
            return {"status": "success", "changes_applied": True, "data": {"imported": imported}}

        if operation == "workflow_bake_mesh_maps":
            bake_args = dict(args["bake_request"])
            if "texture_set" not in bake_args:
                ts_resp = self._call("painter_texture_sets", {})
                if ts_resp.get("status") != "success":
                    return ts_resp
                tsets = (ts_resp.get("data") or {}).get("texture_sets") or []
                target_name = self.cfg["recipe_template"]["texture_set"]
                match = [t for t in tsets if t.get("name") == target_name]
                if not match:
                    return {"status": "error", "changes_applied": False,
                            "error": {"code": "texture_set_not_found", "message": f"Texture set '{target_name}' not found."}}
                bake_args["texture_set"] = match[0]["ref"]
            started = self._call("painter_bake_start", bake_args, request_id=request_id)
            return self._await_if_accepted(started, deadline_monotonic=deadline_monotonic)

        if operation == "workflow_apply_material_recipe":
            ts_resp = self._call("painter_texture_sets", {})
            if ts_resp.get("status") != "success":
                return ts_resp
            tsets = (ts_resp.get("data") or {}).get("texture_sets") or []
            target_name = self.cfg["recipe_template"]["texture_set"]
            matches = [t for t in tsets if t.get("name") == target_name]
            if not matches or not matches[0].get("stacks"):
                return {"status": "error", "changes_applied": False,
                        "error": {"code": "texture_set_not_found", "message": f"Target texture set/stack '{target_name}' unavailable."}}
            stack_ref = matches[0]["stacks"][0]["ref"]
            recipe_args, receipt = build_owned_material_recipe(
                self.cfg["template_obj"], stack_ref, catalog=None,
            )
            recipe_resp = self._call("painter_layer_recipe", recipe_args, request_id=request_id)
            if recipe_resp.get("status") != "success":
                return recipe_resp
            # Read back layer tree to verify owned material group & masks exist.
            tree_resp = self._call("painter_layer_tree", {"stack": stack_ref})
            if tree_resp.get("status") != "success":
                return {
                    "status": "error", "changes_applied": "unknown",
                    "error": {"code": "layer_readback_failed", "message": "Layer tree readback failed after material recipe."},
                }
            return {
                "status": "success",
                "changes_applied": True,
                "data": {
                    "recipe_result": recipe_resp.get("data"),
                    "layer_tree": tree_resp.get("data"),
                    "reproducibility_receipt": receipt,
                },
            }

        if operation == "workflow_export_and_publish":
            spec = self.cfg["spec"]
            out_dir = Path(self.cfg["output_dir"])
            aset = prepare_artifact_set(
                out_dir, spec.entries, overwrite=self.cfg["overwrite_outputs"], spec=spec,
            )
            export_cfg = dict(self.cfg.get("export_config") or {})
            export_cfg["exportPath"] = str(aset.stage_dir)
            exp_resp = self._call(
                "painter_export_textures",
                {"config": export_cfg, "overwrite": True, "async": True},
                request_id=request_id,
            )
            exp_done = self._await_if_accepted(exp_resp, deadline_monotonic=deadline_monotonic)
            if exp_done.get("status") != "success":
                shutil.rmtree(aset.stage_dir, ignore_errors=True)
                return exp_done
            comp = verify_staged_set(aset, spec=spec)
            if not comp.matched:
                shutil.rmtree(aset.stage_dir, ignore_errors=True)
                return {
                    "status": "error",
                    "changes_applied": False,
                    "error": {
                        "code": "output_spec_mismatch",
                        "message": "Exported textures did not satisfy MaterialOutputSpec; staging discarded without clobbering destination.",
                    },
                    "data": {
                        "missing_required": list(comp.missing_required),
                        "unexpected": list(comp.unexpected),
                        "spec_mismatches": list(comp.spec_mismatches),
                        "warnings": list(comp.warnings),
                    },
                }
            pub = publish_artifact_set(aset, write_completion_manifest=True, rollback_on_failure=True)
            if pub.status != "published":
                return {
                    "status": "partial_failure" if pub.status == "partial_failure" else "error",
                    "changes_applied": "unknown" if pub.retained else False,
                    "error": {"code": "artifact_publish_failed", "message": "Failed to atomically publish verified outputs."},
                    "data": {"errors": pub.errors, "retained": pub.retained},
                }
            return {
                "status": "success",
                "changes_applied": True,
                "data": {
                    "output_root": pub.output_root,
                    "published": pub.published,
                    "completion_manifest": pub.completion_manifest,
                    "spec_matched": True,
                    "expected_count": comp.expected_count,
                    "observed_count": comp.observed_count,
                },
            }

        if operation == "workflow_save_as":
            dst = args["path"]
            if _canonical_path(dst) == _canonical_path(self.cfg["source_project_path"]):
                raise PreconditionError("source_project_mutation_forbidden", "Refusing to save over original source .spp.")
            saved = self._call(
                "painter_project_save",
                {"kind": "as", "path": dst, "overwrite": bool(args.get("overwrite", False))},
                request_id=request_id,
            )
            return self._await_if_accepted(saved, deadline_monotonic=deadline_monotonic)

        if operation == "workflow_reopen_verify":
            dst = args["path"]
            closed = self._call("painter_project_close", {"discard_changes": False})
            if closed.get("status") != "success":
                return closed
            reopened = self._call("painter_project_open", {"path": dst}, request_id=request_id)
            reopened = self._await_if_accepted(reopened, deadline_monotonic=deadline_monotonic)
            if reopened.get("status") != "success":
                return reopened
            info = self._call("painter_project_info", {})
            if info.get("status") != "success":
                return info
            tsets = self._call("painter_texture_sets", {})
            if tsets.get("status") != "success":
                return tsets
            source_sha_after = _sha256_file(Path(self.cfg["source_project_path"]))
            source_untouched = (source_sha_after == self.cfg["source_sha256"])
            return {
                "status": "success",
                "changes_applied": False,
                "data": {
                    "reopened_info": info.get("data"),
                    "texture_sets": tsets.get("data"),
                    "source_sha256_before": self.cfg["source_sha256"],
                    "source_sha256_after": source_sha_after,
                    "source_project_untouched": source_untouched,
                },
            }

        # Fallback: direct pass-through to Painter MCP operation.
        resp = self._call(operation, args, request_id=request_id)
        return self._await_if_accepted(resp, deadline_monotonic=deadline_monotonic)

    def verify_stage(self, stage: dict, response: dict) -> dict:
        sid = stage["stage_id"]
        data = response.get("data") or {}
        if sid == "clone_source":
            ok = (
                Path(data.get("clone_path", "")).is_file()
                and data.get("clone_sha256") == self.cfg["source_sha256"]
                and _canonical_path(data["clone_path"]) != _canonical_path(self.cfg["source_project_path"])
            )
            return {"verified": ok, "clone_path": data.get("clone_path")}
        if sid == "open_clone":
            actual_path = data.get("path")
            ok = bool(actual_path) and _canonical_path(actual_path) == _canonical_path(self.cfg["clone_path"])
            return {"verified": ok, "opened_path": actual_path, "expected_clone_path": self.cfg["clone_path"]}
        if sid == "bake_mesh_maps":
            ok = bool(data.get("all_requested_maps_available", False))
            return {"verified": ok, "outputs": data.get("outputs")}
        if sid == "apply_material_recipe":
            receipt = data.get("reproducibility_receipt") or {}
            group_name = receipt.get("owned_group_name")
            tree = data.get("layer_tree") or {}
            nodes = tree.get("nodes") or []
            found_group = any(n.get("name") == group_name for n in nodes) if nodes else bool(data.get("recipe_result"))
            return {"verified": found_group, "owned_group_name": group_name, "receipt": receipt}
        if sid == "export_and_publish":
            ok = bool(data.get("spec_matched")) and bool(data.get("published"))
            return {"verified": ok, "published_count": len(data.get("published") or [])}
        if sid == "save_as_new_path":
            saved_path = data.get("path")
            ok = (
                bool(saved_path)
                and Path(saved_path).is_file()
                and _canonical_path(saved_path) == _canonical_path(self.cfg["save_as_path"])
                and _canonical_path(saved_path) != _canonical_path(self.cfg["source_project_path"])
            )
            return {"verified": ok, "saved_path": saved_path}
        if sid == "reopen_and_verify":
            info = data.get("reopened_info") or {}
            reopened_path = info.get("path")
            ok = (
                bool(data.get("source_project_untouched"))
                and bool(reopened_path)
                and _canonical_path(reopened_path) == _canonical_path(self.cfg["save_as_path"])
                and info.get("dirty") is False
            )
            return {"verified": ok, "reopened_path": reopened_path,
                    "source_project_untouched": data.get("source_project_untouched"),
                    "dirty": info.get("dirty")}
        return {"verified": True}

    def reconcile_attempt(self, attempt: dict, *, deadline_monotonic=None) -> dict:
        req_id = attempt.get("request_id")
        if not req_id:
            return {"request_not_observed": True}
        lookup = self._call("painter_request_get", {"request_id": req_id})
        if lookup.get("status") != "success":
            return {"request_not_observed": True}
        payload = lookup.get("data") or {}
        orig = payload.get("original_response") or payload
        job_receipt = payload.get("job_receipt")
        if job_receipt and job_receipt.get("state") in ("succeeded", "failed", "cancelled"):
            return {
                "terminal_status": job_receipt["state"],
                "changes_applied": orig.get("changes_applied"),
                "outputs_verified": job_receipt["state"] == "succeeded",
            }
        if orig.get("status") == "success":
            return {"terminal_status": "succeeded", "outputs_verified": True}
        if orig.get("status") == "error" and orig.get("changes_applied") is False:
            return {"terminal_status": "failed", "changes_applied": False}
        return {"terminal_status": "outcome_unknown"}


def _build_plan(norm: dict) -> list[dict]:
    plan = [
        {
            "stage_id": "clone_source",
            "kind": "clone",
            "operation": "workflow_clone_source",
            "args": {"source_path": norm["source_project_path"], "clone_path": norm["clone_path"]},
            "target": {"source": norm["source_project_path"], "clone": norm["clone_path"]},
        },
        {
            "stage_id": "open_clone",
            "kind": "open",
            "operation": "workflow_open_clone",
            "args": {"path": norm["clone_path"]},
            "target": {"clone": norm["clone_path"]},
        },
    ]
    if norm["import_resources"]:
        plan.append({
            "stage_id": "import_resources",
            "kind": "import",
            "operation": "workflow_import_resources",
            "args": {"resources": norm["import_resources"]},
        })
    if norm["bake_request"]:
        plan.append({
            "stage_id": "bake_mesh_maps",
            "kind": "bake",
            "operation": "workflow_bake_mesh_maps",
            "args": {"bake_request": norm["bake_request"]},
        })
    plan.extend([
        {
            "stage_id": "apply_material_recipe",
            "kind": "material_recipe",
            "operation": "workflow_apply_material_recipe",
            "args": {"template": norm["recipe_template"]},
        },
        {
            "stage_id": "export_and_publish",
            "kind": "export",
            "operation": "workflow_export_and_publish",
            "args": {"output_dir": norm["output_dir"], "spec_digest": norm["spec_digest"]},
            "target": {"output_dir": norm["output_dir"]},
        },
        {
            "stage_id": "save_as_new_path",
            "kind": "save",
            "operation": "workflow_save_as",
            "args": {"path": norm["save_as_path"], "overwrite": norm["overwrite_save_as"]},
            "target": {"save_as_path": norm["save_as_path"]},
        },
        {
            "stage_id": "reopen_and_verify",
            "kind": "verify",
            "operation": "workflow_reopen_verify",
            "args": {"path": norm["save_as_path"]},
            "target": {"save_as_path": norm["save_as_path"], "source_project_path": norm["source_project_path"]},
        },
    ])
    return plan


def _durable_inputs(norm: dict) -> dict:
    return {
        "source_project_path": norm["source_project_path"],
        "source_sha256": norm["source_sha256"],
        "clone_path": norm["clone_path"],
        "save_as_path": norm["save_as_path"],
        "output_dir": norm["output_dir"],
        "preview_dir": norm["preview_dir"],
        "recipe_template": norm["recipe_template"],
        "import_resources": norm["import_resources"],
        "bake_request": norm["bake_request"],
        "export_config": norm["export_config"],
    }


def prepare_material_workflow(store: WorkflowStore, config: PainterMaterialWorkflowConfig, *,
                              run_id: str | None = None) -> dict:
    """Validate inputs, output spec, and catalog resources, then persist a durable workflow run."""
    norm = config.normalized()
    plan = _build_plan(norm)
    return store.prepare_run("painter", _durable_inputs(norm), norm["spec_digest"], plan, run_id=run_id)


def _format_run_summary(run_res: RunResult, norm: dict) -> dict:
    source_sha_after = _sha256_file(Path(norm["source_project_path"]))
    stage_summaries = []
    published_outputs = []
    reproducibility_receipt = None
    for sr in run_res.stage_results:
        stage_summaries.append({
            "stage_id": sr.stage_id,
            "state": sr.state,
            "attempt_id": sr.attempt_id,
            "error": sr.error,
            "observation": sr.observation,
        })
        if sr.stage_id == "apply_material_recipe" and isinstance(sr.receipt, dict):
            reproducibility_receipt = (sr.receipt.get("data") or {}).get("reproducibility_receipt")
        if sr.stage_id == "export_and_publish" and isinstance(sr.receipt, dict):
            published_outputs = (sr.receipt.get("data") or {}).get("published") or []
    return {
        "run_id": run_res.run_id,
        "state": run_res.state,
        "stages": stage_summaries,
        "source_project_path": norm["source_project_path"],
        "source_project_untouched": source_sha_after == norm["source_sha256"],
        "editable_source_path": norm["save_as_path"],
        "output_dir": norm["output_dir"],
        "preview_dir": norm["preview_dir"],
        "published_outputs": published_outputs,
        "reproducibility_receipt": reproducibility_receipt,
    }


def run_material_workflow(store: WorkflowStore, client, config: PainterMaterialWorkflowConfig, *,
                          run_id: str | None = None, owner: str = "painter_orchestrator",
                          deadline_monotonic: float | None = None,
                          poll_interval: float = 0.05) -> dict:
    """Prepare and execute the complete Painter material authoring workflow end-to-end (P07)."""
    norm = config.normalized()
    plan = _build_plan(norm)
    run = store.prepare_run("painter", _durable_inputs(norm), norm["spec_digest"], plan, run_id=run_id)
    adapter = PainterWorkflowAdapter(client, norm, poll_interval=poll_interval)
    stage_results = []
    overall = "succeeded"
    for stage in plan:
        res = execute_ready_stage(
            store, adapter, run["run_id"], stage,
            owner=owner, deadline_monotonic=deadline_monotonic, poll_interval=poll_interval,
        )
        stage_results.append(res)
        if res.state != "succeeded":
            overall = "blocked_unknown" if res.state == "blocked_unknown" else "failed"
            break
    return _format_run_summary(RunResult(run_id=run["run_id"], state=overall, stage_results=stage_results), norm)


def resume_material_workflow(store: WorkflowStore, client, run_id: str,
                             config: PainterMaterialWorkflowConfig, *,
                             owner: str = "painter_orchestrator",
                             deadline_monotonic: float | None = None,
                             poll_interval: float = 0.05) -> dict:
    """Resume a durable Painter material workflow from the last verified stage without auto-replaying unknown intents."""
    norm = config.normalized()
    adapter = PainterWorkflowAdapter(client, norm, poll_interval=poll_interval)
    run_res = resume_run(
        store, adapter, run_id,
        current_inputs=_durable_inputs(norm),
        current_spec_digest=norm["spec_digest"],
        owner=owner,
        deadline_monotonic=deadline_monotonic,
    )
    return _format_run_summary(run_res, norm)
