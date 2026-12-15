from .native import ENUMS, members, enum, file_path
from substance_mcp_common.errors import PreconditionError


class CatalogService:
    def __init__(self, adapter):
        self.a = adapter

    def types(self, ctx, args):
        return {name: list(members(getattr(self.a.api, name))) for name in ENUMS if hasattr(self.a.api, name)}

    def catalog(self, ctx, args):
        # This fixed map is intentionally not an arbitrary native method router.
        functions = {"filters": self.a.api.get_filters, "materials": self.a.api.get_materials,
                     "texture_generators": self.a.api.get_texture_generators,
                     "export_presets": self.a.api.get_export_presets}
        resources = list(functions[args["kind"]](args.get("search", "")))
        offset, limit = args.get("offset", 0), args.get("limit", 100)
        return {"total": len(resources), "offset": offset,
                "resources": [self.a.refs.resource(ctx, item, args["kind"]) for item in resources[offset:offset + limit]]}

    def preset(self, ctx, args):
        native = self.a.api.get_preset(enum(self.a.api, "MaterialModel", args["model"]), args["name"])
        if native is None:
            raise PreconditionError("preset_not_found", "Material preset not found.")
        return {"ref": ctx.refs.put(native, "sampler_preset"), "name": args["name"], "model": args["model"]}

    def import_resources(self, ctx, args):
        path = file_path(args["path"])
        self.a.invalidate_project_assets("resources_import")
        return [self.a.refs.resource(ctx, item, "imported")
                for item in self.a.api.import_resources(str(path))]

    def exact(self, ctx, kind, name):
        functions = {"filter": self.a.api.get_filters, "material": self.a.api.get_materials}
        values = [r for r in functions[kind](name) if r.name == name]
        if len(values) != 1:
            raise PreconditionError("ambiguous_resource", "Recipe resource name must match exactly one installed resource.",
                                    {"kind": kind, "name": name, "matches": len(values)})
        return values[0]
