"""Image delivery behavior with real Git history and simulated external Docker/registry."""

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from image_release import (LABEL_PREFIX, Publisher, candidate_order, candidate_tag,
                           changed_paths, main)


class MemoryRegistry:
    def __init__(self):
        self.images = {}
        self.inspections = []
        self.failure = None

    def inspect(self, reference):
        self.inspections.append(reference)
        if self.failure:
            raise self.failure
        return copy.deepcopy(self.images.get(reference))


class DockerBoundary:
    """The simulated daemon retains exactly what was loaded, checked, and pushed."""
    def __init__(self, registry):
        self.registry = registry
        self.loaded = {}
        self.builds = []
        self.pushes = []
        self.checked = []
        self.fail_check_variant = None
        self.fail_push_variant = None
        self.after_build = None
        self.after_push = None

    def execute(self, command, *, environment=None):
        if command[:3] == ["docker", "buildx", "build"]:
            reference = command[command.index("--tag") + 1]
            platforms = command[command.index("--platform") + 1].split(",")
            labels = dict(command[index + 1].split("=", 1)
                          for index, value in enumerate(command) if value == "--label")
            arguments = dict(command[index + 1].split("=", 1)
                             for index, value in enumerate(command) if value == "--build-arg")
            # The daemon's content digest includes effective inputs, not an arbitrary counter.
            content = {"platforms": {platform: labels for platform in platforms},
                       "arguments": arguments}
            digest = "sha256:" + hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
            self.loaded[reference] = {"digest": digest, "platforms": content["platforms"]}
            self.builds.append(reference)
            if self.after_build:
                self.after_build(reference)
            return
        if command == ["fixture-check"]:
            reference, platform = environment["IMAGE_REF"], environment["PLATFORM"]
            loaded = self.loaded[reference]
            labels = loaded["platforms"][platform]
            if environment["VARIANT"] == self.fail_check_variant:
                raise RuntimeError("injected consumer check failure")
            if environment["SOURCE_SHA"] != labels["org.opencontainers.image.revision"]:
                raise AssertionError("check is not using the actual loaded source")
            if not Path(environment["RECIPE_PATH"]).is_file():
                raise AssertionError("check recipe path is unavailable")
            self.checked.append((reference, platform, loaded["digest"]))
            return
        if command[:2] == ["docker", "push"]:
            reference = command[2]
            loaded = self.loaded[reference]
            variant = next(iter(loaded["platforms"].values()))[LABEL_PREFIX + "variant"]
            if variant == self.fail_push_variant:
                raise RuntimeError("injected registry publication failure")
            for platform in loaded["platforms"]:
                if (reference, platform, loaded["digest"]) not in self.checked:
                    raise AssertionError("attempted publication of unchecked image content")
            self.registry.images[reference] = copy.deepcopy(loaded)
            self.pushes.append(reference)
            if self.after_push:
                self.after_push(reference)
            return
        raise AssertionError(f"unexpected external command: {command}")


class ImageReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Image Fixture")
        self.git("config", "user.email", "fixture@example.test")
        (self.source / "src").mkdir()
        (self.source / "src/payload").write_text("one\n")
        (self.source / "Dockerfile").write_text("ARG BASE\nFROM ${BASE}\nCOPY src /src\n")
        (self.source / "deployment-pin").write_text("old-image\n")
        (self.source / "product-base-pin").write_text("base-one\n")
        (self.source / "publication-caller").write_text("caller-one\n")
        (self.source / "check-helper").write_text("check-one\n")
        self.recipe = {
            "schema_version": 1, "producer": "fixture-app",
            "source_paths": ["src", "product-base-pin", "publication-caller", "check-helper"],
            "images": [self.image("normal"), self.image("fips")],
            "updates": [{"id": "deployment", "stream": "normal", "selector": {},
                         "adapter": "check-helper", "files": ["deployment-pin"]}],
        }
        self.write_recipe()
        self.base = self.commit("initial")
        (self.source / "src/payload").write_text("two\n")
        self.sha = self.commit("source change")
        self.registry = MemoryRegistry()
        self.docker = DockerBoundary(self.registry)

    def image(self, variant):
        return {"variant": variant, "repository": "registry.example/team/app", "context": ".",
                "dockerfile": "Dockerfile", "platforms": ["linux/amd64", "linux/arm64"],
                "build_args": {"MODE": variant},
                "base_inputs": {"BASE": "registry.example/base/runtime@sha256:" + "a" * 64},
                "checks": [["fixture-check"]],
                "ownership": {"runtime_profile": "minimal", "owner": "team",
                              "update_sources": ["base"]}}

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.source), *args], check=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return result.stdout.decode().strip()

    def commit(self, message):
        self.git("add", "--all")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def write_recipe(self):
        (self.source / "images.json").write_text(json.dumps(self.recipe, sort_keys=True))

    def publisher(self, **overrides):
        arguments = dict(source=self.source, recipe="images.json", source_sha=self.sha,
                         change_base_sha=self.base, implementation_ref="b" * 40,
                         build_number="12", run_id="123", repository="owner/app", registry=self.registry)
        arguments.update(overrides)
        publisher = Publisher(**arguments)
        publisher.execute = self.docker.execute
        return publisher

    def seed(self, publisher, index=0, **changes):
        image = publisher.recipe["images"][index]
        reference = image["repository"] + ":" + candidate_tag(image["variant"], "12", self.sha)
        value = {"digest": "sha256:" + ("a" if index == 0 else "b") * 64,
                 "platforms": {platform: publisher.labels(image) for platform in image["platforms"]}}
        value.update(changes)
        self.registry.images[reference] = value
        return reference

    def test_publishes_complete_pair_from_same_checked_loaded_images(self):
        result = self.publisher().run()
        self.assertTrue(result["complete"])
        self.assertEqual(result["status"], "published")
        self.assertEqual(len(result["images"]), 2)
        self.assertEqual(set(self.registry.images), {image["reference"] for image in result["images"]})
        self.assertEqual(len(self.docker.builds), 2)
        self.assertEqual(len(self.docker.checked), 4)
        for image in result["images"]:
            stored = self.registry.images[image["reference"]]
            self.assertEqual(image["digest"], stored["digest"])
            self.assertFalse(image["reused"])
            for labels in stored["platforms"].values():
                self.assertEqual(labels[LABEL_PREFIX + "base-inputs"],
                                 json.dumps(self.recipe["images"][0]["base_inputs"],
                                            sort_keys=True, separators=(",", ":")))
                self.assertEqual(labels["org.opencontainers.image.revision"], self.sha)

    def test_partial_pair_retry_preserves_first_digest_without_rebuilding_it(self):
        self.docker.fail_push_variant = "fips"
        with self.assertRaisesRegex(RuntimeError, "publication failure"):
            self.publisher().run()
        self.assertEqual(len(self.registry.images), 1)
        first_reference, first_content = next(iter(self.registry.images.items()))
        first_digest = first_content["digest"]
        self.docker.fail_push_variant = None
        result = self.publisher().run()
        self.assertTrue(result["complete"])
        self.assertEqual(self.registry.images[first_reference]["digest"], first_digest)
        self.assertEqual(self.docker.builds.count(first_reference), 1)
        self.assertEqual(self.docker.pushes.count(first_reference), 1)
        self.assertTrue(result["images"][0]["reused"])

    def test_workflow_attempt_does_not_change_candidate_identity_or_republish(self):
        with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="1"):
            first = self.publisher().run()
        published = copy.deepcopy(self.registry.images)
        with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2"):
            retry = self.publisher().run()
        self.assertEqual(self.registry.images, published)
        self.assertEqual([image["digest"] for image in first["images"]],
                         [image["digest"] for image in retry["images"]])
        self.assertTrue(all(image["reused"] for image in retry["images"]))
        self.assertEqual(len(self.docker.builds), 2)
        self.assertEqual(len(self.docker.pushes), 2)

    def test_platform_alias_can_resume_a_buildkit_normalized_candidate(self):
        self.recipe["images"][0]["platforms"] = ["linux/amd64", "linux/arm64/v8"]
        self.write_recipe()
        self.sha = self.commit("explicit default arm64 variant")
        publisher = self.publisher()
        reference = self.seed(publisher)
        platforms = self.registry.images[reference]["platforms"]
        platforms["linux/arm64"] = platforms.pop("linux/arm64/v8")
        result = publisher.run()
        self.assertTrue(result["complete"])
        self.assertTrue(result["images"][0]["reused"])
        self.assertNotIn(reference, self.docker.builds)

    def test_platform_alias_duplicates_are_not_two_required_outputs(self):
        self.recipe["images"][0]["platforms"] = ["linux/arm64", "linux/arm64/v8"]
        self.write_recipe()
        with self.assertRaisesRegex(ValueError, "unique"):
            self.publisher()

    def test_all_existing_outputs_are_validated_before_any_build(self):
        publisher = self.publisher()
        reference = self.seed(publisher, index=1)
        for labels in self.registry.images[reference]["platforms"].values():
            labels[LABEL_PREFIX + "run-id"] = "different-run"
        original = copy.deepcopy(self.registry.images)
        with self.assertRaisesRegex(RuntimeError, "conflicting provenance"):
            publisher.run()
        self.assertEqual(self.registry.images, original)
        self.assertFalse(self.docker.builds)
        self.assertFalse(self.docker.pushes)

    def test_missing_label_and_wrong_platform_each_fail_without_overwrite(self):
        for defect in ("label", "platform"):
            with self.subTest(defect=defect):
                self.registry.images.clear()
                publisher = self.publisher()
                reference = self.seed(publisher)
                if defect == "label":
                    for labels in self.registry.images[reference]["platforms"].values():
                        del labels["org.opencontainers.image.revision"]
                else:
                    del self.registry.images[reference]["platforms"]["linux/arm64"]
                original = copy.deepcopy(self.registry.images)
                with self.assertRaises(RuntimeError):
                    publisher.run()
                self.assertEqual(self.registry.images, original)
                self.assertFalse(self.docker.builds)

    def test_registry_outage_is_not_treated_as_missing(self):
        self.registry.failure = RuntimeError("registry unavailable")
        with self.assertRaisesRegex(RuntimeError, "registry unavailable"):
            self.publisher().run()
        self.assertFalse(self.docker.builds)
        self.assertFalse(self.docker.pushes)

    def test_conflict_appearing_during_checks_is_not_overwritten(self):
        publisher = self.publisher()
        def conflict(reference):
            self.registry.images[reference] = {"digest": "sha256:" + "f" * 64,
                                               "platforms": {"linux/amd64": {}}}
        self.docker.after_build = conflict
        with self.assertRaisesRegex(RuntimeError, "platforms"):
            publisher.run()
        self.assertFalse(self.docker.pushes)

    def test_check_cannot_change_source_before_publication_or_the_next_output(self):
        def mutate_source(reference):
            (self.source / "src/payload").write_text("changed by the consumer check\n")
        self.docker.after_build = mutate_source
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            self.publisher().run()
        self.assertFalse(self.registry.images)
        self.assertFalse(self.docker.pushes)
        self.assertEqual(len(self.docker.builds), 1)

    def test_changed_or_missing_member_at_completion_fails(self):
        first = []
        def remove_first(reference):
            if first:
                del self.registry.images[first[0]]
            else:
                first.append(reference)
        self.docker.after_push = remove_first
        with self.assertRaisesRegex(RuntimeError, "changed/disappeared"):
            self.publisher().run()

    def test_unrelated_pin_only_change_is_unchanged_but_mixed_change_publishes(self):
        previous = self.sha
        (self.source / "deployment-pin").write_text("new-image\n")
        self.sha = self.commit("deployment pin only")
        result = self.publisher(change_base_sha=previous).run()
        self.assertEqual(result["status"], "unchanged")
        self.assertFalse(self.registry.inspections)
        self.assertFalse(self.docker.builds)
        (self.source / "src/payload").write_text("three\n")
        self.sha = self.commit("mixed source")
        result = self.publisher(change_base_sha=previous).run()
        self.assertTrue(result["complete"])
        self.assertEqual(result["changed_paths"], ["src/payload"])

    def test_build_context_and_dockerfile_specific_ignore_changes_are_relevant(self):
        for path in (".dockerignore", "Dockerfile.dockerignore"):
            with self.subTest(path=path):
                previous = self.sha
                (self.source / path).write_text("excluded-file\n")
                self.sha = self.commit("add build ignore " + path)
                result = self.publisher(change_base_sha=previous, check_inputs=True).run()
                self.assertEqual(result["changed_paths"], [path])
                self.assertEqual(result["status"], "planned")
        self.assertFalse(self.registry.inspections)

    def test_recipe_product_base_and_explicit_helpers_are_relevant(self):
        for path in ("images.json", "Dockerfile", "product-base-pin", "publication-caller", "check-helper"):
            with self.subTest(path=path):
                previous = self.sha
                target = self.source / path
                target.write_text(target.read_text() + "\n")
                self.sha = self.commit("change " + path)
                result = self.publisher(change_base_sha=previous, check_inputs=True).run()
                self.assertEqual(result["status"], "planned")
                self.assertEqual(result["changed_paths"], [path])
        self.assertFalse(self.registry.inspections)

    def test_rename_out_of_inputs_and_deletion_both_trigger(self):
        previous = self.sha
        self.git("mv", "src/payload", "renamed-payload")
        self.sha = self.commit("rename outside tracked inputs")
        self.assertEqual(changed_paths(self.source, previous, self.sha), {"src/payload", "renamed-payload"})
        self.assertEqual(self.publisher(change_base_sha=previous, check_inputs=True).run()["changed_paths"],
                         ["src/payload"])
        previous = self.sha
        (self.source / "product-base-pin").unlink()
        self.sha = self.commit("remove product base input")
        self.assertEqual(self.publisher(change_base_sha=previous, check_inputs=True).run()["changed_paths"],
                         ["product-base-pin"])

    def test_rename_into_inputs_triggers_and_diff_spans_full_range(self):
        previous = self.sha
        (self.source / "external").write_text("external\n")
        self.commit("unrelated intermediate")
        self.git("mv", "external", "src/external")
        self.sha = self.commit("move into source")
        self.assertEqual(self.publisher(change_base_sha=previous, check_inputs=True).run()["changed_paths"],
                         ["src/external"])
        # Compare the original base, not only the immediately preceding commit.
        self.assertIn("src/payload", self.publisher(check_inputs=True).run()["changed_paths"])

    def test_source_globs_match_recursive_inputs_without_broadening_single_star(self):
        self.recipe["source_paths"] = ["src/**", "tools/*.lock"]
        self.write_recipe()
        self.sha = self.commit("glob inputs")
        previous = self.sha
        (self.source / "src/deep").mkdir()
        (self.source / "src/deep/new.py").write_text("deep source\n")
        self.sha = self.commit("nested source")
        self.assertEqual(self.publisher(change_base_sha=previous, check_inputs=True).run()["changed_paths"],
                         ["src/deep/new.py"])
        previous = self.sha
        (self.source / "tools/nested").mkdir(parents=True)
        (self.source / "tools/nested/input.lock").write_text("not a direct child\n")
        self.sha = self.commit("unrelated nested lock")
        self.assertEqual(self.publisher(change_base_sha=previous, check_inputs=True).run()["status"],
                         "unchanged")
        previous = self.sha
        (self.source / "tools/input.lock").write_text("direct child\n")
        self.sha = self.commit("direct lock")
        self.assertEqual(self.publisher(change_base_sha=previous, check_inputs=True).run()["changed_paths"],
                         ["tools/input.lock"])

    def test_dirty_tracked_and_nonignored_untracked_source_fail_before_registry(self):
        payload = self.source / "src/payload"
        original = payload.read_text()
        payload.write_text("uncommitted source\n")
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            self.publisher().run()
        payload.write_text(original)
        untracked = self.source / "new-source"
        untracked.write_text("untracked source\n")
        with self.assertRaisesRegex(RuntimeError, "must be clean"):
            self.publisher(check_inputs=True).run()
        self.assertFalse(self.registry.inspections)

    def test_ignored_build_cache_does_not_change_source_identity(self):
        (self.source / ".gitignore").write_text("cache/\n")
        self.sha = self.commit("ignore cache")
        (self.source / "cache").mkdir()
        (self.source / "cache/object").write_text("ignored build cache")
        self.assertTrue(self.publisher().run()["complete"])

    def test_moving_implementation_ref_and_empty_update_ownership_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "40-character commit SHA"):
            self.publisher(implementation_ref="main")
        self.recipe["images"][0]["ownership"]["update_sources"] = []
        self.write_recipe()
        with self.assertRaisesRegex(ValueError, "ownership"):
            self.publisher()

    def test_head_source_mismatch_fails_before_registry_access(self):
        with self.assertRaisesRegex(RuntimeError, "HEAD"):
            self.publisher(source_sha=self.base).run()
        self.assertFalse(self.registry.inspections)

    def test_missing_history_fails_even_when_forced(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.publisher(change_base_sha="f" * 40, force_rebuild=True).run()
        self.assertFalse(self.registry.inspections)

    def test_empty_base_requires_force_and_force_builds_unchanged_source(self):
        with self.assertRaises(ValueError):
            self.publisher(change_base_sha="").run()
        result = self.publisher(change_base_sha="", force_rebuild=True).run()
        self.assertTrue(result["complete"])
        self.assertEqual(len(self.registry.images), 2)

    def test_dry_run_inspects_but_never_builds_or_claims_completion(self):
        result = self.publisher(dry_run=True).run()
        self.assertEqual(result["status"], "planned")
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["images"]), 2)
        self.assertTrue(all(image["digest"] is None for image in result["images"]))
        self.assertFalse(self.docker.builds)

    def test_check_inputs_never_contacts_registry_or_docker(self):
        self.registry.failure = AssertionError("must not inspect")
        result = self.publisher(check_inputs=True).run()
        self.assertEqual(result["status"], "planned")
        self.assertEqual(result["images"], [])
        self.assertFalse(result["complete"])
        self.assertFalse(self.docker.builds)

    def test_numeric_candidate_family_ordering_and_stable_identity(self):
        tags = [candidate_tag("fips", number, self.sha) for number in (100, 9, 12)]
        self.assertEqual([candidate_order(tag)[1] for tag in sorted(tags, key=candidate_order)], [9, 12, 100])
        self.assertEqual(candidate_tag("fips", "12", self.sha), f"fips-ci-12-{self.sha[:12]}")
        for number in ("0", "012", "x"):
            with self.assertRaises(ValueError):
                candidate_tag("fips", number, self.sha)

    def cli_arguments(self):
        return ["--source", str(self.source), "--recipe", "images.json", "--source-sha", self.sha,
                "--change-base-sha", self.base, "--implementation-ref", "b" * 40,
                "--build-number", "12", "--run-id", "123"]

    def test_failed_checks_do_not_write_complete_result_or_github_output(self):
        output = self.root / "result.json"
        github_output = self.root / "github-output"
        self.docker.fail_check_variant = "normal"
        boundary = self.docker
        def execute(publisher, command, *, environment=None):
            return boundary.execute(command, environment=environment)
        with patch("image_release.Registry", return_value=self.registry), \
                patch.object(Publisher, "execute", execute), \
                patch.dict(os.environ, GITHUB_REPOSITORY="owner/app", GITHUB_OUTPUT=str(github_output)):
            with self.assertRaisesRegex(RuntimeError, "consumer check failure"):
                main(self.cli_arguments() + ["--output", str(output)])
        self.assertFalse(output.exists())
        self.assertFalse(github_output.exists())
        self.assertFalse(self.registry.images)


    def test_partial_publication_failure_has_no_complete_cli_result(self):
        output = self.root / "result.json"
        github_output = self.root / "github-output"
        self.docker.fail_push_variant = "fips"
        boundary = self.docker
        def execute(publisher, command, *, environment=None):
            return boundary.execute(command, environment=environment)
        with patch("image_release.Registry", return_value=self.registry), \
                patch.object(Publisher, "execute", execute), \
                patch.dict(os.environ, GITHUB_REPOSITORY="owner/app", GITHUB_OUTPUT=str(github_output)):
            with self.assertRaisesRegex(RuntimeError, "publication failure"):
                main(self.cli_arguments() + ["--output", str(output)])
        self.assertFalse(output.exists())
        self.assertFalse(github_output.exists())
        self.assertEqual(len(self.registry.images), 1)

    def test_invalid_mutable_base_and_duplicate_variants_are_rejected(self):
        self.recipe["images"][0]["base_inputs"]["BASE"] = "registry.example/base:latest"
        self.write_recipe()
        with self.assertRaisesRegex(ValueError, "digest-pinned"):
            self.publisher()
        self.recipe["images"][0] = self.image("fips")
        self.write_recipe()
        with self.assertRaisesRegex(ValueError, "unique lowercase"):
            self.publisher()


if __name__ == "__main__":
    unittest.main()
