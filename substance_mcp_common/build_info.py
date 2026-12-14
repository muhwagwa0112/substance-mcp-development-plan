"""Build metadata, contract hashing, and runtime pair verification (R14/R15)."""
import hashlib
import json
from pathlib import Path
import subprocess

COMMON_VERSION = "0.1.0"
PRODUCT_VERSIONS = {
    "painter": "0.1.0",
    "designer": "0.1.0",
    "sampler": "0.1.0",
}
EVIDENCE_LEVELS = (
    "source-only",
    "simulated",
    "native-observed",
    "receiver-readback",
    "visual-approved",
    "skipped",
)
PAYLOAD_EXTENSIONS = frozenset({".py", ".csv", ".qml", ".svg", ".json"})


def payload_entries(source_root, package_names):
    """Return sorted list of (relative_posix, sha256, bytes) for payload packages."""
    root = Path(source_root).resolve()
    entries = []
    for pkg in sorted(package_names):
        folder = root / pkg
        if not folder.is_dir():
            continue
        for item in sorted(folder.rglob("*")):
            if not item.is_file() or "__pycache__" in item.parts or item.suffix == ".pyc":
                continue
            if item.suffix.lower() not in PAYLOAD_EXTENSIONS:
                continue
            raw = item.read_bytes()
            rel = (Path(pkg) / item.relative_to(folder)).as_posix()
            entries.append({
                "path": rel,
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            })
    return entries


def payload_digest(entries):
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def contract_hash(descriptors):
    """Deterministic SHA256 over operation names, mutates, routes, and inputSchemas."""
    normalized = sorted(
        (
            {
                "name": item["name"],
                "mutates": bool(item.get("mutates", False)),
                "requires_project": bool(item.get("requires_project", True)),
                "busy_safe": bool(item.get("busy_safe", False)),
                "route": item.get("route"),
                "host_versions": item.get("host_versions"),
                "inputSchema": item.get("inputSchema"),
            }
            for item in descriptors
        ),
        key=lambda entry: entry["name"],
    )
    raw = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def git_source_sha(source_root):
    root = Path(source_root)
    if not (root / ".git").exists():
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if completed.returncode == 0:
            sha = completed.stdout.strip()
            if len(sha) == 40:
                return sha
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def package_build_info(product, *, source_root=None, descriptors=None):
    root = Path(source_root or Path(__file__).resolve().parent.parent).resolve()
    packages = (product + "_mcp_contract", product + "_mcp_host", "substance_mcp_common")
    entries = payload_entries(root, packages)
    info = {
        "product": product,
        "common_version": COMMON_VERSION,
        "product_version": PRODUCT_VERSIONS.get(product, "0.1.0"),
        "source_sha": git_source_sha(root),
        "payload_file_count": len(entries),
        "payload_hash": payload_digest(entries),
        "contract_hash": contract_hash(descriptors) if descriptors is not None else None,
    }
    return info


def verify_runtime_pair(external_info, host_info):
    """Compare external MCP server build info with connected host bridge build info."""
    mismatches = []
    if not isinstance(external_info, dict) or not isinstance(host_info, dict):
        return {"compatible": False, "mismatches": ["missing_build_info"]}
    for field in ("product", "common_version", "product_version"):
        if external_info.get(field) != host_info.get(field):
            mismatches.append(f"{field}: external={external_info.get(field)!r} host={host_info.get(field)!r}")
    if external_info.get("contract_hash") and host_info.get("contract_hash"):
        if external_info["contract_hash"] != host_info["contract_hash"]:
            mismatches.append("contract_hash_mismatch")
    if external_info.get("payload_hash") and host_info.get("payload_hash"):
        if external_info["payload_hash"] != host_info["payload_hash"]:
            mismatches.append("payload_hash_mismatch")
    return {"compatible": not mismatches, "mismatches": mismatches,
            "external": external_info, "host": host_info}


def evidence_record(level, target, *, reason=None, details=None):
    if level not in EVIDENCE_LEVELS:
        raise ValueError("Unsupported evidence level: " + str(level))
    record = {"level": level, "target": target}
    if reason is not None:
        record["reason"] = reason
    if details is not None:
        record["details"] = details
    return record
