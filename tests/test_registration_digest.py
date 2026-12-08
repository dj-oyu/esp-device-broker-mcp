"""Registration digests bind approved content, not storage locations."""

import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path

from test_source_lifecycle import CacheFixture

from esp_device_broker.config import BuildProject, RegisteredBuildTool, SourceRepository
from esp_device_broker.flash_models import FlashDevice
from esp_device_broker.registration_digest import (
    flash_digest,
    flash_digests,
    project_digest,
    project_digests,
    source_digest,
)
from esp_device_broker.source_snapshot import SourceError, SourceSnapshots, registration_digest

BASE = Path(tempfile.gettempdir()).resolve() / "registration-digest-fixture"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def source(root="cache", **kwargs):
    values = {"github_repository": "owner/repo", "cache_root": BASE / root, **kwargs}
    return SourceRepository(**values)


def tool(name="node.exe"):
    return RegisteredBuildTool(executable=BASE / name)


def project(**kwargs):
    values = {
        "project_dir": BASE / "project",
        "trusted_profile": BASE / "profile.ps1",
        "build_root": BASE / "out",
        "node_tool": tool(),
        "source_repository": source(),
        **kwargs,
    }
    return BuildProject(**values)


def flash(**kwargs):
    values = {
        "selector": {"vid": 1, "pid": 2, "serial_number": "serial"},
        "flash_bytes": 8388608,
        "project_id": "project",
        "python_tool": {"executable": BASE / "python.exe"},
        "esptool_directory": BASE / "esptool",
        "backup_directory": BASE / "backups",
        **kwargs,
    }
    return FlashDevice(**values)


class SourceDigestTests(unittest.TestCase):
    def test_location_fields_do_not_change_the_digest(self):
        base = source_digest(source())
        self.assertEqual(base, source_digest(source("elsewhere")))
        self.assertEqual(base, registration_digest(source("moved")))
        base = project_digest(project())
        self.assertEqual(base, project_digest(project(build_root=BASE / "elsewhere")))
        self.assertEqual(base, project_digest(project(source_repository=source("moved"))))
        base = flash_digest(flash())
        self.assertEqual(base, flash_digest(flash(backup_directory=BASE / "elsewhere")))

    def test_content_fields_still_change_the_digest(self):
        base = source_digest(source())
        self.assertNotEqual(base, source_digest(source(github_repository="owner/other")))

    def test_the_advisory_allowlist_changes_no_digest(self):
        for allowlist in (["a/b"], ["a/c", "a/b"]):
            with self.subTest(allowlist=allowlist):
                changed = source(submodule_repositories=allowlist)
                self.assertEqual(source_digest(source()), source_digest(changed))
                self.assertEqual(
                    project_digest(project()), project_digest(project(source_repository=changed))
                )

    def test_unknown_digests_are_not_accepted(self):
        self.assertNotIn(sha("unknown"), project_digests(project()))
        self.assertNotIn(sha("unknown"), flash_digests(flash()))


class BuildAndFlashDigestTests(unittest.TestCase):
    def test_anything_that_decides_what_runs_still_changes_it(self):
        base = project_digest(project())
        for change in (
            {"node_tool": tool("other.exe")},
            {"trusted_profile": BASE / "other.ps1"},
            {"project_dir": BASE / "other-project"},
            {"profile_execution_policy": "RemoteSigned"},
            {"source_repository": source(github_repository="owner/other")},
        ):
            with self.subTest(change=sorted(change)):
                self.assertNotEqual(base, project_digest(project(**change)))

    def test_flash_identity_and_permissions_still_change_it(self):
        base = flash_digest(flash())
        for change in (
            {"esptool_directory": BASE / "other-esptool"},
            {"project_id": "other"},
            {"selector": {"vid": 1, "pid": 3, "serial_number": "serial"}},
        ):
            with self.subTest(change=sorted(change)):
                self.assertNotEqual(base, flash_digest(flash(**change)))


class MovedCacheRootTests(CacheFixture, unittest.TestCase):
    def setUp(self):
        self.setup_cache()
        self.cache = self.root / "cache"
        self.use_root(self.cache)

    def use_root(self, root, allowlist=()):
        registration = SourceRepository(
            github_repository="fixture/project",
            cache_root=root,
            submodule_repositories=list(allowlist),
        )
        self.settings.build_projects["fixture"].source_repository = registration
        self.snapshots = SourceSnapshots(self.settings)
        self.snapshots.retention = self.evidence

    def move_to(self, name):
        target = self.root / name
        shutil.move(self.cache, target)
        self.cache = target
        self.use_root(target)

    def test_new_receipt_survives_a_move_without_any_listing(self):
        result = self.fetch(1)
        self.move_to("moved-cache")
        path, value = self.snapshots.resolve("fixture", result["source_receipt"], "owner")
        self.assertTrue(path.is_dir())
        self.assertEqual(value["registration_sha256"], source_digest(self.registration_for_now()))

    def registration_for_now(self):
        return self.settings.build_projects["fixture"].source_repository

    def test_receipt_survives_an_allowlist_edit(self):
        result = self.fetch(1)
        self.use_root(self.cache, allowlist=["lieff/minimp3", "dj-oyu/quickjs"])
        path, _ = self.snapshots.resolve("fixture", result["source_receipt"], "owner")
        self.assertTrue(path.is_dir())

    def test_changed_repository_still_invalidates_a_receipt(self):
        result = self.fetch(1)
        self.settings.build_projects["fixture"].source_repository = SourceRepository(
            github_repository="fixture/other",
            cache_root=self.cache,
        )
        with self.assertRaises(SourceError):
            self.snapshots.resolve("fixture", result["source_receipt"], "owner")


if __name__ == "__main__":
    unittest.main()
