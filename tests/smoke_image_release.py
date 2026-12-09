#!/usr/bin/env python3
"""Exercise checked-image publication and partial retry with Docker and a local registry.

Requires Buildx and Docker's containerd image store. All source fixtures live in
--scratch; the script removes only its own container, images and temporary tree.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from image_release import Publisher, candidate_tag, main as publish_cli
from registry import Registry

BASE_IMAGE = "docker.io/library/busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec"
REGISTRY_IMAGE = "docker.io/library/registry:2.8.3@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
IMPLEMENTATION = "1" * 40


def command(*args, cwd=None, environment=None):
    return subprocess.run(args, cwd=cwd, env=environment, check=True, text=True,
                          stdout=subprocess.PIPE).stdout.strip()


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def exercise(scratch):
    name = "image-release-smoke-" + uuid.uuid4().hex[:12]
    references = []
    started = False
    try:
        command("docker", "run", "--detach", "--rm", "--name", name,
                "--publish", "127.0.0.1::5000", REGISTRY_IMAGE)
        started = True
        port = command("docker", "port", name, "5000/tcp").rsplit(":", 1)[1]
        registry_host = "127.0.0.1:" + port
        for attempt in range(50):
            try:
                with urllib.request.urlopen("http://" + registry_host + "/v2/", timeout=2):
                    break
            except (urllib.error.URLError, TimeoutError):
                if attempt == 49:
                    raise
                time.sleep(0.1)

        with tempfile.TemporaryDirectory(prefix="checked-image-", dir=scratch) as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            allow_second = root / "allow-second"
            check = root / "check.py"
            check.write_text(
                "import os, pathlib, subprocess\n"
                "if os.environ['VARIANT'] == 'second' and not pathlib.Path(os.environ['ALLOW_SECOND']).exists():\n"
                "    raise SystemExit(17)\n"
                "result = subprocess.check_output(['docker','run','--rm','--platform',os.environ['PLATFORM'],os.environ['IMAGE_REF'],'6','7'], text=True).strip()\n"
                "if result != '42': raise SystemExit('candidate runtime returned ' + repr(result))\n"
            )
            (source / "Dockerfile").write_text(
                f"ARG BASE_IMAGE={BASE_IMAGE}\nFROM ${{BASE_IMAGE}}\n"
                "COPY calculate.sh /usr/local/bin/calculate\n"
                'ENTRYPOINT ["/bin/sh", "/usr/local/bin/calculate"]\n'
            )
            (source / "calculate.sh").write_text('#!/bin/sh\nset -eu\nexpr "$1" \\* "$2"\n')
            (source / ".dockerignore").write_text(".git\n")
            recipe = {
                "schema_version": 1, "producer": "smoke", "source_paths": ["Dockerfile", "calculate.sh"],
                "images": [
                    {"variant": variant, "repository": registry_host + "/smoke/checked", "context": ".",
                     "dockerfile": "Dockerfile",
                     "platforms": ["linux/amd64/v1" if variant == "first" else "linux/amd64"], "build_args": {},
                     "base_inputs": {"BASE_IMAGE": BASE_IMAGE},
                     "checks": [[sys.executable, str(check)]],
                     "ownership": {"runtime_profile": "test-only-busybox", "owner": "release-workflows",
                                   "update_sources": ["docker.io/library/busybox"]}}
                    for variant in ("first", "second")
                ], "updates": [],
            }
            (source / "images.json").write_text(json.dumps(recipe))
            environment = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                               GIT_AUTHOR_NAME="Smoke", GIT_AUTHOR_EMAIL="smoke@example.invalid",
                               GIT_COMMITTER_NAME="Smoke", GIT_COMMITTER_EMAIL="smoke@example.invalid")
            command("git", "init", "--quiet", cwd=source, environment=environment)
            command("git", "add", ".", cwd=source, environment=environment)
            command("git", "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "smoke source",
                    cwd=source, environment=environment)
            sha = command("git", "rev-parse", "HEAD", cwd=source, environment=environment)
            registry = Registry(scheme="http")
            references = [image["repository"] + ":" + candidate_tag(image["variant"], 1, sha)
                          for image in recipe["images"]]

            def publisher(**kwargs):
                return Publisher(source, "images.json", sha, "", IMPLEMENTATION, 1, 1,
                                 repository="3scale-sre/release-workflows", force_rebuild=True,
                                 registry=registry, **kwargs)

            original = os.environ.get("ALLOW_SECOND")
            os.environ["ALLOW_SECOND"] = str(allow_second)
            try:
                try:
                    publisher().run()
                except subprocess.CalledProcessError as error:
                    require(error.returncode == 17, "first run failed outside its deliberate second-output check")
                else:
                    raise AssertionError("failed candidate check was incorrectly published")
                first_digest = registry.digest(references[0])
                require(first_digest is not None, "first output was not published before the second failed")
                require(registry.digest(references[1]) is None, "failed second output was published")
                allow_second.touch()
                completed = publisher().run()
                require(completed["status"] == "published" and completed["complete"], "pair did not complete on retry")
                require(completed["images"][0]["reused"], "retry rebuilt the previously checked output")
                require(completed["images"][0]["digest"] == first_digest, "retry changed the first digest")
                require(not completed["images"][1]["reused"], "second output unexpectedly existed")
                github_output = root / "github-output"
                with patch("image_release.Registry", return_value=registry), patch.dict(
                        os.environ, GITHUB_REPOSITORY="3scale-sre/release-workflows",
                        GITHUB_OUTPUT=str(github_output)):
                    resumed = publish_cli([
                        "--source", str(source), "--recipe", "images.json", "--source-sha", sha,
                        "--change-base-sha", "", "--implementation-ref", IMPLEMENTATION,
                        "--build-number", "1", "--run-id", "1", "--force-rebuild",
                    ])
                require(all(image["reused"] for image in resumed["images"]), "completed retry did extra publication")
                reported = dict(line.split("=", 1) for line in github_output.read_text().splitlines())
                require(reported["publication_complete"] == "true", "CLI did not report complete publication")
                images = json.loads(reported["images_json"])
                require({image["reference"] for image in images} == set(references), "CLI reported the wrong output set")
                for image in images:
                    require(image["digest"] == registry.digest(image["reference"]),
                            "CLI digest differs from the actual published artifact")
                try:
                    Publisher(source, "images.json", sha, "", "2" * 40, 1, 1,
                              repository="3scale-sre/release-workflows", force_rebuild=True,
                              registry=registry).run()
                except RuntimeError as error:
                    require("provenance" in str(error), "collision failed for a different reason")
                else:
                    raise AssertionError("conflicting candidate provenance was accepted")
                require(registry.digest(references[0]) == first_digest, "collision overwrote the first output")

                # With the registry unavailable, an unrelated GitOps pin merge must
                # still succeed as an input no-op, without discovery or login.
                (source / "deployment-pin.yaml").write_text("image: an-existing-candidate\n")
                command("git", "add", "deployment-pin.yaml", cwd=source, environment=environment)
                command("git", "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "pin-only merge",
                        cwd=source, environment=environment)
                pin_sha = command("git", "rev-parse", "HEAD", cwd=source, environment=environment)
                command("docker", "stop", name)
                started = False
                noop = Publisher(source, "images.json", pin_sha, sha, IMPLEMENTATION, 2, 2,
                                 repository="3scale-sre/release-workflows", registry=registry).run()
                require(noop["status"] == "unchanged" and not noop["images"], "pin-only merge created a candidate")
                print(json.dumps({"status": "passed", "first_digest": first_digest,
                                  "images": completed["images"], "pin_only": noop["status"]}, indent=2))
            finally:
                if original is None:
                    os.environ.pop("ALLOW_SECOND", None)
                else:
                    os.environ["ALLOW_SECOND"] = original
    finally:
        if started:
            subprocess.run(["docker", "stop", name], check=False, stdout=subprocess.DEVNULL)
        for reference in references:
            subprocess.run(["docker", "image", "rm", reference], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)
    exercise(args.scratch.resolve())


if __name__ == "__main__":
    main()
