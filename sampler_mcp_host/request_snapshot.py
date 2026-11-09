"""One native membership snapshot within one uninterrupted GUI request/turn.

Only successful native reads are stored. No cache is restored after nested
requests/callbacks, no cache survives its scope, and expiration never triggers
an automatic second native enumeration.
"""
from dataclasses import dataclass
from substance_mcp_common.errors import PreconditionError


@dataclass(eq=False)
class Scope:
    alive: bool = True
    expired: bool = False
    epoch: object = None
    values: object = None
    generation: int = 0
    timer_generation: int = 0
    timer_armed: bool = False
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
        if not scope.timer_armed:
            from PySide6.QtCore import QTimer
            scope.timer_armed = True
            timer_generation = scope.timer_generation
            def expire_turn():
                if scope.alive and scope.timer_generation == timer_generation:
                    self.expire(scope, "qt_event_loop_boundary")
            # Fires on the next event-loop turn, including a nested Qt loop
            # pumped by a later native call. Own callbacks also enter new scopes.
            QTimer.singleShot(0, expire_turn)
        return list(values)
