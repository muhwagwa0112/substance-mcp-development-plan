"""Explicit, integrity-checked material handoff between independent hosts."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from .errors import PreconditionError


def _hash(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def artifact(path, role, **metadata):
    path = Path(path).expanduser()
    if not path.is_absolute() or not path.is_file() or path.stat().st_size <= 0:
        raise PreconditionError("exchange_file_unavailable", "An exchange artifact must be an existing nonempty absolute file.")
    if role not in {"editable_source", "material_archive", "texture", "mesh", "preview"}:
        raise PreconditionError("exchange_role_invalid", "Name the artifact's actual material role.")
    return {**metadata, "path": str(path.resolve()), "role": role,
            "bytes": path.stat().st_size, "sha256": _hash(path)}


def validate_manifest(value, *, verify_files=True):
    if not isinstance(value, dict) or value.get("schema") != "substance-material-exchange/1":
        raise PreconditionError("exchange_schema_invalid", "Expected substance-material-exchange/1.")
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
    identities = set()
    for item in files:
        if not isinstance(item, dict) or item.get("role") not in {"editable_source", "material_archive", "texture", "mesh", "preview"}:
            raise PreconditionError("exchange_file_invalid", "Every file requires an explicit artifact role.")
        path = Path(item["path"])
        if not path.is_absolute() or not isinstance(item.get("sha256"), str) or len(item["sha256"]) != 64 or type(item.get("bytes")) is not int or item["bytes"] <= 0:
            raise PreconditionError("exchange_file_invalid", "Each artifact requires an absolute path, positive size and SHA256.")
        key = os.path.normcase(str(path.resolve()))
        if key in identities:
            raise PreconditionError("exchange_file_duplicate", "An exchange file was listed more than once.")
        identities.add(key)
        if verify_files:
            actual = artifact(str(path), item["role"])
            if actual["bytes"] != item.get("bytes") or actual["sha256"] != item.get("sha256"):
                raise PreconditionError("exchange_file_changed", "An artifact changed after its producer exported it.", {"path": str(path)})
    return value


def write_manifest(path, *, source, material, files, overwrite=False):
    value = {"schema": "substance-material-exchange/1", "source": source,
             "material": material, "files": files,
             "metadata_verification": "as_reported_by_producer", "receiver_import_verified": False}
    validate_manifest(value)
    path = Path(path)
    if not path.is_absolute() or path.suffix.lower() != ".json" or not path.parent.is_dir():
        raise PreconditionError("exchange_path_invalid", "Choose an absolute JSON file in an existing directory.")
    if path.exists() and (not path.is_file() or path.is_symlink()):
        raise PreconditionError("exchange_path_invalid", "The manifest destination must be a regular file.")
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    if not overwrite:
        try:
            with path.open("xb") as stream:
                stream.write(payload)
        except FileExistsError as exc:
            raise PreconditionError("overwrite_required", "The exchange manifest already exists.") from exc
    else:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".material-exchange-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return {"path": str(path), "bytes": len(payload), "sha256": _hash(path),
            "producer_files_verified": True, "receiver_import_verified": False}


def read_manifest(path):
    path = Path(path)
    if not path.is_absolute() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise PreconditionError("exchange_path_invalid", "Choose an existing absolute exchange JSON file no larger than 4 MiB.")
    def nonfinite(value):
        raise PreconditionError("exchange_json_invalid", "Non-finite JSON metadata is not accepted.")
    return validate_manifest(json.loads(path.read_text(encoding="utf-8"), parse_constant=nonfinite))
