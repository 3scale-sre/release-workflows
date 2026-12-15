"""Synthetic mapped promotion behavior; requires Git, Mike Farah yq v4 and kubectl."""

import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import promotion_writer as writer

FIXTURES = Path(__file__).resolve().parent / "fixtures/promotion"
TARGETS = writer.load_targets(FIXTURES / "targets.json")
DOCUMENTS = {name: json.dumps(value) + "\n" for name, value in json.loads((FIXTURES / "documents.json").read_text()).items()}
DIGEST = "sha256:" + "a" * 64


class PromotionWriterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.repo = self.directory / "repo"
        self.repo.mkdir()
        self.targets = copy.deepcopy(TARGETS)
        self.mapping = self.directory / "targets.json"
        self.mapping.write_text(json.dumps({"version": 1, "targets": self.targets}))
        self.environment = dict(os.environ, HOME=str(self.directory), GIT_CONFIG_GLOBAL=str(self.directory / "gitconfig"),
                                GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        for name in tuple(self.environment):
            if name.startswith("GIT_") and name not in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"):
                self.environment.pop(name)
        self.environment.update({name: "" for name in (*writer.CANDIDATE_ANNOTATIONS.values(), *writer.OPTIONAL_ANNOTATIONS.values(), "IMAGE_NAME", "IMAGE_TAG", "IMAGE_REFERENCE")})
        self.environment_patch = patch.dict(os.environ, self.environment, clear=True)
        self.environment_patch.start()
        self.addCleanup(self.environment_patch.stop)
        self.git("init", "--quiet", "-b", "release/2026")
        self.git("config", "user.name", "Promotion fixture")
        self.git("config", "user.email", "promotion@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", os.devnull)
        self.save(DOCUMENTS)
        self.commit("Initial synthetic environments")
        self.origin = self.directory / "origin.git"
        self.git("init", "--quiet", "--bare", str(self.origin))
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "origin", "release/2026")
        self.git("remote", "set-url", "origin", "https://github.com/widget-company/environment-config.git")
        self.git("config", f"url.{self.origin}.insteadOf", "https://github.com/widget-company/environment-config.git")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, text=True, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", message)

    def target(self, environment="preview", component="service"):
        return writer.resolve_target(self.targets, environment, component)

    def documents(self, target):
        return {file["path"]: (self.repo / file["path"]).read_text() for file in target["files"]}

    def save(self, documents):
        for name, text in documents.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def candidate(self, tag="v2.0.0"):
        return {"IMAGE_NAME": self.target()["image_name"], "IMAGE_TAG": tag, "IMAGE_DIGEST": DIGEST,
                "IMAGE_BUILD_DATE": "2026-12-09T01:02:03Z", "IMAGE_URL": "https://example.invalid/build",
                "IMAGE_UPSTREAM_COMMIT_URL": "https://example.invalid/commit/abc"}

    def reconcile(self, component="service", *, environment="preview", action="candidate", revision="HEAD", candidate=None):
        args = argparse.Namespace(mapping=str(self.mapping), repository_dir=str(self.repo), environment=environment,
                                  component=component, action=action, source_environment="preview", source_revision=revision)
        with patch.dict(os.environ, candidate or {}):
            writer.reconcile(args)
        paths = [file["path"] for file in writer.resolve_target(self.targets, environment, component)["files"]]
        return paths, "yes" if self.git("diff", "--name-only", "--", *paths) else "no"

    def test_dual_structured_blocks_preserve_environment_and_render(self):
        target = self.target()
        file = target["files"][0]
        before = writer.yq_values(self.documents(target)[file["path"]], ".")[0]
        paths, updated = self.reconcile(candidate=self.candidate())
        self.assertEqual((paths, updated), ([file["path"]], "yes"))
        root, images = writer.inspect_file((self.repo / file["path"]).read_text(), file)
        self.assertEqual([image["tag"] for image in images], ["v2.0.0", "v2.0.0"])
        self.assertTrue(all(image["name"] == target["image_name"] for image in images))
        self.assertTrue(all("pullSecretName" not in image for image in images))
        for field in ("replicas", "resources", "environment"):
            self.assertEqual(root["spec"][field], before["spec"][field])
        self.assertEqual(root["metadata"]["annotations"]["owner.example/team"], "platform")
        self.assertEqual(root["metadata"]["annotations"]["build.example/image-digest"], DIGEST)
        render = self.directory / "render"
        render.mkdir()
        resource = copy.deepcopy(before)
        resource["spec"]["replicas"] = 37
        (render / "resource.json").write_text(json.dumps(resource))
        (render / "image.json").write_text((self.repo / file["path"]).read_text())
        (render / "kustomization.yaml").write_text("resources:\n- resource.json\npatches:\n- path: image.json\n")
        result = subprocess.run(["kubectl", "kustomize", str(render)], text=True, check=True, capture_output=True)
        rendered = writer.yq_values(result.stdout, ".")[0]
        self.assertEqual(rendered["spec"]["primary"]["image"]["tag"], "v2.0.0")
        self.assertEqual(rendered["spec"]["environment"], before["spec"]["environment"])

    def test_reference_updates_all_files_and_preserves_unrelated_patch(self):
        target = self.target(component="proxy")
        reference = target["image_name"] + "@" + DIGEST
        paths, updated = self.reconcile("proxy", candidate={"IMAGE_REFERENCE": reference})
        self.assertEqual(paths, [file["path"] for file in target["files"]])
        self.assertEqual(updated, "yes")
        values = []
        for file in target["files"]:
            root, selected = writer.inspect_file((self.repo / file["path"]).read_text(), file)
            values.extend(selected)
            if isinstance(root, list):
                self.assertEqual(root[-1], {"op": "replace", "path": "/spec/unrelated", "value": "preserve"})
        self.assertEqual(values, [reference] * 3)

    def test_exact_registry_and_explicit_legacy_names_only(self):
        target = self.target(component="proxy")
        documents = self.documents(target)
        candidate = {"IMAGE_REFERENCE": target["image_name"] + "@" + DIGEST}
        writer.candidate_documents(target, documents, candidate)
        for reference in ("attacker.invalid/team/proxy:v1", target["image_name"] + ".evil:v1", target["image_name"] + ":tag;touch injected"):
            file = target["files"][0]
            changed = dict(documents)
            changed[file["path"]] = writer.rewrite(documents[file["path"]], [(".spec.image", reference)])
            with self.subTest(reference=reference), self.assertRaisesRegex(ValueError, "registry identity"):
                writer.candidate_documents(target, changed, candidate)
        del target["accepted_image_names"][1:]
        with self.assertRaisesRegex(ValueError, "registry identity"):
            writer.candidate_documents(target, documents, candidate)

    def test_candidate_cannot_use_legacy_or_forged_registry(self):
        target = self.target(component="proxy")
        for reference in (target["accepted_image_names"][1] + "@" + DIGEST, target["image_name"] + ":latest"):
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                writer.candidate_documents(target, self.documents(target), {"IMAGE_REFERENCE": reference})
        with self.assertRaisesRegex(ValueError, "registry identity"):
            writer.candidate_documents(self.target(), self.documents(self.target()), {"IMAGE_NAME": "attacker.invalid/image", "IMAGE_TAG": "latest"})

    def test_production_uses_source_selectors_and_preserves_target_settings(self):
        source, target = self.target(), self.target("production")
        snapshots = writer.candidate_documents(source, self.documents(source), self.candidate())
        result = writer.promoted_documents(target, source, self.documents(target), snapshots)
        file = target["files"][0]
        root, images = writer.inspect_file(result[file["path"]], file)
        self.assertEqual(root["spec"]["replicas"], 5)
        self.assertEqual(root["spec"]["environment"], [{"name": "ENVIRONMENT", "value": "production"}])
        self.assertTrue(all(image["pullSecretName"] == "registry-access" for image in images))
        self.assertEqual(root["metadata"]["annotations"]["release.example/image-digest"], DIGEST)
        self.assertEqual(root["metadata"]["annotations"]["release.example/image-vcs-ref"], "old")
        self.assertNotIn("build.example/image-digest", root["metadata"]["annotations"])
        for file in source["files"]:
            snapshots[file["path"]] = writer.rewrite(snapshots[file["path"]], [], [source["annotation_fields"]["image-vcs-ref"]])
        result = writer.promoted_documents(target, source, self.documents(target), snapshots)
        root = writer.yq_values(result[target["files"][0]["path"]], ".")[0]
        self.assertNotIn("release.example/image-vcs-ref", root["metadata"]["annotations"])

    def test_structured_legacy_source_is_explicit_and_untrusted_registry_is_rejected(self):
        source, target = self.target(), self.target("production")
        snapshots = self.documents(source)
        source_file = source["files"][0]
        for field in source_file["fields"]:
            snapshots[source_file["path"]] = writer.rewrite(
                snapshots[source_file["path"]], [(field + ".name", source["accepted_image_names"][1])])
        result = writer.promoted_documents(target, source, self.documents(target), snapshots)
        _, images = writer.inspect_file(result[target["files"][0]["path"]], target["files"][0])
        self.assertTrue(all(image["name"] == target["image_name"] and image["tag"] == "v1.0.0" for image in images))
        snapshots[source_file["path"]] = writer.rewrite(
            snapshots[source_file["path"]], [(source_file["fields"][0] + ".name", "attacker.invalid/other")])
        with self.assertRaisesRegex(ValueError, "registry identity"):
            writer.promoted_documents(target, source, self.documents(target), snapshots)


    def test_selected_revision_is_snapshotted_before_fetching_fresh_base(self):
        source, target = self.target(component="proxy"), self.target("production", "proxy")
        self.git("switch", "-c", "reviewed-candidate")
        reference = source["image_name"] + "@" + DIGEST
        self.save(writer.candidate_documents(source, self.documents(source), {"IMAGE_REFERENCE": reference}))
        self.commit("Selected candidate")
        revision = self.git("rev-parse", "HEAD")
        self.git("switch", "release/2026")
        self.save(writer.candidate_documents(source, self.documents(source), {"IMAGE_REFERENCE": source["image_name"] + "@sha256:" + "b" * 64}))
        path = self.repo / target["files"][0]["path"]
        path.write_text(writer.rewrite(path.read_text(), [(".spec.replicas", 7)]))
        self.commit("New base candidate and production setting")
        self.git("push", "origin", "release/2026")
        self.git("switch", "reviewed-candidate")
        self.reconcile("proxy", environment="production", action="promote", revision=revision)
        self.assertEqual(self.git("branch", "--show-current"), target["branch"])
        for file in target["files"]:
            _, values = writer.inspect_file((self.repo / file["path"]).read_text(), file)
            self.assertTrue(all(value == reference for value in values))
        self.assertEqual(writer.yq_values(path.read_text(), ".spec.replicas"), [7])

    def test_existing_robot_branch_is_not_the_candidate_base(self):
        target = self.target()
        path = self.repo / target["files"][0]["path"]
        self.git("switch", "-c", target["branch"])
        path.write_text(writer.rewrite(path.read_text(), [(".spec.replicas", 99)]))
        self.commit("Old proposal")
        self.git("push", "origin", target["branch"])
        self.git("switch", "release/2026")
        path.write_text(writer.rewrite(path.read_text(), [(".spec.replicas", 11)]))
        self.commit("New base settings")
        self.git("push", "origin", "release/2026")
        self.git("switch", target["branch"])
        self.reconcile(candidate=self.candidate())
        self.assertEqual(writer.yq_values(path.read_text(), ".spec.replicas"), [11])

    def test_already_desired_and_missing_candidate_return_complete_allowlist(self):
        target = self.target()
        paths, updated = self.reconcile()
        self.assertEqual((paths, updated), ([file["path"] for file in target["files"]], "no"))
        self.save(writer.candidate_documents(target, self.documents(target), self.candidate()))
        self.commit("Already desired")
        self.git("push", "origin", "HEAD:release/2026")
        self.assertEqual(self.reconcile(candidate=self.candidate())[1], "no")

    def test_semver_order_rejects_equal_and_older_across_both_blocks(self):
        target = self.target()
        target["tag_order"] = "semver"
        documents = self.documents(target)
        for tag in ("v0.9.9", "v1.0.0"):
            with self.subTest(tag=tag):
                self.assertEqual(writer.candidate_documents(target, documents, self.candidate(tag)), documents)
        self.assertNotEqual(writer.candidate_documents(target, documents, self.candidate()), documents)

    def test_semver_equal_tag_ignores_new_annotations(self):
        target = self.target()
        target["tag_order"] = "semver"
        documents = self.documents(target)
        candidate = self.candidate("v1.0.0") | {"IMAGE_DIGEST": "sha256:" + "a" * 64}
        self.assertEqual(writer.candidate_documents(target, documents, candidate), documents)

    def test_optional_base_image_annotation_is_written_only_when_declared_and_present(self):
        field = '.metadata.annotations."build.example/image-base-image"'
        documents = self.documents(self.target())
        candidate = self.candidate() | {"IMAGE_BASE_IMAGE": "IMAGE=1.26.0-89"}

        # Opt-in: a target that does not declare the selector never gets the annotation,
        # even when the candidate carries the value.
        plain = writer.candidate_documents(self.target(), documents, candidate)
        # yq v4 emits [] or [null] for an absent optional key depending on the version.
        self.assertIn(writer.yq_values(plain[self.target()["files"][0]["path"]], field), ([], [None]))

        self.targets["preview/service"]["annotation_fields"]["image-base-image"] = field
        declared = self.target()
        written = writer.candidate_documents(declared, documents, candidate)
        self.assertEqual(writer.yq_values(written[declared["files"][0]["path"]], field), ["IMAGE=1.26.0-89"])

        # Absent from the candidate: a value already in the manifest is left alone.
        path = declared["files"][0]["path"]
        seeded = json.loads(documents[path])
        seeded["metadata"].setdefault("annotations", {})["build.example/image-base-image"] = "IMAGE=stale"
        kept = writer.candidate_documents(declared, {path: json.dumps(seeded) + "\n"}, self.candidate())
        self.assertEqual(writer.yq_values(kept[path], field), ["IMAGE=stale"])

    def test_source_target_annotation_mismatch_is_rejected(self):
        self.targets["production/service"]["annotation_fields"]["image-base-image"] = '.metadata.annotations."build.example/image-base-image"'
        with self.assertRaisesRegex(ValueError, "source/target annotation mismatch"):
            writer.resolve_target(self.targets, "production", "service")

    def test_annotations_and_source_metadata_are_data_not_scripts(self):
        payload = '$(touch injected); `touch injected`; " | load("/etc/passwd")'
        candidate = self.candidate()
        candidate["IMAGE_URL"] = payload
        source, target = self.target(), self.target("production")
        snapshots = writer.candidate_documents(source, self.documents(source), candidate)
        result = writer.promoted_documents(target, source, self.documents(target), snapshots)
        self.assertEqual(writer.yq_values(result[target["files"][0]["path"]], target["annotation_fields"]["image-url"]), [payload])
        self.assertFalse((self.repo / "injected").exists())
        for revision in ("HEAD; touch injected", "--output=injected"):
            with self.subTest(revision=revision), self.assertRaises(subprocess.CalledProcessError):
                self.reconcile(environment="production", action="promote", revision=revision)
        self.assertFalse((self.repo / "injected").exists())

    def test_unreviewed_target_production_candidate_dirty_tree_and_origin_fail(self):
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            writer.resolve_target(self.targets, "preview", "../../other")
        with self.assertRaisesRegex(ValueError, "human promotion"):
            self.reconcile(environment="production", candidate=self.candidate())
        path = self.repo / self.target()["files"][0]["path"]
        original = path.read_text()
        path.write_text(original + "\n")
        with self.assertRaisesRegex(ValueError, "clean tracked"):
            self.reconcile(candidate=self.candidate())
        path.write_text(original)
        self.git("remote", "set-url", "origin", "https://github.com/attacker/environment-config.git")
        with self.assertRaisesRegex(ValueError, "origin"):
            self.reconcile(candidate=self.candidate())

    def test_malformed_shapes_and_duplicate_patch_matches_fail_closed(self):
        target = self.target()
        file = target["files"][0]
        text = self.documents(target)[file["path"]]
        for changed in (writer.rewrite(text, [], [".spec.secondary.image"]), text + "\n---\n" + text,
                        writer.rewrite(text, [(".kind", "WrongKind")]), writer.rewrite(text, [(".metadata.name", "wrong")]),
                        writer.rewrite(text, [(".metadata.annotations", [])])):
            with self.subTest(text=changed), self.assertRaises(ValueError):
                writer.inspect_file(changed, file)
        target = self.target(component="proxy")
        file = target["files"][1]
        array = json.loads(self.documents(target)[file["path"]])
        array.append(array[0])
        with self.assertRaisesRegex(ValueError, "expected one value"):
            writer.inspect_file(json.dumps(array), file)

    def test_symlink_mapping_cannot_escape_repository(self):
        target = self.target()
        path = self.repo / target["files"][0]["path"]
        original = path.read_text()
        outside = self.directory / "outside.json"
        outside.write_text(original)
        path.unlink()
        path.symlink_to(outside)
        self.commit("Forbidden symlink")
        self.git("push", "origin", "release/2026")
        with self.assertRaisesRegex(ValueError, "escape|symlink"):
            self.reconcile(candidate=self.candidate())
        self.assertEqual(outside.read_text(), original)


class KustomizeImageMappingTests(unittest.TestCase):
    """`images:` entries in a Kustomization: tag and digest are one unit."""

    NAME = "quay.io/3scale-sre/github-webhook-relay"
    DOCUMENT = json.dumps({
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "images": [
            {"name": NAME, "newTag": "sha-7d51329a3715",
             "digest": "sha256:" + "b" * 64},
            {"name": "quay.io/other/image", "newTag": "v1"},
        ],
    }) + "\n"

    def target(self, **overrides):
        target = {
            "repository": "widget-company/test-infra", "base": "main",
            "branch": "promotion/pro-base/relay", "environment": "pro-base", "component": "relay",
            "labels": [], "annotation_fields": {},
            "files": [{
                "path": "manifests/prow/github-webhook-relay/kustomization.yaml",
                "kind": "kustomize-image", "resource_kind": None, "resource_name": None,
                "fields": [f'.images[] | select(.name == "{self.NAME}")'],
            }],
            "image_name": self.NAME, "accepted_image_names": [self.NAME], "tag_order": "none",
        }
        target.update(overrides)
        return target

    def write(self, candidate):
        target = writer.validate_target(self.target(), "pro-base", "relay")
        path = target["files"][0]["path"]
        rendered = writer.candidate_documents(target, {path: self.DOCUMENT}, candidate)
        return json.loads(rendered[path])

    def test_tag_and_digest_are_written_together(self):
        digest = "sha256:" + "c" * 64
        document = self.write({"IMAGE_TAG": "relay-ci-7-abc123def456", "IMAGE_DIGEST": digest})
        entries = {entry["name"]: entry for entry in document["images"]}
        self.assertEqual(entries[self.NAME]["newTag"], "relay-ci-7-abc123def456")
        self.assertEqual(entries[self.NAME]["digest"], digest)
        self.assertEqual(entries["quay.io/other/image"], {"name": "quay.io/other/image", "newTag": "v1"})

    def test_a_candidate_without_identity_leaves_the_file_untouched(self):
        target = writer.validate_target(self.target(), "pro-base", "relay")
        path = target["files"][0]["path"]
        self.assertEqual(writer.candidate_documents(target, {path: self.DOCUMENT}, {}), {path: self.DOCUMENT})

    def test_a_tag_without_a_digest_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            self.write({"IMAGE_TAG": "relay-ci-7-abc123def456"})

    def test_the_selector_must_name_the_reviewed_image(self):
        target = self.target()
        target["files"][0]["fields"] = ['.images[] | select(.name == "quay.io/other/image")']
        with self.assertRaisesRegex(ValueError, "kustomize-image selector"):
            writer.validate_target(target, "pro-base", "relay")


class PromotionMappingTests(unittest.TestCase):
    def test_nonconsumer_repository_paths_and_custom_branches_are_supported(self):
        target = writer.resolve_target(TARGETS, "preview", "service")
        self.assertEqual(target["repository"], "widget-company/environment-config")
        self.assertEqual(target["base"], "release/2026")
        self.assertEqual(target["branch"], "promotion/preview/service")
        self.assertTrue(target["files"][0]["path"].startswith("environments/"))

    def test_invalid_finite_mapping_shapes(self):
        mutations = [lambda t: t.update(repository="invalid"), lambda t: t.update(base="--upload-pack=bad"),
                     lambda t: t.update(branch=t["base"]), lambda t: t.update(accepted_image_names=[]),
                     lambda t: t.update(accepted_image_names=["attacker.invalid/other"]),
                     lambda t: t.update(tag_order="script"), lambda t: t.update(labels="automatic"), lambda t: t.update(annotation_fields={}),
                     lambda t: t["files"][0].update(fields=[]), lambda t: t["files"][0].update(kind="copy"),
                     lambda t: t["files"][0].update(path="../outside"), lambda t: t["files"][0].update(path=".git/config"),
                     lambda t: t["files"][0].update(path="/tmp/outside"), lambda t: t["files"][0].update(path="./bad"),
                     lambda t: t["files"][0].update(path=[]), lambda t: t["files"][0].update(fields=[".spec.image | load(\"/etc/passwd\")"]),
                     lambda t: t["files"][0].update(fields=[".metadata.annotations"]),
                     lambda t: t["annotation_fields"].update({"image-url": ".spec.image"}),
                     lambda t: t["annotation_fields"].update({"image-not-declared": ".spec.image"}),
                     lambda t: t.update(files=t["files"] * 2)]
        for mutate in mutations:
            targets = copy.deepcopy(TARGETS)
            mutate(targets["preview/service"])
            with self.subTest(mutation=mutate), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                writer.resolve_target(targets, "preview", "service")

    def test_scalar_pin_writes_only_the_tag_and_keeps_the_document_shape(self):
        target = copy.deepcopy(TARGETS["preview/pins"])
        document = DOCUMENTS["environments/preview/pins.yaml"]
        rendered = writer.candidate_documents(
            writer.validate_target(target, "preview", "pins"),
            {"environments/preview/pins.yaml": document},
            {"IMAGE_NAME": target["image_name"], "IMAGE_TAG": "v1.1.0"})
        result = json.loads(rendered["environments/preview/pins.yaml"])
        self.assertEqual(result["data"], {"service-tag": "v1.1.0", "unrelated": "keep-me"})
        self.assertEqual(result["kind"], "ConfigMap")
        self.assertEqual(result["metadata"]["name"], "pipeline-pins")

    def test_scalar_pin_honours_semver_ordering(self):
        target = copy.deepcopy(TARGETS["preview/pins"])
        document = DOCUMENTS["environments/preview/pins.yaml"]
        documents = {"environments/preview/pins.yaml": document}
        for tag, expected in (("v1.0.0", "v1.0.0"), ("v0.9.0", "v1.0.0"), ("v1.1.0", "v1.1.0")):
            with self.subTest(tag=tag):
                rendered = writer.candidate_documents(
                    writer.validate_target(target, "preview", "pins"), documents,
                    {"IMAGE_NAME": target["image_name"], "IMAGE_TAG": tag})
                self.assertEqual(json.loads(rendered["environments/preview/pins.yaml"])["data"]["service-tag"], expected)

    def test_scalar_reference_mode_requires_a_digest_pinned_reviewed_image(self):
        target = copy.deepcopy(TARGETS["preview/pins"])
        target["files"][0]["value"] = "reference"
        target["files"][0]["fields"] = [".data.service-tag"]
        target = writer.validate_target(target, "preview", "pins")
        text = json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "pipeline-pins"},
                           "data": {"service-tag": target["image_name"] + "@" + DIGEST}}) + "\n"
        rendered = writer.candidate_documents(target, {"environments/preview/pins.yaml": text},
                                             {"IMAGE_REFERENCE": target["image_name"] + "@" + DIGEST})
        self.assertEqual(json.loads(rendered["environments/preview/pins.yaml"])["data"]["service-tag"],
                         target["image_name"] + "@" + DIGEST)
        with self.assertRaisesRegex(ValueError, "digest pinned reference"):
            writer.candidate_documents(target, {"environments/preview/pins.yaml": text},
                                       {"IMAGE_REFERENCE": "docker.io/attacker/x@" + DIGEST})

    def test_scalar_shapes_are_validated(self):
        cases = [
            (lambda f: f.pop("value"), "requires value to be tag or reference"),
            (lambda f: f.update(value="auto"), "requires value to be tag or reference"),
            (lambda f: f.update(resource_kind=None, resource_name=None), "scalar references"),
            (lambda f: f.update(fields=[".metadata.name"]), "resource spec or data"),
          ]
        for mutate, message in cases:
            target = copy.deepcopy(TARGETS["preview/pins"])
            mutate(target["files"][0])
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                writer.validate_target(target, "preview", "pins")
        structured = copy.deepcopy(TARGETS["preview/service"])
        structured["files"][0]["value"] = "tag"
        with self.assertRaisesRegex(ValueError, "only the scalar writer"):
            writer.validate_target(structured, "preview", "service")

    def test_scalar_pin_copies_a_reviewed_source_value(self):
        target = writer.validate_target(copy.deepcopy(TARGETS["preview/pins"]), "preview", "pins")
        source = copy.deepcopy(target)
        snapshot = json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "pipeline-pins"},
                               "data": {"service-tag": "v1.2.0", "unrelated": "keep-me"}}) + "\n"
        rendered = writer.promoted_documents(
            target, source,
            {"environments/preview/pins.yaml": DOCUMENTS["environments/preview/pins.yaml"]},
            {"environments/preview/pins.yaml": snapshot})
        result = json.loads(rendered["environments/preview/pins.yaml"])
        self.assertEqual(result["data"], {"service-tag": "v1.2.0", "unrelated": "keep-me"})

    def test_suspended_must_be_a_boolean(self):
        for value in ("true", "yes", 1, 0, None, []):
            targets = copy.deepcopy(TARGETS)
            targets["preview/service"]["suspended"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "suspended must be a boolean"):
                writer.resolve_target(targets, "preview", "service")
        targets = copy.deepcopy(TARGETS)
        self.assertIs(writer.resolve_target(targets, "preview", "service")["suspended"], False)
        targets["preview/service"]["suspended"] = True
        self.assertIs(writer.resolve_target(targets, "preview", "service")["suspended"], True)

    def test_production_source_mapping_is_validated(self):
        for change in (lambda targets: targets["production/service"].update(source_target="missing/service"),
                       lambda targets: targets["preview/service"].update(repository="other/config"),
                       lambda targets: targets["preview/service"].update(component="wrong"),
                       lambda targets: targets["preview/service"]["files"][0].update(fields=[".spec.primary.image"]),
                       lambda targets: targets["preview/service"].update(source_target="production/service")):
            targets = copy.deepcopy(TARGETS)
            change(targets)
            with self.subTest(change=change), self.assertRaises(ValueError):
                writer.resolve_target(targets, "production", "service")

    def test_valid_but_incompatible_production_shape_is_rejected(self):
        targets = copy.deepcopy(TARGETS)
        targets["preview/service"]["files"][0].update(fields=[".spec.primary.image"])
        with self.assertRaisesRegex(ValueError, "shape"):
            writer.resolve_target(targets, "production", "service")

    def test_mapping_schema_and_required_cli_mapping(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "mapping.json"
            for config in ([], {"version": True, "targets": {}}, {"version": 2, "targets": {}}, {"version": 1, "targets": []}):
                path.write_text(json.dumps(config))
                with self.subTest(config=config), self.assertRaises(ValueError):
                    writer.load_targets(path)
        with patch.object(sys, "argv", ["promotion_writer.py", "candidate"]), self.assertRaises(SystemExit) as error:
            writer.main()
        self.assertEqual(error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
