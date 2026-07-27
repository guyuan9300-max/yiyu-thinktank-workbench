from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "evidence/tools/run_document_trash_restore_browser_e2e.mjs"


def _run(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ.get("PATH", "")}
    env.update(extra_env)
    return subprocess.run(
        ["node", str(SCRIPT)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )


def _manifest(tmp_path: Path, **updates: object) -> Path:
    value: dict[str, object] = {
        "authorization_state": "NOT_AUTHORIZED",
        "approval": {"live_preflight_passed": False},
        "nonce": "test-nonce",
        "allowed_evidence_tier": "T1_SYNTHETIC_DISPOSABLE_ONLY",
        "lab_root": str(tmp_path),
        "ports": {"frontend": 4184, "backend": 47841, "cdp": 9234},
        "fixtures": {"client_id": "client_cycle004_t1"},
        "forbidden": {"shared_dev_urls": ["http://127.0.0.1:4174", "http://127.0.0.1:47831"]},
    }
    value.update(updates)
    path = tmp_path / "scope.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _base_env(tmp_path: Path, manifest: Path) -> dict[str, str]:
    return {
        "YIYU_E2E_SCOPE_MANIFEST": str(manifest),
        "YIYU_E2E_NONCE": "test-nonce",
        "YIYU_FRONTEND_BASE": "http://127.0.0.1:4184",
        "YIYU_BACKEND_BASE": "http://127.0.0.1:47841",
        "YIYU_CDP_BASE": "http://127.0.0.1:9234",
        "YIYU_E2E_CLIENT_ID": "client_cycle004_t1",
        "YIYU_E2E_DOCUMENT_ID": "doc_cycle004_t1",
        "YIYU_E2E_FILE_NAME": "项目简报.md",
        "YIYU_E2E_OUTPUT_DIR": str(tmp_path / "evidence"),
    }


def test_missing_manifest_has_no_shared_dev_default() -> None:
    result = _run({})
    assert result.returncode != 0
    assert "YIYU_E2E_SCOPE_MANIFEST is required" in result.stderr


def test_unauthorized_scope_stops_before_browser_or_backend(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path)
    result = _run(_base_env(tmp_path, manifest))
    assert result.returncode != 0
    assert "Candidate scope is not AUTHORIZED" in result.stderr
    assert not (tmp_path / "evidence").exists()


def test_shared_dev_runtime_is_rejected_even_with_authorized_manifest(tmp_path: Path) -> None:
    manifest = _manifest(
        tmp_path,
        authorization_state="AUTHORIZED",
        approval={"live_preflight_passed": True},
        ports={"frontend": 4174, "backend": 47831, "cdp": 9231},
        forbidden={
            "shared_dev_urls": [
                "http://127.0.0.1:4174",
                "http://127.0.0.1:47831",
                "http://127.0.0.1:9231",
            ]
        },
    )
    env = _base_env(tmp_path, manifest)
    env.update(
        {
            "YIYU_FRONTEND_BASE": "http://127.0.0.1:4174",
            "YIYU_BACKEND_BASE": "http://127.0.0.1:47831",
            "YIYU_CDP_BASE": "http://127.0.0.1:9231",
        }
    )
    result = _run(env)
    assert result.returncode != 0
    assert "Refusing shared DEV runtime URL" in result.stderr
    assert not (tmp_path / "evidence").exists()


def test_output_directory_must_stay_in_authorized_lab(tmp_path: Path) -> None:
    lab_root = tmp_path / "lab"
    lab_root.mkdir()
    manifest = _manifest(
        tmp_path,
        authorization_state="AUTHORIZED",
        approval={"live_preflight_passed": True},
        lab_root=str(lab_root),
    )
    env = _base_env(tmp_path, manifest)
    env["YIYU_E2E_OUTPUT_DIR"] = str(tmp_path / "outside")
    result = _run(env)
    assert result.returncode != 0
    assert "must stay inside the authorized lab root" in result.stderr
    assert not (tmp_path / "outside").exists()
