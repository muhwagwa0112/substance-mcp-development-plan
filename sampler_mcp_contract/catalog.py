from substance_mcp_common.protocol import spec, STRING
from .models import choice, INDEX

TOOLS = [
    spec("sampler_catalog", "Query the current installed filters, materials, texture generators or export presets; returns session resources.",
         {"kind": choice("filters", "materials", "texture_generators", "export_presets"), "search": STRING,
          "offset": INDEX, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}, ("kind",), requires_project=False),
    spec("sampler_types", "Read actual installed enum members, including OpenPBR templates and export formats.", requires_project=False),
    spec("sampler_preset_get", "Resolve a named predefined or custom material preset using its material model.",
         {"model": STRING, "name": STRING}, ("model", "name"), requires_project=False),
    spec("sampler_resources_import", "Import a resource file using Sampler's public import_resources API.",
         {"path": STRING}, ("path",), mutates=True, requires_project=False),
]
