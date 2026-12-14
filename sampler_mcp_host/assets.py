from pathlib import Path
import struct
import zlib

from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.output_spec import inspect_image_header
from substance_mcp_common.request_ledger import Envelope
from .native import creation, dimensions, enum, enum_name, file_path, physical_size, resolution_options


def _paeth_predictor(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def read_image_pixel(path, coord=None):
    """Pure-Python pixel reader for PNG (8/16-bit gray/RGB/RGBA) and uncompressed BMP (24/32-bit)."""
    file_path_obj = Path(path)
    data = file_path_obj.read_bytes()
    # PNG
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        pos = 8
        width = height = bit_depth = color_type = None
        idat = bytearray()
        while pos + 8 <= len(data):
            length, chunk_type = struct.unpack(">I4s", data[pos:pos + 8])
            chunk_data = data[pos + 8:pos + 8 + length]
            pos += 12 + length
            if chunk_type == b"IHDR":
                width, height, bit_depth, color_type, comp, flt, interlace = struct.unpack(">IIBBBBB", chunk_data[:13])
                if comp != 0 or flt != 0 or interlace != 0:
                    raise ValueError("Unsupported interlaced or non-standard PNG.")
            elif chunk_type == b"IDAT":
                idat.extend(chunk_data)
            elif chunk_type == b"IEND":
                break
        channels_map = {0: 1, 2: 3, 4: 2, 6: 4}
        channels = channels_map.get(color_type)
        if not width or not height or channels is None or bit_depth not in (8, 16):
            raise ValueError("Unsupported PNG color_type or bit_depth for pixel probe.")
        raw = zlib.decompress(bytes(idat))
        bpp = channels * (bit_depth // 8)
        stride = width * bpp
        rows = []
        offset = 0
        for y in range(height):
            filter_type = raw[offset]
            offset += 1
            scan = bytearray(raw[offset:offset + stride])
            offset += stride
            prev = rows[y - 1] if y > 0 else bytes(stride)
            if filter_type == 1:  # Sub
                for i in range(bpp, stride):
                    scan[i] = (scan[i] + scan[i - bpp]) & 0xFF
            elif filter_type == 2:  # Up
                for i in range(stride):
                    scan[i] = (scan[i] + prev[i]) & 0xFF
            elif filter_type == 3:  # Average
                for i in range(stride):
                    left = scan[i - bpp] if i >= bpp else 0
                    scan[i] = (scan[i] + ((left + prev[i]) >> 1)) & 0xFF
            elif filter_type == 4:  # Paeth
                for i in range(stride):
                    left = scan[i - bpp] if i >= bpp else 0
                    up = prev[i]
                    up_left = prev[i - bpp] if i >= bpp else 0
                    scan[i] = (scan[i] + _paeth_predictor(left, up, up_left)) & 0xFF
            elif filter_type != 0:
                raise ValueError("Unsupported PNG scanline filter type: " + str(filter_type))
            rows.append(scan)
        px, py = coord if coord is not None else (width // 2, height // 2)
        px = max(0, min(width - 1, px))
        py = max(0, min(height - 1, py))
        start = px * bpp
        if bit_depth == 8:
            vals = tuple(rows[py][start:start + channels])
        else:
            vals = tuple(
                struct.unpack(">H", rows[py][start + i * 2:start + (i + 1) * 2])[0] >> 8
                for i in range(channels)
            )
        if channels == 1:
            return (vals[0], vals[0], vals[0])
        if channels == 2:
            return (vals[0], vals[0], vals[0])
        return vals[:3]
    # BMP (24-bit or 32-bit uncompressed)
    if data.startswith(b"BM") and len(data) >= 54:
        pixel_offset = struct.unpack("<I", data[10:14])[0]
        width, height, _, bpp = struct.unpack("<iiHH", data[18:30])
        if bpp not in (24, 32) or width <= 0 or height == 0:
            raise ValueError("Unsupported BMP format for pixel probe.")
        abs_h = abs(height)
        px, py = coord if coord is not None else (width // 2, abs_h // 2)
        px = max(0, min(width - 1, px))
        py = max(0, min(abs_h - 1, py))
        row_bytes = ((width * bpp + 31) // 32) * 4
        file_y = (abs_h - 1 - py) if height > 0 else py
        idx = pixel_offset + file_y * row_bytes + px * (bpp // 8)
        b, g, r = data[idx], data[idx + 1], data[idx + 2]
        return (r, g, b)
    raise ValueError("Unsupported image format for pixel probe: " + str(file_path_obj))


def _pixel_matches(observed_rgb, expected, tolerance=2):
    if isinstance(expected, dict):
        if "rgb" in expected:
            exp = tuple(expected["rgb"])
        elif "value" in expected:
            v = expected["value"]
            exp = (v, v, v)
        else:
            return False
    elif isinstance(expected, (tuple, list)) and len(expected) == 3:
        exp = tuple(expected)
    elif isinstance(expected, (int, float)):
        exp = (expected, expected, expected)
    else:
        return False
    return all(abs(int(a) - int(b)) <= tolerance for a, b in zip(observed_rgb, exp))


def verify_channel_pixel_probe(exported_maps, expected_probes, *, tolerance=2, pixel_reader=None):
    """Independently verify per-image channel binding via exported map pixel probes (SAM-005).

    Detects missing maps, color mismatches, and swapped channel bindings (e.g. basecolor <-> roughness).
    """
    reader = pixel_reader or read_image_pixel
    channels = {}
    swaps_detected = []
    mismatches = []
    for usage, expected in expected_probes.items():
        map_path = exported_maps.get(usage)
        if not map_path or not Path(map_path).is_file():
            entry = {"verified": False, "reason": "map_file_missing", "path": map_path}
            channels[usage] = entry
            mismatches.append({"channel": usage, **entry})
            continue
        try:
            observed = reader(map_path)
        except Exception as exc:
            entry = {"verified": False, "reason": "pixel_read_failed", "error": str(exc), "path": str(map_path)}
            channels[usage] = entry
            mismatches.append({"channel": usage, **entry})
            continue
        matched = _pixel_matches(observed, expected, tolerance=tolerance)
        entry = {
            "verified": matched,
            "path": str(map_path),
            "observed_rgb": list(observed),
            "expected": expected,
        }
        channels[usage] = entry
        if not matched:
            swapped_with = [
                other_usage for other_usage, other_expected in expected_probes.items()
                if other_usage != usage and _pixel_matches(observed, other_expected, tolerance=tolerance)
            ]
            if swapped_with:
                swaps_detected.append({
                    "channel": usage,
                    "observed_rgb": list(observed),
                    "expected": expected,
                    "matched_expected_of": swapped_with,
                })
            mismatches.append({"channel": usage, **entry, "matched_expected_of": swapped_with})

    verified = bool(expected_probes) and not mismatches and not swaps_detected
    return {
        "per_image_verified": verified,
        "verification_scope": "channel_pixel_probe_verified",
        "channels": channels,
        "swaps_detected": swaps_detected,
        "mismatches": mismatches,
    }


class AssetService:
    def __init__(self, adapter):
        self.a = adapter
        self._last_selection_mismatch = None

    def resolve(self, ctx, reference):
        return ctx.refs.resolve(reference, "sampler_asset")

    def metadata(self, native):
        value = native.metadata
        return {
            "name": value.name,
            "author": value.author,
            "category": value.category,
            "description": value.description,
            "tags": list(value.tags),
            "custom_metadata": self.a.encode(value.custom_metadata),
            "physical_size": {"values": list(value.physical_size), "unit": "cm"},
        }

    def active_name(self):
        try:
            witness = self.a.ui.asset_witness("")
        except PreconditionError as exc:
            if exc.code in ("main_window_unconfirmed", "ui_main_thread_required"):
                return ""
            raise
        return (witness["displayed_name"] or "") if not witness["partial"] and not witness["truncated"] else ""

    def resolution(self, native, active_name=None):
        # Sampler 6.0.4 returned changing 0/256/2048 dimensions for inactive
        # assets across read-only calls. Never expose those values as authored
        # state or let them invalidate every otherwise unchanged reference.
        if native.name != (self.active_name() if active_name is None else active_name):
            return None
        value = list(native.document_resolution)
        return value if len(value) == 2 and all(type(x) is int and x > 0 for x in value) else None

    def describe(self, ctx, record, active_name=None):
        native = record.native
        resolution = self.resolution(native, active_name)
        return {
            "ref": self.a.refs.asset_ref(ctx, record),
            "name": native.name,
            "type": enum_name(native.type),
            "material_model": enum_name(native.material_model),
            "document_resolution": resolution,
            "resolution_state": "selected_asset_sdk_readback" if resolution is not None else "unconfirmed_requires_selected_asset",
            "metadata": self.metadata(native),
        }

    def list(self, ctx, args):
        current = self.a.project_assets()
        names = [native.name for native in current]
        if len(set(names)) != len(names):
            raise PreconditionError("ambiguous_asset_identity", "Duplicate project asset names cannot be safely referenced without a public native UUID.")
        active_name = self.active_name()
        return [self.describe(ctx, self.a.refs.asset(item), active_name) for item in current]

    def selected(self, ctx, args):
        native = self.a.api.get_selected_asset()
        return None if native is None else self.describe(ctx, self.a.refs.asset(native))

    def get(self, ctx, args):
        return self.describe(ctx, self.resolve(ctx, args["asset"]))

    def create_native(self, name, options, select=True):
        if not isinstance(name, str) or not name.strip():
            raise PreconditionError("invalid_asset_name", "Asset name must be nonempty.")
        kwargs = creation(self.a.api, options)
        if any(native.name == name for native in self.a.project_assets()):
            raise PreconditionError("asset_name_exists", "Use a unique asset name to preserve public-API reference identity.")
        from . import phases
        self.a.invalidate_project_assets("asset_create")
        with phases.native_call("create_asset"):
            native = self.a.api.create_asset(name=name, select_asset=select, **kwargs)
        if native is None:
            raise HostError("asset_creation_failed", "Sampler did not return a material asset.")
        return self.a.refs.asset(native)

    def create(self, ctx, args):
        record = self.create_native(args["name"], args["creation"], args.get("select", True))
        return self.describe(ctx, record)

    def select(self, ctx, args):
        """Select a project asset and independently verify SDK + UI identity (SAM-004)."""
        record = self.resolve(ctx, args["asset"])
        target_name = record.native.name
        target_token = record.token
        before_document = ctx.document_id
        before_path = self.a.read_project_path() if hasattr(self.a, "read_project_path") else None
        previous_sdk = self.a.api.get_selected_asset()
        previous_name = None if previous_sdk is None else previous_sdk.name

        native_result = self.a.api.select_asset(record.native)

        # Check for project/document change during selection.
        after_path = self.a.read_project_path() if hasattr(self.a, "read_project_path") else before_path
        if ctx.document_id != before_document or after_path != before_path:
            self._last_selection_mismatch = {"requested": target_name, "reason": "document_changed"}
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "asset_select_document_changed",
                    "message": "The active project/document changed during asset selection.",
                },
                data={
                    "requested_asset": target_name,
                    "previous_asset": previous_name,
                    "before_path": before_path,
                    "after_path": after_path,
                    "automatic_retry": False,
                },
            )

        actual_sdk = self.a.api.get_selected_asset()
        actual_name = None if actual_sdk is None else actual_sdk.name

        # Independently observe UI viewport header witness when Qt UI is available.
        ui_witness = None
        ui_witness_available = False
        try:
            ui_witness = self.a.ui.asset_witness(target_name)
            ui_witness_available = True
        except PreconditionError as exc:
            if exc.code not in ("main_window_unconfirmed", "ui_main_thread_required"):
                raise

        # Verify SDK selected identity against requested target.
        sdk_matches = False
        duplicate_name_conflict = False
        if actual_sdk is not None:
            try:
                current_assets = self.a.project_assets(refresh=True)
                same_name_count = sum(1 for item in current_assets if item.name == target_name)
                if same_name_count > 1:
                    duplicate_name_conflict = True
            except Exception:
                pass
            if not duplicate_name_conflict and actual_name == target_name:
                if actual_sdk is record.native or actual_sdk == record.native:
                    sdk_matches = True
                else:
                    try:
                        matched_record = self.a.refs.asset(actual_sdk)
                        sdk_matches = matched_record.token == target_token and not getattr(matched_record, "deleted", False)
                    except PreconditionError:
                        sdk_matches = False

        # Never return the previous asset as success, and never auto-reclick!
        if native_result is False:
            stayed_previous = (
                (actual_sdk is previous_sdk)
                or (actual_name == previous_name and not sdk_matches)
            )
            if stayed_previous and not sdk_matches:
                self._last_selection_mismatch = {"requested": target_name, "observed": actual_name, "reason": "rejected"}
                return Envelope(
                    "error",
                    changes_applied=False,
                    effect_scope="none",
                    error={
                        "code": "asset_select_rejected",
                        "message": "Sampler returned False for select_asset and the active asset did not switch to the requested target.",
                    },
                    data={
                        "requested_asset": target_name,
                        "previous_asset": previous_name,
                        "observed_sdk_asset": actual_name,
                        "native_return": False,
                        "ui_witness": ui_witness,
                        "automatic_retry": False,
                    },
                )
            self._last_selection_mismatch = {"requested": target_name, "observed": actual_name, "reason": "false_but_changed"}
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "asset_select_outcome_unknown",
                    "message": "select_asset returned False, yet the active selection state changed.",
                },
                data={
                    "requested_asset": target_name,
                    "previous_asset": previous_name,
                    "observed_sdk_asset": actual_name,
                    "native_return": False,
                    "ui_witness": ui_witness,
                    "automatic_retry": False,
                },
            )

        if duplicate_name_conflict:
            self._last_selection_mismatch = {"requested": target_name, "observed": actual_name, "reason": "duplicate_name"}
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "asset_select_ambiguous",
                    "message": "Multiple assets share the target name; selected asset identity cannot be uniquely confirmed.",
                },
                data={
                    "requested_asset": target_name,
                    "observed_sdk_asset": actual_name,
                    "ui_witness": ui_witness,
                    "automatic_retry": False,
                },
            )

        if actual_sdk is None or not sdk_matches:
            self._last_selection_mismatch = {"requested": target_name, "observed": actual_name, "reason": "sdk_mismatch"}
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "asset_select_mismatch",
                    "message": (
                        "Active asset is None after select_asset."
                        if actual_sdk is None
                        else f"Active asset '{actual_name}' does not match requested target '{target_name}'."
                    ),
                },
                data={
                    "requested_asset": target_name,
                    "previous_asset": previous_name,
                    "observed_sdk_asset": actual_name,
                    "native_return": native_result,
                    "ui_witness": ui_witness,
                    "automatic_retry": False,
                    "recovery": "Inspect selection state and resync before performing subsequent asset edits; do not auto-reclick.",
                },
            )

        if ui_witness_available and not ui_witness.get("confirmed"):
            self._last_selection_mismatch = {
                "requested": target_name,
                "observed": actual_name,
                "ui_displayed": ui_witness.get("displayed_name"),
                "reason": "ui_sdk_mismatch",
            }
            return Envelope(
                "outcome_unknown",
                changes_applied="unknown",
                effect_scope="unknown",
                error={
                    "code": "asset_select_ui_sdk_mismatch",
                    "message": "SDK selected asset matched target, but the Qt UI viewport header did not confirm the selection.",
                },
                data={
                    "requested_asset": target_name,
                    "observed_sdk_asset": actual_name,
                    "ui_witness": ui_witness,
                    "native_return": native_result,
                    "automatic_retry": False,
                },
            )

        self._last_selection_mismatch = None
        described = self.describe(ctx, self.a.refs.asset(actual_sdk))
        described.update({
            "selection_verified": True,
            "sdk_selection_verified": True,
            "ui_witness_verified": bool(ui_witness_available and ui_witness.get("confirmed")),
            "ui_witness": ui_witness,
            "native_return": native_result,
            "automatic_retry": False,
        })
        return described

    def delete(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        name = record.native.name
        self.a.invalidate_project_assets("asset_delete")
        self.a.api.delete_asset(record.native)
        if any(native.name == name for native in self.a.project_assets(refresh=True)):
            raise HostError("asset_delete_failed", "The asset remains in the project after delete_asset.")
        self.a.refs.mark_asset_deleted(record)
        ctx.refs.remove(args["asset"])
        return {"deleted": True, "name": name}

    def update(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        if "name" not in args and "resolution" not in args:
            raise PreconditionError("empty_update", "Supply name or resolution.")
        resolution = dimensions(args["resolution"]) if "resolution" in args else None
        if "name" in args and not args["name"].strip():
            raise PreconditionError("invalid_asset_name", "Asset name must be nonempty.")
        if "name" in args and args["name"] != record.native.name and any(native.name == args["name"] for native in self.a.project_assets()):
            raise PreconditionError("asset_name_exists", "Use a unique asset name.")
        if resolution is not None:
            record.native.document_resolution = resolution
        if "name" in args:
            self.a.invalidate_project_assets("asset_rename")
            record.native.name = args["name"]
            record.observed_name = args["name"]
        return self.describe(ctx, record)

    def metadata_get(self, ctx, args):
        return self.metadata(self.resolve(ctx, args["asset"]).native)

    def validate_metadata(self, values):
        if "physical_size" in values:
            physical_size(values["physical_size"])
        custom = values.get("custom_metadata", {})
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in custom.items()):
            raise PreconditionError("invalid_metadata", "Custom metadata must map string keys to string values.")

    def set_metadata(self, native, values):
        self.validate_metadata(values)
        if "name" in values:
            self.a.invalidate_project_assets("metadata_name")
        metadata = native.metadata
        # Fixed documented properties only. Asset.metadata itself is getter-only.
        for key in ("name", "author", "category", "description", "tags", "custom_metadata"):
            if key in values:
                setattr(metadata, key, values[key])
        if "physical_size" in values:
            metadata.physical_size = physical_size(values["physical_size"])

    def metadata_set(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        self.set_metadata(record.native, args["metadata"])
        return self.metadata(record.native)

    def channel_lists(self, values):
        activate, deactivate = values.get("activate", []), values.get("deactivate", [])
        if set(activate) & set(deactivate):
            raise PreconditionError("conflicting_channels", "A channel cannot be activated and deactivated in one request.")
        if not activate and not deactivate:
            raise PreconditionError("empty_channels", "Supply at least one channel.")
        return activate, deactivate

    def channels(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        activate, deactivate = self.channel_lists(args)
        if activate:
            record.native.activate_channels(activate)
        if deactivate:
            record.native.deactivate_channels(deactivate)
        return {
            "requested_activate": activate,
            "requested_deactivate": deactivate,
            "readback": "Public API does not expose an authoritative active-channel list.",
        }

    @staticmethod
    def _probe_source_dimensions(files):
        candidates = list(files.values()) if isinstance(files, dict) else list(files)
        for path in candidates:
            info = inspect_image_header(path)
            if info.get("header_verified") and info.get("width") and info.get("height"):
                return (info["width"], info["height"])
        return None

    def prepare_import(self, args, textures=False, *, output_spec=None, quality_tier=None):
        if args.get("automatic_physical_size") and "physical_size" in args:
            raise PreconditionError("conflicting_physical_size", "Choose automatic or manual physical size, not both.")
        if textures:
            images = args["textures"]
            if not images or not all(isinstance(k, str) and k for k in images):
                raise PreconditionError("empty_textures", "Supply at least one named usage.")
            files = {key: str(file_path(value)) for key, value in images.items()}
            self.texture_image_names(files)
        else:
            if not args["images"]:
                raise PreconditionError("empty_images", "Supply at least one image.")
            files = [str(file_path(value)) for value in args["images"]]
        source_dims = self._probe_source_dimensions(files)
        kwargs = {
            "position": args.get("position", 0),
            "insert_above": args.get("insert_above", True),
            "use_automatic_physical_size": args.get("automatic_physical_size", False),
            "resolution_options": resolution_options(
                self.a.api,
                args.get("resolution_options"),
                output_spec=output_spec,
                source_dimensions=source_dims,
                quality_tier=quality_tier,
            ),
        }
        if "physical_size" in args:
            kwargs["physical_size"] = physical_size(args["physical_size"])
        if not textures:
            mode = args["import_mode"]
            if mode in ("HDR_merge", "use_as_environment"):
                raise PreconditionError("legacy_unprobed", "HDR/environment import enum exists but current environment authoring is deprecated.")
            kwargs["import_option"] = enum(self.a.api, "ImageImportOption", mode)
        return files, kwargs

    @staticmethod
    def texture_image_names(files):
        names = {usage: Path(path).stem for usage, path in files.items()}
        # Even reusing one file for two usages is ambiguous in image_names.
        folded = [name.casefold() for name in names.values()]
        if len(set(folded)) != len(folded):
            raise PreconditionError(
                "ambiguous_texture_image_names",
                "Texture files must have distinct filename stems, including across usages and directories.",
            )
        return names

    @staticmethod
    def image_signature(layer):
        # Copy values before import: retained SDK wrappers can change in place.
        # Positions are deliberately excluded because insertion shifts old layers.
        return (layer.name, enum_name(layer.type), tuple(layer.image_names))

    def bind_texture_usages(self, returned, current, before, names, facts):
        image_type = enum_name(self.a.api.LayerType.layer_image_import)
        snapshots = [(native, self.image_signature(native)) for native in current]
        returned_signature = self.image_signature(returned)
        groups = {}
        for usage, image_name in names.items():
            if returned_signature[1] == image_type and returned_signature[2].count(image_name) == 1:
                native, signature = returned, returned_signature
                identity = "returned_native"
            else:
                candidates = [
                    (native, signature) for native, signature in snapshots
                    if signature[1] == image_type and signature not in before
                    and signature[2].count(image_name) == 1
                ]
                if len(candidates) != 1:
                    raise HostError(
                        "texture_usage_target_ambiguous",
                        "Cannot identify exactly one newly imported image layer for the requested texture.",
                        {"image_name": image_name, "usage": usage, "candidate_count": len(candidates)},
                    )
                native, signature = candidates[0]
                if sum(other == signature for _, other in snapshots) != 1:
                    raise HostError(
                        "texture_usage_target_ambiguous",
                        "The new image layer signature is not unique.",
                        {"image_name": image_name},
                    )
                identity = "fresh_unique_signature"
            # Group by the same immutable signature, retaining the exact returned
            # native when it is available. Resolve every target before any setter.
            group = groups.setdefault(signature, {"native": native, "assignments": [], "identity": identity})
            group["assignments"].append({"image_name": image_name, "usage": usage})

        for signature, group in groups.items():
            has_per_image_getter = callable(getattr(group["native"], "get_image_output_usage", None))
            entry = {
                "layer_name": signature[0],
                "layer_type": signature[1],
                "image_names": list(signature[2]),
                "target_identity": group["identity"],
                "assignments": [],
                "verification_scope": "per_image_sdk_getter_verified" if has_per_image_getter else "aggregate_channel_set_only",
                "verified_aggregate": False,
                "per_image_verified": False,
                "verified": False,
            }
            facts["layers"].append(entry)
            for assignment in group["assignments"]:
                native_ret = group["native"].update_image_output_usage(assignment["image_name"], assignment["usage"])
                ret_kind = (
                    "bool_false" if native_ret is False else
                    "bool_true" if native_ret is True else
                    "none" if native_ret is None else
                    type(native_ret).__name__
                )
                recorded = {
                    **assignment,
                    "native_return": native_ret if isinstance(native_ret, (bool, type(None), str, int)) else str(native_ret),
                    "native_return_kind": ret_kind,
                }
                entry["assignments"].append(recorded)
                if native_ret is False:
                    raise HostError(
                        "texture_usage_native_rejected",
                        "Sampler returned False when binding output usage '"
                        + assignment["usage"]
                        + "' to image '"
                        + assignment["image_name"]
                        + "'.",
                        {
                            "image_name": assignment["image_name"],
                            "usage": assignment["usage"],
                            "native_return": False,
                            "verified_aggregate": False,
                            "per_image_verified": False,
                        },
                    )

        # Separate aggregate channel-set verification from independent per-image verification (SAM-005).
        all_aggregate = True
        all_per_image = True
        any_per_image_getter = False
        for group, entry in zip(groups.values(), facts["layers"]):
            actual = [usage if isinstance(usage, str) else usage.id for usage in group["native"].output_usages]
            requested = [assignment["usage"] for assignment in group["assignments"]]
            entry.update(requested_usages=requested, observed_output_usages=actual)
            if not set(requested).issubset(actual):
                raise HostError(
                    "texture_usage_readback_mismatch",
                    "The imported image layer does not expose all requested output usages after binding.",
                    {"requested_usages": requested, "observed_output_usages": actual},
                )
            entry["verified_aggregate"] = True
            per_image_getter = getattr(group["native"], "get_image_output_usage", None)
            if callable(per_image_getter):
                any_per_image_getter = True
                per_image_ok = True
                per_image_obs = {}
                for assignment in group["assignments"]:
                    obs = per_image_getter(assignment["image_name"])
                    obs_id = obs if isinstance(obs, str) else getattr(obs, "id", None)
                    per_image_obs[assignment["image_name"]] = obs_id
                    if obs_id != assignment["usage"]:
                        per_image_ok = False
                entry["observed_per_image_usages"] = per_image_obs
                if not per_image_ok:
                    raise HostError(
                        "texture_usage_per_image_mismatch",
                        "Per-image SDK getter reported a usage binding mismatch (possible swapped channels).",
                        {"expected": group["assignments"], "observed_per_image_usages": per_image_obs},
                    )
                entry["per_image_verified"] = True
                entry["verification_scope"] = "per_image_sdk_getter_verified"
            else:
                entry["per_image_verified"] = False
                entry["verification_scope"] = "aggregate_channel_set_only"
                all_per_image = False
            # Never set overall verified=True when independent per-image verification is unavailable.
            entry["verified"] = bool(entry["verified_aggregate"] and entry["per_image_verified"])

        facts["verified_aggregate"] = all_aggregate
        facts["per_image_verified"] = bool(any_per_image_getter and all_per_image)
        facts["per_image_readback_available"] = any_per_image_getter
        facts["verification_scope"] = (
            "per_image_sdk_getter_verified" if facts["per_image_verified"] else "aggregate_channel_set_only"
        )
        facts["verified"] = bool(facts["verified_aggregate"] and facts["per_image_verified"])

    verify_channel_pixel_probe = staticmethod(verify_channel_pixel_probe)

    def import_native(self, record, args, textures=False, prepared=None, binding_facts=None):
        files, kwargs = prepared or self.prepare_import(args, textures)
        names = self.texture_image_names(files) if textures else None
        layers = self.a.refs.observe_stack(record)
        if not textures and layers:
            raise PreconditionError("import_mode_would_be_ignored", "Sampler ignores image import modes on nonempty assets. Create an empty asset or use texture import.")
        if kwargs["position"] > max(0, len(layers) - 1):
            raise PreconditionError("invalid_layer_position", "Import position is outside the current stack.")
        before = {self.image_signature(layer) for layer in layers} if textures else None
        facts = {
            "method": "update_image_output_usage",
            "verified": False,
            "verified_aggregate": False,
            "per_image_verified": False,
            "layers": [],
            "verification_scope": "aggregate_channel_set_only",
            "per_image_readback_available": False,
        }
        self.a.invalidate_project_assets("textures_import" if textures else "images_import")
        try:
            from . import phases
            try:
                with phases.native_call("import_textures" if textures else "import_images"):
                    layer = (
                        record.native.import_textures(files, **kwargs)
                        if textures
                        else record.native.import_images(files, **kwargs)
                    )
            finally:
                current = self.a.refs.observe_stack(record, invalidate=True)
            if layer is None:
                raise HostError("image_import_failed", "Sampler did not return an imported layer.")
            if textures:
                self.bind_texture_usages(layer, current, before, names, facts)
            # Keep the SDK's original return layer, including an automatic Upscale.
            return self.a.refs.layer(record, layer)
        except Exception as exc:
            if not textures:
                raise
            raise HostError(
                "texture_usage_binding_partial_failure",
                "Native texture import was attempted, but import/binding could not be completed. "
                "Imported layers and any applied assignments are retained; no rollback or retry was performed.",
                {
                    "partial": True,
                    "native_import_attempted": True,
                    "rollback_performed": False,
                    "automatic_retry_performed": False,
                    "texture_usage_binding": facts,
                    "cause": {
                        "code": getattr(exc, "code", type(exc).__name__),
                        "message": str(exc),
                        "data": getattr(exc, "data", None),
                    },
                },
            ) from exc
        finally:
            if textures and binding_facts is not None:
                binding_facts.update(facts)

    def images_import(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        return self.a.layers.describe(ctx, self.import_native(record, args))

    def textures_import(self, ctx, args):
        record = self.resolve(ctx, args["asset"])
        binding = {}
        imported = self.import_native(record, args, textures=True, binding_facts=binding)
        result = self.a.layers.describe(ctx, imported)
        result["texture_usage_binding"] = binding
        return result
