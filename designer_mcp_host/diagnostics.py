"""Bounded native diagnostics without request arguments or local variables."""
from pathlib import Path
import traceback


def own_trace(exc):
    root = Path(__file__).resolve().parent
    frames = []
    for frame in traceback.extract_tb(exc.__traceback__):
        path = Path(frame.filename).resolve()
        if path.is_relative_to(root):
            frames.append({"module": ".".join(path.relative_to(root).with_suffix("").parts),
                           "function": frame.name, "line": frame.lineno})
    return frames[-12:]
