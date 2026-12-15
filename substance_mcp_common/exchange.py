"""Explicit, integrity-checked material handoff between independent hosts (R09/R11/C04)."""
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
from .artifacts import atomic_publish_file
from .errors import PreconditionError

MAX_MANIFEST_BYTES = 4 * 1024 * 1024
SUPPORTED_SCHEMAS = frozenset({"substance-material-exchange/1", "substance-material-exchange/2"})
VALID_ROLES = frozenset({"editable_source", "material_archive", "texture", "mesh", "preview"})


def _hash(path):
    value = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
            total += len(chunk)
    return value.hexdigest(), total


def _same_path(a: Path, b: Path) -> bool:
    norm_a = os.path.normcase(str(a.resolve()))
    norm_b = os.path.normcase(str(b.resolve()))
    if norm_a == norm_b:
        return True
    try:
        if a.exists() and b.exists() and os.path.samefile(a, b):
            return True
    except OSError:
        pass
    return False


def artifact(path, role, **metadata):
    path = Path(path).expanduser()
    if not path.is_absolute() or not path.is_file() or path.stat().st_size <= 0:
        raise PreconditionError("exchange_file_unavailable", "An exchange artifact must be an existing nonempty absolute file.")
    if role not in VALID_ROLES:
        raise PreconditionError("exchange_role_invalid", "Name the artifact's actual material role.")
    digest, total = _hash(path)
    return {**metadata, "path": str(path.resolve()), "role": role,
            "bytes": total, "sha256": digest}


def verify_single_artifact(item):
    """Verify one artifact (and any declared dependencies) without re-hashing the whole manifest (R11/C05)."""
    path = Path(item["path"])
    if not path.is_absolute() or not path.is_file() or path.stat().st_size <= 0:
        raise PreconditionError("exchange_file_unavailable", "Artifact no longer exists or is empty.", {"path": str(path)})
    digest, total = _hash(path)
    if total != item.get("bytes") or digest != item.get("sha256"):
        raise PreconditionError("exchange_file_changed", "An artifact changed after its producer exported it.",
                                {"path": str(path), "expected_sha256": item.get("sha256"), "actual_sha256": digest})
    bytes_hashed = total
    files_hashed = 1
    for dep in item.get("dependencies") or ():
        if isinstance(dep, dict) and dep.get("path"):
            dep_path = Path(dep["path"])
            if not dep_path.is_file():
                raise PreconditionError("exchange_dependency_missing", "Declared artifact dependency is missing.", {"path": str(dep_path)})
            dep_digest, dep_size = _hash(dep_path)
            bytes_hashed += dep_size
            files_hashed += 1
            if dep.get("sha256") and dep_digest != dep["sha256"]:
                raise PreconditionError("exchange_dependency_changed", "Declared artifact dependency changed.", {"path": str(dep_path)})
    return {"files_hashed": files_hashed, "bytes_hashed": bytes_hashed, "sha256": digest, "bytes": total}


def validate_manifest(value, *, verify_files=True, stats=None):
    if not isinstance(value, dict) or value.get("schema") not in SUPPORTED_SCHEMAS:
        raise PreconditionError("exchange_schema_invalid", "Expected substance-material-exchange/1 or /2.")
    source, material, files = value.get("source", {}), value.get("material", {}), value.get("files", [])
    if source.get("product") not in {"painter", "sampler", "designer"} or not isinstance(source.get("host_version"), str):
        raise PreconditionError("exchange_source_invalid", "The producing product and observed host version are required.")
    if not isinstance(files, list) or not 1 <= len(files) <= 256 or not isinstance(material, dict):
        raise PreconditionError("exchange_material_invalid", "Material metadata and at least one real artifact are required.")
    # Unknown metadata stays null. A channel name alone does not establish its
    # color space, material-model equivalence or normal handedness.
    for field in ("model", "channels", "physical_size", "normal_convention", "resolution", "uv_tiles"):
        if field not in material:
            raise PreconditionError("exchange_metadata_missing", "Include " + field + " explicitly, using null when unknown.")
    for field, expected in (("model", (str, dict)), ("channels", (list, dict)), ("physical_size", (dict,)),
                            ("normal_convention", (str,)), ("resolution", (list, dict)), ("uv_tiles", (list,))):
        if material[field] is not None and not isinstance(material[field], expected):
            raise PreconditionError("exchange_metadata_invalid", "Invalid " + field + "; use null for unknown metadata.")
    if value.get("schema") == "substance-material-exchange/2":
        for v2_field, expected in (("output_spec", (dict, type(None))), ("export_receipt", (dict, type(None))),
                                   ("dependencies", (list, type(None))), ("conversions", (list, type(None)))):
            if v2_field in value and not isinstance(value[v2_field], expected):
                raise PreconditionError("exchange_v2_invalid", f"Invalid exchange v2 field: {v2_field}")
    identities = set()
    total_files = 0
    total_bytes = 0
    for item in files:
        if not isinstance(item, dict) or item.get("role") not in VALID_ROLES:
            raise PreconditionError("exchange_file_invalid", "Every file requires an explicit artifact role.")
        path = Path(item["path"])
        if not path.is_absolute() or not isinstance(item.get("sha256"), str) or len(item["sha256"]) != 64 or type(item.get("bytes")) is not int or item["bytes"] <= 0:
            raise PreconditionError("exchange_file_invalid", "Each artifact requires an absolute path, positive size and SHA256.")
        key = os.path.normcase(str(path.resolve()))
        if key in identities:
            raise PreconditionError("exchange_file_duplicate", "An exchange file was listed more than once.")
        identities.add(key)
        if verify_files:
            verified = verify_single_artifact(item)
            total_files += verified["files_hashed"]
            total_bytes += verified["bytes_hashed"]
    if isinstance(stats, dict):
        stats["files_hashed"] = stats.get("files_hashed", 0) + total_files
        stats["bytes_hashed"] = stats.get("bytes_hashed", 0) + total_bytes
    return value


def write_manifest(path, *, source, material, files, overwrite=False, schema="substance-material-exchange/1",
                   output_spec=None, export_receipt=None, dependencies=None, conversions=None):
    if schema not in SUPPORTED_SCHEMAS:
        raise PreconditionError("exchange_schema_invalid", "Unsupported exchange schema: " + str(schema))
    value = {
        "schema": schema,
        "source": source,
        "material": material,
        "files": files,
        "metadata_verification": "as_reported_by_producer",
        "receiver_import_verified": False,
    }
    if schema == "substance-material-exchange/2":
        value.update({
            "output_spec": output_spec,
            "export_receipt": export_receipt,
            "dependencies": dependencies or [],
            "conversions": conversions or [],
        })
    validate_manifest(value)
    path = Path(path).expanduser()
    if not path.is_absolute() or path.suffix.lower() != ".json" or not path.parent.is_dir():
        raise PreconditionError("exchange_path_invalid", "Choose an absolute JSON file in an existing directory.")
    if path.exists() and (not path.is_file() or path.is_symlink()):
        raise PreconditionError("exchange_path_invalid", "The manifest destination must be a regular file.")
    # R09: Reject destination colliding with any listed input file (resolved path OR samefile).
    for item in files:
        if _same_path(path, Path(item["path"])):
            raise PreconditionError(
                "exchange_io_collision",
                "Exchange manifest output path collides with one of its own input files.",
                {"path": str(path), "input_path": item["path"]},
            )
    if path.exists() and not overwrite:
        raise PreconditionError("overwrite_required", "The exchange manifest already exists.")

    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    # R09: Match the 4 MiB write limit with read_manifest's 4 MiB limit.
    if len(payload) > MAX_MANIFEST_BYTES:
        raise PreconditionError(
            "exchange_manifest_too_large",
            f"Serialized exchange manifest ({len(payload)} UTF-8 bytes) exceeds the {MAX_MANIFEST_BYTES}-byte limit.",
            {"bytes": len(payload), "max_bytes": MAX_MANIFEST_BYTES},
        )
    expected_sha = hashlib.sha256(payload).hexdigest()
    temporary = None
    cleanup_warnings = []
    published = False
    try:
        fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".material-exchange-", suffix=".tmp")
        temporary = Path(temp_name)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # Re-read and verify staged temporary file before publication.
        staged_digest, staged_size = _hash(temporary)
        if staged_size != len(payload) or staged_digest != expected_sha:
            raise PreconditionError("exchange_staging_corrupt", "Temporary manifest verification digest mismatch.")
        pub = atomic_publish_file(temporary, path, overwrite=overwrite)
        published = True
        return {
            "path": str(path.resolve()),
            "schema": schema,
            "bytes": pub["bytes"],
            "sha256": pub["sha256"],
            "publish_method": pub["method"],
            "file_effect": "published",
            "producer_files_verified": True,
            "receiver_import_verified": False,
            "warnings": cleanup_warnings,
        }
    except Exception as exc:
        if not published and not isinstance(exc, PreconditionError):
            raise PreconditionError("exchange_publish_failed", str(exc), {"file_effect": "none"}) from exc
        raise
    finally:
        if temporary is not None and temporary.exists():
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                cleanup_warnings.append({"code": "exchange_temp_cleanup_failed", "path": str(temporary), "message": str(exc)})


def read_manifest(path, *, stats=None):
    path = Path(path).expanduser()
    if not path.is_absolute() or not path.is_file() or path.stat().st_size > MAX_MANIFEST_BYTES:
        raise PreconditionError("exchange_path_invalid", "Choose an existing absolute exchange JSON file no larger than 4 MiB.")
    def nonfinite(value):
        raise PreconditionError("exchange_json_invalid", "Non-finite JSON metadata is not accepted.")
    def finite_float(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise PreconditionError("exchange_json_invalid", "Non-finite JSON float is not accepted.")
        return parsed
    return validate_manifest(
        json.loads(path.read_text(encoding="utf-8"), parse_constant=nonfinite, parse_float=finite_float),
        verify_files=True,
        stats=stats,
    )
