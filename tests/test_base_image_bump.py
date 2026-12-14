"""Exercise the complete adapter-to-Git bump flow without publication credentials."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from base_image_bump import adapter_command, bump

UBI_BUILDER = "registry.access.redhat.com/ubi9/ubi"
UBI_RUNTIME = "registry.access.redhat.com/ubi9/ubi-minimal"


def digest(value):
    return "sha256:" + value * 64


ADAPTER = '''#!{python}
import json, os, pathlib, sys
files = ["pins.json", "counter"]
pins = json.loads(pathlib.Path("pins.json").read_text())
if sys.argv[1] == "apply":
    pins = json.load(sys.stdin)["pins"]
    if not os.environ.get("IGNORE_APPLY"):
        pathlib.Path("pins.json").write_text(json.dumps(pins))
    pathlib.Path("counter").write_text(str(int(pathlib.Path("counter").read_text()) + 1))
    if os.environ.get("ROGUE_ADAPTER"):
        pathlib.Path("unauthorized").write_text("no")
if sys.argv[1] == "read" and os.environ.get("MUTATE_READ"):
    pathlib.Path("counter").write_text("99")
print(json.dumps({{"schema_version":1,"files":files,"pins":pins}}))
'''


class Registry:
    def __init__(self):
        self.listings = {}
        self.digests = {}

    def tags(self, repository):
        return self.listings[repository]

    def digest(self, repository, tag):
        return self.digests[repository, tag]

    def labels(self, repository, immutable):
        return {"upstream_ref": "supported", "upstream_repo": "https://github.com/3scale/apicast"}


class GitHub:
    def __init__(self):
        self.rows = []
        self.created = []

    def pulls(self, base):
        return [row for row in self.rows if row["base"]["ref"] == base]

    def ensure_labels(self, labels):
        if set(labels) - {"automated/base-image-bump", "do-not-merge/hold"}:
            raise AssertionError("unexpected dynamic label")

    def create(self, base, head, title, body):
        number = len(self.rows) + 1
        row = {"number": number, "html_url": f"https://example.test/pull/{number}",
               "head": {"ref": head, "repo": {"full_name": "example/producer"}},
               "base": {"ref": base, "repo": {"full_name": "example/producer"}},
               "user": {"login": "robot"}, "labels": [], "body": body}
        self.rows.append(row)
        self.created.append(head)
        return row

    def update(self, number, title, body):
        next(row for row in self.rows if row["number"] == number)["body"] = body

    def add_labels(self, number, labels):
        row = next(row for row in self.rows if row["number"] == number)
        existing = {label["name"] for label in row["labels"]}
        row["labels"] = [{"name": label} for label in existing | set(labels)]

    def close(self, number):
        raise AssertionError("independent current/held stream proposals must not supersede each other")


class BaseImageBumpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.remote = self.root / "remote.git"
        self.source.mkdir()
        self.environment = dict(os.environ, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.test",
                                GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.test",
                                GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.patch = patch.dict(os.environ, self.environment, clear=True)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.git("init", "--quiet", "--initial-branch=main")
        (self.source / "adapter").write_text(ADAPTER.format(python=sys.executable))
        (self.source / "adapter").chmod(0o755)
        (self.source / "counter").write_text("7")
        self.repo = "brew.example/apicast"
        self.pins = {"base": f"{self.repo}:1.26.0-87@{digest('a')}"}
        self.recipe = {"schema_version": 1, "producer": "producer", "source_paths": ["pins.json"],
                       "images": [], "updates": [{"id": "base", "stream": "3scale-2.16-stable",
                           "selector": {"type": "product-supported-stream", "repository": self.repo,
                                        "upstream_repo": "3scale/apicast", "branch": "3scale-2.16-stable"},
                           "adapter": "adapter", "files": ["pins.json", "counter"]}]}
        self.registry = Registry()
        self.registry.listings[self.repo] = ["1.26.0-87", "1.26.0-88"]
        self.registry.digests[self.repo, "1.26.0-87"] = digest("a")
        self.registry.digests[self.repo, "1.26.0-88"] = digest("b")
        self.github = GitHub()
        self.git("init", "--quiet", "--bare", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.commit_recipe()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.source, env=self.environment,
                              check=True, text=True, capture_output=True).stdout.strip()

    def commit_recipe(self):
        (self.source / "pins.json").write_text(json.dumps(self.pins))
        (self.source / "recipe.json").write_text(json.dumps(self.recipe))
        self.git("add", "adapter", "counter", "pins.json", "recipe.json")
        self.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "recipe")
        self.git("push", "--quiet", "origin", "main")

    def run_bump(self, update_id="base", **kwargs):
        return bump(self.source, "recipe.json", update_id, repository="example/producer",
                    robot="robot", robot_email="robot@example.test", registry=self.registry,
                    github=self.github, compare_ref=lambda *_: "ahead", **kwargs)

    def test_adapter_applies_only_pins_and_declared_counter_on_independent_branch(self):
        original = self.git("rev-parse", "HEAD")
        result = self.run_bump()
        proposal = result["proposals"][0]
        head = proposal["head"]
        self.assertEqual(result["status"], "updated")
        self.assertEqual(self.git("rev-parse", "HEAD"), original)
        self.assertEqual((self.source / "counter").read_text(), "7")
        changed = self.git("diff", "--name-only", "main", f"refs/remotes/origin/{head}").splitlines()
        self.assertEqual(set(changed), {"counter", "pins.json"})
        self.assertEqual(self.git("show", f"refs/remotes/origin/{head}:counter"), "8")
        selected = json.loads(self.git("show", f"refs/remotes/origin/{head}:pins.json"))
        self.assertIn(":1.26.0-88@", selected["base"])
        self.assertEqual(len(self.github.rows), 1)
        again = self.run_bump()
        self.assertEqual(again["proposals"][0]["number"], proposal["number"])
        self.assertEqual(len(self.github.rows), 1)

    def test_base_inputs_update_advances_the_line_and_refreshes_runtime_data(self):
        golang = "mirror.gcr.io/library/golang"
        runtime = "gcr.io/distroless/static"
        self.pins = {"builder": f"{golang}:1.26@{digest('a')}", "runtime": f"{runtime}:nonroot@{digest('e')}"}
        self.registry.listings[golang] = ["1.26", "1.26.9", "1.27.1"]
        self.registry.digests[golang, "1.26"] = digest("a")
        self.registry.digests[golang, "1.26.9"] = digest("b")
        self.registry.digests[golang, "1.27.1"] = digest("c")
        self.registry.listings[runtime] = ["nonroot"]
        self.registry.digests[runtime, "nonroot"] = digest("f")
        self.recipe["updates"][0].update(stream="1.26", selector={"type": "base-inputs", "pins": [
            {"pin": "builder", "repository": golang, "mode": "tag-line", "line": "1.26"},
            {"pin": "runtime", "repository": runtime, "mode": "floating-tag", "tag": "nonroot"}]})
        self.commit_recipe()
        proposal = self.run_bump()["proposals"][0]
        self.assertEqual(proposal["kind"], "bump")
        self.assertEqual(proposal["stream"], "1.26")
        self.assertFalse(proposal["held"])
        self.assertEqual(proposal["pins"], {"builder": f"{golang}:1.26.9@{digest('b')}",
                                           "runtime": f"{runtime}:nonroot@{digest('f')}"})
        selected = json.loads(self.git("show", f"refs/remotes/origin/{proposal['head']}:pins.json"))
        self.assertEqual(selected, proposal["pins"])
        self.assertEqual(len(self.github.rows), 1)
        # The proposal is reconciled in place until it merges: the base pins are unchanged.
        again = self.run_bump()
        self.assertEqual(again["proposals"][0]["number"], proposal["number"])
        self.assertEqual(len(self.github.rows), 1)

    def test_base_inputs_stream_must_match_the_declared_line(self):
        self.recipe["updates"][0].update(stream="1.27", selector={"type": "base-inputs", "pins": [
            {"pin": "builder", "repository": self.repo, "mode": "tag-line", "line": "1.26"}]})
        self.pins = {"builder": f"{self.repo}:1.26.9@{digest('a')}"}
        self.registry.listings[self.repo] = ["1.26.9"]
        self.registry.digests[self.repo, "1.26.9"] = digest("a")
        self.commit_recipe()
        with self.assertRaisesRegex(ValueError, "update.stream"):
            self.run_bump()

    def shared_adapter_recipe(self, **overrides):
        """Declare the shared recipe adapter; no per-repository adapter file exists."""
        update = {"id": "base-images", "stream": "1.26",
                  "selector": {"type": "base-inputs", "pins": [
                      {"pin": "builder", "repository": self.repo, "mode": "tag-line", "line": "1.26"}]},
                  "adapter": {"shared": "recipe-base-inputs", "recipe": "recipe.json",
                              "inputs": {"builder": "BUILDER_IMAGE"}},
                  "files": ["recipe.json"]}
        update.update(overrides)
        self.recipe = {"schema_version": 1, "producer": "acpm", "source_paths": ["pins.json"], "updates": [update],
                       "images": [{"variant": "acpm", "repository": "quay.io/example/acpm", "context": ".",
                                   "dockerfile": "Dockerfile", "platforms": ["linux/amd64"], "build_args": {},
                                   "base_inputs": {"BUILDER_IMAGE": self.pins["builder"]},
                                   "checks": [["true"]], "ownership": {"owner": "team-sre"}}]}
        self.commit_recipe()
        return update

    def test_shared_adapter_applies_selected_pins_without_consumer_code(self):
        self.pins = {"builder": f"{self.repo}:1.26@{digest('a')}"}
        self.registry.listings[self.repo] = ["1.26", "1.26.9"]
        self.registry.digests[self.repo, "1.26"] = digest("a")
        self.registry.digests[self.repo, "1.26.9"] = digest("b")
        self.shared_adapter_recipe()
        proposal = self.run_bump(update_id="base-images")["proposals"][0]
        self.assertEqual(proposal["pins"]["builder"], f"{self.repo}:1.26.9@{digest('b')}")
        selected = json.loads(self.git("show", f"refs/remotes/origin/{proposal['head']}:recipe.json"))
        self.assertEqual(selected["images"][0]["base_inputs"]["BUILDER_IMAGE"], proposal["pins"]["builder"])
        self.assertEqual(selected["images"][0]["base_inputs"], {"BUILDER_IMAGE": proposal["pins"]["builder"]})
        changed = self.git("diff", "--name-only", "main", f"refs/remotes/origin/{proposal['head']}").splitlines()
        self.assertEqual(set(changed), {"recipe.json"})
        self.assertFalse((self.source / ".github/scripts").exists())

    def two_image_recipe(self):
        """Two variants that share one base pin, as apicast-cloud-hosted does."""
        self.shared_adapter_recipe()
        second = json.loads(json.dumps(self.recipe["images"][0]))
        second["variant"] = "mapping-service"
        second["dockerfile"] = "mapping-service/Dockerfile"
        self.recipe["images"].append(second)
        adapter = self.recipe["updates"][0]["adapter"]
        adapter.pop("variant", None)
        adapter["all_images"] = True
        self.commit_recipe()

    def test_shared_adapter_all_images_moves_one_shared_pin(self):
        self.pins = {"builder": f"{self.repo}:1.26@{digest('a')}"}
        self.registry.listings[self.repo] = ["1.26", "1.26.9"]
        self.registry.digests[self.repo, "1.26"] = digest("a")
        self.registry.digests[self.repo, "1.26.9"] = digest("b")
        self.two_image_recipe()
        proposal = self.run_bump(update_id="base-images")["proposals"][0]
        selected = json.loads(self.git("show", f"refs/remotes/origin/{proposal['head']}:recipe.json"))
        self.assertEqual([image["base_inputs"]["BUILDER_IMAGE"] for image in selected["images"]],
                         [proposal["pins"]["builder"]] * 2)

    def test_shared_adapter_all_images_rejects_images_that_disagree(self):
        self.pins = {"builder": f"{self.repo}:1.26@{digest('a')}"}
        self.registry.listings[self.repo] = ["1.26"]
        self.registry.digests[self.repo, "1.26"] = digest("a")
        self.two_image_recipe()
        self.recipe["images"][1]["base_inputs"]["BUILDER_IMAGE"] = f"{self.repo}:1.26@{digest('b')}"
        self.commit_recipe()
        with self.assertRaisesRegex(ValueError, "disagree"):
            self.run_bump(update_id="base-images")

    def test_shared_adapter_declarations_are_validated_before_any_git_write(self):
        cases = [
            ({"shared": "unknown-adapter", "recipe": "recipe.json", "inputs": {"builder": "BUILDER_IMAGE"}},
             "supported shared adapter"),
            ({"shared": "recipe-base-inputs", "recipe": "pins.json", "inputs": {"builder": "BUILDER_IMAGE"}},
             "declared files"),
            ({"shared": "recipe-base-inputs", "recipe": "recipe.json", "inputs": {"runtime": "RUNTIME_IMAGE"}},
             "exactly the selector pins"),
            ({"shared": "recipe-base-inputs", "recipe": "recipe.json", "inputs": {"builder": "builder"}},
             "pin-to-INPUT_KEY"),
            ({"shared": "recipe-base-inputs", "recipe": "recipe.json", "inputs": {"builder": "BUILDER_IMAGE"},
              "script": "evil.sh"}, "unsupported fields"),
            ({"shared": "recipe-base-inputs", "recipe": "recipe.json", "inputs": {"builder": "BUILDER_IMAGE"},
              "all_images": "yes"}, "all_images"),
            ({"shared": "recipe-base-inputs", "recipe": "recipe.json", "variant": "acpm",
              "all_images": True, "inputs": {"builder": "BUILDER_IMAGE"}}, "excludes variant"),
        ]
        for adapter, message in cases:
            with self.subTest(adapter=adapter), self.assertRaisesRegex(ValueError, message):
                adapter_command(self.source, {"adapter": adapter, "files": ["recipe.json"],
                                              "selector": {"type": "base-inputs",
                                                           "pins": [{"pin": "builder"}]}})

    def test_distinct_update_ids_preserve_independent_prs_and_branches(self):
        first = self.recipe["updates"][0]
        first["id"] = "os_base"
        self.recipe["updates"].append(dict(first, id="os-base"))
        self.commit_recipe()
        first_result = self.run_bump(update_id="os_base")["proposals"][0]
        first_head = first_result["head"]
        first_commit = self.git("ls-remote", "origin", f"refs/heads/{first_head}")
        second_result = self.run_bump(update_id="os-base")["proposals"][0]
        self.assertNotEqual(first_head, second_result["head"])
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{first_head}"), first_commit)
        self.assertEqual(len(self.github.rows), 2)

    def test_target_bases_cannot_rewrite_each_others_pr_head(self):
        main = self.run_bump()["proposals"][0]
        main_ref = f"refs/heads/{main['head']}"
        original = self.git("ls-remote", "origin", main_ref)
        self.git("switch", "--quiet", "-c", "release")
        (self.source / "release-only").write_text("must not enter the main PR")
        self.git("add", "release-only")
        self.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "release-specific source")
        self.git("push", "--quiet", "origin", "release")
        self.git("switch", "--quiet", "main")
        release = self.run_bump(base_branch="release")["proposals"][0]
        self.assertEqual(self.git("ls-remote", "origin", main_ref), original)
        self.assertNotEqual(main["head"], release["head"])
        self.assertEqual({row["base"]["ref"] for row in self.github.rows}, {"main", "release"})

    def test_supported_branch_slugs_do_not_reuse_another_stream_pr(self):
        update = self.recipe["updates"][0]
        update["stream"] = update["selector"]["branch"] = "release/foo"
        self.commit_recipe()
        first = self.run_bump()["proposals"][0]
        first_ref = f"refs/heads/{first['head']}"
        original = self.git("ls-remote", "origin", first_ref)
        update["stream"] = update["selector"]["branch"] = "release-foo"
        self.commit_recipe()
        second = self.run_bump()["proposals"][0]
        self.assertNotEqual(first["head"], second["head"])
        self.assertEqual(self.git("ls-remote", "origin", first_ref), original)
        self.assertEqual(len(self.github.rows), 2)

    def test_dry_run_selects_without_apply_push_or_github(self):
        result = self.run_bump(dry_run=True)
        self.assertEqual(result["status"], "planned")
        self.assertEqual(self.github.created, [])
        self.assertEqual((self.source / "counter").read_text(), "7")
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/automation/*"), "")

    def test_rogue_adapter_and_lying_apply_never_push(self):
        for variable in ("ROGUE_ADAPTER", "IGNORE_APPLY", "MUTATE_READ"):
            with self.subTest(variable=variable), patch.dict(os.environ, {variable: "1"}):
                with self.assertRaises(ValueError):
                    self.run_bump()
                self.assertEqual(self.git("ls-remote", "origin", "refs/heads/automation/*"), "")
                self.assertEqual(self.github.created, [])
                self.assertEqual((self.source / "counter").read_text(), "7")

    def test_dirty_source_is_rejected_without_touching_user_change(self):
        (self.source / "counter").write_text("42")
        with self.assertRaisesRegex(ValueError, "clean source"):
            self.run_bump()
        self.assertEqual((self.source / "counter").read_text(), "42")

    def test_stream_mismatch_is_rejected(self):
        self.recipe["updates"][0]["stream"] = "other"
        self.commit_recipe()
        with self.assertRaisesRegex(ValueError, "update.stream"):
            self.run_bump()
        self.assertEqual(self.github.created, [])

    def test_fetching_advanced_base_uses_its_recipe_and_adapter_not_stale_checkout(self):
        original = self.git("rev-parse", "HEAD")
        peer = self.root / "peer"
        self.git("clone", "--quiet", "--branch", "main", str(self.remote), str(peer))
        recipe = json.loads((peer / "recipe.json").read_text())
        update = recipe["updates"][0]
        update["stream"] = "supported-new"
        update["selector"]["branch"] = "supported-new"
        update["adapter"] = "adapter-new"
        (peer / "recipe.json").write_text(json.dumps(recipe))
        (peer / "adapter").rename(peer / "adapter-new")
        (peer / "unrelated-new-main-file").write_text("preserve")
        for args in [("add", "adapter", "adapter-new", "recipe.json", "unrelated-new-main-file"),
                     ("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "advance base"),
                     ("push", "--quiet", "origin", "main")]:
            subprocess.run(["git", *args], cwd=peer, env=self.environment, check=True, capture_output=True)
        result = self.run_bump()
        proposal = result["proposals"][0]
        self.assertEqual(proposal["stream"], "supported-new")
        self.assertEqual(self.git("rev-parse", "HEAD"), original)
        remote = f"refs/remotes/origin/{proposal['head']}"
        self.assertEqual(self.git("show", f"{remote}:unrelated-new-main-file"), "preserve")
        self.assertEqual(self.git("show", f"{remote}:recipe.json"), json.dumps(recipe))

    def test_ignored_source_cache_does_not_block_clean_checkout(self):
        ignored = self.root / "ignore"
        ignored.write_text("cache")
        self.git("config", "core.excludesfile", str(ignored))
        (self.source / "cache").write_text("local")
        self.assertEqual(self.run_bump()["status"], "updated")
        self.assertEqual((self.source / "cache").read_text(), "local")

    def test_held_upgrade_does_not_starve_current_digest_fix(self):
        self.pins = {"builder": f"{UBI_BUILDER}:9.9@{digest('a')}",
                     "runtime": f"{UBI_RUNTIME}:9.9@{digest('a')}"}
        self.recipe["updates"][0].update(stream="9.9", selector={"type": "ubi-pair"})
        self.registry.listings[UBI_BUILDER] = ["9.9", "9.10", "10.0"]
        self.registry.listings[UBI_RUNTIME] = ["9.9", "9.10"]
        for repo in (UBI_BUILDER, UBI_RUNTIME):
            self.registry.digests[repo, "9.9"] = digest("b")
            self.registry.digests[repo, "9.10"] = digest("c")
        self.commit_recipe()
        result = self.run_bump()
        self.assertEqual([row["held"] for row in result["proposals"]], [False, True])
        self.assertEqual(len(self.github.rows), 2)
        first, held = self.github.rows
        self.assertNotIn("do-not-merge/hold", {label["name"] for label in first["labels"]})
        self.assertIn("do-not-merge/hold", {label["name"] for label in held["labels"]})
        # Repeated selection converges both independent branches, including held PR.
        self.run_bump()
        self.assertEqual(len(self.github.created), 2)
        for proposal in result["proposals"]:
            self.assertEqual(self.git("show", f"refs/remotes/origin/{proposal['head']}:counter"), "8")


if __name__ == "__main__":
    unittest.main()
