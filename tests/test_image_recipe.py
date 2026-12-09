"""Repository boundaries for shared image and pin adapters."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from image_recipe import load_recipe, safe_path


class RecipeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "source"
        self.root.mkdir()
        self.recipe = {"schema_version": 1, "producer": "gateway", "source_paths": ["src/**"],
                       "images": [], "updates": []}

    def test_external_recipe_symlink_is_not_read(self):
        outside = self.root.parent / "outside.json"
        outside.write_text(json.dumps(self.recipe))
        (self.root / "recipe.json").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "escapes"):
            load_recipe(self.root, "recipe.json")

    def test_adapter_path_cannot_escape_through_parent_or_symlink(self):
        (self.root / "external").symlink_to(self.root.parent, target_is_directory=True)
        for path in ("../target", "external/target", str(self.root.parent / "target")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                safe_path(self.root, path)

    def test_git_metadata_and_ambiguous_path_separators_are_not_writable(self):
        for path in (".git/config", "nested/.git/config", "pins\nother.yaml", "..\\target"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                safe_path(self.root, path)

    def test_recipe_cannot_select_an_outside_build_input(self):
        self.recipe["source_paths"] = ["../credentials/**"]
        (self.root / "recipe.json").write_text(json.dumps(self.recipe))
        with self.assertRaises(ValueError):
            load_recipe(self.root, "recipe.json")


if __name__ == "__main__":
    unittest.main()
