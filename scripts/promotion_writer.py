#!/usr/bin/env python3
"""Write explicitly mapped promotion fields on a branch seeded from its fresh base."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from image_recipe import safe_path
from pull_requests import validate_paths


CANDIDATE_ANNOTATIONS = {
    "image-digest": "IMAGE_DIGEST",
    "image-build-date": "IMAGE_BUILD_DATE",
    "image-url": "IMAGE_URL",
    "image-upstream-commit-url": "IMAGE_UPSTREAM_COMMIT_URL",
}

# Written only by the targets that declare them, so adding one does not force every
# structured mapping in the fleet to change at once. A target that wants the value adds the
# selector; the value is skipped when the candidate does not carry it.
OPTIONAL_ANNOTATIONS = {
    "image-base-image": "IMAGE_BASE_IMAGE",
}


def command(args, *, cwd=None, text=None, env=None):
    return subprocess.run(
        args, cwd=cwd, input=text, env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    ).stdout


def yq_values(text, expression):
    # Wrapping in an array makes missing/duplicate selector matches observable.
    result = command(["yq", "-o=json", "-I=0", f"[({expression})]", "-"], text=text)
    try:
        return json.loads(result)
    except json.JSONDecodeError as error:
        raise ValueError("expected exactly one YAML document") from error


def load_targets(path):
    config = json.loads(Path(path).read_text())
    if not isinstance(config, dict) or type(config.get("version")) is not int or config["version"] != 1 or not isinstance(config.get("targets"), dict):
        raise ValueError("unsupported promotion mapping schema")
    return config["targets"]


# Only literal object paths and a finite JSON-patch selector are supported, not yq programs.
JSON_STRING = r'"(?:[^"\\\x00-\x1f]|\\["\\/bfnrt]|\\u[0-9a-fA-F]{4})*"'
OBJECT_PATH = rf'(?:\.(?:[A-Za-z_][A-Za-z0-9_-]*|{JSON_STRING}))+'
PATCH_FIELD = rf'\.\[\] \| select\(\.path == ({JSON_STRING})\) \| \.value'
IMAGE_NAME = r'[A-Za-z0-9.-]+(?::[0-9]+)?/[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*'


def validate_selector(field, *, annotation=False, patch=False):
    if not isinstance(field, str):
        raise ValueError("mapping selector must be a string")
    if annotation:
        valid = re.fullmatch(rf'\.metadata\.annotations\.(?:[A-Za-z_][A-Za-z0-9_-]*|{JSON_STRING})', field)
    elif patch:
        valid = re.fullmatch(PATCH_FIELD, field)
        if valid and not json.loads(valid.group(1)).startswith("/"):
            valid = None
    else:
        valid = re.fullmatch(OBJECT_PATH, field)
    if not valid:
        raise ValueError("unsupported mapping selector")


def validate_target(target, environment, component):
    if not isinstance(target, dict) or target.get("environment") != environment or target.get("component") != component:
        raise ValueError("mapping target identity mismatch")
    required = {"repository", "base", "branch", "labels", "image_name",
                "accepted_image_names", "tag_order", "files", "annotation_fields"}
    if not required.issubset(target):
        raise ValueError(f"mapping target missing fields: {sorted(required - target.keys())}")
    if not isinstance(target.get("repository"), str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", target["repository"]):
        raise ValueError("repository must be explicit owner/name")
    for ref in (target.get("base"), target.get("branch")):
        if not isinstance(ref, str) or not ref or ref.startswith("-"):
            raise ValueError("mapping requires explicit git branch names")
        command(["git", "check-ref-format", "--branch", ref])
    if target["base"] == target["branch"]:
        raise ValueError("mapping base and branch must differ")
    if target.get("tag_order") not in ("none", "semver"):
        raise ValueError("unsupported candidate ordering policy")
    labels = target.get("labels")
    if not isinstance(labels, list) or any(not isinstance(label, str) or not label or any(c in label for c in "\0\r\n") for label in labels):
        raise ValueError("mapping labels must be a list of nonempty strings")
    image_name = target.get("image_name")
    names = target.get("accepted_image_names")
    if not isinstance(image_name, str) or not re.fullmatch(IMAGE_NAME, image_name):
        raise ValueError("mapping requires an explicit registry image name")
    if not isinstance(names, list) or not names or any(not isinstance(name, str) or not re.fullmatch(IMAGE_NAME, name) for name in names) or len(names) != len(set(names)) or image_name not in names:
        raise ValueError("accepted_image_names must include the current image name")
    files = target.get("files")
    if not isinstance(files, list) or not files or any(not isinstance(file, dict) for file in files):
        raise ValueError("mapping has no writable paths")
    if any(not isinstance(file.get("path"), str) for file in files):
        raise ValueError("mapping paths must be strings")
    validate_paths([file.get("path") for file in files])
    if any(any(c.isspace() for c in file["path"]) for file in files):
        raise ValueError("unsafe mapping path")
    suspended = target.get("suspended", False)
    if type(suspended) is not bool:
        raise ValueError("suspended must be a boolean")
    target["suspended"] = suspended
    structured = any(file.get("kind") == "structured" for file in files)
    annotations = target.get("annotation_fields")
    expected_annotations = set(CANDIDATE_ANNOTATIONS) | {"image-vcs-ref"} if structured else set()
    allowed_annotations = expected_annotations | set(OPTIONAL_ANNOTATIONS)
    if (not isinstance(annotations, dict)
            or not expected_annotations <= set(annotations) <= allowed_annotations):
        raise ValueError("mapping annotation field mismatch")
    for field in annotations.values():
        validate_selector(field, annotation=True)
    if len(set(annotations.values())) != len(annotations):
        raise ValueError("duplicate annotation selector")
    for file in files:
        if not {"path", "kind", "resource_kind", "resource_name", "fields"}.issubset(file):
            raise ValueError("mapping file missing required fields")
        if file.get("kind") not in ("structured", "reference", "scalar", "kustomize-image"):
            raise ValueError("unsupported writer kind")
        if file["kind"] == "scalar":
            if file.get("value") not in ("tag", "reference"):
                raise ValueError("the scalar writer requires value to be tag or reference")
        elif "value" in file:
            raise ValueError("only the scalar writer accepts a value mode")
        fields = file.get("fields")
        if not isinstance(fields, list) or not fields or any(not isinstance(field, str) for field in fields) or len(set(fields)) != len(fields):
            raise ValueError("mapping fields must be a nonempty list of unique selectors")
        resource_kind, resource_name = file.get("resource_kind"), file.get("resource_name")
        if file["kind"] == "kustomize-image":
            # A Kustomization `images:` entry holds the tag and the digest of one image; the
            # selector names that entry and the writer maintains both keys together.
            if resource_kind is not None or resource_name is not None:
                raise ValueError("kustomize-image mappings address the file itself")
            expected = f'.images[] | select(.name == "{target["image_name"]}")'
            if fields != [expected]:
                raise ValueError(f"kustomize-image selector must be exactly {expected!r}")
            continue
        if resource_kind is None:
            if resource_name is not None or file["kind"] != "reference":
                raise ValueError("JSON patch mappings require scalar references")
        elif not isinstance(resource_kind, str) or not resource_kind or not isinstance(resource_name, str) or not resource_name:
            raise ValueError("mapping requires resource kind and name")
        for field in fields:
            validate_selector(field, patch=resource_kind is None)
            if resource_kind is None:
                continue
            # Structured image blocks live in a spec; a scalar pin can also be a
            # mapping entry, which is where ConfigMap-held references live.
            prefix = (".spec.", ".data.") if file["kind"] == "scalar" else (".spec.",)
            if not field.startswith(prefix):
                raise ValueError("image fields must be within the resource spec or data")
    return target


def resolve_target(targets, environment, component):
    key = f"{environment}/{component}"
    if key not in targets:
        raise ValueError(f"unreviewed promotion target: {key}")
    target = validate_target(targets[key], environment, component)
    if "source_target" in target:
        source_key = target["source_target"]
        if not isinstance(source_key, str) or source_key not in targets or source_key == key:
            raise ValueError("unreviewed promotion source/target pair")
        if not isinstance(targets[source_key], dict):
            raise ValueError("invalid production source mapping")
        source = validate_target(targets[source_key], targets[source_key].get("environment"), component)
        if source_key != f"{source['environment']}/{component}" or "source_target" in source or source["repository"] != target["repository"]:
            raise ValueError("invalid production source mapping")
        if len(source["files"]) != len(target["files"]) or any(
                (left["kind"], len(left["fields"])) != (right["kind"], len(right["fields"]))
                for left, right in zip(source["files"], target["files"])):
            raise ValueError("source/target writer shape mismatch")
        if set(source["annotation_fields"]) != set(target["annotation_fields"]):
            raise ValueError("source/target annotation mismatch")
    return target


def inspect_file(text, file):
    roots = yq_values(text, ".")
    if len(roots) != 1:
        raise ValueError(f"{file['path']}: expected one YAML document")
    root = roots[0]
    if file["resource_kind"] is not None:
        if not isinstance(root, dict) or root.get("kind") != file["resource_kind"]:
            raise ValueError(f"{file['path']}: resource kind mismatch")
        metadata = root.get("metadata", {})
        if not isinstance(metadata, dict) or metadata.get("name") != file["resource_name"]:
            raise ValueError(f"{file['path']}: resource name mismatch")
        if not isinstance(metadata.get("annotations", {}), dict):
            raise ValueError(f"{file['path']}: annotations must be a mapping")
    elif file["kind"] == "kustomize-image":
        if not isinstance(root, dict):
            raise ValueError(f"{file['path']}: expected a Kustomization document")
    elif not isinstance(root, list):
        raise ValueError(f"{file['path']}: expected a JSON patch array")
    values = []
    for field in file["fields"]:
        selected = yq_values(text, field)
        if len(selected) != 1:
            raise ValueError(f"{file['path']}: expected one value for {field}, got {len(selected)}")
        value = selected[0]
        if file["kind"] == "structured":
            if not isinstance(value, dict) or not isinstance(value.get("tag"), str) or not value["tag"]:
                raise ValueError(f"{file['path']}: missing structured image tag at {field}")
            for key in ("name", "pullSecretName"):
                if key in value and not isinstance(value[key], str):
                    raise ValueError(f"{file['path']}: invalid image {key}")
        elif file["kind"] == "kustomize-image":
            if not isinstance(value, dict):
                raise ValueError(f"{file['path']}: expected an images entry at {field}")
            if not isinstance(value.get("newTag"), str) or not value["newTag"]:
                raise ValueError(f"{file['path']}: missing kustomize image tag at {field}")
            if not isinstance(value.get("digest"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value["digest"]):
                raise ValueError(f"{file['path']}: missing kustomize image digest at {field}")
        elif not isinstance(value, str) or not value:
            raise ValueError(f"{file['path']}: missing scalar image reference at {field}")
        values.append(value)
    return root, values


def validate_reference(reference, allowed_names):
    if not any(re.fullmatch(re.escape(name) + r"(?:@sha256:[0-9a-f]{64}|:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})", reference) for name in allowed_names):
        raise ValueError("image reference does not match the reviewed registry identity")


def rewrite(text, assignments, deletions=()):
    if not assignments and not deletions:
        return text
    env = os.environ.copy()
    expressions = []
    for index, (field, value) in enumerate(assignments):
        name = f"PROMOTION_VALUE_{index}"
        env[name] = json.dumps(value)
        expressions.append(f"({field}) = env({name})")
    expressions.extend(f"del({field})" for field in deletions)
    rendered = command(["yq", " | ".join(expressions), "-"], text=text, env=env)
    if yq_values(rendered, ".") == yq_values(text, "."):
        return text
    return rendered


def image_assignments(field, tag):
    # Promotion owns the tag only; name and pull secret belong to the manifest.
    return [(f"{field}.tag", tag)]


def newer(candidate, pinned):
    if candidate == pinned:
        return False
    ordered = command(["sort", "-V"], text=f"{pinned}\n{candidate}\n").splitlines()
    return ordered[-1] == candidate


def candidate_documents(target, documents, candidate):
    if candidate.get("IMAGE_NAME") not in (None, "", "null", target["image_name"]):
        raise ValueError("candidate image name does not match reviewed registry identity")
    result = {}
    for file in target["files"]:
        text = documents[file["path"]]
        _, current = inspect_file(text, file)
        assignments = []
        if file["kind"] == "reference":
            reference = candidate.get("IMAGE_REFERENCE", "")
            if not re.fullmatch(re.escape(target["image_name"]) + r"@sha256:[0-9a-f]{64}", reference):
                raise ValueError("candidate must be a digest pinned reference in the reviewed registry")
            for old in current:
                validate_reference(old, target["accepted_image_names"])
            assignments.extend((field, reference) for field in file["fields"])
        elif file["kind"] == "kustomize-image":
            tag = candidate.get("IMAGE_TAG", "")
            digest = candidate.get("IMAGE_DIGEST", "")
            if not tag and not digest:
                result[file["path"]] = text
                continue
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
                raise ValueError("candidate requires a valid image tag")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise ValueError("candidate requires a digest for a kustomize image pin")
            if target["tag_order"] == "semver" and any(not newer(tag, value["newTag"]) for value in current):
                result[file["path"]] = text
                continue
            for field in file["fields"]:
                assignments.append((f"({field}).newTag", tag))
                assignments.append((f"({field}).digest", digest))
        elif file["kind"] == "scalar":
            if file["value"] == "reference":
                reference = candidate.get("IMAGE_REFERENCE", "")
                if not re.fullmatch(re.escape(target["image_name"]) + r"@sha256:[0-9a-f]{64}", reference):
                    raise ValueError("candidate must be a digest pinned reference in the reviewed registry")
                for old in current:
                    validate_reference(old, target["accepted_image_names"])
                assignments.extend((field, reference) for field in file["fields"])
            else:
                tag = candidate.get("IMAGE_TAG", "")
                if not tag and not candidate.get("IMAGE_DIGEST"):
                    result[file["path"]] = text
                    continue
                if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
                    raise ValueError("candidate requires a valid image tag")
                # A scalar pin is the bare tag here; anything else is a mapping error.
                if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", old) for old in current):
                    raise ValueError("a scalar tag pin must hold a bare image tag")
                if target["tag_order"] == "semver" and any(not newer(tag, old) for old in current):
                    result[file["path"]] = text
                    continue
                assignments.extend((field, tag) for field in file["fields"])
        else:
            for image in current:
                if image.get("name", target["image_name"]) not in target["accepted_image_names"]:
                    raise ValueError("current image name does not match reviewed registry identity")
            tag = candidate.get("IMAGE_TAG", "")
            if not tag and not candidate.get("IMAGE_DIGEST"):
                result[file["path"]] = text
                continue
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
                raise ValueError("candidate requires a valid image tag")
            # Downgrade/no-op guard: with semver ordering the candidate must sort strictly
            # above every pinned block, otherwise the file (annotations included) is untouched.
            if target["tag_order"] == "semver" and any(not newer(tag, image["tag"]) for image in current):
                result[file["path"]] = text
                continue
            for field in file["fields"]:
                assignments.extend(image_assignments(field, tag))
            for name, var in {**CANDIDATE_ANNOTATIONS, **OPTIONAL_ANNOTATIONS}.items():
                if name in target["annotation_fields"] and candidate.get(var):
                    assignments.append((target["annotation_fields"][name], candidate[var]))
        rendered = rewrite(text, assignments)
        inspect_file(rendered, file)
        result[file["path"]] = rendered
    return result


def promoted_documents(target, source, documents, snapshots):
    if len(target["files"]) != len(source["files"]):
        raise ValueError("source/target mapping file count mismatch")
    result = {}
    for file, source_file in zip(target["files"], source["files"]):
        text = documents[file["path"]]
        _, current = inspect_file(text, file)
        if file["kind"] == "reference":
            for value in current:
                validate_reference(value, target["accepted_image_names"])
        elif file["kind"] == "scalar" and file["value"] == "reference":
            for value in current:
                validate_reference(value, target["accepted_image_names"])
        elif file["kind"] == "scalar":
            if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", value) for value in current):
                raise ValueError("a scalar tag pin must hold a bare image tag")
        elif any(image.get("name", target["image_name"]) not in target["accepted_image_names"] for image in current):
            raise ValueError("current image name does not match reviewed registry identity")
        _, values = inspect_file(snapshots[source_file["path"]], source_file)
        if file["kind"] != source_file["kind"] or len(file["fields"]) != len(source_file["fields"]):
            raise ValueError("source/target writer shape mismatch")
        assignments, deletions = [], []
        for field, value in zip(file["fields"], values):
            if file["kind"] == "reference":
                validate_reference(value, source["accepted_image_names"])
                validate_reference(value, target["accepted_image_names"])
                assignments.append((field, value))
                continue
            if file["kind"] == "scalar":
                if file["value"] == "reference":
                    validate_reference(value, source["accepted_image_names"])
                    validate_reference(value, target["accepted_image_names"])
                elif not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", value):
                    raise ValueError("a scalar tag pin must hold a bare image tag")
                assignments.append((field, value))
                continue
            if file["kind"] == "kustomize-image":
                assignments.append((f"({field}).newTag", value["newTag"]))
                assignments.append((f"({field}).digest", value["digest"]))
                continue
            if value.get("name", source["image_name"]) not in source["accepted_image_names"] or value.get("name", source["image_name"]) not in target["accepted_image_names"]:
                raise ValueError("source image name does not match reviewed registry identity")
            assignments.extend(image_assignments(field, value["tag"]))
        if file["kind"] == "structured":
            for name, field in target["annotation_fields"].items():
                selected = yq_values(snapshots[source_file["path"]], source["annotation_fields"][name])
                # yq v4 versions emit either [] or [null] for an absent optional key.
                if len(selected) > 1:
                    raise ValueError("expected at most one source annotation value")
                if selected and selected[0] is not None:
                    assignments.append((field, selected[0]))
                else:
                    deletions.append(field)
        rendered = rewrite(text, assignments, deletions)
        inspect_file(rendered, file)
        result[file["path"]] = rendered
    return result


def reconcile(args):
    targets = load_targets(args.mapping)
    target = resolve_target(targets, args.environment, args.component)
    repo = Path(args.repository_dir).resolve()
    git = lambda *values: command(["git", *values], cwd=repo).strip()
    command(["git", "config", "--global", "--add", "safe.directory", str(repo)], cwd=repo)
    origin = git("config", "--get", "remote.origin.url")
    accepted = {f"git@github.com:{target['repository']}.git", f"https://github.com/{target['repository']}.git", f"https://github.com/{target['repository']}"}
    if origin not in accepted:
        raise ValueError("origin does not match the reviewed target repository")
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("writer requires a clean tracked worktree")
    snapshots, source = {}, None
    if args.action == "promote":
        if target.get("source_target") != f"{args.source_environment}/{args.component}":
            raise ValueError("unreviewed promotion source/target pair")
        source = resolve_target(targets, args.source_environment, args.component)
        # Snapshot once before fetching/switching; never follow the source on a moving base.
        revision = git("rev-parse", "--verify", "--end-of-options", f"{args.source_revision}^{{commit}}")
        for file in source["files"]:
            snapshots[file["path"]] = command(["git", "show", f"{revision}:{file['path']}"], cwd=repo)
    elif "source_target" in target:
        raise ValueError("production targets require the human promotion flow")
    git("fetch", "--no-tags", "origin", f"+refs/heads/{target['base']}:refs/remotes/origin/{target['base']}")
    git("switch", "--detach", f"refs/remotes/origin/{target['base']}")
    git("switch", "-C", target["branch"])
    documents = {}
    for file in target["files"]:
        path = safe_path(repo, file["path"])
        if (repo / file["path"]).is_symlink():
            raise ValueError("mapping path must not be a symlink")
        documents[file["path"]] = path.read_text()
    rendered = promoted_documents(target, source, documents, snapshots) if source else candidate_documents(target, documents, os.environ)
    for path, text in rendered.items():
        if text != documents[path]:
            safe_path(repo, path).write_text(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("candidate", "promote"))
    parser.add_argument("--mapping", required=True)
    parser.add_argument("--repository-dir", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--component", required=True)
    parser.add_argument("--source-environment")
    parser.add_argument("--source-revision", default="HEAD")
    args = parser.parse_args()
    try:
        reconcile(args)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        print(f"promotion writer: {error}", file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError):
            print(error.stderr, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
