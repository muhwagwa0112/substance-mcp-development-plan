"""Small, explicit conversions for the installed Sampler API."""
import math
from pathlib import Path
from substance_mcp_common.errors import HostError, PreconditionError

ENUMS = ("Type", "Widget", "LayerType", "BlendMode", "AssetType", "ImageImportOption",
         "MaterialModel", "PredefinedPreset", "MaterialExportFormat", "MaterialType",
         "ImageImportResolutionPolicy", "WaitStatus")


def members(cls):
    return {name: getattr(cls, name) for name in dir(cls)
            if not name.startswith("_") and isinstance(getattr(cls, name), cls)}


def enum(api, type_name, name):
    if type_name not in ENUMS or not isinstance(name, str):
        raise PreconditionError("invalid_enum", "Use an installed enum member name.")
    values = members(getattr(api, type_name))
    if name not in values:
        raise PreconditionError("invalid_enum", "Unknown " + type_name + " member: " + name,
                                {"available": list(values)})
    return values[name]


def enum_name(value):
    name = getattr(value, "name", None)
    if isinstance(name, str):
        return name
    return str(value).split(".")[-1]


def file_path(value, *, exists=True, suffix=None):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise PreconditionError("invalid_path", "Use a nonempty absolute local path.")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise PreconditionError("absolute_path_required", "Relative paths are not accepted: " + value)
    path = path.resolve()
    if exists and not path.is_file():
        raise PreconditionError("file_missing", "Input file does not exist: " + str(path))
    if suffix and path.suffix.lower() != suffix:
        raise PreconditionError("invalid_extension", "Expected " + suffix + " file.")
    if not exists and not path.parent.is_dir():
        raise PreconditionError("directory_missing", "Create the output parent directory first: " + str(path.parent))
    return path


def output_directory(value):
    path = Path(value).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise PreconditionError("output_directory_required", "Export requires an existing absolute directory.")
    return path.resolve()


def dimensions(value):
    result = (value["width"], value["height"])
    if any(type(item) is not int or not 1 <= item <= 8192 for item in result):
        raise PreconditionError("invalid_resolution", "Resolution must contain two integer pixel sizes from 1 to 8192.")
    return result


def physical_size(value):
    # Installed 6.0.4 executable's PhysicalSizeUtils.prettyPrint converts vector3
    # components with GUIApp.Units.stringToMeter(component, "cm").
    factors = {"m": 100.0, "cm": 1.0, "mm": 0.1, "in": 2.54}
    if not isinstance(value, dict) or value.get("unit") not in factors:
        raise PreconditionError("physical_size_unit", "Specify m, cm, mm or in explicitly.")
    values = (value.get("width"), value.get("height"), value.get("depth", 0))
    for i, item in enumerate(values):
        if type(item) not in (int, float) or not math.isfinite(item) or item < 0 or (i < 2 and item == 0):
            raise PreconditionError("invalid_physical_size", "Width/height must be positive, depth nonnegative and all values finite.")
    return tuple(float(item) * factors[value["unit"]] for item in values)


def resolution_options(api, value=None):
    value = value or {}
    return api.ImageResolutionOptions(add_crop=value.get("add_crop", False), upscale=value.get("upscale", False),
        policy=enum(api, "ImageImportResolutionPolicy", value.get("policy", "forced")),
        document_resolution=dimensions(value.get("document_resolution", {"width": 2048, "height": 2048})))


def require_changed(result, operation):
    if result is False:
        raise HostError("native_rejected", "Sampler did not apply " + operation + ".")


def creation(api, value):
    mode = value.get("mode")
    allowed = {"default": {"mode"}, "model_usages": {"mode", "model", "usages"},
               "preset": {"mode", "model", "preset_name"}, "predefined": {"mode", "model", "predefined"}}
    if mode not in allowed or set(value) - allowed[mode]:
        raise PreconditionError("conflicting_creation_options", "Use exactly one tagged create_asset overload.")
    if mode == "default":
        return {"type": api.AssetType.material}
    model = enum(api, "MaterialModel", value.get("model"))
    if mode == "model_usages":
        if "usages" not in value:
            raise PreconditionError("usages_required", "model_usages requires an explicit usage list.")
        return {"model": model, "usages": value["usages"]}
    if mode == "predefined":
        return {"model": model, "preset": enum(api, "PredefinedPreset", value.get("predefined"))}
    if not value.get("preset_name"):
        raise PreconditionError("preset_required", "A named preset is required.")
    preset = api.get_preset(model, value["preset_name"])
    if preset is None:
        raise PreconditionError("preset_not_found", "Sampler did not find the requested material preset.")
    return {"preset": preset}
