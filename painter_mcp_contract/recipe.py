"""Structured layer editing sequences, without a script execution surface."""
from . import OBJECT, STRING, spec

OPERATIONS = [
    "painter_layer_create", "painter_layer_instantiate", "painter_layer_update", "painter_layer_delete",
    "painter_layer_selection_set", "painter_mask_add", "painter_mask_update", "painter_mask_remove",
    "painter_geometry_mask_set", "painter_fill_settings_set", "painter_effect_create",
    "painter_effect_update", "painter_smart_material_insert", "painter_smart_mask_insert", "painter_anchor_link",
    "painter_source_set", "painter_source_reset", "painter_source_remove", "painter_source_preset_set",
    "painter_source_channels_set", "painter_source_parameters_set", "painter_source_color_set",
    "painter_source_color_space_set", "painter_source_color_space_reset", "painter_source_preset_apply",
    "painter_source_resolution_set", "painter_source_outputs_set", "painter_source_reference_set",
    "painter_projection_set", "painter_symmetry_set",
]

TOOLS = [spec("painter_layer_recipe",
    "Execute up to 64 explicit native layer/source edits in order. Use {$result:{step:id,path:[keys/indices]}} "
    "for a prior step result. Instance insertion, selection, layer deletion and mask removal close the preceding history group so selection runs outside ScopedModification; insertion verifies its source before later steps consume the result. Stops at first failure. By default, best-effort cleanup removes only identified new nodes without preexisting descendants or preexisting anchor/instance dependents; on_failure:preserve leaves them. Each cleanup deletion manages its own native history group. Returns cleanup outcomes, surviving UIDs and attempted preexisting edits. "
    "Existing edits/deletions are not reverted; this is not an atomic rollback or independent layer duplication.",
    {"on_failure": {"enum": ["cleanup_created", "preserve"], "default": "cleanup_created"},
     "steps": {"type": "array", "minItems": 1, "maxItems": 64, "items": {
        "type": "object", "properties": {"id": {**STRING, "minLength": 1},
            "operation": {"type": "string", "enum": OPERATIONS}, "args": OBJECT},
        "required": ["id", "operation", "args"], "additionalProperties": False}}},
    ("steps",), mutates=True)]
