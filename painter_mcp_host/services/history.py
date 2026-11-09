"""Undo/redo of captured stroke macros using public Qt history objects."""
from dataclasses import dataclass
from pathlib import Path
import tempfile
import shiboken6
from PySide6.QtCore import QObject, QEvent, QTimer
from PySide6.QtWidgets import QApplication, QUndoView, QWidget
from PySide6.QtGui import QAction
from substance_painter import application, project, ui as painter_ui
from painter_mcp_contract.history import TOOLS
from ..errors import PainterError, PreconditionError
from . import ui


def _stack():
    if application.version() != "12.1.5":
        raise PainterError("ui_version_unprobed", "The native history profile is established only for Painter 12.1.5.")
    views = [w for w in ui._root().findChildren(QUndoView) if w.objectName() == "history"]
    if len(views) != 1 or views[0].stack() is None:
        raise PainterError("history_unavailable", "Expected one observed native history view with a stack.")
    return views[0].stack()


def _action(name):
    actions = [a for a in ui._root().findChildren(QAction) if a.objectName() == name]
    shortcut = "Ctrl+Z" if name == "UNDO" else "Ctrl+Y"
    if len(actions) != 1 or actions[0].shortcut().toString() != shortcut or not actions[0].isEnabled():
        raise PainterError("history_action_unavailable", "The observed native history action is unavailable: " + name)
    return actions[0]


@dataclass(frozen=True)
class CommandTree:
    command: object
    merge_id: int
    children: tuple

    @classmethod
    def capture(cls, command):
        if command is None or not shiboken6.isValid(command):
            raise PainterError("history_changed", "A native command disappeared while capturing the stroke macro.")
        return cls(command, command.id(), tuple(cls.capture(command.child(i)) for i in range(command.childCount())))

    def matches(self, command):
        return (command is self.command and shiboken6.isValid(command)
                and command.id() == self.merge_id and not command.isObsolete()
                and command.childCount() == len(self.children)
                and all(child.matches(command.child(i)) for i, child in enumerate(self.children)))

    def count(self):
        return 1 + sum(child.count() for child in self.children)


@dataclass
class OwnedStroke:
    document: str
    stack: object
    command: object
    index: int
    count: int
    uid: int
    channel: str
    resolution: int
    before: str
    after: str
    command_tree: CommandTree
    raster_stack: object = None
    state: str = "applied"


class Watch(QObject):
    def __init__(self, tool, group=True):
        super().__init__()
        self.stack = _stack()
        self.index = self.stack.index()
        self.user_input = False
        self.closed = False
        self.macro_open = False
        self.macro_label = "Painter MCP: " + tool
        QApplication.instance().installEventFilter(self)
        try:
            # Native Painter commands share a merge id. Qt's public macro creates
            # a distinct non-merging parent for exactly this stroke operation.
            if group:
                self.stack.beginMacro(self.macro_label)
                self.macro_open = True
        except Exception:
            self.close()
            raise

    def eventFilter(self, receiver, event):
        if event.spontaneous() and event.type() in {QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
            QEvent.Type.KeyPress, QEvent.Type.TabletPress, QEvent.Type.Wheel}:
            root = ui._root()
            if isinstance(receiver, QWidget) and (receiver is root or root.isAncestorOf(receiver)):
                self.user_input = True
        return False

    def close(self):
        if not self.closed:
            self.closed = True
            QApplication.instance().removeEventFilter(self)
            try:
                if self.macro_open:
                    self.macro_open = False
                    if shiboken6.isValid(self.stack):
                        self.stack.endMacro()
            finally:
                self.deleteLater()

    def own(self, ctx, uid, channel, resolution, before, after, *, raster_stack=None):
        self.close()
        stack = self.stack
        if self.user_input or _stack() is not stack or stack.index() != self.index + 1 or stack.count() != stack.index():
            return {"available": False, "reason": "No exclusive native macro was observed for this stroke."}
        command = stack.command(self.index)
        # Qt never merges commands whose id is -1. A merged user command must
        # never be mistaken for the bridge's exclusive stroke.
        if command is None or command.id() != -1 or command.text() != self.macro_label or command.childCount() < 1:
            return {"available": False, "reason": "The native command is not the bridge's nonempty non-merging stroke macro."}
        command_tree = CommandTree.capture(command)
        if not command_tree.matches(command):
            return {"available": False, "reason": "The complete native stroke command tree could not be captured."}
        owned = OwnedStroke(ctx.document_id, stack, command, self.index, stack.count(), uid, channel,
                            resolution, before["sha256"], after["sha256"], command_tree, raster_stack)
        return {"available": True, "ref": ctx.refs.put(owned, "history"), "native_index": self.index,
                "native_text": command.text(), "command_merge_id": command.id(),
                "native_child_count": command.childCount(), "native_command_count": command_tree.count(),
                "scope": "complete_owned_stroke_macro"}


def _guard(ctx, owned, action):
    if not isinstance(owned, OwnedStroke) or owned.document != ctx.document_id or not shiboken6.isValid(owned.stack):
        raise PainterError("history_changed", "Owned history belongs to a different document or destroyed stack.")
    stack = _stack()
    required = "applied" if action == "undo" else "undone"
    expected_index = owned.index + 1 if action == "undo" else owned.index
    if owned.state != required or stack is not owned.stack or stack.count() != owned.count or stack.index() != expected_index:
        raise PainterError("history_changed", "Native history changed since the identified bridge stroke.")
    if not shiboken6.isValid(owned.command) or owned.command.id() != -1 or not owned.command_tree.matches(stack.command(owned.index)):
        raise PainterError("history_changed", "The identified native command was replaced or cannot be exclusively identified.")
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition or QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PainterError("history_context_changed", "Native history requires Edition mode without a modal/popup.")
    return stack


def status(ctx, args):
    stack = _stack()
    start = max(0, stack.index() - args.get("limit", 20))
    stop = min(stack.count(), start + args.get("limit", 20))
    owned = []
    for kind, obj in list(ctx.refs.objects.values()):
        if kind != "history" or not isinstance(obj, OwnedStroke):
            continue
        for action in ("undo", "redo"):
            try:
                _guard(ctx, obj, action)
                owned.append({"ref": ctx.refs.put(obj, "history"), "action": action, "uid": obj.uid,
                              "native_child_count": len(obj.command_tree.children),
                              "native_command_count": obj.command_tree.count()})
            except PainterError:
                pass
    return {"index": stack.index(), "count": stack.count(), "clean_index": stack.cleanIndex(),
            "can_undo": stack.canUndo(), "can_redo": stack.canRedo(), "undo_text": stack.undoText(),
            "redo_text": stack.redoText(), "commands": [{"index": i, "text": stack.text(i),
             "merge_id": stack.command(i).id(), "child_count": stack.command(i).childCount()}
             for i in range(start, stop)], "owned": owned}


def _prepare(ctx, args, action):
    owned = ctx.refs.resolve(args["target"], "history")
    stack = _guard(ctx, owned, action)
    _action("UNDO" if action == "undo" else "REDO")
    # Import lazily: paint creates history ownership after its native stroke.
    from .paint import _raster
    temp = tempfile.TemporaryDirectory(prefix="painter-mcp-history-")
    try:
        _, current = _raster(owned.uid, owned.channel, owned.resolution, Path(temp.name) / "current.png", stack=owned.raster_stack)
        expected = owned.after if action == "undo" else owned.before
        if current["sha256"] != expected:
            raise PainterError("history_raster_changed", "The target pixels changed since the identified bridge stroke.")
        _guard(ctx, owned, action)
    except Exception:
        temp.cleanup()
        raise
    return owned, stack, temp


def _perform(ctx, args, action):
    from .paint import _raster
    try:
        owned, stack, temp = _prepare(ctx, args, action)
    except Exception as exc:
        # All preparation is read-only apart from disposable private rasters.
        # No history action or document mutation has run at this boundary.
        raise PreconditionError(getattr(exc, "code", type(exc).__name__), str(exc), getattr(exc, "data", None)) from exc
    try:
        watch = Watch("history_" + action, group=False)
    except Exception:
        temp.cleanup()
        raise
    try:
        job = ctx.jobs.create("history_" + action)
    except Exception:
        watch.close()
        temp.cleanup()
        raise
    job.start()
    timer = QTimer()
    timer.setSingleShot(True)
    job.add_cleanup(timer.stop)
    job.add_cleanup(timer.deleteLater)
    job.add_cleanup(temp.cleanup)
    job.add_cleanup(watch.close)

    def completed():
        try:
            if job.state not in {"queued", "running"}:
                return
            if watch.user_input:
                raise PainterError("history_input_interrupted", "User input interrupted native history execution.")
            expected_index = owned.index if action == "undo" else owned.index + 1
            if ctx.document_id != owned.document or _stack() is not stack or stack.count() != owned.count or stack.index() != expected_index:
                raise PainterError("history_result_mismatch", "Native history did not move exactly one identified command.")
            if not owned.command_tree.matches(stack.command(owned.index)):
                raise PainterError("history_result_mismatch", "The captured native stroke command tree changed during history execution.")
            _, result = _raster(owned.uid, owned.channel, owned.resolution, Path(temp.name) / "result.png", stack=owned.raster_stack)
            expected = owned.before if action == "undo" else owned.after
            if result["sha256"] != expected:
                raise PainterError("history_pixels_mismatch", "The target raster did not return to the identified stroke state.")
            owned.state = "undone" if action == "undo" else "applied"
            ctx.registry.evidence.add("painter_history_" + action)
            job.succeed({"action": action, "uid": owned.uid, "native_index": stack.index(),
                         "native_child_count": len(owned.command_tree.children),
                         "native_command_count": owned.command_tree.count(),
                         "raster": result, "target": ctx.refs.put(owned, "history")})
        except Exception as exc:
            owned.state = "unknown"
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"changes_may_remain": True})

    def run():
        try:
            if job.state not in {"queued", "running"}:
                return
            if watch.user_input:
                raise PainterError("history_input_interrupted", "User input interrupted native history execution.")
            _guard(ctx, owned, action)
            _action("UNDO" if action == "undo" else "REDO").trigger()
            owned.state = "pending"
            timer.timeout.disconnect(run)
            timer.timeout.connect(schedule_completion)
            timer.start(100)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"changes_may_remain": owned.state == "pending"})

    def schedule_completion():
        try:
            project.execute_when_not_busy(completed)
        except Exception as exc:
            owned.state = "unknown"
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"changes_may_remain": True})

    timer.timeout.connect(run)
    timer.start(0)
    return job.accepted({"action": action, "uid": owned.uid})


def register(registry):
    registry.add(TOOLS[0], status)
    registry.add(TOOLS[1], lambda c, a: _perform(c, a, "undo"))
    registry.add(TOOLS[2], lambda c, a: _perform(c, a, "redo"))
