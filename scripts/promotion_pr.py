#!/usr/bin/env python3
"""Publish a mapped promotion using the shared scoped pull-request mechanism."""

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from image_recipe import safe_path
import pull_requests
from promotion_writer import load_targets, resolve_target


def run(*args, **kwargs):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)


@contextmanager
def environment(values):
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


HOLD_REASON_LIMIT = 200


def hold_reason(source, target):
    """Return the declared reason when this target carries a promotion hold marker.

    A marker pauses publication: nothing is committed, pushed, or proposed, and the
    reason is reported instead. An unreadable or incomplete marker fails closed, so a
    malformed file can never silently resume promotion.
    """
    marker = target.get("hold_marker")
    if marker is None:
        return None
    original = Path(source) / marker
    if not original.exists() and not original.is_symlink():
        return None
    if original.is_symlink() or not original.is_file():
        raise ValueError(f"hold marker {marker} must be a regular file")
    try:
        document = json.loads(safe_path(source, marker).read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f"hold marker {marker} must be readable JSON") from error
    if not isinstance(document, dict):
        raise ValueError(f"hold marker {marker} must be a JSON object")
    reason = document.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > HOLD_REASON_LIMIT or any(c in reason for c in "\0\r\n"):
        raise ValueError(f"hold marker {marker} requires a single-line reason of at most {HOLD_REASON_LIMIT} characters")
    return reason.strip()


@contextmanager
def signing(source, credentials, temporary, enabled):
    if not enabled:
        yield
        return
    credentials = Path(credentials).resolve()
    home = temporary / "gnupg"
    home.mkdir(mode=0o700)
    key = temporary / "signing-key"
    key.touch(mode=0o600)
    key.write_bytes(base64.b64decode((credentials / "gpg_signing_key_secret").read_bytes()))
    wrapper = temporary / "gpg-with-passphrase"
    wrapper.write_text('#!/bin/sh\nexec /usr/bin/gpg --batch --no-tty --pinentry-mode loopback --passphrase-file "$GPG_CREDS/gpg_signing_key_passphrase" "$@"\n')
    wrapper.chmod(0o700)
    with environment({"GNUPGHOME": str(home), "GPG_CREDS": str(credentials)}):
        run(str(wrapper), "--import", str(key))
        key.unlink()
        run("git", "-C", str(source), "config", "--local", "gpg.program", str(wrapper))
        run("git", "-C", str(source), "config", "--local", "user.signingkey",
            (credentials / "gpg_signing_key_id").read_text().strip())
        yield


def publish(args):
    targets = load_targets(args.mapping)
    target = resolve_target(targets, args.environment, args.component)
    source = Path(args.repository_dir).resolve()
    files = [item["path"] for item in target["files"]]
    for name in files:
        safe_path(source, name)
    if args.sign not in ("true", "false") or args.hold not in ("yes", "no"):
        raise ValueError("sign must be true or false and hold must be yes or no")
    reason = hold_reason(source, target)
    author = Path(args.author_dir)
    token = (author / "github_personal_access_token").read_text().strip()
    robot = (author / "github_username").read_text().strip()
    email = (author / "github_email").read_text().strip()
    if reason is not None:
        with environment({"GH_TOKEN": token}):
            held_pull_requests = pull_requests.hold_promotion_pull_requests(
                repository=target["repository"], base=target["base"], head=target["branch"], robot=robot)
        return {"status": "held", "marker": target["hold_marker"], "reason": reason,
                "head": target["branch"], "held_pull_requests": held_pull_requests}
    run("git", "config", "--global", "--add", "safe.directory", str(source))
    with tempfile.TemporaryDirectory(prefix="promotion-pr-") as temporary:
        temporary = Path(temporary).resolve()
        if temporary.is_relative_to(source):
            raise ValueError("promotion credentials must be prepared outside the source repository")
        with environment({"GH_TOKEN": token}), signing(source, args.gpg_dir, temporary, args.sign == "true"):
            return pull_requests.ensure_pull_request(
                source, repository=target["repository"], base=target["base"], head=target["branch"],
                files=files, title=args.title, body=args.body if args.body is not None else os.environ.get("PR_BODY", ""),
                robot=robot, robot_email=email, purpose=None,
                stream_marker=f"{args.environment}/{args.component}", labels=target["labels"],
                supersede=False, hold=args.hold == "yes", sign=args.sign == "true")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("mapping", "repository-dir", "environment", "component", "author-dir", "gpg-dir", "title"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--body")
    parser.add_argument("--sign", choices=("true", "false"), default="true")
    parser.add_argument("--hold", choices=("yes", "no"), default="no")
    args = parser.parse_args()
    try:
        print(json.dumps(publish(args), sort_keys=True))
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        # Subprocess output may include credentials; only report the failing operation class.
        print(f"promotion PR: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
