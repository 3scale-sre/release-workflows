#!/usr/bin/env python3
"""Read and write the base inputs of one image in a version 1 image recipe.

Shared adapter for recipes whose producer pins a toolchain and a runtime-data
image by digest. It is invoked by `base_image_bump.py` with `read` or `apply` and
receives its narrow configuration through `ADAPTER_CONTEXT`:

    {"recipe": ".github/image-recipe.json",
     "variant": "acpm",              # optional; required when the recipe has >1 image
     "all_images": true,             # alternative: every image shares the same pins
     "inputs": {"builder": "BUILDER_IMAGE", "runtime": "RUNTIME_IMAGE"}}

The recipe text is edited in place rather than re-rendered, so a bump is exactly
one changed line per input and never reformats the document. A pin that is not
written in its canonical form fails instead of rewriting a different field.
"""

import json
import os
import pathlib
import sys


def context():
    raw = os.environ.get("ADAPTER_CONTEXT")
    if not raw:
        raise SystemExit("ADAPTER_CONTEXT is required for the shared recipe adapter")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise SystemExit("ADAPTER_CONTEXT must be a JSON object")
    recipe, inputs = value.get("recipe"), value.get("inputs")
    variant, all_images = value.get("variant"), value.get("all_images")
    if not isinstance(recipe, str) or not recipe:
        raise SystemExit("ADAPTER_CONTEXT requires a repository-relative recipe path")
    if not isinstance(inputs, dict) or not inputs:
        raise SystemExit("ADAPTER_CONTEXT requires a nonempty pin-to-input mapping")
    for pin, key in inputs.items():
        if not isinstance(pin, str) or not isinstance(key, str) or not key.isupper() or not key.replace("_", "").isalnum():
            raise SystemExit("ADAPTER_CONTEXT inputs must map lowercase pins to uppercase keys")
    if variant is not None and (not isinstance(variant, str) or not variant):
        raise SystemExit("ADAPTER_CONTEXT variant must be a nonempty string when present")
    if all_images is not None and type(all_images) is not bool:
        raise SystemExit("ADAPTER_CONTEXT all_images must be a boolean when present")
    if all_images and variant is not None:
        raise SystemExit("ADAPTER_CONTEXT all_images excludes variant")
    return recipe, inputs, variant, bool(all_images)


def selection(document, variant, all_images):
    """The images whose base inputs this adapter reads and writes."""
    images = document.get("images")
    if not isinstance(images, list) or not images:
        raise SystemExit("recipe must declare at least one image")
    if all_images:
        if any(not isinstance(item, dict) for item in images):
            raise SystemExit("recipe images must be objects")
        return images
    if variant is None:
        if len(images) != 1:
            raise SystemExit("recipe declares several images; ADAPTER_CONTEXT must select a variant")
        return [images[0]]
    matching = [item for item in images if isinstance(item, dict) and item.get("variant") == variant]
    if len(matching) != 1:
        raise SystemExit(f"recipe must declare exactly one image with variant {variant!r}")
    return matching


def read(path, inputs, variant, all_images):
    text = pathlib.Path(path).read_text()
    document = json.loads(text)
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise SystemExit("recipe schema_version must be 1")
    images = selection(document, variant, all_images)
    pins = {}
    for image in images:
        base_inputs = image.get("base_inputs")
        if not isinstance(base_inputs, dict):
            raise SystemExit("selected recipe image has no base_inputs object")
        missing = sorted(set(inputs.values()) - set(base_inputs))
        if missing:
            raise SystemExit(f"recipe base_inputs is missing {missing}")
        for pin, key in inputs.items():
            value = base_inputs[key]
            if not isinstance(value, str) or "@sha256:" not in value:
                raise SystemExit(f"{key} must be an immutable reference, got {value!r}")
            if pin in pins and pins[pin] != value:
                # One selection cannot move images that currently disagree.
                raise SystemExit(f"recipe images disagree on {key}; use one update per variant")
            pins[pin] = value
    return text, pins


def apply(path, inputs, variant, all_images, selected):
    if not isinstance(selected, dict) or sorted(selected) != sorted(inputs):
        raise SystemExit(f"selected pins must be exactly {sorted(inputs)}")
    text, current = read(path, inputs, variant, all_images)
    images = len(selection(json.loads(text), variant, all_images))
    for pin, key in inputs.items():
        before, after = f'"{key}": "{current[pin]}"', f'"{key}": "{selected[pin]}"'
        if before == after:
            continue
        occurrences = text.count(before)
        if occurrences != images:
            raise SystemExit(f"{key} is written {occurrences} times in its canonical form, expected {images}")
        text = text.replace(before, after)
    pathlib.Path(path).write_text(text)
    _, applied = read(path, inputs, variant, all_images)
    if applied != selected:
        raise SystemExit("recipe readback differs from the selected pins")


def main():
    path, inputs, variant, all_images = context()
    operation = sys.argv[1] if len(sys.argv) == 2 else ""
    if operation == "apply":
        payload = json.load(sys.stdin)
        selected = payload.get("pins") if isinstance(payload, dict) else None
        apply(path, inputs, variant, all_images, selected)
        _, pins = read(path, inputs, variant, all_images)
    elif operation == "read":
        _, pins = read(path, inputs, variant, all_images)
    else:
        raise SystemExit("usage: recipe_base_inputs_adapter.py read|apply")
    print(json.dumps({"schema_version": 1, "files": [path], "pins": pins}, sort_keys=True))


if __name__ == "__main__":
    main()
