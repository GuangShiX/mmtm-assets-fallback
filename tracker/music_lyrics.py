"""Build a no-third-party translation and timeline work queue from music inventory."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


RICH_TEXT_PATTERN = re.compile(r"<[^>]+>")
LRC_TIMESTAMP_PATTERN = re.compile(
    r"\[(?:(?:\d{1,2}):)?\d{1,3}:\d{2}(?:[\.:]\d{1,3})?\]"
)
HAN_TEXT_PATTERN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"无法读取 music inventory: {path}") from exc
    if not isinstance(value, dict):
        raise RuntimeError("music inventory 根节点不是对象")
    return value


def _lyrics_lines(value: Any) -> list[str]:
    text = str(value or "").replace("<br>", "\n").replace("<BR>", "\n")
    text = RICH_TEXT_PATTERN.sub("", text)
    return [line.strip() for line in text.splitlines() if line.strip()]


def _audio_identity(recording: dict[str, Any]) -> tuple[str, int, float | None]:
    files = list(recording.get("libraryFiles") or [])
    files.extend(
        file
        for asset in recording.get("extractedAssets") or []
        for file in asset.get("decodedFiles") or []
    )
    for file in files:
        digest = str(file.get("sha256") or "")
        if digest:
            duration = file.get("durationSeconds")
            return digest, int(file.get("bytes") or 0), float(duration) if duration is not None else None
    return "", 0, None


def _local_timeline(recording: dict[str, Any], library_root: Path | None) -> dict[str, Any]:
    if library_root is None:
        return {"status": "missing", "path": "", "timedLines": 0}
    for file in recording.get("libraryFiles") or []:
        relative = str(file.get("path") or "")
        if not relative:
            continue
        sidecar = (library_root / relative).with_suffix(".lrc")
        if not sidecar.is_file():
            continue
        try:
            content = sidecar.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return {
                "status": "invalid",
                "path": sidecar.resolve().as_posix(),
                "timedLines": 0,
            }
        count = sum(
            1
            for line in content.splitlines()
            if LRC_TIMESTAMP_PATTERN.search(line) and LRC_TIMESTAMP_PATTERN.sub("", line).strip()
        )
        return {
            "status": "ready" if count else "untimed",
            "path": sidecar.resolve().as_posix(),
            "timedLines": count,
        }
    return {"status": "missing", "path": "", "timedLines": 0}


def build_lyrics_worklist(inventory: dict[str, Any]) -> dict[str, Any]:
    works = {
        str(work.get("workKey") or ""): work
        for work in inventory.get("works") or []
        if isinstance(work, dict)
    }
    library_path = str(((inventory.get("sources") or {}).get("library") or {}).get("path") or "")
    library_root = Path(library_path) if library_path else None
    tasks: list[dict[str, Any]] = []
    status_counts: Counter[str] = Counter()

    for recording in inventory.get("recordings") or []:
        if not isinstance(recording, dict) or recording.get("category") != "character-song":
            continue
        work_key = str(recording.get("workKey") or "")
        language = str(recording.get("language") or "")
        variant = str(recording.get("variant") or "full")
        work = works.get(work_key) or {}
        master = work.get("masterMetadata") or {}
        recording_metadata = (master.get("recordingMetadata") or {}).get(language) or {}
        localized = recording_metadata.get("localized") or {}
        original_lines = _lyrics_lines((localized.get(language) or {}).get("lyrics"))
        chinese_lines = _lyrics_lines((localized.get("zh-CN") or {}).get("lyrics"))

        if variant == "full" and original_lines:
            original_status = "official-ready"
        elif variant == "short" and original_lines:
            original_status = "official-full-text-needs-subset-alignment"
        elif variant == "monologue":
            original_status = "official-monologue-text-not-mapped"
        else:
            original_status = "official-text-missing"

        has_official_chinese = bool(
            chinese_lines and HAN_TEXT_PATTERN.search("".join(chinese_lines))
        )
        if variant == "monologue":
            translation_status = "monologue-transcription-translation-required"
        elif variant == "short" and has_official_chinese:
            translation_status = "official-full-translation-needs-subset-alignment"
        elif variant == "short":
            translation_status = "project-full-translation-needs-subset-alignment"
        elif has_official_chinese:
            translation_status = "official-localized-ready"
        else:
            translation_status = "project-translation-required"
        timeline = _local_timeline(recording, library_root)
        timeline_status = (
            "ready" if timeline["status"] == "ready" else "alignment-required"
        )
        audio_sha256, audio_bytes, duration = _audio_identity(recording)
        if not audio_sha256:
            timeline_status = "blocked-audio-hash-missing"

        status_counts[f"original:{original_status}"] += 1
        status_counts[f"translation:{translation_status}"] += 1
        status_counts[f"timeline:{timeline_status}"] += 1
        tasks.append(
            {
                "recordingKey": recording.get("recordingKey"),
                "workKey": work_key,
                "characterId": recording.get("characterId"),
                "language": language,
                "variant": variant,
                "audio": {
                    "sha256": audio_sha256,
                    "bytes": audio_bytes,
                    "durationSeconds": duration,
                },
                "officialOriginal": {
                    "status": original_status,
                    "language": language,
                    "masterVersion": master.get("masterVersion", ""),
                    "stringKey": (recording_metadata.get("keys") or {}).get("lyrics", ""),
                    "lines": original_lines,
                },
                "chineseTranslation": {
                    "status": translation_status,
                    "language": "zh-CN",
                    "source": (
                        "official-master-localized"
                        if translation_status == "official-localized-ready"
                        else "project"
                    ),
                    "lines": (
                        chinese_lines
                        if translation_status == "official-localized-ready"
                        else []
                    ),
                    "officialCandidateLines": (
                        [] if variant == "monologue" else chinese_lines
                    ),
                },
                "timeline": {
                    **timeline,
                    "status": timeline_status,
                    "boundAudioSha256": audio_sha256,
                    "qa": "pending" if timeline_status != "ready" else "needs-listening-review",
                },
            }
        )

    tasks.sort(key=lambda task: str(task["recordingKey"]))
    return {
        "schemaVersion": 1,
        "generatedAtUtc": datetime.now(timezone.utc).isoformat(),
        "sourceInventory": {
            "appVersion": (inventory.get("authority") or {}).get("officialAppVersion", ""),
            "assetVersion": (inventory.get("authority") or {}).get("officialAssetVersion", ""),
            "masterVersion": (inventory.get("authority") or {}).get("officialMasterVersion", ""),
        },
        "policy": {
            "audioAndOfficialText": "official game sources only",
            "thirdPartyMusicPlatforms": "not used",
            "translation": "official Chinese text for full recordings; short recordings require subset alignment; monologues require transcription before translation",
            "timelineBinding": "audio SHA-256",
        },
        "summary": {
            "vocalRecordings": len(tasks),
            "statusCounts": dict(sorted(status_counts.items())),
        },
        "tasks": tasks,
    }


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="从 music inventory 生成官方歌词、中文翻译和时间轴工作队列。"
    )
    parser.add_argument(
        "--inventory", type=Path, default=Path("reports/music-inventory-latest.json")
    )
    parser.add_argument(
        "--output", type=Path, default=Path("reports/music-lyrics-worklist.json")
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        worklist = build_lyrics_worklist(_load_json(args.inventory))
        _write_json(args.output, worklist)
        summary = worklist["summary"]
        print(
            f"歌词工作队列已生成: vocal recordings={summary['vocalRecordings']}, "
            f"output={args.output.resolve()}"
        )
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"生成歌词工作队列失败: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
