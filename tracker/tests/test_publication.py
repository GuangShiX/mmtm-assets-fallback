import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import publication


def _fixture(root: Path, kind: str, version: str):
    tree = root / kind
    tree.mkdir(parents=True)
    (tree / publication.MARKER).write_text("owned")
    files = ["a.txt", "b.txt", f"{version}.txt"]
    if kind == "skills":
        files.append("index.json")
    entries = []
    for name in files:
        data = f"{version}-{name}".encode()
        (tree / name).write_bytes(data)
        entries.append(dict(path=f"{kind}/{name}", sha256=hashlib.sha256(data).hexdigest(), size=len(data)))
    if kind == "assets":
        base = root
        latest = dict(asset_count=len(files), version=version, generated_at=version,
                      total_bytes=sum(entry["size"] for entry in entries))
        manifest = dict(**latest, assets=entries)
    else:
        base = tree
        common = dict(source=dict(master_version=version), languages=["zh-CN"])
        latest = dict(**common, latest_characters=[entries[0]])
        manifest = dict(**common, files=entries, file_count=len(entries))
    for name, data in zip(publication.METADATA, (manifest, latest)):
        (base / name).write_text(json.dumps(data), encoding="utf-8")


def _snapshot(root: Path):
    return {name: path.read_bytes() for name, path in publication._files(root).items()}


class PublicationTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name) / "repo"
        self.stage = self.root.parent / "stage"

    def prepare(self, kind):
        _fixture(self.root, kind, "old")
        _fixture(self.stage, kind, "new")
        return _snapshot(self.root)

    def test_last_pointer_busy_restores_both_files_and_tree(self):
        before = self.prepare("assets")
        real = Path.replace

        def busy(src, dst):
            if dst == self.root / "latest.json":
                raise PermissionError("busy pointer")
            return real(src, dst)

        with patch.object(Path, "replace", busy), self.assertRaisesRegex(PermissionError, "busy pointer"):
            publication.install(self.stage, self.root, "assets")
        self.assertEqual(_snapshot(self.root), before)
        self.assertFalse(publication._journal(self.root, "assets").exists())

    def test_first_publish_failure_restores_absence(self):
        _fixture(self.stage, "assets", "new")
        with patch.object(publication, "validate", side_effect=[None, OSError("post-install")]):
            with self.assertRaises(OSError):
                publication.install(self.stage, self.root, "assets")
        self.assertEqual(_snapshot(self.root), {})
        self.assertFalse((self.root / "assets").exists())

    def test_directory_lock_and_second_file_failure_restore_old_files(self):
        before = self.prepare("skills")
        real = publication._copy_atomic

        def busy(src, dst, scratch):
            if src == self.stage / "skills/b.txt":
                self.assertEqual((self.root / "skills/a.txt").read_bytes(), b"new-a.txt")
                raise PermissionError("second file")
            real(src, dst, scratch)

        with patch.object(Path, "replace", side_effect=PermissionError("busy directory")), \
             patch.object(publication, "_copy_atomic", busy), self.assertRaisesRegex(PermissionError, "second file"):
            publication.install(self.stage, self.root, "skills")
        self.assertEqual(_snapshot(self.root), before)
        self.assertFalse(publication._journal(self.root, "skills").exists())

    def test_rollback_busy_retains_original_and_recovers_once(self):
        before = self.prepare("skills")
        with patch.object(Path, "replace", side_effect=PermissionError("busy directory")), \
             patch.object(publication, "_overlay", side_effect=[OSError("failure"), PermissionError("rollback")]), \
             self.assertRaisesRegex(PermissionError, "rollback"):
            publication.install(self.stage, self.root, "skills")
        journal = publication._journal(self.root, "skills")
        self.assertTrue((journal / "previous/old.txt").is_file())
        (self.root / "skills/a.txt").write_text("changed")
        publication.recover(self.root, "skills")
        publication.recover(self.root, "skills")
        self.assertEqual(_snapshot(self.root), before)
        self.assertFalse(journal.exists())

    def test_process_exit_between_manifest_and_pointer_recovers_on_read(self):
        before = self.prepare("assets")
        script = """
from pathlib import Path
import os, publication, sys
root, stage = map(Path, sys.argv[1:])
real = Path.replace
def stop(src, dst):
    if dst == root / 'latest.json':
        os._exit(73)
    return real(src, dst)
Path.replace = stop
publication.install(stage, root, 'assets')
"""
        proc = subprocess.run([sys.executable, "-c", script, str(self.root), str(self.stage)],
                              cwd=Path(publication.__file__).parent, timeout=20)
        self.assertEqual(proc.returncode, 73)
        self.assertNotEqual(_snapshot(self.root), before)
        from fallback import _load_repository_manifest
        self.assertEqual(_load_repository_manifest(self.root)["version"], "old")
        self.assertEqual(_snapshot(self.root), before)

    def test_sigint_during_overlay_recover_before_skill_read(self):
        before = self.prepare("skills")
        real = publication._copy_atomic

        def interrupted(src, dst, scratch):
            real(src, dst, scratch)
            if dst.name == "b.txt":
                raise KeyboardInterrupt

        with patch.object(Path, "replace", side_effect=PermissionError("busy")), \
             patch.object(publication, "_copy_atomic", interrupted), self.assertRaises(KeyboardInterrupt):
            publication.install(self.stage, self.root, "skills")
        from master import load_current_master_skill_repository
        latest = load_current_master_skill_repository(self.root, "old", ["zh-CN"], None)
        self.assertEqual(latest["source"]["master_version"], "old")
        self.assertEqual(_snapshot(self.root), before)

    def test_reject_corrupt_stage_and_preserve_every_original(self):
        before = self.prepare("assets")
        (self.stage / "assets/a.txt").write_bytes(b"tampered")
        with self.assertRaisesRegex(RuntimeError, "校验失败"):
            publication.install(self.stage, self.root, "assets")
        self.assertEqual(_snapshot(self.root), before)

    def test_distinct_temporary_directories_share_one_writer_lock(self):
        before = self.prepare("assets")
        expected = _snapshot(self.stage)
        script = """
from pathlib import Path
import publication, sys, tempfile
root, stage = map(Path, sys.argv[1:])
tempfile.tempdir = str(root.parent / 'other-temp')
Path(tempfile.tempdir).mkdir(exist_ok=True)
try:
    publication.install(stage, root, "assets")
except OSError:
    sys.exit(73)
"""
        def another_writer():
            return subprocess.run([sys.executable, "-c", script, str(self.root), str(self.stage)],
                                  cwd=Path(publication.__file__).parent, timeout=20).returncode

        with publication._exclusive(self.root.resolve(), "assets"):
            self.assertEqual(another_writer(), 73)
            self.assertEqual(_snapshot(self.root), before)
            self.assertEqual(_snapshot(self.stage), expected)
        self.assertEqual(another_writer(), 0)
        self.assertEqual(_snapshot(self.root), expected)

    def test_asset_pointer_with_different_hot_update_is_rejected(self):
        before = self.prepare("assets")
        for name, version in zip(publication.METADATA, ("hot-A", "hot-B")):
            file = self.stage / name
            data = json.loads(file.read_text())
            file.write_text(json.dumps(dict(data, asset_version=version)))
        with self.assertRaisesRegex(RuntimeError, "最新指针"):
            publication.install(self.stage, self.root, "assets")
        self.assertEqual(_snapshot(self.root), before)

    def test_skill_pointer_must_use_the_digest_in_the_manifest(self):
        before = self.prepare("skills")
        file = self.stage / "skills/latest.json"
        data = json.loads(file.read_text())
        data["latest_characters"][0]["sha256"] = "0" * 64
        file.write_text(json.dumps(data))
        from master import load_current_master_skill_repository
        self.assertIsNone(load_current_master_skill_repository(self.stage, "new", ["zh-CN"], None))
        with self.assertRaisesRegex(RuntimeError, "最新角色"):
            publication.install(self.stage, self.root, "skills")
        self.assertEqual(_snapshot(self.root), before)

    def test_path_only_latest_is_read_compatible_for_unversioned_caches_only(self):
        before = self.prepare("skills")
        file = self.stage / "skills/latest.json"
        latest = json.loads(file.read_text())
        latest["latest_characters"] = [{"path": "skills/a.txt"}]
        file.write_text(json.dumps(latest))
        from master import load_current_master_skill_repository

        def current():
            return load_current_master_skill_repository(self.stage, "new", ["zh-CN"], None)

        self.assertEqual(current(), latest)
        with self.assertRaisesRegex(RuntimeError, "最新角色"):
            publication.install(self.stage, self.root, "skills")
        self.assertEqual(_snapshot(self.root), before)

        for name in publication.METADATA:
            file = self.stage / "skills" / name
            file.write_text(json.dumps(dict(json.loads(file.read_text()), schema_version=3)))
        self.assertIsNone(current())

    def test_success_replaces_all_files_and_cleans_journal(self):
        self.prepare("assets")
        expected = _snapshot(self.stage)
        publication.install(self.stage, self.root, "assets")
        self.assertEqual(_snapshot(self.root), expected)
        self.assertFalse(publication._journal(self.root, "assets").exists())


if __name__ == "__main__":
    unittest.main()
