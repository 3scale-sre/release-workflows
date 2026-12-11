"""Finite read-only selectors for supported product builds and the approved UBI pair."""

import json
import re
import subprocess
import urllib.parse

DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
PRODUCT_TAG = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+-[0-9]+\Z")
TAG_LINE = re.compile(r"([0-9]+\.[0-9]+)(?:\.([0-9]+))?\Z")
PIN_ID = re.compile(r"[a-z][a-z0-9_-]*\Z")
PLATFORM = re.compile(r"([a-z0-9]+)/([a-z0-9]+)\Z")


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

    def manifests(self, repository, reference):
        """Map (os, architecture) to that platform's manifest digests.

        Returns an empty mapping for a single-platform manifest, where there is no
        platform metadata to compare.
        """
        separator = "@" if reference.startswith("sha256:") else ":"
        document = self._json("inspect", "--raw", f"docker://{repository}{separator}{reference}")
        if not isinstance(document, dict):
            raise ValueError("registry returned an invalid manifest document")
        rows = document.get("manifests")
        if rows is None:
            return {}
        if not isinstance(rows, list):
            raise ValueError("registry returned an invalid manifest index")
        result = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("registry returned an invalid manifest entry")
            platform = row.get("platform") or {}
            key = (platform.get("os"), platform.get("architecture"))
            digest = row.get("digest")
            if not isinstance(digest, str) or not key[0] or not key[1]:
                continue
            result.setdefault(key, []).append(digest)
        return {key: tuple(sorted(value)) for key, value in result.items()}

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


def platforms_of(rule):
    """Validate an optional declared platform list for a base-inputs pin rule."""
    platforms = rule.get("platforms")
    if platforms is None:
        return None
    if (not isinstance(platforms, list) or not platforms
            or any(not isinstance(value, str) or not PLATFORM.fullmatch(value) for value in platforms)
            or len(set(platforms)) != len(platforms)):
        raise ValueError("base-inputs platforms must be a nonempty list of unique os/architecture values")
    return platforms


def same_platform_content(registry, repository, tag, pinned, platforms):
    """True when every declared platform resolves identically at the tag and at the pin.

    A rebuilt index can change while the manifests this image builds are untouched -
    for example when only the Windows entries of a multi-platform index move. Pinning
    the new index would then rebuild and re-promote an image whose content is the same.
    Anything the registry cannot describe precisely counts as a change.
    """
    if not platforms:
        return False
    current = registry.manifests(repository, tag)
    expected = registry.manifests(repository, pinned)
    if not current or not expected:
        return False
    for platform in platforms:
        match = PLATFORM.fullmatch(platform)
        key = (match[1], match[2])
        if current.get(key) != expected.get(key):
            return False
    return True


def base_inputs(selector, pins, registry):
    """Refresh declared compiler/runtime inputs without crossing their declared line.

    Two pin modes are supported, both keyed to a reviewed repository:
    `tag-line` advances to the newest patch of the pinned minor line and refreshes
    the digest of that line when no patch is newer; `floating-tag` keeps its tag and
    refreshes the digest, which is how runtime data (CA certificates, timezone data,
    a nonroot user) moves without a compiler change. Line changes are never proposed:
    they are a reviewed recipe edit.
    """
    rules = selector.get("pins")
    if not isinstance(rules, list) or not rules:
        raise ValueError("base-inputs selector requires pin rules")
    ids = [rule.get("pin") if isinstance(rule, dict) else None for rule in rules]
    if any(not isinstance(pin, str) or not PIN_ID.fullmatch(pin) for pin in ids) or len(set(ids)) != len(ids):
        raise ValueError("base-inputs pins must be unique lowercase pin IDs")
    selected = dict(pins)
    advanced = False
    refreshed = False
    for rule in rules:
        pin = rule["pin"]
        if pin not in pins:
            raise ValueError(f"base-inputs pin {pin} is not declared by the adapter")
        repository, tag, digest = split_pin(pins[pin])
        if repository != rule.get("repository"):
            raise ValueError(f"base-inputs pin {pin} does not match the configured repository")
        mode = rule.get("mode")
        platforms = platforms_of(rule)
        if mode == "tag-line":
            line = rule.get("line")
            match = TAG_LINE.fullmatch(tag)
            if not isinstance(line, str) or not match or match[1] != line:
                raise ValueError(f"base-inputs pin {pin} does not belong to the configured line")
            newest, newest_version = None, None
            for candidate in registry.tags(repository):
                candidate_match = TAG_LINE.fullmatch(candidate)
                if not candidate_match or candidate_match[1] != line or not candidate_match[2]:
                    continue
                if newest is None or version(candidate) > newest_version:
                    newest, newest_version = candidate, version(candidate)
            remote_pinned = registry.digest(repository, tag)
            if newest is not None and version(newest) > version(tag):
                selected[pin] = f"{repository}:{newest}@{registry.digest(repository, newest)}"
                advanced = True
            elif remote_pinned != digest and not same_platform_content(
                    registry, repository, tag, digest, platforms):
                selected[pin] = f"{repository}:{tag}@{remote_pinned}"
                refreshed = True
        elif mode == "floating-tag":
            tag_line = rule.get("tag")
            if not isinstance(tag_line, str) or tag != tag_line:
                raise ValueError(f"base-inputs pin {pin} does not carry the configured floating tag")
            remote_tag = registry.digest(repository, tag)
            if remote_tag != digest and not same_platform_content(
                    registry, repository, tag, digest, platforms):
                selected[pin] = f"{repository}:{tag}@{remote_tag}"
                refreshed = True
        else:
            raise ValueError("unsupported base-inputs pin mode")
    if selected == pins:
        return []
    return [{"kind": "bump" if advanced else "refresh", "stream": expected_stream(selector, pins),
             "held": False, "pins": selected}]


def expected_stream(selector, pins):
    """The reviewed stream an update entry must declare for its selector."""
    kind = selector.get("type")
    if kind == "product-supported-stream":
        return selector["branch"]
    if kind == "ubi-pair":
        return split_pin(pins[selector.get("builder_pin", "builder")])[1]
    if kind == "base-inputs":
        rules = selector.get("pins") or []
        for rule in rules:
            if isinstance(rule, dict) and rule.get("mode") == "tag-line":
                return rule["line"]
        if rules and isinstance(rules[0], dict):
            return rules[0].get("tag")
        raise ValueError("base-inputs selector requires pin rules")
    raise ValueError("unsupported base image selector type")


def select(selector, pins, registry=None, compare_ref=compare):
    registry = registry or Skopeo()
    if selector.get("type") == "product-supported-stream":
        return product_supported_stream(selector, pins, registry, compare_ref)
    if selector.get("type") == "ubi-pair":
        return ubi_pair(selector, pins, registry)
    if selector.get("type") == "base-inputs":
        return base_inputs(selector, pins, registry)
    raise ValueError("unsupported base image selector type")
