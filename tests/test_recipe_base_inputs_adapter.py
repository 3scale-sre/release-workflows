"""Exercise the shared recipe adapter contract without a consumer checkout."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/recipe_base_inputs_adapter.py"
INPUTS = {"builder": "BUILDER_IMAGE", "runtime": "RUNTIME_IMAGE"}
BUILDER = "mirror.gcr.io/library/golang:1.26@sha256:" + "a" * 64
RUNTIME = "gcr.io/distroless/static:nonroot@sha256:" + "e" * 64


def recipe(*images):
    return json.dumps({"schema_version": 1, "producer": "acpm", "source_paths": ["pkg"],
                       "images": list(images)}, indent=2) + "\n"


def image(variant, **base_inputs):
    return {"variant": variant, "repository": "quay.io/3scale-sre/acpm", "context": ".",
            "dockerfile": "Dockerfile", "platforms": ["linux/amd64"],
            "build_args": {}, "base_inputs": base_inputs, "checks": [["true"]],
            "ownership": {"runtime_profile": "scratch", "owner": "team-sre", "update_sources": ["x"]}}


class RecipeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "recipe.json"
        self.path.write_text(recipe(image("acpm", BUILDER_IMAGE=BUILDER, RUNTIME_IMAGE=RUNTIME)))

    def run_adapter(self, operation, *, pins=None, context=None, payload=None):
        environment = dict(os.environ, ADAPTER_CONTEXT=json.dumps(
            context if context is not None else {"recipe": "recipe.json", "inputs": INPUTS}))
        return subprocess.run([sys.executable, str(SCRIPT), operation], cwd=self.root, env=environment,
                              input=json.dumps(payload) if payload is not None else "",
                              check=True, text=True, capture_output=True).stdout

    def read(self, **kwargs):
        return json.loads(self.run_adapter("read", **kwargs))

    def test_read_reports_the_declared_pins_and_file(self):
        result = self.read()
        self.assertEqual(result, {"schema_version": 1, "files": ["recipe.json"],
                                  "pins": {"builder": BUILDER, "runtime": RUNTIME}})

    def test_apply_rewrites_exactly_one_line_per_changed_input(self):
        builder = BUILDER.replace(":1.26@", ":1.26.12@").replace("a" * 64, "b" * 64)
        before = self.path.read_text()
        self.run_adapter("apply", payload={"schema_version": 1, "pins": {"builder": builder, "runtime": RUNTIME}})
        after = self.path.read_text()
        changed = [(old, new) for old, new in zip(before.splitlines(), after.splitlines()) if old != new]
        self.assertEqual(len(before.splitlines()), len(after.splitlines()))
        self.assertEqual(len(changed), 1)
        self.assertIn('"BUILDER_IMAGE": "' + builder + '"', after)
        self.assertEqual(self.read()["pins"], {"builder": builder, "runtime": RUNTIME})

    def test_variant_selects_one_image_when_the_recipe_declares_several(self):
        self.path.write_text(recipe(image("toolbox", BUILDER_IMAGE=BUILDER),
                                    image("ci", BUILDER_IMAGE=BUILDER.replace(":1.26@", ":1.25@"))))
        with self.assertRaisesRegex(subprocess.CalledProcessError, ""):
            self.read()
        context = {"recipe": "recipe.json", "inputs": {"builder": "BUILDER_IMAGE"}, "variant": "ci"}
        self.assertEqual(self.read(context=context)["pins"]["builder"], BUILDER.replace(":1.26@", ":1.25@"))

    def test_unknown_variant_and_missing_input_fail_loudly(self):
        cases = [({"recipe": "recipe.json", "inputs": INPUTS, "variant": "missing"}, "variant"),
                 ({"recipe": "recipe.json", "inputs": {"builder": "BASE_IMAGE"}}, "missing")]
        for context, message in cases:
            with self.subTest(context=context), self.assertRaises(subprocess.CalledProcessError) as error:
                self.run_adapter("read", context=context)
            self.assertIn(message, error.exception.stderr)

    def test_noncanonical_or_unknown_pin_is_refused(self):
        self.path.write_text(self.path.read_text().replace('"BUILDER_IMAGE": "', '"BUILDER_IMAGE" : "'))
        newer = BUILDER.replace(":1.26@", ":1.26.12@").replace("a" * 64, "b" * 64)
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.run_adapter("apply", payload={"schema_version": 1, "pins": {"builder": newer, "runtime": RUNTIME}})
        self.assertIn("canonical form", error.exception.stderr)
        self.path.write_text(recipe(image("acpm", BUILDER_IMAGE=BUILDER, RUNTIME_IMAGE=RUNTIME)))
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.run_adapter("apply", payload={"schema_version": 1, "pins": {"builder": BUILDER}})
        self.assertIn("selected pins must be exactly", error.exception.stderr)

    def test_absent_context_is_an_error_not_a_default(self):
        environment = dict(os.environ)
        environment.pop("ADAPTER_CONTEXT", None)
        with self.assertRaises(subprocess.CalledProcessError) as error:
            subprocess.run([sys.executable, str(SCRIPT), "read"], cwd=self.root, env=environment,
                           check=True, text=True, capture_output=True)
        self.assertIn("ADAPTER_CONTEXT is required", error.exception.stderr)


if __name__ == "__main__":
    unittest.main()
