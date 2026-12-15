from substance_mcp_common.protocol import spec, REF, BOOL, STRING
from .models import PARAMETER_TARGET, TYPED_VALUE, choice

TOOLS = [
    spec("sampler_parameters_list", "Read typed layer/blend parameters, bounds, enum labels and nested generator parameters.",
         {"layer": REF, "namespace": choice("layer", "blend")}, ("layer",)),
    spec("sampler_parameter_set", "Validate and assign a typed value by identifier path; never execute source code.",
         {**PARAMETER_TARGET, "value": TYPED_VALUE}, ("layer", "path", "value"), mutates=True),
    spec("sampler_parameter_action", "Expose, unexpose or reset a parameter, including quick-action exposure.",
         {**PARAMETER_TARGET, "action": choice("expose", "unexpose", "reset"),
          "label": STRING, "group": STRING, "for_quick_action": BOOL}, ("layer", "path", "action"), mutates=True),
]
