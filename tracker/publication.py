"""Recoverable publication of generated assets or skills at their stable paths."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

MARKER = ".generated-by-mmtm-apk-tracker"
METADATA = ("manifest.json", "latest.json")


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_owned(tree: Path) -> None:
    if tree.is_symlink() or getattr(tree, "is_junction", lambda: False)() or not (tree / MARKER).is_file():
        action = "拒绝清理" if tree.name == "assets" else "拒绝替换"
        raise RuntimeError(f"{action}非本工具生成的目录，缺少 {tree / MARKER}")


def _files(tree: Path) -> dict[str, Path]:
    paths = {}
    for file in tree.rglob("*"):
        if file.is_symlink() or getattr(file, "is_junction", lambda: False)():
            raise RuntimeError(f"生成目录中不允许链接: {file}")
        if file.is_file():
            paths[file.relative_to(tree).as_posix()] = file
    return paths


def validate(root: Path, kind: str, *, allow_unversioned_cache: bool = False) -> None:
    tree = root / kind
    _check_owned(tree)
    assets = kind == "assets"
    metadata = root if assets else tree
    manifest, latest = (json.loads((metadata / name).read_text(encoding="utf-8")) for name in METADATA)
    fields = ("version", "asset_count", "total_bytes", "generated_at") if assets else ("source", "languages")
    shared = ("schema_version", "game")
    if assets:
        shared += ("ref", "archive_ref", "base_url", "cache_strategy", "asset_version", "master_version",
                   "request_registry_sha256", "request_registry_status", "requested_asset_count")
    if (not isinstance(manifest, dict) or not isinstance(latest, dict)
            or any(key not in manifest or key not in latest for key in fields)
            or any((key in manifest) != (key in latest) or manifest.get(key) != latest.get(key)
                   for key in (*fields, *shared))):
        raise RuntimeError(f"{kind} 最新指针与清单不一致")
    entries = manifest.get("assets" if assets else "files")
    if not isinstance(entries, list) or not entries or len(entries) != manifest.get("asset_count" if assets else "file_count"):
        raise RuntimeError(f"{kind} 文件数量与清单不一致")
    paths = _files(tree)
    expected = {MARKER} if assets else {MARKER, *METADATA}
    size = 0
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise RuntimeError(f"{kind} 清单条目无效")
        name = entry["path"]
        rel = name.removeprefix(kind + "/")
        file = paths.get(rel)
        if (name == rel or rel in expected or not file
                or file.stat().st_size != entry.get("size") or _digest(file) != entry.get("sha256")):
            raise RuntimeError(f"发布文件校验失败: {name}")
        expected.add(rel)
        size += entry["size"]
    if paths.keys() != expected or (assets and size != manifest["total_bytes"]):
        raise RuntimeError(f"{kind} 文件集合或总大小与清单不一致")
    if not assets:
        by_path = {item["path"]: item for item in entries}
        characters = latest.get("latest_characters")
        if "skills/index.json" not in by_path or not isinstance(characters, list) or not characters:
            raise RuntimeError("缺少技能索引或最新角色")
        seen = {"skills/index.json"}
        for item in characters:
            name = item.get("path") if isinstance(item, dict) else None
            # Some historical watch caches have a path-only latest pointer.
            # Its file is still checked against the full manifest above.
            path_only = (allow_unversioned_cache and "schema_version" not in manifest
                         and isinstance(item, dict) and "sha256" not in item and "size" not in item)
            if (not isinstance(name, str) or name not in by_path or name in seen
                    or (not path_only and any(item.get(key) != by_path[name][key] for key in ("size", "sha256")))):
                raise RuntimeError("最新角色文件与技能清单不一致")
            seen.add(name)


@contextmanager
def _exclusive(root: Path, kind: str):
    # A dead writer releases this lock automatically, including on Windows.
    # TEMP can differ between workers. Keep the same lock inode beside the target
    # and outside its exported file set, even after the owner closes the handle.
    path = root.parent / f".{root.name}-{kind}-publication.lock"
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _journal(root: Path, kind: str) -> Path:
    if kind not in ("assets", "skills"):
        raise ValueError(kind)
    return root.parent / f".{root.name}-{kind}-publication"


def _write_state(folder: Path, state: dict) -> None:
    tmp = folder / "state.tmp"
    with tmp.open("w", encoding="utf-8") as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, folder / "state.json")


def _copy_atomic(src: Path, dst: Path, scratch: Path) -> None:
    if dst.is_file() and dst.stat().st_size == src.stat().st_size and _digest(src) == _digest(dst):
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    temp = scratch / "copy.tmp"
    shutil.copyfile(src, temp)
    os.replace(temp, dst)


def _overlay(source: Path, target: Path, scratch: Path) -> None:
    """Windows directory handle fallback. Original contents remain in the journal."""
    before, after = _files(target), _files(source)
    for name in sorted(after.keys() - set(METADATA)):
        _copy_atomic(after[name], target / name, scratch)
    for name in before.keys() - after.keys():
        before[name].unlink()
    for name in METADATA:
        if name in after:
            _copy_atomic(after[name], target / name, scratch)
    for folder in sorted((p for p in target.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
        try:
            folder.rmdir()
        except OSError:
            pass


def _restore(root: Path, kind: str, journal: Path, state: dict) -> None:
    tree, previous = root / kind, journal / "previous"
    if state["mode"] == "overlay":
        _check_owned(previous)
        _check_owned(tree)
        _overlay(previous, tree, journal)
    elif previous.exists() or not state["had_tree"]:
        if previous.exists():
            _check_owned(previous)
        if tree.exists():
            _check_owned(tree)
            os.replace(tree, journal / "rejected")
        if previous.exists():
            os.replace(previous, tree)
    if kind == "assets":
        for name in METADATA:
            if name in state["metadata"]:
                saved = journal / name
                if _digest(saved) != state["metadata"][name]:
                    raise RuntimeError(f"恢复副本损坏: {saved}")
                _copy_atomic(saved, root / name, journal)
            else:
                (root / name).unlink(missing_ok=True)


def _finish(journal: Path) -> None:
    # Detach first. Interrupted cleanup must never look like an uncommitted write.
    with tempfile.TemporaryDirectory(dir=journal.parent, prefix=".mmtm-finished-") as folder:
        os.replace(journal, Path(folder) / "done")


def _recover_locked(root: Path, kind: str) -> None:
    journal = _journal(root, kind)
    if not journal.exists():
        return
    state = json.loads((journal / "state.json").read_text(encoding="utf-8"))
    if journal.is_symlink() or state.get("target") != str(root) or state.get("kind") != kind or state.get("mode") not in ("swap", "overlay", "committed"):
        raise RuntimeError(f"无法确认发布记录归属，已保留: {journal}")
    if state["mode"] != "committed":
        _restore(root, kind, journal, state)
    else:
        validate(root, kind)
    _finish(journal)


def recover(root: Path, kind: str) -> None:
    root = root.resolve()
    if _journal(root, kind).exists():
        with _exclusive(root, kind):
            _recover_locked(root, kind)


def install(staging: Path, root: Path, kind: str) -> None:
    root, staging = root.resolve(), staging.resolve()
    journal = _journal(root, kind)
    root.mkdir(parents=True, exist_ok=True)
    with _exclusive(root, kind):
        _recover_locked(root, kind)
        validate(staging, kind)
        tree = root / kind
        if tree.exists():
            _check_owned(tree)
        state = dict(target=str(root), kind=kind, had_tree=tree.exists(), mode="swap", metadata={})
        with tempfile.TemporaryDirectory(dir=root.parent, prefix=".mmtm-prepare-") as folder:
            prepared = Path(folder) / "ready"
            prepared.mkdir()
            if kind == "assets":
                for name in METADATA:
                    if (root / name).exists():
                        shutil.copyfile(root / name, prepared / name)
                        state["metadata"][name] = _digest(prepared / name)
            _write_state(prepared, state)
            os.replace(prepared, journal)
        try:
            if tree.exists():
                try:
                    tree.replace(journal / "previous")
                except PermissionError:
                    if kind != "skills":
                        raise
                    _files(tree)  # Reject links before copying the old tree.
                    shutil.copytree(tree, journal / "copying")
                    os.replace(journal / "copying", journal / "previous")
                    state["mode"] = "overlay"
                    _write_state(journal, state)
            if state["mode"] == "overlay":
                _overlay(staging / kind, tree, journal)
            else:
                (staging / kind).replace(tree)
            if kind == "assets":
                for name in METADATA:
                    (staging / name).replace(root / name)
            validate(root, kind)
            _write_state(journal, {**state, "mode": "committed"})
        except Exception:
            # Recovery is idempotent and keeps the journal if rollback also fails.
            _recover_locked(root, kind)
            raise
        _finish(journal)
