"""Native paint selection identity and the documented layer export context."""
from dataclasses import dataclass
from substance_painter import layerstack, textureset
from ..errors import PreconditionError
from . import layers


@dataclass(frozen=True)
class Target:
    uid: int
    owner_uid: int
    stack: object
    part: str
    effect: bool

    def node(self):
        return layerstack.get_node_by_uid(self.uid)

    def owner(self):
        return layerstack.get_node_by_uid(self.owner_uid)

    @property
    def selection_type(self):
        return layerstack.SelectionType.Mask if self.part == "mask" else layerstack.SelectionType.Content

    @property
    def raster_scope(self):
        return ("composed_layer_" if self.effect else "layer_") + ("mask" if self.part == "mask" else "channel")

    def require_visible(self):
        # Completion depends on an observed rendered raster. Hidden content
        # also produced unchanged output, so reject it before delivering input.
        node = self.node()
        while node is not None:
            if not node.is_visible():
                raise PreconditionError("paint_target_hidden", "The painting target and its parent hierarchy must be visible.")
            node = node.get_parent()

    def select(self):
        node = self.node()
        layerstack.set_selected_nodes([node])
        if not self.effect:
            layerstack.set_selection_type(node, self.selection_type)

    def matches(self, *, check_active=True):
        node = self.node()
        if check_active and textureset.get_active_stack().stack_id != self.stack.stack_id:
            return False
        if node.get_stack().stack_id != self.stack.stack_id or [n.uid() for n in layerstack.get_selected_nodes(self.stack)] != [self.uid]:
            return False
        if self.effect:
            if not isinstance(node, layerstack.PaintEffectNode) or node.get_parent().uid() != self.owner_uid:
                return False
            if node.is_in_mask_stack() != (self.part == "mask"):
                return False
        elif layerstack.get_selection_type(node) != self.selection_type:
            return False
        return self.part != "mask" or self.owner().has_mask()


def _make(node, part):
    effect = isinstance(node, layerstack.PaintEffectNode)
    owner = node.get_parent() if effect else node
    if part not in {"content", "mask"} or not isinstance(owner, layerstack.LayerNode):
        raise PreconditionError("paint_target_required", "Use a Paint layer's Content, a layer Mask, or a Paint effect.")
    if effect and node.is_in_mask_stack() != (part == "mask"):
        raise PreconditionError("paint_effect_stack_mismatch", "target must match the Paint effect's Content or Mask stack.")
    if part == "mask":
        if not owner.has_mask():
            raise PreconditionError("mask_required", "The target layer has no mask to paint.")
    elif not effect and not isinstance(node, layerstack.PaintLayerNode):
        raise PreconditionError("paint_target_required", "Content input requires a Paint layer or Paint effect.")
    return Target(node.uid(), owner.uid(), node.get_stack(), part, effect)


def from_args(ctx, args):
    node = layers._node(ctx, args["node"])
    target = _make(node, args.get("target", "content"))
    if target.part == "mask" and args.get("channel_identifier", "mask") != "mask":
        raise PreconditionError("mask_channel_required", "Mask input uses channel_identifier:mask.")
    if target.part != "mask" and "mask_value" in args:
        raise PreconditionError("mask_target_required", "mask_value is available only with target:mask.")
    return target


def selected():
    stack = textureset.get_active_stack()
    nodes = layerstack.get_selected_nodes(stack)
    if len(nodes) != 1:
        raise PreconditionError("paint_target_required", "Select exactly one painting target.")
    node = nodes[0]
    if isinstance(node, layerstack.PaintEffectNode):
        part = "mask" if node.is_in_mask_stack() else "content"
    elif isinstance(node, layerstack.LayerNode):
        selection = layerstack.get_selection_type(node)
        if selection not in {layerstack.SelectionType.Mask, layerstack.SelectionType.Content}:
            raise PreconditionError("paint_target_required", "Select Content or Mask for the painting target.")
        part = "mask" if selection == layerstack.SelectionType.Mask else "content"
    else:
        raise PreconditionError("paint_target_required", "Select a Paint effect, Paint layer Content, or layer Mask.")
    return _make(node, part)
