"""Scoped Git/GitHub convergence, independent of any Actions or producer context."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.parse

from image_recipe import safe_path


def git(source, *args, env=None):
    return subprocess.run(["git", *args], cwd=source, env=env, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()


def changed_paths(source, *, include_ignored=False):
    paths = set()
    for args in [("diff", "--name-only", "--no-renames", "-z", "HEAD"),
                 ("diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD"),
                 ("ls-files", "--others", "-z", *(() if include_ignored else ("--exclude-standard",)))]:
        paths.update(value for value in git(source, *args).split("\0") if value)
    return paths


def validate_paths(files):
    if not isinstance(files, list) or not files or len(files) != len(set(files)):
        raise ValueError("a nonempty finite unique file allowlist is required")
    for name in files:
        if not isinstance(name, str) or not name or any(c in name for c in "\0\r\n\\") or Path(name).is_absolute() or any(
                part in ("", ".", "..", ".git") for part in name.split("/")):
            raise ValueError(f"invalid allowed path: {name}")


def assert_allowed(source, files, *, include_ignored=False):
    validate_paths(files)
    for name in files:
        safe_path(source, name)
    extra = changed_paths(source, include_ignored=include_ignored) - set(files)
    if extra:
        raise ValueError(f"changes outside the file allowlist: {sorted(extra)}")


class GitHub:
    def __init__(self, repository):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("repository must be explicit owner/name")
        self.repository = repository

    def api(self, path, method="GET", data=None):
        command = ["gh", "api", "--method", method, f"repos/{self.repository}/{path}"]
        if data is not None:
            command.extend(["--input", "-"])
        result = subprocess.run(command, input=json.dumps(data) if data is not None else None,
                                check=True, text=True, capture_output=True)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def pulls(self, base):
        result = []
        page = 1
        while True:
            rows = self.api(f"pulls?state=open&base={urllib.parse.quote(base, safe='')}&per_page=100&page={page}")
            result.extend(rows)
            if len(rows) < 100:
                return result
            page += 1

    def ensure_labels(self, labels):
        existing = set()
        page = 1
        while True:
            rows = self.api(f"labels?per_page=100&page={page}")
            existing.update(row["name"] for row in rows)
            if len(rows) < 100:
                break
            page += 1
        missing = set(labels) - existing
        if missing:
            raise ValueError(f"required repository labels must already exist: {sorted(missing)}")

    def create(self, base, head, title, body):
        return self.api("pulls", "POST", {"base": base, "head": head, "title": title, "body": body})

    def update(self, number, title, body):
        return self.api(f"pulls/{number}", "PATCH", {"title": title, "body": body})

    def add_labels(self, number, labels):
        self.api(f"issues/{number}/labels", "POST", {"labels": sorted(labels)})

    def close(self, number):
        self.api(f"pulls/{number}", "PATCH", {"state": "closed"})


def label_names(pull):
    return {value["name"] for value in pull.get("labels", [])}


def held(pull):
    return any("hold" in label.lower() for label in label_names(pull)) or bool(
        re.search(r"(?m)^\s*/hold\s*$", pull.get("body") or ""))


def scoped(pull, repository, base, robot):
    return (pull.get("user", {}).get("login") == robot
            and pull.get("base", {}).get("ref") == base
            and pull.get("base", {}).get("repo", {}).get("full_name") == repository
            and pull.get("head", {}).get("repo", {}).get("full_name") == repository)


def hold_promotion_pull_requests(*, repository, base, head, robot,
                                 label="do-not-merge/hold", github=None):
    """Block every open robot pull request for an explicit head/base.

    A declared promotion hold stops new publication. A review opened before the hold
    took effect is not closed or rewritten: the hold label is only added, so the
    existing diff stays reviewable and Tideless/manual merging stays blocked until a
    human removes it. Returns the numbers that received the label.
    """
    github = github or GitHub(repository)
    pending = [pull["number"] for pull in github.pulls(base)
               if pull.get("head", {}).get("ref") == head
               and scoped(pull, repository, base, robot)
               and label not in label_names(pull)]
    if not pending:
        return []
    github.ensure_labels({label})
    for number in pending:
        github.add_labels(number, {label})
    return pending


def ensure_pull_request(source, *, repository, base, head, files, title, body,
                        robot, robot_email, purpose, stream_marker, labels=(),
                        hold=False, sign=False, remote="origin", github=None, supersede=True):
    """Publish desired allowed files, then reconcile its PR even when no commit is needed.

    The checkout must represent the desired tree. Existing head content is reused when
    identical; the robot-owned head is otherwise force-pushed. An API failure after push
    is recoverable by invoking this function again.
    """
    source = Path(source)
    validate_paths(files)
    github = github or GitHub(repository)
    # Validate explicit identity even with an injected boundary.
    GitHub(repository)
    for ref in (base, head):
        git(source, "check-ref-format", "--branch", ref)
    if head == base or not robot or not robot_email or not stream_marker:
        raise ValueError("explicit distinct branch and robot/stream identities required")
    if (purpose is not None and not purpose) or (supersede and not purpose):
        raise ValueError("supersession requires an explicit purpose label")
    assert_allowed(source, files)
    git(source, "fetch", "--no-tags", remote, f"refs/heads/{base}")
    base_sha = git(source, "rev-parse", "FETCH_HEAD")
    remote_ref = f"refs/heads/{head}"
    listing = git(source, "ls-remote", "--heads", remote, remote_ref)
    expected = listing.split()[0] if listing else ""
    if expected:
        git(source, "fetch", "--no-tags", remote, remote_ref)
    # A finite explicit pathspec never stages unrelated files, including untracked files.
    indexed = set(git(source, "ls-files", "--cached", "-z").split("\0"))
    stage = [name for name in sorted(changed_paths(source, include_ignored=True))
             if name in files and (name in indexed or (source / name).exists() or (source / name).is_symlink())]
    if stage:
        git(source, "--literal-pathspecs", "add", "--force", "--", *stage)
    desired_tree = git(source, "write-tree")
    extra = set(filter(None, git(source, "diff", "--name-only", "--no-renames", "-z",
                                 base_sha, desired_tree).split("\0"))) - set(files)
    if extra:
        raise ValueError(f"desired branch changes disallowed paths relative to base: {sorted(extra)}")
    if desired_tree == git(source, "rev-parse", f"{base_sha}^{{tree}}"):
        return {"status": "noop", "changed": False, "head": head}
    pulls = github.pulls(base)
    existing = [pull for pull in pulls if pull.get("head", {}).get("ref") == head
                and pull.get("head", {}).get("repo", {}).get("full_name") == repository]
    if len(existing) > 1:
        raise RuntimeError("multiple open pull requests for explicit head/base")
    if existing and not scoped(existing[0], repository, base, robot):
        raise ValueError("refusing to update a non-robot pull request")
    marker = f"<!-- image-update:{stream_marker} -->"
    body = body.rstrip() + "\n\n" + marker + "\n"
    required_labels = set(labels) | ({purpose} if purpose else set())
    if hold:
        required_labels.add("do-not-merge/hold")
    if required_labels:
        github.ensure_labels(required_labels)
    if not expected or desired_tree != git(source, "rev-parse", f"{expected}^{{tree}}"):
        if desired_tree != git(source, "rev-parse", "HEAD^{tree}"):
            identity = dict(os.environ, GIT_AUTHOR_NAME=robot, GIT_AUTHOR_EMAIL=robot_email,
                            GIT_COMMITTER_NAME=robot, GIT_COMMITTER_EMAIL=robot_email)
            git(source, "-c", f"commit.gpgsign={'true' if sign else 'false'}", "commit", "-m", title,
                env=identity)
        git(source, "push", "--force", remote, f"HEAD:{remote_ref}")
    if existing:
        pull = existing[0]
        if not scoped(pull, repository, base, robot):
            raise ValueError("refusing to update a non-robot pull request")
        if held(pull) and not re.search(r"(?m)^\s*/hold\s*$", body):
            body += "\n\n/hold\n"
        github.update(pull["number"], title, body)
    else:
        pull = github.create(base, head, title, body)
    number = pull["number"]
    # Add only: human labels and hold labels are never replaced or removed.
    if required_labels:
        github.add_labels(number, required_labels)
    # Confirm replacement exists before closing any older eligible proposal.
    confirmed = github.pulls(base)
    replacement = next((row for row in confirmed if row["number"] == number
                        and row.get("head", {}).get("ref") == head
                        and scoped(row, repository, base, robot)), None)
    if replacement is None:
        raise RuntimeError("replacement pull request could not be confirmed")
    for old in confirmed:
        old_labels = label_names(old)
        if (supersede and old["number"] != number and scoped(old, repository, base, robot)
                and purpose in old_labels and marker in (old.get("body") or "")
                and not held(old) and not any("prod" in value.lower() or "human" in value.lower()
                                                for value in old_labels)):
            github.close(old["number"])
    return {"status": "updated", "changed": True, "head": head,
            "number": number, "url": replacement.get("html_url", pull.get("html_url", ""))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    for name in ("repository", "base", "head", "title", "body", "robot", "robot-email", "stream-marker"):
        parser.add_argument(f"--{name}", required=True)
    policy = parser.add_mutually_exclusive_group(required=True)
    policy.add_argument("--purpose")
    policy.add_argument("--no-purpose", action="store_true")
    parser.add_argument("--no-supersede", action="store_true")
    parser.add_argument("--file", action="append", dest="files", required=True)
    parser.add_argument("--label", action="append", dest="labels", default=[])
    parser.add_argument("--hold", action="store_true")
    parser.add_argument("--sign", action="store_true")
    parser.add_argument("--remote", default="origin")
    args = vars(parser.parse_args())
    no_purpose = args.pop("no_purpose")
    args["supersede"] = not args.pop("no_supersede")
    if no_purpose:
        args["purpose"] = None
    print(json.dumps(ensure_pull_request(**args), sort_keys=True))


if __name__ == "__main__":
    main()
