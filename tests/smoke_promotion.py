#!/usr/bin/env python3
"""Exercise shared promotion PR execution or a consumer's exact Task wiring.

Uses cached Docker tooling, local bare Git, and a stateful GitHub API fixture.
No real credentials or remote writes. All temporary resources are owned and removed.
"""

import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import re
import uuid


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MAPPING = ROOT / "tests/fixtures/promotion-smoke/targets.json"
HELPER_URL = "https://github.com/3scale-sre/release-workflows.git"
ROBOT = "promotion-smoke-robot"
TOKEN = "local-fixture-token-not-a-user-credential"
TITLE = 'Fixture promotion $(touch /fixture/injected-title); "quoted"'
BODY = 'Fixture desired image pins\n`touch /fixture/injected-body`\n"quoted" $literal'

# This boundary implements the actual repos REST endpoints used by gh api. It
# deliberately rejects any other command/endpoint instead of reaching GitHub.
FAKE_GH = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit

state_path = Path(os.environ["FIXTURE_GITHUB_STATE"])
state = json.loads(state_path.read_text())

def save():
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")

def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)

if os.environ.get("GH_TOKEN") != "local-fixture-token-not-a-user-credential":
    fail("fixture requires its dummy token")
args = sys.argv[1:]
if not args or args.pop(0) != "api":
    fail("only gh api is supported by this isolated fixture")
method = "GET"
endpoint = None
read_input = False
while args:
    arg = args.pop(0)
    if arg == "--method":
        method = args.pop(0)
    elif arg == "--input" and args.pop(0) == "-":
        read_input = True
    elif not arg.startswith("-") and endpoint is None:
        endpoint = arg
    else:
        fail("unsupported fixture gh argument: " + arg)
if not endpoint or not endpoint.startswith("repos/" + state["repository"] + "/"):
    fail("request escaped the fixture repository")
url = urlsplit(endpoint[len("repos/" + state["repository"] + "/"):])
parts = url.path.split("/")
query = parse_qs(url.query)
data = json.load(sys.stdin) if read_input else None
state["requests"] += 1
result = None
if parts == ["pulls"] and method == "GET":
    rows = [p for p in state["pulls"] if p["state"] == query.get("state", ["open"])[0]
            and p["base"]["ref"] == query.get("base", [p["base"]["ref"]])[0]]
    page = int(query.get("page", ["1"])[0])
    per_page = int(query.get("per_page", ["100"])[0])
    result = rows[(page - 1) * per_page:page * per_page]
elif parts == ["labels"] and method == "GET":
    page = int(query.get("page", ["1"])[0])
    per_page = int(query.get("per_page", ["100"])[0])
    result = [{"name": label} for label in state["labels"]][(page - 1) * per_page:page * per_page]
elif parts == ["pulls"] and method == "POST":
    if state["fail_creates_remaining"]:
        state["fail_creates_remaining"] -= 1
        state["failed_creates"] += 1
        save()
        fail("injected PR-create failure after the Git push")
    if any(p["state"] == "open" and p["head"]["ref"] == data["head"]
           and p["base"]["ref"] == data["base"] for p in state["pulls"]):
        fail("duplicate open pull request")
    number = state["next_number"]
    state["next_number"] += 1
    result = {"number": number, "state": "open", "title": data["title"], "body": data["body"],
              "base": {"ref": data["base"], "repo": {"full_name": state["repository"]}},
              "head": {"ref": data["head"], "repo": {"full_name": state["repository"]}},
              "user": {"login": state["robot"]}, "labels": [],
              "html_url": "https://github.invalid/fixture/pull/" + str(number)}
    state["pulls"].append(result)
elif len(parts) == 2 and parts[0] == "pulls" and method == "PATCH":
    result = next(p for p in state["pulls"] if p["number"] == int(parts[1]))
    if set(data) - {"title", "body", "state"}:
        fail("unsupported pull update")
    result.update(data)
elif len(parts) == 3 and parts[0] == "issues" and parts[2] == "labels" and method == "POST":
    pull = next(p for p in state["pulls"] if p["number"] == int(parts[1]))
    if set(data["labels"]) - set(state["labels"]):
        fail("unknown repository label")
    labels = {label["name"] for label in pull["labels"]} | set(data["labels"])
    pull["labels"] = [{"name": label} for label in sorted(labels)]
    result = pull["labels"]
else:
    fail("unsupported fixture endpoint: " + method + " " + endpoint)
save()
print(json.dumps(result))
'''


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def execute(command, *, cwd=None, env=None, check=True):
    result = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True)
    if check and result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {command!r}\n"
                           f"{result.stdout}\n{result.stderr}")
    return result


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def labels(pull):
    return {item["name"] for item in pull["labels"]}


class Harness:
    def __init__(self, directory, helper_repository, task, image, mapping, revision, roles):
        self.directory = directory
        self.image = image
        self.task = task
        self.implementation = helper_repository
        self.roles = roles
        self.revision = revision
        self.containers = set()
        self.targets = json.loads(mapping.read_text())["targets"]
        self.home = directory / "home"
        self.home.mkdir()
        self.host_config = directory / "host-gitconfig"
        self.host_config.touch()
        # Do not inherit host credential helpers, signing, hooks, or Git overrides.
        self.git_env = {key: value for key, value in os.environ.items()
                        if not key.startswith("GIT_")}
        self.git_env.update(HOME=str(self.home), GIT_CONFIG_GLOBAL=str(self.host_config),
                            GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        self.scripts = [step["script"] for step in task["spec"]["steps"]] if task else [
            '#!/bin/sh\nset -eu\nexec python3 /implementation/scripts/promotion_pr.py '
            '--mapping /opt/promotion/targets.json --repository-dir "$SOURCE" '
            '--environment "$DEPLOYMENT_ENVIRONMENT" --component "$COMPONENT" '
            '--author-dir "$AUTHOR" --gpg-dir "$GPG_CREDS" --title "$PR_TITLE" '
            '--body "$PR_BODY" --hold "$HOLD"\n'
        ]
        helper = directory / "helper.git"
        self.git("clone", "--bare", "--no-hardlinks", str(helper_repository), str(helper))
        available = self.git("--git-dir", str(helper), "cat-file", "-e", self.revision + "^{commit}",
                             check=False)
        require(not task or available.returncode == 0,
                f"helper fixture lacks pinned revision {self.revision}; publish/pin first")
        config = directory / "gitconfig"
        config.write_text(f'[url "file:///fixture/helper.git"]\n\tinsteadOf = {HELPER_URL}\n'
                          '[protocol "file"]\n\tallow = always\n'
                          '[core]\n\thooksPath = /dev/null\n')
        author = directory / "author"
        author.mkdir()
        for name, value in {"github_personal_access_token": TOKEN,
                            "github_username": ROBOT,
                            "github_email": "promotion-smoke@example.invalid"}.items():
            (author / name).write_text(value + "\n")
        self.generate_signing_key()
        binary = directory / "bin"
        binary.mkdir()
        (binary / "gh").write_text(FAKE_GH)
        (binary / "gh").chmod(0o755)
        (binary / "git").write_text(
            '#!/bin/sh\nexec /usr/bin/git -c protocol.file.allow=always '
            '-c url.file:///fixture/helper.git.insteadOf=' + HELPER_URL + ' "$@"\n')
        (binary / "git").chmod(0o755)

    def git(self, *args, cwd=None, check=True):
        return execute(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
                       cwd=cwd, env=self.git_env, check=check)

    def generate_signing_key(self):
        """Create a throwaway signing identity in the same layout as the robot credentials."""
        credentials = self.directory / "gpg"
        credentials.mkdir()
        script = (
            'set -eu\nexport GNUPGHOME=$(mktemp -d)\nchmod 700 "$GNUPGHOME"\n'
            'printf "%s" fixture-passphrase > /fixture/gpg/gpg_signing_key_passphrase\n'
            'gpg --batch --pinentry-mode loopback --passphrase-file /fixture/gpg/gpg_signing_key_passphrase '
            '--quick-gen-key "Promotion Smoke <promotion-smoke@example.invalid>" ed25519 sign never\n'
            'gpg --batch --pinentry-mode loopback --passphrase-file /fixture/gpg/gpg_signing_key_passphrase '
            '--export-secret-keys | base64 -w0 > /fixture/gpg/gpg_signing_key_secret\n'
            'gpg --list-secret-keys --with-colons | grep "^fpr" | head -1 | cut -d: -f10 '
            '> /fixture/gpg/gpg_signing_key_id\n')
        execute(["docker", "run", "--rm", "--pull=never", "--network=none", "--user",
                 f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 "--env", "HOME=/tmp", "--volume", f"{self.directory}:/fixture:rw",
                 "--entrypoint", "/bin/sh", self.image, "-c", script])

    def close(self):
        for name in tuple(self.containers):
            execute(["docker", "rm", "--force", name], check=False)
            self.containers.discard(name)

    def scenario(self, name, key, *, fail_create=False):
        return Scenario(self, name, key, fail_create=fail_create)

    def run(self, scenario, *, failure=False, hold=False):
        name = f"promotion-task-smoke-{uuid.uuid4().hex}"
        self.containers.add(name)
        prefix = "/fixture/" + scenario.directory.name
        environment = {
            "HOME": "/fixture/home", "SOURCE": prefix + "/source", "AUTHOR": "/fixture/author",
            "GPG_CREDS": "/fixture/gpg", "HOLD": "yes" if hold else "no",
            "DEPLOYMENT_ENVIRONMENT": scenario.key.split("/", 1)[0],
            "COMPONENT": scenario.key.split("/", 1)[1], "PR_TITLE": TITLE,
            "COMMIT_MESSAGE": "Fixture promotion commit", "PR_BODY": BODY,
            "GIT_CONFIG_GLOBAL": "/fixture/gitconfig", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "FIXTURE_GITHUB_STATE": prefix + "/github.json",
            "PATH": "/fixture/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        }
        run_directory = scenario.directory / ("run-" + uuid.uuid4().hex)
        run_directory.mkdir()
        mounts = {
            "/fixture": str(self.directory),
            "/opt/promotion": str(scenario.config),
            "/implementation": str(self.implementation),
            "/tekton/home": str(self.home),
        }
        substitutions = {
            "workspaces.source.path": environment["SOURCE"],
            "workspaces.gh-author.path": environment["AUTHOR"],
            "workspaces.gpg-creds.path": environment["GPG_CREDS"],
            "params.deployment-environment": environment["DEPLOYMENT_ENVIRONMENT"],
            "params.component": environment["COMPONENT"],
            "params.commit_message_header": environment["PR_TITLE"],
            "params.commit_message": environment["COMMIT_MESSAGE"],
            "params.pr-description-details": environment["PR_BODY"],
            "params.hold": environment["HOLD"],
        }
        if self.task:
            empty = {v["name"] for v in self.task["spec"].get("volumes", []) if "emptyDir" in v}
            for volume in empty:
                destination = run_directory / volume
                destination.mkdir()
                for step in self.task["spec"]["steps"]:
                    for mount in step.get("volumeMounts", []):
                        if mount["name"] == volume:
                            mounts[mount["mountPath"]] = str(destination)
        result = None
        try:
            for index, script in enumerate(self.scripts):
                step_environment = dict(environment)
                if self.task:
                    declarations = list(self.task["spec"].get("stepTemplate", {}).get("env", []))
                    declarations += self.task["spec"]["steps"][index].get("env", [])
                    for item in declarations:
                        step_environment[item["name"]] = re.sub(
                            r"\$\(([^)]+)\)", lambda match: substitutions[match[1]], item["value"])
                script_path = run_directory / f"step-{index}.sh"
                script_path.write_text(script)
                inside_script = "/fixture/" + str(script_path.relative_to(self.directory))
                command = ["docker", "run", "--rm", "--name", name, "--pull=never",
                           "--network=none", "--user", f"{os.getuid()}:{os.getgid()}",
                           "--cap-drop=ALL", "--security-opt=no-new-privileges",
                           "--workdir", prefix + "/source"]
                for inside, outside in mounts.items():
                    readonly = {mount["mountPath"] for mount in (
                        self.task["spec"]["steps"][index].get("volumeMounts", []) if self.task else [])
                        if mount.get("readOnly")}
                    mode = "ro,z" if inside in ({"/opt/promotion", "/implementation"} | readonly) else "rw,z"
                    command.extend(["--volume", f"{outside}:{inside}:{mode}"])
                for key, value in step_environment.items():
                    command.extend(["--env", key + "=" + value])
                command.extend(["--entrypoint", "sh", self.image, inside_script])
                result = execute(command, check=False)
                if result.returncode:
                    break
        finally:
            execute(["docker", "rm", "--force", name], check=False)
            self.containers.discard(name)
        if failure:
            require(result.returncode != 0, "expected execution failure, but it succeeded")
        elif result.returncode:
            raise AssertionError(f"Execution failed in {scenario.directory.name}:\n"
                                 f"{result.stdout}\n{result.stderr}")
        return result


class Scenario:
    def __init__(self, harness, name, key, *, fail_create):
        self.harness = harness
        self.key = key
        self.target = copy.deepcopy(harness.targets[key])
        self.directory = harness.directory / name
        self.directory.mkdir()
        self.source = self.directory / "source"
        self.source.mkdir()
        self.origin = self.directory / "origin.git"
        self.config = self.directory / "config"
        self.config.mkdir()
        write_json(self.config / "targets.json", {"version": 1, "targets": harness.targets})
        (self.config / "release-workflows-ref").write_text(harness.revision + "\n")
        self.state_path = self.directory / "github.json"
        self.paths = [item["path"] for item in self.target["files"]]
        self.base_files = {path: f"reviewed pin {index}\n" for index, path in enumerate(self.paths)}
        self.base_files["unrelated/keep.txt"] = "untouched reviewed content\n"
        self.write_files(self.base_files)
        self.git("init", "--initial-branch", self.target["base"])
        self.git("config", "user.name", ROBOT)
        self.git("config", "user.email", "promotion-smoke@example.invalid")
        self.git("add", ".")
        self.git("commit", "-m", "Reviewed base")
        harness.git("init", "--bare", "--initial-branch", self.target["base"], str(self.origin))
        # Container and host each address the same bare repository with their own path.
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "origin", self.target["base"])
        self.git("remote", "set-url", "origin", "file:///fixture/" + name + "/origin.git")
        self.base_sha = self.git("rev-parse", "HEAD").stdout.strip()
        self.base_tree = self.remote_tree(self.target["base"])
        self.marker = f"<!-- image-update:{key} -->"
        purpose = "automation/fixture"
        old = [self.pull(1, "obsolete", [purpose]),
               self.pull(2, "held-label", [purpose, "do-not-merge/hold"]),
               self.pull(3, "held-body", [purpose], body=self.marker + "\n/hold\n"),
               self.pull(4, "human", [purpose], robot="human-fixture-author"),
               self.pull(5, "production", [purpose, "production-approved"]),
               self.pull(6, "other-stream", [purpose], body="<!-- image-update:another/component -->")]
        write_json(self.state_path, {"repository": self.target["repository"], "robot": ROBOT,
                                    "labels": sorted({purpose, "do-not-merge/hold", "human/reviewed",
                                                      *self.target["labels"]}),
                                    "pulls": old, "next_number": 100, "requests": 0,
                                    "fail_creates_remaining": int(fail_create), "failed_creates": 0})
        self.initial_pulls = copy.deepcopy(old)

    def git(self, *args):
        return self.harness.git(*args, cwd=self.source)

    def remote_git(self, *args, check=True):
        return self.harness.git("--git-dir", str(self.origin), *args, check=check)

    def remote_tree(self, ref):
        paths = self.remote_git("ls-tree", "-r", "--name-only", "-z", ref).stdout.split("\0")
        return {path: self.remote_git("show", f"{ref}:{path}").stdout for path in paths if path}

    def head(self):
        result = self.remote_git("rev-parse", "--verify", "refs/heads/" + self.target["branch"], check=False)
        return result.stdout.strip() if result.returncode == 0 else None

    def commit_count(self):
        return int(self.remote_git("rev-list", "--all", "--count").stdout)

    def state(self):
        return json.loads(self.state_path.read_text())

    def pull(self, number, head, labels_, *, body=None, robot=ROBOT):
        repository = self.target["repository"]
        return {"number": number, "state": "open", "title": "Existing proposal",
                "body": self.marker if body is None else body,
                "base": {"ref": self.target["base"], "repo": {"full_name": repository}},
                "head": {"ref": "fixture/" + head, "repo": {"full_name": repository}},
                "user": {"login": robot}, "labels": [{"name": value} for value in labels_],
                "html_url": "https://github.invalid/fixture/pull/" + str(number)}

    def write_files(self, files):
        for name, text in files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def desire(self, version):
        desired = {path: f"desired {version} pin {index}\n" for index, path in enumerate(self.paths)}
        self.write_files(desired)
        return dict(self.base_files, **desired)

    def verify_tree(self, expected):
        require(self.remote_tree(self.target["base"]) == self.base_tree, "Task modified the base tree")
        require(self.remote_tree(self.target["branch"]) == expected, "published Git tree is not exactly desired")
        changed = self.remote_git("diff", "--name-only", "-z", self.target["base"], self.target["branch"]).stdout
        require(set(filter(None, changed.split("\0"))) == set(self.paths), "not every allowed pin path was published")
        require(self.commit_count() == 2, "expected exactly base plus one promotion commit")
        head = self.remote_git("cat-file", "commit", "refs/heads/" + self.target["branch"]).stdout
        require("gpgsig " in head, "promotion commit is not signed")

    def current(self):
        pulls = [pull for pull in self.state()["pulls"] if pull["head"]["ref"] == self.target["branch"]]
        require(len(pulls) == 1, "expected exactly one explicit-head PR")
        return pulls[0]

    def verify_old(self):
        actual = [pull for pull in self.state()["pulls"] if pull["number"] < 100]
        require(actual == self.initial_pulls, "unrelated open proposals were changed")

    def verify_pull(self, expected_labels):
        pull = self.current()
        require(pull["state"] == "open", "replacement PR is not open")
        require(pull["title"] == TITLE, "Task title not reflected literally in GitHub state")
        require(self.marker in pull["body"] and BODY in pull["body"],
                "replacement PR body does not retain literal input and stream identity")
        require(not any((self.harness.directory / name).exists()
                        for name in ("injected-title", "injected-body")),
                "PR text was executed instead of treated as data")
        require(labels(pull) == set(expected_labels), "replacement labels differ from policy or lost human labels")
        return pull


def retry_and_hold(harness):
    scenario = harness.scenario("retry-and-hold", harness.roles["retry"], fail_create=True)
    expected = scenario.desire("first")
    result = harness.run(scenario, failure=True)
    require(scenario.state()["failed_creates"] == 1,
            f"Execution did not reach the injected PR-create failure:\n{result.stdout}\n{result.stderr}")
    scenario.verify_tree(expected)
    scenario.verify_old()
    require(len(scenario.state()["pulls"]) == len(scenario.initial_pulls), "failed create left a PR")
    pushed = scenario.head()
    count = scenario.commit_count()
    harness.run(scenario)
    require(scenario.head() == pushed and scenario.commit_count() == count,
            "retry created an additional commit instead of reconciling the pushed branch")
    scenario.verify_tree(expected)
    scenario.verify_pull(set(scenario.target["labels"]))
    scenario.verify_old()
    # Simulate a reviewer holding and labeling the live PR between reconciliations.
    state = scenario.state()
    current = next(pull for pull in state["pulls"] if pull["number"] == 100)
    current["body"] += "\n/hold\n"
    current["labels"].extend([{"name": "do-not-merge/hold"}, {"name": "human/reviewed"}])
    write_json(scenario.state_path, state)
    harness.run(scenario)
    require(scenario.head() == pushed and scenario.commit_count() == count,
            "held PR refresh created an unnecessary commit")
    pull = scenario.verify_pull({*scenario.target["labels"],
                                 "do-not-merge/hold", "human/reviewed"})
    require("/hold" in pull["body"].splitlines(), "existing reviewer hold was discarded")
    scenario.verify_tree(expected)
    scenario.verify_old()
    print("PASS push/create-failure/retry and existing reviewer hold/labels")


def already_desired(harness):
    scenario = harness.scenario("already-desired", harness.roles["retry"])
    refs = scenario.remote_git("show-ref").stdout
    before = scenario.state()
    harness.run(scenario)
    require(scenario.remote_git("show-ref").stdout == refs, "no-op changed remote refs")
    require(scenario.head() is None and scenario.commit_count() == 1, "no-op published a branch or empty commit")
    require(scenario.git("rev-parse", "HEAD").stdout.strip() == scenario.base_sha, "no-op committed locally")
    require(scenario.remote_tree(scenario.target["base"]) == scenario.base_tree, "no-op changed main's tree")
    require(scenario.state() == before, "already-desired main created/updated/closed a PR")
    print("PASS main-already-desired has no commit, branch, or PR")


def publish_all_paths(harness, name, key, *, hold=False):
    scenario = harness.scenario(name, key)
    expected = scenario.desire("all-files")
    harness.run(scenario, hold=hold)
    scenario.verify_tree(expected)
    expected_labels = set(scenario.target["labels"])
    if hold:
        expected_labels.add("do-not-merge/hold")
    scenario.verify_pull(expected_labels)
    scenario.verify_old()
    print(f"PASS {key}: complete {len(scenario.paths)}-file Git tree and GitHub policy")


def reject_unlisted(harness, *, staged):
    name = "reject-staged" if staged else "reject-untracked"
    scenario = harness.scenario(name, harness.roles["multi"])
    scenario.desire("must-not-publish")
    scenario.write_files({"outside/forbidden.txt": "must not leave the workspace\n"})
    if staged:
        scenario.git("add", "outside/forbidden.txt")
    before = scenario.state()
    refs = scenario.remote_git("show-ref").stdout
    harness.run(scenario, failure=True)
    require(scenario.remote_git("show-ref").stdout == refs and scenario.commit_count() == 1,
            "disallowed workspace content reached the remote")
    require(scenario.remote_tree(scenario.target["base"]) == scenario.base_tree, "rejected run changed main")
    require(scenario.state() == before, "rejected run mutated GitHub")
    require(scenario.git("rev-parse", "HEAD").stdout.strip() == scenario.base_sha,
            "rejected run made a local promotion commit")
    print(f"PASS finite allowlist rejects {'staged' if staged else 'untracked'} outside paths")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--helper-repository", type=Path, default=ROOT)
    parser.add_argument("--mapping", type=Path, default=DEFAULT_MAPPING)
    parser.add_argument("--task", type=Path, help="optional actual consumer Task YAML")
    parser.add_argument("--ref-file", type=Path, help="consumer's configured immutable helper ref")
    parser.add_argument("--image", default="quay.io/3scale-sre/soyuz:v4.5.7-ci")
    parser.add_argument("--retry-target", default="preview/automatic")
    parser.add_argument("--multi-target", default="preview/multi")
    parser.add_argument("--manual-target", default="production/multi")
    parser.add_argument("--unlabeled-target", default="preview/manual")
    args = parser.parse_args()
    scratch = args.scratch.resolve()
    helper = args.helper_repository.resolve()
    require(helper.is_dir(), "--helper-repository must be a local Git repository")
    revision = args.ref_file.read_text().strip() if args.ref_file else execute(
        ["git", "-C", str(helper), "rev-parse", "HEAD"]).stdout.strip()
    execute(["docker", "image", "inspect", args.image])
    task = None
    if args.task:
        extracted = execute([
            "docker", "run", "--rm", "--pull=never", "--network=none",
            "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--volume", f"{args.task.resolve()}:/task.yaml:ro,z",
            "--entrypoint", "yq", args.image, "-o=json", ".", "/task.yaml",
        ]).stdout
        task = json.loads(extracted)
    roles = {"retry": args.retry_target, "multi": args.multi_target,
             "manual": args.manual_target, "unlabeled": args.unlabeled_target}
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="promotion-smoke-", dir=scratch) as temporary:
        harness = None
        try:
            harness = Harness(Path(temporary), helper, task, args.image,
                              args.mapping.resolve(), revision, roles)
            implementation = f"Task checkout {revision}" if task else f"working tree {helper}"
            print(f"Running promotion execution with {args.image}, {implementation}", flush=True)
            retry_and_hold(harness)
            already_desired(harness)
            publish_all_paths(harness, "multi-file-staging", roles["multi"], hold=True)
            publish_all_paths(harness, "multi-file-production", roles["manual"])
            publish_all_paths(harness, "unlabeled-staging", roles["unlabeled"])
            reject_unlisted(harness, staged=False)
            reject_unlisted(harness, staged=True)
        finally:
            if harness is not None:
                harness.close()
    print("PASS all promotion smoke scenarios; owned containers and fixtures removed")


if __name__ == "__main__":
    main()
