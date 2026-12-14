from substance_mcp_common.protocol import spec, REF
from .models import EXPORT

TOOLS = [
    spec("sampler_export", "Start an asynchronous export using an installed MaterialExportFormat with implemented file readback (SBSAR/SBS/EXR/PNG/JPG/TGA/TIF). Runs into a per-job isolated staging directory, validates the declared output manifest and headers before atomic no-clobber publication, and enforces finite default timeout (1800s) plus cancel grace deadline (15s) with a native operation fence until terminal callback or verified host recovery. A cancel request alone is not cancellation completion; USD uses the separate named UI adapter.",
         {"asset": REF, "options": EXPORT}, ("asset", "options"), mutates=True),
    spec("sampler_compute", "Compute through a native asynchronous temporary PNG export barrier with finite default timeout (600s) and cancel grace deadline (15s); removes its temporary files only after real native termination.",
         {"asset": REF,
          "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 86400},
          "cancel_grace_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600}},
         ("asset",), mutates=True),
    spec("sampler_cache_clear", "Explicitly clear Sampler render cache; not performed implicitly after ordinary edits.", mutates=True, requires_project=False),
]
