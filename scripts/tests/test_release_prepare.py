"""Exercise release transitions against real Git repositories and uv locks."""

import importlib.util
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "release_prepare", Path(__file__).resolve().parents[1] / "release_prepare.py"
)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run_git("init", "-q")
        self.run_git("config", "user.name", "Release Test")
        self.run_git("config", "user.email", "release@example.com")
        (self.root / "orchestrator").mkdir()
        (self.root / "release-notes").mkdir()
        (self.root / "orchestrator/pyproject.toml").write_text(
            '[project]\nname = "release-fixture"\nversion = "0.4.0"\n'
            'requires-python = ">=3.11"\n'
        )
        (self.root / "release-notes/unreleased.md").write_text(
            "# Neural Amplifier: unreleased\n\nOld preparation instructions.\n\n"
            "## Changes\n\nA feature.\n\n## Not tested for this release\n\nLive game.\n"
        )
        self.commit()
        self.run_git("tag", "-a", "v0.4.0", "-m", "Initial release")

    def run_git(self, *args):
        return release.git(self.root, *args)

    def commit(self):
        self.run_git("add", ".")
        self.run_git("commit", "-qm", "Fixture update")

    def feature(self):
        (self.root / "feature.txt").write_text("An ordinary feature")
        self.commit()

    def test_feature_prepare_merge_tag_and_next_feature(self):
        self.feature()
        self.assertEqual(release.plan(self.root), ("prepare", "v0.4.1"))
        release.prepare(self.root, "v0.4.1")
        subprocess.run(
            ["uv", "lock", "--offline"], cwd=self.root / "orchestrator", check=True,
            capture_output=True,
        )
        lock = tomllib.loads((self.root / "orchestrator/uv.lock").read_text())
        self.assertEqual(lock["package"][0]["version"], "0.4.1")
        notes = (self.root / "release-notes/v0.4.1.md").read_text()
        self.assertTrue(notes.startswith("# Neural Amplifier v0.4.1\n"))
        self.assertIn("A feature.", notes)
        self.assertIn("Live game.", notes)
        self.assertNotIn("Old preparation instructions", notes)
        self.assertIn("since v0.4.1", (self.root / "release-notes/unreleased.md").read_text())
        self.commit()  # Equivalent source state to merging the reviewed prepare PR.
        self.assertEqual(release.plan(self.root), ("release", "v0.4.1"))
        release.tag_release(self.root, "v0.4.1")
        self.assertEqual(self.run_git("cat-file", "-t", "v0.4.1"), "tag")
        self.assertEqual(self.run_git("rev-parse", "v0.4.1^{commit}"), self.run_git("rev-parse", "HEAD"))
        release.tag_release(self.root, "v0.4.1")  # Safe retry after a failed upload.
        self.assertEqual(release.plan(self.root), ("release", "v0.4.1"))
        (self.root / "next.txt").write_text("Next feature")
        self.commit()
        self.assertEqual(release.plan(self.root), ("idle", ""))  # No notes authored yet.
        unreleased = self.root / "release-notes/unreleased.md"
        unreleased.write_text(unreleased.read_text().replace(
            "No changes recorded yet.", "- Next feature."))
        self.commit()
        self.assertEqual(release.plan(self.root), ("prepare", "v0.4.2"))

    def test_existing_tag_cannot_move(self):
        self.feature()
        with self.assertRaisesRegex(ValueError, "different commit"):
            release.tag_release(self.root, "v0.4.0")

    def test_unprepared_feature_cannot_be_tagged(self):
        self.feature()
        with self.assertRaisesRegex(ValueError, "prepared version"):
            release.tag_release(self.root, "v0.4.1")

    def test_new_version_requires_matching_notes(self):
        release.prepare(self.root, "v0.4.1")
        (self.root / "release-notes/v0.4.1.md").unlink()
        with self.assertRaisesRegex(ValueError, "matching versioned"):
            release.plan(self.root)

    def test_prepare_refuses_unauthored_changes_without_writing(self):
        source = self.root / "release-notes/unreleased.md"
        project = self.root / "orchestrator/pyproject.toml"
        original_project = project.read_bytes()
        for changes in [None, "", " \n\t", "No changes recorded yet."]:
            text = "# Neural Amplifier: unreleased\n\n"
            if changes is not None:
                text += f"## Changes\n\n{changes}\n\n"
            text += "## Not tested for this release\n\nLive game.\n"
            with self.subTest(changes=changes):
                source.write_text(text)
                with self.assertRaisesRegex(ValueError, "authored Changes"):
                    release.prepare(self.root, "v0.4.1")
                self.assertEqual(source.read_text(), text)
                self.assertEqual(project.read_bytes(), original_project)
                self.assertFalse((self.root / "release-notes/v0.4.1.md").exists())

    def test_plan_idles_on_unauthored_unreleased_changes(self):
        source = self.root / "release-notes/unreleased.md"
        for changes in [None, "", " \n\t", "No changes recorded yet."]:
            text = "# Neural Amplifier: unreleased\n\n"
            if changes is not None:
                text += f"## Changes\n\n{changes}\n\n"
            text += "## Not tested for this release\n\nLive game.\n"
            with self.subTest(changes=changes):
                source.write_text(text)
                self.commit()
                self.assertEqual(release.plan(self.root), ("idle", ""))
        self.assertFalse((self.root / "release-notes/v0.4.1.md").exists())

    def test_plan_refuses_unauthored_versioned_changes(self):
        release.prepare(self.root, "v0.4.1")
        notes = self.root / "release-notes/v0.4.1.md"
        for changes in [None, "", " \n\t", "No changes recorded yet."]:
            text = "# Neural Amplifier v0.4.1\n\n"
            if changes is not None:
                text += f"## Changes\n\n{changes}\n\n"
            text += "## Not tested for this release\n\nLive game.\n"
            with self.subTest(changes=changes):
                notes.write_text(text)
                with self.assertRaisesRegex(ValueError, "authored Changes"):
                    release.plan(self.root)

    def test_authored_changes_can_include_subsections(self):
        (self.root / "release-notes/unreleased.md").write_text(
            "# Neural Amplifier: unreleased\n\n## Changes\n\n"
            "### Fixes\n\n- Preserve authored release notes.\n"
        )
        release.prepare(self.root, "v0.4.1")
        self.assertEqual(release.plan(self.root), ("release", "v0.4.1"))

    def test_preparation_is_deterministic_and_preserves_old_notes(self):
        self.feature()
        release.prepare(self.root, "v0.4.1")
        snapshot = (self.root / "release-notes/v0.4.1.md").read_bytes()
        with self.assertRaises(ValueError):
            release.prepare(self.root, "v0.4.1")
        self.assertEqual((self.root / "release-notes/v0.4.1.md").read_bytes(), snapshot)
        self.run_git("reset", "--hard", "HEAD")
        self.run_git("clean", "-fd")
        release.prepare(self.root, "v0.4.1")
        self.assertEqual((self.root / "release-notes/v0.4.1.md").read_bytes(), snapshot)

    def test_stable_versions_only(self):
        for value in ["0.4.1rc1", "v1.2", "v01.2.3", "v1.2.3;echo", "-a"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                release.version_tuple(value)

    def test_no_release_tag_fails_closed(self):
        self.run_git("tag", "-d", "v0.4.0")
        with self.assertRaisesRegex(ValueError, "bootstrap"):
            release.plan(self.root)

    def test_unrelated_and_prerelease_tags_are_ignored(self):
        self.run_git("tag", "v99.0.0rc1")
        self.run_git("checkout", "-qb", "unmerged")
        (self.root / "other.txt").write_text("Unmerged")
        self.commit()
        self.run_git("tag", "v99.0.0")
        self.run_git("checkout", "-q", "-")
        self.feature()
        self.assertEqual(release.plan(self.root), ("prepare", "v0.4.1"))


if __name__ == "__main__":
    unittest.main()
