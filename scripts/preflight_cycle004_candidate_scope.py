#!/usr/bin/env python3
"""Read-only machine gate for the Cycle004 isolated candidate scope."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import socket
import sys
from typing import Any


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def audit(manifest: dict[str, Any], *, execute: bool) -> dict[str, Any]:
    errors: list[str] = []
    checks: list[str] = []

    if manifest.get("schema_version") != "CYCLE004-CANDIDATE-SCOPE-v0.2":
        errors.append("unsupported schema_version")
    if manifest.get("candidate_go_id") != "cycle004-shared-physical-capabilities":
        errors.append("candidate_go_id mismatch")
    if manifest.get("allowed_evidence_tier") != "T1_SYNTHETIC_DISPOSABLE_ONLY":
        errors.append("only T1 synthetic disposable fixtures are allowed")

    lab_root = Path(str(manifest.get("lab_root") or "")).expanduser()
    database = Path(str(manifest.get("candidate_database") or "")).expanduser()
    if not lab_root.is_absolute() or not database.is_absolute():
        errors.append("lab_root and candidate_database must be absolute")
    else:
        try:
            database.resolve(strict=False).relative_to(lab_root.resolve(strict=False))
            checks.append("candidate database is contained by lab root")
        except ValueError:
            errors.append("candidate database escapes lab root")

    forbidden = manifest.get("forbidden")
    if not isinstance(forbidden, dict):
        errors.append("forbidden boundary is missing")
        forbidden = {}
    shared_db = Path(str(forbidden.get("shared_dev_database") or "")).expanduser()
    if database.resolve(strict=False) == shared_db.resolve(strict=False):
        errors.append("candidate database equals shared DEV database")
    for flag in ("real_user_data", "external_model", "remote_sync", "formal_business_write"):
        if forbidden.get(flag) is not True:
            errors.append(f"forbidden.{flag} must remain true")

    ports = manifest.get("ports")
    required_ports = {"frontend", "backend", "inspector", "cdp"}
    if not isinstance(ports, dict) or set(ports) != required_ports:
        errors.append("ports must contain exactly frontend/backend/inspector/cdp")
    else:
        values = list(ports.values())
        if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
            errors.append("ports must be integers")
        elif len(set(values)) != len(required_ports):
            errors.append("ports must be unique")
        else:
            for label, port in ports.items():
                if not _port_is_free(port):
                    errors.append(f"intended {label} port {port} is already listening")
            checks.append("intended ports checked")

    fixtures = manifest.get("fixtures")
    required_fixture_ids = {
        "sandbox_id",
        "organization_id",
        "client_id",
        "project_id",
        "event_line_id",
        "actor_id",
        "document_family_id",
    }
    if not isinstance(fixtures, dict) or set(fixtures) != required_fixture_ids:
        errors.append("fixture stable-id set is incomplete or has unknown fields")
    elif any(not isinstance(value, str) or not value.strip() for value in fixtures.values()):
        errors.append("fixture stable IDs must be non-empty strings")

    fixture_manifest_ref = manifest.get("fixture_manifest")
    if not isinstance(fixture_manifest_ref, dict) or set(fixture_manifest_ref) != {"path", "sha256"}:
        errors.append("fixture_manifest reference is malformed")
    else:
        fixture_manifest_path = Path(str(fixture_manifest_ref.get("path") or ""))
        fixture_manifest_sha = fixture_manifest_ref.get("sha256")
        if not fixture_manifest_path.is_absolute() or not fixture_manifest_path.is_file():
            errors.append("fixture manifest is missing")
        elif not isinstance(fixture_manifest_sha, str) or _sha256(fixture_manifest_path) != fixture_manifest_sha:
            errors.append("fixture manifest hash drift")
        else:
            try:
                fixture_manifest = json.loads(fixture_manifest_path.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"fixture manifest is unreadable: {exc}")
            else:
                if fixture_manifest.get("evidence_tier") != "T1_SYNTHETIC_DISPOSABLE_ONLY":
                    errors.append("fixture manifest is not T1 synthetic")
                if fixture_manifest.get("contains_real_user_data") is not False:
                    errors.append("fixture manifest does not forbid real user data")
                if fixture_manifest.get("fixture_ids") != fixtures:
                    errors.append("fixture manifest stable IDs do not match candidate scope")
                fixture_files = fixture_manifest.get("files")
                if not isinstance(fixture_files, list) or not fixture_files:
                    errors.append("fixture manifest files are missing")
                else:
                    fixture_root = fixture_manifest_path.parent.resolve(strict=False)
                    for item in fixture_files:
                        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("sha256"), str):
                            errors.append("fixture file entry is malformed")
                            continue
                        fixture_path = (fixture_root / item["path"]).resolve(strict=False)
                        try:
                            fixture_path.relative_to(fixture_root)
                        except ValueError:
                            errors.append(f"fixture file escapes fixture root: {item['path']}")
                            continue
                        if not fixture_path.is_file() or _sha256(fixture_path) != item["sha256"]:
                            errors.append(f"fixture file missing or hash drift: {item['path']}")
                    checks.append("synthetic fixture manifest and file hashes checked")

    parent_files = manifest.get("parent_files")
    if not isinstance(parent_files, list) or not parent_files:
        errors.append("parent_files is missing")
    else:
        seen: set[str] = set()
        for item in parent_files:
            if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
                errors.append("parent_files item is malformed")
                continue
            path_text = item.get("path")
            expected = item.get("sha256")
            if not isinstance(path_text, str) or path_text in seen:
                errors.append("parent file path is invalid or duplicated")
                continue
            seen.add(path_text)
            path = Path(path_text)
            if not path.is_absolute() or not path.is_file():
                errors.append(f"parent file is missing: {path_text}")
                continue
            if not isinstance(expected, str) or _sha256(path) != expected:
                errors.append(f"parent file hash drift: {path_text}")
        checks.append("parent file hashes checked")

    if execute:
        if manifest.get("authorization_state") != "AUTHORIZED":
            errors.append("authorization_state is not AUTHORIZED")
        if manifest.get("schema_allowed") is not True:
            errors.append("schema_allowed is not true")
        if manifest.get("task_domain_rule_go") is not True:
            errors.append("Task Domain D1-D7 Rule GO is missing")
        if not isinstance(manifest.get("dccr_frozen_runtime_version"), str):
            errors.append("frozen DCCR runtime version is missing")
        approval = manifest.get("approval")
        approval_hash = approval.get("evidence_sha256") if isinstance(approval, dict) else None
        if not isinstance(approval_hash, str) or len(approval_hash) != 64:
            errors.append("approval evidence hash is missing")
        if lab_root.exists() and any(lab_root.iterdir()):
            errors.append("lab root is not empty for first execution")

    return {
        "candidate_go_id": manifest.get("candidate_go_id"),
        "mode": "execute" if execute else "audit",
        "decision": "GO" if not errors and execute else "NO-GO",
        "checks": checks,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"decision": "NO-GO", "errors": [f"manifest unreadable: {exc}"]}, ensure_ascii=False))
        return 2
    result = audit(manifest, execute=args.execute)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if not result["errors"] else 2


if __name__ == "__main__":
    sys.exit(main())
