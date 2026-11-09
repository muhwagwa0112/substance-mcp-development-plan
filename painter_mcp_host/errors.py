class PainterError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


class PreconditionError(PainterError):
    """Explicit rejection before any document/UI mutation in the handler."""
    changes_applied = False
