from . import REF, STRING, spec

TOOLS = [spec("painter_layer_duplicate",
    "Independently duplicate a layer through the observed Painter 12.1.5 Korean UI command, or a group containing only internal instance sources through public smart-material serialization. "
    "Completion requires one new root, distinct subtree/source UIDs including nested procedural image inputs, preserved types/masks and rebinding internal instances/anchors to corresponding copied nodes. "
    "For the closed-group serialization route only, completion additionally compares portable native parameter/source values, blending, projection, geometry masks and references after UID mapping, and verifies that original values remain unchanged. A resource URL relocation is accepted only through an explicit resource_bindings map with matching native name/version and exact Resource.retrieve identity/type/usages readback; file bytes and raster pixels are not compared. The ordinary UI duplicate route retains its existing structure/UID checks and does not claim this full native-value comparison. Group instances keep their internal relationships; external anchor targets remain external. Single instances and groups with external instance sources are rejected before mutation. "
    "Returns a job and the actual copied subtree. Serialization creates a uniquely named Session resource and has no native cancellation.",
    {"node": REF, "name": STRING}, ["node"], mutates=True, route="python_or_qt6")]
