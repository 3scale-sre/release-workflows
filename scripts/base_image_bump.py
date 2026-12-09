"""Select immutable base pins, run a finite producer adapter, and reconcile scoped PRs."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from base_image_selectors import select, split_pin
from image_recipe import load_recipe, safe_path
from pull_requests import assert_allowed, changed_paths, ensure_pull_request, git, validate_paths

PURPOSE = "automated/base-image-bump"


def adapter(source, update, operation, pins=None):
    executable = safe_path(source, update["adapter"])
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError("update adapter must be a repository-relative executable file")
    payload = {"schema_version": 1, "pins": pins} if pins is not None else None
    result = subprocess.run([str(executable), operation], cwd=source,
                            input=json.dumps(payload) if payload is not None else "",
                            check=True, text=True, capture_output=True)
    assert_allowed(source, update["files"], include_ignored=True)
    value = json.loads(result.stdout)
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
            or value["schema_version"] != 1
            or value.get("files") != update["files"]
            or not isinstance(value.get("pins"), dict) or not value["pins"]):
        raise ValueError("adapter must return schema_version=1, declared files, and immutable pins")
    for key, pin in value["pins"].items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", key):
            raise ValueError("adapter pin IDs must be stable lowercase tokens")
        split_pin(pin)
    if pins is not None and value["pins"] != pins:
        raise ValueError("adapter did not apply exactly the selected pins")
    return value["pins"]


@contextmanager
def worktree(source, revision):
    with tempfile.TemporaryDirectory(prefix="image-base-bump-") as temporary:
        destination = Path(temporary) / "source"
        git(source, "worktree", "add", "--detach", str(destination), revision)
        try:
            yield destination
        finally:
            git(source, "worktree", "remove", "--force", str(destination))


def token(value):
    result = re.sub(r"[^a-z0-9.-]+", "-", value.lower()).strip("-.")
    if not result:
        raise ValueError("stream/component must contain a stable token")
    return result


def bump(source, recipe, update_id, base_branch="main", *, dry_run=False,
         repository=None, robot="3scale-robot", robot_email="3scale-operations@redhat.com",
         implementation_ref="", registry=None, compare_ref=None, github=None):
    source = Path(source).resolve()
    if changed_paths(source):
        raise ValueError("base bump requires a clean source checkout, including untracked files")
    repository = repository or os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        raise ValueError("--repository or GITHUB_REPOSITORY is required")
    git(source, "check-ref-format", "--branch", base_branch)
    git(source, "fetch", "--no-tags", "origin", f"refs/heads/{base_branch}")
    base_sha = git(source, "rev-parse", "FETCH_HEAD")
    with worktree(source, base_sha) as planning:
        # Select and execute the recipe from the exact freshly fetched base, never a
        # stale caller checkout whose adapter contract may already have changed.
        document = load_recipe(planning, recipe)
        matching = [entry for entry in document.get("updates", []) if entry.get("id") == update_id]
        if len(matching) != 1:
            raise ValueError("update must identify exactly one declared recipe update")
        update = matching[0]
        if not re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", update_id):
            raise ValueError("update id must be a stable lowercase token")
        validate_paths(update["files"])
        for name in update["files"]:
            safe_path(planning, name)
        if not isinstance(update.get("selector"), dict) or not isinstance(update.get("stream"), str):
            raise ValueError("update requires a typed selector and explicit stream")
        pins = adapter(planning, update, "read")
        if changed_paths(planning):
            raise ValueError("read adapter must not change any files")
        options = {"registry": registry}
        if compare_ref is not None:
            options["compare_ref"] = compare_ref
        proposals = select(update["selector"], pins, **options)
        # The recipe stream describes the currently supported branch or UBI tag.
        if update["selector"]["type"] == "product-supported-stream":
            actual_stream = update["selector"]["branch"]
        else:
            actual_stream = split_pin(pins[update["selector"].get("builder_pin", "builder")])[1]
        if update["stream"] != actual_stream:
            raise ValueError("update.stream must match the pinned supported stream")
    component = token(f"{document['producer']}-{update_id}")[:64]
    results = []
    for proposal in proposals:
        stream = token(proposal["stream"])
        identity = json.dumps([document["producer"], update_id, base_branch,
                               proposal["kind"], proposal["stream"]], separators=(",", ":"))
        identity_key = hashlib.sha256(identity.encode()).hexdigest()
        head = f"automation/base-image/{component}/{proposal['kind']}-{stream[:48]}-{identity_key}"
        proposal = dict(proposal, head=head)
        if dry_run:
            proposal["status"] = "planned"
        else:
            with worktree(source, base_sha) as desired:
                before = adapter(desired, update, "read")
                if before != pins or changed_paths(desired):
                    raise ValueError("adapter read is not stable against the selected base")
                adapter(desired, update, "apply", proposal["pins"])
                if adapter(desired, update, "read") != proposal["pins"]:
                    raise ValueError("adapter readback differs from selected immutable pins")
                title = f"build: update {document['producer']} {update_id} base ({proposal['stream']})"
                body = "Updates only the recipe-declared base pins and allowed producer files.\n\n"
                body += "\n".join(f"- `{key}`: `{value}`" for key, value in proposal["pins"].items())
                if proposal["held"]:
                    body += "\n\nStream changes require explicit human approval.\n\n/hold\n"
                result = ensure_pull_request(
                    desired, repository=repository, base=base_branch, head=head,
                    files=update["files"], title=title, body=body, robot=robot,
                    robot_email=robot_email, purpose=PURPOSE,
                    stream_marker=identity_key,
                    hold=proposal["held"], github=github)
                proposal.update(result)
        results.append(proposal)
    changed = any(row["status"] in ("planned", "updated") for row in results)
    status = "planned" if dry_run and changed else "updated" if changed else "noop"
    return {"schema_version": 1, "update": update_id, "status": status,
            "changed": changed, "implementation_ref": implementation_ref, "proposals": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "recipe", "update"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--base-branch", default="main")
    parser.add_argument("--repository")
    parser.add_argument("--robot", default="3scale-robot")
    parser.add_argument("--robot-email", default="3scale-operations@redhat.com")
    parser.add_argument("--implementation-ref", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output")
    args = vars(parser.parse_args())
    destination = args.pop("output")
    args["update_id"] = args.pop("update")
    result = bump(**args)
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if destination:
        Path(destination).write_text(rendered)
    else:
        print(rendered, end="")
    if os.environ.get("GITHUB_OUTPUT"):
        first = result["proposals"][0] if result["proposals"] else {}
        values = {"status": result["status"], "changed": str(result["changed"]).lower(),
                  "pr_number": first.get("number", ""), "pr_url": first.get("url", "")}
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write("".join(f"{key}={value}\n" for key, value in values.items()))


if __name__ == "__main__":
    main()
