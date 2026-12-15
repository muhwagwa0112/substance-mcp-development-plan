from substance_mcp_common.protocol import spec, REF, STRING, BOOL
from .models import CREATION, RESOLUTION, METADATA, STRINGS, IMPORT_OPTIONS, array

TOOLS = [
    spec("sampler_assets_list", "List current project assets with opaque handles."),
    spec("sampler_asset_selected", "Read the selected asset, or null when no asset is selected."),
    spec("sampler_asset_get", "Read an asset, including metadata, resolution and model.", {"asset": REF}, ("asset",)),
    spec("sampler_asset_create", "Create a material using exactly one tagged create_asset overload.",
         {"name": STRING, "creation": CREATION, "select": BOOL}, ("name", "creation"), mutates=True),
    spec("sampler_asset_select", "Select a project asset.", {"asset": REF}, ("asset",), mutates=True),
    spec("sampler_asset_delete", "Delete an asset and invalidate its layer and parameter handles.", {"asset": REF}, ("asset",), mutates=True),
    spec("sampler_asset_update", "Set the documented asset name and document resolution.",
         {"asset": REF, "name": STRING, "resolution": RESOLUTION}, ("asset",), mutates=True),
    spec("sampler_metadata_get", "Read metadata with native physical size expressed in centimeters.", {"asset": REF}, ("asset",)),
    spec("sampler_metadata_set", "Set typed asset metadata and convert physical size to centimeters.",
         {"asset": REF, "metadata": METADATA}, ("asset", "metadata"), mutates=True),
    spec("sampler_asset_channels", "Activate or deactivate explicit computation channels.",
         {"asset": REF, "activate": STRINGS, "deactivate": STRINGS}, ("asset",), mutates=True),
    spec("sampler_images_import", "Import images with the installed ImageImportOption. Reject nonempty stacks when mode would be ignored.",
         {"asset": REF, "images": array(STRING, 1), "import_mode": STRING, **IMPORT_OPTIONS},
         ("asset", "images", "import_mode"), mutates=True),
    spec("sampler_textures_import", "Import usage-to-absolute-file mappings as a texture layer.",
         {"asset": REF, "textures": {"type": "object", "additionalProperties": STRING}, **IMPORT_OPTIONS},
         ("asset", "textures"), mutates=True),
]
