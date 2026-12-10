"""Exercise the mapped adapter and secret lifetime without credentials or network."""

import argparse
import base64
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
import promotion_pr as adapter

FIXTURES = Path(__file__).resolve().parent / "fixtures/promotion"


class PromotionPRTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.author = self.root / "author"
        self.author.mkdir()
        for name, value in {"github_personal_access_token": "fixture-token", "github_username": "fixture-robot",
                            "github_email": "robot@example.invalid"}.items():
            (self.author / name).write_text(value + "\n")
        self.mapping = self.root / "targets.json"
        self.mapping.write_text((FIXTURES / "targets.json").read_text())
        self.config = json.loads(self.mapping.read_text())
        self.environment = dict(os.environ, HOME=str(self.root), GIT_CONFIG_GLOBAL=str(self.root / "gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        self.environment_patch = patch.dict(os.environ, self.environment, clear=True)
        self.environment_patch.start()
        self.addCleanup(self.environment_patch.stop)
        self.git("init", "--quiet", "-b", "release/2026")
        self.args = argparse.Namespace(mapping=str(self.mapping), repository_dir=str(self.source),
                                       environment="preview", component="service", author_dir=str(self.author),
                                       gpg_dir=str(self.root / "unused-gpg"), title="Promote service",
                                       body="Reviewed candidate", sign="false", hold="no")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.source, check=True, text=True, capture_output=True).stdout.strip()

    def test_success_restores_previous_token(self):
        def ensure(*args, **kwargs):
            self.assertEqual(os.environ["GH_TOKEN"], "fixture-token")
            return {}
        with patch.dict(os.environ, {"GH_TOKEN": "previous-token"}), patch.object(adapter.pull_requests, "ensure_pull_request", side_effect=ensure):
            adapter.publish(self.args)
            self.assertEqual(os.environ["GH_TOKEN"], "previous-token")

    def test_helper_failure_restores_token_for_retry(self):
        with patch.dict(os.environ, {"GH_TOKEN": "previous-token"}), patch.object(adapter.pull_requests, "ensure_pull_request", side_effect=RuntimeError("fixture failure")):
            with self.assertRaises(RuntimeError):
                adapter.publish(self.args)
            self.assertEqual(os.environ["GH_TOKEN"], "previous-token")

    def test_invalid_mapping_and_arguments_fail_before_helper(self):
        with patch.object(adapter.pull_requests, "ensure_pull_request") as helper:
            for change in (dict(component="undeclared"), dict(sign="yes"), dict(hold="true")):
                args = copy.copy(self.args)
                vars(args).update(change)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    adapter.publish(args)
            helper.assert_not_called()

    def hold_marker(self, document="{\"reason\": \"candidate regressed\"}\n"):
        path = self.source / "environments/preview/hold.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(document)
        return path

    def test_declared_hold_marker_blocks_publication_and_reports_reason(self):
        self.hold_marker()
        with patch.dict(os.environ, {"GH_TOKEN": "previous-token"}), \
                patch.object(adapter.pull_requests, "ensure_pull_request") as helper, \
                patch.object(adapter.pull_requests, "hold_promotion_pull_requests", return_value=[7]) as blocked:
            result = adapter.publish(self.args)
            self.assertEqual(os.environ["GH_TOKEN"], "previous-token")
        helper.assert_not_called()
        blocked.assert_called_once_with(repository="widget-company/environment-config",
                                        base="release/2026", head="promotion/preview/service",
                                        robot="fixture-robot")
        self.assertEqual(result, {"status": "held", "marker": "environments/preview/hold.json",
                                  "reason": "candidate regressed", "head": "promotion/preview/service",
                                  "held_pull_requests": [7]})

    def test_hold_marker_fails_closed_when_unreadable_or_incomplete(self):
        cases = {"{not json": "readable JSON", "[]": "JSON object", "{}": "single-line reason",
                 '{"reason": ""}': "single-line reason", '{"reason": "two\\nlines"}': "single-line reason",
                 '{"reason": "' + "x" * 201 + '"}': "single-line reason"}
        for document, message in cases.items():
            with self.subTest(document=document[:20]):
                self.hold_marker(document)
                with patch.object(adapter.pull_requests, "ensure_pull_request") as helper, \
                        self.assertRaisesRegex(ValueError, message):
                    adapter.publish(self.args)
                helper.assert_not_called()

    def test_hold_marker_symlink_is_rejected_not_followed(self):
        path = self.source / "environments/preview/hold.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(self.root / "outside.json")
        with patch.object(adapter.pull_requests, "ensure_pull_request") as helper, \
                self.assertRaisesRegex(ValueError, "regular file"):
            adapter.publish(self.args)
        helper.assert_not_called()

    def test_symlink_cannot_send_helper_outside_repository(self):
        target = self.config["targets"]["preview/service"]
        path = self.source / target["files"][0]["path"]
        path.parent.mkdir(parents=True)
        path.symlink_to(self.root / "outside")
        with patch.object(adapter.pull_requests, "ensure_pull_request") as helper, self.assertRaisesRegex(ValueError, "escapes"):
            adapter.publish(self.args)
        helper.assert_not_called()

    def prepare_signing(self):
        credentials = self.root / "gpg-fixture"
        credentials.mkdir()
        (credentials / "gpg_signing_key_secret").write_bytes(base64.b64encode(b"dummy signing material") + b"\n")
        (credentials / "gpg_signing_key_id").write_text("FIXTURE-KEY-ID\n")
        (credentials / "gpg_signing_key_passphrase").write_text("dummy-passphrase\n")
        self.args.gpg_dir = str(credentials)
        self.args.sign = "true"
        return credentials

    def test_signing_material_stays_outside_source_and_is_removed(self):
        credentials = self.prepare_signing()
        real_run = adapter.run
        observed = {}
        def boundary(*args, **kwargs):
            if args[0].endswith("gpg-with-passphrase"):
                wrapper, key = Path(args[0]), Path(args[2])
                observed["temporary"] = wrapper.parent
                self.assertFalse(wrapper.is_relative_to(self.source))
                self.assertEqual(key.read_bytes(), b"dummy signing material")
                self.assertEqual(key.stat().st_mode & 0o777, 0o600)
                self.assertEqual(wrapper.stat().st_mode & 0o777, 0o700)
                self.assertEqual(Path(os.environ["GNUPGHOME"]).stat().st_mode & 0o777, 0o700)
                self.assertNotIn("dummy-passphrase", wrapper.read_text())
                return subprocess.CompletedProcess(args, 0)
            return real_run(*args, **kwargs)
        def ensure(*args, **kwargs):
            temporary = observed["temporary"]
            self.assertFalse((temporary / "signing-key").exists())
            self.assertEqual(os.environ["GPG_CREDS"], str(credentials))
            self.assertEqual(self.git("config", "gpg.program"), str(temporary / "gpg-with-passphrase"))
            self.assertEqual(self.git("config", "user.signingkey"), "FIXTURE-KEY-ID")
            return {"status": "updated"}
        with patch.dict(os.environ, {"GNUPGHOME": "old-home", "GPG_CREDS": "old-credentials"}), patch.object(adapter, "run", side_effect=boundary), patch.object(adapter.pull_requests, "ensure_pull_request", side_effect=ensure):
            adapter.publish(self.args)
            self.assertEqual(os.environ["GNUPGHOME"], "old-home")
            self.assertEqual(os.environ["GPG_CREDS"], "old-credentials")
        self.assertFalse(observed["temporary"].exists())

    def test_import_failure_removes_secret_files(self):
        self.prepare_signing()
        real_run = adapter.run
        observed = {}
        def boundary(*args, **kwargs):
            if args[0].endswith("gpg-with-passphrase"):
                observed["temporary"] = Path(args[0]).parent
                raise subprocess.CalledProcessError(1, args, stderr="private material must never be printed")
            return real_run(*args, **kwargs)
        with patch.object(adapter, "run", side_effect=boundary), self.assertRaises(subprocess.CalledProcessError):
            adapter.publish(self.args)
        self.assertFalse(observed["temporary"].exists())

    def test_cli_requires_explicit_mapping_and_identity(self):
        with patch.object(sys, "argv", ["promotion_pr.py"]), self.assertRaises(SystemExit) as error:
            adapter.main()
        self.assertEqual(error.exception.code, 2)

    def test_cli_does_not_print_subprocess_secret_output(self):
        from io import StringIO
        argv = ["promotion_pr.py", "--mapping", str(self.mapping), "--repository-dir", str(self.source),
                "--environment", "preview", "--component", "service", "--author-dir", str(self.author),
                "--gpg-dir", self.args.gpg_dir, "--title", "Fixture", "--sign", "false"]
        output = StringIO()
        with patch.object(sys, "argv", argv), patch.object(adapter, "publish", side_effect=subprocess.CalledProcessError(1, "gpg", stderr="private secret")), patch("sys.stderr", output):
            self.assertEqual(adapter.main(), 1)
        self.assertNotIn("private secret", output.getvalue())


if __name__ == "__main__":
    unittest.main()
