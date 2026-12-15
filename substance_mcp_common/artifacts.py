"""Staged, no-clobber artifact publication and reconciliation (R09/R11/DS-03/DS-06/SAM-002/C07)."""
import dataclasses
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import uuid
from .errors import PreconditionError
from .output_spec import (
    MaterialOutputSpec,
    OutputComparison,
    compare_output_set,
    normalize_output_spec,
    observe_artifact,
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclasses.dataclass
class StagedItem:
    key: str
    relative_path: str
    stage_path: Path
    destination_path: Path
    prior_exists: bool
    prior_sha256: str | None


@dataclasses.dataclass
class ArtifactSet:
    job_id: str
    output_root: Path
    stage_dir: Path
    overwrite: bool
    items: list[StagedItem]
    spec: MaterialOutputSpec | None = None
    comparison: OutputComparison | None = None
    manifest_path: Path | None = None


@dataclasses.dataclass
class PublishReceipt:
    job_id: str
    output_root: str
    stage_dir: str
    status: str  # published | partial_failure | failed
    published: list[dict]
    staged: list[dict]
    retained: list[dict]
    backups: list[dict]
    errors: list[dict]
    completion_manifest: str | None = None


@dataclasses.dataclass
class PublicationState:
    job_id: str
    complete: bool
    verified_files: list[str]
    missing_files: list[str]
    modified_externally: list[str]


def _inside_root(target: Path, root: Path) -> Path:
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_root):
        raise PreconditionError("output_path_escape", "Output path escapes the designated output root: " + str(target))
    return resolved_target


def prepare_artifact_set(output_root, expected, *, overwrite=False, job_id=None, spec=None) -> ArtifactSet:
    root = Path(output_root).expanduser()
    if not root.is_absolute():
        raise PreconditionError("output_root_invalid", "output_root must be an absolute path.")
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    job_id = job_id or str(uuid.uuid4())
    stage_dir = Path(tempfile.mkdtemp(prefix=f".substance-stage-{job_id[:8]}-", dir=root))

    normalized_spec = normalize_output_spec(spec) if spec is not None else None
    entries = list(normalized_spec.entries) if normalized_spec is not None else list(expected)
    items = []
    seen = set()
    for entry in entries:
        if isinstance(entry, str):
            rel = entry.replace("\\", "/").lstrip("/")
            key = rel
        elif hasattr(entry, "relative_path"):
            rel = entry.relative_path
            key = entry.key
        elif isinstance(entry, dict):
            rel = str(entry["relative_path"]).replace("\\", "/").lstrip("/")
            key = str(entry.get("key", rel))
        else:
            raise PreconditionError("output_spec_invalid", "Invalid expected output descriptor.")
        fold = rel.casefold()
        if fold in seen:
            raise PreconditionError("output_collision", "Duplicate destination relative path: " + rel)
        seen.add(fold)
        dst = _inside_root(root / rel, root)
        if dst.exists():
            if dst.is_symlink() or not dst.is_file():
                raise PreconditionError("destination_not_regular_file", "Destination exists and is not a regular file: " + str(dst))
            if not overwrite:
                raise PreconditionError("overwrite_required", "Destination file already exists and overwrite is false: " + str(dst))
            prior_exists = True
            prior_sha = _sha256(dst)
        else:
            prior_exists = False
            prior_sha = None
        stg = _inside_root(stage_dir / rel, stage_dir)
        stg.parent.mkdir(parents=True, exist_ok=True)
        items.append(StagedItem(
            key=key,
            relative_path=rel,
            stage_path=stg,
            destination_path=dst,
            prior_exists=prior_exists,
            prior_sha256=prior_sha,
        ))
    return ArtifactSet(
        job_id=job_id,
        output_root=root,
        stage_dir=stage_dir,
        overwrite=bool(overwrite),
        items=items,
        spec=normalized_spec,
    )


def verify_staged_set(artifact_set: ArtifactSet, spec=None, native_report=None, reader=None) -> OutputComparison:
    active_spec = normalize_output_spec(spec) if spec is not None else artifact_set.spec
    if active_spec is None:
        active_spec = normalize_output_spec({
            "entries": [{"key": i.key, "relative_path": i.relative_path, "required": True} for i in artifact_set.items]
        })
    observed = []
    for candidate in sorted(artifact_set.stage_dir.rglob("*")):
        if candidate.is_file():
            observed.append(observe_artifact(candidate, reader=reader, root=artifact_set.stage_dir))
    comparison = compare_output_set(active_spec, observed)
    artifact_set.spec = active_spec
    artifact_set.comparison = comparison
    return comparison


def atomic_publish_file(src: Path, dst: Path, *, overwrite=False,
                        expected_existing_sha256=None, backup_dir: Path | None = None):
    """Publish one staged regular file atomically without silently clobbering."""
    src = Path(src)
    dst = Path(dst)
    if not src.is_file() or src.is_symlink():
        raise PreconditionError("staged_file_missing", "Staged artifact missing or invalid: " + str(src))
    if dst.exists() and (dst.is_symlink() or not dst.is_file()):
        raise PreconditionError("destination_not_regular_file", "Destination is not a regular file: " + str(dst))
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_digest = _sha256(src)
    backup_path = None
    if not overwrite:
        # Atomic no-clobber via same-filesystem hard link; never silently fall
        # back to os.replace which would clobber concurrent writers.
        try:
            os.link(src, dst)
        except FileExistsError as exc:
            raise PreconditionError(
                "overwrite_required",
                "Destination appeared before publication and overwrite is false.",
                {"destination": str(dst)},
            ) from exc
        except OSError as exc:
            if exc.errno in (errno.EEXIST,):
                raise PreconditionError(
                    "overwrite_required",
                    "Destination appeared before publication and overwrite is false.",
                    {"destination": str(dst)},
                ) from exc
            raise PreconditionError(
                "publish_no_clobber_unavailable",
                "Filesystem does not support atomic no-clobber link publication: " + str(exc),
                {"destination": str(dst)},
            ) from exc
        src.unlink(missing_ok=True)
        return {"destination": str(dst), "sha256": src_digest, "bytes": dst.stat().st_size,
                "backup": None, "method": "atomic_hardlink"}
    # overwrite=True
    if dst.exists():
        current_sha = _sha256(dst)
        if expected_existing_sha256 is not None and current_sha != expected_existing_sha256:
            raise PreconditionError(
                "destination_modified_externally",
                "Destination file changed externally after preflight approval; publication aborted.",
                {"destination": str(dst), "expected_sha256": expected_existing_sha256, "actual_sha256": current_sha},
            )
        if backup_dir is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / (dst.name + "." + uuid.uuid4().hex[:8] + ".bak")
            shutil.copy2(dst, backup_path)
    os.replace(src, dst)
    return {"destination": str(dst), "sha256": src_digest, "bytes": dst.stat().st_size,
            "backup": str(backup_path) if backup_path else None, "method": "atomic_replace"}


def publish_artifact_set(artifact_set: ArtifactSet, *, write_completion_manifest=False,
                         rollback_on_failure=True) -> PublishReceipt:
    published = []
    backups = []
    errors = []
    backup_dir = artifact_set.stage_dir / ".backups"
    try:
        for item in artifact_set.items:
            if not item.stage_path.is_file():
                continue
            info = atomic_publish_file(
                item.stage_path,
                item.destination_path,
                overwrite=artifact_set.overwrite,
                expected_existing_sha256=item.prior_sha256 if item.prior_exists else None,
                backup_dir=backup_dir,
            )
            record = {"key": item.key, "relative_path": item.relative_path,
                      "prior_exists": item.prior_exists, "prior_sha256": item.prior_sha256, **info}
            published.append(record)
            if info["backup"]:
                backups.append({"destination": info["destination"], "backup": info["backup"], "prior_sha256": item.prior_sha256})
        completion_manifest = None
        if write_completion_manifest:
            manifest_dst = artifact_set.output_root / f".substance-publish-{artifact_set.job_id[:8]}.json"
            tmp = manifest_dst.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "job_id": artifact_set.job_id,
                "published": published,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, manifest_dst)
            completion_manifest = str(manifest_dst)
        shutil.rmtree(artifact_set.stage_dir, ignore_errors=True)
        return PublishReceipt(
            job_id=artifact_set.job_id,
            output_root=str(artifact_set.output_root),
            stage_dir=str(artifact_set.stage_dir),
            status="published",
            published=published,
            staged=[],
            retained=[],
            backups=backups,
            errors=[],
            completion_manifest=completion_manifest,
        )
    except Exception as exc:
        errors.append({"code": getattr(exc, "code", type(exc).__name__), "message": str(exc),
                       "data": getattr(exc, "data", None)})
        retained = []
        if rollback_on_failure:
            for rec in reversed(published):
                dst = Path(rec["destination"])
                try:
                    # Only revert files whose current content still matches what WE published.
                    if dst.is_file() and _sha256(dst) == rec["sha256"]:
                        if rec["backup"] and Path(rec["backup"]).is_file():
                            os.replace(rec["backup"], dst)
                        elif not rec["prior_exists"]:
                            dst.unlink(missing_ok=True)
                        else:
                            retained.append(rec)
                    else:
                        retained.append({**rec, "rollback_skipped": "modified_externally_or_missing"})
                except OSError as rb_exc:
                    retained.append({**rec, "rollback_error": str(rb_exc)})
        else:
            retained = list(published)
        remaining_staged = [
            {"key": i.key, "relative_path": i.relative_path, "stage_path": str(i.stage_path)}
            for i in artifact_set.items if i.stage_path.is_file()
        ]
        return PublishReceipt(
            job_id=artifact_set.job_id,
            output_root=str(artifact_set.output_root),
            stage_dir=str(artifact_set.stage_dir),
            status="partial_failure" if retained else "failed",
            published=[] if rollback_on_failure else published,
            staged=remaining_staged,
            retained=retained,
            backups=backups,
            errors=errors,
        )


def reconcile_publication(receipt: PublishReceipt) -> PublicationState:
    verified, missing, modified = [], [], []
    for item in receipt.published:
        dst = Path(item["destination"])
        if not dst.is_file():
            missing.append(item["destination"])
        elif _sha256(dst) != item["sha256"]:
            modified.append(item["destination"])
        else:
            verified.append(item["destination"])
    return PublicationState(
        job_id=receipt.job_id,
        complete=not missing and not modified and len(verified) == len(receipt.published),
        verified_files=verified,
        missing_files=missing,
        modified_externally=modified,
    )
