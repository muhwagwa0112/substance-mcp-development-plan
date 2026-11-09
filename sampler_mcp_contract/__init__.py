"""Sampler domain schemas; Adobe and MCP imports are deliberately absent."""


def tools():
    from . import project, catalog, assets, layers, parameters, output, workflows, ui, tiling, clone_patch, clone_brush
    return [tool for module in (project, catalog, assets, layers, parameters, output, workflows, ui, tiling, clone_patch, clone_brush)
            for tool in module.TOOLS]
