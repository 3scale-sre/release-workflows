"""Behavioral regression cases for supported-branch provenance and UBI streams."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from base_image_selectors import expected_stream, select

UBI_BUILDER = "registry.access.redhat.com/ubi9/ubi"
UBI_RUNTIME = "registry.access.redhat.com/ubi9/ubi-minimal"


def digest(value):
    return "sha256:" + value * 64


class Registry:
    def __init__(self):
        self.listings = {}
        self.digests = {}
        self.configs = {}
        self.indexes = {}
        self.failure = None

    def manifests(self, repository, reference):
        key = (repository, reference)
        if key in self.indexes:
            return self.indexes[key]
        raise AssertionError(f"unexpected manifest lookup: {key}")

    def tags(self, repository):
        if self.failure:
            raise self.failure
        return self.listings[repository]

    def digest(self, repository, tag):
        return self.digests[repository, tag]

    def labels(self, repository, immutable):
        return self.configs[repository, immutable]


class ProductSelectorTests(unittest.TestCase):
    def setUp(self):
        self.registry = Registry()
        self.repo = "brew.example/apicast"
        self.pinned = "1.26.0-87"
        self.pins = {"base": f"{self.repo}:{self.pinned}@{digest('a')}"}
        self.selector = {"type": "product-supported-stream", "repository": self.repo,
                         "upstream_repo": "3scale/apicast", "branch": "3scale-2.16-stable"}
        self.registry.listings[self.repo] = [self.pinned]
        self.registry.digests[self.repo, self.pinned] = digest("a")
        self.states = {}
        self.compared = []

    def compare(self, repository, commit, branch):
        self.compared.append((repository, commit, branch))
        value = self.states[commit]
        if isinstance(value, Exception):
            raise value
        return value

    def candidate(self, tag, value, state="identical", **labels):
        self.registry.listings[self.repo].append(tag)
        self.registry.digests[self.repo, tag] = digest(value)
        self.registry.configs[self.repo, digest(value)] = dict(
            upstream_ref=value, upstream_repo="https://github.com/3scale/apicast", **labels)
        self.states[value] = state

    def run_selector(self):
        return select(self.selector, self.pins, self.registry, self.compare)

    def test_up_to_date_requires_no_provenance_probe(self):
        self.assertEqual(self.run_selector(), [])
        self.assertEqual(self.compared, [])

    def test_newest_supported_patch_wins_over_foreign_newer_stream(self):
        self.candidate("1.26.0-88", "b")
        self.candidate("1.26.1-2", "c", "ahead")
        self.candidate("1.27.0-5", "d", "diverged")
        result = self.run_selector()[0]
        self.assertEqual(result["pins"]["base"], f"{self.repo}:1.26.1-2@{digest('c')}")
        self.assertEqual(result["branch_state"], "ahead")
        self.assertEqual([row["tag"] for row in result["ignored"]], ["1.27.0-5"])
        self.assertEqual(self.compared[0], ("3scale/apicast", "d", "3scale-2.16-stable"))

    def test_foreign_only_candidates_do_not_propose_stream_upgrade(self):
        self.candidate("1.27.0-5", "b", "behind")
        self.candidate("1.27.0-6", "c", "diverged")
        self.assertEqual(self.run_selector(), [])

    def test_rebuilt_pinned_tag_must_pass_provenance(self):
        self.registry.digests[self.repo, self.pinned] = digest("b")
        self.registry.configs[self.repo, digest("b")] = {
            "upstream_ref": "rebuilt", "upstream_repo": "https://github.com/3scale/apicast.git"}
        self.states["rebuilt"] = "identical"
        result = self.run_selector()[0]
        self.assertEqual(result["mode"], "rebuild")
        self.assertTrue(result["pins"]["base"].endswith(digest("b")))
        self.states["rebuilt"] = "diverged"
        self.assertEqual(self.run_selector(), [])

    def test_new_supported_build_precedes_rebuilt_pinned_fallback(self):
        self.registry.digests[self.repo, self.pinned] = digest("b")
        # A newer supported build wins without relying on the pinned rebuild labels.
        self.candidate("1.26.0-88", "c")
        self.assertIn(":1.26.0-88@", self.run_selector()[0]["pins"]["base"])
        self.states["c"] = "diverged"
        self.registry.configs[self.repo, digest("b")] = {
            "upstream_ref": "rebuilt", "upstream_repo": "https://github.com/3scale/apicast"}
        self.states["rebuilt"] = "ahead"
        self.assertEqual(self.run_selector()[0]["mode"], "rebuild")

    def test_missing_ref_and_wrong_repository_are_skipped_without_compare(self):
        self.candidate("1.26.0-88", "b")
        del self.registry.configs[self.repo, digest("b")]["upstream_ref"]
        self.candidate("1.26.0-89", "c")
        self.registry.configs[self.repo, digest("c")]["upstream_repo"] = "https://github.com/foreign/apicast"
        self.assertEqual(self.run_selector(), [])
        self.assertEqual(self.compared, [])

    def test_noise_tags_are_ignored_and_numeric_build_order_is_used(self):
        self.registry.listings[self.repo] += ["latest", "1.26-99", "sha256-a.sbom"]
        self.candidate("1.26.0-99", "b")
        self.candidate("1.26.0-100", "c")
        self.assertIn(":1.26.0-100@", self.run_selector()[0]["pins"]["base"])

    def test_registry_compare_and_unexpected_status_errors_propagate(self):
        self.registry.failure = RuntimeError("registry unavailable")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            self.run_selector()
        self.registry.failure = None
        self.candidate("1.26.0-88", "b")
        self.states["b"] = RuntimeError("API unavailable")
        with self.assertRaisesRegex(RuntimeError, "API unavailable"):
            self.run_selector()
        self.states["b"] = "unknown"
        with self.assertRaisesRegex(ValueError, "unexpected"):
            self.run_selector()

    def test_missing_pinned_or_all_release_tags_fails(self):
        for tags in ([], ["latest"], ["1.26.0-88"]):
            with self.subTest(tags=tags):
                self.registry.listings[self.repo] = tags
                with self.assertRaisesRegex(ValueError, "missing"):
                    self.run_selector()


class UBISelectorTests(unittest.TestCase):
    def setUp(self):
        self.registry = Registry()
        self.pins = {"builder": f"{UBI_BUILDER}:9.9@{digest('a')}",
                     "runtime": f"{UBI_RUNTIME}:9.9@{digest('b')}"}
        self.registry.listings[UBI_BUILDER] = ["9.9", "9.10", "10.0", "latest", "9.9-123"]
        self.registry.listings[UBI_RUNTIME] = ["9.9", "9.10"]
        for repo, value in [(UBI_BUILDER, "c"), (UBI_RUNTIME, "d")]:
            self.registry.digests[repo, "9.9"] = digest(value)
            self.registry.digests[repo, "9.10"] = digest("e")

    def test_current_fix_and_held_stream_change_are_both_returned(self):
        results = select({"type": "ubi-pair"}, self.pins, self.registry)
        self.assertEqual([(row["kind"], row["stream"], row["held"]) for row in results],
                         [("current", "9.9", False), ("stream-change", "9.10", True)])
        self.assertTrue(all(":9.9@" in pin for pin in results[0]["pins"].values()))
        self.assertTrue(all(":9.10@" in pin for pin in results[1]["pins"].values()))

    def test_current_digest_noop_does_not_hide_held_upgrade(self):
        self.registry.digests[UBI_BUILDER, "9.9"] = digest("a")
        self.registry.digests[UBI_RUNTIME, "9.9"] = digest("b")
        results = select({"type": "ubi-pair"}, self.pins, self.registry)
        self.assertEqual([row["kind"] for row in results], ["stream-change"])

    def test_same_stream_current_is_noop(self):
        self.registry.listings[UBI_BUILDER] = ["9.9"]
        self.registry.digests[UBI_BUILDER, "9.9"] = digest("a")
        self.registry.digests[UBI_RUNTIME, "9.9"] = digest("b")
        self.assertEqual(select({"type": "ubi-pair"}, self.pins, self.registry), [])

    def test_partial_new_stream_does_not_starve_current_stream_fixes(self):
        self.registry.listings[UBI_RUNTIME] = ["9.9"]
        results = select({"type": "ubi-pair"}, self.pins, self.registry)
        self.assertEqual([(row["kind"], row["stream"]) for row in results], [("current", "9.9")])

    def test_pinned_stream_must_exist_in_both_repositories(self):
        self.registry.listings[UBI_RUNTIME] = ["9.10"]
        with self.assertRaisesRegex(ValueError, "missing"):
            select({"type": "ubi-pair"}, self.pins, self.registry)

    def test_ubi10_can_share_a_single_builder_runtime_pin(self):
        repository = "registry.access.redhat.com/ubi10/ubi-minimal"
        self.registry.listings[repository] = ["10.0", "10.1", "11.0"]
        self.registry.digests[repository, "10.0"] = digest("a")
        self.registry.digests[repository, "10.1"] = digest("b")
        results = select({"type": "ubi-pair", "builder_pin": "base", "runtime_pin": "base"},
                         {"base": f"{repository}:10.0@{digest('a')}"}, self.registry)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["stream"], "10.1")

    def test_vendor_or_cross_major_or_mismatched_tags_fail(self):
        for runtime in [f"vendor.example/ubi9/ubi-minimal:9.9@{digest('b')}",
                        f"registry.access.redhat.com/ubi10/ubi-minimal:10.0@{digest('b')}",
                        f"{UBI_RUNTIME}:9.8@{digest('b')}"]:
            with self.subTest(runtime=runtime):
                with self.assertRaises(ValueError):
                    select({"type": "ubi-pair"}, dict(self.pins, runtime=runtime), self.registry)

    def test_pair_read_failure_is_not_partial_proposal(self):
        del self.registry.digests[UBI_RUNTIME, "9.10"]
        with self.assertRaises(KeyError):
            select({"type": "ubi-pair"}, self.pins, self.registry)


GOLANG = "mirror.gcr.io/library/golang"
DISTROLESS = "gcr.io/distroless/static"


class BaseInputsSelectorTests(unittest.TestCase):
    """Compiler line advance and runtime-data digest refresh, exercised separately."""

    def setUp(self):
        self.registry = Registry()
        self.registry.listings[GOLANG] = ["1.26", "1.26.9", "1.26.12", "1.27.1", "1.26-alpine", "latest"]
        self.registry.listings[DISTROLESS] = ["nonroot", "debug"]
        self.registry.digests[GOLANG, "1.26"] = digest("a")
        self.registry.digests[GOLANG, "1.26.9"] = digest("b")
        self.registry.digests[GOLANG, "1.26.12"] = digest("c")
        self.registry.digests[GOLANG, "1.27.1"] = digest("d")
        self.registry.digests[DISTROLESS, "nonroot"] = digest("e")
        self.pins = {"builder": f"{GOLANG}:1.26@{digest('a')}",
                     "runtime": f"{DISTROLESS}:nonroot@{digest('e')}"}
        self.selector = {"type": "base-inputs", "pins": [
            {"pin": "builder", "repository": GOLANG, "mode": "tag-line", "line": "1.26"},
            {"pin": "runtime", "repository": DISTROLESS, "mode": "floating-tag", "tag": "nonroot"}]}

    def run_selector(self, selector=None, pins=None):
        return select(selector or self.selector, pins or self.pins, self.registry)

    def test_up_to_date_inputs_propose_nothing(self):
        newest = dict(self.pins, builder=f"{GOLANG}:1.26.12@{digest('c')}")
        self.assertEqual(self.run_selector(pins=newest), [])

    def test_newest_patch_of_the_pinned_line_wins_and_other_lines_are_ignored(self):
        result = self.run_selector()[0]
        self.assertEqual(result["pins"]["builder"], f"{GOLANG}:1.26.12@{digest('c')}")
        self.assertEqual(result["pins"]["runtime"], self.pins["runtime"])
        self.assertEqual(result["kind"], "bump")
        self.assertEqual(result["stream"], "1.26")
        self.assertFalse(result["held"])

    def test_floating_minor_tag_is_replaced_by_the_newest_patch_of_its_line(self):
        self.registry.digests[GOLANG, "1.26"] = digest("c")
        result = self.run_selector()[0]
        self.assertEqual(result["pins"]["builder"], f"{GOLANG}:1.26.12@{digest('c')}")

    def test_rebuilt_floating_minor_refreshes_the_same_tag_when_no_patch_is_newer(self):
        pins = dict(self.pins, builder=f"{GOLANG}:1.26.12@{digest('b')}")
        result = self.run_selector(pins=pins)[0]
        self.assertEqual(result["pins"]["builder"], f"{GOLANG}:1.26.12@{digest('c')}")
        self.assertEqual(result["kind"], "refresh")

    def test_runtime_data_refresh_keeps_its_tag(self):
        self.registry.digests[DISTROLESS, "nonroot"] = digest("f")
        pins = dict(self.pins, builder=f"{GOLANG}:1.26.12@{digest('c')}")
        result = self.run_selector(pins=pins)[0]
        self.assertEqual(result["pins"]["runtime"], f"{DISTROLESS}:nonroot@{digest('f')}")
        self.assertEqual(result["kind"], "refresh")
        self.assertEqual(result["stream"], "1.26")

    def test_compiler_and_runtime_changes_are_one_proposal(self):
        self.registry.digests[DISTROLESS, "nonroot"] = digest("f")
        result = self.run_selector()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "bump")
        self.assertEqual(result[0]["pins"], {"builder": f"{GOLANG}:1.26.12@{digest('c')}",
                                             "runtime": f"{DISTROLESS}:nonroot@{digest('f')}"})

    def test_repository_line_tag_and_mode_must_match_the_declaration(self):
        cases = [
            ({"pin": "builder", "repository": "docker.io/library/golang", "mode": "tag-line", "line": "1.26"},
             "configured repository"),
            ({"pin": "builder", "repository": GOLANG, "mode": "tag-line", "line": "1.27"},
             "configured line"),
            ({"pin": "runtime", "repository": DISTROLESS, "mode": "floating-tag", "tag": "debug"},
             "floating tag"),
            ({"pin": "runtime", "repository": DISTROLESS, "mode": "auto"}, "pin mode"),
            ({"pin": "missing", "repository": DISTROLESS, "mode": "floating-tag", "tag": "nonroot"},
             "not declared by the adapter"),
        ]
        for rule, message in cases:
            selector = {"type": "base-inputs", "pins": [rule]}
            with self.subTest(rule=rule), self.assertRaisesRegex(ValueError, message):
                self.run_selector(selector=selector)

    def test_pin_ids_must_be_unique_lowercase_tokens(self):
        with self.assertRaisesRegex(ValueError, "requires pin rules"):
            self.run_selector(selector={"type": "base-inputs", "pins": []})
        for pins in ([{"pin": "Runtime", "repository": DISTROLESS, "mode": "floating-tag", "tag": "nonroot"}],
                     [{"pin": "runtime", "repository": DISTROLESS, "mode": "floating-tag", "tag": "nonroot"},
                      {"pin": "runtime", "repository": DISTROLESS, "mode": "floating-tag", "tag": "nonroot"}]):
            selector = {"type": "base-inputs", "pins": pins}
            with self.subTest(pins=pins), self.assertRaisesRegex(ValueError, "unique lowercase pin IDs"):
                self.run_selector(selector=selector)

    def test_expected_stream_tracks_the_declared_line_or_floating_tag(self):
        self.assertEqual(expected_stream(self.selector, self.pins), "1.26")
        runtime_only = {"type": "base-inputs", "pins": [
            {"pin": "runtime", "repository": DISTROLESS, "mode": "floating-tag", "tag": "nonroot"}]}
        self.assertEqual(expected_stream(runtime_only, self.pins), "nonroot")
        self.assertEqual(expected_stream({"type": "ubi-pair"}, {"builder": f"{UBI_BUILDER}:9.6@{digest('a')}"}), "9.6")
        self.assertEqual(expected_stream({"type": "product-supported-stream", "branch": "release/2026"}, {}),
                         "release/2026")
        with self.assertRaisesRegex(ValueError, "unsupported base image selector type"):
            expected_stream({"type": "unknown"}, {})

class PlatformAwareRefreshTests(unittest.TestCase):
    """A rebuilt index that only moves other platforms must not trigger a rebuild."""

    def setUp(self):
        self.registry = Registry()
        self.pins = {"builder": f"{GOLANG}:1.26.12@{digest('a')}"}
        self.registry.listings[GOLANG] = ["1.26.12"]
        self.registry.digests[GOLANG, "1.26.12"] = digest("b")

    def rule(self, **extra):
        return {"type": "base-inputs", "pins": [dict(
            {"pin": "builder", "repository": GOLANG, "mode": "tag-line", "line": "1.26"}, **extra)]}

    def index(self, reference, linux_a, linux_b, windows):
        self.registry.indexes[GOLANG, reference] = {
            ("linux", "amd64"): (linux_a,), ("linux", "arm64"): (linux_b,), ("windows", "amd64"): (windows,)}

    def test_windows_only_index_change_is_not_a_refresh(self):
        self.index("1.26.12", digest("c"), digest("d"), digest("e"))
        self.index(digest("a"), digest("c"), digest("d"), digest("f"))
        self.assertEqual(select(self.rule(platforms=["linux/amd64", "linux/arm64"]), self.pins, self.registry), [])

    def test_change_on_a_built_platform_still_refreshes(self):
        self.index("1.26.12", digest("c"), digest("d"), digest("e"))
        self.index(digest("a"), digest("z"), digest("d"), digest("e"))
        proposal = select(self.rule(platforms=["linux/amd64", "linux/arm64"]), self.pins, self.registry)[0]
        self.assertEqual(proposal["kind"], "refresh")
        self.assertEqual(proposal["pins"]["builder"], f"{GOLANG}:1.26.12@{digest('b')}")

    def test_without_declared_platforms_any_index_change_refreshes(self):
        proposal = select(self.rule(), self.pins, self.registry)[0]
        self.assertEqual(proposal["pins"]["builder"], f"{GOLANG}:1.26.12@{digest('b')}")

    def test_single_platform_manifest_counts_as_changed(self):
        self.registry.indexes[GOLANG, "1.26.12"] = {}
        self.registry.indexes[GOLANG, digest("a")] = {}
        proposal = select(self.rule(platforms=["linux/amd64"]), self.pins, self.registry)[0]
        self.assertEqual(proposal["kind"], "refresh")

    def test_floating_tag_uses_the_same_platform_rule(self):
        pins = {"runtime": f"{DISTROLESS}:nonroot@{digest('a')}"}
        selector = {"type": "base-inputs", "pins": [dict(
            {"pin": "runtime", "repository": DISTROLESS, "mode": "floating-tag", "tag": "nonroot"},
            platforms=["linux/amd64"])]}
        self.registry.digests[DISTROLESS, "nonroot"] = digest("b")
        self.registry.indexes[DISTROLESS, "nonroot"] = {("linux", "amd64"): (digest("c"),),
                                                       ("linux", "arm64"): (digest("d"),)}
        self.registry.indexes[DISTROLESS, digest("a")] = {("linux", "amd64"): (digest("c"),),
                                                         ("linux", "arm64"): (digest("e"),)}
        self.assertEqual(select(selector, pins, self.registry), [])

    def test_declared_platforms_must_be_unique_os_architecture_pairs(self):
        for platforms in ([], ["linux"], ["linux/amd64", "linux/amd64"], [7], "linux/amd64"):
            with self.subTest(platforms=platforms), self.assertRaisesRegex(ValueError, "os/architecture"):
                select(self.rule(platforms=platforms), self.pins, self.registry)


if __name__ == "__main__":
    unittest.main()
