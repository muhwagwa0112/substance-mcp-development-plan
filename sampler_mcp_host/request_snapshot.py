"""One native membership snapshot within one uninterrupted GUI request/turn.

Only successful native reads are stored. No cache is restored after nested
requests/callbacks, no cache survives its scope, and expiration never triggers
an automatic second native enumeration on 6.0.4. On Sampler 6.1.0.0, read-only
C++ SDK property getters (Asset.get_layers, Layer.name/position/type, etc.)
pump Qt's event loop internally; clearing cached values on the single-shot turn
boundary avoids stale reads without falsely aborting uninterrupted requests,
while nested requests/callbacks still expire outer scopes immediately.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from substance_mcp_common.errors import PreconditionError


def _is_qt_pumping_getter_host():
    try:
        from PySide6.QtCore import QCoreApplication
        from .host_versions import QT_PUMPING_GETTER_VERSIONS
        app = QCoreApplication.instance()
        return bool(app is not None and app.applicationVersion() in QT_PUMPING_GETTER_VERSIONS)
    except Exception:
        return False


@dataclass(eq=False)
class Scope:
    alive: bool = True
    expired: bool = False
    epoch: object = None
    values: object = None
    generation: int = 0
    timer_generation: int = 0
    timer_armed: bool = False
    readonly_read_depth: int = 0
    deferred_turn_expiry: bool = False
    reason: str = "scope_started"


class RequestSnapshot:
    def __init__(self):
        self.scopes = []

    @staticmethod
    def expire(scope, reason):
        scope.values = None
        scope.expired = True
        scope.reason = reason
        scope.generation += 1

    def _arm_turn_timer(self, scope):
        if scope.timer_armed or not scope.alive or scope.expired:
            return
        from PySide6.QtCore import QTimer
        scope.timer_armed = True
        timer_generation = scope.timer_generation

        def expire_turn():
            if not scope.alive or scope.timer_generation != timer_generation or scope.expired:
                return
            if scope.readonly_read_depth > 0:
                scope.timer_armed = False
                scope.deferred_turn_expiry = True
                return
            if _is_qt_pumping_getter_host():
                # Drop cached values so no stale asset list survives a Qt turn,
                # but do not fatally poison the uninterrupted request on 6.1.0.0
                # where read-only C++ property getters pump Qt internally.
                scope.values = None
                scope.timer_armed = False
                scope.generation += 1
                scope.reason = "qt_event_loop_boundary_cleared"
                return
            self.expire(scope, "qt_event_loop_boundary")

        # Fires on the next event-loop turn, including a nested Qt loop
        # pumped by a later native call. Own callbacks also enter new scopes.
        QTimer.singleShot(0, expire_turn)

    @contextmanager
    def readonly_native_read(self):
        scope = self.scopes[-1] if self.scopes else None
        if scope is None:
            yield
            return
        scope.readonly_read_depth += 1
        try:
            yield
        finally:
            scope.readonly_read_depth -= 1
            if scope.readonly_read_depth == 0 and scope.deferred_turn_expiry:
                scope.deferred_turn_expiry = False
                if scope.alive and not scope.expired and scope.values is not None:
                    self._arm_turn_timer(scope)

    def begin(self):
        # Entering a nested Qt request/callback is an event-loop boundary.
        # Returning to the outer Python frame cannot revive its old vector.
        for previous in self.scopes:
            self.expire(previous, "nested_request_or_callback")
        scope = Scope()
        self.scopes.append(scope)
        return scope

    def end(self, scope):
        self.expire(scope, "scope_ended")
        scope.alive = False
        self.scopes = [item for item in self.scopes if item is not scope]

    def clear(self):
        for scope in self.scopes:
            self.expire(scope, "adapter_closed")
            scope.alive = False
        self.scopes.clear()

    def invalidate(self, reason):
        for scope in self.scopes:
            scope.values = None
            scope.generation += 1
            scope.reason = reason
        # Do not un-expire a scope. A mutation can pump a nested Qt event loop;
        # callers must explicitly request refresh=True to begin a new read then.

    def get(self, epoch, fetch, *, refresh=False):
        if not self.scopes:
            # Legacy common or a caller without a bounded scope gets no cache.
            return list(fetch())
        scope = self.scopes[-1]
        if refresh:
            scope.values = None
            scope.expired = False
            scope.generation += 1
            scope.timer_generation += 1
            scope.timer_armed = False
            scope.reason = "explicit_refresh"
        if scope.expired:
            raise PreconditionError("asset_snapshot_turn_expired",
                "This request crossed a Qt turn/callback boundary. Its native asset snapshot expired; no automatic enumeration retry was made.",
                {"reason": scope.reason, "automatic_retry": False})
        if scope.epoch != epoch:
            scope.values = None
            scope.epoch = epoch
            scope.generation += 1
        if scope.values is not None:
            return list(scope.values)
        generation = scope.generation
        try:
            values = tuple(fetch())
        except Exception:
            self.expire(scope, "native_read_failed")
            raise
        if (not scope.alive or scope.expired or not self.scopes or self.scopes[-1] is not scope
                or scope.generation != generation):
            raise PreconditionError("asset_snapshot_changed_during_read",
                "The native read returned after its request/document membership was invalidated. No snapshot was cached or read retried.",
                {"automatic_retry": False})
        scope.values = values
        self._arm_turn_timer(scope)
        return list(values)
