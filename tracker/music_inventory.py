"""Build a verifiable, local-only inventory of MementoMori music resources."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import wave
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from asset_cdn import (
    OfficialAssetInfo,
    download_catalog,
    download_file,
    get_official_asset_info,
    list_catalog_resources,
    load_catalog,
)
from master import (
    LANGUAGE_BOOKS,
    _book_path,
    _catalog_map,
    _unpack,
    _validate_book,
)


SCHEMA_VERSION = 1
DEFAULT_LANGUAGES = ("ja-JP", "en-US", "zh-CN")
MUSIC_MASTER_BOOKS = ("MusicMB", "CharacterMB", "CharacterProfileMB")
AUDIO_EXTENSIONS = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".wav"}
LANGUAGE_CODES = {"JP": "ja-JP", "US": "en-US"}

CHARACTER_SONG_PATTERN = re.compile(
    r"^CHR_(?P<character>\d{6})_SONG"
    r"(?:_(?P<variant>SHORT|MONOLOGUE))?_(?P<language>JP|US)$",
    re.IGNORECASE,
)
BGM_PATTERN = re.compile(r"^BGM_(?P<id>\d+)$", re.IGNORECASE)
JINGLE_PATTERN = re.compile(r"^Jingle_(?P<id>\d+)$", re.IGNORECASE)


@dataclass(frozen=True)
class OfficialMusicSources:
    info: OfficialAssetInfo
    catalog_path: Path
    master_dir: Path


class FileInspector:
    def __init__(self, include_hashes: bool):
        self.include_hashes = include_hashes
        self._hashes: dict[tuple[int, int, int, int], str] = {}

    def inspect(self, path: Path, root: Path) -> dict[str, Any]:
        relative = _relative_path(path, root)
        result: dict[str, Any] = {
            "path": relative,
            "exists": path.is_file(),
            "format": path.suffix.lower().lstrip("."),
        }
        if not path.is_file():
            return result
        stat = path.stat()
        result["bytes"] = stat.st_size
        if self.include_hashes:
            identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            digest = self._hashes.get(identity)
            if digest is None:
                digest = _sha256(path)
                self._hashes[identity] = digest
            result["sha256"] = digest
        if path.suffix.lower() == ".wav":
            try:
                with wave.open(str(path), "rb") as stream:
                    frame_rate = stream.getframerate()
                    frames = stream.getnframes()
                    result.update(
                        {
                            "channels": stream.getnchannels(),
                            "sampleRate": frame_rate,
                            "sampleWidthBytes": stream.getsampwidth(),
                            "frames": frames,
                            "durationSeconds": round(
                                frames / frame_rate if frame_rate else 0.0, 6
                            ),
                        }
                    )
            except (EOFError, OSError, wave.Error) as exc:
                result["probeError"] = f"{type(exc).__name__}: {exc}"
        return result


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _normalize_path(value: str) -> str:
    normalized = value.replace("\\", "/").strip().lstrip("./")
    for prefix in (
        "Assets/AddressableConvertAssets/",
        "Assets/AddressableLocalAssets/",
        "game/",
    ):
        if normalized.lower().startswith(prefix.lower()):
            normalized = normalized[len(prefix) :]
            break
    suffix = PurePosixPath(normalized).suffix
    if suffix.lower() in AUDIO_EXTENSIONS:
        normalized = normalized[: -len(suffix)]
    return normalized.strip("/")


def describe_audio_path(value: str) -> dict[str, Any]:
    normalized = _normalize_path(value)
    asset_name = PurePosixPath(normalized).name
    character = CHARACTER_SONG_PATTERN.fullmatch(asset_name)
    if character:
        character_code = f"CHR_{character.group('character')}"
        language = LANGUAGE_CODES[character.group("language").upper()]
        variant = (character.group("variant") or "full").lower()
        work_key = f"character-song/{character_code}"
        return {
            "recordingKey": f"{work_key}/{variant}/{language}",
            "workKey": work_key,
            "category": "character-song",
            "scope": "included",
            "assetName": asset_name,
            "characterId": int(character.group("character")),
            "language": language,
            "variant": variant,
        }

    bgm = BGM_PATTERN.fullmatch(asset_name)
    if bgm:
        canonical = f"BGM_{int(bgm.group('id')):03d}"
        return {
            "recordingKey": f"bgm/{canonical}",
            "workKey": f"bgm/{canonical}",
            "category": "bgm",
            "scope": "included",
            "assetName": canonical,
            "characterId": None,
            "language": "",
            "variant": "full",
        }

    jingle = JINGLE_PATTERN.fullmatch(asset_name)
    if jingle:
        canonical = f"Jingle_{int(jingle.group('id')):06d}"
        return {
            "recordingKey": f"jingle/{canonical}",
            "workKey": f"jingle/{canonical}",
            "category": "jingle",
            "scope": "included",
            "assetName": canonical,
            "characterId": None,
            "language": "",
            "variant": "full",
        }

    lower = f"/{normalized.lower()}/"
    if "/sound/se/" in lower or normalized.lower().startswith("sfx/"):
        return _generic_descriptor("sound-effect", "deferred", normalized)
    if "/voice/" in lower or normalized.lower().startswith("voice/"):
        return _generic_descriptor("voice", "deferred", normalized)
    return _generic_descriptor("unclassified-audio", "review", normalized)


def _generic_descriptor(category: str, scope: str, normalized: str) -> dict[str, Any]:
    key_path = normalized.lower()
    return {
        "recordingKey": f"{category}/{key_path}",
        "workKey": f"{category}/{key_path}",
        "category": category,
        "scope": scope,
        "assetName": PurePosixPath(normalized).name,
        "characterId": None,
        "language": "",
        "variant": "full",
    }


def _new_record(descriptor: dict[str, Any]) -> dict[str, Any]:
    return {
        **descriptor,
        "catalogEntries": [],
        "extractedAssets": [],
        "libraryFiles": [],
        "masterDeclared": False,
        "masterEntryIds": [],
    }


def _ensure_record(
    records: dict[str, dict[str, Any]], descriptor: dict[str, Any]
) -> dict[str, Any]:
    key = descriptor["recordingKey"]
    existing = records.get(key)
    if existing is None:
        existing = _new_record(descriptor)
        records[key] = existing
        return existing
    for field in ("workKey", "category", "scope", "characterId", "language", "variant"):
        if existing[field] != descriptor[field]:
            raise RuntimeError(
                f"音乐清单键冲突: {key}: {field}={existing[field]!r}/{descriptor[field]!r}"
            )
    return existing


def _validated_extraction_report(
    extraction_root: Path, *, expected_scope: str | None = None
) -> dict[str, Any]:
    report_path = extraction_root / "extraction_report.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"无法读取提取报告: {report_path}") from exc
    total = int(report.get("objects_total", 0))
    raw = int(report.get("objects_raw_exported", 0))
    if (
        report.get("status") != "complete"
        or float(report.get("raw_object_coverage", 0)) != 1.0
        or total <= 0
        or raw != total
    ):
        raise RuntimeError(
            "音乐 inventory 只接受 status=complete、raw coverage=1.0 的提取目录"
        )
    actual_scope = str(report.get("extraction_scope") or "")
    if expected_scope is None and actual_scope:
        raise RuntimeError(
            f"基础提取目录不能是选择性提取: {extraction_root}: {actual_scope}"
        )
    if expected_scope is not None and actual_scope != expected_scope:
        raise RuntimeError(
            f"补充提取目录 scope 无效: {extraction_root}: "
            f"{actual_scope or '<empty>'}/{expected_scope}"
        )
    return report


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"无法读取 JSON: {path}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"JSON 根节点不是对象: {path}")
    return value


def _add_catalog(
    records: dict[str, dict[str, Any]],
    deferred: dict[str, Counter[str]],
    catalog_path: Path,
    source_kind: str,
    source_version: str,
) -> dict[str, Any]:
    resources = list_catalog_resources(
        load_catalog(catalog_path), "UnityEngine.AudioClip"
    )
    included = 0
    review = 0
    for resource in resources:
        descriptor = describe_audio_path(resource.primary_key)
        if descriptor["scope"] == "deferred":
            deferred[source_kind][descriptor["category"]] += 1
            continue
        if descriptor["scope"] == "review":
            review += 1
        else:
            included += 1
        record = _ensure_record(records, descriptor)
        record["catalogEntries"].append(
            {
                "source": source_kind,
                "sourceVersion": source_version,
                "primaryKey": resource.primary_key,
                "resourceType": resource.resource_type,
                "bundleNames": list(resource.bundle_names),
                "entryIndex": resource.entry_index,
            }
        )
    return {
        "path": catalog_path.resolve().as_posix(),
        "source": source_kind,
        "version": source_version,
        "audioResources": len(resources),
        "includedMusicResources": included,
        "reviewResources": review,
        "deferredResources": sum(deferred[source_kind].values()),
        "deferredByCategory": dict(sorted(deferred[source_kind].items())),
    }


def _read_audio_manifest_rows(manifest_path: Path) -> list[tuple[Any, ...]]:
    if not manifest_path.is_file():
        raise RuntimeError(f"提取 manifest 缺失: {manifest_path}")
    connection = sqlite3.connect(
        f"file:{manifest_path.resolve().as_posix()}?mode=ro", uri=True
    )
    try:
        return connection.execute(
            """SELECT resource_key, hash, size, file, bundle, path_id,
                      container, raw_file, decoded_files, errors
               FROM resources WHERE type = 'AudioClip' ORDER BY resource_key"""
        ).fetchall()
    finally:
        connection.close()


def _add_extracted_assets(
    records: dict[str, dict[str, Any]],
    deferred: dict[str, Counter[str]],
    extraction_root: Path,
    report: dict[str, Any],
    inspector: FileInspector,
    source_key: str = "extraction",
) -> dict[str, Any]:
    rows = _read_audio_manifest_rows(extraction_root / "manifest.sqlite3")
    expected = int((report.get("type_counts") or {}).get("AudioClip", 0))
    if len(rows) != expected:
        raise RuntimeError(
            f"AudioClip manifest/report 数量不一致: {len(rows)}/{expected}"
        )
    included = 0
    review = 0
    for row in rows:
        (
            resource_key,
            serialized_hash,
            serialized_size,
            file_value,
            bundle,
            path_id,
            container,
            raw_file,
            decoded_files_value,
            errors_value,
        ) = row
        descriptor = describe_audio_path(container or resource_key)
        if descriptor["scope"] == "deferred":
            deferred[source_key][descriptor["category"]] += 1
            continue
        if descriptor["scope"] == "review":
            review += 1
        else:
            included += 1
        try:
            decoded_files = json.loads(decoded_files_value or "[]")
            errors = json.loads(errors_value or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"AudioClip manifest JSON 无效: {resource_key}") from exc
        record = _ensure_record(records, descriptor)
        record["extractedAssets"].append(
            {
                "extractionVersion": str(report.get("version", "")),
                "extractionScope": str(report.get("extraction_scope") or "full-package"),
                "extractionSource": source_key,
                "resourceKey": resource_key,
                "container": container,
                "bundle": bundle,
                "pathId": path_id,
                "serializedObjectHash": serialized_hash,
                "serializedObjectBytes": serialized_size,
                "convenienceFile": file_value,
                "rawObjectFile": raw_file,
                "decodedFiles": [
                    inspector.inspect(extraction_root / value, extraction_root)
                    for value in decoded_files
                ],
                "errors": errors,
            }
        )
    return {
        "sourceKey": source_key,
        "path": extraction_root.resolve().as_posix(),
        "version": str(report.get("version", "")),
        "status": report.get("status"),
        "sourceFile": report.get("source_file"),
        "sourceSha256": report.get("source_sha256"),
        "objectsTotal": int(report.get("objects_total", 0)),
        "objectsRawExported": int(report.get("objects_raw_exported", 0)),
        "rawObjectCoverage": float(report.get("raw_object_coverage", 0)),
        "audioClipObjects": len(rows),
        "includedMusicObjects": included,
        "reviewObjects": review,
        "extractionScope": str(report.get("extraction_scope") or "full-package"),
        "deferredObjects": sum(deferred[source_key].values()),
        "deferredByCategory": dict(sorted(deferred[source_key].items())),
    }


def _library_source_groups(library_root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    manifest_path = library_root / ".library-source.json"
    if not manifest_path.is_file():
        return {}, {}
    manifest = _load_json(manifest_path)
    groups: dict[str, Any] = {}
    for group in manifest.get("groups") or []:
        if isinstance(group, dict) and group.get("Category"):
            groups[_normalize_source_group_name(str(group["Category"]))] = group
    return manifest, groups


def _normalize_source_group_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _library_group(relative: str) -> str:
    lowered = relative.lower()
    if lowered.startswith("game/bgm/"):
        return "bgm"
    if lowered.startswith("game/character/"):
        return "charactersong"
    if lowered.startswith("game/jingle/"):
        return "jingle"
    if lowered.startswith("game/sfx/"):
        return "soundeffect"
    if lowered.startswith("game/voice/"):
        return "voice"
    return ""


def _add_library_files(
    records: dict[str, dict[str, Any]],
    deferred: dict[str, Counter[str]],
    library_root: Path,
    inspector: FileInspector,
) -> dict[str, Any]:
    source_manifest, source_groups = _library_source_groups(library_root)
    included = 0
    review = 0
    personal = 0
    files = sorted(
        path
        for path in library_root.rglob("*")
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
    )
    for path in files:
        relative = path.relative_to(library_root).as_posix()
        if not relative.lower().startswith("game/"):
            personal += 1
            continue
        descriptor = describe_audio_path(relative)
        if descriptor["scope"] == "deferred":
            deferred["library"][descriptor["category"]] += 1
            continue
        if descriptor["scope"] == "review":
            review += 1
        else:
            included += 1
        group_name = _library_group(relative)
        group = source_groups.get(group_name, {})
        record = _ensure_record(records, descriptor)
        file_info = inspector.inspect(path, library_root)
        file_info.update(
            {
                "sourceVersion": source_manifest.get("sourceVersion", ""),
                "sourceGroup": group.get("Category", ""),
                "sourceRoot": group.get("SourceRoot", ""),
                "syncMode": group.get("Mode", ""),
            }
        )
        record["libraryFiles"].append(file_info)
    return {
        "path": library_root.resolve().as_posix(),
        "schemaVersion": int(source_manifest.get("schemaVersion", 1)),
        "sourceVersion": source_manifest.get("sourceVersion", ""),
        "assetVersion": source_manifest.get("assetVersion", ""),
        "baseExtractionVersion": source_manifest.get("baseExtractionVersion", ""),
        "syncedAt": source_manifest.get("syncedAt", ""),
        "storageMode": source_manifest.get("storageMode", ""),
        "gameAudioFiles": len(files) - personal,
        "includedMusicFiles": included,
        "personalImportedFiles": personal,
        "reviewFiles": review,
        "deferredFiles": sum(deferred["library"].values()),
        "deferredByCategory": dict(sorted(deferred["library"].items())),
        "sourceGroups": source_manifest.get("groups") or [],
    }


def _text_table(rows: Any, name: str) -> dict[str, str]:
    if not isinstance(rows, list):
        raise RuntimeError(f"MasterBook 不是列表: {name}")
    result: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = row.get("StringKey")
        if isinstance(key, str) and key:
            result[key] = str(row.get("Text") or "")
    return result


def _localized_fields(
    text_tables: dict[str, dict[str, str]], field_keys: dict[str, str | None]
) -> dict[str, dict[str, str]]:
    localized: dict[str, dict[str, str]] = {}
    for language, table in text_tables.items():
        fields = {
            field: table.get(key, "") if key else ""
            for field, key in field_keys.items()
        }
        if any(fields.values()):
            localized[language] = fields
    return localized


def _combine_character_name(name: str, epithet: str) -> str:
    if not epithet:
        return name
    if not name:
        return epithet
    return f"{name} · {epithet}"


def _load_master_inventory(
    master_dir: Path, languages: Iterable[str], master_version: str
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    languages = tuple(dict.fromkeys(languages))
    catalog = _catalog_map(master_dir)
    names = [*MUSIC_MASTER_BOOKS, *(LANGUAGE_BOOKS[item] for item in languages)]
    tables: dict[str, Any] = {}
    selected: dict[str, dict[str, Any]] = {}
    for name in names:
        metadata = catalog.get(name)
        if not isinstance(metadata, dict):
            raise RuntimeError(f"master-catalog 中缺少 {name}")
        path = _book_path(master_dir, name)
        _validate_book(path, name, metadata)
        tables[name] = _unpack(path)
        selected[name] = {
            "md5": str(metadata["Hash"]).lower(),
            "size": int(metadata["Size"]),
        }

    text_tables = {
        language: _text_table(tables[LANGUAGE_BOOKS[language]], LANGUAGE_BOOKS[language])
        for language in languages
    }
    character_rows = {
        int(row.get("Id", 0)): row
        for row in tables["CharacterMB"]
        if isinstance(row, dict) and int(row.get("Id", 0)) > 0
    }
    works: dict[str, dict[str, Any]] = {}
    declarations: list[dict[str, Any]] = []

    for row in tables["CharacterProfileMB"]:
        if not isinstance(row, dict):
            continue
        character_id = int(row.get("Id", 0))
        if character_id <= 0:
            continue
        character = character_rows.get(character_id, {})
        work_key = f"character-song/CHR_{character_id:06d}"
        version_metadata: dict[str, Any] = {}
        for suffix, language in LANGUAGE_CODES.items():
            keys = {
                "title": row.get(f"Lament{suffix}Key"),
                "artist": row.get(f"Vocal{suffix}Key"),
                "lyrics": row.get(f"Lyrics{suffix}Key"),
            }
            if not any(keys.values()):
                continue
            descriptor = describe_audio_path(
                f"CHR_{character_id:06d}_SONG_{suffix}"
            )
            declarations.append({**descriptor, "masterEntryId": character_id})
            version_metadata[language] = {
                "keys": keys,
                "localized": _localized_fields(text_tables, keys),
            }

        if not version_metadata:
            continue
        character_name_keys = {
            "name": character.get("NameKey"),
            "epithet": character.get("Name2Key"),
        }
        localized_names = _localized_fields(text_tables, character_name_keys)
        for fields in localized_names.values():
            fields["displayName"] = _combine_character_name(
                fields.get("name", ""), fields.get("epithet", "")
            )
        works[work_key] = {
            "source": "official-master",
            "masterVersion": master_version,
            "profileId": character_id,
            "releaseStartJst": str(character.get("StartTimeFixJST") or ""),
            "releaseEndJst": str(character.get("EndTimeFixJST") or ""),
            "characterNameKeys": character_name_keys,
            "localizedCharacterNames": localized_names,
            "recordingMetadata": version_metadata,
        }

    for row in tables["MusicMB"]:
        if not isinstance(row, dict):
            continue
        descriptor = describe_audio_path(str(row.get("MusicPath") or ""))
        if descriptor["category"] != "bgm":
            continue
        entry_id = int(row.get("Id", 0))
        declarations.append({**descriptor, "masterEntryId": entry_id})
        keys = {
            "title": row.get("NameKey"),
            "artist": row.get("SingerKey"),
            "lyrics": row.get("LyricsKey"),
        }
        works[descriptor["workKey"]] = {
            "source": "official-master",
            "masterVersion": master_version,
            "musicMasterId": entry_id,
            "memo": str(row.get("Memo") or ""),
            "startTime": str(row.get("StartTime") or ""),
            "order": int(row.get("Order", 0)),
            "musicPath": str(row.get("MusicPath") or ""),
            "thumbnailPath": str(row.get("ThumbnailPath") or ""),
            "keys": keys,
            "localized": _localized_fields(text_tables, keys),
        }

    source = {
        "path": master_dir.resolve().as_posix(),
        "masterVersion": master_version,
        "languages": list(languages),
        "books": selected,
        "musicRows": len(tables["MusicMB"]),
        "characterProfileRows": len(tables["CharacterProfileMB"]),
        "declaredMusicRecordings": len(declarations),
        "worksWithMetadata": len(works),
    }
    return source, works, declarations


def _add_master_declarations(
    records: dict[str, dict[str, Any]], declarations: Iterable[dict[str, Any]]
) -> None:
    for declaration in declarations:
        entry_id = declaration["masterEntryId"]
        descriptor = {key: value for key, value in declaration.items() if key != "masterEntryId"}
        record = _ensure_record(records, descriptor)
        record["masterDeclared"] = True
        if entry_id not in record["masterEntryIds"]:
            record["masterEntryIds"].append(entry_id)


def _record_catalog_sources(record: dict[str, Any]) -> set[str]:
    return {entry["source"] for entry in record["catalogEntries"]}


def _decoded_hashes(record: dict[str, Any]) -> set[str]:
    return {
        file["sha256"]
        for asset in record["extractedAssets"]
        for file in asset["decodedFiles"]
        if file.get("sha256")
    }


def _library_hashes(record: dict[str, Any]) -> set[str]:
    return {
        file["sha256"] for file in record["libraryFiles"] if file.get("sha256")
    }


def _finalize_records(
    records: dict[str, dict[str, Any]],
    extraction_version: str,
    library_version: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    gaps: list[dict[str, Any]] = []
    finalized: list[dict[str, Any]] = []
    for key in sorted(records):
        record = records[key]
        catalog_sources = _record_catalog_sources(record)
        official_catalog = "official-addressables" in catalog_sources
        package_catalog = "package-addressables" in catalog_sources
        extracted = bool(record["extractedAssets"])
        library = bool(record["libraryFiles"])

        if record["scope"] == "review":
            gaps.append(_gap("unclassified-audio", record))
        if official_catalog and not extracted:
            gaps.append(_gap("official-catalog-not-extracted", record))
        if package_catalog and not extracted:
            gaps.append(_gap("package-catalog-not-extracted", record))
        if extracted and not library:
            gaps.append(_gap("extracted-not-in-library", record))
        if official_catalog and not library:
            gaps.append(_gap("official-catalog-not-in-library", record))
        if library and not extracted:
            gaps.append(_gap("library-not-tracker-extracted", record))
        if record["masterDeclared"] and not (official_catalog or package_catalog):
            gaps.append(_gap("master-not-in-catalog", record))
        for asset in record["extractedAssets"]:
            if asset["errors"]:
                gaps.append(_gap("extraction-errors", record))
            if not asset["decodedFiles"]:
                gaps.append(_gap("missing-decoded-audio", record))
            for file in asset["decodedFiles"]:
                if not file["exists"]:
                    gaps.append(_gap("missing-decoded-file", record, file.get("path")))
                if file.get("probeError"):
                    gaps.append(_gap("audio-probe-failed", record, file.get("path")))
        for file in record["libraryFiles"]:
            if not file["exists"]:
                gaps.append(_gap("missing-library-file", record, file.get("path")))
            if file.get("probeError"):
                gaps.append(_gap("audio-probe-failed", record, file.get("path")))

        extracted_hashes = _decoded_hashes(record)
        library_hashes = _library_hashes(record)
        if extracted_hashes and library_hashes and extracted_hashes.isdisjoint(library_hashes):
            gaps.append(_gap("decoded-library-hash-mismatch", record))

        if (official_catalog or package_catalog) and extracted and library:
            status = "tracked-and-ingested"
        elif (official_catalog or package_catalog) and extracted:
            status = "ready-to-ingest"
        elif (official_catalog or package_catalog) and library:
            status = "legacy-library-needs-extraction"
        elif official_catalog or package_catalog:
            status = "catalog-only"
        elif record["masterDeclared"]:
            status = "master-only"
        elif extracted:
            status = "extracted-only"
        elif library:
            status = "library-only"
        else:
            status = "unresolved"
        record["coverageStatus"] = status
        record["sourcePresence"] = {
            "officialCatalog": official_catalog,
            "packageCatalog": package_catalog,
            "trackerExtraction": extracted,
            "musicLibrary": library,
            "master": bool(record["masterDeclared"]),
        }
        for field in ("catalogEntries", "extractedAssets", "libraryFiles"):
            record[field] = sorted(
                record[field], key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True)
            )
        record["masterEntryIds"].sort()
        finalized.append(record)

    if library_version and extraction_version and library_version != extraction_version:
        gaps.append(
            {
                "kind": "library-source-version-mismatch",
                "recordingKey": "",
                "category": "",
                "detail": f"library={library_version}, extraction={extraction_version}",
            }
        )
    gaps.sort(key=lambda item: (item["kind"], item["recordingKey"], item.get("detail", "")))
    return finalized, gaps


def _gap(kind: str, record: dict[str, Any], detail: str | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "recordingKey": record["recordingKey"],
        "category": record["category"],
        "detail": detail or "",
    }


def _build_works(
    records: list[dict[str, Any]], master_metadata: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        grouped[record["workKey"]].append(record)
    works: list[dict[str, Any]] = []
    for work_key in sorted(grouped):
        recordings = grouped[work_key]
        first = recordings[0]
        work: dict[str, Any] = {
            "workKey": work_key,
            "category": first["category"],
            "characterId": first["characterId"],
            "recordingKeys": sorted(item["recordingKey"] for item in recordings),
        }
        metadata = master_metadata.get(work_key)
        if metadata:
            work["masterMetadata"] = metadata
        works.append(work)
    return works


def _summary(
    records: list[dict[str, Any]],
    works: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
) -> dict[str, Any]:
    categories = Counter(item["category"] for item in records)
    statuses = Counter(item["coverageStatus"] for item in records)
    gap_kinds = Counter(item["kind"] for item in gaps)
    source_counts = {
        name: sum(1 for item in records if item["sourcePresence"][name])
        for name in (
            "officialCatalog",
            "packageCatalog",
            "trackerExtraction",
            "musicLibrary",
            "master",
        )
    }
    return {
        "musicWorks": len(works),
        "musicRecordings": len(records),
        "recordingsByCategory": dict(sorted(categories.items())),
        "recordingsByCoverageStatus": dict(sorted(statuses.items())),
        "recordingsBySource": source_counts,
        "gaps": len(gaps),
        "gapsByKind": dict(sorted(gap_kinds.items())),
    }


def _download_plan(records: list[dict[str, Any]]) -> dict[str, Any]:
    bundles: set[str] = set()
    recordings: list[str] = []
    for record in records:
        if record["sourcePresence"]["trackerExtraction"]:
            continue
        official = [
            entry
            for entry in record["catalogEntries"]
            if entry["source"] == "official-addressables"
        ]
        if not official:
            continue
        recordings.append(record["recordingKey"])
        for entry in official:
            bundles.update(entry["bundleNames"])
    return {
        "purpose": "M1 official music bundle extraction",
        "recordingCount": len(recordings),
        "bundleCount": len(bundles),
        "recordingKeys": sorted(recordings),
        "bundleNames": sorted(bundles),
    }


def build_music_inventory(
    extraction_root: Path,
    *,
    official_catalog_path: Path | None = None,
    official_app_version: str = "",
    official_asset_version: str = "",
    official_master_version: str = "",
    master_dir: Path | None = None,
    languages: Iterable[str] = DEFAULT_LANGUAGES,
    library_root: Path | None = None,
    supplemental_extraction_roots: Iterable[Path] = (),
    include_hashes: bool = True,
) -> dict[str, Any]:
    extraction_root = extraction_root.resolve()
    report = _validated_extraction_report(extraction_root)
    records: dict[str, dict[str, Any]] = {}
    deferred: dict[str, Counter[str]] = defaultdict(Counter)
    inspector = FileInspector(include_hashes)
    sources: dict[str, Any] = {}

    package_catalog = extraction_root / "catalog.json"
    if package_catalog.is_file():
        sources["packageCatalog"] = _add_catalog(
            records,
            deferred,
            package_catalog,
            "package-addressables",
            str(report.get("version", "")),
        )
    sources["extraction"] = _add_extracted_assets(
        records, deferred, extraction_root, report, inspector
    )
    supplemental_sources: list[dict[str, Any]] = []
    for index, supplemental_root in enumerate(supplemental_extraction_roots, 1):
        supplemental_root = supplemental_root.resolve()
        supplemental_report = _validated_extraction_report(
            supplemental_root, expected_scope="official-music-bundles"
        )
        source_key = f"supplemental-extraction-{index}"
        supplemental_sources.append(
            _add_extracted_assets(
                records,
                deferred,
                supplemental_root,
                supplemental_report,
                inspector,
                source_key=source_key,
            )
        )
    if supplemental_sources:
        sources["supplementalExtractions"] = supplemental_sources

    if official_catalog_path is not None:
        sources["officialCatalog"] = _add_catalog(
            records,
            deferred,
            official_catalog_path.resolve(),
            "official-addressables",
            official_asset_version,
        )

    master_metadata: dict[str, dict[str, Any]] = {}
    if master_dir is not None:
        master_source, master_metadata, declarations = _load_master_inventory(
            master_dir.resolve(), languages, official_master_version
        )
        sources["master"] = master_source
        _add_master_declarations(records, declarations)

    if library_root is not None:
        sources["library"] = _add_library_files(
            records, deferred, library_root.resolve(), inspector
        )

    library_source = sources.get("library") or {}
    library_version = str(library_source.get("sourceVersion", ""))
    library_extraction_version = str(
        library_source.get("baseExtractionVersion") or library_version
    )
    extraction_version = str(report.get("version", ""))
    finalized, gaps = _finalize_records(
        records, extraction_version, library_extraction_version
    )
    works = _build_works(finalized, master_metadata)
    inventory = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAtUtc": datetime.now(timezone.utc).isoformat(),
        "scope": {
            "included": ["character-song", "bgm", "jingle"],
            "deferred": ["sound-effect", "voice"],
            "review": ["unclassified-audio"],
        },
        "authority": {
            "officialAppVersion": official_app_version,
            "officialAssetVersion": official_asset_version,
            "officialMasterVersion": official_master_version,
            "extractionVersion": extraction_version,
            "extractionComplete": True,
            "extractionRawObjectCoverage": 1.0,
            "librarySourceVersion": library_version,
            "libraryBaseExtractionVersion": library_extraction_version,
            "supplementalExtractionVersions": [
                item["version"] for item in supplemental_sources
            ],
        },
        "sources": sources,
        "summary": {},
        "deferredSummary": {
            source: dict(sorted(counts.items()))
            for source, counts in sorted(deferred.items())
        },
        "works": works,
        "recordings": finalized,
        "gaps": gaps,
        "downloadPlan": _download_plan(finalized),
    }
    inventory["summary"] = _summary(finalized, works, gaps)
    return inventory


def _ensure_valid_catalog(path: Path) -> bool:
    try:
        load_catalog(path)
        return True
    except RuntimeError:
        return False


def _ensure_master_book(
    info: OfficialAssetInfo,
    master_dir: Path,
    catalog: dict[str, dict[str, Any]],
    name: str,
) -> None:
    metadata = catalog.get(name)
    if not isinstance(metadata, dict):
        raise RuntimeError(f"master-catalog 中缺少 {name}")
    target = master_dir / name
    if target.is_file():
        try:
            _validate_book(target, name, metadata)
            return
        except RuntimeError:
            pass
    download_file(info.master_url(name), target)
    _validate_book(target, name, metadata)


def sync_official_music_sources(
    cache_root: Path, languages: Iterable[str]
) -> OfficialMusicSources:
    info = get_official_asset_info()
    cache_root = cache_root.resolve()
    catalog_dir = cache_root / info.asset_version
    catalog_path = catalog_dir / "catalog.json"
    if not catalog_path.is_file() or not _ensure_valid_catalog(catalog_path):
        download_catalog(info, catalog_path)

    master_dir = cache_root / f"master_{info.master_version}"
    master_dir.mkdir(parents=True, exist_ok=True)
    master_catalog_path = master_dir / "master-catalog"
    if not master_catalog_path.is_file():
        download_file(info.master_url("master-catalog"), master_catalog_path)
    try:
        master_catalog = _catalog_map(master_dir)
    except RuntimeError:
        download_file(info.master_url("master-catalog"), master_catalog_path)
        master_catalog = _catalog_map(master_dir)

    names = [
        *MUSIC_MASTER_BOOKS,
        *(LANGUAGE_BOOKS[item] for item in dict.fromkeys(languages)),
    ]
    for name in names:
        _ensure_master_book(info, master_dir, master_catalog, name)

    source_marker = {
        "appVersion": info.app_version,
        "assetVersion": info.asset_version,
        "masterVersion": info.master_version,
        "catalog": catalog_path.resolve().as_posix(),
        "masterDirectory": master_dir.resolve().as_posix(),
    }
    marker_path = cache_root / "latest-music-source.json"
    temporary = marker_path.with_suffix(marker_path.suffix + ".tmp")
    temporary.parent.mkdir(parents=True, exist_ok=True)
    temporary.write_text(
        json.dumps(source_marker, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(marker_path)
    return OfficialMusicSources(info, catalog_path, master_dir)


def _write_inventory(path: Path, inventory: dict[str, Any]) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(inventory, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="生成游戏音乐的 catalog、提取、Master 与本地曲库覆盖清单。"
    )
    parser.add_argument("--extraction-root", required=True, type=Path)
    parser.add_argument("--library-root", type=Path)
    parser.add_argument(
        "--supplemental-extraction-root",
        action="append",
        type=Path,
        default=[],
        help="补充的 complete official-music-bundles 提取目录；可重复",
    )
    parser.add_argument("--output", type=Path, default=Path("reports/music-inventory.json"))
    parser.add_argument(
        "--sync-official",
        action="store_true",
        help="发现并缓存官方最新 Addressables catalog 和音乐 MasterBook",
    )
    parser.add_argument(
        "--source-cache", type=Path, default=Path("reports/music-sources")
    )
    parser.add_argument("--official-catalog", type=Path)
    parser.add_argument("--master-dir", type=Path)
    parser.add_argument("--official-app-version", default="")
    parser.add_argument("--official-asset-version", default="")
    parser.add_argument("--official-master-version", default="")
    parser.add_argument(
        "--language",
        action="append",
        dest="languages",
        choices=sorted(LANGUAGE_BOOKS),
        help="Master 本地化；可重复，默认 ja-JP、en-US、zh-CN",
    )
    parser.add_argument(
        "--skip-content-hashes",
        action="store_true",
        help="跳过较慢的音频 SHA-256；不建议用于最终 QA 报告",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    languages = tuple(args.languages or DEFAULT_LANGUAGES)
    try:
        if args.sync_official and (args.official_catalog or args.master_dir):
            raise ValueError(
                "--sync-official 不能与 --official-catalog/--master-dir 同时使用"
            )
        if args.sync_official:
            official = sync_official_music_sources(args.source_cache, languages)
            official_catalog = official.catalog_path
            master_dir = official.master_dir
            app_version = official.info.app_version
            asset_version = official.info.asset_version
            master_version = official.info.master_version
        else:
            official_catalog = args.official_catalog
            master_dir = args.master_dir
            app_version = args.official_app_version
            asset_version = args.official_asset_version
            master_version = args.official_master_version
            if bool(official_catalog) != bool(master_dir):
                raise ValueError(
                    "离线官方源必须同时指定 --official-catalog 和 --master-dir"
                )
        inventory = build_music_inventory(
            args.extraction_root,
            official_catalog_path=official_catalog,
            official_app_version=app_version,
            official_asset_version=asset_version,
            official_master_version=master_version,
            master_dir=master_dir,
            languages=languages,
            library_root=args.library_root,
            supplemental_extraction_roots=args.supplemental_extraction_root,
            include_hashes=not args.skip_content_hashes,
        )
        _write_inventory(args.output, inventory)
        summary = inventory["summary"]
        plan = inventory["downloadPlan"]
        print(
            "音乐 inventory 已生成: "
            f"works={summary['musicWorks']}, recordings={summary['musicRecordings']}, "
            f"gaps={summary['gaps']}, M1 bundles={plan['bundleCount']}, "
            f"output={args.output.resolve()}"
        )
        return 0
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"生成音乐 inventory 失败: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
