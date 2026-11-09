"""Read only documented properties of recognized built-in Qt controls."""
import math


def control_state(obj, bases):
    values = {}
    if "QQuickAbstractButton" in bases:
        values.update(checkable=obj.property("checkable") is True, checked=obj.property("checked") is True)
    if "QQuickComboBox" in bases:
        values.update(current_index=obj.property("currentIndex"), current_text=obj.property("currentText"),
                      highlighted_index=obj.property("highlightedIndex"), count=obj.property("count"),
                      editable=obj.property("editable") is True)
    if any(base in bases for base in ("QQuickSlider", "QQuickSpinBox", "QQuickDial")):
        for native, output in (("value", "value"), ("from", "minimum"), ("to", "maximum"), ("stepSize", "step")):
            value = obj.property(native)
            values[output] = value if type(value) in (int, float) and math.isfinite(value) else None
    return values
