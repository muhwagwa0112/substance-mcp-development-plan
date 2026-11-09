"""Compose existing native handlers; all effects stay on the host main thread."""
import copy
import time
from contextlib import ExitStack, contextmanager
from painter_mcp_contract.recipe import TOOLS, OPERATIONS
from ..errors import PainterError
from ..registry import validate
from . import recipe_cleanup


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


def _result_marker(value):
    marker = value.get("$result")
    if set(value) != {"$result"} or not isinstance(marker, dict) or set(marker) != {"step", "path"}:
        raise PainterError("invalid_recipe_reference", "Use {$result:{step:id,path:[keys/indices]}}.")
    if not isinstance(marker["step"], str) or not isinstance(marker["path"], list):
        raise PainterError("invalid_recipe_reference", "Result step must be a string and path an array.")
    if any(not isinstance(key, (str, int)) or isinstance(key, bool) for key in marker["path"]):
        raise PainterError("invalid_recipe_reference", "Result path accepts object keys and nonnegative list indices.")
    return marker


def _resolve(value, results, ctx):
    if isinstance(value, dict):
        if "$result" in value:
            marker = _result_marker(value)
            result = results[marker["step"]]
            try:
                for key in marker["path"]:
                    if isinstance(result, list) and (not isinstance(key, int) or key < 0):
                        raise KeyError(key)
                    if isinstance(result, dict) and not isinstance(key, str):
                        raise KeyError(key)
                    result = result[key]
            except (KeyError, IndexError, TypeError):
                raise PainterError("invalid_recipe_reference", "Result path does not exist in step " + marker["step"]) from None
            result = copy.deepcopy(result)
            def current(item):
                if "handle" in item and "session" in item:
                    ctx.refs.resolve(item, refresh=True)
                    item["revision"] = ctx.revision
            _walk(result, current)
            return result
        result = {key: _resolve(item, results, ctx) for key, item in value.items()}
        if "handle" in result and "session" in result:
            # Existing inputs were validated at entry; update after this recipe's own edits.
            ctx.refs.resolve(result, refresh=True)
            result["revision"] = ctx.revision
        return result
    if isinstance(value, list):
        return [_resolve(item, results, ctx) for item in value]
    return value


def layer_recipe(ctx, args):
    steps = args["steps"]
    prior = set()
    # Reject malformed chains and stale input references before the first mutation.
    for step in steps:
        if not step["id"] or step["id"] in prior:
            raise PainterError("invalid_recipe", "Step IDs must be nonempty and unique.")
        if step["operation"] not in OPERATIONS or step["operation"] not in ctx.registry.operations:
            raise PainterError("invalid_recipe", "Recipe operation is not a synchronous layer edit.")
        if "expected_revision" in step["args"]:
            raise PainterError("invalid_recipe", "Set expected_revision on the recipe, not individual steps.")
        def preflight(item):
            if "$result" in item and _result_marker(item)["step"] not in prior:
                raise PainterError("invalid_recipe_reference", "Result references must name an earlier step.")
            if "handle" in item and "session" in item:
                ctx.refs.resolve(item)
        _walk(step["args"], preflight)
        prior.add(step["id"])
    document = ctx.document_id
    preexisting_nodes = set(recipe_cleanup.document_nodes())
    preexisting_handles = set(ctx.refs.objects)
    completed, results, created, existing_targets = [], {}, [], []
    failed = None
    with ExitStack() as scopes:
        scoped = False
        for step in steps:
            try:
                if time.time() >= ctx.request_deadline:
                    raise PainterError("deadline_expired", "Recipe deadline reached before this step.")
                # Instance links publish when the native scope closes. Selection
                # setters, including detaching a deleted target, are forbidden
                # inside ScopedModification. These handlers manage their scopes.
                if step["operation"] in {"painter_layer_instantiate", "painter_layer_selection_set",
                                         "painter_layer_delete", "painter_mask_remove"}:
                    scopes.close()
                    scoped = False
                elif not scoped:
                    scopes.enter_context(_scope(ctx))
                    scoped = True
                ctx.require_idle()
                ctx.write_revision = ctx.revision
                native_args = _resolve(step["args"], results, ctx)
                descriptor, handler = ctx.registry.operations[step["operation"]]
                validate(descriptor["inputSchema"], native_args)
                targets = []
                def existing_target(item):
                    if item.get("handle") in preexisting_handles and item.get("kind") in {"node", "source"}:
                        obj = ctx.refs.resolve(item, refresh=True)
                        targets.append({"kind": item["kind"], "uid": obj.uid()})
                target_fields = ("node", "owner", "nodes") if step["operation"] == "painter_layer_instantiate" else ("node", "owner", "source", "nodes")
                for target_field in target_fields:
                    _walk(native_args.get(target_field), existing_target)
                if targets:
                    existing_targets.append({"step": step["id"], "operation": step["operation"], "targets": targets})
                result = handler(ctx, native_args)
                if step["operation"] in {"painter_layer_create", "painter_layer_instantiate", "painter_effect_create", "painter_smart_material_insert", "painter_smart_mask_insert"}:
                    created.extend({"step": step["id"], "uid": node["uid"], "ref": node["ref"]}
                                   for node in recipe_cleanup.insertion_nodes(result))
                if isinstance(result, dict) and result.get("status") == "partial_failure":
                    failed = {"id": step["id"], "operation": step["operation"], "result": result}
                    break
                results[step["id"]] = result
                completed.append({"id": step["id"], "operation": step["operation"], "result": result})
                ctx.registry.evidence.add(step["operation"])
                ctx.bump()
            except Exception as exc:
                failed = {"id": step["id"], "operation": step["operation"],
                          "error": {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}}
                break
    cleanup = {"attempted": False, "preexisting_edits_reverted": False}
    policy = args.get("on_failure", "cleanup_created")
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
            "attempted_preexisting_edits": existing_targets, "failure_policy": policy}
    if failed:
        return {"status": "partial_failure", "error": {"code": "recipe_step_failed", "message": "Recipe stopped; see cleanup and unreverted existing edits."}, "data": data}
    return data


def register(registry):
    registry.add(TOOLS[0], layer_recipe)
