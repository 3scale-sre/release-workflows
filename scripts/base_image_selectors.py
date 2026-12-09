"""Finite read-only selectors for supported product builds and the approved UBI pair."""

import json
import re
import subprocess
import urllib.parse

DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
PRODUCT_TAG = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+-[0-9]+\Z")


def split_pin(value):
    if not isinstance(value, str) or "@" not in value:
        raise ValueError("pins must be full repository:tag@sha256 references")
    image, digest = value.rsplit("@", 1)
    repository, tag = image.rsplit(":", 1)
    if "/" not in repository or not tag or not DIGEST.fullmatch(digest):
        raise ValueError(f"invalid immutable pin: {value}")
    return repository, tag, digest


def version(tag):
    return tuple(int(part) for part in re.split(r"[.-]", tag))


class Skopeo:
    """Use existing Docker auth configuration; failures must never mean 'current'."""

    def _json(self, *args):
        result = subprocess.run(["skopeo", *args], check=True, text=True, capture_output=True)
        return json.loads(result.stdout)

    def tags(self, repository):
        tags = self._json("list-tags", f"docker://{repository}")["Tags"]
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("invalid registry tag listing")
        return tags

    def digest(self, repository, tag):
        result = subprocess.run([
            "skopeo", "inspect", "--format", "{{.Digest}}", f"docker://{repository}:{tag}",
        ], check=True, text=True, capture_output=True).stdout.strip()
        if not DIGEST.fullmatch(result):
            raise ValueError("registry returned an invalid digest")
        return result

    def labels(self, repository, digest):
        return self._json("inspect", "--config", f"docker://{repository}@{digest}").get("config", {}).get("Labels") or {}


def compare(upstream, commit, branch):
    path = f"repos/{upstream}/compare/{urllib.parse.quote(commit, safe='')}...{urllib.parse.quote(branch, safe='')}"
    result = subprocess.run(["gh", "api", path], check=True, text=True, capture_output=True)
    return json.loads(result.stdout)["status"]


def product_supported_stream(selector, pins, registry, compare_ref=compare):
    pin = selector.get("pin", "base")
    repository, pinned_tag, pinned_digest = split_pin(pins[pin])
    if repository != selector["repository"] or not PRODUCT_TAG.fullmatch(pinned_tag):
        raise ValueError("product pin does not match the configured repository/release tag")
    tags = sorted((tag for tag in registry.tags(repository) if PRODUCT_TAG.fullmatch(tag)), key=version)
    if pinned_tag not in tags:
        raise ValueError("pinned product tag is missing from the registry")
    remote_pinned = registry.digest(repository, pinned_tag)
    candidates = [tag for tag in reversed(tags) if version(tag) > version(pinned_tag)]
    if remote_pinned != pinned_digest:
        candidates.append(pinned_tag)
    ignored = []
    for tag in candidates:
        digest = remote_pinned if tag == pinned_tag else registry.digest(repository, tag)
        labels = registry.labels(repository, digest)
        commit = labels.get("upstream_ref")
        repo = labels.get("upstream_repo", "").removesuffix(".git")
        if not commit or repo != f"https://github.com/{selector['upstream_repo']}":
            ignored.append({"tag": tag, "reason": "missing or foreign upstream provenance"})
            continue
        state = compare_ref(selector["upstream_repo"], commit, selector["branch"])
        if state not in ("identical", "ahead", "behind", "diverged"):
            raise ValueError(f"unexpected upstream compare status: {state}")
        if state not in ("identical", "ahead"):
            ignored.append({"tag": tag, "reason": f"not on supported branch ({state})"})
            continue
        selected = dict(pins, **{pin: f"{repository}:{tag}@{digest}"})
        return [{"kind": "current", "stream": selector["branch"], "held": False,
                 "pins": selected, "mode": "rebuild" if tag == pinned_tag else "bump",
                 "upstream_ref": commit, "branch_state": state, "ignored": ignored}]
    return []


def ubi_pair(selector, pins, registry):
    builder_pin = selector.get("builder_pin", "builder")
    runtime_pin = selector.get("runtime_pin", "runtime")
    builder, tag, _ = split_pin(pins[builder_pin])
    runtime, runtime_tag, _ = split_pin(pins[runtime_pin])
    builder_match = re.fullmatch(r"registry\.access\.redhat\.com/ubi(9|10)/(ubi|ubi-minimal)", builder)
    runtime_match = re.fullmatch(r"registry\.access\.redhat\.com/ubi(9|10)/(ubi|ubi-minimal)", runtime)
    if not builder_match or not runtime_match or builder_match[1] != runtime_match[1]:
        raise ValueError("UBI selector supports only approved same-major UBI9/UBI10 repositories")
    major = builder_match[1]
    if tag != runtime_tag or not re.fullmatch(rf"{major}\.[0-9]+", tag):
        raise ValueError("UBI pins must use the same stream tag and repository major")
    listings = {repo: {value for value in registry.tags(repo)
                       if re.fullmatch(rf"{major}\.[0-9]+", value)}
                for repo in dict.fromkeys((builder, runtime))}
    streams = listings[builder] & listings[runtime]
    if not streams or tag not in streams:
        raise ValueError("pinned UBI stream is missing from the registry")
    newest = max(streams, key=version)
    proposals = []
    resolved = {}
    # Current fixes and held upgrades are independent proposals from the same base.
    for stream, kind, hold in [(tag, "current", False), (newest, "stream-change", True)]:
        if kind == "stream-change" and version(newest) <= version(tag):
            continue
        selected = dict(pins)
        for name, repo in dict([(builder_pin, builder), (runtime_pin, runtime)]).items():
            if (repo, stream) not in resolved:
                resolved[repo, stream] = registry.digest(repo, stream)
            selected[name] = f"{repo}:{stream}@{resolved[repo, stream]}"
        if selected != pins:
            proposals.append({"kind": kind, "stream": stream, "held": hold, "pins": selected})
    return proposals


def select(selector, pins, registry=None, compare_ref=compare):
    registry = registry or Skopeo()
    if selector.get("type") == "product-supported-stream":
        return product_supported_stream(selector, pins, registry, compare_ref)
    if selector.get("type") == "ubi-pair":
        return ubi_pair(selector, pins, registry)
    raise ValueError("unsupported base image selector type")
