"""Bounded startup diagnostics: fixed phases and scalar facts, never payloads."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading

_root = Path(__file__).resolve().parent
_lock = threading.RLock()
_failure = None
_gui_thread_id = None
MAX_BYTES = 128 * 1024
_FIELDS = {"source", "main_thread", "qml_requested", "window_count", "stable_ticks", "elapsed_ms", "exception_type", "reason"}
_WORDS = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")


def configure(root):
    """Loader supplies its own fixed directory, never a client-supplied path.

    Avoid writing rotating logs directly inside Sampler's watched plugins folder
    (Sampler 6.1.0's PluginManager watches the plugin directory and triggers
    reloadPlugin on log rotation). Route plugin-folder installs to the private
    per-user local state directory instead.
    """
    global _root
    resolved = Path(root).resolve()
    if any(part.casefold() == "plugins" for part in resolved.parts):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
        log_dir = Path(base) / "SubstanceSamplerMCPNext" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        _root = log_dir.resolve()
    else:
        _root = resolved


def log_path():
    return str(_root / "sampler-startup.log")


def logging_failure():
    return _failure


def record(phase, **facts):
    """Do not pass arguments, results, exception messages or session metadata."""
    global _failure, _gui_thread_id
    if not isinstance(phase, str) or not _WORDS.fullmatch(phase):
        raise ValueError("Startup phase must be a fixed identifier.")
    thread_id = threading.get_native_id()
    if facts.get("main_thread") is True:
        _gui_thread_id = thread_id
    item = {"time": datetime.now(timezone.utc).isoformat(), "pid": os.getpid(), "phase": phase,
            "thread_id": thread_id, "gui_thread_id": _gui_thread_id,
            "gui_thread": thread_id == _gui_thread_id if _gui_thread_id is not None else None}
    for key, value in facts.items():
        if key not in _FIELDS:
            raise ValueError("Unapproved startup log field.")
        if type(value) in (bool, int):
            item[key] = value
        elif isinstance(value, str) and _WORDS.fullmatch(value):
            item[key] = value
        else:
            raise ValueError("Startup logs accept only bounded scalar phase facts.")
    try:
        with _lock:
            target = _root / "sampler-startup.log"
            if target.is_file() and target.stat().st_size >= MAX_BYTES:
                os.replace(target, target.with_suffix(".log.1"))
            with target.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(item, ensure_ascii=True, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        _failure = None
    except OSError as exc:
        # Diagnostics cannot prevent host startup. Expose the failure type to
        # the panel/status instead of pretending that a phase was persisted.
        _failure = type(exc).__name__


@contextmanager
def native_call(name):
    record("native." + name + ".begin")
    try:
        yield
    except Exception as exc:
        record("native." + name + ".failed", exception_type=type(exc).__name__)
        raise
    else:
        record("native." + name + ".end")
