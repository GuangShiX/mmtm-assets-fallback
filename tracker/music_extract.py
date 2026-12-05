"""Download and completely extract the official music-bundle plan."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import UnityPy

from asset_cdn import OfficialAssetInfo, download_file, get_official_asset_info
from extract import (
    ManifestWriter,
    export_audio,
    export_raw_object,
    object_asset_path,
    object_name,
    sha256_file,
)


BUNDLE_PATTERN = re.compile(r"^[0-9a-f]{32}\.bundle$", re.IGNORECASE)


@dataclass(frozen=True)
class MusicBundlePlan:
    inventory_path: Path
    app_version: str
    asset_version: str
    plan_sha256: str
    bundle_names: tuple[str, ...]
    recording_keys: tuple[str, ...]
    primary_keys: tuple[str, ...]
    primary_keys_by_bundle: dict[str, tuple[str, ...]]


def _load_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"无法读取 JSON: {path}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"JSON 根节点不是对象: {path}")
    return value


def _canonical_audio_key(value: str) -> str:
    normalized = value.replace("\\", "/").strip().lstrip("./")
    for prefix in (
        "Assets/AddressableConvertAssets/",
        "Assets/AddressableLocalAssets/",
    ):
        if normalized.lower().startswith(prefix.lower()):
            normalized = normalized[len(prefix) :]
            break
    suffix = PurePosixPath(normalized).suffix
    if suffix.lower() in {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".wav"}:
        normalized = normalized[: -len(suffix)]
    return normalized.strip("/")


def load_music_bundle_plan(path: Path) -> MusicBundlePlan:
    path = path.resolve()
    inventory = _load_json_object(path)
    authority = inventory.get("authority") or {}
    asset_version = str(authority.get("officialAssetVersion") or "")
    app_version = str(authority.get("officialAppVersion") or "")
    if not asset_version or not app_version:
        raise RuntimeError("inventory 缺少官方 appVersion/assetVersion")

    plan_data = inventory.get("downloadPlan") or {}
    bundle_names = tuple(sorted(set(plan_data.get("bundleNames") or [])))
    recording_keys = tuple(sorted(set(plan_data.get("recordingKeys") or [])))
    if not bundle_names or not recording_keys:
        raise RuntimeError("inventory 的 M1 downloadPlan 为空")
    invalid = [name for name in bundle_names if not BUNDLE_PATTERN.fullmatch(name)]
    if invalid:
        raise RuntimeError(f"downloadPlan 包含非法 Bundle 名称: {invalid[0]}")

    expected_by_bundle: dict[str, set[str]] = defaultdict(set)
    primary_keys: set[str] = set()
    planned_recordings = set(recording_keys)
    found_recordings: set[str] = set()
    for recording in inventory.get("recordings") or []:
        if not isinstance(recording, dict):
            continue
        recording_key = str(recording.get("recordingKey") or "")
        if recording_key not in planned_recordings:
            continue
        for entry in recording.get("catalogEntries") or []:
            if not isinstance(entry, dict) or entry.get("source") != "official-addressables":
                continue
            primary_key = _canonical_audio_key(str(entry.get("primaryKey") or ""))
            if not primary_key:
                continue
            found_recordings.add(recording_key)
            primary_keys.add(primary_key)
            for bundle_name in entry.get("bundleNames") or []:
                if bundle_name in bundle_names:
                    expected_by_bundle[bundle_name].add(primary_key)

    missing_recordings = sorted(planned_recordings - found_recordings)
    if missing_recordings:
        raise RuntimeError(
            f"downloadPlan 录音缺少官方 catalog 映射: {missing_recordings[0]}"
        )
    missing_bundles = sorted(set(bundle_names) - set(expected_by_bundle))
    if missing_bundles:
        raise RuntimeError(f"downloadPlan Bundle 缺少资源映射: {missing_bundles[0]}")

    canonical_plan = {
        "appVersion": app_version,
        "assetVersion": asset_version,
        "bundleNames": bundle_names,
        "recordingKeys": recording_keys,
        "primaryKeys": sorted(primary_keys),
    }
    digest = hashlib.sha256(
        json.dumps(canonical_plan, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return MusicBundlePlan(
        inventory_path=path,
        app_version=app_version,
        asset_version=asset_version,
        plan_sha256=digest,
        bundle_names=bundle_names,
        recording_keys=recording_keys,
        primary_keys=tuple(sorted(primary_keys)),
        primary_keys_by_bundle={
            name: tuple(sorted(keys)) for name, keys in sorted(expected_by_bundle.items())
        },
    )


def _assert_current_official_source(plan: MusicBundlePlan) -> OfficialAssetInfo:
    info = get_official_asset_info(plan.app_version)
    if info.app_version != plan.app_version or info.asset_version != plan.asset_version:
        raise RuntimeError(
            "官方资源版本已变化，请先重新生成 music inventory: "
            f"inventory={plan.app_version}/{plan.asset_version}, "
            f"official={info.app_version}/{info.asset_version}"
        )
    return info


def _looks_like_unity_bundle(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size <= 16:
        return False
    try:
        with path.open("rb") as stream:
            return stream.read(7) in {b"UnityFS", b"UnityRaw", b"UnityWeb"}
    except OSError:
        return False


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def download_music_bundles(
    plan: MusicBundlePlan,
    info: OfficialAssetInfo,
    bundle_dir: Path,
    *,
    workers: int = 4,
    force: bool = False,
) -> dict[str, Any]:
    bundle_dir = bundle_dir.resolve()
    bundle_dir.mkdir(parents=True, exist_ok=True)
    reused: set[str] = set()
    pending: list[str] = []
    for name in plan.bundle_names:
        target = bundle_dir / name
        if not force and _looks_like_unity_bundle(target):
            reused.add(name)
        else:
            pending.append(name)

    def download_one(name: str) -> Path:
        target = bundle_dir / name
        download_file(info.asset_url(f"Android/{name}"), target)
        if not _looks_like_unity_bundle(target):
            raise RuntimeError(f"下载结果不是 Unity Bundle: {name}")
        return target

    errors: list[str] = []
    if pending:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            futures = {executor.submit(download_one, name): name for name in pending}
            completed = 0
            for future in as_completed(futures):
                name = futures[future]
                completed += 1
                try:
                    future.result()
                    print(f"  下载 Bundle: {completed}/{len(pending)} {name}", flush=True)
                except Exception as exc:
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")
                    print(
                        f"  下载失败: {completed}/{len(pending)} {name}: {exc}",
                        flush=True,
                    )
    if errors:
        raise RuntimeError(f"{len(errors)} 个音乐 Bundle 下载失败；首个错误: {errors[0]}")

    files = []
    total_bytes = 0
    for index, name in enumerate(plan.bundle_names, 1):
        path = bundle_dir / name
        if not _looks_like_unity_bundle(path):
            raise RuntimeError(f"音乐 Bundle 缺失或无效: {path}")
        size = path.stat().st_size
        total_bytes += size
        files.append(
            {
                "name": name,
                "bytes": size,
                "sha256": sha256_file(path),
                "reused": name in reused,
            }
        )
        if index % 100 == 0:
            print(f"  校验 Bundle SHA-256: {index}/{len(plan.bundle_names)}", flush=True)

    manifest = {
        "schemaVersion": 1,
        "generatedAtUtc": datetime.now(timezone.utc).isoformat(),
        "appVersion": plan.app_version,
        "assetVersion": plan.asset_version,
        "planSha256": plan.plan_sha256,
        "bundleCount": len(files),
        "bundleBytes": total_bytes,
        "downloadedThisRun": len(pending),
        "reusedThisRun": len(reused),
        "files": files,
    }
    _write_json_atomic(bundle_dir / "bundle-downloads.json", manifest)
    return manifest


def _resolved_audio_from_manifest(
    connection: sqlite3.Connection, bundle_name: str
) -> tuple[set[str], set[str]]:
    resolved: set[str] = set()
    decoded: set[str] = set()
    for container, decoded_files in connection.execute(
        "SELECT container, decoded_files FROM resources "
        "WHERE bundle = ? AND type = 'AudioClip'",
        (bundle_name,),
    ):
        key = _canonical_audio_key(str(container or ""))
        if key:
            resolved.add(key)
            if json.loads(decoded_files or "[]"):
                decoded.add(key)
    return resolved, decoded


def extract_music_bundles(
    plan: MusicBundlePlan,
    bundle_dir: Path,
    output_dir: Path,
    download_manifest: dict[str, Any],
) -> dict[str, Any]:
    bundle_dir = bundle_dir.resolve()
    output_dir = output_dir.resolve()
    report_path = output_dir / "extraction_report.json"
    manifest_path = output_dir / "manifest.sqlite3"
    if report_path.is_file() and manifest_path.is_file():
        existing = _load_json_object(report_path)
        if (
            existing.get("status") == "complete"
            and existing.get("plan_sha256") == plan.plan_sha256
        ):
            print(f"  音乐 Bundle 已完整提取，复用 {output_dir}")
            return existing

    output_dir.mkdir(parents=True, exist_ok=True)
    raw_objects_dir = output_dir / "objects_raw"
    assets_dir = output_dir / "assets"
    raw_objects_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    resume = manifest_path.with_suffix(manifest_path.suffix + ".tmp").is_file()
    manifest = ManifestWriter(manifest_path, resume=resume)
    bundle_failures: list[dict[str, str]] = []
    resolved_primary_keys: set[str] = set()
    decoded_primary_keys: set[str] = set()
    completed = False
    try:
        for index, name in enumerate(plan.bundle_names, 1):
            bundle_path = bundle_dir / name
            try:
                environment = UnityPy.load(str(bundle_path))
                objects = list(environment.objects)
            except Exception as exc:
                bundle_failures.append(
                    {"bundle": name, "error": f"{type(exc).__name__}: {exc}"}
                )
                continue

            existing_count = manifest.source_count(name) if resume else 0
            if existing_count == len(objects) and existing_count > 0:
                resolved, decoded = _resolved_audio_from_manifest(
                    manifest.connection, name
                )
                resolved_primary_keys.update(resolved)
                decoded_primary_keys.update(decoded)
                if index % 50 == 0:
                    print(
                        f"  恢复音乐提取: {index}/{len(plan.bundle_names)}",
                        flush=True,
                    )
                continue
            if existing_count:
                manifest.delete_source(name)

            container_map: dict[int, str] = {}
            if hasattr(environment, "container"):
                for container_path, obj_info in environment.container.items():
                    if hasattr(obj_info, "path_id"):
                        container_map[obj_info.path_id] = container_path

            for obj in objects:
                type_name = obj.type.name
                container = container_map.get(obj.path_id, "")
                record: dict[str, Any] = {
                    "container": container,
                    "type": type_name,
                    "path_id": obj.path_id,
                    "bundle": name,
                    "decoded_files": [],
                    "errors": [],
                }
                try:
                    raw_info = export_raw_object(obj, raw_objects_dir, name)
                    record["raw_file"] = f"objects_raw/{raw_info['file']}"
                    record["hash"] = raw_info["hash"]
                    record["size"] = raw_info["size"]
                except Exception as exc:
                    record["errors"].append(
                        {"stage": "raw", "error": f"{type(exc).__name__}: {exc}"}
                    )

                name_value = object_name(obj)
                if type_name == "AudioClip":
                    primary_key = _canonical_audio_key(container)
                    if primary_key:
                        resolved_primary_keys.add(primary_key)
                    try:
                        data = obj.read()
                        name_value = object_name(obj, data)
                        relative = object_asset_path(
                            container, name, type_name, name_value, obj.path_id
                        )
                        decoded = export_audio(obj, data, assets_dir, relative)
                        record["decoded_files"] = [
                            f"assets/{item['file']}" for item in decoded
                        ]
                        if primary_key and decoded:
                            decoded_primary_keys.add(primary_key)
                    except Exception as exc:
                        record["errors"].append(
                            {
                                "stage": "specialized",
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                        )

                logical_key = object_asset_path(
                    container, name, type_name, name_value, obj.path_id
                )
                record["file"] = (
                    record["decoded_files"][0]
                    if record["decoded_files"]
                    else record.get("raw_file", "")
                )
                manifest.add(logical_key, record)

            if index % 25 == 0:
                print(
                    f"  提取音乐 Bundle: {index}/{len(plan.bundle_names)}, "
                    f"清单对象 {manifest.total}",
                    flush=True,
                )

        stats = manifest.stats()
        manifest_rows = manifest.close()
        completed = True
    finally:
        if not completed:
            manifest.connection.commit()
            manifest.connection.close()

    expected = set(plan.primary_keys)
    missing_primary_keys = sorted(expected - decoded_primary_keys)
    unexpected_primary_keys = sorted(resolved_primary_keys - expected)
    raw_complete = (
        not bundle_failures
        and manifest_rows == stats["total"]
        and stats["raw"] == stats["total"]
    )
    status = "complete" if raw_complete and not missing_primary_keys else "partial"
    report = {
        "schema_version": 1,
        "version": plan.asset_version,
        "app_version": plan.app_version,
        "asset_version": plan.asset_version,
        "status": status,
        "extraction_scope": "official-music-bundles",
        "plan_sha256": plan.plan_sha256,
        "source_file": "bundle-downloads.json",
        "source_sha256": hashlib.sha256(
            json.dumps(download_manifest, ensure_ascii=False, sort_keys=True).encode(
                "utf-8"
            )
        ).hexdigest(),
        "bundle_bytes": int(download_manifest.get("bundleBytes", 0)),
        "expected_bundles": len(plan.bundle_names),
        "bundles": len(plan.bundle_names) - len(bundle_failures),
        "unity_sources": len(plan.bundle_names) - len(bundle_failures),
        "bundle_failures": bundle_failures,
        "objects_total": stats["total"],
        "objects_raw_exported": stats["raw"],
        "manifest_rows": manifest_rows,
        "raw_object_coverage": (
            stats["raw"] / stats["total"] if stats["total"] else 0.0
        ),
        "specialized_files_exported": stats["decoded"],
        "type_counts": stats["type_counts"],
        "fallback_counts": stats["fallback_counts"],
        "errors": stats["errors"],
        "expected_music_recordings": len(plan.recording_keys),
        "expected_primary_keys": len(expected),
        "resolved_primary_keys": len(resolved_primary_keys),
        "decoded_primary_keys": len(decoded_primary_keys),
        "missing_primary_keys": missing_primary_keys,
        "unexpected_primary_keys": unexpected_primary_keys,
    }
    _write_json_atomic(report_path, report)
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="下载并完整提取 music inventory 的官方 M1 Bundle 计划。"
    )
    parser.add_argument(
        "--inventory", type=Path, default=Path("reports/music-inventory-latest.json")
    )
    parser.add_argument(
        "--bundle-cache", type=Path, default=Path("reports/music-bundles")
    )
    parser.add_argument(
        "--output-root", type=Path, default=Path("reports/music-extracted")
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--force-download", action="store_true")
    parser.add_argument("--download-only", action="store_true")
    parser.add_argument("--extract-only", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.download_only and args.extract_only:
            raise ValueError("--download-only 与 --extract-only 不能同时使用")
        if args.workers <= 0:
            raise ValueError("--workers 必须大于 0")
        plan = load_music_bundle_plan(args.inventory)
        info = _assert_current_official_source(plan)
        bundle_dir = args.bundle_cache.resolve() / plan.asset_version
        output_dir = args.output_root.resolve() / plan.asset_version

        if args.extract_only:
            manifest_path = bundle_dir / "bundle-downloads.json"
            download_manifest = _load_json_object(manifest_path)
            if download_manifest.get("planSha256") != plan.plan_sha256:
                raise RuntimeError("Bundle 下载清单与当前 inventory 计划不一致")
        else:
            download_manifest = download_music_bundles(
                plan,
                info,
                bundle_dir,
                workers=args.workers,
                force=args.force_download,
            )
        if args.download_only:
            print(
                f"音乐 Bundle 下载完成: {download_manifest['bundleCount']} 个, "
                f"{download_manifest['bundleBytes']} bytes"
            )
            return 0

        report = extract_music_bundles(plan, bundle_dir, output_dir, download_manifest)
        print(
            f"音乐 Bundle 提取完成: status={report['status']}, "
            f"bundles={report['bundles']}/{report['expected_bundles']}, "
            f"audio={report['decoded_primary_keys']}/{report['expected_primary_keys']}, "
            f"output={output_dir}"
        )
        return 0 if report["status"] == "complete" else 1
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"音乐 Bundle 提取失败: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
