class HostError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.data = code, data


class PreconditionError(HostError):
    changes_applied = False
