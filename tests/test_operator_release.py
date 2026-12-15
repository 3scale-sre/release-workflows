"""Offline release recovery tests using real Git repositories and Make stages."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from operator_release import Publisher, next_version, version_key


# This program runs through real Make recipes in each checked-out release source.
# Published bodies contain source data and the generated digest-pinned OLM graph.
FIXTURE_PROGRAM = r'''
import hashlib
import json
import os
from pathlib import Path
import sys

stage, version, channel, operator, bundle, catalog_image = sys.argv[1:]
root = Path(os.environ["FIXTURE_REGISTRY"])
root.mkdir(parents=True, exist_ok=True)
with (root / "events.jsonl").open("a") as events:
    events.write(json.dumps({"stage": stage, "version": version}) + "\n")
build = Path(".fixture-build")
build.mkdir(exist_ok=True)
package = "marin3r"
# Real consumer generators locate source via the process PWD, not just cwd.
source_payload = (Path(os.environ["PWD"]) / "payload.txt").read_text()
dockerfile = "FROM scratch\nLABEL release.version=" + json.dumps(version) + "\n# " + source_payload

def image(role):
    if role == "catalog" and catalog_image:
        return catalog_image
    suffix = "" if role == "operator" else "-" + role
    return "quay.io/3scale-sre/" + package + suffix + ":v" + version

if stage == "release-prepare":
    Path("release-version").write_text(version + "\n")
    Path("bundle.Dockerfile").write_text(dockerfile)
elif stage == "release-check":
    assert Path("release-version").read_text().strip() == version
    assert source_payload.strip()
elif stage == "release-bundle":
    assert "@sha256:" in operator
    Path("bundle.Dockerfile").write_text(dockerfile)
    directory = Path("bundle")
    directory.mkdir(exist_ok=True)
    (directory / "bundle.json").write_text(json.dumps({"version": version, "operator": operator,
                                                     "source": source_payload}))
elif stage == "release-bundle-validate":
    content = json.loads(Path("bundle/bundle.json").read_text())
    assert content["version"] == version
    assert "@sha256:" in content["operator"]
elif stage == "release-catalog":
    assert "@sha256:" in bundle
    directory = Path("catalog") / package
    graph_path = directory / "graph.json"
    graph = json.loads(graph_path.read_text())
    entry = {"version": version, "channel": channel, "bundle": bundle,
             "replaces": graph["entries"][-1]["version"]}
    graph["entries"].append(entry)
    graph_path.write_text(json.dumps(graph, sort_keys=True))
    objects = directory / "objects"
    objects.mkdir(exist_ok=True)
    (objects / (package + ".v" + version + ".clusterserviceversion.yaml")).write_text(json.dumps(entry))
elif stage.endswith("-build"):
    role = stage[len("release-"):-len("-build")]
    content = {"role": role, "version": version, "channel": channel,
               "source": source_payload}
    if role == "bundle":
        assert Path("bundle.Dockerfile").read_text() == dockerfile
        content["bundle"] = json.loads(Path("bundle/bundle.json").read_text())
    if role == "catalog":
        content["graph"] = json.loads((Path("catalog") / package / "graph.json").read_text())
        # A rebuilt image on a different base has different layers, so the catalog
        # artifact must depend on the Dockerfile that produced it.
        content["base"] = Path("catalog.Dockerfile").read_text()
    (build / (role + ".json")).write_text(json.dumps(content, sort_keys=True))
elif stage.endswith("-push"):
    role = stage[len("release-"):-len("-push")]
    body = (build / (role + ".json")).read_text()
    name = image(role)
    destination = root / (hashlib.sha256(name.encode()).hexdigest() + ".json")
    # Any retry that tries to push an existing immutable image is a hard failure.
    with destination.open("x") as output:
        json.dump({"image": name, "body": body}, output)
else:
    raise RuntimeError("unknown fixture stage: " + stage)
'''


class InjectedCrash(RuntimeError):
    pass


class ArtifactRegistry:
    """Content-addressed registry shared with the real Make push fixture."""

    def __init__(self, directory):
        self.directory = directory
        self.fail_reads = None
        self.before_promote = None
        self.promotions = []
        self.github_releases = {}
        self.fail_github = False

    def path(self, image):
        return self.directory / (hashlib.sha256(image.encode()).hexdigest() + ".json")

    def artifact(self, image):
        return json.loads(self.path(image).read_text())

    def digest(self, image):
        if self.fail_reads is not None:
            raise self.fail_reads
        if not self.path(image).exists():
            return None
        return "sha256:" + hashlib.sha256(self.artifact(image)["body"].encode()).hexdigest()

    def content(self, image):
        return json.loads(self.artifact(image)["body"])

    def promote(self, image, digest):
        if self.before_promote:
            self.before_promote(image, digest)
        if self.digest(image) != digest:
            raise RuntimeError("cannot promote different immutable contents")
        latest = image.rsplit(":", 1)[0] + ":latest"
        self.path(latest).write_text(json.dumps(self.artifact(image)))
        self.promotions.append((image, digest))

    def seed(self, image, content):
        self.path(image).write_text(json.dumps({"image": image, "body": json.dumps(content, sort_keys=True)}))


class OfflinePublisher(Publisher):
    """Replace only GitHub publication and expose crash injection at checkpoints."""

    def __init__(self, *args, fail_phase=None, fail_after_phase=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_phase = fail_phase
        self.fail_after_phase = fail_after_phase
        self.environment["FIXTURE_REGISTRY"] = str(self.registry.directory)
        self.environment["GIT_CONFIG_GLOBAL"] = os.devnull
        self.environment["GIT_CONFIG_NOSYSTEM"] = "1"
        self.environment["GIT_TERMINAL_PROMPT"] = "0"

    def checkpoint(self, record, phase):
        if phase == self.fail_phase:
            raise InjectedCrash("interrupted before " + phase + " checkpoint")
        commit = super().checkpoint(record, phase)
        if phase == self.fail_after_phase:
            raise InjectedCrash("interrupted after " + phase + " checkpoint")
        return commit

    def publish_release(self, record):
        tag = "v" + record["version"]
        self.ensure_tag(tag, record["snapshot"])
        if record["channel"] == "stable":
            self.ensure_tag("api/" + tag, record["snapshot"])
        if self.registry.fail_github:
            raise InjectedCrash("GitHub publication unavailable")
        release = {"snapshot": record["snapshot"], "source": record["source"],
                   "prerelease": record["channel"] == "alpha"}
        existing = self.registry.github_releases.setdefault(tag, release)
        if existing != release:
            raise RuntimeError("GitHub release changed")


class VersionTests(unittest.TestCase):
    def test_release_line_boundaries(self):
        cases = [
            ("1.4.0", "alpha", "1.4.1-alpha.1"),
            ("1.4.1-alpha.1", "alpha", "1.4.1-alpha.2"),
            ("1.4.1-alpha.9", "alpha", "1.4.1-alpha.10"),
            ("1.4.1-alpha.12", "stable-patch", "1.4.1"),
            ("1.4.1", "stable-patch", "1.4.2"),
            ("1.4.9-alpha.2", "stable-minor", "1.5.0"),
            ("1.4.9", "stable-minor", "1.5.0"),
            ("1.9.9", "stable-minor", "1.10.0"),
            ("1.4.1-alpha.1", "stable-minor", "1.5.0"),
        ]
        for current, mode, expected in cases:
            with self.subTest(current=current, mode=mode):
                self.assertEqual(next_version(current, mode), expected)

    def test_stable_override_selects_exact_line(self):
        for mode in ("stable-patch", "stable-minor"):
            with self.subTest(mode=mode):
                self.assertEqual(next_version("1.4.1-alpha.3", mode, "2.3.4"), "2.3.4")

    def test_stable_override_cannot_reuse_or_move_behind_current_release(self):
        for mode in ("stable-patch", "stable-minor"):
            for current, override in (("1.4.0", "1.4.0"), ("1.4.0", "1.3.9"),
                                      ("1.4.1-alpha.3", "1.4.0"), ("2.0.0", "1.99.99")):
                with self.subTest(mode=mode, current=current, override=override):
                    with self.assertRaises(ValueError):
                        next_version(current, mode, override)
        self.assertEqual(next_version("1.4.1-alpha.3", "stable-patch", "1.4.1"), "1.4.1")

    def test_invalid_versions_modes_and_overrides_fail(self):
        for value in ("v1.2.3", "1.2", "1.2.3-beta.1", "1.2.3-alpha.x", "1.2.3\n"):
            with self.subTest(version=value):
                with self.assertRaises(ValueError):
                    version_key(value)
        for override in ("1.5", "1.5.0-alpha.1", "v1.5.0"):
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    next_version("1.4.0", "stable-patch", override)
        with self.assertRaises(ValueError):
            next_version("1.4.0", "alpha", "1.5.0")
        with self.assertRaises(ValueError):
            next_version("1.4.0", "unknown")

    def test_numeric_version_order_handles_alpha_and_stable(self):
        ordered = ["1.4.1-alpha.2", "1.4.1-alpha.10", "1.4.1", "1.4.2-alpha.1", "1.5.0"]
        self.assertEqual(sorted(reversed(ordered), key=version_key), ordered)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="operator-release-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.remote = self.root / "remote.git"
        self.author = self.root / "author"
        self.registry = ArtifactRegistry(self.root / "registry")
        self.registry.directory.mkdir()
        self.sequence = 0
        self.git(self.root, "init", "--bare", "--initial-branch=main", str(self.remote))
        self.git(self.root, "clone", str(self.remote), str(self.author))
        self.git(self.author, "config", "user.name", "Release fixture")
        self.git(self.author, "config", "user.email", "fixture@example.invalid")
        self.git(self.author, "config", "commit.gpgsign", "false")
        targets = " ".join(("release-prepare", "release-check", "release-operator-build",
                            "release-operator-push", "release-bundle", "release-bundle-validate",
                            "release-bundle-build", "release-bundle-push", "release-catalog",
                            "release-catalog-build", "release-catalog-push"))
        (self.author / "Makefile").write_text(
            "VERSION ?= 1.4.0\n.PHONY: " + targets + "\n" + targets + ":\n\t"
            + shlex.quote(sys.executable)
            + " fixture.py $@ '$(VERSION)' '$(CHANNEL)' '$(IMG)' '$(BUNDLE_IMGS)' '$(CATALOG_IMG)'\n")
        (self.author / "fixture.py").write_text(FIXTURE_PROGRAM)
        (self.author / ".gitignore").write_text(".fixture-build/\n/bundle/\n/bundle.Dockerfile\n")
        (self.author / "payload.txt").write_text("first source\n")
        (self.author / "catalog.Dockerfile").write_text("FROM scratch\n")
        self.git(self.author, "add", ".")
        self.git(self.author, "commit", "-m", "initial consumer main")
        self.git(self.author, "push", "origin", "main")
        self.git(self.author, "checkout", "-b", "catalog")
        catalog = self.author / "catalog" / "marin3r"
        (catalog / "objects").mkdir(parents=True)
        (catalog / "graph.json").write_text(json.dumps({"entries": [{
            "version": "1.4.0", "channel": "stable", "bundle": "quay.io/legacy/bundle@sha256:" + "0" * 64,
        }]}))
        (catalog / "objects" / "marin3r.v1.4.0.clusterserviceversion.yaml").write_text("{}\n")
        bundle = self.author / "bundle"
        bundle.mkdir()
        (bundle / "bundle.json").write_text(json.dumps({
            "version": "1.4.0", "operator": "quay.io/legacy/operator@sha256:" + "0" * 64,
            "source": "legacy source\n",
        }))
        self.git(self.author, "add", "catalog")
        self.git(self.author, "add", "--force", "bundle")
        self.git(self.author, "commit", "-m", "bootstrap protected catalog")
        self.bootstrap = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "push", "origin", "catalog")
        self.git(self.author, "checkout", "main")
        makefile = self.author / "Makefile"
        makefile.write_text(makefile.read_text().replace("VERSION ?= 1.4.0", "VERSION ?= 0.0.0-dev"))
        self.git(self.author, "add", "Makefile")
        self.git(self.author, "commit", "-m", "use development identity on main")
        self.original_main = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "push", "origin", "main")

    def git(self, cwd, *arguments):
        environment = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                           GIT_TERMINAL_PROMPT="0")
        result = subprocess.run(["git", "-c", "commit.gpgsign=false", *arguments],
                                cwd=cwd, env=environment, check=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return result.stdout.strip()

    def remote_git(self, *arguments):
        return self.git(self.remote, *arguments)

    def remote_file(self, path, revision="catalog"):
        return self.remote_git("show", revision + ":" + path)

    def state(self):
        return json.loads(self.remote_file("release-state.json"))

    def publisher(self, request="request-1", mode="alpha", override="", fail_phase=None, fail_after_phase=None):
        self.sequence += 1
        source = self.root / ("runner-" + str(self.sequence))
        self.git(self.root, "clone", "--no-local", str(self.remote), str(source))
        return OfflinePublisher(source, self.root / ("state-" + str(self.sequence)),
                                "marin3r", mode, request, override=override,
                                registry=self.registry, fail_phase=fail_phase, fail_after_phase=fail_after_phase)

    def advance_main(self, text="second source\n"):
        (self.author / "payload.txt").write_text(text)
        self.git(self.author, "add", "payload.txt")
        self.git(self.author, "commit", "-m", "merge new source")
        self.git(self.author, "push", "origin", "main")
        return self.git(self.author, "rev-parse", "HEAD")

    def image(self, version, role="operator"):
        suffix = "" if role == "operator" else "-" + role
        return "quay.io/3scale-sre/marin3r" + suffix + ":v" + version

    def events(self):
        path = self.registry.directory / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_published_contents(self, record, expected_source):
        version = record["version"]
        self.assertEqual(record["phase"], "published")
        for role in ("operator", "bundle", "catalog"):
            image = self.image(version, role)
            self.assertEqual(self.registry.digest(image), record["digests"][role])
            self.assertEqual(self.registry.content(image)["source"], expected_source)
            self.assertEqual(self.registry.content(image)["version"], version)
        bundle = self.registry.content(self.image(version, "bundle"))["bundle"]
        self.assertEqual(bundle["version"], version)
        self.assertEqual(bundle["source"], expected_source)
        self.assertEqual(bundle["operator"],
                         "quay.io/3scale-sre/marin3r@" + record["digests"]["operator"])
        graph = self.registry.content(self.image(version, "catalog"))["graph"]
        entry = graph["entries"][-1]
        self.assertEqual(entry["version"], version)
        self.assertEqual(entry["channel"], record["channel"])
        self.assertEqual(entry["bundle"],
                         "quay.io/3scale-sre/marin3r-bundle@" + record["digests"]["bundle"])
        snapshot = record["snapshot"]
        self.assertEqual(json.loads(self.remote_file("catalog/marin3r/graph.json", snapshot)), graph)
        self.assertEqual(self.remote_file("payload.txt", snapshot), expected_source.strip())
        self.assertEqual(self.remote_file("release-version", snapshot), version)
        self.assertEqual(json.loads(self.remote_file("bundle/bundle.json", snapshot)), bundle)
        self.assertIn('LABEL release.version="' + version + '"',
                      self.remote_file("bundle.Dockerfile", snapshot))
        self.assertIn(expected_source.strip(), self.remote_file("bundle.Dockerfile", snapshot))
        self.assertNotEqual(snapshot, self.remote_git("rev-parse", "catalog"))
        self.assertEqual(self.remote_git("rev-parse", "refs/tags/v" + version), snapshot)
        self.remote_git("merge-base", "--is-ancestor", record["source"], snapshot)
        self.remote_git("merge-base", "--is-ancestor", snapshot, "catalog")
        self.assertEqual(self.registry.github_releases["v" + version]["snapshot"], snapshot)
        self.assert_artifact_tree()

    def assert_artifact_tree(self):
        names = set(self.remote_git("ls-tree", "--name-only", "catalog").splitlines())
        self.assertEqual(names, {"catalog", "bundle", "release-state.json"})

    def prune_remote(self):
        self.remote_git("reflog", "expire", "--expire=now", "--all")
        self.remote_git("gc", "--prune=now")

    def test_alpha_publication_advances_catalog_not_main_and_pins_digests(self):
        publisher = self.publisher()
        observed = []

        def before_promote(image, digest):
            record = self.state()["releases"][-1]
            self.assertEqual(record["phase"], "catalog")
            self.assertIn("v" + record["version"], self.registry.github_releases)
            self.assertIsNone(self.registry.digest("quay.io/3scale-sre/marin3r-catalog:latest"))
            observed.append((image, digest))

        self.registry.before_promote = before_promote
        publisher.run()
        record = self.state()["releases"][0]
        self.assertEqual(record["version"], "1.4.1-alpha.1")
        self.assertEqual(record["source"], self.original_main)
        self.assertEqual(record["request"], "request-1")
        self.assert_published_contents(record, "first source\n")
        self.assertEqual(self.remote_git("rev-parse", "main"), self.original_main)
        self.assertEqual(self.remote_git("ls-tree", "--name-only", "main", "catalog"), "")
        self.assertEqual(self.remote_git("ls-tree", "--name-only", "main", "bundle", "bundle.Dockerfile"), "")
        self.assertIn("VERSION ?= 0.0.0-dev", self.remote_file("Makefile", "main"))
        self.assertEqual(self.state()["baseline"], "1.4.0")
        self.assertEqual(self.remote_git("tag", "--list", "api/*"), "")
        self.remote_git("merge-base", "--is-ancestor", self.bootstrap, "catalog")
        graph = json.loads(self.remote_file("catalog/marin3r/graph.json"))
        self.assertEqual([entry["version"] for entry in graph["entries"]], ["1.4.0", record["version"]])
        self.assertEqual(graph["entries"][-1]["replaces"], "1.4.0")
        self.assertEqual(observed, self.registry.promotions)
        self.assertEqual(self.registry.digest("quay.io/3scale-sre/marin3r-catalog:latest"),
                         record["digests"]["catalog"])

    def advance_catalog_base(self, dockerfile="FROM scratch\n# respin base\n"):
        (self.author / "catalog.Dockerfile").write_text(dockerfile)
        self.git(self.author, "add", "catalog.Dockerfile")
        self.git(self.author, "commit", "-m", "pin the catalog base")
        self.git(self.author, "push", "origin", "main")
        return self.git(self.author, "rev-parse", "HEAD")

    def test_catalog_base_respin_republishes_without_a_new_version(self):
        self.publisher().run()
        published = dict(self.state()["releases"][-1])
        latest = "quay.io/3scale-sre/marin3r-catalog:latest"
        released = self.registry.digest(latest)
        graph = self.registry.content(latest)["graph"]
        catalog_head = self.remote_git("rev-parse", "catalog")
        tags = self.remote_git("tag", "--list")
        events = len(self.events())
        source = self.advance_catalog_base()

        self.publisher(request="request-2").run()

        candidate = ("quay.io/3scale-sre/marin3r-catalog:v" + published["version"]
                     + "-base" + source[:7])
        self.assertEqual(self.state()["releases"], [published])
        self.assertEqual([entry["stage"] for entry in self.events()[events:]],
                         ["release-catalog-build", "release-catalog-push"])
        self.assertEqual(self.registry.digest(latest), self.registry.digest(candidate))
        self.assertNotEqual(self.registry.digest(latest), released)
        self.assertEqual(self.registry.content(candidate)["graph"], graph)
        self.assertEqual(self.registry.promotions[-1], (candidate, self.registry.digest(candidate)))
        self.assertEqual(self.remote_git("rev-parse", "catalog"), catalog_head)
        self.assertEqual(self.remote_git("tag", "--list"), tags)
        self.assertEqual(self.registry.digest(self.image(published["version"], "catalog")),
                         published["digests"]["catalog"])
        self.assertEqual(sorted(self.registry.github_releases), ["v" + published["version"]])

    def test_catalog_and_source_change_together_still_cuts_a_version(self):
        self.publisher().run()
        (self.author / "catalog.Dockerfile").write_text("FROM scratch\n# mixed\n")
        (self.author / "payload.txt").write_text("second source\n")
        self.git(self.author, "add", ".")
        self.git(self.author, "commit", "-m", "base plus source")
        self.git(self.author, "push", "origin", "main")

        self.publisher(request="request-2").run()

        releases = self.state()["releases"]
        self.assertEqual([record["version"] for record in releases],
                         ["1.4.1-alpha.1", "1.4.1-alpha.2"])
        self.assertEqual(releases[-1]["phase"], "published")
        self.assertEqual(releases[-1]["source"], self.remote_git("rev-parse", "main"))

    def test_catalog_respin_is_idempotent_for_the_same_source(self):
        self.publisher().run()
        self.advance_catalog_base()
        self.publisher(request="request-2").run()
        promotions = list(self.registry.promotions)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.publisher(request="request-3").run()
        self.assertIn("already published", output.getvalue())
        self.assertEqual(self.registry.promotions, promotions)
        self.assertEqual(len(self.state()["releases"]), 1)

    def test_dry_run_reports_catalog_respin_without_allocating_a_version(self):
        self.publisher().run()
        source = self.advance_catalog_base()
        events = self.events()
        tags = self.remote_git("tag", "--list")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.publisher(request="request-2").run(dry_run=True)
        plan = json.loads(output.getvalue())
        self.assertTrue(plan["catalog_respin"])
        self.assertIsNone(plan["version"])
        self.assertEqual(plan["source"], source)
        self.assertEqual(plan["pending"], [])
        self.assertEqual(self.events(), events)
        self.assertEqual(self.remote_git("tag", "--list"), tags)
        self.assertEqual(len(self.state()["releases"]), 1)

    def test_dry_run_uses_catalog_baseline_without_mutating_branches_or_artifacts(self):
        branches = self.remote_git("show-ref", "--heads")
        tags = self.remote_git("tag", "--list")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.publisher().run(dry_run=True)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["version"], "1.4.1-alpha.1")
        self.assertEqual(plan["source"], self.original_main)
        self.assertEqual(plan["pending"], [])
        self.assertEqual(self.remote_git("show-ref", "--heads"), branches)
        self.assertEqual(self.remote_git("tag", "--list"), tags)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.registry.promotions, [])
        self.assertEqual(self.remote_git("ls-tree", "--name-only", "catalog", "release-state.json"), "")

    def test_dry_run_preserves_pending_reservation_even_after_main_advances(self):
        with self.assertRaises(InjectedCrash):
            self.publisher(fail_phase="prepared").run()
        pending = self.state()["releases"][0]
        self.advance_main()
        branches = self.remote_git("show-ref", "--heads")
        events = self.events()
        with contextlib.redirect_stdout(io.StringIO()):
            self.publisher().run(dry_run=True)
        self.assertEqual(self.state()["releases"], [pending])
        self.assertEqual(self.remote_git("show-ref", "--heads"), branches)
        self.assertEqual(self.events(), events)
        self.assertEqual(self.registry.promotions, [])

    def test_bootstrap_without_recoverable_release_version_fails_without_mutation(self):
        for defect in ("missing-makefile", "missing-version", "development-version"):
            with self.subTest(defect=defect):
                fixture = ReleaseTests(methodName="runTest")
                fixture.setUp()
                try:
                    fixture.git(fixture.author, "checkout", "catalog")
                    makefile = fixture.author / "Makefile"
                    if defect == "missing-makefile":
                        makefile.unlink()
                    elif defect == "missing-version":
                        makefile.write_text("all:\n\t@true\n")
                    else:
                        makefile.write_text(makefile.read_text().replace("1.4.0", "0.0.0-dev"))
                    fixture.git(fixture.author, "add", "-A")
                    fixture.git(fixture.author, "commit", "-m", "unrecoverable bootstrap version")
                    fixture.git(fixture.author, "push", "origin", "catalog")
                    branches = fixture.remote_git("show-ref", "--heads")
                    with fixture.assertRaises((RuntimeError, ValueError)):
                        fixture.publisher().run()
                    fixture.assertEqual(fixture.remote_git("show-ref", "--heads"), branches)
                    fixture.assertEqual(fixture.remote_git("tag", "--list"), "")
                    fixture.assertEqual(fixture.events(), [])
                    fixture.assertEqual(fixture.registry.promotions, [])
                finally:
                    fixture.doCleanups()

    def test_fresh_clone_resumes_every_checkpoint_after_gc_and_newer_development_main(self):
        phases = ("reserved", "prepared", "operator", "bundle-prepared",
                  "bundle", "catalog-ready", "catalog", "published")
        interruptions = [("after", phase) for phase in phases]
        interruptions += [("before", phase) for phase in phases[1:]]
        for timing, phase in interruptions:
            with self.subTest(timing=timing, phase=phase):
                fixture = ReleaseTests(methodName="runTest")
                fixture.setUp()
                try:
                    fixture.assert_checkpoint_recovery(timing, phase, phases)
                finally:
                    fixture.doCleanups()

    def assert_checkpoint_recovery(self, timing, phase, phases):
        # Stable requests retain their reserved source even before the first image;
        # alpha's deliberate pre-publication supersession has separate coverage.
        options = {"fail_after_phase" if timing == "after" else "fail_phase": phase}
        with self.assertRaises(InjectedCrash):
            self.publisher(mode="stable-patch", **options).run()
        pending = self.state()["releases"][0]
        expected_phase = phase if timing == "after" else phases[phases.index(phase) - 1]
        self.assertEqual(pending["phase"], expected_phase)
        self.assertEqual(pending["version"], "1.4.1")
        self.assertEqual(pending["source"], self.original_main)
        self.assert_artifact_tree()
        worktree = pending["worktree"]
        self.remote_git("merge-base", "--is-ancestor", worktree, "catalog")
        self.assertEqual(self.remote_file("payload.txt", worktree), "first source")
        if expected_phase != "reserved":
            self.assertEqual(self.remote_file("release-version", worktree), pending["version"])
            self.assertIn('LABEL release.version="' + pending["version"] + '"',
                          self.remote_file("bundle.Dockerfile", worktree))
        if phases.index(expected_phase) >= phases.index("bundle-prepared"):
            bundle = json.loads(self.remote_file("bundle/bundle.json", worktree))
            self.assertEqual(bundle["version"], pending["version"])
            self.assertEqual(bundle["source"], "first source\n")
            self.assertEqual(bundle["operator"],
                             "quay.io/3scale-sre/marin3r@" + pending["digests"]["operator"])
        immutable = {self.image(pending["version"], role): self.registry.artifact(self.image(pending["version"], role))
                     for role in ("operator", "bundle", "catalog")
                     if self.registry.digest(self.image(pending["version"], role)) is not None}
        refs = set(self.remote_git("for-each-ref", "--format=%(refname)").splitlines())
        self.assertLessEqual(refs, {"refs/heads/main", "refs/heads/catalog",
                                    "refs/tags/v1.4.1", "refs/tags/api/v1.4.1"})
        newer = self.advance_main("newer development source\n")
        self.prune_remote()
        resumed = self.publisher(mode="stable-patch")
        # --no-local cloning cannot borrow objects from an old runner; only the
        # remote's surviving branch/tag graph makes this snapshot available.
        self.assertEqual(resumed.git("show", worktree + ":payload.txt"), "first source")
        resumed.git("merge-base", "--is-ancestor", worktree, "origin/catalog")
        resumed.run()
        record, = self.state()["releases"]
        self.assertEqual(record["source"], self.original_main)
        self.assertEqual(record["version"], pending["version"])
        self.assert_published_contents(record, "first source\n")
        self.assertEqual(self.remote_git("rev-parse", "main"), newer)
        self.assertEqual(self.remote_git("ls-tree", "--name-only", "main", "bundle", "bundle.Dockerfile"), "")
        for image, artifact in immutable.items():
            self.assertEqual(self.registry.artifact(image), artifact)
        for role in ("operator", "bundle", "catalog"):
            pushes = [event for event in self.events()
                      if event == {"stage": "release-" + role + "-push", "version": record["version"]}]
            self.assertEqual(len(pushes), 1)
        for stage, interrupted_phase in (("prepare", "prepared"), ("bundle", "bundle-prepared"),
                                         ("catalog", "catalog-ready")):
            attempts = [event for event in self.events()
                        if event == {"stage": "release-" + stage, "version": record["version"]}]
            self.assertEqual(len(attempts), 2 if timing == "before" and phase == interrupted_phase else 1)

    def test_stable_release_uses_version_and_api_tags_on_release_snapshot(self):
        self.publisher(mode="stable-patch").run()
        record = self.state()["releases"][0]
        self.assertEqual(record["version"], "1.4.1")
        self.assertEqual(record["channel"], "stable")
        self.assert_published_contents(record, "first source\n")
        self.assertEqual(self.remote_git("rev-parse", "refs/tags/api/v1.4.1"), record["snapshot"])
        self.assertFalse(self.registry.github_releases["v1.4.1"]["prerelease"])
        self.assertEqual(self.remote_git("rev-parse", "main"), self.original_main)

    def test_duplicate_request_does_not_consume_new_version_even_after_main_advances(self):
        self.publisher().run()
        catalog = self.remote_git("rev-parse", "catalog")
        events = self.events()
        promotions = list(self.registry.promotions)
        self.advance_main()
        self.publisher().run()
        self.assertEqual(self.remote_git("rev-parse", "catalog"), catalog)
        self.assertEqual(len(self.state()["releases"]), 1)
        self.assertEqual(self.events(), events)
        self.assertEqual(self.registry.promotions, promotions)

    def test_new_request_for_unchanged_main_does_not_release_same_source_twice(self):
        self.publisher().run()
        catalog = self.remote_git("rev-parse", "catalog")
        self.publisher(request="request-2").run()
        self.assertEqual(self.remote_git("rev-parse", "catalog"), catalog)
        self.assertEqual(len(self.state()["releases"]), 1)

    def test_crash_after_each_immutable_push_resumes_old_source_then_releases_new_request(self):
        for phase in ("operator", "bundle"):
            with self.subTest(phase=phase):
                # Each subcase has its own remote, images, and source history.
                fixture = ReleaseTests(methodName="runTest")
                fixture.setUp()
                try:
                    fixture.assert_crash_recovery(phase)
                finally:
                    fixture.doCleanups()

    def assert_crash_recovery(self, phase):
        publisher = self.publisher(fail_phase=phase)
        with self.assertRaises(InjectedCrash):
            publisher.run()
        record = self.state()["releases"][0]
        original_version = record["version"]
        self.assertEqual(record["source"], self.original_main)
        self.assertEqual(record["phase"], "prepared" if phase == "operator" else "bundle-prepared")
        immutable_images = {self.image(original_version, role): self.registry.artifact(self.image(original_version, role))
                            for role in (("operator",) if phase == "operator" else ("operator", "bundle"))}
        self.assertEqual(self.registry.promotions, [])
        newer_source = self.advance_main()
        self.publisher(request="request-2").run()
        records = self.state()["releases"]
        self.assertEqual([release["version"] for release in records], ["1.4.1-alpha.1", "1.4.1-alpha.2"])
        self.assertEqual([release["request"] for release in records], ["request-1", "request-2"])
        self.assertEqual([release["source"] for release in records], [self.original_main, newer_source])
        self.assert_published_contents(records[0], "first source\n")
        self.assert_published_contents(records[1], "second source\n")
        for image, artifact in immutable_images.items():
            self.assertEqual(self.registry.artifact(image), artifact)
        for role in ("operator", "bundle", "catalog"):
            pushes = [event for event in self.events()
                      if event == {"stage": "release-" + role + "-push", "version": original_version}]
            self.assertEqual(len(pushes), 1)
        graph = json.loads(self.remote_file("catalog/marin3r/graph.json"))
        self.assertEqual([entry["version"] for entry in graph["entries"]],
                         ["1.4.0", "1.4.1-alpha.1", "1.4.1-alpha.2"])
        self.assertEqual(graph["entries"][-1]["replaces"], original_version)
        self.assertEqual(self.remote_git("rev-parse", "main"), newer_source)
        self.assertEqual(self.registry.digest("quay.io/3scale-sre/marin3r-catalog:latest"),
                         records[-1]["digests"]["catalog"])

    def test_github_failure_does_not_promote_latest_and_retries_publication(self):
        self.registry.fail_github = True
        with self.assertRaises(InjectedCrash):
            self.publisher().run()
        record = self.state()["releases"][0]
        self.assertEqual(record["phase"], "catalog")
        self.assertEqual(self.registry.promotions, [])
        self.assertIsNone(self.registry.digest("quay.io/3scale-sre/marin3r-catalog:latest"))
        immutable_events = self.events()
        self.registry.fail_github = False
        self.publisher().run()
        self.assert_published_contents(self.state()["releases"][0], "first source\n")
        self.assertEqual(self.events(), immutable_events)
        self.assertEqual(len(self.registry.promotions), 1)

    def test_registry_auth_or_service_failure_cannot_reserve_or_skip_version(self):
        for status in (401, 500):
            with self.subTest(status=status):
                before = self.remote_git("rev-parse", "catalog")
                self.registry.fail_reads = urllib.error.HTTPError("https://fixture.invalid", status,
                                                                "registry unavailable", {}, None)
                with self.assertRaises(urllib.error.HTTPError):
                    self.publisher().run()
                self.assertEqual(self.remote_git("rev-parse", "catalog"), before)
                self.assertEqual(self.registry.promotions, [])
        self.registry.fail_reads = None
        self.publisher().run()
        self.assertEqual(self.state()["releases"][0]["version"], "1.4.1-alpha.1")

    def test_registry_failure_while_pending_preserves_reservation_and_existing_latest(self):
        self.publisher().run()
        first = self.state()["releases"][0]
        latest = "quay.io/3scale-sre/marin3r-catalog:latest"
        self.advance_main()
        with self.assertRaises(InjectedCrash):
            self.publisher(request="request-2", fail_phase="operator").run()
        before = self.remote_git("rev-parse", "catalog")
        self.registry.fail_reads = urllib.error.HTTPError("https://fixture.invalid", 500,
                                                        "registry unavailable", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.publisher(request="request-2").run()
        self.assertEqual(self.remote_git("rev-parse", "catalog"), before)
        self.assertEqual(self.state()["releases"][-1]["phase"], "prepared")
        self.assertEqual(len(self.registry.promotions), 1)
        self.registry.fail_reads = None
        self.assertEqual(self.registry.digest(latest), first["digests"]["catalog"])
        self.publisher(request="request-2").run()
        records = self.state()["releases"]
        self.assertEqual([record["version"] for record in records], ["1.4.1-alpha.1", "1.4.1-alpha.2"])
        self.assertTrue(all(record["phase"] == "published" for record in records))

    def test_completed_history_survives_registry_auth_failure_on_next_source(self):
        self.publisher().run()
        self.advance_main()
        before = self.remote_git("rev-parse", "catalog")
        completed = self.state()["releases"]
        self.registry.fail_reads = urllib.error.HTTPError("https://fixture.invalid", 401,
                                                        "registry denied", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.publisher(request="request-2").run()
        self.assertEqual(self.remote_git("rev-parse", "catalog"), before)
        self.assertEqual(self.state()["releases"], completed)
        self.registry.fail_reads = None
        self.publisher(request="request-2").run()
        self.assertEqual(self.state()["releases"][-1]["version"], "1.4.1-alpha.2")

    def test_recorded_digest_change_is_fatal_and_never_republished(self):
        self.registry.fail_github = True
        with self.assertRaises(InjectedCrash):
            self.publisher().run()
        record = self.state()["releases"][0]
        image = self.image(record["version"])
        self.registry.seed(image, {"source": "unauthorized replacement"})
        before = self.remote_git("rev-parse", "catalog")
        events = self.events()
        self.registry.fail_github = False
        with self.assertRaises(RuntimeError):
            self.publisher().run()
        self.assertEqual(self.remote_git("rev-parse", "catalog"), before)
        self.assertEqual(self.events(), events)
        self.assertEqual(self.registry.promotions, [])
        self.assertEqual(self.state()["releases"][0]["phase"], "catalog")

    def test_existing_untracked_image_is_not_overwritten_or_assigned_to_new_source(self):
        image = self.image("1.4.1-alpha.1")
        self.registry.seed(image, {"source": "legacy unmerged release"})
        legacy = self.registry.artifact(image)
        self.publisher().run()
        record = self.state()["releases"][0]
        self.assertEqual(record["version"], "1.4.1-alpha.2")
        self.assertEqual(self.registry.artifact(image), legacy)
        self.assert_published_contents(record, "first source\n")

    def test_corrected_main_before_any_artifact_abandons_bad_source_and_consumes_version(self):
        with self.assertRaises(InjectedCrash):
            self.publisher(fail_phase="prepared").run()
        pending = self.state()["releases"][0]
        self.assertEqual(pending["phase"], "reserved")
        self.assertEqual(pending["catalog_base"], self.bootstrap)
        self.assertEqual(pending["source"], self.original_main)
        for role in ("operator", "bundle", "catalog"):
            self.assertIsNone(self.registry.digest(self.image(pending["version"], role)))
        corrected = self.advance_main("corrected source\n")
        # A retry of the original request must not confuse abandonment with success.
        self.publisher().run()
        abandoned, published = self.state()["releases"]
        self.assertEqual(abandoned["version"], "1.4.1-alpha.1")
        self.assertEqual(abandoned["source"], self.original_main)
        self.assertEqual(abandoned["phase"], "abandoned")
        self.assertTrue(abandoned["abandon_reason"].strip())
        self.assertEqual(published["version"], "1.4.1-alpha.2")
        self.assertEqual(published["source"], corrected)
        self.assertEqual(published["request"], abandoned["request"])
        self.assert_published_contents(published, "corrected source\n")
        graph = json.loads(self.remote_file("catalog/marin3r/graph.json"))
        self.assertEqual([entry["version"] for entry in graph["entries"]], ["1.4.0", "1.4.1-alpha.2"])
        self.assertEqual(graph["entries"][-1]["replaces"], "1.4.0")
        self.assertEqual(self.remote_git("tag", "--list", "v1.4.1-alpha.1"), "")
        self.assertEqual(len(self.registry.promotions), 1)
        self.assertEqual(self.remote_git("rev-parse", "main"), corrected)

    def test_explicit_abandon_retains_published_graph_and_consumes_pushed_version(self):
        for phase in ("operator", "bundle", "catalog"):
            with self.subTest(interrupted_checkpoint=phase):
                fixture = ReleaseTests(methodName="runTest")
                fixture.setUp()
                try:
                    fixture.assert_explicit_abandonment(phase)
                finally:
                    fixture.doCleanups()

    def assert_explicit_abandonment(self, phase):
        self.publisher().run()
        first = self.state()["releases"][0]
        first_graph = json.loads(self.remote_file("catalog/marin3r/graph.json"))
        first_bundle = self.remote_file("bundle/bundle.json")
        first_head = self.remote_git("rev-parse", "catalog")
        self.advance_main()
        with self.assertRaises(InjectedCrash):
            self.publisher(request="request-2", fail_phase=phase).run()
        pending = self.state()["releases"][-1]
        self.assertEqual(pending["version"], "1.4.1-alpha.2")
        self.assertEqual(pending["catalog_base"], first_head)
        if phase == "catalog":
            self.assertEqual(pending["phase"], "catalog-ready")
            pending_graph = json.loads(self.remote_file("catalog/marin3r/graph.json"))
            self.assertEqual(pending_graph["entries"][-1]["version"], pending["version"])
            self.assertNotEqual(pending_graph, first_graph)
        artifacts = {self.image(pending["version"], role): self.registry.artifact(self.image(pending["version"], role))
                     for role in ("operator", "bundle", "catalog")
                     if self.registry.digest(self.image(pending["version"], role)) is not None}
        self.assertTrue(artifacts)
        events = self.events()
        reason = "Source defect confirmed; preserve immutable artifacts and replace this release"
        self.publisher(request="abandon-request").run(abandon_version=pending["version"], abandon_reason=reason)
        history = self.state()["releases"]
        self.assertEqual(history[0], first)
        self.assertEqual(history[1]["version"], pending["version"])
        self.assertEqual(history[1]["source"], pending["source"])
        self.assertEqual(history[1]["request"], "request-2")
        self.assertEqual(history[1]["phase"], "abandoned")
        self.assertEqual(history[1]["abandon_reason"], reason)
        self.assertEqual(json.loads(self.remote_file("catalog/marin3r/graph.json")), first_graph)
        self.assertEqual(self.remote_file("bundle/bundle.json"), first_bundle)
        self.assert_artifact_tree()
        self.assertEqual(self.remote_git("ls-tree", "-r", "--name-only", "catalog",
                                       "catalog/marin3r/objects/marin3r.v1.4.1-alpha.2.clusterserviceversion.yaml"), "")
        self.assertEqual(self.registry.digest("quay.io/3scale-sre/marin3r-catalog:latest"),
                         first["digests"]["catalog"])
        self.assertEqual(len(self.registry.promotions), 1)
        self.assertEqual(self.events(), events)
        self.assertEqual(self.remote_git("tag", "--list", "v" + pending["version"]), "")
        for image, artifact in artifacts.items():
            self.assertEqual(self.registry.artifact(image), artifact)
        corrected = self.advance_main("third corrected source\n")
        self.publisher(request="request-2").run()
        history = self.state()["releases"]
        self.assertEqual([record["version"] for record in history],
                         ["1.4.1-alpha.1", "1.4.1-alpha.2", "1.4.1-alpha.3"])
        self.assertEqual([record["phase"] for record in history], ["published", "abandoned", "published"])
        self.assertEqual(history[-1]["source"], corrected)
        self.assert_published_contents(history[-1], "third corrected source\n")
        graph = json.loads(self.remote_file("catalog/marin3r/graph.json"))
        self.assertEqual([entry["version"] for entry in graph["entries"]],
                         ["1.4.0", "1.4.1-alpha.1", "1.4.1-alpha.3"])
        self.assertEqual(graph["entries"][-1]["replaces"], "1.4.1-alpha.1")
        for image, artifact in artifacts.items():
            self.assertEqual(self.registry.artifact(image), artifact)

    def test_explicit_abandon_requires_exact_pending_version_and_reason(self):
        with self.assertRaises(InjectedCrash):
            self.publisher(fail_phase="operator").run()
        before = self.remote_git("rev-parse", "catalog")
        pending = self.state()["releases"][0]
        for version, reason, dry_run in ((pending["version"], "", False),
                                         (pending["version"], "   ", False),
                                         ("1.4.1-alpha.99", "source defect", False),
                                         (pending["version"], "source defect", True)):
            with self.subTest(version=version, reason=reason, dry_run=dry_run):
                with self.assertRaises(ValueError):
                    self.publisher().run(dry_run=dry_run, abandon_version=version, abandon_reason=reason)
                self.assertEqual(self.remote_git("rev-parse", "catalog"), before)
                self.assertEqual(self.state()["releases"][0], pending)
        self.assertEqual(self.registry.promotions, [])

    def test_abandon_refuses_version_tag_api_tag_or_catalog_exposed_as_latest(self):
        for exposure in ("version-tag", "api-tag", "latest"):
            with self.subTest(exposure=exposure):
                fixture = ReleaseTests(methodName="runTest")
                fixture.setUp()
                try:
                    with fixture.assertRaises(InjectedCrash):
                        fixture.publisher(fail_phase="catalog").run()
                    pending = fixture.state()["releases"][0]
                    image = fixture.image(pending["version"], "catalog")
                    digest = fixture.registry.digest(image)
                    self.assertIsNotNone(digest)
                    before = fixture.remote_git("rev-parse", "catalog")
                    graph = fixture.remote_file("catalog/marin3r/graph.json")
                    if exposure == "latest":
                        fixture.registry.promote(image, digest)
                    else:
                        tag = ("api/v" if exposure == "api-tag" else "v") + pending["version"]
                        fixture.git(fixture.author, "fetch", "origin", "catalog")
                        fixture.git(fixture.author, "push", "origin", before + ":refs/tags/" + tag)
                    promotions = list(fixture.registry.promotions)
                    with fixture.assertRaises(RuntimeError):
                        fixture.publisher().run(abandon_version=pending["version"], abandon_reason="source defect")
                    self.assertEqual(fixture.remote_git("rev-parse", "catalog"), before)
                    self.assertEqual(fixture.remote_file("catalog/marin3r/graph.json"), graph)
                    self.assertEqual(fixture.state()["releases"][0], pending)
                    self.assertEqual(fixture.registry.promotions, promotions)
                    if exposure == "latest":
                        self.assertEqual(fixture.registry.digest("quay.io/3scale-sre/marin3r-catalog:latest"), digest)
                    else:
                        self.assertEqual(fixture.remote_git("rev-parse", "refs/tags/" + tag), before)
                finally:
                    fixture.doCleanups()

    def test_existing_version_or_api_tag_never_moves(self):
        for tag in ("v1.4.1", "api/v1.4.1"):
            with self.subTest(tag=tag):
                fixture = ReleaseTests(methodName="runTest")
                fixture.setUp()
                try:
                    fixture.git(fixture.author, "push", "origin", fixture.original_main + ":refs/tags/" + tag)
                    before = fixture.remote_git("rev-parse", "refs/tags/" + tag)
                    with self.assertRaises(RuntimeError):
                        fixture.publisher(mode="stable-patch").run()
                    self.assertEqual(fixture.remote_git("rev-parse", "refs/tags/" + tag), before)
                    self.assertEqual(fixture.registry.promotions, [])
                    self.assertEqual(fixture.remote_git("rev-parse", "catalog"), fixture.bootstrap)
                    for role in ("operator", "bundle", "catalog"):
                        self.assertIsNone(fixture.registry.digest(fixture.image("1.4.1", role)))
                finally:
                    fixture.doCleanups()


if __name__ == "__main__":
    unittest.main()
