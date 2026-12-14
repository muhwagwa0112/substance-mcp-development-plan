"""Pure-Python StrokeQualityContract and post-stroke region/channel evaluation (P03)."""
from dataclasses import dataclass, field
from ..errors import PainterError, PreconditionError
from .paint_raster import CanonicalRasterBuffer, SAMPLE_TYPE_BYTES, compare_canonical_samples


@dataclass(frozen=True)
class StrokeQualityContract:
    target_document: str | None = None
    target_stack: str | None = None
    target_layer_uid: int | None = None
    target_effect_uid: int | None = None
    channel_usages: tuple[str, ...] = ()
    protected_channels: tuple[str, ...] = ()
    desired_region: dict | None = None     # {tile_id: RegionSpec} (D)
    allowed_region: dict | None = None     # {tile_id: RegionSpec} (A)
    protected_region: dict | None = None   # {tile_id: RegionSpec} (P)
    brush_footprint: dict | None = None
    min_goal_coverage: float = 0.9
    max_leakage: int = 0
    max_leakage_ratio: float = 0.0
    channel_goals: dict = field(default_factory=dict)
    allow_noop: bool = False
    require_protected_channels_observed: bool = True

    @classmethod
    def from_dict(cls, raw: dict) -> "StrokeQualityContract":
        if not isinstance(raw, dict):
            raise PreconditionError("stroke_contract_invalid", "quality_contract must be an object.")
        return cls(
            target_document=raw.get("target_document"),
            target_stack=raw.get("target_stack"),
            target_layer_uid=raw.get("target_layer_uid"),
            target_effect_uid=raw.get("target_effect_uid"),
            channel_usages=tuple(raw.get("channel_usages") or ()),
            protected_channels=tuple(raw.get("protected_channels") or ()),
            desired_region=raw.get("desired_region"),
            allowed_region=raw.get("allowed_region"),
            protected_region=raw.get("protected_region"),
            brush_footprint=raw.get("brush_footprint"),
            min_goal_coverage=float(raw.get("min_goal_coverage", 0.9)),
            max_leakage=int(raw.get("max_leakage", 0)),
            max_leakage_ratio=float(raw.get("max_leakage_ratio", 0.0)),
            channel_goals=dict(raw.get("channel_goals") or {}),
            allow_noop=bool(raw.get("allow_noop", False)),
            require_protected_channels_observed=bool(raw.get("require_protected_channels_observed", True)),
        )


def _resolve_region(region_spec, width: int, height: int) -> set[tuple[int, int]]:
    if region_spec is None or region_spec == "none":
        return set()
    if region_spec == "all":
        return {(x, y) for y in range(height) for x in range(width)}
    if callable(region_spec):
        return {(x, y) for y in range(height) for x in range(width) if region_spec(x, y, width, height)}
    if isinstance(region_spec, dict):
        if "uv_bbox" in region_spec:
            u0, v0, u1, v1 = region_spec["uv_bbox"]
            x0 = max(0, min(width, int(round(u0 * width))))
            x1 = max(0, min(width, int(round(u1 * width))))
            # V=0 at bottom, V=1 at top -> pixel y=0 at top
            y0 = max(0, min(height, int(round((1.0 - v1) * height))))
            y1 = max(0, min(height, int(round((1.0 - v0) * height))))
            return {(x, y) for y in range(y0, y1) for x in range(x0, x1)}
        if "bbox" in region_spec:
            x0, y0, x1, y1 = region_spec["bbox"]
        else:
            x0, y0, x1, y1 = region_spec["x0"], region_spec["y0"], region_spec["x1"], region_spec["y1"]
        x0 = max(0, min(width, int(x0)))
        x1 = max(0, min(width, int(x1)))
        y0 = max(0, min(height, int(y0)))
        y1 = max(0, min(height, int(y1)))
        return {(x, y) for y in range(y0, y1) for x in range(x0, x1)}
    if isinstance(region_spec, (set, frozenset, list, tuple)):
        coords = set()
        for item in region_spec:
            x, y = int(item[0]), int(item[1])
            if 0 <= x < width and 0 <= y < height:
                coords.add((x, y))
        return coords
    raise PreconditionError("stroke_contract_invalid", f"Unsupported region specification: {type(region_spec).__name__}")


def _build_goal_predicate(goal_spec):
    if goal_spec is None:
        return None
    if callable(goal_spec):
        return goal_spec
    if not isinstance(goal_spec, dict):
        raise PreconditionError("stroke_contract_invalid", "Channel goal must be a dict or callable.")

    tol = goal_spec.get("tolerance", 0)

    def _tol_for(idx):
        if isinstance(tol, (list, tuple)):
            return tol[idx]
        return tol

    if "expected" in goal_spec:
        expected = goal_spec["expected"]
        if isinstance(expected, (int, float)):
            exp_tuple = (expected,)
        else:
            exp_tuple = tuple(expected)

        def _pred_expected(sample, x, y, tile_id):
            n = min(len(sample), len(exp_tuple))
            return all(abs(sample[i] - exp_tuple[i]) <= _tol_for(i) for i in range(n))

        return _pred_expected

    if "min" in goal_spec or "max" in goal_spec:
        low = goal_spec.get("min")
        high = goal_spec.get("max")

        def _pred_range(sample, x, y, tile_id):
            for i, val in enumerate(sample):
                if low is not None:
                    lo = low[i] if isinstance(low, (list, tuple)) else low
                    if val < lo:
                        return False
                if high is not None:
                    hi = high[i] if isinstance(high, (list, tuple)) else high
                    if val > hi:
                        return False
            return True

        return _pred_range

    if "target_map" in goal_spec:
        tmap = goal_spec["target_map"]

        def _pred_target(sample, x, y, tile_id):
            buf = tmap.get(tile_id)
            if buf is None:
                return False
            target_sample = buf.pixel_at(x, y)
            return all(abs(sample[i] - target_sample[i]) <= _tol_for(i) for i in range(len(sample)))

        return _pred_target

    raise PreconditionError("stroke_contract_invalid", "Channel goal dict requires 'expected', 'min'/'max', or 'target_map'.")


def _changed_coords_set(before_buf: CanonicalRasterBuffer, after_buf: CanonicalRasterBuffer) -> set[tuple[int, int]]:
    if (before_buf.width != after_buf.width or before_buf.height != after_buf.height
            or before_buf.channels != after_buf.channels
            or before_buf.sample_type != after_buf.sample_type
            or before_buf.alpha != after_buf.alpha):
        raise PainterError("raster_spec_mismatch", "Before/after tile specs differ in stroke evaluation.")
    if before_buf.sample_bytes == after_buf.sample_bytes:
        return set()
    bps = SAMPLE_TYPE_BYTES[before_buf.sample_type]
    step = before_buf.channels * bps
    b_bytes = before_buf.sample_bytes
    a_bytes = after_buf.sample_bytes
    w = before_buf.width
    total = w * before_buf.height
    changed = set()
    for idx in range(total):
        off = idx * step
        if b_bytes[off:off + step] != a_bytes[off:off + step]:
            changed.add((idx % w, idx // w))
    return changed


def _normalize_channel_tiles(tiles_map, default_channel: str) -> dict[str, dict]:
    if not isinstance(tiles_map, dict):
        raise PreconditionError("stroke_eval_invalid", "before_tiles/after_tiles must be dicts.")
    if not tiles_map:
        return {}
    first_val = next(iter(tiles_map.values()))
    if isinstance(first_val, CanonicalRasterBuffer):
        return {default_channel: dict(tiles_map)}
    return {str(ch): dict(tmap) for ch, tmap in tiles_map.items()}


def evaluate_stroke_quality(before_tiles, after_tiles, contract: StrokeQualityContract | dict) -> dict:
    """Evaluate exact before/after canonical tile buffers against a StrokeQualityContract (P03).

    Separates:
      - desired_region (D), allowed_region (A), protected_region (P), and protected_channels
      - exact changed_mask (canonical bytes) vs goal_satisfied_mask (predicate + tolerance)
      - goal_coverage = |D ∩ goal_satisfied_mask| / |D|
      - leakage = |changed_mask ∩ (P ∪ complement(A))| + protected_channel_changes
      - no_op_validated (only when goal already satisfied) vs stroke_quality_mismatch
    """
    if isinstance(contract, dict):
        contract = StrokeQualityContract.from_dict(contract)

    default_ch = contract.channel_usages[0] if contract.channel_usages else "default"
    before_by_ch = _normalize_channel_tiles(before_tiles, default_ch)
    after_by_ch = _normalize_channel_tiles(after_tiles, default_ch)

    protected_set = set(contract.protected_channels)
    target_channels = list(contract.channel_usages) if contract.channel_usages else [
        ch for ch in before_by_ch if ch not in protected_set
    ]
    if not target_channels:
        raise PreconditionError("stroke_contract_invalid", "No target channels available for stroke evaluation.")

    # 1. Verify protected channels observation & zero mutation.
    protected_channels_verified = True
    unobserved_protected = []
    protected_channel_changes = {}
    total_protected_channel_leakage = 0
    for pch in contract.protected_channels:
        if pch not in before_by_ch or pch not in after_by_ch:
            protected_channels_verified = False
            unobserved_protected.append(pch)
            if contract.require_protected_channels_observed:
                raise PreconditionError(
                    "protected_channel_unobserved",
                    f"Required protected channel '{pch}' was not observed before and after the stroke.",
                    {"protected_channel": pch},
                )
            continue
        b_map, a_map = before_by_ch[pch], after_by_ch[pch]
        if set(b_map.keys()) != set(a_map.keys()):
            raise PainterError("raster_tile_set_mismatch", f"Protected channel '{pch}' tile set changed.")
        ch_changed = 0
        for tid in b_map:
            diff = compare_canonical_samples(b_map[tid], a_map[tid])
            ch_changed += diff["changed_pixels"]
        protected_channel_changes[pch] = ch_changed
        total_protected_channel_leakage += ch_changed

    # 2. Evaluate target channels & per-tile regions D, A, P.
    total_changed_pixels = 0
    total_region_leakage = 0
    total_desired_pixels = 0
    total_before_satisfied = 0
    total_goal_satisfied = 0
    goal_evaluated = False
    per_channel = {}
    leakage_by_tile = {}

    for ch in target_channels:
        if ch not in before_by_ch or ch not in after_by_ch:
            raise PreconditionError("target_channel_unobserved", f"Target channel '{ch}' missing from before/after tiles.")
        b_map, a_map = before_by_ch[ch], after_by_ch[ch]
        if set(b_map.keys()) != set(a_map.keys()):
            raise PainterError("raster_tile_set_mismatch", f"Target channel '{ch}' tile set changed.")
        goal_spec = contract.channel_goals.get(ch)
        if goal_spec is None and len(target_channels) == 1 and "default" in contract.channel_goals:
            goal_spec = contract.channel_goals["default"]
        goal_pred = _build_goal_predicate(goal_spec)

        # Validate desired_region tiles against allowed_region tiles upfront.
        if contract.desired_region is not None and contract.allowed_region is not None:
            for dtid in contract.desired_region:
                if dtid not in contract.allowed_region:
                    raise PreconditionError(
                        "stroke_contract_invalid",
                        f"Desired tile {dtid} is not present in allowed_region.",
                        {"tile_id": dtid},
                    )

        ch_tiles = {}
        for tid, before_buf in b_map.items():
            after_buf = a_map[tid]
            w, h = before_buf.width, before_buf.height
            d_mask = _resolve_region(contract.desired_region.get(tid), w, h) if contract.desired_region is not None else set()
            a_mask = (
                _resolve_region(contract.allowed_region.get(tid), w, h)
                if contract.allowed_region is not None else None
            )
            p_mask = _resolve_region(contract.protected_region.get(tid), w, h) if contract.protected_region is not None else set()

            if a_mask is not None and not d_mask.issubset(a_mask):
                raise PreconditionError(
                    "stroke_contract_invalid",
                    f"desired_region on tile {tid} is not contained within allowed_region.",
                    {"tile_id": tid, "overflow_pixels": len(d_mask - a_mask)},
                )
            if d_mask & p_mask:
                raise PreconditionError(
                    "stroke_contract_invalid",
                    f"desired_region on tile {tid} overlaps protected_region.",
                    {"tile_id": tid, "overlap_pixels": len(d_mask & p_mask)},
                )

            changed_mask = _changed_coords_set(before_buf, after_buf)
            outside_a = (changed_mask - a_mask) if a_mask is not None else set()
            inside_p = changed_mask & p_mask
            leakage_mask = outside_a | inside_p

            tile_changed = len(changed_mask)
            tile_leakage = len(leakage_mask)
            total_changed_pixels += tile_changed
            total_region_leakage += tile_leakage
            if tile_leakage:
                leakage_by_tile[tid] = leakage_by_tile.get(tid, 0) + tile_leakage

            tile_desired = len(d_mask)
            tile_before_sat = 0
            tile_after_sat = 0
            if tile_desired > 0 and goal_pred is not None:
                goal_evaluated = True
                for x, y in d_mask:
                    if goal_pred(before_buf.pixel_at(x, y), x, y, tid):
                        tile_before_sat += 1
                    if goal_pred(after_buf.pixel_at(x, y), x, y, tid):
                        tile_after_sat += 1
                total_desired_pixels += tile_desired
                total_before_satisfied += tile_before_sat
                total_goal_satisfied += tile_after_sat

            ch_tiles[tid] = {
                "changed_pixels": tile_changed,
                "desired_pixels": tile_desired,
                "goal_satisfied_pixels": tile_after_sat if (tile_desired > 0 and goal_pred is not None) else None,
                "before_goal_satisfied_pixels": tile_before_sat if (tile_desired > 0 and goal_pred is not None) else None,
                "goal_coverage": (tile_after_sat / tile_desired) if (tile_desired > 0 and goal_pred is not None) else None,
                "leakage": tile_leakage,
                "outside_allowed_pixels": len(outside_a),
                "protected_region_pixels": len(inside_p),
            }
        per_channel[ch] = ch_tiles

    total_leakage = total_region_leakage + total_protected_channel_leakage
    has_goal = total_desired_pixels > 0 and goal_evaluated
    goal_coverage = (total_goal_satisfied / total_desired_pixels) if has_goal else None
    before_goal_coverage = (total_before_satisfied / total_desired_pixels) if has_goal else None
    leakage_ratio = (total_leakage / total_changed_pixels) if total_changed_pixels > 0 else (1.0 if total_leakage > 0 else 0.0)
    brush_footprint_verified = bool(
        isinstance(contract.brush_footprint, dict)
        and contract.brush_footprint.get("native_support_verified") is True
    )

    leakage_exceeded = (
        total_leakage > contract.max_leakage
        or (total_leakage > 0 and leakage_ratio > contract.max_leakage_ratio)
    )

    if leakage_exceeded:
        status = "stroke_quality_mismatch"
        passed = False
        no_op_validated = False
        goal_verified = False
        failure_reason = "protected_channel_changed" if total_protected_channel_leakage > 0 else "region_leakage_detected"
    elif total_changed_pixels == 0:
        if (contract.allow_noop and has_goal and protected_channels_verified
                and goal_coverage >= contract.min_goal_coverage
                and before_goal_coverage >= contract.min_goal_coverage):
            status = "no_op_validated"
            passed = True
            no_op_validated = True
            goal_verified = True
            failure_reason = None
        else:
            status = "stroke_quality_mismatch" if has_goal else "stroke_pixels_unchanged"
            passed = False
            no_op_validated = False
            goal_verified = False
            failure_reason = "no_pixel_change_and_goal_not_satisfied"
    else:
        if not has_goal:
            status = "observed_only"
            passed = False
            no_op_validated = False
            goal_verified = False
            failure_reason = "no_goal_predicate_or_desired_region"
        elif goal_coverage >= contract.min_goal_coverage and protected_channels_verified:
            status = "goal_satisfied"
            passed = True
            no_op_validated = False
            goal_verified = True
            failure_reason = None
        else:
            status = "stroke_quality_mismatch"
            passed = False
            no_op_validated = False
            goal_verified = False
            failure_reason = "goal_coverage_below_threshold" if protected_channels_verified else "protected_channel_unobserved"

    return {
        "status": status,
        "passed": passed,
        "goal_verified": goal_verified,
        "no_op_validated": no_op_validated,
        "observation_only": not has_goal,
        "failure_reason": failure_reason,
        "changed_pixels": total_changed_pixels,
        "desired_pixels": total_desired_pixels,
        "goal_satisfied_pixels": total_goal_satisfied if has_goal else None,
        "goal_coverage": goal_coverage,
        "before_goal_coverage": before_goal_coverage,
        "leakage": total_leakage,
        "region_leakage": total_region_leakage,
        "protected_channel_leakage": total_protected_channel_leakage,
        "leakage_ratio": leakage_ratio,
        "leakage_pixels_by_tile": leakage_by_tile,
        "protected_channel_changes": protected_channel_changes,
        "protected_channels_verified": protected_channels_verified,
        "unobserved_protected_channels": unobserved_protected,
        "brush_footprint_verified": brush_footprint_verified,
        "per_channel": per_channel,
    }
