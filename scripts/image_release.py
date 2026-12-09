#!/usr/bin/env python3
"""Missing-only, provenance-checked publication of recipe image candidates."""

import argparse
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from image_recipe import load_recipe, safe_path
from registry import Registry, normalize_platform

TOKEN = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
IMMUTABLE_IMAGE = re.compile(r"[^\s/@]+/[^\s@]+@sha256:[0-9a-f]{64}\Z")
LABEL_PREFIX = "io.github.release-workflows."


def candidate_tag(variant, build_number, source_sha):
    if not TOKEN.fullmatch(variant) or not re.fullmatch(r"[1-9][0-9]*", str(build_number)):
        raise ValueError("variant and positive numeric build number are required")
    if not SHA.fullmatch(source_sha):
        raise ValueError("source SHA must be a full lowercase Git object ID")
    tag = f"{variant}-ci-{build_number}-{source_sha[:12]}"
    if len(tag) > 128:
        raise ValueError("candidate tag exceeds the registry tag length limit")
    return tag


def candidate_order(tag):
    """Numeric ordering within one variant family (never lexical build ordering)."""
    match = re.fullmatch(r"(.+)-ci-([1-9][0-9]*)-([0-9a-f]{12})", tag)
    if not match or not TOKEN.fullmatch(match[1]):
        raise ValueError(f"not an image candidate tag: {tag}")
    return match[1], int(match[2]), match[3]


def git(source, *arguments):
    return subprocess.run(["git", "-C", str(source), *arguments], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def changed_paths(source, base_sha, source_sha):
    """Use both rename endpoints and deletions; unavailable history is an error."""
    if not SHA.fullmatch(base_sha) or not SHA.fullmatch(source_sha):
        raise ValueError("change base and source SHA must be full Git object IDs")
    for revision in (base_sha, source_sha):
        git(source, "cat-file", "-e", revision + "^{commit}")
    changed = git(source, "diff", "--name-only", "--no-renames", "-z",
                  base_sha + ".." + source_sha, "--")
    return {os.fsdecode(path) for path in changed.split(b"\0") if path}


def matches_source_path(path, pattern):
    """Literal paths include descendants; glob * is one segment and ** is recursive."""
    pattern = Path(pattern).as_posix().rstrip("/")
    if not any(character in pattern for character in "*?["):
        return pattern == "." or path == pattern or path.startswith(pattern + "/")
    parts, patterns = path.split("/"), pattern.split("/")

    def match(part_index, pattern_index):
        if pattern_index == len(patterns):
            return part_index == len(parts)
        if patterns[pattern_index] == "**":
            return match(part_index, pattern_index + 1) or (
                part_index < len(parts) and match(part_index + 1, pattern_index))
        return (part_index < len(parts)
                and fnmatch.fnmatchcase(parts[part_index], patterns[pattern_index])
                and match(part_index + 1, pattern_index + 1))

    return match(0, 0)


def relevant_changes(source, recipe_path, recipe, base_sha, source_sha):
    paths = set(recipe["source_paths"])
    paths.add(Path(recipe_path).as_posix())
    for image in recipe["images"]:
        paths.add(image["dockerfile"])
        paths.add((Path(image["context"]) / ".dockerignore").as_posix())
        paths.add(image["dockerfile"] + ".dockerignore")
    return sorted(path for path in changed_paths(source, base_sha, source_sha)
                  if any(matches_source_path(path, root) for root in paths))


def validate_images(source, recipe):
    variants = set()
    if not recipe.get("images"):
        raise ValueError("an image recipe requires at least one image")
    for image in recipe["images"]:
        required = {"variant", "repository", "context", "dockerfile", "platforms",
                    "build_args", "base_inputs", "checks", "ownership"}
        if not required <= image.keys():
            raise ValueError("image recipe is missing required image fields")
        ownership = image["ownership"]
        if (not isinstance(ownership, dict)
                or any(not isinstance(ownership.get(key), str) or not ownership[key]
                       for key in ("runtime_profile", "owner"))
                or not isinstance(ownership.get("update_sources"), list)
                or not ownership["update_sources"]
                or any(not isinstance(value, str) or not value
                       for value in ownership["update_sources"])):
            raise ValueError("image ownership requires runtime_profile, owner and update_sources")
        variant = image["variant"]
        if not isinstance(variant, str) or not TOKEN.fullmatch(variant) or variant in variants:
            raise ValueError("image variants must be unique lowercase tokens")
        variants.add(variant)
        repository = image["repository"]
        if (not isinstance(repository, str) or not re.fullmatch(
                r"[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._-]+(?:/[a-z0-9._-]+)*", repository)
                or not any(marker in repository.split("/", 1)[0] for marker in (".", ":"))
                and repository.split("/", 1)[0] != "localhost"):
            raise ValueError("image repository must include its registry host and repository path")
        if not safe_path(source, image["context"]).is_dir():
            raise ValueError("image context must be a directory")
        if not safe_path(source, image["dockerfile"]).is_file():
            raise ValueError("image Dockerfile must be a file")
        platforms = image["platforms"]
        if not isinstance(platforms, list) or not platforms:
            raise ValueError("image platforms must be unique explicit Linux platforms")
        normalized = [normalize_platform(platform) for platform in platforms]
        if any(not platform.startswith("linux/") for platform in normalized) or len(normalized) != len(set(normalized)):
            raise ValueError("image platforms must be unique explicit Linux platforms")
        arguments, inputs = image["build_args"], image["base_inputs"]
        if not isinstance(arguments, dict) or not isinstance(inputs, dict):
            raise ValueError("build_args and base_inputs must be objects")
        for name, value in {**arguments, **inputs}.items():
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError("build argument/input IDs must be shell-style identifiers")
            if not isinstance(value, str) or "\0" in value:
                raise ValueError("build argument/input values must be strings")
        if arguments.keys() & inputs.keys():
            raise ValueError("base input IDs cannot be overridden by build_args")
        if any(not IMMUTABLE_IMAGE.fullmatch(value)
               or not any(marker in value.split("/", 1)[0] for marker in (".", ":"))
               and value.split("/", 1)[0] != "localhost" for value in inputs.values()):
            raise ValueError("base inputs require full digest-pinned image references")
        checks = image["checks"]
        if not isinstance(checks, list) or not checks:
            raise ValueError("every image requires at least one check")
        for command in checks:
            if (not isinstance(command, list) or not command
                    or any(not isinstance(arg, str) or "\0" in arg for arg in command)
                    or not command[0]):
                raise ValueError("checks must be nonempty argv arrays")
        if "target" in image and (not isinstance(image["target"], str) or not image["target"]):
            raise ValueError("image target must be a nonempty string")


class Publisher:
    def __init__(self, source, recipe, source_sha, change_base_sha, implementation_ref,
                 build_number, run_id, *, repository=None, force_rebuild=False,
                 dry_run=False, check_inputs=False, registry=None):
        self.source = Path(source).resolve()
        self.recipe_path = recipe
        self.source_sha, self.change_base_sha = source_sha, change_base_sha
        self.implementation_ref = implementation_ref
        self.build_number, self.run_id = str(build_number), str(run_id)
        self.repository = repository or os.environ.get("GITHUB_REPOSITORY", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository):
            raise ValueError("GITHUB_REPOSITORY or an explicit owner/repository is required")
        if not isinstance(implementation_ref, str) or not re.fullmatch(r"[0-9a-f]{40}", implementation_ref):
            raise ValueError("implementation_ref must be a full lowercase 40-character commit SHA")
        if not re.fullmatch(r"[1-9][0-9]*", self.run_id):
            raise ValueError("run_id must be a positive numeric stable workflow run ID")
        self.force_rebuild, self.dry_run = force_rebuild, dry_run
        self.check_inputs = check_inputs
        self.registry = registry if registry is not None else Registry()
        self.recipe = load_recipe(self.source, recipe)
        validate_images(self.source, self.recipe)
        self.recipe_digest = "sha256:" + hashlib.sha256(
            safe_path(self.source, recipe).read_bytes()).hexdigest()
        for image in self.recipe["images"]:
            candidate_tag(image["variant"], self.build_number, source_sha)

    def labels(self, image):
        tag = candidate_tag(image["variant"], self.build_number, self.source_sha)
        return {
            "org.opencontainers.image.source": "https://github.com/" + self.repository,
            "org.opencontainers.image.revision": self.source_sha,
            "org.opencontainers.image.version": tag,
            LABEL_PREFIX + "repository": image["repository"],
            LABEL_PREFIX + "producer": self.recipe["producer"],
            LABEL_PREFIX + "variant": image["variant"],
            LABEL_PREFIX + "run-id": self.run_id,
            LABEL_PREFIX + "build-number": self.build_number,
            LABEL_PREFIX + "implementation-ref": self.implementation_ref,
            LABEL_PREFIX + "recipe-sha256": self.recipe_digest,
            LABEL_PREFIX + "base-inputs": json.dumps(image["base_inputs"], sort_keys=True,
                                                     separators=(",", ":")),
        }

    def validate_existing(self, image, inspection):
        if {normalize_platform(platform) for platform in inspection["platforms"]} != {
                normalize_platform(platform) for platform in image["platforms"]}:
            raise RuntimeError(f"candidate has conflicting runnable platforms: {image['variant']}")
        labels = self.labels(image)
        for actual in inspection["platforms"].values():
            if any(actual.get(key) != value for key, value in labels.items()):
                raise RuntimeError(f"candidate has missing/conflicting provenance: {image['variant']}")
        digest = inspection["digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise RuntimeError("candidate inspection did not return an immutable digest")
        return digest

    def verify_source(self):
        if git(self.source, "rev-parse", "HEAD").decode().strip() != self.source_sha:
            raise RuntimeError("source checkout HEAD does not equal requested source SHA")
        if git(self.source, "status", "--porcelain=v1", "-z", "--untracked-files=normal"):
            raise RuntimeError("source checkout must be clean, including nonignored untracked files")

    def execute(self, command, *, environment=None):
        subprocess.run(command, cwd=self.source, env=environment, check=True)

    def build_and_check(self, image, reference):
        command = ["docker", "buildx", "build", "--platform", ",".join(image["platforms"]),
                   "--load", "--tag", reference, "--file", image["dockerfile"]]
        if image.get("target"):
            command.extend(("--target", image["target"]))
        for key, value in sorted({**image["build_args"], **image["base_inputs"]}.items()):
            command.extend(("--build-arg", f"{key}={value}"))
        for key, value in sorted(self.labels(image).items()):
            command.extend(("--label", f"{key}={value}"))
        command.append(image["context"])
        self.execute(command)
        for platform in image["platforms"]:
            environment = dict(os.environ, IMAGE_REF=reference, SOURCE_SHA=self.source_sha,
                               VARIANT=image["variant"], PLATFORM=platform,
                               RECIPE_PATH=str(safe_path(self.source, self.recipe_path)))
            for check in image["checks"]:
                self.execute(check, environment=environment)
        self.verify_source()

    def run(self):
        self.verify_source()
        if self.force_rebuild and not self.change_base_sha:
            changed = []
        else:
            changed = relevant_changes(self.source, self.recipe_path, self.recipe,
                                       self.change_base_sha, self.source_sha)
        result = {"schema_version": 1, "producer": self.recipe["producer"],
                  "source_sha": self.source_sha, "build_number": self.build_number,
                  "run_id": self.run_id, "changed_paths": changed, "images": []}
        if self.check_inputs:
            return dict(result, status="planned" if changed or self.force_rebuild else "unchanged",
                        complete=False)
        if not changed and not self.force_rebuild:
            return dict(result, status="unchanged", complete=False)
        # Inspect every output before mutating any: one conflicting pair member is fatal.
        for image in self.recipe["images"]:
            tag = candidate_tag(image["variant"], self.build_number, self.source_sha)
            reference = image["repository"] + ":" + tag
            inspection = self.registry.inspect(reference)
            digest = self.validate_existing(image, inspection) if inspection is not None else None
            result["images"].append({"variant": image["variant"], "repository": image["repository"],
                                     "tag": tag, "reference": reference, "digest": digest,
                                     "reused": digest is not None, "platforms": image["platforms"],
                                     "source_sha": self.source_sha, "build_id": self.build_number,
                                     "base_inputs": dict(image["base_inputs"]),
                                     "implementation_ref": self.implementation_ref})
        if self.dry_run:
            return dict(result, status="planned", complete=False)
        for image, output in zip(self.recipe["images"], result["images"]):
            if output["digest"] is not None:
                continue
            self.build_and_check(image, output["reference"])
            # Recheck after the potentially long build/check phase; never overwrite a conflict.
            inspection = self.registry.inspect(output["reference"])
            if inspection is None:
                self.execute(["docker", "push", output["reference"]])
                inspection = self.registry.inspect(output["reference"])
            else:
                output["reused"] = True
            if inspection is None:
                raise RuntimeError(f"pushed candidate is absent: {output['reference']}")
            output["digest"] = self.validate_existing(image, inspection)
        # Re-read the complete set: completion never represents a partially published pair.
        for image, output in zip(self.recipe["images"], result["images"]):
            inspection = self.registry.inspect(output["reference"])
            if inspection is None or self.validate_existing(image, inspection) != output["digest"]:
                raise RuntimeError(f"candidate changed/disappeared before completion: {output['reference']}")
        return dict(result, status="published", complete=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "recipe", "source-sha", "change-base-sha", "implementation-ref",
                 "build-number", "run-id"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--force-rebuild", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check-inputs", action="store_true")
    parser.add_argument("--output")
    args = vars(parser.parse_args(argv))
    output = args.pop("output")
    result = Publisher(**args).run()
    serialized = json.dumps(result, sort_keys=True)
    if output:
        Path(output).write_text(serialized + "\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
            stream.write("result=" + serialized + "\n")
            stream.write("complete=" + str(result["complete"]).lower() + "\n")
            stream.write("publication_complete=" + str(result["complete"]).lower() + "\n")
            stream.write("status=" + result["status"] + "\n")
            stream.write("images_json=" + json.dumps(result["images"], sort_keys=True) + "\n")
            stream.write("source_sha=" + result["source_sha"] + "\n")
            stream.write("build_id=" + result["build_number"] + "\n")
    print(serialized)
    return result


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, subprocess.CalledProcessError, OSError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
