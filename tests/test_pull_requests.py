"""Converge real temporary Git remotes against a controlled GitHub boundary."""

import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from pull_requests import ensure_pull_request, hold_promotion_pull_requests, GitHub

REPOSITORY = "example/producer"
PURPOSE = "automated/base-image-bump"
MARKER = "producer-base:current:9.9"


def pull(number, head, *, labels=(), robot="robot", marker=MARKER, body="", base="main", repository=REPOSITORY):
    return {"number": number, "html_url": f"https://example.test/pull/{number}",
            "user": {"login": robot}, "head": {"ref": head, "repo": {"full_name": repository}},
            "base": {"ref": base, "repo": {"full_name": repository}},
            "labels": [{"name": label} for label in labels],
            "body": body + f"\n<!-- image-update:{marker} -->\n"}


class FakeGitHub:
    def __init__(self):
        self.rows = []
        self.events = []
        self.fail_create = False
        self.before_push = None
        self.available_labels = {PURPOSE, "do-not-merge/hold"}

    def pulls(self, base):
        self.events.append("list")
        return copy.deepcopy([row for row in self.rows if row["base"]["ref"] == base])

    def ensure_labels(self, labels):
        if set(labels) - self.available_labels:
            raise ValueError("missing labels")
        if self.before_push:
            action, self.before_push = self.before_push, None
            action()

    def create(self, base, head, title, body):
        self.events.append("create")
        if self.fail_create:
            raise RuntimeError("GitHub creation unavailable")
        row = pull(max([item["number"] for item in self.rows] + [0]) + 1, head, body=body, marker="unused")
        row["base"]["ref"] = base
        row["title"] = title
        self.rows.append(row)
        return copy.deepcopy(row)

    def update(self, number, title, body):
        self.events.append("update")
        row = next(item for item in self.rows if item["number"] == number)
        row.update(title=title, body=body)
        return copy.deepcopy(row)

    def add_labels(self, number, labels):
        self.events.append("labels")
        row = next(item for item in self.rows if item["number"] == number)
        combined = {item["name"] for item in row["labels"]} | set(labels)
        row["labels"] = [{"name": label} for label in sorted(combined)]

    def close(self, number):
        self.events.append(("close", number))
        self.rows = [row for row in self.rows if row["number"] != number]


class PullRequestTests(unittest.TestCase):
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
        (self.source / "Dockerfile").write_text("base=old\n")
        (self.source / "other").write_text("protected\n")
        self.git("add", ".")
        self.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "initial")
        self.git("init", "--quiet", "--bare", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "--quiet", "origin", "main")
        self.github = FakeGitHub()
        self.head = "automation/base/current-9.9"

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.source, env=self.environment,
                              check=True, capture_output=True, text=True).stdout.strip()

    def desired(self, value="new"):
        (self.source / "Dockerfile").write_text(f"base={value}\n")

    def ensure(self, **overrides):
        args = dict(repository=REPOSITORY, base="main", head=self.head, files=["Dockerfile"],
                    title="Update base", body="Desired base", robot="robot", robot_email="robot@example.test",
                    purpose=PURPOSE, stream_marker=MARKER, github=self.github)
        args.update(overrides)
        return ensure_pull_request(self.source, **args)

    def remote_head(self):
        return self.git("ls-remote", "origin", f"refs/heads/{self.head}").split()[0]

    def test_push_success_pr_failure_retry_creates_pr_without_new_commit(self):
        self.desired()
        self.github.fail_create = True
        with self.assertRaisesRegex(RuntimeError, "creation unavailable"):
            self.ensure()
        pushed = self.remote_head()
        local = self.git("rev-parse", "HEAD")
        self.assertEqual(pushed, local)
        self.github.fail_create = False
        result = self.ensure()
        self.assertEqual(result["status"], "updated")
        self.assertEqual(self.git("rev-parse", "HEAD"), local)
        self.assertEqual(self.remote_head(), pushed)
        self.assertEqual(len(self.github.rows), 1)
        self.assertEqual(self.git("log", "-1", "--format=%an <%ae>"), "robot <robot@example.test>")

    def test_unlabeled_manual_promotion_repairs_pr_without_closing_other_reviews(self):
        self.github.rows.append(pull(1, "older-review", labels=[PURPOSE]))
        self.github.available_labels.clear()
        self.desired()
        self.github.fail_create = True
        with self.assertRaisesRegex(RuntimeError, "creation unavailable"):
            self.ensure(purpose=None, supersede=False)
        commit = self.remote_head()
        self.github.fail_create = False
        result = self.ensure(purpose=None, supersede=False)
        self.assertEqual(self.remote_head(), commit)
        self.assertEqual(len(self.github.rows), 2)
        current = next(row for row in self.github.rows if row["number"] == result["number"])
        self.assertEqual(current["labels"], [])
        self.assertFalse(any(isinstance(event, tuple) for event in self.github.events))

    def test_no_supersession_preserves_old_review_even_with_same_purpose(self):
        self.github.rows.append(pull(1, "older-review", labels=[PURPOSE]))
        self.desired()
        self.ensure(supersede=False)
        self.assertEqual({row["number"] for row in self.github.rows}, {1, 2})

    def test_unlabeled_supersession_is_rejected_before_push(self):
        self.desired()
        with self.assertRaisesRegex(ValueError, "supersession"):
            self.ensure(purpose=None)
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.head}"), "")

    def test_existing_pr_updates_preserve_hold_and_human_labels(self):
        self.desired()
        self.ensure()
        row = self.github.rows[0]
        row["labels"] += [{"name": "reviewed-by-human"}, {"name": "do-not-merge/hold"}]
        row["body"] += "\n/hold\n"
        self.desired("newer")
        self.ensure()
        row = self.github.rows[0]
        self.assertEqual(len(self.github.rows), 1)
        self.assertIn("/hold", row["body"])
        self.assertEqual({value["name"] for value in row["labels"]},
                         {PURPOSE, "reviewed-by-human", "do-not-merge/hold"})

    def test_main_already_desired_is_noop_even_with_leftover_branch(self):
        self.desired()
        self.ensure()
        self.git("push", "origin", "HEAD:main")
        before = len(self.github.events)
        result = self.ensure()
        self.assertEqual(result["status"], "noop")
        self.assertFalse(result["changed"])
        self.assertEqual(len(self.github.events), before)

    def test_clean_desired_branch_still_gets_missing_pr(self):
        self.desired()
        self.ensure()
        commit = self.git("rev-parse", "HEAD")
        self.github.rows.clear()
        result = self.ensure()
        self.assertEqual(result["number"], 1)
        self.assertEqual(self.git("rev-parse", "HEAD"), commit)

    def test_explicit_identity_needs_no_github_environment(self):
        clean = {key: value for key, value in os.environ.items() if not key.startswith("GITHUB_")}
        self.desired()
        with patch.dict(os.environ, clean, clear=True):
            result = self.ensure()
        self.assertEqual(result["status"], "updated")

    def test_staged_deletion_and_absent_optional_allowed_file_are_supported(self):
        (self.source / "Dockerfile").unlink()
        self.git("add", "Dockerfile")
        result = self.ensure(files=["Dockerfile", "optional-absent"])
        self.assertEqual(result["status"], "updated")
        self.assertEqual(self.git("ls-tree", "--name-only", self.remote_head()), "other")
        before = self.git("rev-parse", "HEAD")
        self.ensure(files=["Dockerfile", "optional-absent"])
        self.assertEqual(self.git("rev-parse", "HEAD"), before)

    def test_disallowed_tracked_staged_and_untracked_paths_never_push(self):
        for kind in ("tracked", "staged", "untracked"):
            with self.subTest(kind=kind):
                self.desired()
                if kind in ("tracked", "staged"):
                    (self.source / "other").write_text("unauthorized\n")
                    if kind == "staged":
                        self.git("add", "other")
                else:
                    path = self.source / "rogue"
                    path.write_text("unauthorized")
                with self.assertRaisesRegex(ValueError, "allowlist"):
                    self.ensure()
                self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.head}"), "")
                if kind in ("tracked", "staged"):
                    self.git("restore", "--staged", "other")
                    self.git("restore", "other")
                else:
                    path.unlink()

    def test_normal_ignored_cache_is_neither_rejected_nor_staged(self):
        self.git("config", "core.excludesfile", str(self.root / "ignore"))
        (self.root / "ignore").write_text("cache\n")
        (self.source / "cache").write_text("local cache")
        self.desired()
        self.ensure()
        self.assertNotIn("cache", self.git("ls-tree", "--name-only", self.remote_head()).splitlines())

    def test_explicit_ignored_pin_is_published_without_ignored_cache(self):
        self.git("config", "core.excludesfile", str(self.root / "ignore"))
        (self.root / "ignore").write_text("generated-pin.json\ncache\n")
        (self.source / "generated-pin.json").write_text('{"image":"selected"}\n')
        (self.source / "cache").write_text("private local cache")
        self.desired()
        self.ensure(files=["Dockerfile", "generated-pin.json"])
        self.assertEqual(self.git("show", f"{self.remote_head()}:generated-pin.json"), '{"image":"selected"}')
        self.assertNotIn("cache", self.git("ls-tree", "--name-only", self.remote_head()).splitlines())

    def test_allowed_symlink_escape_is_rejected(self):
        (self.source / "Dockerfile").unlink()
        outside = self.root / "outside"
        outside.write_text("protected")
        (self.source / "Dockerfile").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "escapes"):
            self.ensure()
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.head}"), "")

    def test_only_exact_robot_scope_is_closed_after_replacement(self):
        variants = [pull(1, "old", labels=[PURPOSE]),
                    pull(2, "held", labels=[PURPOSE, "do-not-merge/hold"]),
                    pull(3, "held-command", labels=[PURPOSE], body="/hold\n"),
                    pull(4, "human", labels=[PURPOSE], robot="human"),
                    pull(5, "production", labels=[PURPOSE, "prod"]),
                    pull(6, "other-stream", labels=[PURPOSE], marker="producer-base:current:9.8"),
                    pull(7, "no-purpose"),
                    pull(8, "upgrade", labels=[PURPOSE, "do-not-merge/hold"], marker="producer-base:stream-change:9.10"),
                    pull(9, "other-repo", labels=[PURPOSE], repository="example/other"),
                    pull(10, "other-base", labels=[PURPOSE], base="release")]
        self.github.rows.extend(variants)
        self.desired()
        self.ensure()
        closed = [item for item in self.github.events if isinstance(item, tuple)]
        self.assertEqual(closed, [("close", 1)])
        close_at = self.github.events.index(("close", 1))
        self.assertLess(self.github.events.index("create"), close_at)
        self.assertLess(self.github.events.index("labels"), close_at)
        self.assertIn(8, [row["number"] for row in self.github.rows])

    def test_api_failure_does_not_close_old_pr(self):
        self.github.rows.append(pull(1, "older", labels=[PURPOSE]))
        self.github.fail_create = True
        self.desired()
        with self.assertRaises(RuntimeError):
            self.ensure()
        self.assertFalse(any(isinstance(event, tuple) for event in self.github.events))

    def test_existing_human_owned_head_is_rejected_before_push(self):
        self.github.rows.append(pull(1, self.head, robot="human"))
        self.desired()
        with self.assertRaisesRegex(ValueError, "non-robot"):
            self.ensure()
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.head}"), "")

    def test_optional_signed_commit_is_passed_to_real_git(self):
        # A controlled signing program records that Git actually invokes signing.
        signer = self.root / "signer"
        log = self.root / "signing-invoked"
        signer.write_text(f"#!/bin/sh\nprintf invoked > '{log}'\nexit 1\n")
        signer.chmod(0o755)
        self.git("config", "gpg.program", str(signer))
        self.desired()
        with self.assertRaises(subprocess.CalledProcessError):
            self.ensure(sign=True)
        self.assertTrue(log.exists())
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{self.head}"), "")


class GitHubBoundaryTests(unittest.TestCase):
    def test_explicit_repository_used_and_api_errors_propagate(self):
        github = GitHub(REPOSITORY)
        failure = subprocess.CalledProcessError(1, ["gh"], stderr="API unavailable")
        with patch("pull_requests.subprocess.run", side_effect=failure) as call:
            with self.assertRaises(subprocess.CalledProcessError):
                github.pulls("main")
        self.assertEqual(call.call_count, 1)
        self.assertIn(f"repos/{REPOSITORY}/pulls?", call.call_args.args[0][-1])


class PromotionHoldTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.head = "promotion/preview/service"

    def hold(self, github=None):
        return hold_promotion_pull_requests(repository=REPOSITORY, base="main", head=self.head,
                                            robot="robot", github=github or self.github)

    def test_open_robot_review_is_blocked_and_a_second_run_is_a_noop(self):
        self.github.rows.append(pull(4, self.head))
        self.github.rows.append(pull(5, "promotion/other"))
        self.github.rows.append(pull(6, self.head, robot="human-reviewer"))
        self.assertEqual(self.hold(), [4])
        blocked = next(row for row in self.github.rows if row["number"] == 4)
        self.assertIn({"name": "do-not-merge/hold"}, blocked["labels"])
        self.assertNotIn({"name": "do-not-merge/hold"},
                         next(row for row in self.github.rows if row["number"] == 6)["labels"])
        self.assertEqual(self.github.events, ["list", "labels"])
        self.assertEqual(self.hold(), [])

    def test_absent_hold_label_is_reported_instead_of_silently_ignored(self):
        self.github.available_labels.clear()
        self.github.rows.append(pull(4, self.head))
        with self.assertRaisesRegex(ValueError, "missing labels"):
            self.hold()
        self.assertNotIn({"name": "do-not-merge/hold"}, self.github.rows[0]["labels"])


if __name__ == "__main__":
    unittest.main()
