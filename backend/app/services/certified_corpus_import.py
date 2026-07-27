"""Fail-closed binding between an isolated-lab import and its frozen corpus.

The certified path is intentionally separate from ordinary imports.  It opens
the manifest and source files without following symlinks, stages only manifest
entries, and leaves a scope-bound receipt that the worker must re-prove.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence, TypeVar


MANIFEST_SCHEMA = "yiyu-certified-frontend-corpus/v1"
RECEIPT_SCHEMA = "yiyu-certified-import-receipt/v2"
LOCAL_UNASSIGNED_ORGANIZATION = "local-unassigned"
# Keep the legacy certified-folder experiment independent from the signed T1
# runtime laboratory.  Reusing YIYU_LAB_MODE makes the stricter T1 supervisor
# guard intercept certified-folder requests before this contract can validate
# its own manifest, scope, and immutable worker receipt.
CERTIFIED_CORPUS_LAB_MODE_ENV = "YIYU_CERTIFIED_CORPUS_LAB_MODE"
ALLOWED_EXTENSIONS = {"docx", "xlsx"}
IGNORED_NAMES = {".DS_Store"}
_HASH_CHARS = frozenset("0123456789abcdef")
_NOFOLLOW = int(getattr(os, "O_NOFOLLOW_ANY", 0) or getattr(os, "O_NOFOLLOW", 0))
# macOS rejects O_CREAT combined with O_NOFOLLOW_ANY even when the destination
# does not exist. O_EXCL already rejects an existing final-path symlink; retain
# O_NOFOLLOW (when available) for the final component without breaking create.
_NOFOLLOW_CREATE = int(getattr(os, "O_NOFOLLOW", 0))
_DIRECTORY = int(getattr(os, "O_DIRECTORY", 0))
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_T = TypeVar("_T")


class CertifiedCorpusError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CertifiedCorpusFile:
    relative_path: str
    extension: str
    byte_size: int
    sha256: str


@dataclass(frozen=True)
class CertifiedStagedFile:
    relative_path: str
    source_path: str
    staged_path: str
    extension: str
    byte_size: int
    sha256: str


@dataclass(frozen=True)
class CertifiedCorpusReceipt:
    manifest_path: str
    manifest_sha256: str
    corpus_sha256: str
    source_root: str
    file_count: int
    total_bytes: int
    verified_at: str
    files: tuple[CertifiedCorpusFile, ...]
    expected_client_id: str
    expected_sandbox_id: str
    expected_organization_id: str

    def expected_sha256(self, path: Path) -> str | None:
        try:
            relative = path.relative_to(Path(self.source_root)).as_posix()
        except ValueError:
            return None
        return {item.relative_path: item.sha256 for item in self.files}.get(relative)

    def source_path(self, item: CertifiedCorpusFile) -> Path:
        return Path(self.source_root).joinpath(*PurePosixPath(item.relative_path).parts)


def _fail(code: str, message: str) -> None:
    raise CertifiedCorpusError(code, message)


def _safe_component(value: str, *, label: str) -> str:
    if not _SAFE_COMPONENT.fullmatch(value) or value in {".", ".."}:
        _fail("certified_unsafe_scope_component", f"认证{label}不是安全的单层标识")
    return value


def certified_staging_root(data_dir: Path, client_id: str, import_id: str) -> Path:
    client = _safe_component(client_id, label="客户标识")
    import_key = _safe_component(import_id, label="导入标识")
    return (Path(data_dir).absolute() / "clients" / client / "_imports" / import_key / "certified")


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HASH_CHARS


def _canonical_digest(files: Sequence[Mapping[str, object]]) -> str:
    payload = "".join(
        f"{item['relative_path']}\0{item['byte_size']}\0{item['sha256']}\n"
        for item in files
    ).encode("utf-8")
    return _sha256_bytes(payload)


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _assert_no_symlink_ancestors(path: Path, *, code: str) -> Path:
    absolute = path.expanduser().absolute()
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        try:
            info = os.lstat(current)
        except OSError as exc:
            _fail(code, f"路径不存在或无法读取：{exc}")
        if stat.S_ISLNK(info.st_mode):
            _fail(code, f"路径包含符号链接：{current}")
    return absolute


def _read_fd(fd: int, *, code: str) -> tuple[bytes, os.stat_result]:
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        _fail(code, "认证对象不是普通文件")
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        chunks.append(chunk)
    after = os.fstat(fd)
    if _stat_identity(before) != _stat_identity(after):
        _fail(code, "认证文件在读取过程中发生变化")
    return b"".join(chunks), after


def _secure_read_path(path: Path, *, code: str) -> bytes:
    absolute = _assert_no_symlink_ancestors(path, code=code)
    flags = os.O_RDONLY | _NOFOLLOW
    try:
        fd = os.open(absolute, flags)
    except OSError as exc:
        _fail(code, f"认证文件无法安全打开：{exc}")
    try:
        payload, _ = _read_fd(fd, code=code)
        return payload
    finally:
        os.close(fd)


def _open_root(path: Path, *, code: str) -> tuple[Path, int]:
    absolute = _assert_no_symlink_ancestors(path, code=code)
    flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0)) | _NOFOLLOW
    try:
        fd = os.open(absolute, flags)
    except OSError as exc:
        _fail(code, f"认证资料目录无法安全打开：{exc}")
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        _fail(code, "认证资料根路径不是目录")
    return absolute, fd


def _secure_read_relative(root_fd: int, relative: str, *, code: str) -> tuple[bytes, os.stat_result]:
    parts = PurePosixPath(relative).parts
    directory_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0)) | _NOFOLLOW
            next_fd = os.open(part, flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        file_fd = os.open(parts[-1], os.O_RDONLY | _NOFOLLOW, dir_fd=directory_fd)
        try:
            return _read_fd(file_fd, code=code)
        finally:
            os.close(file_fd)
    except CertifiedCorpusError:
        raise
    except OSError as exc:
        _fail(code, f"认证资料无法安全打开：{relative}：{exc}")
    finally:
        os.close(directory_fd)


def _load_manifest(path: Path, expected_digest: str) -> tuple[dict[str, object], str, str]:
    raw = _secure_read_path(path, code="manifest_symlink_or_unreadable")
    actual_digest = _sha256_bytes(raw)
    if actual_digest != expected_digest:
        _fail("manifest_digest_mismatch", "认证清单本身已经变化")
    try:
        manifest = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _fail("manifest_invalid_json", f"认证清单格式无效：{exc}")
    if not isinstance(manifest, dict):
        _fail("manifest_invalid_shape", "认证清单必须是一个对象")
    return manifest, actual_digest, os.fspath(path.expanduser().absolute())


def _normalize_manifest_files(raw_files: object) -> list[CertifiedCorpusFile]:
    if not isinstance(raw_files, list) or not raw_files:
        _fail("manifest_files", "认证清单没有有效文件")
    required = {"relative_path", "extension", "byte_size", "sha256"}
    files: list[CertifiedCorpusFile] = []
    seen: set[str] = set()
    for raw in raw_files:
        if not isinstance(raw, dict) or set(raw) != required:
            _fail("manifest_file_shape", "认证清单的文件记录不完整")
        relative = raw.get("relative_path")
        extension = raw.get("extension")
        byte_size = raw.get("byte_size")
        sha256 = raw.get("sha256")
        if not isinstance(relative, str) or not relative or "\\" in relative:
            _fail("manifest_relative_path", "认证清单包含不安全的相对路径")
        posix = PurePosixPath(relative)
        if posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts):
            _fail("manifest_relative_path", "认证清单包含不安全的相对路径")
        if posix.name in IGNORED_NAMES or posix.name.startswith("~$"):
            _fail("manifest_ignored_file", "认证清单不得把系统临时文件列为正式资料")
        if not isinstance(extension, str) or extension not in ALLOWED_EXTENSIONS:
            _fail("manifest_extension", "认证清单包含未允许的文件类型")
        if posix.suffix.lower().removeprefix(".") != extension:
            _fail("manifest_extension", "认证清单文件后缀与类型不一致")
        if type(byte_size) is not int or byte_size < 0:  # bool and numeric strings are invalid
            _fail("manifest_file_shape", "认证清单文件大小必须是非负整数")
        if not _valid_sha256(sha256):
            _fail("manifest_file_shape", "认证清单文件指纹格式无效")
        folded = relative.casefold()
        if folded in seen:
            _fail("manifest_duplicate", "认证清单包含重复路径")
        seen.add(folded)
        files.append(CertifiedCorpusFile(relative, extension, byte_size, sha256))
    return sorted(files, key=lambda item: item.relative_path)


def _scan_tree_fd(
    directory_fd: int,
    *,
    prefix: PurePosixPath,
    corpus: bool,
) -> list[dict[str, object]]:
    """Read one immutable directory-inode tree without following links.

    Listing and opening children through the same held directory descriptor
    prevents an attacker from swapping an ancestor path between discovery and
    hashing.  A replaced name cannot redirect this walk to another tree.
    """

    try:
        names = sorted(os.listdir(directory_fd), key=str.casefold)
    except OSError as exc:
        _fail(
            "corpus_scan_failed" if corpus else "certified_staging_set_mismatch",
            f"认证资料目录无法读取：{exc}",
        )
    rows: list[dict[str, object]] = []
    for name in names:
        relative = (prefix / name).as_posix()
        try:
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except OSError as exc:
            _fail(
                "corpus_read_race" if corpus else "certified_staged_file_changed",
                f"认证资料在扫描时发生变化：{relative}：{exc}",
            )
        if stat.S_ISLNK(info.st_mode):
            _fail(
                "corpus_symlink" if corpus else "certified_staged_file_changed",
                f"认证资料禁止符号链接：{relative}",
            )
        if stat.S_ISDIR(info.st_mode):
            try:
                child_fd = os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=directory_fd)
            except OSError as exc:
                _fail(
                    "corpus_read_race" if corpus else "certified_staged_file_changed",
                    f"认证目录在扫描时发生变化：{relative}：{exc}",
                )
            try:
                rows.extend(_scan_tree_fd(child_fd, prefix=prefix / name, corpus=corpus))
            finally:
                os.close(child_fd)
            continue
        if not stat.S_ISREG(info.st_mode):
            _fail(
                "corpus_symlink" if corpus else "certified_staging_set_mismatch",
                f"认证资料出现非法对象：{relative}",
            )
        if corpus and (name in IGNORED_NAMES or name.startswith("~$")):
            continue
        extension = Path(name).suffix.lower().removeprefix(".")
        if corpus and extension not in ALLOWED_EXTENSIONS:
            _fail("corpus_extension", f"认证资料出现未允许的文件类型：{relative}")
        try:
            file_fd = os.open(name, os.O_RDONLY | _NOFOLLOW, dir_fd=directory_fd)
        except OSError as exc:
            _fail(
                "corpus_read_race" if corpus else "certified_staged_file_changed",
                f"认证文件在扫描时发生变化：{relative}：{exc}",
            )
        try:
            payload, final_info = _read_fd(
                file_fd,
                code="corpus_read_race" if corpus else "certified_staged_file_changed",
            )
        finally:
            os.close(file_fd)
        rows.append(
            {
                "relative_path": relative,
                "extension": extension,
                "byte_size": final_info.st_size,
                "sha256": _sha256_bytes(payload),
            }
        )
    return rows


def _enumerate_actual_files(_root: Path, root_fd: int) -> list[dict[str, object]]:
    files = _scan_tree_fd(root_fd, prefix=PurePosixPath(), corpus=True)
    folded = [str(item["relative_path"]).casefold() for item in files]
    if len(folded) != len(set(folded)):
        _fail("corpus_casefold_duplicate", "认证资料出现大小写重名路径")
    return sorted(files, key=lambda item: str(item["relative_path"]))


def _external_scope(env: Mapping[str, str]) -> tuple[str, str, str]:
    client_id = str(env.get("YIYU_CERTIFIED_CORPUS_CLIENT_ID", "")).strip()
    sandbox_id = str(env.get("YIYU_CERTIFIED_CORPUS_SANDBOX_ID", "")).strip()
    organization_id = str(env.get("YIYU_CERTIFIED_CORPUS_ORGANIZATION_ID", "")).strip()
    if not client_id or not sandbox_id or not organization_id:
        _fail("certified_scope_required", "认证导入必须由实验环境显式绑定客户、工作空间和组织")
    return client_id, sandbox_id, organization_id


def certified_scope_requires_authority(
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    workspace_kind: str,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return whether the externally-bound lab scope requires certification.

    This decision is intentionally independent from job JSON and database
    business rows.  Deleting those mutable clues must never turn a certified
    job into an ordinary import.
    """

    env = os.environ if environ is None else environ
    if not str(env.get("YIYU_CERTIFIED_CORPUS_MANIFEST", "")).strip():
        return False
    if str(env.get(CERTIFIED_CORPUS_LAB_MODE_ENV, "")).strip() != "1":
        _fail("certified_worker_external_binding", "认证环境已配置清单但未启用隔离模式")
    expected_client, expected_sandbox, expected_org = _external_scope(env)
    actual_org_binding = str(organization_id or "").strip() or LOCAL_UNASSIGNED_ORGANIZATION
    if (
        str(client_id or "").strip() != expected_client
        or str(sandbox_id or "").strip() != expected_sandbox
        or actual_org_binding != expected_org
    ):
        return False
    if expected_org == LOCAL_UNASSIGNED_ORGANIZATION and (
        str(workspace_kind or "").strip() != "local"
        or str(organization_id or "").strip()
    ):
        _fail("certified_worker_external_binding", "本地认证范围与当前工作空间不一致")
    return True


def validate_certified_corpus_import(
    *,
    mode: str,
    paths: Sequence[str],
    client_id: str = "",
    sandbox_id: str = "",
    organization_id: str = "",
    workspace_kind: str = "",
    environ: Mapping[str, str] | None = None,
) -> CertifiedCorpusReceipt | None:
    env = os.environ if environ is None else environ
    raw_manifest_path = str(env.get("YIYU_CERTIFIED_CORPUS_MANIFEST", "")).strip()
    if not raw_manifest_path:
        return None
    if str(env.get(CERTIFIED_CORPUS_LAB_MODE_ENV, "")).strip() != "1":
        _fail("lab_mode_required", "认证资料只能在隔离实验环境中导入")
    expected_manifest_digest = str(env.get("YIYU_CERTIFIED_CORPUS_MANIFEST_SHA256", "")).strip().lower()
    if not _valid_sha256(expected_manifest_digest):
        _fail("manifest_digest_required", "必须显式绑定认证清单的 SHA-256 指纹")
    if mode != "folder" or len(paths) != 1:
        _fail("folder_import_required", "认证资料必须由前台一次选择完整文件夹导入")

    expected_client, expected_sandbox, expected_org = _external_scope(env)
    actual_org_binding = organization_id.strip() or LOCAL_UNASSIGNED_ORGANIZATION
    if (
        client_id.strip() != expected_client
        or sandbox_id.strip() != expected_sandbox
        or actual_org_binding != expected_org
    ):
        _fail("certified_scope_mismatch", "当前客户或工作空间与实验外部绑定不一致")
    if expected_org == LOCAL_UNASSIGNED_ORGANIZATION:
        if workspace_kind != "local" or organization_id.strip():
            _fail("certified_scope_mismatch", "无组织认证仅允许明确的本地工作空间")
    elif workspace_kind != "organization" or not organization_id.strip():
        _fail("certified_scope_mismatch", "组织认证必须绑定有效组织工作空间")

    manifest, manifest_digest, manifest_path = _load_manifest(
        Path(raw_manifest_path), expected_manifest_digest
    )
    if manifest.get("schema_version") != MANIFEST_SCHEMA:
        _fail("manifest_schema", "认证清单版本不受支持")
    if manifest.get("safety") != {
        "read_only_scan": True,
        "symlinks_allowed": False,
        "allowed_extensions": ["docx", "xlsx"],
    }:
        _fail("manifest_safety", "认证清单的安全约束不完整")
    files = _normalize_manifest_files(manifest.get("files"))

    source_root_raw = Path(str(manifest.get("source_root") or ""))
    selected_root_raw = Path(paths[0])
    source_root, source_fd = _open_root(source_root_raw, code="corpus_root_symlink_or_missing")
    try:
        selected_root, selected_fd = _open_root(selected_root_raw, code="corpus_root_symlink_or_missing")
        try:
            source_identity = os.fstat(source_fd)
            selected_identity = os.fstat(selected_fd)
            if (source_identity.st_dev, source_identity.st_ino) != (
                selected_identity.st_dev,
                selected_identity.st_ino,
            ):
                _fail("corpus_root_mismatch", "前台选择的目录与认证资料目录不一致")
        finally:
            os.close(selected_fd)
        actual_files = _enumerate_actual_files(source_root, source_fd)
    finally:
        os.close(source_fd)
    expected_files = [
        {
            "relative_path": item.relative_path,
            "extension": item.extension,
            "byte_size": item.byte_size,
            "sha256": item.sha256,
        }
        for item in files
    ]
    if actual_files != expected_files:
        _fail("corpus_files_mismatch", "认证资料的文件、大小或内容已经变化")
    total_bytes = sum(item.byte_size for item in files)
    extension_counts = dict(sorted(Counter(item.extension for item in files).items()))
    corpus_digest = _canonical_digest(expected_files)
    if type(manifest.get("actual_file_count")) is not int or manifest.get("actual_file_count") != len(files):
        _fail("manifest_file_count", "认证清单的文件数量不一致")
    if type(manifest.get("expected_file_count")) is not int or manifest.get("expected_file_count") != len(files):
        _fail("manifest_expected_count", "认证清单没有锁定准确文件数量")
    if type(manifest.get("total_bytes")) is not int or manifest.get("total_bytes") != total_bytes:
        _fail("manifest_total_bytes", "认证清单的资料总大小不一致")
    if manifest.get("extension_counts") != extension_counts:
        _fail("manifest_extension_counts", "认证清单的文件类型统计不一致")
    if manifest.get("corpus_sha256") != corpus_digest:
        _fail("manifest_corpus_digest", "认证清单的资料总指纹不一致")
    return CertifiedCorpusReceipt(
        manifest_path=manifest_path,
        manifest_sha256=manifest_digest,
        corpus_sha256=corpus_digest,
        source_root=os.fspath(source_root),
        file_count=len(files),
        total_bytes=total_bytes,
        verified_at=datetime.now(timezone.utc).isoformat(),
        files=tuple(files),
        expected_client_id=expected_client,
        expected_sandbox_id=expected_sandbox,
        expected_organization_id=expected_org,
    )


def _open_child_directory(
    parent_fd: int,
    name: str,
    *,
    create: bool,
    exclusive: bool = False,
) -> int:
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            if exclusive:
                _fail("certified_staging_exists", "认证暂存目录已经存在")
        except OSError as exc:
            _fail("certified_staging_create_failed", f"认证暂存目录无法创建：{exc}")
    try:
        fd = os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        _fail("certified_staging_ancestor_unsafe", f"认证暂存目录包含不安全路径：{exc}")
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        _fail("certified_staging_ancestor_unsafe", "认证暂存路径不是目录")
    return fd


def _remove_entry_at(parent_fd: int, name: str) -> None:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    child_fd = os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=parent_fd)
    try:
        for child_name in os.listdir(child_fd):
            _remove_entry_at(child_fd, child_name)
    finally:
        os.close(child_fd)
    os.rmdir(name, dir_fd=parent_fd)


def cleanup_certified_staging(*, data_dir: Path, client_id: str, import_id: str) -> None:
    """Remove only the private import directory through trusted dirfds.

    No ancestor path is resolved after validation and no symlink is followed.
    A malicious link can at most be unlinked; its target is never traversed.
    """

    client = _safe_component(client_id, label="客户标识")
    import_key = _safe_component(import_id, label="导入标识")
    _, data_fd = _open_root(Path(data_dir), code="certified_staging_cleanup_unsafe")
    opened: list[int] = []
    try:
        current = data_fd
        for part in ("clients", client, "_imports"):
            try:
                next_fd = os.open(part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=current)
            except FileNotFoundError:
                return
            except OSError as exc:
                _fail("certified_staging_cleanup_unsafe", f"认证暂存清理路径不安全：{exc}")
            opened.append(next_fd)
            current = next_fd
        _remove_entry_at(current, import_key)
        # Only remove the now-empty private imports directory.  Client and data
        # roots predate this operation and are never recursively removed.
        try:
            os.rmdir("_imports", dir_fd=opened[-2])
        except OSError:
            pass
    finally:
        for fd in reversed(opened):
            os.close(fd)
        os.close(data_fd)


def _managed_relative_parts(*, data_dir: Path, client_id: str, path: str) -> tuple[str, ...]:
    root = Path(data_dir).absolute()
    target = Path(path).absolute()
    try:
        relative = target.relative_to(root)
    except ValueError:
        _fail("certified_cleanup_path_escape", "认证回滚文件不在数据目录内")
    parts = relative.parts
    client = _safe_component(client_id, label="客户标识")
    if len(parts) < 3 or parts[:2] != ("clients", client) or any(part in {"", ".", ".."} for part in parts):
        _fail("certified_cleanup_path_escape", "认证回滚文件不在当前客户的受管目录内")
    return parts


def _read_managed_file_if_present(
    *, data_dir: Path, client_id: str, path: str
) -> bytes | None:
    parts = _managed_relative_parts(data_dir=data_dir, client_id=client_id, path=path)
    _, data_fd = _open_root(Path(data_dir), code="certified_cleanup_root_unsafe")
    parent_fd = os.dup(data_fd)
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=parent_fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                _fail("certified_cleanup_path_unsafe", f"认证回滚文件父目录不安全：{exc}")
            os.close(parent_fd)
            parent_fd = next_fd
        try:
            file_fd = os.open(parts[-1], os.O_RDONLY | _NOFOLLOW, dir_fd=parent_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            _fail("certified_cleanup_path_unsafe", f"认证回滚文件不安全：{exc}")
        try:
            payload, _ = _read_fd(file_fd, code="certified_cleanup_file_changed")
            return payload
        finally:
            os.close(file_fd)
    finally:
        os.close(parent_fd)
        os.close(data_fd)


def _quarantine_managed_file(
    *,
    data_dir: Path,
    client_id: str,
    import_id: str,
    document_id: str,
    path_kind: str,
    original_path: str,
    expected_sha256: str,
) -> tuple[str, str]:
    """Move one exact, fingerprinted managed file out of every active root.

    The destination is deterministic so a crash after rename but before the
    database receipt is safely recognized on retry.
    """

    parts = _managed_relative_parts(
        data_dir=data_dir,
        client_id=client_id,
        path=original_path,
    )
    import_key = _safe_component(import_id, label="导入标识")
    document_key = _safe_component(document_id, label="文档标识")
    kind_key = _safe_component(path_kind, label="文件类型")
    _, data_fd = _open_root(Path(data_dir), code="certified_cleanup_root_unsafe")
    source_parent_fd = os.dup(data_fd)
    destination_fds: list[int] = []
    try:
        source_missing = False
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=source_parent_fd)
            except FileNotFoundError:
                source_missing = True
                break
            except OSError as exc:
                _fail("certified_cleanup_path_unsafe", f"认证回滚文件父目录不安全：{exc}")
            os.close(source_parent_fd)
            source_parent_fd = next_fd

        destination_parent = data_fd
        for part in ("_certified_rollback_quarantine", import_key, document_key):
            next_fd = _open_child_directory(destination_parent, part, create=True)
            destination_fds.append(next_fd)
            destination_parent = next_fd
        destination_name = f"{kind_key}-{expected_sha256 or 'missing'}"
        quarantine_path = Path(data_dir).absolute().joinpath(
            "_certified_rollback_quarantine", import_key, document_key, destination_name
        )

        destination_payload: bytes | None = None
        try:
            destination_fd = os.open(
                destination_name,
                os.O_RDONLY | _NOFOLLOW,
                dir_fd=destination_parent,
            )
        except FileNotFoundError:
            destination_fd = -1
        except OSError as exc:
            _fail("certified_cleanup_quarantine_unsafe", f"认证隔离文件不安全：{exc}")
        if destination_fd >= 0:
            try:
                destination_payload, _ = _read_fd(
                    destination_fd,
                    code="certified_cleanup_quarantine_changed",
                )
            finally:
                os.close(destination_fd)
            if not expected_sha256 or _sha256_bytes(destination_payload) != expected_sha256:
                _fail("certified_cleanup_quarantine_conflict", "认证隔离文件与冻结指纹不一致")

        if source_missing:
            if destination_payload is not None:
                return "quarantined", os.fspath(quarantine_path)
            return "missing", ""
        try:
            source_fd = os.open(parts[-1], os.O_RDONLY | _NOFOLLOW, dir_fd=source_parent_fd)
        except FileNotFoundError:
            if destination_payload is not None:
                return "quarantined", os.fspath(quarantine_path)
            return "missing", ""
        except OSError as exc:
            _fail("certified_cleanup_path_unsafe", f"认证回滚文件不安全：{exc}")
        try:
            source_payload, _ = _read_fd(source_fd, code="certified_cleanup_file_changed")
        finally:
            os.close(source_fd)
        if not expected_sha256 or _sha256_bytes(source_payload) != expected_sha256:
            _fail("certified_cleanup_hash_conflict", "认证回滚文件与冻结指纹不一致")
        if destination_payload is not None:
            # Idempotent retry after a copied duplicate: remove only the exact
            # same bytes from the active managed path.
            os.unlink(parts[-1], dir_fd=source_parent_fd)
        else:
            os.rename(
                parts[-1],
                destination_name,
                src_dir_fd=source_parent_fd,
                dst_dir_fd=destination_parent,
            )
        os.fsync(source_parent_fd)
        os.fsync(destination_parent)
        return "quarantined", os.fspath(quarantine_path)
    finally:
        for fd in reversed(destination_fds):
            os.close(fd)
        os.close(source_parent_fd)
        os.close(data_fd)


def _enumerate_staged_files(staging_root: Path) -> list[dict[str, object]]:
    _, root_fd = _open_root(staging_root, code="certified_staging_set_mismatch")
    try:
        return sorted(
            _scan_tree_fd(root_fd, prefix=PurePosixPath(), corpus=False),
            key=lambda item: str(item["relative_path"]),
        )
    finally:
        os.close(root_fd)


def stage_certified_corpus(
    receipt: CertifiedCorpusReceipt,
    *,
    data_dir: Path,
    client_id: str,
    import_id: str,
) -> tuple[CertifiedStagedFile, ...]:
    staging_root = certified_staging_root(data_dir, client_id, import_id)
    source_root, source_fd = _open_root(Path(receipt.source_root), code="corpus_root_changed")
    staged: list[CertifiedStagedFile] = []
    directory_fds: list[int] = []
    try:
        _, data_fd = _open_root(Path(data_dir), code="certified_staging_ancestor_unsafe")
        directory_fds.append(data_fd)
        clients_fd = _open_child_directory(data_fd, "clients", create=True)
        directory_fds.append(clients_fd)
        client_fd = _open_child_directory(clients_fd, _safe_component(client_id, label="客户标识"), create=True)
        directory_fds.append(client_fd)
        imports_fd = _open_child_directory(client_fd, "_imports", create=True)
        directory_fds.append(imports_fd)
        import_fd = _open_child_directory(
            imports_fd,
            _safe_component(import_id, label="导入标识"),
            create=True,
            exclusive=True,
        )
        directory_fds.append(import_fd)
        staging_fd = _open_child_directory(import_fd, "certified", create=True, exclusive=True)
        directory_fds.append(staging_fd)
        for item in receipt.files:  # Manifest order is the only staging authority.
            payload, source_info = _secure_read_relative(
                source_fd, item.relative_path, code="certified_corpus_changed_during_staging"
            )
            if source_info.st_size != item.byte_size or _sha256_bytes(payload) != item.sha256:
                _fail("certified_corpus_changed_during_staging", "认证资料在暂存时发生变化")
            parts = PurePosixPath(item.relative_path).parts
            target_parent_fd = os.dup(staging_fd)
            try:
                for part in parts[:-1]:
                    next_fd = _open_child_directory(target_parent_fd, part, create=True)
                    os.close(target_parent_fd)
                    target_parent_fd = next_fd
                target_name = parts[-1]
                partial_name = f".{target_name}.partial"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW_CREATE
                fd = os.open(partial_name, flags, 0o600, dir_fd=target_parent_fd)
                try:
                    view = memoryview(payload)
                    while view:
                        written = os.write(fd, view)
                        view = view[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.replace(
                    partial_name,
                    target_name,
                    src_dir_fd=target_parent_fd,
                    dst_dir_fd=target_parent_fd,
                )
                os.fsync(target_parent_fd)
            finally:
                os.close(target_parent_fd)
            target = staging_root.joinpath(*parts)
            staged.append(
                CertifiedStagedFile(
                    item.relative_path,
                    os.fspath(source_root.joinpath(*PurePosixPath(item.relative_path).parts)),
                    os.fspath(target),
                    item.extension,
                    item.byte_size,
                    item.sha256,
                )
            )
        verify_staged_files(receipt, staged, full=True)
        return tuple(staged)
    except BaseException:
        cleanup_certified_staging(data_dir=data_dir, client_id=client_id, import_id=import_id)
        raise
    finally:
        for fd in reversed(directory_fds):
            os.close(fd)
        os.close(source_fd)


def verify_staged_files(
    receipt: CertifiedCorpusReceipt,
    staged_files: Sequence[CertifiedStagedFile],
    *,
    full: bool,
    only_path: str = "",
) -> None:
    if len(staged_files) != receipt.file_count:
        _fail("certified_staging_set_mismatch", "认证暂存文件数量不一致")
    expected = {item.relative_path: item for item in receipt.files}
    actual = {item.relative_path: item for item in staged_files}
    if set(expected) != set(actual):
        _fail("certified_staging_set_mismatch", "认证暂存文件集合不一致")
    stage_roots: set[Path] = set()
    for item in staged_files:
        root = Path(item.staged_path).absolute()
        for _ in PurePosixPath(item.relative_path).parts:
            root = root.parent
        stage_roots.add(root)
    if len(stage_roots) != 1:
        _fail("certified_staging_set_mismatch", "认证暂存文件不属于同一个私有目录")
    stage_root = next(iter(stage_roots))
    for relative, item in actual.items():
        expected_path = stage_root.joinpath(*PurePosixPath(relative).parts)
        if Path(item.staged_path).absolute() != expected_path:
            _fail("certified_staging_set_mismatch", "认证暂存路径与冻结文件集合不一致")
    scanned: list[dict[str, object]] | None = None
    if full:
        scanned = _enumerate_staged_files(stage_root)
        expected_scan = [
            {
                "relative_path": item.relative_path,
                "extension": item.extension,
                "byte_size": item.byte_size,
                "sha256": item.sha256,
            }
            for item in sorted(receipt.files, key=lambda value: value.relative_path)
        ]
        if scanned != expected_scan:
            _fail(
                "certified_staging_set_mismatch",
                "认证暂存目录含有未授权文件、缺少文件或内容已变化",
            )
    selected = list(staged_files) if full else [item for item in staged_files if item.staged_path == only_path]
    if not selected:
        _fail("certified_staged_path_not_authorized", "任务文件不在认证暂存集合中")
    for item in ([] if full else selected):
        expected_item = expected[item.relative_path]
        payload = _secure_read_path(Path(item.staged_path), code="certified_staged_file_changed")
        if (
            item.byte_size != expected_item.byte_size
            or item.sha256 != expected_item.sha256
            or len(payload) != expected_item.byte_size
            or _sha256_bytes(payload) != expected_item.sha256
        ):
            _fail("certified_staged_file_changed", "认证暂存文件内容已经变化")
    if full:
        normalized = [
            {"relative_path": item.relative_path, "byte_size": item.byte_size, "sha256": item.sha256}
            for item in sorted(staged_files, key=lambda value: value.relative_path)
        ]
        if sum(int(item["byte_size"]) for item in normalized) != receipt.total_bytes:
            _fail("certified_staging_total_mismatch", "认证暂存资料总大小不一致")
        if _canonical_digest(normalized) != receipt.corpus_sha256:
            _fail("certified_staging_digest_mismatch", "认证暂存资料总指纹不一致")


def _receipt_digest(payload: Mapping[str, object]) -> str:
    unsigned = {key: value for key, value in payload.items() if key != "receiptSha256"}
    return _sha256_bytes(
        json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def bind_certified_corpus_receipt(
    receipt: CertifiedCorpusReceipt,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    workspace_kind: str,
    import_id: str,
    staging_root: Path,
    staged_files: Sequence[CertifiedStagedFile],
) -> dict[str, object]:
    if client_id != receipt.expected_client_id or sandbox_id != receipt.expected_sandbox_id:
        _fail("certified_scope_mismatch", "认证回执与外部客户或工作空间绑定不一致")
    organization_binding = organization_id or LOCAL_UNASSIGNED_ORGANIZATION
    if organization_binding != receipt.expected_organization_id:
        _fail("certified_scope_mismatch", "认证回执与外部组织绑定不一致")
    verify_staged_files(receipt, staged_files, full=True)
    payload: dict[str, object] = {
        "schemaVersion": RECEIPT_SCHEMA,
        "manifestPath": receipt.manifest_path,
        "manifestSha256": receipt.manifest_sha256,
        "corpusSha256": receipt.corpus_sha256,
        "sourceRoot": receipt.source_root,
        "stageRoot": os.fspath(staging_root.absolute()),
        "fileCount": receipt.file_count,
        "totalBytes": receipt.total_bytes,
        "verifiedAt": receipt.verified_at,
        "clientId": client_id,
        "sandboxId": sandbox_id,
        "organizationId": organization_id,
        "organizationBinding": organization_binding,
        "workspaceKind": workspace_kind,
        "importId": import_id,
        "files": [
            {
                "relativePath": item.relative_path,
                "sourcePath": item.source_path,
                "stagedPath": item.staged_path,
                "extension": item.extension,
                "byteSize": item.byte_size,
                "sha256": item.sha256,
            }
            for item in staged_files
        ],
    }
    payload["receiptSha256"] = _receipt_digest(payload)
    return payload


def build_certified_snapshot_tree(receipt: Mapping[str, object]) -> dict[str, object]:
    return {
        "certifiedSchemaVersion": RECEIPT_SCHEMA,
        "name": Path(str(receipt["sourceRoot"])).name,
        "path": receipt["sourceRoot"],
        "type": "directory",
        "children": [
            {"name": Path(str(item["relativePath"])).name, "path": item["sourcePath"], "type": "file"}
            for item in receipt["files"]  # type: ignore[index]
        ],
        "certifiedCorpusReceipt": dict(receipt),
    }


def run_certified_staged_extractor(
    receipt_value: Mapping[str, object],
    *,
    staged_path: str,
    extractor: Callable[[Path], _T],
) -> tuple[_T, str]:
    """Run a path-based parser against a private immutable byte copy.

    The original staged pathname is read through its held stage-root dirfd.
    Parsing never receives that attacker-switchable pathname, and the private
    copy is verified both before and after the parser returns.
    """

    receipt = _strict_bound_receipt(dict(receipt_value))
    item = next(
        (
            raw
            for raw in receipt["files"]  # type: ignore[index]
            if str(raw["stagedPath"]) == staged_path
        ),
        None,
    )
    if item is None:
        _fail("certified_staged_path_not_authorized", "待解析文件不在认证暂存集合中")
    stage_root = Path(str(receipt["stageRoot"]))
    _, stage_fd = _open_root(stage_root, code="certified_staged_file_changed")
    try:
        payload, info = _secure_read_relative(
            stage_fd,
            str(item["relativePath"]),
            code="certified_staged_file_changed",
        )
    finally:
        os.close(stage_fd)
    digest = _sha256_bytes(payload)
    if len(payload) != int(item["byteSize"]) or info.st_size != int(item["byteSize"]) or digest != item["sha256"]:
        _fail("certified_staged_file_changed", "待解析认证资料已发生变化")

    # tempfile may report macOS' compatibility alias `/var/...`; canonicalise
    # the directory we just created so the ancestor-symlink guard validates the
    # real private location (`/private/var/...`) instead of that OS alias.
    private_root = Path(os.path.realpath(tempfile.mkdtemp(prefix="yiyu-certified-parse-")))
    os.chmod(private_root, 0o700)
    private_path = private_root / f"payload.{item['extension']}"
    fd = os.open(
        private_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW_CREATE,
        0o600,
    )
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        result = extractor(private_path)
        after = _secure_read_path(private_path, code="certified_private_copy_changed")
        if len(after) != len(payload) or _sha256_bytes(after) != digest:
            _fail("certified_private_copy_changed", "认证解析副本在解析期间发生变化")
        return result, digest
    finally:
        try:
            os.unlink(private_path)
        except FileNotFoundError:
            pass
        os.rmdir(private_root)


def _fetchone(store: Any, sql: str, params: tuple[object, ...]) -> Any:
    if hasattr(store, "fetchone"):
        return store.fetchone(sql, params)
    return store.execute(sql, params).fetchone()


def ensure_certified_import_authority_schema(store: Any) -> None:
    store.execute(
        """
        CREATE TABLE IF NOT EXISTS certified_import_authority (
            import_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL DEFAULT '',
            client_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            organization_binding TEXT NOT NULL,
            workspace_kind TEXT NOT NULL,
            receipt_json TEXT NOT NULL,
            receipt_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(import_id) REFERENCES imports(id) ON DELETE CASCADE
        )
        """
    )
    store.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_certified_import_authority_job "
        "ON certified_import_authority(job_id) WHERE job_id <> ''"
    )
    # Recovery is deliberately independent from the mutable import/authority
    # rows.  It survives the business-row deletion at the end of compensation
    # and therefore remains an auditable, resumable rollback anchor.
    store.execute(
        """
        CREATE TABLE IF NOT EXISTS certified_import_recovery (
            import_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL DEFAULT '',
            client_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            organization_binding TEXT NOT NULL,
            workspace_kind TEXT NOT NULL,
            receipt_json TEXT NOT NULL,
            receipt_sha256 TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'active'
                CHECK(state IN (
                    'active', 'rollback_pending', 'database_revoked',
                    'files_quarantined', 'completed'
                )),
            rollback_reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT
        )
        """
    )
    store.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_certified_import_recovery_job "
        "ON certified_import_recovery(job_id) WHERE job_id <> ''"
    )
    store.execute(
        """
        CREATE TABLE IF NOT EXISTS certified_import_cleanup_items (
            import_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            path_kind TEXT NOT NULL,
            original_path TEXT NOT NULL,
            expected_sha256 TEXT NOT NULL,
            quarantine_path TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'pending'
                CHECK(state IN ('pending', 'missing', 'quarantined')),
            updated_at TEXT NOT NULL,
            PRIMARY KEY(import_id, document_id, path_kind)
        )
        """
    )
    require_certified_import_authority_schema(store)


def require_certified_import_authority_schema(store: Any) -> None:
    """Verify authority/recovery ledgers without mutating a live import."""

    from app.services.runtime_schema_contracts import (
        CERTIFIED_IMPORT_AUTHORITY_SCHEMA,
        require_runtime_schema_contract,
    )

    require_runtime_schema_contract(store, CERTIFIED_IMPORT_AUTHORITY_SCHEMA)


def register_certified_import_authority_in_transaction(
    connection: Any,
    *,
    receipt: Mapping[str, object],
    job_id: str,
    created_at: str,
) -> None:
    strict = _strict_bound_receipt(dict(receipt))
    require_certified_import_authority_schema(connection)
    serialized = json.dumps(strict, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    connection.execute(
        """
        INSERT INTO certified_import_authority(
            import_id, job_id, client_id, sandbox_id, organization_id,
            organization_binding, workspace_kind, receipt_json,
            receipt_sha256, created_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            strict["importId"],
            job_id,
            strict["clientId"],
            strict["sandboxId"],
            strict["organizationId"],
            strict["organizationBinding"],
            strict["workspaceKind"],
            serialized,
            strict["receiptSha256"],
            created_at,
        ),
    )
    connection.execute(
        """
        INSERT INTO certified_import_recovery(
            import_id, job_id, client_id, sandbox_id, organization_id,
            organization_binding, workspace_kind, receipt_json,
            receipt_sha256, state, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
        """,
        (
            strict["importId"],
            job_id,
            strict["clientId"],
            strict["sandboxId"],
            strict["organizationId"],
            strict["organizationBinding"],
            strict["workspaceKind"],
            serialized,
            strict["receiptSha256"],
            created_at,
            created_at,
        ),
    )


def _certified_recovery_row(store: Any, *, import_id: str, job_id: str) -> Any:
    try:
        by_import = _fetchone(
            store,
            "SELECT * FROM certified_import_recovery WHERE import_id = ?",
            (import_id,),
        )
        by_job = (
            _fetchone(
                store,
                "SELECT * FROM certified_import_recovery WHERE job_id = ?",
                (job_id,),
            )
            if job_id
            else None
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return None
        raise
    if by_import is not None and by_job is not None and str(by_import["import_id"]) != str(by_job["import_id"]):
        _fail("certified_recovery_conflict", "认证导入与任务指向不同恢复记录")
    return by_import or by_job


def _certified_authority_row(store: Any, *, import_id: str, job_id: str) -> Any:
    try:
        by_import = _fetchone(
            store,
            "SELECT * FROM certified_import_authority WHERE import_id = ?",
            (import_id,),
        )
        by_job = (
            _fetchone(
                store,
                "SELECT * FROM certified_import_authority WHERE job_id = ?",
                (job_id,),
            )
            if job_id
            else None
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return None
        raise
    if by_import is not None and by_job is not None and str(by_import["import_id"]) != str(by_job["import_id"]):
        _fail("certified_authority_conflict", "认证导入与任务指向不同权威记录")
    return by_import or by_job


def certified_import_claim_exists(
    store: Any,
    *,
    import_id: str,
    job_id: str,
    payload: Mapping[str, object],
    client_id: str = "",
    sandbox_id: str = "",
    organization_id: str = "",
    workspace_kind: str = "",
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Identify a certified intake even when one mutable receipt is damaged.

    The independent authority row is the primary marker.  The snapshot schema,
    payload receipt, and private staging pathname are secondary recovery clues
    used only to prevent a damaged certified task from falling through to the
    ordinary worker path.
    """

    try:
        if certified_scope_requires_authority(
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            workspace_kind=workspace_kind,
            environ=environ,
        ):
            return True
    except Exception:
        # A malformed external certified binding is itself a certified claim;
        # verification will emit the precise fail-closed error inside the
        # worker's compensation boundary.
        return True
    try:
        if _certified_recovery_row(store, import_id=import_id, job_id=job_id) is not None:
            return True
    except Exception:
        return True
    try:
        if _certified_authority_row(store, import_id=import_id, job_id=job_id) is not None:
            return True
    except Exception:
        return True
    if "certifiedCorpusReceipt" in payload:
        return True
    try:
        snapshot = _fetchone(
            store,
            "SELECT tree_json FROM source_tree_snapshots WHERE import_id = ?",
            (import_id,),
        )
    except Exception:
        return True
    if snapshot is not None:
        try:
            tree = json.loads(str(snapshot["tree_json"] or "{}"))
        except (json.JSONDecodeError, TypeError):
            tree = None
        if isinstance(tree, dict) and (
            tree.get("certifiedSchemaVersion") == RECEIPT_SCHEMA
            or "certifiedCorpusReceipt" in tree
        ):
            return True
    documents = payload.get("documents")
    if isinstance(documents, list):
        marker = ("_imports", str(import_id or ""), "certified")
        for item in documents:
            if not isinstance(item, dict):
                continue
            parts = Path(str(item.get("sourcePath") or "")).absolute().parts
            if any(
                parts[index : index + 3] == marker
                for index in range(max(0, len(parts) - 2))
            ):
                return True
    return False


def rollback_certified_import(
    store: Any,
    *,
    import_id: str,
    job_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
    payload: Mapping[str, object],
    data_dir: Path,
    reason: str,
) -> None:
    """Compensate and remove one failed certified intake as a whole.

    Ordinary imports are never eligible.  Exact import ownership supplies the
    deletion set; names, paths and document families are not deletion
    authority.  Already-committed sources are first revoked and any exact
    predecessor superseded by this intake is restored before the intake's
    document projections are removed.
    """

    normalized_import = str(import_id or "").strip()
    normalized_job = str(job_id or "").strip()
    normalized_client = str(client_id or "").strip()
    normalized_sandbox = str(sandbox_id or "").strip()
    normalized_org = str(organization_id or "").strip()
    if not certified_import_claim_exists(
        store,
        import_id=normalized_import,
        job_id=normalized_job,
        payload=payload,
    ):
        _fail("certified_rollback_not_authorized", "普通导入不能使用认证整单回滚")

    # The recovery anchor deliberately outlives the mutable import/job rows.
    # A caller may lose the first successful response and retry after those
    # rows have already been removed, so validate the durable anchor before
    # consulting the mutable scope rows and return the same terminal result.
    recovery_row = _certified_recovery_row(
        store,
        import_id=normalized_import,
        job_id=normalized_job,
    )
    if (
        recovery_row is None
        or str(recovery_row["import_id"] or "") != normalized_import
        or str(recovery_row["job_id"] or "") != normalized_job
        or str(recovery_row["client_id"] or "") != normalized_client
        or str(recovery_row["sandbox_id"] or "") != normalized_sandbox
        or str(recovery_row["organization_id"] or "") != normalized_org
        or str(recovery_row["organization_binding"] or "")
        != (normalized_org or LOCAL_UNASSIGNED_ORGANIZATION)
    ):
        _fail("certified_rollback_scope_mismatch", "认证整单回滚的恢复锚点范围不一致")
    if str(recovery_row["state"] or "") == "completed":
        return

    import_row = _fetchone(
        store,
        "SELECT client_id FROM imports WHERE id=?",
        (normalized_import,),
    )
    job_row = _fetchone(
        store,
        "SELECT client_id, COALESCE(sandbox_id, '') AS sandbox_id, job_type "
        "FROM knowledge_jobs WHERE id=?",
        (normalized_job,),
    )
    if (
        import_row is None
        or str(import_row["client_id"] or "") != normalized_client
        or job_row is None
        or str(job_row["client_id"] or "") != normalized_client
        or str(job_row["sandbox_id"] or "") != normalized_sandbox
        or str(job_row["job_type"] or "") != "ingest_import"
    ):
        _fail("certified_rollback_scope_mismatch", "认证整单回滚的任务范围不一致")
    rollback_at = datetime.now(timezone.utc).isoformat()

    def _begin_rollback(connection: Any) -> None:
        recovery = _certified_recovery_row(
            connection,
            import_id=normalized_import,
            job_id=normalized_job,
        )
        if (
            recovery is None
            or str(recovery["client_id"] or "") != normalized_client
            or str(recovery["sandbox_id"] or "") != normalized_sandbox
            or str(recovery["organization_id"] or "") != normalized_org
            or str(recovery["state"] or "") == "completed"
        ):
            _fail("certified_rollback_authority_changed", "认证整单恢复锚点已经变化")
        connection.execute(
            "UPDATE certified_import_recovery "
            "SET state='rollback_pending', rollback_reason=?, updated_at=? "
            "WHERE import_id=? AND state IN ('active','rollback_pending')",
            (str(reason or "unknown")[:200], rollback_at, normalized_import),
        )
        # Fencing-token invalidation covers a publisher that already leased a
        # row; SQLite's IMMEDIATE writer serialization establishes whether the
        # publish or this rollback wins first.
        connection.execute(
            """
            UPDATE document_activation_outbox
               SET state='cancelled', lease_owner='', lease_expires_at=NULL,
                   next_attempt_at=NULL, cancelled_at=?,
                   last_error='certified_batch_rollback',
                   fencing_token=fencing_token+1
             WHERE import_id=? AND state IN ('pending','retry','leased')
            """,
            (rollback_at, normalized_import),
        )

    store.run_in_transaction(_begin_rollback, mode="IMMEDIATE")

    # Non-committed activation attempts already have a strict, exact-target
    # compensator.  Complete those first; the final transaction below handles
    # prior documents that this same certified batch already committed.
    from app.services.import_activation_authority import (
        compensate_failed_import_activation,
    )

    attempts = list(
        store.fetchall(
            "SELECT document_id, state FROM import_activation_attempts "
            "WHERE import_id=? ORDER BY generation DESC, document_id DESC",
            (normalized_import,),
        )
    )
    actor_scope = {
        "actor_id": str(actor_id or "system:certified-import-rollback"),
        "organization_id": normalized_org,
        "sandbox_id": normalized_sandbox,
        "client_id": normalized_client,
    }
    for attempt in attempts:
        if str(attempt["state"] or "") not in {"preparing", "prepared"}:
            continue
        compensate_failed_import_activation(
            store,
            actor_scope=actor_scope,
            client_id=normalized_client,
            document_id=str(attempt["document_id"] or ""),
            import_id=normalized_import,
            reason=f"certified_batch_rollback:{str(reason or 'unknown')[:100]}",
        )

    def _revoke_and_freeze(connection: Any) -> None:
        recovery = _certified_recovery_row(
            connection,
            import_id=normalized_import,
            job_id=normalized_job,
        )
        snapshot = connection.execute(
            "SELECT client_id FROM source_tree_snapshots WHERE import_id=?",
            (normalized_import,),
        ).fetchone()
        current_import = connection.execute(
            "SELECT client_id FROM imports WHERE id=?",
            (normalized_import,),
        ).fetchone()
        current_job = connection.execute(
            "SELECT client_id, COALESCE(sandbox_id, '') AS sandbox_id, job_type "
            "FROM knowledge_jobs WHERE id=?",
            (normalized_job,),
        ).fetchone()
        if (
            current_import is None
            or str(current_import["client_id"] or "") != normalized_client
            or current_job is None
            or str(current_job["client_id"] or "") != normalized_client
            or str(current_job["sandbox_id"] or "") != normalized_sandbox
            or str(current_job["job_type"] or "") != "ingest_import"
            or snapshot is None
            or str(snapshot["client_id"] or "") != normalized_client
            or recovery is None
            or str(recovery["import_id"] or "") != normalized_import
            or str(recovery["job_id"] or "") != normalized_job
            or str(recovery["client_id"] or "") != normalized_client
            or str(recovery["sandbox_id"] or "") != normalized_sandbox
            or str(recovery["organization_id"] or "") != normalized_org
            or str(recovery["organization_binding"] or "")
            != (normalized_org or LOCAL_UNASSIGNED_ORGANIZATION)
            or str(recovery["state"] or "")
            not in {"rollback_pending", "database_revoked", "files_quarantined"}
        ):
            _fail("certified_rollback_authority_changed", "认证整单回滚权威已经变化")
        if str(recovery["state"] or "") in {"database_revoked", "files_quarantined"}:
            return

        owned = connection.execute(
            """
            SELECT o.document_id, o.client_id, a.state, a.source_registry_id,
                   a.predecessor_source_id, a.committed_at
              FROM import_document_ownership o
              LEFT JOIN import_activation_attempts a
                ON a.import_id=o.import_id AND a.document_id=o.document_id
             WHERE o.import_id=?
             ORDER BY COALESCE(a.committed_at, '') DESC, o.document_id DESC
            """,
            (normalized_import,),
        ).fetchall()
        if not owned or any(
            str(row["client_id"] or "") != normalized_client for row in owned
        ):
            _fail("certified_rollback_ownership_changed", "认证整单文件所有权已经变化")

        from app.services.source_lifecycle import revoke_active_source_in_transaction
        from app.services.team_sync_executor import (
            stage_source_lifecycle_sync_in_transaction,
        )

        now_text = datetime.now(timezone.utc).isoformat()
        for row in owned:
            if str(row["state"] or "") != "committed":
                continue
            source_id = str(row["source_registry_id"] or "").strip()
            source = connection.execute(
                """
                SELECT source_id, status, lifecycle_version, prev_version_id
                  FROM source_registry
                 WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=?
                """,
                (source_id, normalized_client, normalized_org, normalized_sandbox),
            ).fetchone()
            if source is None:
                _fail("certified_rollback_source_missing", "认证导入来源已经缺失")
            source_status = str(source["status"] or "")
            if source_status in {"active", "preparing"}:
                changed = revoke_active_source_in_transaction(
                    connection,
                    source_id=source_id,
                    expected_lifecycle_version=int(source["lifecycle_version"] or 0),
                    revoked_at=now_text,
                    revoked_by=str(actor_id or "system:certified-import-rollback"),
                    revoke_reason=f"certified_batch_rollback:{str(reason or 'unknown')[:100]}",
                    command_id=f"certified-import-rollback:{normalized_import}:{source_id}",
                    expected_status=source_status,
                )
                if changed != 1:
                    _fail("certified_rollback_source_conflict", "认证导入来源撤销发生并发冲突")
            elif source_status != "revoked":
                _fail("certified_rollback_source_state", "认证导入来源状态不能安全回滚")

            connection.execute(
                """
                UPDATE atomic_facts
                   SET status_before_source_revoke=status,
                       status='source_revoked',
                       source_revoked_by_command_id=?, updated_at=?
                 WHERE source_registry_id=? AND status='active'
                """,
                (f"certified-import-rollback:{normalized_import}:{source_id}", now_text, source_id),
            )
            connection.execute(
                """
                UPDATE memory_facts
                   SET lifecycle_status='inactive', valid_to=COALESCE(valid_to, ?), updated_at=?
                 WHERE scope_type='client' AND scope_id=? AND source_id=?
                   AND COALESCE(NULLIF(lifecycle_status, ''), 'active')='active'
                """,
                (now_text, now_text, normalized_client, source_id),
            )

            predecessor_id = str(
                row["predecessor_source_id"] or source["prev_version_id"] or ""
            ).strip()
            if predecessor_id:
                predecessor = connection.execute(
                    """
                    SELECT source_id, status, raw_reference
                      FROM source_registry
                     WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=?
                    """,
                    (predecessor_id, normalized_client, normalized_org, normalized_sandbox),
                ).fetchone()
                if predecessor is None or str(predecessor["status"] or "") != "superseded":
                    _fail("certified_rollback_predecessor_conflict", "认证导入前一版本不能安全恢复")
                restored = connection.execute(
                    """
                    UPDATE source_registry
                       SET status='active', lifecycle_version=lifecycle_version+1, updated_at=?
                     WHERE source_id=? AND status='superseded'
                    """,
                    (now_text, predecessor_id),
                ).rowcount
                if restored != 1:
                    _fail("certified_rollback_predecessor_conflict", "认证导入前一版本恢复发生冲突")
                stage_source_lifecycle_sync_in_transaction(
                    connection,
                    source_ids=[predecessor_id],
                )
                predecessor_projection = connection.execute(
                    """
                    SELECT vd.document_id, kd.id AS knowledge_document_id
                      FROM v2_documents vd
                      JOIN knowledge_documents kd
                        ON kd.document_id=vd.document_id AND kd.client_id=vd.client_id
                     WHERE vd.id=? AND vd.client_id=?
                    """,
                    (str(predecessor["raw_reference"] or ""), normalized_client),
                ).fetchone()
                if predecessor_projection is None:
                    _fail("certified_rollback_predecessor_projection_missing", "认证导入前一版本投影缺失")
                predecessor_document_id = str(predecessor_projection["document_id"] or "")
                predecessor_kd_id = str(predecessor_projection["knowledge_document_id"] or "")
                connection.execute(
                    "UPDATE knowledge_documents SET lifecycle_status='current', "
                    "superseded_by_id=NULL, updated_at=? WHERE id=? AND client_id=?",
                    (now_text, predecessor_kd_id, normalized_client),
                )
                connection.execute(
                    "UPDATE documents SET lifecycle_status='active', is_searchable=1 "
                    "WHERE id=? AND client_id=?",
                    (predecessor_document_id, normalized_client),
                )
                connection.execute(
                    "UPDATE v2_documents SET lifecycle_status='active', is_searchable=1, updated_at=? "
                    "WHERE document_id=? AND client_id=?",
                    (now_text, predecessor_document_id, normalized_client),
                )

        remaining_active = connection.execute(
            """
            SELECT COUNT(1)
              FROM import_activation_attempts a
              JOIN source_registry s ON s.source_id=a.source_registry_id
             WHERE a.import_id=? AND s.status IN ('active', 'preparing')
            """,
            (normalized_import,),
        ).fetchone()
        if int(remaining_active[0] or 0) != 0:
            _fail("certified_rollback_source_still_active", "认证整单仍有可读取来源，拒绝删除账本")

        # Freeze every path that a workspace publisher could have created.
        # The outbox payload is registered in the same activation transaction
        # as document ownership, so filenames are never rediscovered by scan.
        for row in owned:
            document_id = str(row["document_id"] or "")
            outbox = connection.execute(
                """
                SELECT payload_json
                  FROM document_activation_outbox
                 WHERE import_id=? AND document_id=?
                 ORDER BY CASE branch WHEN 'workspace_files_publish' THEN 0 ELSE 1 END,
                          branch_order
                 LIMIT 1
                """,
                (normalized_import, document_id),
            ).fetchone()
            if outbox is None:
                if str(row["state"] or ""):
                    _fail(
                        "certified_cleanup_receipt_missing",
                        "认证资料已经进入发布流程，但缺少正式文件回执，拒绝删除账本",
                    )
                continue
            try:
                frozen_paths = json.loads(str(outbox["payload_json"] or "{}"))
            except (json.JSONDecodeError, TypeError):
                _fail("certified_cleanup_payload_tampered", "认证发布路径回执无法解析")
            if not isinstance(frozen_paths, dict):
                _fail("certified_cleanup_payload_tampered", "认证发布路径回执格式错误")
            raw_hash = str(frozen_paths.get("rawFileHash") or "")
            path_specs = (
                ("raw", str(frozen_paths.get("finalManagedPath") or ""), raw_hash),
                ("compat", str(frozen_paths.get("compatCardPath") or ""), ""),
                ("markdown", str(frozen_paths.get("markdownPath") or ""), ""),
            )
            for path_kind, original_path, declared_hash in path_specs:
                if not original_path:
                    _fail("certified_cleanup_payload_tampered", "认证发布路径回执缺少正式路径")
                payload_bytes = _read_managed_file_if_present(
                    data_dir=Path(data_dir),
                    client_id=normalized_client,
                    path=original_path,
                )
                actual_hash = _sha256_bytes(payload_bytes) if payload_bytes is not None else ""
                if path_kind == "raw" and payload_bytes is not None and (
                    not _valid_sha256(declared_hash) or actual_hash != declared_hash
                ):
                    _fail("certified_cleanup_hash_conflict", "认证正式原文件与发布指纹不一致")
                expected_hash = declared_hash if path_kind == "raw" else actual_hash
                connection.execute(
                    """
                    INSERT INTO certified_import_cleanup_items(
                        import_id, document_id, path_kind, original_path,
                        expected_sha256, state, updated_at
                    ) VALUES(?, ?, ?, ?, ?, 'pending', ?)
                    ON CONFLICT(import_id, document_id, path_kind) DO UPDATE SET
                        original_path=excluded.original_path,
                        expected_sha256=excluded.expected_sha256,
                        updated_at=excluded.updated_at
                    """,
                    (
                        normalized_import,
                        document_id,
                        path_kind,
                        original_path,
                        expected_hash,
                        now_text,
                    ),
                )
        connection.execute(
            "UPDATE certified_import_recovery SET state='database_revoked', updated_at=? "
            "WHERE import_id=? AND state='rollback_pending'",
            (now_text, normalized_import),
        )

    store.run_in_transaction(_revoke_and_freeze, mode="IMMEDIATE")

    # Staging is no longer executable after the queue fence above.  Cleanup is
    # fd-relative and safe to repeat after any process crash.
    cleanup_certified_staging(
        data_dir=Path(data_dir),
        client_id=normalized_client,
        import_id=normalized_import,
    )

    recovery_state = _certified_recovery_row(
        store,
        import_id=normalized_import,
        job_id=normalized_job,
    )
    if recovery_state is None:
        _fail("certified_recovery_missing", "认证回滚恢复锚点丢失")
    if str(recovery_state["state"] or "") == "database_revoked":
        cleanup_rows = list(
            store.fetchall(
                "SELECT document_id, path_kind, original_path, expected_sha256, state "
                "FROM certified_import_cleanup_items WHERE import_id=? "
                "ORDER BY document_id, path_kind",
                (normalized_import,),
            )
        )
        cleanup_results: list[tuple[str, str, str, str]] = []
        for item in cleanup_rows:
            if str(item["state"] or "") in {"missing", "quarantined"}:
                continue
            item_state, quarantine_path = _quarantine_managed_file(
                data_dir=Path(data_dir),
                client_id=normalized_client,
                import_id=normalized_import,
                document_id=str(item["document_id"] or ""),
                path_kind=str(item["path_kind"] or ""),
                original_path=str(item["original_path"] or ""),
                expected_sha256=str(item["expected_sha256"] or ""),
            )
            cleanup_results.append(
                (
                    item_state,
                    quarantine_path,
                    str(item["document_id"] or ""),
                    str(item["path_kind"] or ""),
                )
            )

        def _record_file_cleanup(connection: Any) -> None:
            timestamp = datetime.now(timezone.utc).isoformat()
            for item_state, quarantine_path, document_id, path_kind in cleanup_results:
                connection.execute(
                    "UPDATE certified_import_cleanup_items "
                    "SET state=?, quarantine_path=?, updated_at=? "
                    "WHERE import_id=? AND document_id=? AND path_kind=? AND state='pending'",
                    (
                        item_state,
                        quarantine_path,
                        timestamp,
                        normalized_import,
                        document_id,
                        path_kind,
                    ),
                )
            pending = connection.execute(
                "SELECT COUNT(1) FROM certified_import_cleanup_items "
                "WHERE import_id=? AND state='pending'",
                (normalized_import,),
            ).fetchone()
            if int(pending[0] or 0) != 0:
                _fail("certified_cleanup_incomplete", "认证正式文件尚未全部隔离")
            connection.execute(
                "UPDATE certified_import_recovery SET state='files_quarantined', updated_at=? "
                "WHERE import_id=? AND state='database_revoked'",
                (timestamp, normalized_import),
            )

        store.run_in_transaction(_record_file_cleanup, mode="IMMEDIATE")

    def _finish_rollback(connection: Any) -> None:
        recovery = _certified_recovery_row(
            connection,
            import_id=normalized_import,
            job_id=normalized_job,
        )
        if (
            recovery is None
            or str(recovery["client_id"] or "") != normalized_client
            or str(recovery["sandbox_id"] or "") != normalized_sandbox
            or str(recovery["organization_id"] or "") != normalized_org
            or str(recovery["state"] or "") != "files_quarantined"
        ):
            _fail("certified_cleanup_incomplete", "认证正式文件隔离回执不完整")
        owned = connection.execute(
            "SELECT document_id, client_id FROM import_document_ownership WHERE import_id=?",
            (normalized_import,),
        ).fetchall()
        if not owned or any(str(row["client_id"] or "") != normalized_client for row in owned):
            _fail("certified_rollback_ownership_changed", "认证整单文件所有权已经变化")
        document_ids = tuple(str(row["document_id"] or "") for row in owned)
        placeholders = ",".join("?" for _ in document_ids)
        connection.execute(
            "DELETE FROM document_activation_outbox WHERE import_id=?",
            (normalized_import,),
        )
        connection.execute(
            "DELETE FROM import_activation_attempts WHERE import_id=?",
            (normalized_import,),
        )
        connection.execute(
            f"DELETE FROM documents WHERE client_id=? AND id IN ({placeholders})",
            (normalized_client, *document_ids),
        )
        connection.execute(
            "DELETE FROM knowledge_jobs WHERE id=? AND client_id=? "
            "AND COALESCE(sandbox_id, '')=?",
            (normalized_job, normalized_client, normalized_sandbox),
        )
        deleted_import = connection.execute(
            "DELETE FROM imports WHERE id=? AND client_id=?",
            (normalized_import, normalized_client),
        ).rowcount
        if deleted_import != 1:
            _fail("certified_rollback_delete_conflict", "认证导入账本未能完整删除")
        completed_at = datetime.now(timezone.utc).isoformat()
        connection.execute(
            "UPDATE certified_import_recovery "
            "SET state='completed', updated_at=?, completed_at=? WHERE import_id=?",
            (completed_at, completed_at, normalized_import),
        )

    store.run_in_transaction(_finish_rollback, mode="IMMEDIATE")


def _strict_bound_receipt(value: object) -> dict[str, object]:
    required = {
        "schemaVersion", "manifestPath", "manifestSha256", "corpusSha256", "sourceRoot",
        "stageRoot", "fileCount", "totalBytes", "verifiedAt", "clientId", "sandboxId",
        "organizationId", "organizationBinding", "workspaceKind", "importId", "files",
        "receiptSha256",
    }
    if not isinstance(value, dict) or set(value) != required:
        _fail("certified_receipt_shape", "认证任务回执缺失或字段不完整")
    if value.get("schemaVersion") != RECEIPT_SCHEMA or value.get("receiptSha256") != _receipt_digest(value):
        _fail("certified_receipt_tampered", "认证任务回执已被修改")
    if type(value.get("fileCount")) is not int or type(value.get("totalBytes")) is not int:
        _fail("certified_receipt_shape", "认证任务回执数量字段类型错误")
    files = value.get("files")
    file_keys = {"relativePath", "sourcePath", "stagedPath", "extension", "byteSize", "sha256"}
    if not isinstance(files, list) or len(files) != value["fileCount"]:
        _fail("certified_receipt_shape", "认证任务回执文件集合不完整")
    string_fields = {
        "manifestPath", "manifestSha256", "corpusSha256", "sourceRoot", "stageRoot",
        "verifiedAt", "clientId", "sandboxId", "organizationId", "organizationBinding",
        "workspaceKind", "importId", "receiptSha256",
    }
    if any(not isinstance(value.get(field), str) for field in string_fields):
        _fail("certified_receipt_shape", "认证任务回执文本字段类型错误")
    if not _valid_sha256(value.get("manifestSha256")) or not _valid_sha256(value.get("corpusSha256")):
        _fail("certified_receipt_shape", "认证任务回执指纹格式错误")
    source_root = Path(str(value["sourceRoot"])).absolute()
    stage_root = Path(str(value["stageRoot"])).absolute()
    normalized: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in files:
        if (
            not isinstance(item, dict)
            or set(item) != file_keys
            or type(item.get("byteSize")) is not int
            or not _valid_sha256(item.get("sha256"))
        ):
            _fail("certified_receipt_shape", "认证任务回执文件记录格式错误")
        relative = item.get("relativePath")
        extension = item.get("extension")
        if not isinstance(relative, str) or not relative or "\\" in relative:
            _fail("certified_receipt_shape", "认证任务回执包含不安全相对路径")
        posix = PurePosixPath(relative)
        if posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts):
            _fail("certified_receipt_shape", "认证任务回执包含不安全相对路径")
        if relative.casefold() in seen:
            _fail("certified_receipt_shape", "认证任务回执包含重复路径")
        seen.add(relative.casefold())
        if (
            not isinstance(extension, str)
            or extension not in ALLOWED_EXTENSIONS
            or posix.suffix.lower().removeprefix(".") != extension
            or int(item["byteSize"]) < 0
        ):
            _fail("certified_receipt_shape", "认证任务回执文件类型或大小错误")
        if Path(str(item.get("sourcePath"))).absolute() != source_root.joinpath(*posix.parts):
            _fail("certified_receipt_shape", "认证任务来源路径与冻结根目录不一致")
        if Path(str(item.get("stagedPath"))).absolute() != stage_root.joinpath(*posix.parts):
            _fail("certified_receipt_shape", "认证任务暂存路径与冻结根目录不一致")
        normalized.append(
            {
                "relative_path": relative,
                "byte_size": int(item["byteSize"]),
                "sha256": str(item["sha256"]),
            }
        )
    normalized.sort(key=lambda item: str(item["relative_path"]))
    if sum(int(item["byte_size"]) for item in normalized) != value["totalBytes"]:
        _fail("certified_receipt_shape", "认证任务回执总大小不一致")
    if _canonical_digest(normalized) != value["corpusSha256"]:
        _fail("certified_receipt_shape", "认证任务回执总指纹不一致")
    return value


def verify_certified_worker_authority(
    store: Any,
    *,
    job_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    workspace_kind: str,
    import_id: str,
    payload: Mapping[str, object],
    data_dir: Path,
    current_staged_path: str = "",
    environ: Mapping[str, str] | None = None,
    prepared_source_hash: str = "",
) -> dict[str, object] | None:
    externally_required = certified_scope_requires_authority(
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        workspace_kind=workspace_kind,
        environ=environ,
    )
    recovery = _certified_recovery_row(store, import_id=import_id, job_id=job_id)
    authority = _certified_authority_row(store, import_id=import_id, job_id=job_id)
    snapshot = _fetchone(
        store,
        "SELECT client_id, tree_json FROM source_tree_snapshots WHERE import_id = ?",
        (import_id,),
    )
    snapshot_tree: object = {}
    if snapshot is not None:
        try:
            snapshot_tree = json.loads(str(snapshot["tree_json"] or "{}"))
        except json.JSONDecodeError:
            _fail("certified_snapshot_tampered", "认证目录回执无法解析")
    snapshot_receipt = snapshot_tree.get("certifiedCorpusReceipt") if isinstance(snapshot_tree, dict) else None
    payload_receipt = payload.get("certifiedCorpusReceipt")
    expected_stage_root = certified_staging_root(Path(data_dir), client_id, import_id)
    raw_documents = payload.get("documents")
    document_claim = False
    if isinstance(raw_documents, list):
        for item in raw_documents:
            if not isinstance(item, dict):
                continue
            source_parts = Path(str(item.get("sourcePath") or "")).absolute().parts
            if any(
                source_parts[index : index + 3] == ("_imports", import_id, "certified")
                for index in range(max(0, len(source_parts) - 2))
            ):
                document_claim = True
                break
    snapshot_claim = (
        isinstance(snapshot_tree, dict)
        and snapshot_tree.get("certifiedSchemaVersion") == RECEIPT_SCHEMA
    )
    if (
        not externally_required
        and recovery is None
        and authority is None
        and snapshot_receipt is None
        and payload_receipt is None
        and not snapshot_claim
        and not document_claim
    ):
        return None
    if snapshot_receipt is None or payload_receipt is None:
        _fail("certified_receipt_missing", "认证任务回执与目录回执没有同时存在")
    receipt = _strict_bound_receipt(payload_receipt)
    if snapshot_receipt != receipt:
        _fail("certified_snapshot_mismatch", "认证任务回执与目录回执不一致")
    if authority is None:
        _fail("certified_authority_missing", "认证任务缺少不可降级的数据库权威记录")
    if recovery is None:
        _fail("certified_recovery_missing", "认证任务缺少独立恢复锚点")
    try:
        authority_receipt = _strict_bound_receipt(json.loads(str(authority["receipt_json"])))
    except (json.JSONDecodeError, TypeError):
        _fail("certified_authority_tampered", "认证数据库权威回执无法解析")
    if (
        authority_receipt != receipt
        or str(authority["receipt_sha256"] or "") != str(receipt["receiptSha256"])
        or str(authority["import_id"] or "") != import_id
        or str(authority["job_id"] or "") != job_id
        or str(authority["client_id"] or "") != client_id
        or str(authority["sandbox_id"] or "") != sandbox_id
        or str(authority["organization_id"] or "") != organization_id
        or str(authority["organization_binding"] or "")
        != (organization_id or LOCAL_UNASSIGNED_ORGANIZATION)
        or str(authority["workspace_kind"] or "") != workspace_kind
    ):
        _fail("certified_authority_tampered", "认证数据库权威与当前任务不一致")
    try:
        recovery_receipt = _strict_bound_receipt(json.loads(str(recovery["receipt_json"])))
    except (json.JSONDecodeError, TypeError):
        _fail("certified_recovery_tampered", "认证恢复锚点无法解析")
    if (
        recovery_receipt != receipt
        or str(recovery["receipt_sha256"] or "") != str(receipt["receiptSha256"])
        or str(recovery["import_id"] or "") != import_id
        or str(recovery["job_id"] or "") != job_id
        or str(recovery["client_id"] or "") != client_id
        or str(recovery["sandbox_id"] or "") != sandbox_id
        or str(recovery["organization_id"] or "") != organization_id
        or str(recovery["organization_binding"] or "")
        != (organization_id or LOCAL_UNASSIGNED_ORGANIZATION)
        or str(recovery["workspace_kind"] or "") != workspace_kind
        or str(recovery["state"] or "") != "active"
    ):
        _fail("certified_recovery_tampered", "认证恢复锚点与当前任务不一致")

    # The request cannot manufacture its own authority.  Re-prove the immutable
    # laboratory bindings inherited by the worker before trusting database JSON.
    env = os.environ if environ is None else environ
    if str(env.get(CERTIFIED_CORPUS_LAB_MODE_ENV, "")).strip() != "1":
        _fail("certified_worker_external_binding", "认证任务已离开隔离实验环境")
    external_client, external_sandbox, external_org = _external_scope(env)
    external_manifest = Path(str(env.get("YIYU_CERTIFIED_CORPUS_MANIFEST", "")).strip()).absolute()
    external_digest = str(env.get("YIYU_CERTIFIED_CORPUS_MANIFEST_SHA256", "")).strip().lower()
    if (
        external_client != receipt["clientId"]
        or external_sandbox != receipt["sandboxId"]
        or external_org != receipt["organizationBinding"]
        or external_manifest != Path(str(receipt["manifestPath"])).absolute()
        or external_digest != receipt["manifestSha256"]
    ):
        _fail("certified_worker_external_binding", "认证任务与实验环境的外部冻结条件不一致")
    manifest, _, _ = _load_manifest(external_manifest, external_digest)
    manifest_files = _normalize_manifest_files(manifest.get("files"))
    receipt_manifest_files = [
        CertifiedCorpusFile(
            str(item["relativePath"]),
            str(item["extension"]),
            int(item["byteSize"]),
            str(item["sha256"]),
        )
        for item in receipt["files"]  # type: ignore[index]
    ]
    if (
        Path(str(manifest.get("source_root") or "")).absolute()
        != Path(str(receipt["sourceRoot"])).absolute()
        or manifest_files != receipt_manifest_files
        or manifest.get("corpus_sha256") != receipt["corpusSha256"]
    ):
        _fail("certified_worker_external_binding", "认证清单与任务冻结文件集合不一致")
    expected_scope = (
        str(receipt["clientId"]), str(receipt["sandboxId"]), str(receipt["organizationId"]),
        str(receipt["workspaceKind"]), str(receipt["importId"]),
    )
    if expected_scope != (client_id, sandbox_id, organization_id, workspace_kind, import_id):
        _fail("certified_worker_scope_mismatch", "认证任务执行空间与冻结回执不一致")
    organization_binding = organization_id or LOCAL_UNASSIGNED_ORGANIZATION
    if receipt["organizationBinding"] != organization_binding:
        _fail("certified_worker_scope_mismatch", "认证任务组织语义不一致")
    job_row = _fetchone(
        store,
        "SELECT client_id, sandbox_id, payload_json FROM knowledge_jobs WHERE id = ?",
        (job_id,),
    )
    import_row = _fetchone(store, "SELECT client_id FROM imports WHERE id = ?", (import_id,))
    client_row = _fetchone(store, "SELECT sandbox_id FROM clients WHERE id = ?", (client_id,))
    sandbox_row = _fetchone(
        store,
        "SELECT kind, organization_id, status FROM sandboxes WHERE id = ?",
        (sandbox_id,),
    )
    if not all((job_row, import_row, client_row, sandbox_row, snapshot)):
        _fail("certified_worker_authority_missing", "认证任务缺少数据库权威记录")
    try:
        stored_payload = json.loads(str(job_row["payload_json"] or "{}"))
    except json.JSONDecodeError:
        _fail("certified_job_payload_tampered", "认证任务内容无法解析")
    if not isinstance(stored_payload, dict) or stored_payload != dict(payload):
        _fail("certified_job_payload_tampered", "认证任务数据库内容与执行内容不一致")
    if (
        str(job_row["client_id"] or "") != client_id
        or str(job_row["sandbox_id"] or "") != sandbox_id
        or str(import_row["client_id"] or "") != client_id
        or str(snapshot["client_id"] or "") != client_id
        or str(client_row["sandbox_id"] or "") != sandbox_id
        or str(sandbox_row["kind"] or "") != workspace_kind
        or str(sandbox_row["organization_id"] or "") != organization_id
        or str(sandbox_row["status"] or "") != "active"
    ):
        _fail("certified_worker_scope_mismatch", "认证任务数据库归属已经变化")
    if Path(str(receipt["stageRoot"])).absolute() != expected_stage_root:
        _fail("certified_stage_root_mismatch", "认证暂存目录不属于当前任务")
    receipt_files = tuple(
        CertifiedStagedFile(
            str(item["relativePath"]), str(item["sourcePath"]), str(item["stagedPath"]),
            str(item["extension"]), int(item["byteSize"]), str(item["sha256"]),
        )
        for item in receipt["files"]  # type: ignore[index]
    )
    corpus = CertifiedCorpusReceipt(
        str(receipt["manifestPath"]), str(receipt["manifestSha256"]), str(receipt["corpusSha256"]),
        str(receipt["sourceRoot"]), int(receipt["fileCount"]), int(receipt["totalBytes"]),
        str(receipt["verifiedAt"]),
        tuple(
            CertifiedCorpusFile(item.relative_path, item.extension, item.byte_size, item.sha256)
            for item in receipt_files
        ), client_id, sandbox_id, str(receipt["organizationBinding"]),
    )

    if not isinstance(raw_documents, list) or not raw_documents:
        _fail("certified_job_documents_mismatch", "认证任务没有绑定待处理资料")
    authorized_by_stage = {item.staged_path: item for item in receipt_files}
    seen_document_ids: set[str] = set()
    seen_stage_paths: set[str] = set()
    for document in raw_documents:
        if not isinstance(document, dict):
            _fail("certified_job_documents_mismatch", "认证任务资料记录格式错误")
        document_id = str(document.get("documentId") or "").strip()
        staged_path = str(document.get("sourcePath") or "")
        original_path = str(document.get("originalSourcePath") or "")
        authorized = authorized_by_stage.get(staged_path)
        if (
            not document_id
            or document_id in seen_document_ids
            or staged_path in seen_stage_paths
            or authorized is None
            or original_path != authorized.source_path
            or str(document.get("kind") or "") != authorized.extension
        ):
            _fail("certified_job_documents_mismatch", "认证任务资料超出冻结文件集合")
        document_row = _fetchone(
            store,
            "SELECT client_id, path, original_source_path FROM documents WHERE id = ?",
            (document_id,),
        )
        if (
            document_row is None
            or str(document_row["client_id"] or "") != client_id
            or str(document_row["path"] or "") != staged_path
            or str(document_row["original_source_path"] or "") != original_path
        ):
            _fail("certified_job_documents_mismatch", "认证任务资料与数据库主记录不一致")
        seen_document_ids.add(document_id)
        seen_stage_paths.add(staged_path)
    verify_staged_files(
        corpus,
        receipt_files,
        full=not bool(current_staged_path),
        only_path=current_staged_path,
    )
    if prepared_source_hash:
        authorized = next(
            (item for item in receipt_files if item.staged_path == current_staged_path),
            None,
        )
        if authorized is None or prepared_source_hash != authorized.sha256:
            _fail("certified_prepared_hash_mismatch", "待提交内容并非认证资料的冻结字节")
    return receipt
