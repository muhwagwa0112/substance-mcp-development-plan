from substance_mcp_common.protocol import REF, STRING, BOOL, OBJECT


def obj(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def array(item, minimum=0):
    return {"type": "array", "items": item, "minItems": minimum}


def choice(*values):
    return {"type": "string", "enum": list(values)}


INDEX = {"type": "integer", "minimum": 0}
PIXELS = {"type": "integer", "minimum": 1, "maximum": 8192}
STRINGS = array(STRING)
RESOLUTION = obj({"width": PIXELS, "height": PIXELS}, ("width", "height"))
PHYSICAL_SIZE = obj({"width": {"type": "number", "exclusiveMinimum": 0},
                     "height": {"type": "number", "exclusiveMinimum": 0},
                     "depth": {"type": "number", "minimum": 0},
                     "unit": choice("m", "cm", "mm", "in")}, ("width", "height", "unit"))
RESOLUTION_OPTIONS = obj({"document_resolution": RESOLUTION, "policy": STRING,
                          "add_crop": BOOL, "upscale": BOOL})
CREATION = obj({"mode": choice("default", "model_usages", "preset", "predefined"),
                "model": STRING, "usages": STRINGS, "preset_name": STRING,
                "predefined": STRING}, ("mode",))
IMPORT_OPTIONS = {"position": INDEX, "insert_above": BOOL, "automatic_physical_size": BOOL,
                  "physical_size": PHYSICAL_SIZE, "resolution_options": RESOLUTION_OPTIONS}
PARAMETER_TARGET = {"layer": REF, "namespace": choice("layer", "blend"),
                    "path": array(STRING, 1)}
TYPED_VALUE = obj({"kind": choice("bool", "int", "float", "vector", "color", "enum", "string", "path", "resource", "usage"),
                   "value": {}, "resource": REF}, ("kind",))
PARAMETER_EDIT = obj({"namespace": choice("layer", "blend"), "path": array(STRING, 1),
                      "value": TYPED_VALUE, "required": BOOL}, ("path", "value"))
RECIPE_STEP = obj({"kind": choice("filter", "material"), "resource": REF, "name": STRING,
                   "blend_mode": STRING, "parameters": array(PARAMETER_EDIT),
                   "channels": STRINGS, "blend_channels": STRINGS}, ("kind",))
EXPORT = obj({"path": STRING, "name": STRING, "format": STRING, "material_type": STRING,
              "preset": REF, "channels": STRINGS, "resolution": RESOLUTION,
              "physical_ratio": BOOL, "subfolder": BOOL, "overwrite": BOOL,
              "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 86400},
              "cancel_grace_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600},
              "output_spec": OBJECT, "isolate_stage": BOOL}, ("path",))
METADATA = obj({**{key: STRING for key in ("name", "author", "category", "description")},
                "tags": STRINGS, "custom_metadata": OBJECT, "physical_size": PHYSICAL_SIZE})
MATERIAL_INPUT = {"images": array(STRING, 1), "textures": {"type": "object", "additionalProperties": STRING},
                  "asset_name": STRING, "creation": CREATION, "model": STRING,
                  "import_mode": STRING, "physical_size": PHYSICAL_SIZE,
                  "automatic_physical_size": BOOL, "resolution": RESOLUTION,
                  "resolution_options": RESOLUTION_OPTIONS, "recipe": array(RECIPE_STEP),
                  "parameters": array(PARAMETER_EDIT), "metadata": METADATA,
                  "activate_channels": STRINGS, "deactivate_channels": STRINGS,
                  "exports": array(EXPORT), "save_path": STRING,
                  "force_compute_barrier": BOOL,
                  "compute_timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 86400},
                  "cancel_grace_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600}}
