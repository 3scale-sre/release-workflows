"""Select immutable base pins, run a finite producer adapter, and reconcile scoped PRs."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from base_image_selectors import expected_stream, select, split_pin
from image_recipe import load_recipe, safe_path
from pull_requests import assert_allowed, changed_paths, ensure_pull_request, git, validate_paths

PURPOSE = "automated/base-image-bump"


SHARED_ADAPTERS = {"recipe-base-inputs": "recipe_base_inputs_adapter.py"}
PIN_ID = re.compile(r"[a-z][a-z0-9_-]*\Z")
INPUT_KEY = re.compile(r"[A-Z][A-Z0-9_]*\Z")


def adapter_command(source, update):
    """Resolve the declared adapter to argv and extra environment.

    A consumer declares either its own executable (repository-relative, executable)
    or a shared adapter by name. Shared adapters come from a finite allowlist next to
    this module, are run with this interpreter, and receive only a narrow
    `ADAPTER_CONTEXT`, so a recipe cannot name arbitrary code.
    """
    declared = update["adapter"]
    if isinstance(declared, str):
        executable = safe_path(source, declared)
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("update adapter must be a repository-relative executable file")
        return [str(executable)], {}
    if not isinstance(declared, dict):
        raise ValueError("update adapter must be a path or a shared adapter object")
    unknown = set(declared) - {"shared", "recipe", "inputs", "variant", "all_images"}
    if unknown:
        raise ValueError(f"shared adapter has unsupported fields: {sorted(unknown)}")
    name = declared.get("shared")
    script = SHARED_ADAPTERS.get(name) if isinstance(name, str) else None
    if script is None:
        raise ValueError("adapter.shared must name a supported shared adapter")
    recipe = declared.get("recipe")
    if not isinstance(recipe, str) or recipe not in update["files"]:
        raise ValueError("shared adapter recipe must be one of the update's declared files")
    safe_path(source, recipe)
    inputs = declared.get("inputs")
    if (not isinstance(inputs, dict) or not inputs
            or any(not isinstance(pin, str) or not PIN_ID.fullmatch(pin)
                   or not isinstance(key, str) or not INPUT_KEY.fullmatch(key) for pin, key in inputs.items())
            or len(set(inputs.values())) != len(inputs)):
        raise ValueError("shared adapter inputs must be unique pin-to-INPUT_KEY mappings")
    selector_pins = [rule.get("pin") for rule in update["selector"].get("pins") or [] if isinstance(rule, dict)]
    if update["selector"].get("type") == "base-inputs" and sorted(selector_pins) != sorted(inputs):
        raise ValueError("shared adapter inputs must map exactly the selector pins")
    context = {"recipe": recipe, "inputs": inputs}
    variant = declared.get("variant")
    if variant is not None:
        if not isinstance(variant, str) or not variant:
            raise ValueError("shared adapter variant must be a nonempty string")
        context["variant"] = variant
    all_images = declared.get("all_images")
    if all_images is not None:
        if type(all_images) is not bool:
            raise ValueError("shared adapter all_images must be a boolean")
        if all_images and variant is not None:
            raise ValueError("shared adapter all_images excludes variant")
        context["all_images"] = all_images
    return [sys.executable, str(Path(__file__).with_name(script))], {"ADAPTER_CONTEXT": json.dumps(context)}


def adapter(source, update, operation, pins=None):
    command, extra_environment = adapter_command(source, update)
    payload = {"schema_version": 1, "pins": pins} if pins is not None else None
    result = subprocess.run([*command, operation], cwd=source,
                            env=dict(os.environ, **extra_environment),
                            input=json.dumps(payload) if payload is not None else "",
                            check=False, text=True, capture_output=True)
    if result.returncode != 0:
        # Surface the adapter's own message: a bare traceback in the workflow log hides
        # the reason (an undeclared pin, images that disagree, an ambiguous occurrence).
        raise ValueError(f"adapter {operation} failed: {(result.stderr or result.stdout).strip()}")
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
        # The recipe stream describes the currently supported branch, image line, or tag.
        if update["stream"] != expected_stream(update["selector"], pins):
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
