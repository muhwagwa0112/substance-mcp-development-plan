"""Document knowledge is distinct from a saved filename and from dirty state."""
import uuid


class DocumentState:
    def __init__(self):
        self.epoch = str(uuid.uuid4())
        self.path = None
        self.confirmed_unsaved = False
        self.replacement_uncertain = False
        self.created_name = None
        self.expected_path = None
        self.pending_previous_path = None

    @property
    def known(self):
        return bool(self.path or self.confirmed_unsaved)

    @property
    def state(self):
        if self.replacement_uncertain:
            return "replacement_outcome_unknown"
        if self.path:
            return "confirmed_saved"
        if self.confirmed_unsaved:
            return "confirmed_unsaved"
        return "home_or_unobserved_unsaved_document"

    def observe_path(self, path):
        """Return true only when an observed path change replaces our epoch."""
        if self.replacement_uncertain and self.expected_path and self.pending_previous_path and path:
            if self._same_path(path, self.pending_previous_path) and not self._same_path(path, self.expected_path):
                return False  # Queued replacement has not changed the native path yet.
        if self.path is None:
            self.path = path
            return False
        if path != self.path:
            if self.expected_path and path and self._same_path(path, self.expected_path):
                uncertain = self.replacement_uncertain
                previous_path = self.pending_previous_path
                self.adopt_saved_path(path)
                # A matching filename alone does not resolve native recovery
                # or resource-update dialogs. The open/create owner confirms
                # the visible project before asset access becomes available.
                if uncertain:
                    self.replacement_uncertain = True
                    self.pending_previous_path = previous_path
                return False
            self.replace(path)
            return True
        # An unchanged empty path cannot disprove an explicitly confirmed
        # unsaved document. It must never establish one on the home screen.
        return False

    def replace(self, path, confirmed=False, uncertain=False):
        self.epoch = str(uuid.uuid4())
        self.path = path
        self.confirmed_unsaved = bool(confirmed and not path)
        self.replacement_uncertain = bool(uncertain)
        self.created_name = None
        self.expected_path = None
        self.pending_previous_path = None

    @staticmethod
    def _same_path(left, right):
        from pathlib import Path
        return Path(left).resolve() == Path(right).resolve()

    def record_creation(self, name, expected_path):
        self.created_name = name
        self.expected_path = str(expected_path)

    def confirm_created(self):
        self.confirmed_unsaved = not bool(self.path)
        self.replacement_uncertain = False
        self.pending_previous_path = None

    def revoke_unsaved(self):
        self.replace("", uncertain=True)

    def adopt_saved_path(self, path):
        """A successful save-as changes the path, preserving document identity."""
        if not path:
            return False
        self.path = path
        self.confirmed_unsaved = False
        self.replacement_uncertain = False
        self.pending_previous_path = None
        return True

    def snapshot(self):
        return {"path": self.path, "confirmed_unsaved": self.confirmed_unsaved,
                "replacement_uncertain": self.replacement_uncertain, "state": self.state,
                "created_name": self.created_name, "expected_path": self.expected_path}
