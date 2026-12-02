"""Dockerfile scan for the Cloudsmith CI lint (CS201-CS204).

Image builds run package managers too, in CI, on Render, or on a laptop, and
the GitHub setup action does not reach inside `docker build`. This module reads
every Dockerfile in a repository, follows stages, and reports installs that
have no Cloudsmith configuration. Package managers for the operating system
(apt-get, apk, yum) are ignored. It is a text scan, not a Docker parser:
it understands line continuations, comments, heredoc RUN bodies, ARG, ENV, and
`RUN --mount=type=secret`.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from cloudsmith_ci_lint import (
    ENV_PREFIX,
    INSTALL_COMMANDS,
    UV_EPHEMERAL,
    cache_busting_commands,
    cache_busting_tool,
    escape_command,
    fingerprint,
    normalize,
    public_registry,
    read_file,
    shell_segments,
    source_configuration_text,
)

DOCKER_DOCS = "docs/cloudsmith-ci.md#dockerfile-builds"
SKIP_DIRECTORIES = {".git", "node_modules", ".terraform", ".venv", "venv", "site-packages", "vendor"}
EXEMPT_COMMENT = re.compile(r"\A#\s*cloudsmith-lint-exempt:\s*(\S.*)\Z", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


@dataclass
class Instruction:
    keyword: str
    args: str
    line: int
    exempt: str = ""


def is_dockerfile(name: str) -> bool:
    if name.endswith(".dockerignore"):
        return False
    return (
        name in ("Dockerfile", "Containerfile")
        or name.startswith(("Dockerfile.", "Containerfile."))
        or name.endswith((".Dockerfile", ".dockerfile"))
    )


def dockerfiles(root: Path) -> list[Path]:
    found = []
    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = sorted(item for item in subdirectories if item not in SKIP_DIRECTORIES)
        found += [Path(directory, name) for name in names if is_dockerfile(name) and Path(directory, name).is_file()]
    return sorted(found, key=lambda path: path.parts)


HEREDOC_MARKER = re.compile(r"<<-?\s*[\"']?([A-Za-z_]\w*)[\"']?")


def parse(content: str) -> list[Instruction]:
    lines = content.splitlines()
    instructions: list[Instruction] = []
    exempt = ""
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped:
            index += 1
            continue
        if stripped.startswith("#"):
            match = EXEMPT_COMMENT.match(stripped)
            exempt = match.group(1).strip() if match else exempt
            index += 1
            continue

        start, parts, current = index + 1, [], stripped
        while True:
            if current.endswith("\\"):
                parts.append(current[:-1].strip())
                index += 1
                # Comments and blank lines inside a continuation are dropped by Docker.
                while index < len(lines) and (not lines[index].strip() or lines[index].strip().startswith("#")):
                    index += 1
                if index >= len(lines):
                    break
                current = lines[index].strip()
            else:
                parts.append(current)
                index += 1
                break
        text = " ".join(part for part in parts if part)
        keyword, _separator, args = text.partition(" ")
        keyword = keyword.upper()

        heredoc = HEREDOC_MARKER.search(args) if keyword == "RUN" else None
        if heredoc:
            body = []
            while index < len(lines) and lines[index].strip() != heredoc.group(1):
                body.append(lines[index])
                index += 1
            index += 1
            args = args + "\n" + "\n".join(body)

        instructions.append(Instruction(keyword, args.strip(), start, exempt))
        exempt = ""
    return instructions


# ---------------------------------------------------------------------------
# Install and configuration detection
# ---------------------------------------------------------------------------

# Installers that matter in a build. Beyond the workflow lint's list: yarn with
# no subcommand, add commands, and the commands vendoring scripts use.
DOCKER_INSTALLS = INSTALL_COMMANDS + [
    re.compile(r"\Anpm\s+add(?:\s|\Z)", re.ASCII),
    re.compile(r"\Apnpm\s+add(?:\s|\Z)", re.ASCII),
    re.compile(r"\Ayarn(?:\s+add)?\s*\Z|\Ayarn\s+add(?:\s|\Z)", re.ASCII),
    re.compile(r"\Apip3?\s+(?:download|wheel)(?:\s|\Z)", re.ASCII),
    re.compile(r"\Apython3?\s+-m\s+pip\s+(?:download|wheel)(?:\s|\Z)", re.ASCII),
    re.compile(r"\Auv\s+add(?:\s|\Z)", re.ASCII),
]
# Installs that fetch at container start, when they sit in ENTRYPOINT or CMD.
RUNTIME_INSTALLS = [
    re.compile(r"\A(?:uvx|uv\s+tool\s+run|pipx\s+run|pnpm\s+dlx|yarn\s+dlx)(?:\s|\Z)", re.ASCII),
    re.compile(r"\Anpm\s+(?:ci|install|i|exec)(?:\s|\Z)", re.ASCII),
    re.compile(r"\Apip3?\s+install(?:\s|\Z)", re.ASCII),
    re.compile(r"\Auv\s+(?:sync|pip\s+install)(?:\s|\Z)", re.ASCII),
]
NPX = re.compile(r"\Anpx(?:\s|\Z)", re.ASCII)
OFFLINE = re.compile(r"(?:\A|\s)--(?:no-index|offline)(?:[=\s]|\Z)", re.ASCII)
SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\||\n")
RUN_FLAGS = re.compile(r"\A(?:--[\w-]+(?:=\S+)?\s+)+")
MOUNT_OPTIONS = re.compile(r"--mount=(\S+)", re.ASCII)
SECRET_MOUNT = re.compile(r"--mount=(?:\S*,)?type=secret(?:,\S*)?", re.ASCII)
LEAKY_NAME = re.compile(r"CLOUDSMITH\w*(?:TOKEN|KEY|PASSWORD|SECRET)|\AUV_INDEX\w*_PASSWORD\Z", re.IGNORECASE)

PYTHON_VARIABLES = {"PIP_INDEX_URL", "UV_INDEX_URL", "UV_DEFAULT_INDEX", "PIPENV_PYPI_MIRROR"}
NPM_VARIABLES = {"NPM_CONFIG_REGISTRY", "NPM_CONFIG_USERCONFIG"}
HOSTS = {"python": ("dl.cloudsmith.io",), "npm": ("npm.cloudsmith.io",)}
URL = re.compile(r"(?:[a-z][a-z0-9+.-]*:)?//[^\s\"'`<>]+", re.IGNORECASE)
REFERENCE = re.compile(r"\$\{?[A-Za-z_]\w*")


def names_host(text: str, hosts: tuple[str, ...]) -> bool:
    """True when a URL in text has exactly one of these hostnames.

    Parses each URL, so https://evil.example/dl.cloudsmith.io/ does not count.
    """
    for match in URL.finditer(text):
        url = match.group(0)
        try:
            host = urlsplit(url if not url.startswith("//") else "https:" + url).hostname or ""
        except ValueError:
            continue
        if host in hosts:
            return True
    return False


def ecosystem(command: str) -> str:
    if re.match(r"(?:npm|npx|pnpm|yarn)(?:\s|\Z)", command):
        return "npm"
    return "python"


@dataclass
class Config:
    """What an earlier ARG or ENV in the stage set for each ecosystem."""

    python: bool = False
    npm: bool = False
    uv_user: set[str] = field(default_factory=set)
    uv_password: set[str] = field(default_factory=set)

    def named_uv_credentials(self) -> bool:
        return bool(self.uv_user & self.uv_password)


def registry_value(value: str | None, hosts: tuple[str, ...]) -> bool:
    """A registry variable counts when it names Cloudsmith, is a reference, or is an ARG supplied at build time."""
    if value is None:
        return True
    if public_registry(value):
        return False
    return names_host(value, hosts) or bool(REFERENCE.search(value))


def assignments(keyword: str, args: str) -> list[tuple[str, str | None]]:
    """(name, value) pairs of an ARG or ENV instruction; the value is None for an ARG with no default."""
    try:
        tokens = shlex.split(args)
    except ValueError:
        tokens = args.split()
    if keyword == "ENV" and tokens and "=" not in tokens[0]:
        return [(tokens[0], " ".join(tokens[1:]))]
    pairs = []
    for token in tokens:
        name, separator, value = token.partition("=")
        pairs.append((name, value if separator else None))
    return pairs


def apply_assignment(config: Config, name: str, value: str | None) -> None:
    upper = name.upper()
    if upper in PYTHON_VARIABLES and registry_value(value, HOSTS["python"]):
        config.python = True
    if upper in NPM_VARIABLES and registry_value(value, HOSTS["npm"]):
        config.npm = True
    if match := re.fullmatch(r"UV_INDEX_(\w+)_(USERNAME|PASSWORD)", upper):
        (config.uv_user if match[2] == "USERNAME" else config.uv_password).add(match[1])


def leaks_credential(name: str, value: str | None) -> bool:
    if LEAKY_NAME.search(name):
        return True
    if value:
        for match in URL.finditer(value):
            try:
                parts = urlsplit(match.group(0) if not match.group(0).startswith("//") else "https:" + match.group(0))
            except ValueError:
                continue
            host = parts.hostname or ""
            if parts.password and (host == "cloudsmith.io" or host.endswith(".cloudsmith.io")):
                return True
    return False


class RunInstall(NamedTuple):
    command: str
    ecosystem: str


def run_segments(command: str) -> list[tuple[str, str]]:
    """(segment without leading env assignments, the assignments) of a shell command."""
    segments = []
    for part in SEGMENT_SPLIT.split(command):
        part = part.strip()
        if not part:
            continue
        prefix = ENV_PREFIX.match(part)
        segments.append((part[prefix.end():] if prefix else part, prefix.group(0) if prefix else ""))
    return segments


def run_installs(command: str) -> list[RunInstall]:
    installs = []
    for segment, _prefix in run_segments(command):
        if any(pattern.search(segment) for pattern in DOCKER_INSTALLS) and not OFFLINE.search(segment):
            installs.append(RunInstall(segment, ecosystem(segment)))
    return installs


SHELL_WRAPPER = re.compile(r"\A(?:\S*/)?(?:ba|z)?sh\s+-l?c\s+", re.ASCII)


def runtime_installs(command: str) -> list[str]:
    found = []
    command = SHELL_WRAPPER.sub("", command.strip(), count=1)
    for segment in shell_segments(command):
        segment = ENV_PREFIX.sub("", segment, count=1)
        if any(pattern.search(segment) for pattern in RUNTIME_INSTALLS):
            found.append(segment)
        elif NPX.search(segment):
            arguments = segment.split()[1:]
            package = next((token for token in arguments if not token.startswith("-")), "")
            if any(token in ("-y", "--yes", "-p") or token.startswith("--package") for token in arguments) or (
                "@" in package.removeprefix("@")
            ):
                found.append(segment)
        elif re.match(r"uv\s+run\b", segment) and UV_EPHEMERAL.search(segment):
            found.append(segment)
    return found


def secret_covers(args: str, wanted: str) -> bool:
    """A RUN mounts a build secret meant for this ecosystem's registry config."""
    for mount in SECRET_MOUNT.findall(args):
        if wanted == "python" and re.search(r"cloudsmith|netrc|pip|uv|pypi|index", mount, re.IGNORECASE):
            return True
        if wanted == "npm" and re.search(r"cloudsmith|npmrc|npm", mount, re.IGNORECASE):
            return True
    return False


def run_configured(
    install: RunInstall, args: str, config: Config, repository_text: str, copied_text: str
) -> bool:
    wanted = install.ecosystem
    # An explicit public registry anywhere in the RUN means the install is not on Cloudsmith.
    if public_registry(args):
        return False
    if getattr(config, wanted):
        return True
    if wanted == "python" and config.named_uv_credentials():
        return True
    if names_host(args, HOSTS[wanted]) or secret_covers(args, wanted):
        return True
    if wanted == "python" and re.search(r"UV_INDEX_(\w+)_USERNAME", args) and re.search(r"UV_INDEX_(\w+)_PASSWORD", args):
        return True
    # The project's own config files (pyproject.toml, .npmrc, uv.toml, pip.conf) can name the registry.
    return names_host(f"{repository_text}\n{copied_text}", HOSTS[wanted])


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------


class Code(NamedTuple):
    label: str
    message: str
    why: str


DOCKER_CODES = {
    "CS201": Code(
        "install without Cloudsmith configuration",
        "This Dockerfile RUN installs {ecosystems} packages without Cloudsmith index configuration.",
        "Image builds that install from public registries bypass Cloudsmith's package policies (such as blocks on "
        "vulnerable or malicious versions) and per-build download attribution.",
    ),
    "CS202": Code(
        "runtime install in ENTRYPOINT or CMD",
        "This Dockerfile {keyword} installs packages every time the container starts.",
        "A runtime install fetches the latest matching version at every start, outside the reviewed build, so a "
        "newly published bad version or a registry outage reaches production without a new image.",
    ),
    "CS203": Code(
        "credential stored in an image layer",
        "This Dockerfile {keyword} sets a Cloudsmith credential, which stays in the image and its build history.",
        "ARG and ENV values are readable with `docker history` and from the running container by anyone who can "
        "pull the image.",
    ),
    "CS204": Code(
        "RUN mounts a package cache and discards it",
        "This Dockerfile RUN mounts a BuildKit cache and also discards the package cache, so the mount saves nothing.",
        "A `--mount=type=cache` keeps downloaded packages between builds only if the command leaves them there. "
        "Pruning or bypassing the cache in the same RUN forces every build to download every package again, and "
        "Cloudsmith bills every byte it delivers.",
    ),
}

PYTHON_INDEX = "https://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/"
NPM_REGISTRY = "https://npm.cloudsmith.io/georgian/georgian-main/"


def fix_steps(code: str, ecosystems: list[str], commands: list[str] | None = None) -> list[str]:
    if code == "CS202":
        return [
            "Install the tool in a RUN step during the build (with the Cloudsmith configuration from the CS201 fix) "
            "and pin its version, then start it from the image rather than through npx, uvx or pipx.",
        ]
    if code == "CS204":
        return [
            "Remove the cache-busting command or variable (`uv cache prune --ci`, `uv cache clean`, `--no-cache`, "
            "`--no-cache-dir`, `UV_NO_CACHE`, `PIP_NO_CACHE_DIR`) from this RUN. The cache mount is not part of the "
            "image layer, so it does not grow the image.",
        ]
    if code == "CS203":
        return [
            "Remove the ARG or ENV. Pass the credential as a BuildKit secret mount "
            "(`RUN --mount=type=secret,id=cloudsmith_netrc,target=/root/.netrc ...`), which is never written to a layer.",
        ]
    steps = []
    example = {eco: next((c for c in commands or [] if ecosystem(c) == eco), None) for eco in ("python", "npm")}
    if "python" in ecosystems:
        steps.append(
            "Pip and uv: mount the CI netrc as a BuildKit secret and point the installer at the Cloudsmith index "
            "(the secret is not written to a layer; target must be the build user's home):\n"
            "  RUN --mount=type=secret,id=cloudsmith_netrc,target=/root/.netrc \\\n"
            f"      PIP_INDEX_URL={PYTHON_INDEX} UV_INDEX_URL={PYTHON_INDEX} \\\n"
            f"      {example['python'] or 'pip install -r requirements.txt'}"
        )
    if "npm" in ecosystems:
        steps.append(
            "npm, pnpm and yarn: mount the npm config and the token as BuildKit secrets "
            "(`env=` needs `# syntax=docker/dockerfile:1.10` or later):\n"
            "  RUN --mount=type=secret,id=cloudsmith_npmrc,target=/root/.npmrc \\\n"
            "      --mount=type=secret,id=cloudsmith_api_key,env=CLOUDSMITH_API_KEY \\\n"
            f"      NPM_CONFIG_REGISTRY={NPM_REGISTRY} {example['npm'] or 'npm ci'}"
        )
    steps.append(
        "In the CI job, run `setup-cloudsmith` first (python-repository and/or npm-repository), then build with "
        "`secret-files: cloudsmith_netrc=${{ env.NETRC }}` and `cloudsmith_npmrc=${{ env.NPM_CONFIG_USERCONFIG }}` "
        "and `secrets: cloudsmith_api_key=${{ env.CLOUDSMITH_API_KEY }}` on docker/build-push-action, or "
        "`docker build --secret id=cloudsmith_netrc,src=$NETRC`. Never pass the token with --build-arg."
    )
    steps.append(
        "Render Docker builds, and builds on a laptop, need their own source for the secret. For Render, follow "
        "the Render fix steps for a `render-pull-<service>` entitlement token."
    )
    return steps


@dataclass
class DockerFinding:
    code: str
    level: str
    file: str
    line: int
    message: str
    fix: list[str]
    commands: list[str]
    ecosystems: list[str] = field(default_factory=list)
    stage: int = 1

    @property
    def why(self) -> str:
        return DOCKER_CODES[self.code].why

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.code, self.file, " ".join(" ".join(self.commands).split()))

    def details(self) -> list[str]:
        lines = [f"Stage: {self.stage}", *(f"Command: {command}" for command in self.commands), f"Why: {self.why}", "Fix:"]
        for number, step in enumerate(self.fix, start=1):
            first, *rest = step.split("\n")
            lines += [f"  {number}. {first}", *(f"     {line}" for line in rest)]
        return lines + [f"Docs: {DOCKER_DOCS}"]

    def emit(self) -> None:
        title = f"Cloudsmith Dockerfile lint {self.code}"
        location = f"file={escape_command(self.file)},line={self.line},title={escape_command(title)}"
        print(f"::{self.level} {location}::{escape_command(chr(10).join([self.message, *self.details()]))}")
        print(f"{self.file}:{self.line}: {self.code}: {self.message}")
        for line in self.details():
            print(f"  {line}")

    def record(self) -> dict:
        return {
            "code": self.code,
            "level": self.level,
            "file": self.file,
            "line": self.line,
            "message": self.message,
            "fix": "\n".join(f"{number}. {step}" for number, step in enumerate(self.fix, start=1)),
            "command": "; ".join(self.commands),
            "ecosystems": self.ecosystems,
            "fingerprint": self.fingerprint,
        }


def lint_dockerfile(root: Path, path: Path, level: str) -> list[DockerFinding]:
    content = read_file(path)
    if content is None:
        return []
    relative = str(path.relative_to(root))
    repository_text = source_configuration_text(root, normalize(path.parent)).lower()
    findings: list[DockerFinding] = []

    stages: dict[str, Config] = {}
    config = Config()
    stage = 0
    copied_text = ""

    for instruction in parse(content):
        keyword, args = instruction.keyword, instruction.args
        if keyword == "FROM":
            stage += 1
            match = re.match(r"(?:--\S+\s+)*(\S+)(?:\s+[Aa][Ss]\s+(\S+))?", args)
            base = match.group(1).lower() if match else ""
            config = copy.deepcopy(stages.get(base, Config()))
            if match and match.group(2):
                stages[match.group(2).lower()] = config
            copied_text = ""
        elif keyword in ("ARG", "ENV"):
            for name, value in assignments(keyword, args):
                apply_assignment(config, name, value)
                if leaks_credential(name, value) and not instruction.exempt:
                    code = DOCKER_CODES["CS203"]
                    findings.append(DockerFinding(
                        "CS203", level, relative, instruction.line,
                        code.message.format(keyword=keyword), fix_steps("CS203", []), [f"{keyword} {name}"], [], stage,
                    ))
        elif keyword == "COPY" or keyword == "ADD":
            for config_file in re.findall(r"(\S*(?:\.npmrc|pip\.conf|uv\.toml|\.netrc|pyproject\.toml))\b", args):
                candidate = path.parent / Path(config_file).name
                copied_text += "\n" + (read_file(candidate) or "").lower()
        elif keyword == "RUN" and not instruction.exempt:
            body = RUN_FLAGS.sub("", args, count=1)
            installs = run_installs(body)
            unconfigured = [i for i in installs if not run_configured(i, args, config, repository_text, copied_text)]
            if unconfigured:
                ecosystems = list(dict.fromkeys(i.ecosystem for i in unconfigured))
                names = " and ".join({"python": "Python", "npm": "npm"}[eco] for eco in ecosystems)
                findings.append(DockerFinding(
                    "CS201", level, relative, instruction.line,
                    DOCKER_CODES["CS201"].message.format(ecosystems=names), fix_steps("CS201", ecosystems, [i.command for i in unconfigured]),
                    [i.command for i in unconfigured], ecosystems, stage,
                ))
            if busting := [
                (command, reason)
                for command, reason in cache_busting_commands(body)
                if cache_busting_tool(reason) in cache_mount_tools(args)
            ]:
                findings.append(DockerFinding(
                    "CS204", level, relative, instruction.line,
                    DOCKER_CODES["CS204"].message, fix_steps("CS204", []),
                    [command for command, _reason in busting], [], stage,
                ))
        elif keyword in ("ENTRYPOINT", "CMD") and not instruction.exempt:
            try:
                parsed = json.loads(args)
                command = " ".join(str(item) for item in parsed) if isinstance(parsed, list) else args
            except ValueError:
                command = args
            if found := runtime_installs(command):
                findings.append(DockerFinding(
                    "CS202", level, relative, instruction.line,
                    DOCKER_CODES["CS202"].message.format(keyword=keyword), fix_steps("CS202", []), found, [], stage,
                ))
    return findings


def cache_mount_tools(args: str) -> set[str]:
    """Package caches (`uv`, `pip`) that this RUN's BuildKit cache mounts hold.

    A mount counts for a tool when its target is that tool's cache directory (a path with a `uv` or `pip`
    component) or the shared `.cache` parent of both. Mounts for other tools, such as `/go/pkg/mod`,
    do not count, so `pip --no-cache-dir` next to a Go module mount is not reported.
    """
    tools: set[str] = set()
    for options in MOUNT_OPTIONS.findall(args):
        fields = dict(item.split("=", 1) for item in options.split(",") if "=" in item)
        if fields.get("type") != "cache":
            continue
        target = fields.get("target") or fields.get("dst") or fields.get("destination") or ""
        parts = [part for part in target.strip("\"'").split("/") if part]
        if not parts:
            continue
        if parts[-1] == ".cache":
            tools |= {"uv", "pip"}
        tools |= {tool for tool in ("uv", "pip") if tool in parts}
    return tools


def lint_dockerfiles(root: Path, mode: str = "warn") -> tuple[list[DockerFinding], int]:
    """Return the Dockerfile findings and the number of Dockerfiles scanned."""
    level = "error" if mode == "error" else "warning"
    files = dockerfiles(root)
    return [finding for path in files for finding in lint_dockerfile(root, path, level)], len(files)


def summary(findings: list[DockerFinding], files: int) -> str:
    text = f"{len(findings)} issue(s)" if findings else "no issues"
    return f"Cloudsmith Dockerfile lint found {text} in {files} Dockerfile(s)."
