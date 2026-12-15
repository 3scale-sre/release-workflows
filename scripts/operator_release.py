#!/usr/bin/env python3
"""One writer for operator versions, immutable artifacts and the OLM catalog."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from registry import Registry

VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-alpha\.(\d+))?\Z")

# Operator packages this implementation publishes. Each one names a repository
# under 3scale-sre/ that carries the release-* Makefile contract.
SUPPORTED_PACKAGES = ("marin3r", "saas-operator", "prometheus-exporter-operator")
PHASES = ("reserved", "prepared", "operator", "bundle-prepared", "bundle", "catalog-ready", "catalog", "published")


def version_key(value):
    match = VERSION.fullmatch(value)
    if not match:
        raise ValueError(f"unsupported operator version: {value}")
    major, minor, patch, alpha = match.groups()
    return int(major), int(minor), int(patch), int(alpha) if alpha else float("inf")


def next_version(current, mode, override=""):
    major, minor, patch, counter = version_key(current)
    if override:
        if mode == "alpha" or not re.fullmatch(r"\d+\.\d+\.\d+", override):
            raise ValueError("version_override must be a stable X.Y.Z version")
        if version_key(override) <= version_key(current):
            raise ValueError("version_override must advance the current release line")
        return override
    if mode == "stable-minor":
        return f"{major}.{minor + 1}.0"
    if mode == "stable-patch":
        return f"{major}.{minor}.{patch if counter != float('inf') else patch + 1}"
    if mode != "alpha":
        raise ValueError(f"unknown release mode: {mode}")
    if counter == float("inf"):
        patch, counter = patch + 1, 0
    return f"{major}.{minor}.{patch}-alpha.{int(counter) + 1}"


class Publisher:
    def __init__(self, source, state_dir, package, mode, request_id, override="", registry=None):
        self.source = Path(source).resolve()
        self.state_dir = Path(state_dir).resolve()
        if package not in SUPPORTED_PACKAGES:
            raise ValueError("package must be one of " + ", ".join(SUPPORTED_PACKAGES))
        self.package, self.mode, self.request_id, self.override = package, mode, str(request_id), override
        self.registry = registry or Registry()
        self.environment = dict(os.environ, GIT_AUTHOR_NAME="3scale-robot", GIT_AUTHOR_EMAIL="3scale-operations@redhat.com",
                                GIT_COMMITTER_NAME="3scale-robot", GIT_COMMITTER_EMAIL="3scale-operations@redhat.com")
        self.state = {"schema": 2, "releases": []}
        self.head = ""

    def command(self, *args, capture=False, cwd=None, input=None):
        directory = Path(cwd or self.source)
        environment = dict(self.environment, PWD=str(directory))
        result = subprocess.run(args, cwd=directory, env=environment, check=True,
                                text=True, input=input, stdout=subprocess.PIPE if capture else None)
        return result.stdout.strip() if capture else None

    def git(self, *args, capture=True, **kwargs):
        return self.command("git", "-c", "commit.gpgsign=false", *args, capture=capture, **kwargs)

    def make(self, target, record, **variables):
        self.command("make", target, f"VERSION={record['version']}", f"CHANNEL={record['channel']}",
                     *(f"{key}={value}" for key, value in variables.items()))

    def load(self):
        self.git("fetch", "origin", "+refs/heads/main:refs/remotes/origin/main",
                 "+refs/heads/catalog:refs/remotes/origin/catalog", "--tags", capture=False)
        self.head = self.git("rev-parse", "origin/catalog")
        self.git("worktree", "add", "--detach", str(self.state_dir), self.head, capture=False)
        path = self.state_dir / "release-state.json"
        if path.exists():
            self.state = json.loads(path.read_text())
            if self.state.get("schema") != 2:
                raise ValueError("unsupported catalog release-state schema")
        if not (self.state_dir / "catalog" / self.package).is_dir():
            raise RuntimeError("catalog branch has no initial catalog; apply the platform bootstrap before migration")
        if not path.exists():
            initial_makefile = self.state_dir / "Makefile"
            if not initial_makefile.is_file():
                raise RuntimeError("initial catalog branch has no release VERSION")
            makefile = initial_makefile.read_text()
            match = re.search(r"^VERSION\s*\?=\s*(\S+)", makefile, re.MULTILINE)
            if not match:
                raise RuntimeError("initial catalog branch has no release VERSION")
            version_key(match.group(1))
            self.state["baseline"] = match.group(1)

    def image(self, record, role):
        suffix = "" if role == "operator" else f"-{role}"
        return f"quay.io/3scale-sre/{self.package}{suffix}:v{record['version']}"

    def current_version(self):
        if self.state["releases"]:
            return self.state["releases"][-1]["version"]
        return self.state["baseline"]

    def occupied(self, version):
        tags = self.git("tag", "--list", f"v{version}", f"api/v{version}")
        catalog = self.state_dir / "catalog" / self.package / "objects" / f"{self.package}.v{version}.clusterserviceversion.yaml"
        if tags or catalog.exists() or any(r["version"] == version for r in self.state["releases"]):
            return True
        candidate = {"version": version}
        # Legacy unmerged release PRs may have published images without a catalog/tag.
        return any(self.registry.digest(self.image(candidate, role)) is not None
                   for role in ("operator", "bundle", "catalog"))

    def plan(self):
        version = next_version(self.current_version(), self.mode, self.override)
        while self.occupied(version):
            if self.mode != "alpha":
                raise RuntimeError(f"v{version} is already reserved or published")
            version = next_version(version, "alpha")
        return version

    @staticmethod
    def copy_artifacts(origin, destination):
        for name in ("catalog", "bundle"):
            target = destination / name
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            if (origin / name).exists():
                shutil.copytree(origin / name, target, symlinks=True)

    def checkpoint(self, record, phase):
        self.git("add", "-A", capture=False)
        # Development branches ignore generated outputs. Release snapshots must
        # retain them, including the exact prepared bundle needed after a crash.
        for name in ("catalog", "bundle", "bundle.Dockerfile"):
            if (self.source / name).exists():
                self.git("add", "--force", "--", name, capture=False)
        tree = self.git("write-tree")
        snapshot = self.git("rev-parse", "HEAD")
        if tree != self.git("rev-parse", "HEAD^{tree}"):
            snapshot = self.git("commit-tree", tree, "-p", snapshot,
                                input=f"release source: v{record['version']} ({phase})\n")
            self.git("reset", "--hard", snapshot, capture=False)
        record["worktree"] = snapshot
        record["phase"] = phase
        if phase == "catalog":
            record["snapshot"] = snapshot

        # Keep the protected branch's checkout artifact-only. Source snapshots
        # remain separate commits, reachable through checkpoint merge parents.
        for child in self.state_dir.iterdir():
            if child.name in (".git", "catalog", "bundle", "release-state.json"):
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        self.copy_artifacts(self.source, self.state_dir)
        (self.state_dir / "release-state.json").write_text(json.dumps(self.state, indent=2) + "\n")
        self.git("add", "-A", cwd=self.state_dir, capture=False)
        state_tree = self.git("write-tree", cwd=self.state_dir)
        parents = ["-p", self.head]
        result = subprocess.run(["git", "merge-base", "--is-ancestor", snapshot, self.head],
                                cwd=self.source, env=self.environment)
        if result.returncode == 1:
            parents += ["-p", snapshot]
        elif result.returncode != 0:
            raise RuntimeError("cannot determine release snapshot ancestry")
        commit = self.git("commit-tree", state_tree, *parents,
                          input=f"release: {record['channel']} v{record['version']} ({phase})\n")
        self.git("push", "origin", f"{commit}:refs/heads/catalog", capture=False)
        self.head = commit
        self.git("update-ref", "refs/remotes/origin/catalog", commit, capture=False)
        self.git("reset", "--hard", commit, cwd=self.state_dir, capture=False)
        return commit

    def reserve(self, source, version):
        self.git("checkout", "--detach", source, capture=False)
        self.copy_artifacts(self.state_dir, self.source)
        # Dockerfiles are source-owned after migration, not generated catalog state.
        (self.source / "catalog" / f"{self.package}.Dockerfile").unlink(missing_ok=True)
        record = {"version": version, "channel": "alpha" if self.mode == "alpha" else "stable",
                  "source": source, "request": self.request_id, "phase": "reserved", "digests": {},
                  "catalog_base": self.head}
        self.state["releases"].append(record)
        self.checkpoint(record, "reserved")
        return record

    def at_least(self, record, phase):
        return PHASES.index(record["phase"]) >= PHASES.index(phase)

    def publish_image(self, record, role):
        image = self.image(record, role)
        digest = self.registry.digest(image)
        recorded = record["digests"].get(role)
        if recorded and digest != recorded:
            raise RuntimeError(f"immutable image changed or disappeared: {image}")
        if digest is None:
            self.make(f"release-{role}-build", record)
            self.make(f"release-{role}-push", record)
            digest = self.registry.digest(image)
            if digest is None:
                raise RuntimeError(f"image was not published: {image}")
        record["digests"][role] = digest
        return image.rsplit(":", 1)[0] + "@" + digest

    def ensure_tag(self, tag, commit):
        remote = self.git("ls-remote", "--refs", "origin", f"refs/tags/{tag}")
        if remote:
            if remote.split()[0] != commit:
                raise RuntimeError(f"refusing to move existing tag {tag}")
            return
        self.git("push", "origin", f"{commit}:refs/tags/{tag}", capture=False)

    def publish_release(self, record):
        tag, snapshot = f"v{record['version']}", record["snapshot"]
        self.ensure_tag(tag, snapshot)
        if record["channel"] == "stable":
            self.ensure_tag(f"api/{tag}", snapshot)
        # List, rather than treating every failed `release view` as absence.
        releases = json.loads(self.command("gh", "api", "--paginate", "--slurp",
                              f"repos/{os.environ['GITHUB_REPOSITORY']}/releases?per_page=100", capture=True))
        existing = next((release for page in releases for release in page if release["tag_name"] == tag), None)
        if existing:
            if existing["draft"] or existing["prerelease"] != (record["channel"] == "alpha"):
                raise RuntimeError(f"existing GitHub release has incompatible state: {tag}")
            return
        self.command("gh", "release", "create", tag, "--verify-tag", "--title", tag,
                     "--notes", f"Source: {record['source']}\nRelease snapshot: {snapshot}\n"
                     + "\n".join(f"{role}: {digest}" for role, digest in record["digests"].items()),
                     "--prerelease" if record["channel"] == "alpha" else "--latest")

    def execute(self, record):
        self.git("checkout", "--detach", record["worktree"], capture=False)
        if not self.at_least(record, "prepared"):
            self.make("release-prepare", record)
            self.make("release-check", record)
            self.checkpoint(record, "prepared")
        operator = self.publish_image(record, "operator")
        if not self.at_least(record, "operator"):
            self.checkpoint(record, "operator")
        if not self.at_least(record, "bundle-prepared"):
            self.make("release-bundle", record, IMG=operator)
            self.make("release-bundle-validate", record)
            self.checkpoint(record, "bundle-prepared")
        bundle = self.publish_image(record, "bundle")
        if not self.at_least(record, "bundle"):
            self.checkpoint(record, "bundle")
        if not self.at_least(record, "catalog-ready"):
            self.make("release-catalog", record, BUNDLE_IMGS=bundle)
            self.checkpoint(record, "catalog-ready")
        self.publish_image(record, "catalog")
        if not self.at_least(record, "catalog"):
            self.checkpoint(record, "catalog")
        self.publish_release(record)
        self.registry.promote(self.image(record, "catalog"), record["digests"]["catalog"])
        self.checkpoint(record, "published")
        print(f"Published {record['channel']} v{record['version']} from {record['source']}", flush=True)

    def abandon(self, record, reason):
        if record["phase"] in ("published", "abandoned"):
            raise RuntimeError("only an unfinished release can be abandoned")
        for tag in (f"v{record['version']}", f"api/v{record['version']}"):
            if self.git("ls-remote", "--refs", "origin", f"refs/tags/{tag}"):
                raise RuntimeError(f"cannot abandon tagged release {tag}")
        catalog_digest = self.registry.digest(self.image(record, "catalog"))
        latest = self.image(record, "catalog").rsplit(":", 1)[0] + ":latest"
        if catalog_digest and self.registry.digest(latest) == catalog_digest:
            raise RuntimeError("cannot abandon a catalog already exposed through latest")
        self.git("checkout", "--detach", record["worktree"], capture=False)
        self.git("restore", "--source", record["catalog_base"], "--staged", "--worktree", "--", "catalog", capture=False)
        if self.git("ls-tree", "--name-only", record["catalog_base"], "--", "bundle"):
            self.git("restore", "--source", record["catalog_base"], "--staged", "--worktree", "--", "bundle", capture=False)
        elif (self.source / "bundle").exists():
            shutil.rmtree(self.source / "bundle")
        record["abandon_reason"] = reason
        self.checkpoint(record, "abandoned")
        print(f"Abandoned v{record['version']}: {reason}", flush=True)

    def catalog_respin_record(self, source, pending):
        """The published release a base-only main change re-cuts, or None.

        A catalog Dockerfile change is not a source release: it rebuilds the image that
        serves the same packages, channels and CSVs on a different base. Cutting a
        version for it would add a bundle, a channel entry and a GitHub release with no
        operator change, so it republishes the current catalog instead. The test is
        deliberately exact: one path, nothing else in the range. Anything broader (a
        Dockerfile plus source) takes the release path, which rebuilds the catalog too.
        """
        if self.mode != "alpha" or pending:
            return None
        published = [record for record in self.state["releases"] if record["phase"] == "published"]
        if not published or published[-1]["source"] == source:
            return None
        changed = self.git("diff", "--name-only", published[-1]["source"], source).split()
        return dict(published[-1]) if set(changed) == {"catalog.Dockerfile"} else None

    def republish_catalog(self, source, record):
        """Rebuild the served catalog image on the newly pinned base without releasing.

        The versioned catalog tag is never moved: it records what that release shipped,
        and publish_image() refuses to move a recorded digest. The respin publishes an
        immutable `v<version>-base<source>` candidate and points `:latest` at it, which is
        the mutable stream pointer the CatalogSource already polls. OLM then serves the
        same content from a different base, so no Subscription or CSV changes.
        """
        repository = self.image(record, "catalog").rsplit(":", 1)[0]
        candidate = f"{repository}:v{record['version']}-base{source[:7]}"
        if self.registry.digest(candidate) is not None:
            print(f"Catalog base respin for {source[:7]} is already published; nothing to do", flush=True)
            return
        self.git("checkout", "--detach", source, capture=False)
        self.copy_artifacts(self.state_dir, self.source)
        # Dockerfiles are source-owned after migration, not generated catalog state.
        (self.source / "catalog" / f"{self.package}.Dockerfile").unlink(missing_ok=True)
        self.make("release-catalog-build", record, CATALOG_IMG=candidate)
        self.make("release-catalog-push", record, CATALOG_IMG=candidate)
        digest = self.registry.digest(candidate)
        if digest is None:
            raise RuntimeError(f"catalog base respin was not published: {candidate}")
        self.registry.promote(candidate, digest)
        print(f"Republished the v{record['version']} catalog on the pinned base from "
              f"{source[:7]}: {candidate}", flush=True)

    def run(self, dry_run=False, abandon_version="", abandon_reason=""):
        self.load()
        source = self.git("rev-parse", "origin/main")
        pending = [record for record in self.state["releases"] if record["phase"] not in ("published", "abandoned")]
        if len(pending) > 1:
            raise RuntimeError("catalog state contains multiple unfinished releases")
        if abandon_version:
            if dry_run or not abandon_reason.strip():
                raise ValueError("abandonment requires a reason and cannot be combined with dry_run")
            if any(record["version"] == abandon_version and record["phase"] == "abandoned"
                   and record["abandon_reason"] == abandon_reason for record in self.state["releases"]):
                print(f"v{abandon_version} was already abandoned for this reason", flush=True)
                return
            if not pending or pending[0]["version"] != abandon_version:
                raise ValueError("abandon_version must name the exact pending release")
            self.abandon(pending[0], abandon_reason)
            return
        respin = self.catalog_respin_record(source, pending)
        if dry_run:
            print(json.dumps({"source": source, "catalog_respin": respin is not None,
                              "version": None if respin else self.plan(), "pending": pending}, indent=2))
            return
        for record in pending:
            # A corrected main may replace a failed alpha only before any image
            # exists. Once published, recovery keeps the original source/version.
            if (record["channel"] == "alpha" and record["source"] != source
                    and not any(self.registry.digest(self.image(record, role))
                                for role in ("operator", "bundle", "catalog"))):
                self.abandon(record, f"Superseded before artifact publication by main@{source}")
            else:
                self.execute(record)
        if respin:
            self.republish_catalog(source, respin)
            return
        if any(record["request"] == self.request_id and record["phase"] == "published"
               for record in self.state["releases"]):
            print("This workflow request is already published; nothing to do", flush=True)
            return
        if (self.mode == "alpha" and self.state["releases"]
                and self.state["releases"][-1]["phase"] == "published"
                and self.state["releases"][-1]["source"] == source):
            print("Current main is already published; nothing to do", flush=True)
            return
        record = self.reserve(source, self.plan())
        self.execute(record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--package", required=True, choices=SUPPORTED_PACKAGES)
    parser.add_argument("--mode", required=True, choices=("alpha", "stable-patch", "stable-minor"))
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--version-override", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--abandon-version", default="")
    parser.add_argument("--abandon-reason", default="")
    args = parser.parse_args()
    expected = f"3scale-sre/{args.package}"
    if os.environ.get("GITHUB_REPOSITORY") != expected:
        parser.error(f"refusing publication outside {expected}")
    actor = subprocess.run(["gh", "api", "user", "--jq", ".login"], check=True, text=True, capture_output=True).stdout.strip()
    if actor != "3scale-robot":
        parser.error("BUMP_TOKEN must authenticate as 3scale-robot")
    Publisher(args.source, args.state_dir, args.package, args.mode, args.request_id,
              args.version_override).run(args.dry_run, args.abandon_version, args.abandon_reason)


if __name__ == "__main__":
    main()
