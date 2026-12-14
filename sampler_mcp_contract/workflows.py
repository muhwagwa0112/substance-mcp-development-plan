from substance_mcp_common.protocol import spec, STRING, BOOL
from .models import MATERIAL_INPUT, obj, array, INDEX, choice

TOOLS = [
    spec("sampler_batch_photo_directory", "Process matching regular photos in one directory as independent material assets, one photo per item. Nonrecursive, deterministic filename order; rejects duplicate filename stems and exceeds-limit instead of truncating. Uses the existing recipe/compute/export batch and supports resuming never-started items. Extension matching does not prove native image decoding support.",
         {"directory": STRING, "extensions": array(STRING, 1),
          "max_items": {"type": "integer", "minimum": 1, "maximum": 1024},
          "template": obj({key: value for key, value in MATERIAL_INPUT.items()
                           if key not in {"asset_name", "images", "textures", "save_path"}}),
          "on_error": choice("stop", "continue")}, ("directory",), mutates=True),
    spec("sampler_material_from_images", "Create an independent asset, import photographs/textures, apply a typed recipe, compute, export and optionally save SSA. Returns a real job.",
         MATERIAL_INPUT, ("asset_name",), mutates=True),
    spec("sampler_batch_materials", "Process items sequentially with independent assets and native jobs after batch-wide preflight collision checks. Optional journal_path enables durable SQLite WAL tracking. Track the entire batch with sampler_batch_get, not just its first job.",
         {"items": array(obj(MATERIAL_INPUT, ("asset_name",)), 1), "on_error": choice("stop", "continue"),
          "journal_path": STRING}, ("items",), mutates=True),
    spec("sampler_batch_get", "Read all item jobs, retained successes, failures and current batch state.", {"batch_id": STRING}, ("batch_id",), requires_project=False, busy_safe=True),
    spec("sampler_batch_resume", "Explicitly resume only never-started items from a terminal batch in the same session/document (or from a durable WorkflowStore journal when journal_path is provided). Revalidates inputs and output destinations and creates a new tracked batch. Defaults to all eligible items; rejects previously resumed items and never retries successful, failed, cancelled or unknown jobs.",
         {"batch_id": STRING, "indices": array(INDEX, 1), "on_error": choice("stop", "continue"),
          "journal_path": STRING, "run_id": STRING}, ("batch_id",), mutates=True),
    spec("sampler_batch_cancel", "Stop scheduling this batch and request native cancellation of its current item. Await its terminal callback; completed exports and assets/files remain, and an unknown native outcome stops the batch without retry.",
         {"batch_id": STRING}, ("batch_id",), requires_project=False, busy_safe=True),
]
