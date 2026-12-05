import base64
import json
import shutil
import sqlite3
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import music_inventory
from music_extract import _canonical_audio_key, load_music_bundle_plan
from music_inventory import build_music_inventory, describe_audio_path
from music_lyrics import build_lyrics_worklist


def encode_keys(keys):
    data = bytearray(struct.pack("<i", len(keys)))
    offsets = {}
    for key in keys:
        offsets[key] = len(data)
        encoded = key.encode("utf-8")
        data.extend(struct.pack("<bi", 0, len(encoded)))
        data.extend(encoded)
    return base64.b64encode(data).decode(), offsets


def encode_buckets(keys, offsets):
    data = bytearray(struct.pack("<i", len(keys)))
    for key, entries in keys:
        data.extend(struct.pack("<ii", offsets[key], len(entries)))
        for entry in entries:
            data.extend(struct.pack("<i", entry))
    return base64.b64encode(data).decode()


def encode_entries(entries):
    data = bytearray(struct.pack("<i", len(entries)))
    for internal_id, dependency_bucket, primary_key, resource_type in entries:
        data.extend(
            struct.pack(
                "<7i",
                internal_id,
                0,
                dependency_bucket,
                0,
                0,
                primary_key,
                resource_type,
            )
        )
    return base64.b64encode(data).decode()


def write_wav(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\x00\x00" * 80)


class MusicInventoryTests(unittest.TestCase):
    def test_classifies_music_and_deferred_audio(self):
        cases = {
            "CharacterSong/CHR_000149/CHR_000149_SONG_JP": (
                "character-song/CHR_000149/full/ja-JP",
                "included",
            ),
            "CharacterSong/CHR_000149/CHR_000149_SONG_SHORT_US.ogg": (
                "character-song/CHR_000149/short/en-US",
                "included",
            ),
            "CharacterSong/CHR_000149/CHR_000149_SONG_MONOLOGUE_JP": (
                "character-song/CHR_000149/monologue/ja-JP",
                "included",
            ),
            "Assets/AddressableLocalAssets/Sound/BGM/BGM_7.ogg": (
                "bgm/BGM_007",
                "included",
            ),
            "Sound/Jingle/Jingle_12": ("jingle/Jingle_000012", "included"),
            "Assets/AddressableLocalAssets/Sound/Voice/JP/voice_1.wav": (
                "voice/sound/voice/jp/voice_1",
                "deferred",
            ),
            "game/sfx/SE_1.wav": ("sound-effect/sfx/se_1", "deferred"),
            "game/misc/unknown.wav": (
                "unclassified-audio/misc/unknown",
                "review",
            ),
        }
        for value, (recording_key, scope) in cases.items():
            with self.subTest(value=value):
                descriptor = describe_audio_path(value)
                self.assertEqual(descriptor["recordingKey"], recording_key)
                self.assertEqual(descriptor["scope"], scope)

    def test_reconciles_catalog_extraction_and_library_by_stable_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            extraction = root / "extracted" / "1.0.0"
            extraction.mkdir(parents=True)
            audio_key = "CharacterSong/CHR_000001/CHR_000001_SONG_JP"
            decoded = extraction / "assets" / "audio" / "song.wav"
            write_wav(decoded)

            report = {
                "version": "1.0.0",
                "status": "complete",
                "source_file": "game.xapk",
                "source_sha256": "package-sha256",
                "objects_total": 1,
                "objects_raw_exported": 1,
                "raw_object_coverage": 1.0,
                "type_counts": {"AudioClip": 1},
            }
            (extraction / "extraction_report.json").write_text(
                json.dumps(report), encoding="utf-8"
            )

            key_data, offsets = encode_keys([audio_key])
            catalog = {
                "m_KeyDataString": key_data,
                "m_BucketDataString": encode_buckets([(audio_key, [0])], offsets),
                "m_EntryDataString": encode_entries([(0, -1, 0, 0)]),
                "m_InternalIds": ["{RuntimePath}/Android/song.bundle"],
                "m_resourceTypes": [{"m_ClassName": "UnityEngine.AudioClip"}],
            }
            (extraction / "catalog.json").write_text(
                json.dumps(catalog), encoding="utf-8"
            )

            connection = sqlite3.connect(extraction / "manifest.sqlite3")
            connection.execute(
                """
                CREATE TABLE resources (
                    resource_key TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    hash TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    file TEXT NOT NULL,
                    bundle TEXT NOT NULL,
                    path_id INTEGER NOT NULL,
                    container TEXT NOT NULL,
                    raw_file TEXT NOT NULL,
                    typetree_file TEXT NOT NULL,
                    decoded_files TEXT NOT NULL,
                    errors TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT INTO resources VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    audio_key,
                    "AudioClip",
                    "serialized-sha256",
                    100,
                    "assets/audio/song.wav",
                    "song.bundle",
                    1,
                    f"Assets/AddressableConvertAssets/{audio_key}.ogg",
                    "objects_raw/song.bin",
                    "",
                    json.dumps(["assets/audio/song.wav"]),
                    "[]",
                ),
            )
            connection.commit()
            connection.close()

            library = root / "MusicLibrary"
            library_file = library / "game" / "character" / "CHR_000001_SONG_JP.wav"
            library_file.parent.mkdir(parents=True)
            shutil.copy2(decoded, library_file)
            (library / ".library-source.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 2,
                        "sourceVersion": "fixture-asset-version",
                        "assetVersion": "fixture-asset-version",
                        "baseExtractionVersion": "1.0.0",
                        "groups": [
                            {
                                "Category": "character-song",
                                "SourceRoot": "fixture",
                                "Mode": "copy",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            inventory = build_music_inventory(
                extraction,
                library_root=library,
                include_hashes=True,
            )

            self.assertEqual(inventory["summary"]["musicRecordings"], 1)
            self.assertEqual(inventory["summary"]["gaps"], 0)
            recording = inventory["recordings"][0]
            self.assertEqual(
                recording["recordingKey"],
                "character-song/CHR_000001/full/ja-JP",
            )
            self.assertEqual(recording["coverageStatus"], "tracked-and-ingested")
            self.assertEqual(
                recording["libraryFiles"][0]["sourceGroup"], "character-song"
            )
            self.assertEqual(
                inventory["authority"]["librarySourceVersion"],
                "fixture-asset-version",
            )
            self.assertEqual(
                inventory["authority"]["libraryBaseExtractionVersion"], "1.0.0"
            )
            self.assertEqual(
                recording["extractedAssets"][0]["decodedFiles"][0]["sha256"],
                recording["libraryFiles"][0]["sha256"],
            )

    def test_master_metadata_uses_official_localization_books(self):
        books = {
            "CharacterMB": [
                {
                    "Id": 1,
                    "NameKey": "CharacterName1",
                    "Name2Key": "CharacterName2_1",
                    "StartTimeFixJST": "2026-01-01 00:00:00",
                }
            ],
            "CharacterProfileMB": [
                {
                    "Id": 1,
                    "LamentJPKey": "LamentTitleJP1",
                    "VocalJPKey": "LamentVocalJP1",
                    "LyricsJPKey": "LamentLyricsJP1",
                    "LamentUSKey": "LamentTitleUS1",
                    "VocalUSKey": "LamentVocalUS1",
                    "LyricsUSKey": "LamentLyricsUS1",
                }
            ],
            "MusicMB": [
                {
                    "Id": 10,
                    "MusicPath": "BGM_001",
                    "NameKey": "MusicTitle1",
                    "SingerKey": "MusicSinger1",
                    "LyricsKey": "MusicLyrics1",
                    "Order": 1,
                }
            ],
            "TextResourceJaJpMB": [
                {"StringKey": "CharacterName1", "Text": "キャラ"},
                {"StringKey": "LamentTitleJP1", "Text": "原曲"},
                {"StringKey": "LamentLyricsJP1", "Text": "歌詞"},
                {"StringKey": "MusicTitle1", "Text": "BGM"},
            ],
            "TextResourceZhCnMB": [
                {"StringKey": "CharacterName1", "Text": "角色"},
                {"StringKey": "LamentTitleJP1", "Text": "原曲中文名"},
                {"StringKey": "LamentLyricsJP1", "Text": "歌词"},
                {"StringKey": "MusicTitle1", "Text": "背景音乐"},
            ],
        }
        catalog = {
            name: {"Hash": f"hash-{name}", "Size": 1} for name in books
        }

        with patch.object(music_inventory, "_catalog_map", return_value=catalog), patch.object(
            music_inventory, "_book_path", side_effect=lambda root, name: root / name
        ), patch.object(music_inventory, "_validate_book"), patch.object(
            music_inventory,
            "_unpack",
            side_effect=lambda path: books[path.name],
        ):
            source, works, declarations = music_inventory._load_master_inventory(
                Path("fixture-master"),
                ("ja-JP", "zh-CN"),
                "master-1",
            )

        self.assertEqual(source["declaredMusicRecordings"], 3)
        self.assertEqual(len(declarations), 3)
        character = works["character-song/CHR_000001"]
        self.assertEqual(
            character["localizedCharacterNames"]["zh-CN"]["displayName"],
            "角色",
        )
        self.assertEqual(
            character["recordingMetadata"]["ja-JP"]["localized"]["zh-CN"][
                "lyrics"
            ],
            "歌词",
        )
        self.assertEqual(
            works["bgm/BGM_001"]["localized"]["zh-CN"]["title"],
            "背景音乐",
        )

    def test_builds_exact_m1_bundle_plan_from_inventory(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "inventory.json"
            bundle = "0123456789abcdef0123456789abcdef.bundle"
            path.write_text(
                json.dumps(
                    {
                        "authority": {
                            "officialAppVersion": "4.21.0",
                            "officialAssetVersion": "asset-1",
                        },
                        "downloadPlan": {
                            "recordingKeys": [
                                "character-song/CHR_000001/short/ja-JP"
                            ],
                            "bundleNames": [bundle],
                        },
                        "recordings": [
                            {
                                "recordingKey": (
                                    "character-song/CHR_000001/short/ja-JP"
                                ),
                                "catalogEntries": [
                                    {
                                        "source": "official-addressables",
                                        "primaryKey": (
                                            "CharacterSong/CHR_000001/"
                                            "CHR_000001_SONG_SHORT_JP"
                                        ),
                                        "bundleNames": [bundle],
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            plan = load_music_bundle_plan(path)

        self.assertEqual(plan.app_version, "4.21.0")
        self.assertEqual(plan.asset_version, "asset-1")
        self.assertEqual(plan.bundle_names, (bundle,))
        self.assertEqual(
            plan.primary_keys,
            ("CharacterSong/CHR_000001/CHR_000001_SONG_SHORT_JP",),
        )
        self.assertEqual(len(plan.plan_sha256), 64)
        self.assertEqual(
            _canonical_audio_key(
                "Assets/AddressableConvertAssets/CharacterSong/CHR_000001/"
                "CHR_000001_SONG_SHORT_JP.ogg"
            ),
            "CharacterSong/CHR_000001/CHR_000001_SONG_SHORT_JP",
        )

    def test_builds_no_third_party_lyrics_and_timeline_queue(self):
        metadata = {
            "masterVersion": "master-1",
            "recordingMetadata": {
                "ja-JP": {
                    "keys": {"lyrics": "LyricsJP1"},
                    "localized": {
                        "ja-JP": {"lyrics": "一行<br>二行"},
                        "zh-CN": {"lyrics": "第一行<br>第二行"},
                    },
                },
                "en-US": {
                    "keys": {"lyrics": "LyricsUS1"},
                    "localized": {
                        "en-US": {"lyrics": "Line one<br>Line two"},
                        "zh-CN": {"lyrics": "Line one<br>Line two"},
                    },
                }
            },
        }
        inventory = {
            "authority": {
                "officialAppVersion": "4.21.0",
                "officialAssetVersion": "asset-1",
                "officialMasterVersion": "master-1",
            },
            "sources": {},
            "works": [
                {
                    "workKey": "character-song/CHR_000001",
                    "masterMetadata": metadata,
                }
            ],
            "recordings": [
                {
                    "recordingKey": "character-song/CHR_000001/full/en-US",
                    "workKey": "character-song/CHR_000001",
                    "category": "character-song",
                    "characterId": 1,
                    "language": "en-US",
                    "variant": "full",
                    "libraryFiles": [],
                    "extractedAssets": [
                        {"decodedFiles": [{"sha256": "c" * 64, "bytes": 100}]}
                    ],
                },
                {
                    "recordingKey": "character-song/CHR_000001/full/ja-JP",
                    "workKey": "character-song/CHR_000001",
                    "category": "character-song",
                    "characterId": 1,
                    "language": "ja-JP",
                    "variant": "full",
                    "libraryFiles": [],
                    "extractedAssets": [
                        {
                            "decodedFiles": [
                                {
                                    "sha256": "a" * 64,
                                    "bytes": 123,
                                    "durationSeconds": 3.5,
                                }
                            ]
                        }
                    ],
                },
                {
                    "recordingKey": "character-song/CHR_000001/short/ja-JP",
                    "workKey": "character-song/CHR_000001",
                    "category": "character-song",
                    "characterId": 1,
                    "language": "ja-JP",
                    "variant": "short",
                    "libraryFiles": [],
                    "extractedAssets": [
                        {"decodedFiles": [{"sha256": "b" * 64, "bytes": 50}]}
                    ],
                },
                {
                    "recordingKey": "character-song/CHR_000001/monologue/ja-JP",
                    "workKey": "character-song/CHR_000001",
                    "category": "character-song",
                    "characterId": 1,
                    "language": "ja-JP",
                    "variant": "monologue",
                    "libraryFiles": [],
                    "extractedAssets": [
                        {"decodedFiles": [{"sha256": "d" * 64, "bytes": 25}]}
                    ],
                },
            ],
        }

        worklist = build_lyrics_worklist(inventory)

        self.assertEqual(worklist["policy"]["thirdPartyMusicPlatforms"], "not used")
        self.assertEqual(worklist["summary"]["vocalRecordings"], 4)
        tasks = {task["recordingKey"]: task for task in worklist["tasks"]}
        english = tasks["character-song/CHR_000001/full/en-US"]
        full = tasks["character-song/CHR_000001/full/ja-JP"]
        short = tasks["character-song/CHR_000001/short/ja-JP"]
        monologue = tasks["character-song/CHR_000001/monologue/ja-JP"]
        self.assertEqual(
            english["chineseTranslation"]["status"],
            "project-translation-required",
        )
        self.assertEqual(english["chineseTranslation"]["lines"], [])
        self.assertEqual(
            english["chineseTranslation"]["officialCandidateLines"],
            ["Line one", "Line two"],
        )
        self.assertEqual(full["officialOriginal"]["status"], "official-ready")
        self.assertEqual(full["officialOriginal"]["lines"], ["一行", "二行"])
        self.assertEqual(
            full["chineseTranslation"]["status"], "official-localized-ready"
        )
        self.assertEqual(full["timeline"]["boundAudioSha256"], "a" * 64)
        self.assertEqual(
            short["officialOriginal"]["status"],
            "official-full-text-needs-subset-alignment",
        )
        self.assertEqual(
            short["chineseTranslation"]["status"],
            "official-full-translation-needs-subset-alignment",
        )
        self.assertEqual(
            monologue["chineseTranslation"]["status"],
            "monologue-transcription-translation-required",
        )
        self.assertEqual(monologue["chineseTranslation"]["officialCandidateLines"], [])


if __name__ == "__main__":
    unittest.main()
