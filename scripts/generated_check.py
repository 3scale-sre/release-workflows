"""Run the consumer's generated-source gate and retain an applicable repair patch."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def repair_patch(source):
    """Diff the final working tree against HEAD without touching the real index."""
    with tempfile.TemporaryDirectory(prefix="generated-check-") as temporary:
        environment = dict(os.environ, GIT_INDEX_FILE=str(Path(temporary) / "index"))

        def git(*arguments):
            return subprocess.run(
                ["git", *arguments], cwd=source, env=environment,
                check=True, stdout=subprocess.PIPE,
            ).stdout

        git("read-tree", "HEAD")
        git("add", "--all", "--", ".")
        return git("diff", "--cached", "--binary", "--full-index", "--no-ext-diff",
                   "--no-textconv", "--no-renames", "--no-color",
                   "--src-prefix=a/", "--dst-prefix=b/", "HEAD", "--")


def verify_generated(source, patch_path):
    try:
        status = subprocess.run(["make", "verify-generated"], cwd=source).returncode
    except OSError as error:
        print(f"Cannot run make verify-generated: {error}", file=sys.stderr)
        status = 1

    # Generation may have failed after producing useful partial changes. Never
    # replace its failure with the successful creation/upload of a repair patch.
    try:
        patch = repair_patch(source)
        patch_path.parent.mkdir(parents=True, exist_ok=True)
        patch_path.write_bytes(patch)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"Cannot create repair patch: {error}", file=sys.stderr)
        return status or 1

    if patch:
        print(f"Generated sources differ from HEAD; repair patch: {patch_path}", file=sys.stderr)
    return status or int(bool(patch))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--patch", required=True, type=Path)
    arguments = parser.parse_args()
    return verify_generated(arguments.source.resolve(), arguments.patch.resolve())


if __name__ == "__main__":
    sys.exit(main())
