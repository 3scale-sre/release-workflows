"""Exercise the generated-source gate and repair patches using real local Git."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from generated_check import repair_patch, verify_generated


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "generated_check.py"


class GeneratedCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "operator"
        self.source.mkdir()
        self.environment = dict(
            os.environ,
            GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.com",
            GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.com",
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        )
        self.git("init", "--quiet")
        self.write("Makefile", ".PHONY: verify-generated\nverify-generated:\n\t@true\n")
        self.write(".gitignore", "ignored/\n")
        self.write("generated.txt", "original\n")
        self.write("deleted.txt", "delete me\n")
        self.write("generated.bin", b"\x00original\xff")
        self.git("add", ".")
        self.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "fixture")
        self.patch_path = self.root / "artifacts" / "repair.patch"

    def git(self, *arguments, source=None):
        return subprocess.run(
            ["git", *arguments], cwd=source or self.source, env=self.environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        ).stdout

    def write(self, name, content):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())

    def apply_patch(self):
        destination = self.root / "repaired"
        self.git("clone", "--quiet", str(self.source), str(destination))
        self.git("apply", str(self.patch_path), source=destination)
        return destination

    def test_clean_generation_passes_and_emits_empty_patch(self):
        self.assertEqual(verify_generated(self.source, self.patch_path), 0)
        self.assertEqual(self.patch_path.read_bytes(), b"")

    def test_patch_applies_tracked_edits_deletion_and_new_binary_file(self):
        self.write("generated.txt", "regenerated\n")
        self.write("generated.bin", b"\x00regenerated\xfe")
        (self.source / "deleted.txt").unlink()
        self.write("new generated.bin", b"\x00new file\xff")
        self.write("ignored/tool-cache", "do not include\n")

        self.assertNotEqual(verify_generated(self.source, self.patch_path), 0)
        repaired = self.apply_patch()
        for name in ("generated.txt", "generated.bin", "new generated.bin"):
            self.assertEqual((repaired / name).read_bytes(), (self.source / name).read_bytes())
        self.assertFalse((repaired / "deleted.txt").exists())
        self.assertFalse((repaired / "ignored").exists())
        self.assertIn(b"GIT binary patch", self.patch_path.read_bytes())

    def test_staged_changes_are_included_and_real_index_is_unchanged(self):
        self.write("generated.txt", "staged generation\n")
        self.write("staged-new.txt", "staged new source\n")
        (self.source / "deleted.txt").unlink()
        self.git("add", "--all")
        self.write("generated.bin", b"\x00unstaged generation\xfe")
        index_path = self.source / ".git" / "index"
        index_before = index_path.read_bytes()

        self.assertNotEqual(verify_generated(self.source, self.patch_path), 0)
        self.assertEqual(index_path.read_bytes(), index_before)
        repaired = self.apply_patch()
        for name in ("generated.txt", "staged-new.txt", "generated.bin"):
            self.assertEqual((repaired / name).read_bytes(), (self.source / name).read_bytes())
        self.assertFalse((repaired / "deleted.txt").exists())

    def test_final_working_tree_wins_over_different_staged_content(self):
        self.write("generated.txt", "intermediate staged output\n")
        self.git("add", "generated.txt")
        self.write("generated.txt", "final generated output\n")
        index_path = self.source / ".git" / "index"
        index_before = index_path.read_bytes()

        self.patch_path.parent.mkdir()
        self.patch_path.write_bytes(repair_patch(self.source))
        self.assertEqual(index_path.read_bytes(), index_before)
        repaired = self.apply_patch()
        self.assertEqual((repaired / "generated.txt").read_text(), "final generated output\n")

    def test_patch_applies_despite_repository_diff_display_settings(self):
        self.git("config", "color.ui", "always")
        self.git("config", "diff.noprefix", "true")
        self.write("generated.txt", "regenerated\n")

        self.assertNotEqual(verify_generated(self.source, self.patch_path), 0)
        repaired = self.apply_patch()
        self.assertEqual((repaired / "generated.txt").read_text(), "regenerated\n")

    def install_generation_target(self, recipe):
        self.write("Makefile", ".PHONY: verify-generated\nverify-generated:\n" + recipe)
        self.git("add", "Makefile")
        self.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "generation recipe")

    def run_check(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--source", str(self.source),
             "--patch", str(self.patch_path)],
            env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def test_regeneration_failure_with_no_changes_is_not_green(self):
        self.install_generation_target("\t@exit 23\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 2)  # GNU make's failing-target status.
        self.assertEqual(self.patch_path.read_bytes(), b"")

    def test_regeneration_failure_retains_partial_repair_and_failing_status(self):
        self.install_generation_target(
            "\t@printf 'partial output\\n' > generated.txt\n"
            "\t@printf 'new partial output\\n' > new.txt\n"
            "\t@exit 23\n"
        )
        result = self.run_check()
        self.assertEqual(result.returncode, 2)
        repaired = self.apply_patch()
        self.assertEqual((repaired / "generated.txt").read_text(), "partial output\n")
        self.assertEqual((repaired / "new.txt").read_text(), "new partial output\n")


if __name__ == "__main__":
    unittest.main()
