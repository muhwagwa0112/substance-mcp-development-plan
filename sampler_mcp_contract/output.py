from substance_mcp_common.protocol import spec, REF
from .models import EXPORT

TOOLS = [
    spec("sampler_export", "Start an asynchronous export using an installed MaterialExportFormat with implemented file readback (SBSAR/SBS/EXR/PNG/JPG/TGA/TIF). Completion requires a native terminal callback and output files. A cancel request alone is not cancellation completion; USD uses the separate named UI adapter.",
         {"asset": REF, "options": EXPORT}, ("asset", "options"), mutates=True),
    spec("sampler_compute", "Compute through a native asynchronous temporary PNG export barrier; removes its temporary files at completion.",
         {"asset": REF}, ("asset",), mutates=True),
    spec("sampler_cache_clear", "Explicitly clear Sampler render cache; not performed implicitly after ordinary edits.", mutates=True, requires_project=False),
]
