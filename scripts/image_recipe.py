"""Small shared recipe envelope; image and bump runners own their finite shapes."""

import json
from pathlib import Path, PurePosixPath
import re

TOKEN = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")


def safe_path(source, relative):
    """Resolve a repository path without allowing escapes or Git metadata writes."""
    if not isinstance(relative, str) or not relative or any(c in relative for c in "\0\r\n\\"):
        raise ValueError("recipe paths must be nonempty repository-relative POSIX paths")
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise ValueError(f"path is outside the permitted source tree: {relative!r}")
    root = Path(source).resolve()
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"path escapes the source tree: {relative!r}")
    return resolved


def load_recipe(source, recipe_path):
    """Load version 1 without importing code or discovering extra configuration."""
    path = safe_path(source, recipe_path)
    recipe = json.loads(path.read_text())
    if not isinstance(recipe, dict) or type(recipe.get("schema_version")) is not int or recipe["schema_version"] != 1:
        raise ValueError("image recipe schema_version must be 1")
    producer = recipe.get("producer")
    if not isinstance(producer, str) or not TOKEN.fullmatch(producer):
        raise ValueError("recipe producer must be a stable lowercase token")
    patterns = recipe.get("source_paths")
    if not isinstance(patterns, list) or not patterns:
        raise ValueError("recipe source_paths must be a nonempty list")
    for pattern in patterns:
        safe_path(source, pattern)
    for field in ("images", "updates"):
        if not isinstance(recipe.get(field, []), list) or any(not isinstance(item, dict) for item in recipe.get(field, [])):
            raise ValueError(f"recipe {field} must be a list of objects")
    return recipe
