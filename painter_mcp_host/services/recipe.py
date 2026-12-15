"""Pre-compiled, schema-validated layer editing recipes (P05).

All statically decidable schema, reference, index, duplicate-ID, forward-reference,
and literal resource errors are rejected BEFORE executing step 1 (changes_applied=false).
Only specific fields containing {$result: ...} placeholders are deferred to runtime binding,
and bound arguments are validated against the exact same descriptor schema before dispatch.
"""
import copy
from dataclasses import dataclass, field
import time
from contextlib import ExitStack, contextmanager
from painter_mcp_contract.recipe import TOOLS, OPERATIONS
from ..errors import PainterError, PreconditionError
from ..registry import validate


@dataclass(frozen=True)
class CompiledStep:
    id: str
    operation: str
    descriptor: dict
    raw_args: dict
    deferred_fields: tuple[str, ...] = ()
    result_references: tuple[dict, ...] = ()


@dataclass(frozen=True)
class CompiledRecipe:
    steps: tuple[CompiledStep, ...]
    on_failure: str = "cleanup_created"
    deferred_count: int = 0


@contextmanager
def _scope(ctx, name="Painter MCP: layer recipe"):
    from substance_painter import layerstack
    original_revision = ctx.write_revision
    original_active = getattr(ctx, "layer_recipe_active", False)
    ctx.layer_recipe_active = True
    try:
        with layerstack.ScopedModification(name):
            yield
    finally:
        ctx.layer_recipe_active = original_active
        ctx.write_revision = original_revision


def _walk(value, visit):
    if isinstance(value, dict):
        visit(value)
        for item in value.values():
            _walk(item, visit)
    elif isinstance(value, list):
        for item in value:
            _walk(item, visit)


def _is_result_marker(value) -> bool:
    return isinstance(value, dict) and "$result" in value


def _contains_result_marker(value) -> bool:
    if isinstance(value, dict):
        if "$result" in value:
            return True
        return any(_contains_result_marker(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_result_marker(v) for v in value)
    return False


def _result_marker(value):
    marker = value.get("$result")
    if set(value) != {"$result"} or not isinstance(marker, dict) or set(marker) != {"step", "path"}:
        raise PreconditionError("invalid_recipe_reference", "Use {$result:{step:id,path:[keys/indices]}}.")
    if not isinstance(marker["step"], str) or not marker["step"] or not isinstance(marker["path"], list):
        raise PreconditionError("invalid_recipe_reference", "Result step must be a nonempty string and path an array.")
    for key in marker["path"]:
        if isinstance(key, bool) or not isinstance(key, (str, int)):
            raise PreconditionError("invalid_recipe_reference", "Result path accepts string keys and nonnegative integer indices.")
        if isinstance(key, int) and key < 0:
            raise PreconditionError(
                "invalid_recipe_reference",
                f"Negative list index {key} is forbidden in recipe result paths.",
                {"step": marker["step"], "path": list(marker["path"])},
            )
    return marker


def _validate_static_schema(schema, value, path, deferred_paths):
    """Validate every literal argument field against descriptor schema while deferring ONLY $result fields."""
    if _is_result_marker(value):
        deferred_paths.append(path)
        return
    if schema is True:
        return
    if schema is False:
        raise PreconditionError("invalid_arguments", path + " is not allowed.")

    # When subtree contains no $result placeholders at all, run full strict schema validation.
    if not _contains_result_marker(value):
        validate(schema, value, path)
        return

    # Subtree contains one or more $result placeholders: handle combinators (oneOf/anyOf/allOf) first.
    for kw in ("oneOf", "anyOf", "allOf"):
        if kw not in schema:
            continue
        matches = 0
        matched_deferred = []
        for alt in schema[kw]:
            alt_deferred = []
            try:
                _validate_static_schema(alt, value, path, alt_deferred)
                matches += 1
                matched_deferred.append(alt_deferred)
            except PreconditionError:
                pass
        if ((kw == "oneOf" and matches != 1)
                or (kw == "anyOf" and matches == 0)
                or (kw == "allOf" and matches != len(schema[kw]))):
            raise PreconditionError("invalid_arguments", path + " does not match " + kw + ".")
        for dlist in matched_deferred:
            deferred_paths.extend(dlist)
        if not any(k in schema for k in ("type", "required", "properties", "items")):
            return

    # Validate structural constraints and all literal siblings.
    kinds = schema.get("type", [])
    kinds = [kinds] if isinstance(kinds, str) else kinds
    if isinstance(value, dict):
        if kinds and "object" not in kinds:
            raise PreconditionError("invalid_arguments", path + " must have type " + "/".join(kinds) + ".")
        missing = sorted(set(schema.get("required", [])) - value.keys())
        if missing:
            raise PreconditionError("invalid_arguments", path + " is missing required fields: " + ", ".join(missing))
        if not schema.get("minProperties", 0) <= len(value) <= schema.get("maxProperties", 100000):
            raise PreconditionError("invalid_arguments", path + " has an invalid property count.")
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if not isinstance(key, str):
                raise PreconditionError("invalid_arguments", path + " must use string keys.")
            sub_schema = properties[key] if key in properties else extra
            if sub_schema is False:
                raise PreconditionError("invalid_arguments", f"{path}.{key} is not allowed.")
            _validate_static_schema(sub_schema, item, f"{path}.{key}", deferred_paths)
        return

    if isinstance(value, list):
        if kinds and "array" not in kinds:
            raise PreconditionError("invalid_arguments", path + " must have type " + "/".join(kinds) + ".")
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 100000):
            raise PreconditionError("invalid_arguments", path + " has an invalid array length.")
        item_schema = schema.get("items", True)
        for idx, item in enumerate(value):
            _validate_static_schema(item_schema, item, f"{path}[{idx}]", deferred_paths)
        return

    # Scalar (no $result possible here; validate directly).
    validate(schema, value, path)


def _extract_descriptor(entry, operation):
    if isinstance(entry, tuple) and len(entry) >= 1 and isinstance(entry[0], dict):
        return entry[0]
    if isinstance(entry, dict) and "inputSchema" in entry:
        return entry
    raise PreconditionError("invalid_recipe", f"Catalog entry for operation '{operation}' lacks a descriptor schema.")


def _resource_exists(resource_catalog, url: str) -> bool:
    if callable(resource_catalog):
        return bool(resource_catalog(url))
    return url in resource_catalog


def _check_literal_resources(args, resource_catalog, step_id):
    if resource_catalog is None:
        return

    def _visit(value, field_name=None):
        if _is_result_marker(value):
            return
        if isinstance(value, dict):
            if "url" in value and isinstance(value["url"], str) and field_name in {
                "resource", "material", "smart_material", "smart_mask", "source", "preset", None
            }:
                if not _resource_exists(resource_catalog, value["url"]):
                    raise PreconditionError(
                        "unknown_recipe_resource",
                        f"Step '{step_id}' references unknown resource URL: {value['url']}",
                        {"step": step_id, "url": value["url"]},
                    )
            for k, v in value.items():
                _visit(v, k)
        elif isinstance(value, list):
            for item in value:
                _visit(item, field_name)
        elif isinstance(value, str) and field_name in {"resource", "smart_material", "smart_mask"}:
            if not _resource_exists(resource_catalog, value):
                raise PreconditionError(
                    "unknown_recipe_resource",
                    f"Step '{step_id}' references unknown resource: {value}",
                    {"step": step_id, "resource": value},
                )

    _visit(args)


def compile_recipe(recipe, operation_catalog, resource_catalog=None, *, ref_validator=None) -> CompiledRecipe:
    """Statically validate and compile a recipe BEFORE step 1 executes (P05)."""
    if isinstance(recipe, dict):
        steps = recipe.get("steps")
        on_failure = recipe.get("on_failure", "cleanup_created")
    elif isinstance(recipe, list):
        steps = recipe
        on_failure = "cleanup_created"
    else:
        raise PreconditionError("invalid_recipe", "Recipe must be a dict with 'steps' or a list of step objects.")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
        raise PreconditionError("invalid_recipe", "Recipe steps must be a list of 1..64 step objects.")
    if on_failure not in {"cleanup_created", "preserve"}:
        raise PreconditionError("invalid_recipe", "on_failure must be 'cleanup_created' or 'preserve'.")

    prior = set()
    compiled_steps = []
    total_deferred = 0

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise PreconditionError("invalid_recipe", f"Step {idx} must be an object.")
        step_id = step.get("id")
        if not isinstance(step_id, str) or not step_id.strip():
            raise PreconditionError("invalid_recipe", "Step IDs must be nonempty strings.")
        if step_id in prior:
            raise PreconditionError("invalid_recipe", f"Duplicate recipe step ID: '{step_id}'.", {"step": step_id})
        op = step.get("operation")
        if op not in OPERATIONS or op not in operation_catalog:
            raise PreconditionError("invalid_recipe", f"Recipe operation '{op}' is not a supported synchronous layer edit.",
                                    {"step": step_id, "operation": op})
        step_args = step.get("args")
        if not isinstance(step_args, dict):
            raise PreconditionError("invalid_recipe", f"Step '{step_id}' args must be an object.")
        if "expected_revision" in step_args:
            raise PreconditionError("invalid_recipe", "Set expected_revision on the recipe, not individual steps.")

        descriptor = _extract_descriptor(operation_catalog[op], op)
        refs_found = []

        def _check_refs(item):
            if "$result" in item:
                marker = _result_marker(item)
                if marker["step"] not in prior:
                    raise PreconditionError(
                        "invalid_recipe_reference",
                        f"Step '{step_id}' references unknown or forward step '{marker['step']}'.",
                        {"step": step_id, "referenced_step": marker["step"]},
                    )
                refs_found.append({"step": marker["step"], "path": list(marker["path"])})
            elif ref_validator is not None and "handle" in item and "session" in item:
                ref_validator(item)

        _walk(step_args, _check_refs)

        deferred_paths = []
        _validate_static_schema(descriptor["inputSchema"], step_args, f"steps[{step_id}].args", deferred_paths)
        _check_literal_resources(step_args, resource_catalog, step_id)

        compiled_steps.append(CompiledStep(
            id=step_id,
            operation=op,
            descriptor=descriptor,
            raw_args=copy.deepcopy(step_args),
            deferred_fields=tuple(deferred_paths),
            result_references=tuple(refs_found),
        ))
        total_deferred += len(deferred_paths)
        prior.add(step_id)

    return CompiledRecipe(
        steps=tuple(compiled_steps),
        on_failure=on_failure,
        deferred_count=total_deferred,
    )


def _resolve_value(value, prior_results, ref_refresher=None):
    if isinstance(value, dict):
        if "$result" in value:
            marker = _result_marker(value)
            if marker["step"] not in prior_results:
                raise PainterError("invalid_recipe_reference", f"Prior result missing for step '{marker['step']}'.")
            current = prior_results[marker["step"]]
            for key in marker["path"]:
                if isinstance(current, dict):
                    if not isinstance(key, str) or key not in current:
                        raise PainterError(
                            "invalid_recipe_reference",
                            f"Result key {key!r} does not exist in step '{marker['step']}'.",
                            {"step": marker["step"], "path": marker["path"], "key": key},
                        )
                    current = current[key]
                elif isinstance(current, list):
                    if isinstance(key, bool) or not isinstance(key, int) or key < 0 or key >= len(current):
                        raise PainterError(
                            "invalid_recipe_reference",
                            f"Result list index {key!r} is out of bounds or invalid in step '{marker['step']}'.",
                            {"step": marker["step"], "path": marker["path"], "key": key},
                        )
                    current = current[key]
                else:
                    # Explicitly block numeric indexing into scalar strings, bytes, numbers, bools, or None (P05).
                    raise PainterError(
                        "invalid_recipe_reference",
                        f"Cannot index into scalar {type(current).__name__} using {key!r} in step '{marker['step']}'.",
                        {"step": marker["step"], "path": marker["path"], "scalar_type": type(current).__name__, "key": key},
                    )
            resolved = copy.deepcopy(current)
            if ref_refresher is not None:
                def _refresh(item):
                    if "handle" in item and "session" in item:
                        ref_refresher(item)
                _walk(resolved, _refresh)
            return resolved
        result = {key: _resolve_value(item, prior_results, ref_refresher) for key, item in value.items()}
        if ref_refresher is not None and "handle" in result and "session" in result:
            ref_refresher(result)
        return result
    if isinstance(value, list):
        return [_resolve_value(item, prior_results, ref_refresher) for item in value]
    return value


def bind_step_arguments(compiled_step: CompiledStep, prior_results: dict, *, ref_refresher=None) -> dict:
    """Bind all $result placeholders in a compiled step against prior step results (P05)."""
    return _resolve_value(compiled_step.raw_args, prior_results, ref_refresher=ref_refresher)


def validate_bound_arguments(descriptor: dict, arguments: dict) -> None:
    """Validate complete bound step arguments against the exact native descriptor schema (P05)."""
    validate(descriptor["inputSchema"], arguments)


def _resolve(value, results, ctx):
    """Backwards-compatible internal resolver delegating to _resolve_value."""
    def _refresher(item):
        ctx.refs.resolve(item, refresh=True)
        item["revision"] = ctx.revision
    return _resolve_value(value, results, ref_refresher=_refresher)


def layer_recipe(ctx, args):
    from . import recipe_cleanup

    # P05: Compile and statically validate every step BEFORE touching Painter or opening a scope.
    compiled = compile_recipe(args, ctx.registry.operations, ref_validator=ctx.refs.resolve)

    document = ctx.document_id
    preexisting_nodes = set(recipe_cleanup.document_nodes())
    preexisting_handles = set(ctx.refs.objects)
    completed, results, created, existing_targets = [], {}, [], []
    failed = None

    def _refresher(item):
        ctx.refs.resolve(item, refresh=True)
        item["revision"] = ctx.revision

    with ExitStack() as scopes:
        scoped = False
        for cstep in compiled.steps:
            try:
                if time.time() >= ctx.request_deadline:
                    raise PainterError("deadline_expired", "Recipe deadline reached before this step.")
                # Instance links publish when the native scope closes. Selection
                # setters, including detaching a deleted target, are forbidden
                # inside ScopedModification. These handlers manage their scopes.
                if cstep.operation in {"painter_layer_instantiate", "painter_layer_selection_set",
                                       "painter_layer_delete", "painter_mask_remove"}:
                    scopes.close()
                    scoped = False
                elif not scoped:
                    scopes.enter_context(_scope(ctx))
                    scoped = True
                ctx.require_idle()
                ctx.write_revision = ctx.revision
                native_args = bind_step_arguments(cstep, results, ref_refresher=_refresher)
                descriptor, handler = ctx.registry.operations[cstep.operation]
                validate_bound_arguments(descriptor, native_args)
                targets = []

                def existing_target(item):
                    if item.get("handle") in preexisting_handles and item.get("kind") in {"node", "source"}:
                        obj = ctx.refs.resolve(item, refresh=True)
                        targets.append({"kind": item["kind"], "uid": obj.uid()})

                target_fields = ("node", "owner", "nodes") if cstep.operation == "painter_layer_instantiate" else ("node", "owner", "source", "nodes")
                for target_field in target_fields:
                    _walk(native_args.get(target_field), existing_target)
                if targets:
                    existing_targets.append({"step": cstep.id, "operation": cstep.operation, "targets": targets})
                result = handler(ctx, native_args)
                if cstep.operation in {"painter_layer_create", "painter_layer_instantiate", "painter_effect_create",
                                       "painter_smart_material_insert", "painter_smart_mask_insert"}:
                    created.extend({"step": cstep.id, "uid": node["uid"], "ref": node["ref"]}
                                   for node in recipe_cleanup.insertion_nodes(result))
                if isinstance(result, dict) and result.get("status") == "partial_failure":
                    failed = {"id": cstep.id, "operation": cstep.operation, "result": result}
                    break
                results[cstep.id] = result
                completed.append({"id": cstep.id, "operation": cstep.operation, "result": result})
                record_fn = getattr(ctx.registry, "record_evidence", None)
                if record_fn is not None:
                    record_fn(cstep.operation, evidence_kind="recipe_step")
                else:
                    ctx.registry.evidence.add(cstep.operation)
                ctx.bump()
            except Exception as exc:
                failed = {"id": cstep.id, "operation": cstep.operation,
                          "error": {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}}
                break
    cleanup = {"attempted": False, "preexisting_edits_reverted": False}
    policy = compiled.on_failure
    if failed and policy == "cleanup_created":
        try:
            # Each deletion first detaches affected selection outside its own
            # native scope; wrapping cleanup would prohibit that SDK operation.
            cleanup = recipe_cleanup.remove_created(ctx, created, preexisting_nodes, document)
        except Exception as exc:
            cleanup.setdefault("errors", []).append({"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)})
        cleanup = recipe_cleanup.finish_cleanup(ctx, cleanup, document)
    data = {"completed": completed, "failed_step": failed,
            "created_nodes": recipe_cleanup.surviving(ctx, created, document), "cleanup": cleanup,
            "attempted_preexisting_edits": existing_targets, "failure_policy": policy,
            "compiled_deferred_fields": compiled.deferred_count}
    if failed:
        return {"status": "partial_failure", "error": {"code": "recipe_step_failed", "message": "Recipe stopped; see cleanup and unreverted existing edits."}, "data": data}
    return data


def register(registry):
    registry.add(TOOLS[0], layer_recipe)
