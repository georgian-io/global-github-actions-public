#!/usr/bin/env python3
"""Report GitHub Actions dependency installs that do not go through Cloudsmith.

The lint reads .github/workflows, follows Makefile targets and uv project
metadata that workflow steps call, and reports CS001-CS013 findings. It also
scans Render services in env/iac-managed-workspaces/render (CS101-CS106, see
render_lint.py) and every Dockerfile in the repository (CS201-CS203, see
dockerfile_lint.py).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
from urllib.parse import urlsplit
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None


POETRY_COMMAND = re.compile(r"\Apoetry\s+(?:install|add|lock|update|sync)(?:\s|\Z)", re.ASCII)

INSTALL_COMMANDS = [
    re.compile(r"\Anpm\s+(?:ci|install|i)(?:\s|\Z)", re.ASCII),
    re.compile(r"\Apnpm\s+(?:install|i)(?:\s|\Z)", re.ASCII),
    re.compile(r"\Ayarn\s+install(?:\s|\Z)", re.ASCII),
    re.compile(r"\Abun\s+(?:install|i|ci)(?:\s|\Z)", re.ASCII),
    re.compile(r"\A(?:\S+/)?pip3?\s+install(?:\s|\Z)", re.ASCII),
    re.compile(r"\A(?:\S+/)?python3?\s+-m\s+pip\s+install(?:\s|\Z)", re.ASCII),
    # Fetches from the index like an install; vendoring for a source deploy uses it.
    re.compile(r"\A(?:\S+/)?pip3?\s+(?:download|wheel)(?:\s|\Z)", re.ASCII),
    re.compile(r"\A(?:\S+/)?python3?\s+-m\s+pip\s+(?:download|wheel)(?:\s|\Z)", re.ASCII),
    re.compile(r"\Auv\s+sync(?:\s|\Z)", re.ASCII),
    re.compile(r"\Auv\s+pip\s+install(?:\s|\Z)", re.ASCII),
    re.compile(r"\Auv\s+tool\s+install(?:\s|\Z)", re.ASCII),
    POETRY_COMMAND,
    re.compile(r"\Apipenv\s+install(?:\s|\Z)", re.ASCII),
]

MAKEFILE_NAMES = ["Makefile", "makefile", "GNUmakefile"]
SOURCE_CONFIG_FILES = [".npmrc", ".pypirc", "pip.conf", "pip.ini", "uv.toml", "pyproject.toml", "poetry.toml"]
MAX_MAKE_DEPTH = 5

PUBLIC_REGISTRIES = [
    "registry.npmjs.org",
    "registry.npmjs.com",
    "pypi.org/simple",
    "files.pythonhosted.org",
]

CLOUDSMITH_HOSTS = [
    "npm.cloudsmith.io",
    "dl.cloudsmith.io",
]

CLOUDSMITH_AUTH_ACTIONS = [
    re.compile(r"\Acloudsmith-io/cloudsmith-cli-action@"),
]

CLOUDSMITH_SETUP_ACTIONS = [
    re.compile(r"\A\./\.github/actions/setup-cloudsmith(?:@|\Z)"),
    re.compile(r"\Ageorgian-io/terraform-infra/\.github/actions/setup-cloudsmith@"),
    re.compile(r"\Ageorgian-io/global-github-actions-public/\.github/actions/setup-cloudsmith@"),
]

ENV_PREFIX = re.compile(r"\A(?:sudo\s+)?(?:env\s+)?(?:[A-Z_][A-Z0-9_]*=\S+\s+)*", re.ASCII | re.IGNORECASE)
MAKE_COMMAND = re.compile(r"\A(?:make|gmake)(?:\s|\Z)", re.ASCII)
UV_RUN = re.compile(r"\Auv\s+run(?:\s|\Z)", re.ASCII)
UV_RUN_PLAYWRIGHT = re.compile(r"\Auv\s+run\s+playwright\s+install\b", re.ASCII)
UV_EPHEMERAL = re.compile(r"\s--(?:with|with-editable|from)(?:=|\s)", re.ASCII)
UV_NO_SYNC = re.compile(r"\s--no-sync(?:\s|\Z)", re.ASCII)
UV_NO_PROJECT = re.compile(r"\s--no-project(?:\s|\Z)", re.ASCII)
UV_EXTRAS = re.compile(r"\s--(?:extra|all-extras)(?:[=\s]|\Z)", re.ASCII)
INSTALL_LIKE_TARGET = re.compile(r"\A(?:install|setup|bootstrap|deps?|dependencies)(?:[-_].*)?\Z", re.IGNORECASE)

SETUP_UV = re.compile(r"\Aastral-sh/setup-uv@")
SETUP_NODE = re.compile(r"\Aactions/setup-node@")
SETUP_BUN = re.compile(r"\Aoven-sh/setup-bun@")
SETUP_PYTHON = re.compile(r"\Aactions/setup-python@")
ACTIONS_CACHE = re.compile(r"\Aactions/cache(?:/(?:restore|save))?@")
ACTION_VERSION = re.compile(r"@v?(\d+)(?:[.\-]|\Z)")
NODE_INSTALL = re.compile(r"\A(?:npm|pnpm|yarn|bun)\s", re.ASCII)
PYTHON_INSTALL = re.compile(r"\A(?:(?:\S+/)?pip3?|(?:\S+/)?python3?\s+-m\s+pip|poetry|pipenv)\s", re.ASCII)
UV_INSTALL = re.compile(r"\Auv\s+(?:sync|pip\s+install|tool\s+install)(?:\s|\Z)", re.ASCII)
CACHE_PATH_PATTERNS = {
    "uv": re.compile(r"(?:^|[/\\._-])uv(?:$|[/\\._-])|\buv-cache\b|\bUV_CACHE_DIR\b", re.IGNORECASE),
    "node": re.compile(r"(?:npm|pnpm|yarn|bun|node_modules)", re.IGNORECASE),
    "python": re.compile(r"(?:pip|poetry|pipenv|\.venv|venv)", re.IGNORECASE),
}
# GitHub retired Actions Cache v1; setup-uv gained Cache v2 support in v5,
# and actions/cache gained Cache v2 support in v4.
SETUP_UV_MIN_MAJOR = 5
SETUP_UV_UPGRADE = (
    "This setup-uv version uses the retired GitHub Actions Cache v1 API and cannot save or restore caches; "
    "upgrade to astral-sh/setup-uv@v5 or later (for example, v7)."
)
ACTIONS_CACHE_MIN_MAJOR = 4
ACTIONS_CACHE_UPGRADE = (
    "This actions/cache version uses the retired GitHub Actions Cache v1 API and cannot save or restore caches; "
    "upgrade to actions/cache@v4 or later."
)

# Commands and settings that throw away the package cache, so the next install downloads everything again.
# A plain `uv cache prune` only drops unreachable entries and is not matched; `--ci` also drops pre-built wheels.
UV_CACHE_PRUNE_CI = re.compile(r"\Auv\s+cache\s+prune(?:\s+\S+)*?\s+--ci(?:\s|\Z)", re.ASCII)
UV_CACHE_CLEAN = re.compile(r"\Auv\s+cache\s+clean(?:\s|\Z)", re.ASCII)
# `-n` is uv's short form of --no-cache. It is matched only on commands that install, because
# `uv run pytest -n 4` is pytest-xdist.
UV_NO_CACHE_FLAG = re.compile(
    r"\Auv\s+(?:sync|pip\s+(?:install|sync)|tool\s+install)(?:\s+\S+)*?\s(?:--no-cache|-n)(?:\s|\Z)", re.ASCII
)
# `--no-cache` and `-n` are global uv options, so they are also valid before the subcommand
# (`uv --no-cache sync`, `uv -n sync`). Only leading flags are skipped, so `uv run pytest -n 4` is not matched,
# and the subcommand must be one that installs packages (`uv --no-cache version` does not download anything).
UV_GLOBAL_NO_CACHE_FLAG = re.compile(
    r"\Auv(?:\s+-\S+)*?\s(?:--no-cache|-n)(?:\s+-\S+)*\s"
    r"(?:sync|run|add|pip\s+(?:install|sync)|tool\s+(?:install|run))(?:\s|\Z)",
    re.ASCII,
)
PIP_NO_CACHE_FLAG = re.compile(
    r"\A(?:\S+/)?(?:pip3?|python3?\s+-m\s+pip)\s+(?:install|download|wheel)(?:\s+\S+)*?\s--no-cache-dir(?:\s|\Z)",
    re.ASCII,
)
# `--no-cache-dir` is a general pip option, so it is also valid before the subcommand
# (`python -m pip --no-cache-dir install .`).
PIP_GLOBAL_NO_CACHE_FLAG = re.compile(
    r"\A(?:\S+/)?(?:pip3?|python3?\s+-m\s+pip)(?:\s+-\S+)*?\s--no-cache-dir(?:\s+-\S+)*\s"
    r"(?:install|download|wheel)(?:\s|\Z)",
    re.ASCII,
)
NO_CACHE_VARIABLES = ("UV_NO_CACHE", "PIP_NO_CACHE_DIR")
# Only assignments that set the environment count: at the start of a command (`export X=1`, `X=1`,
# `env X=1 uv sync`, `A=b X=1 uv sync`). `echo UV_NO_CACHE=1` only mentions the variable.
NO_CACHE_ASSIGNMENT = re.compile(
    r"\A(?:export\s+|env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*?"
    r"(UV_NO_CACHE|PIP_NO_CACHE_DIR)=[\"']?([^\s\"']*)",
    re.ASCII,
)
TRUTHY_VALUES = {"1", "true", "yes", "on"}

EXEMPT_VARIABLE = "CLOUDSMITH_LINT_EXEMPT"
ALLOW_PUBLIC_VARIABLE = "CLOUDSMITH_LINT_ALLOW_PUBLIC_REGISTRY"
FALSE_VALUES = {"", "false", "0"}

FINDINGS = {
    "CS001": (
        "This install job does not configure Cloudsmith before dependency installation.",
        "Add the shared setup-cloudsmith action before the install step.",
    ),
    "CS002": (
        "This Cloudsmith install job cannot request a GitHub OIDC token.",
        "Set permissions.id-token to write for the workflow or job.",
    ),
    "CS003": (
        "This install job contains an explicit public package registry.",
        "Use Cloudsmith, or set CLOUDSMITH_LINT_ALLOW_PUBLIC_REGISTRY with a review reason.",
    ),
    "CS004": (
        "This dependency-install wrapper could not be resolved statically.",
        "Use an explicit package-manager command or add a bounded resolver for this wrapper.",
    ),
    "CS005": (
        "This Poetry install downloads from PyPI because pyproject.toml has no primary Cloudsmith source.",
        "Declare the Cloudsmith repository as a primary [[tool.poetry.source]] in pyproject.toml.",
    ),
    "CS006": (
        "This Cloud Functions or Cloud Run source deploy builds Python requirements on Google's builders, "
        "which install from PyPI.",
        "Vendor the dependencies in this job after setup-cloudsmith (pip download --only-binary into a directory) "
        "and deploy with GOOGLE_VENDOR_PIP_DEPENDENCIES set to it in the build environment variables. "
        "Or set a Cloudsmith PIP_INDEX_URL in the build environment variables, or a Cloudsmith --index-url in "
        "requirements.txt. See docs/cloudsmith-ci.md#source-deploys.",
    ),
    "CS007": (
        "This Cloudsmith job uses astral-sh/setup-uv without the uv cache, so every run downloads all wheels again.",
        "Add `enable-cache: true` and `prune-cache: false` to astral-sh/setup-uv; Cloudsmith bills every download. "
        "`cache:` is not a setup-uv input, and the default `enable-cache: auto` is off on non-GitHub runners "
        "such as Blacksmith.",
    ),
    "CS008": (
        "This Cloudsmith job enables the uv cache but leaves prune-cache at its default of true, which drops "
        "pre-built wheels before the cache is saved.",
        "Add `prune-cache: false` to astral-sh/setup-uv; Cloudsmith bills every download.",
    ),
    "CS009": (
        "This Cloudsmith job installs packages after actions/setup-node or actions/setup-python without a "
        "working cache, so every run downloads all packages again.",
        "Add `cache: npm`, `cache: pnpm` or `cache: yarn` to actions/setup-node, or `cache: pip`, "
        "`cache: poetry` or `cache: pipenv` to actions/setup-python (or cache the download directory with "
        "actions/cache@v4 or later); Cloudsmith bills every download.",
    ),
    "CS010": (
        "This pull-request-only Cloudsmith job caches packages, but no workflow in the repository runs on "
        "`push` to warm the default-branch cache, so every new pull request downloads all packages again.",
        "Add `push: branches: [main]` to this workflow, or add a cache-warming workflow on `push` to the "
        "default branch with the same runner, runtime version, and cache key.",
    ),
    "CS011": (
        "This Cloudsmith job discards the package cache, so every run downloads all packages again.",
        "Remove the cache-busting command or variable (`uv cache prune --ci`, `uv cache clean`, `--no-cache`, "
        "`--no-cache-dir`, `UV_NO_CACHE`, `PIP_NO_CACHE_DIR`); Cloudsmith bills every download. To keep a saved "
        "cache small, prune with plain `uv cache prune`, which keeps pre-built wheels.",
    ),
    "CS012": (
        "This Cloudsmith job relies on actions/setup-node `cache:` or astral-sh/setup-uv `enable-cache: true` "
        "for its package cache. Both restore only on an exact lockfile match, so every dependency change "
        "downloads every package again through Cloudsmith.",
        "Set `package-cache: true` on setup-cloudsmith, which falls back to the previous cache and downloads "
        "only the new packages, and drop the setup-node `cache:` input or set setup-uv `enable-cache: false` "
        "(otherwise the same files are cached twice). See docs/cloudsmith-ci.md#package-caches.",
    ),
    "CS013": (
        "This job runs astral-sh/setup-uv after setup-cloudsmith with `package-cache: true`. setup-uv v5 and "
        "earlier point UV_CACHE_DIR at their own directory, so uv downloads into a directory the package cache "
        "never saves, and every run downloads every wheel again.",
        "Move the astral-sh/setup-uv step before setup-cloudsmith, so setup-cloudsmith sets UV_CACHE_DIR last. "
        "See docs/cloudsmith-ci.md#package-caches.",
    ),
}


def cache_busting_variable(name: str, value: Any) -> str | None:
    """The reason when an environment variable turns the package cache off."""
    if name.upper() in NO_CACHE_VARIABLES and text(value).strip().lower() in TRUTHY_VALUES:
        return f"`{name.upper()}={text(value).strip()}` turns the package cache off."
    return None


def cache_busting_commands(script: Any) -> list[tuple[str, str]]:
    """(command, reason) for each step of a shell script that discards the package cache.

    Comment lines, trailing comments and commands that only mention a pattern
    (`echo "uv cache prune --ci"`) are not matched.
    """
    found: list[tuple[str, str]] = []
    # Join backslash-newline continuations so `uv sync \` + `  --no-cache` is scanned as one command.
    script_text = re.sub(r"\\[ \t]*\r?\n", " ", text(script))
    for line in script_text.split("\n"):
        for raw in shell_commands(line):
            # Collapse whitespace runs (left by indented continuation lines) so the patterns see single spaces.
            raw = " ".join(raw.split())
            if (match := NO_CACHE_ASSIGNMENT.match(raw)) and (reason := cache_busting_variable(match[1], match[2])):
                found.append((raw, reason))
            segment = ENV_PREFIX.sub("", raw, count=1)
            for pattern, reason in (
                (UV_CACHE_PRUNE_CI, "`uv cache prune --ci` deletes the downloaded wheels from the uv cache."),
                (UV_CACHE_CLEAN, "`uv cache clean` empties the uv cache."),
                (UV_NO_CACHE_FLAG, "`--no-cache` makes uv ignore its cache."),
                (UV_GLOBAL_NO_CACHE_FLAG, "`--no-cache` makes uv ignore its cache."),
                (PIP_NO_CACHE_FLAG, "`--no-cache-dir` makes pip ignore its cache."),
                (PIP_GLOBAL_NO_CACHE_FLAG, "`--no-cache-dir` makes pip ignore its cache."),
            ):
                if pattern.search(segment):
                    found.append((segment, reason))
                    break
    return found


def shell_commands(line: str) -> list[str]:
    """Split one shell line into commands at `&&`, `||`, `;` and `|`, stopping at a `#` comment.

    Operators and `#` inside single or double quotes are text, so `echo 'docs && uv sync --no-cache'`
    stays one `echo` command.
    """
    commands: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == "\\" and quote == '"' and index + 1 < len(line):
                current.append(line[index:index + 2])
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "\\" and index + 1 < len(line):
            current.append(line[index:index + 2])
            index += 2
            continue
        elif char == "#" and (not current or "".join(current)[-1:].isspace()):
            break
        elif line.startswith(("&&", "||"), index):
            commands.append("".join(current))
            current = []
            index += 2
            continue
        elif char in ";|":
            commands.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    commands.append("".join(current))
    return [command for command in commands if command.strip()]


def cache_busting_tool(reason: str) -> str:
    """`pip` or `uv`: which package cache a cache_busting_commands reason discards."""
    return "pip" if "pip" in reason.lower() else "uv"


class LintError(Exception):
    """A workflow could not be read or does not have the expected shape."""


@dataclass(frozen=True)
class Finding:
    code: str
    file: str
    job: str
    step: str
    trace: str
    fix_note: str = ""

    @property
    def message(self) -> str:
        return FINDINGS[self.code][0]

    @property
    def fix(self) -> str:
        return f"{FINDINGS[self.code][1]} {self.fix_note}".strip()

    def record(self, mode: str) -> dict[str, Any]:
        return {
            "code": self.code,
            "level": "error" if mode == "error" else "warning",
            "file": self.file,
            "line": None,
            "message": self.message,
            "fix": self.fix,
            "job": self.job,
            "step": self.step,
            "fingerprint": fingerprint(self.code, self.file, self.job, self.step),
        }


def fingerprint(*parts: str) -> str:
    """A finding identity for comparing runs; callers leave out line numbers and wording."""
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


@dataclass
class InstallObservation:
    index: int
    command: str
    trace: str
    source_text: str
    directory: Path
    unknown: bool = False


@dataclass
class MakeCommand:
    command: str
    trace: str
    source_text: str


@dataclass
class MakeRule:
    prerequisites: list[str] = field(default_factory=list)
    recipes: list[tuple[str, int]] = field(default_factory=list)


@dataclass
class MakeInvocation:
    unknown: bool
    targets: list[str]
    commands: list[MakeCommand] = field(default_factory=list)


def text(value: Any) -> str:
    return "" if value is None else str(value)


def mapping(value: Any) -> dict[Any, Any]:
    return value if isinstance(value, dict) else {}


def read_file(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def scalar_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(scalar_text(item) for item in value.values())
    if isinstance(value, list):
        return "\n".join(scalar_text(item) for item in value)
    return ""


def shell_segments(script: Any) -> list[str]:
    segments = []
    for line in text(script).split("\n"):
        if line.lstrip().startswith("#"):
            continue
        for part in re.split(r"&&|\|\||;", line):
            part = part.strip()
            if part:
                segments.append(ENV_PREFIX.sub("", part, count=1))
    return segments


def direct_install_command(segment: str) -> bool:
    return any(pattern.search(segment) for pattern in INSTALL_COMMANDS)


def normalize(path: Path) -> Path:
    return Path(os.path.abspath(path))


def path_within(root: Path, path: Path) -> bool:
    return path == root or root in path.parents


def effective_working_directory(root: Path, workflow: dict, job: dict, step: dict) -> Path | None:
    candidates = [
        step.get("working-directory"),
        mapping(mapping(job.get("defaults")).get("run")).get("working-directory"),
        mapping(mapping(workflow.get("defaults")).get("run")).get("working-directory"),
    ]
    value = next((text(item).strip() for item in candidates if text(item).strip()), "")
    if not value:
        return root
    if "$" in value or value.startswith("~"):
        return None

    path = normalize(root / value)
    return path if path_within(root, path) else None


def ancestor_directories(root: Path, directory: Path) -> list[Path]:
    directories = []
    current = directory
    while path_within(root, current):
        directories.append(current)
        if current == root:
            break
        current = current.parent
    return directories


def nearest_file(root: Path, directory: Path, filename: str) -> Path | None:
    candidates = (ancestor / filename for ancestor in ancestor_directories(root, directory))
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def source_configuration_text(root: Path, directory: Path) -> str:
    texts = []
    for ancestor in ancestor_directories(root, directory):
        for name in SOURCE_CONFIG_FILES:
            path = ancestor / name
            content = read_file(path) if path.is_file() else None
            if content is not None:
                texts.append(content)
    return "\n".join(texts)


def logical_makefile_lines(content: str) -> list[tuple[str, int]]:
    logical: list[tuple[str, int]] = []
    pending: tuple[str, int] | None = None

    for number, line in enumerate(content.splitlines(), start=1):
        continuation = line.rstrip().endswith("\\")
        fragment = line.rstrip()[:-1] if continuation else line

        if pending:
            pending = (f"{pending[0]} {fragment.strip()}", pending[1])
            if not continuation:
                logical.append(pending)
                pending = None
        elif continuation:
            pending = (fragment, number)
        else:
            logical.append((line, number))

    if pending:
        logical.append(pending)
    return logical


MAKE_CALL = re.compile(r"\$\(call\s+([\w.-]+)\s*[,)]")


def makefile_macros(content: str) -> dict[str, list[tuple[str, int]]]:
    """Bodies of `define NAME ... endef` blocks, which recipes expand with $(call NAME,...)."""
    macros: dict[str, list[tuple[str, int]]] = {}
    name = None
    for number, line in enumerate(content.splitlines(), start=1):
        stripped = line.strip()
        if name is None and stripped.startswith("define "):
            name = stripped.split(None, 1)[1].strip()
            macros[name] = []
        elif name is not None and stripped == "endef":
            name = None
        elif name is not None and stripped:
            macros[name].append((stripped, number))
    return macros


def parse_makefile(content: str) -> dict[str, MakeRule]:
    rules: dict[str, MakeRule] = {}
    current_targets: list[str] = []
    in_define = False

    for line, number in logical_makefile_lines(content):
        stripped = line.strip()
        if in_define:
            in_define = stripped != "endef"
            continue
        if stripped.startswith("define "):
            in_define = True
            continue
        if not stripped or stripped.startswith("#"):
            continue

        if line.startswith("\t"):
            for target in current_targets:
                rules[target].recipes.append((stripped, number))
            continue

        if stripped.startswith("include ") or ":" not in line:
            continue

        target_text, prerequisite_text = line.split(":", 1)
        targets = target_text.split()
        if "=" in target_text or not targets:
            continue

        current_targets = targets
        for target in targets:
            rule = rules.setdefault(target, MakeRule())
            rule.prerequisites.extend(item for item in prerequisite_text.split() if item != "|")

    return rules


def makefile_for(directory: Path, name: str | None = None) -> Path | None:
    names = [name] if name is not None else MAKEFILE_NAMES
    candidates = (normalize(directory / item) for item in names)
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def resolve_make_target(
    path: Path, target: str, depth: int = 0, visited: tuple[str, ...] = ()
) -> tuple[list[MakeCommand], bool]:
    """Return the recipe commands a target runs, and whether it could not be resolved."""
    content = read_file(path)
    if content is None or depth > MAX_MAKE_DEPTH or target in visited:
        return [], True

    rule = parse_makefile(content).get(target)
    if rule is None:
        return [], True

    commands = []
    for prerequisite in rule.prerequisites:
        if "$" in prerequisite or "%" in prerequisite:
            continue
        commands.extend(resolve_make_target(path, prerequisite, depth + 1, (*visited, target))[0])
    macros = makefile_macros(content)
    for command, number in rule.recipes:
        commands.append(MakeCommand(command.lstrip("@").strip(), f"{path}:{number}", content))
        call = MAKE_CALL.search(command)
        for body, body_number in macros.get(call.group(1), []) if call else []:
            commands.append(MakeCommand(body.lstrip("@").strip(), f"{path}:{body_number}", content))
    return commands, False


def parse_make_invocation(segment: str, directory: Path) -> MakeInvocation:
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return MakeInvocation(unknown=True, targets=[])

    make_directory = directory
    makefile_name = None
    targets: list[str] = []
    arguments = iter(tokens[1:])
    for token in arguments:
        if token in ("-C", "--directory"):
            value = next(arguments, "")
            if not value or "$" in value:
                return MakeInvocation(unknown=True, targets=targets)
            make_directory = directory / value
        elif token.startswith("-C") and len(token) > 2:
            make_directory = directory / token[2:]
        elif token in ("-f", "--file"):
            makefile_name = next(arguments, "")
        elif token.startswith("-f") and len(token) > 2:
            makefile_name = token[2:]
        elif not token.startswith("-"):
            targets.append(token)

    targets = targets or ["all"]
    make_directory = normalize(make_directory)
    makefile = makefile_for(make_directory, makefile_name) if path_within(directory, make_directory) else None
    if makefile is None:
        return MakeInvocation(unknown=True, targets=targets)

    invocation = MakeInvocation(unknown=False, targets=targets)
    for target in targets:
        commands, unknown = resolve_make_target(makefile, target)
        invocation.commands.extend(commands)
        invocation.unknown = invocation.unknown or (unknown and not commands)
    return invocation


def install_like_target(target: str) -> bool:
    return INSTALL_LIKE_TARGET.search(target) is not None


def toml_section(content: str, name: str) -> str:
    active = False
    lines = []
    for line in content.splitlines(keepends=True):
        match = re.search(r"^\s*\[([^\]]+)\]\s*$", line, re.ASCII)
        if match:
            active = match.group(1) == name
            continue
        if active:
            lines.append(line)
    return "".join(lines)


def has_quoted_line(content: str) -> bool:
    return any(re.match(r"\s*[\"']", line, re.ASCII) for line in content.splitlines())


def nonempty_toml_array(content: str, key: str) -> bool:
    match = re.search(rf"^\s*{re.escape(key)}\s*=\s*\[(.*?)\]", content, re.ASCII | re.MULTILINE | re.DOTALL)
    return bool(match) and has_quoted_line(match.group(1))


def nonempty_toml_array_value(content: str) -> bool:
    pattern = r"^\s*[^#\s][^=\n]+\s*=\s*\[(.*?)\]"
    return any(
        has_quoted_line(match.group(1))
        for match in re.finditer(pattern, content, re.ASCII | re.MULTILINE | re.DOTALL)
    )


def poetry_dependencies(content: str) -> bool:
    for line in toml_section(content, "tool.poetry.dependencies").splitlines():
        match = re.match(r"\s*([A-Za-z0-9_.-]+)\s*=", line, re.ASCII)
        if match and match.group(1).lower() != "python":
            return True
    return False


def project_has_external_dependencies(root: Path, directory: Path, command: str) -> bool:
    pyproject = nearest_file(root, directory, "pyproject.toml")
    content = read_file(pyproject) if pyproject else None
    if content is None:
        return False

    if nonempty_toml_array(toml_section(content, "project"), "dependencies"):
        return True
    if UV_EXTRAS.search(command) and nonempty_toml_array_value(toml_section(content, "project.optional-dependencies")):
        return True
    if poetry_dependencies(content):
        return True

    lockfile = nearest_file(root, directory, "uv.lock")
    lock_content = read_file(lockfile) if lockfile else None
    if lock_content is None:
        return False

    packages = re.findall(r"^\[\[package\]\]\s*\nname\s*=\s*[\"']([^\"']+)[\"']", lock_content, re.ASCII | re.MULTILINE)
    return len(packages) > 1


def uv_run_install(command: str, root: Path, directory: Path) -> bool:
    if not UV_RUN.search(command) or UV_RUN_PLAYWRIGHT.search(command):
        return False
    if UV_EPHEMERAL.search(command):
        return True
    if UV_NO_SYNC.search(command) or UV_NO_PROJECT.search(command):
        return False
    return project_has_external_dependencies(root, directory, command)


def poetry_sources(content: str) -> list[dict[str, Any]]:
    if tomllib is None:
        return scanned_poetry_sources(content)
    try:
        data = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        return []
    sources = mapping(mapping(data.get("tool")).get("poetry")).get("source")
    return [source for source in sources if isinstance(source, dict)] if isinstance(sources, list) else []


def scanned_poetry_sources(content: str) -> list[dict[str, Any]]:
    """Read [[tool.poetry.source]] tables without tomllib, for Python 3.10."""
    sources: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            current = {} if stripped.replace(" ", "") == "[[tool.poetry.source]]" else None
            if current is not None:
                sources.append(current)
            continue
        match = re.match(r"([A-Za-z0-9_-]+)\s*=\s*(\"[^\"]*\"|'[^']*'|true|false)", stripped)
        if current is not None and match:
            key, raw = match.groups()
            current[key] = raw == "true" if raw in ("true", "false") else raw[1:-1]
    return sources


def cloudsmith_python_index(url: str) -> bool:
    # Parse the URL rather than search it: "https://evil.example/cloudsmith.io/"
    # must not count as Cloudsmith.
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and (host == "cloudsmith.io" or host.endswith(".cloudsmith.io"))
        and "/georgian/" in parts.path
    )


def poetry_uses_cloudsmith(root: Path, directory: Path) -> bool:
    pyproject = nearest_file(root, directory, "pyproject.toml")
    content = read_file(pyproject) if pyproject else None
    if content is None:
        return False
    return any(
        cloudsmith_python_index(text(source.get("url")))
        and (source.get("priority") == "primary" or source.get("default") is True)
        for source in poetry_sources(content)
    )


def install_observations(root: Path, workflow: dict, job: dict, step: Any, index: int) -> list[InstallObservation]:
    if not isinstance(step, dict):
        return []

    directory = effective_working_directory(root, workflow, job, step)
    lookup_directory = directory or root
    source_text = source_configuration_text(root, lookup_directory)
    observations = []

    def observe(command: str, trace: str, sources: str, unknown: bool = False) -> None:
        observations.append(InstallObservation(index, command, trace, sources, lookup_directory, unknown))

    for segment in shell_segments(step.get("run")):
        if direct_install_command(segment):
            observe(segment, f"Workflow command `{segment}`.", f"{segment}\n{source_text}")
            continue

        if MAKE_COMMAND.search(segment):
            if directory:
                invocation = parse_make_invocation(segment, directory)
            else:
                invocation = MakeInvocation(unknown=True, targets=[])
            if invocation.unknown:
                if any(install_like_target(target) for target in invocation.targets):
                    observe(segment, f"Could not statically resolve `{segment}`.", f"{segment}\n{source_text}", True)
                continue

            for resolved in invocation.commands:
                for command in shell_segments(resolved.command):
                    if direct_install_command(command) or uv_run_install(command, root, lookup_directory):
                        observe(
                            command,
                            f"`{segment}` -> {resolved.trace} -> `{command}`.",
                            f"{segment}\n{resolved.source_text}\n{source_text}",
                        )
            continue

        if uv_run_install(segment, root, lookup_directory):
            if UV_EPHEMERAL.search(segment):
                trace = f"Workflow command `{segment}` requests an ephemeral uv package."
            else:
                trace = f"Workflow command `{segment}` resolved through project metadata."
            observe(segment, trace, f"{segment}\n{source_text}")

    return observations


GCLOUD_PREFIX = r"\Agcloud(?:\s+--[\w-]+(?:=\S+)?)*\s+(?:(?:alpha|beta)\s+)?"
FUNCTIONS_DEPLOY = re.compile(GCLOUD_PREFIX + r"functions\s+deploy(?:\s|\Z)", re.ASCII)
RUN_DEPLOY = re.compile(GCLOUD_PREFIX + r"run\s+deploy(?:\s|\Z)", re.ASCII)
DEPLOY_ACTIONS = {
    "google-github-actions/deploy-cloud-functions": "source_dir",
    "google-github-actions/deploy-cloudrun": "source",
}
PYTHON_PROJECT_FILES = ["requirements.txt", "pyproject.toml", "Pipfile"]
BUILD_INDEX_VARIABLES = re.compile(r"\b(?:PIP_INDEX_URL|UV_INDEX_URL|UV_DEFAULT_INDEX)\b", re.ASCII)
VENDOR_VARIABLE = "GOOGLE_VENDOR_PIP_DEPENDENCIES"


@dataclass
class DeployObservation:
    index: int
    trace: str
    configured: bool


def joined_script_lines(script: Any) -> list[str]:
    """Shell lines with backslash continuations joined, so a multi-line gcloud command is one command."""
    lines = []
    for line in re.sub(r"\\[ \t]*\n", " ", text(script)).split("\n"):
        if line.strip() and not line.lstrip().startswith("#"):
            lines.append(line.strip())
    return lines


def flag_value(command: str, flag: str) -> str | None:
    match = re.search(rf"(?:\s|\A){re.escape(flag)}(?:=|\s+)(\"[^\"]*\"|'[^']*'|\S+)", command)
    return match.group(1).strip("\"'") if match else None


def requirements_use_cloudsmith(directory: Path) -> bool:
    content = read_file(directory / "requirements.txt") or ""
    for line in content.splitlines():
        match = re.match(r"\s*(?:--index-url|-i)(?:=|\s+)(\S+)", line)
        if match and cloudsmith_python_index(match.group(1)):
            return True
    return False


def deploy_is_python_source(directory: Path, runtime: str | None) -> bool:
    """True when the deployed source would have its Python requirements resolved on Google's builders."""
    if runtime:
        return runtime.lower().startswith("python")
    if not directory.is_dir():
        return True  # Not in the checkout: assume the worst, as a warning.
    if (directory / "Dockerfile").is_file():
        return False  # An image build. The Dockerfile scan covers it.
    return any((directory / name).is_file() for name in PYTHON_PROJECT_FILES)


def deploy_configured(directory: Path, build_env: str, context_text: str) -> bool:
    if VENDOR_VARIABLE in build_env:
        return True
    if BUILD_INDEX_VARIABLES.search(build_env) and cloudsmith_configuration(f"{build_env}\n{context_text}"):
        return True
    return requirements_use_cloudsmith(directory)


def gcloud_deploy_observation(
    command: str, directory: Path, trace: str, index: int, context_text: str, root: Path
) -> DeployObservation | None:
    if RUN_DEPLOY.search(command):
        if flag_value(command, "--source") is None or flag_value(command, "--image"):
            return None
    elif not FUNCTIONS_DEPLOY.search(command):
        return None

    source = normalize(directory / (flag_value(command, "--source") or "."))
    if not path_within(root, source):
        source = directory
    if not deploy_is_python_source(source, flag_value(command, "--runtime")):
        return None

    build_env = " ".join(
        value
        for flag in ("--set-build-env-vars", "--update-build-env-vars")
        if (value := flag_value(command, flag))
    )
    env_file = flag_value(command, "--build-env-vars-file")
    if env_file and "$" not in env_file:
        build_env += "\n" + (read_file(normalize(directory / env_file)) or "")
    return DeployObservation(index, trace, deploy_configured(source, build_env, context_text))


def deploy_observations(root: Path, workflow: dict, job: dict, step: Any, index: int) -> list[DeployObservation]:
    if not isinstance(step, dict):
        return []
    directory = effective_working_directory(root, workflow, job, step) or root
    context_text = "\n".join([scalar_text(job.get("env")), scalar_text(step.get("env")), scalar_text(workflow.get("env"))])
    observations: list[DeployObservation] = []

    uses = text(step.get("uses")).split("@")[0]
    if uses in DEPLOY_ACTIONS:
        inputs = mapping(step.get("with"))
        source_input = text(inputs.get(DEPLOY_ACTIONS[uses])).strip()
        if uses.endswith("deploy-cloudrun") and (not source_input or text(inputs.get("image")).strip()):
            return []
        source = normalize(root / (source_input or "."))
        runtime = text(inputs.get("runtime")).strip() or None
        if not path_within(root, source):
            source = root
        if deploy_is_python_source(source, runtime):
            build_env = scalar_text(inputs.get("build_environment_variables"))
            trace = f"Action `{uses}` deploys source from `{source_input or '.'}`."
            observations.append(
                DeployObservation(index, trace, deploy_configured(source, build_env, context_text))
            )

    for line in joined_script_lines(step.get("run")):
        for segment in shell_segments(line):
            if MAKE_COMMAND.search(segment):
                invocation = parse_make_invocation(segment, directory)
                for resolved in invocation.commands:
                    for command in joined_script_lines(resolved.command):
                        for part in shell_segments(command):
                            found = gcloud_deploy_observation(
                                part, directory, f"`{segment}` -> {resolved.trace} -> `{part}`.", index,
                                f"{context_text}\n{resolved.source_text}", root,
                            )
                            if found:
                                observations.append(found)
                continue
            found = gcloud_deploy_observation(
                segment, directory, f"Workflow command `{segment}`.", index, context_text, root
            )
            if found:
                observations.append(found)
    return observations


def action_matches(step: Any, patterns: list[re.Pattern[str]]) -> bool:
    uses = text(step.get("uses")) if isinstance(step, dict) else ""
    return any(pattern.search(uses) for pattern in patterns)


def cloudsmith_configuration(value: Any) -> bool:
    content = scalar_text(value).lower()
    return any(host in content for host in CLOUDSMITH_HOSTS)


def public_registry(value: Any) -> bool:
    content = scalar_text(value).lower()
    return any(host in content for host in PUBLIC_REGISTRIES)


def permission_value(workflow: dict, job: dict, name: str) -> str:
    """Return a job's permission, falling back to the workflow only when the job sets none."""
    for permissions in (job.get("permissions"), workflow.get("permissions")):
        if isinstance(permissions, dict):
            return text(permissions.get(name))
        if permissions == "write-all":
            return "write"
        if permissions == "read-all":
            return "read"
        if permissions is not None:
            return ""
    return ""


def step_label(step: Any, index: int) -> str:
    name = text(step.get("name")).strip() if isinstance(step, dict) else ""
    return name or f"step {index + 1}"


def env_flag(job: dict, name: str) -> bool:
    value = mapping(job.get("env")).get(name)
    if value is None or value is False:
        return False
    return text(value).strip().lower() not in FALSE_VALUES


def uses_cloudsmith(job: dict, steps: list) -> bool:
    """Whether the job visibly pulls from Cloudsmith; the cache rules only apply to such jobs."""
    return (
        any(action_matches(step, CLOUDSMITH_SETUP_ACTIONS + CLOUDSMITH_AUTH_ACTIONS) for step in steps)
        or cloudsmith_configuration(job.get("env"))
        or any(cloudsmith_configuration(step) for step in steps)
    )


def input_value(step: dict, name: str) -> str | None:
    inputs = mapping(step.get("with"))
    if name not in inputs:
        return None
    return text(inputs[name]).strip().lower()


def is_expression(value: str) -> bool:
    return value.startswith("${{")


def action_major_version(uses: str) -> int | None:
    match = ACTION_VERSION.search(uses)
    return int(match.group(1)) if match else None


def is_working_actions_cache(step: Any, ecosystem: str | None = None) -> bool:
    if not action_matches(step, [ACTIONS_CACHE]):
        return False
    major = action_major_version(text(step.get("uses")))
    if major is not None and major < ACTIONS_CACHE_MIN_MAJOR:
        return False
    path = text(mapping(step.get("with")).get("path"))
    if ecosystem is not None:
        return bool(CACHE_PATH_PATTERNS[ecosystem].search(path))
    return any(pattern.search(path) for pattern in CACHE_PATH_PATTERNS.values())


def is_package_cache_step(step: Any) -> bool:
    """A setup-cloudsmith step with `package-cache: true`, which restores a prefix-matched cache and saves it at job end."""
    if not action_matches(step, CLOUDSMITH_SETUP_ACTIONS):
        return False
    value = input_value(step, "package-cache")
    return value is not None and (value == "true" or is_expression(value))


def has_package_cache(steps: list) -> bool:
    return any(is_package_cache_step(step) for step in steps if isinstance(step, dict))


def has_working_actions_cache(steps: list, before_index: int, ecosystem: str) -> bool:
    return any(is_working_actions_cache(step, ecosystem) for step in steps[:before_index])


def setup_uv_findings(step: dict) -> list[tuple[str, str, str]]:
    """Return (code, trace, fix_note) for one setup-uv step."""
    uses = text(step.get("uses"))
    major = action_major_version(uses)
    old = major is not None and major < SETUP_UV_MIN_MAJOR
    note = SETUP_UV_UPGRADE if old else ""
    enable = input_value(step, "enable-cache")
    prune = input_value(step, "prune-cache")
    has_invalid_cache = "cache" in mapping(step.get("with"))

    if enable is None or not (enable == "true" or is_expression(enable)):
        if has_invalid_cache:
            trace = f"`{uses}` sets `cache:`, which is not a setup-uv input, and does not set `enable-cache: true`."
        elif enable is None:
            trace = f"`{uses}` does not set `enable-cache`, which defaults to auto."
        else:
            trace = f"`{uses}` sets `enable-cache: {enable}`."
        return [("CS007", trace, note)]

    if prune is None or not (prune == "false" or is_expression(prune)):
        shown = "does not set `prune-cache`, which defaults to true" if prune is None else f"sets `prune-cache: {prune}`"
        return [("CS008", f"`{uses}` enables the cache but {shown}.", note)]

    if old:
        return [(
            "CS007",
            f"`{uses}` uses the retired GitHub Actions Cache v1 API, so its cache silently fails to restore and save.",
            note,
        )]
    return []


def workflow_events(workflow: dict) -> set[str]:
    # PyYAML 1.1 parses bare `on:` as boolean True.
    triggers = workflow.get("on")
    if triggers is None:
        triggers = workflow.get(True)
    if isinstance(triggers, str):
        return {triggers.strip()}
    if isinstance(triggers, list):
        return {text(item).strip() for item in triggers if text(item).strip()}
    if isinstance(triggers, dict):
        return {text(key).strip() for key in triggers}
    return set()


def job_first_working_cache_step(steps: list) -> tuple[int, str] | None:
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        if action_matches(step, [SETUP_UV]) and not setup_uv_findings(step):
            return index, step_label(step, index)
        if action_matches(step, [SETUP_NODE, SETUP_PYTHON]):
            cache = input_value(step, "cache")
            if cache not in (None, "") and cache != "false":
                return index, step_label(step, index)
        if is_working_actions_cache(step) or is_package_cache_step(step):
            return index, step_label(step, index)
    return None


def package_cache_suffixes(steps: list) -> list[tuple[int, str, str]]:
    """Return (step_index, step_label, suffix) for each setup-cloudsmith `package-cache: true` step."""
    results: list[tuple[int, str, str]] = []
    for index, step in enumerate(steps):
        if isinstance(step, dict) and is_package_cache_step(step):
            suffix = (input_value(step, "cache-key-suffix") or "").strip()
            results.append((index, step_label(step, index), suffix))
    return results


def workflow_warmed_package_cache_suffixes(workflow: dict) -> set[str]:
    """Package-cache suffixes warmed by this workflow on `push` or `schedule`. '*' marks a dynamic expression."""
    if not (workflow_events(workflow) & {"push", "schedule"}):
        return set()
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return set()
    warmed: set[str] = set()
    for job in jobs.values():
        if not isinstance(job, dict) or "uses" in job or env_flag(job, EXEMPT_VARIABLE):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list) or not uses_cloudsmith(job, steps):
            continue
        for _index, _label, suffix in package_cache_suffixes(steps):
            warmed.add("*" if is_expression(suffix) else suffix)
    return warmed


def workflow_warms_default_branch_cache(workflow: dict) -> bool:
    if not (workflow_events(workflow) & {"push", "schedule"}):
        return False
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return False
    for job in jobs.values():
        if not isinstance(job, dict) or "uses" in job or env_flag(job, EXEMPT_VARIABLE):
            continue
        steps = job.get("steps")
        if isinstance(steps, list) and uses_cloudsmith(job, steps) and job_first_working_cache_step(steps) is not None:
            return True
    return False


def cache_busting_findings(workflow: dict, relative_file: str, job_name: str, job: dict, steps: list) -> list[Finding]:
    """CS011: `run:` commands and `env:` settings that turn the package cache off, one finding per step."""
    findings: list[Finding] = []
    # A job-level value overrides the workflow-level one, as in GitHub Actions, so `UV_NO_CACHE: 1` on the
    # workflow with `UV_NO_CACHE: 0` on the job leaves the cache on.
    effective: dict[str, tuple[str, Any]] = {}
    for scope, env in (("workflow", workflow.get("env")), ("job", job.get("env"))):
        for name, value in mapping(env).items():
            effective[text(name)] = (scope, value)
    reasons = [
        f"The {scope} `env` sets {reason}"
        for name, (scope, value) in effective.items()
        if (reason := cache_busting_variable(name, value))
    ]
    if reasons:
        findings.append(Finding("CS011", relative_file, job_name, "job env", " ".join(reasons)))

    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        reasons = [
            f"`{command}`: {reason}" for command, reason in cache_busting_commands(step.get("run"))
        ] + [
            f"This step's `env` sets {reason}"
            for name, value in mapping(step.get("env")).items()
            if (reason := cache_busting_variable(text(name), value))
        ]
        if reasons:
            findings.append(Finding("CS011", relative_file, job_name, step_label(step, index), " ".join(reasons)))
    return findings


EXACT_MATCH_NODE_CACHES = {"npm", "pnpm", "yarn"}


def uv_after_package_cache_findings(relative_file: str, job_name: str, steps: list) -> list[Finding]:
    """CS013: setup-uv after a Python package-cache step can reset UV_CACHE_DIR to an uncached directory."""
    first_cache = next(
        (
            index for index, step in enumerate(steps)
            if isinstance(step, dict) and is_package_cache_step(step)
            # Python is cached when the step names python-repository, or names neither repository.
            and (input_value(step, "python-repository") or not input_value(step, "npm-repository"))
        ),
        None,
    )
    if first_cache is None:
        return []
    return [
        Finding(
            "CS013", relative_file, job_name, step_label(step, index),
            f"`{text(step.get('uses'))}` runs after `{step_label(steps[first_cache], first_cache)}`, which sets "
            "`package-cache: true`.",
        )
        for index, step in enumerate(steps)
        if index > first_cache and isinstance(step, dict) and action_matches(step, [SETUP_UV])
    ]


def exact_match_cache_findings(relative_file: str, job_name: str, steps: list) -> list[Finding]:
    """CS012: setup-node `cache:` and setup-uv `enable-cache: true` restore only on an exact lockfile match
    (or duplicate the cache when `setup-cloudsmith` already sets `package-cache: true`)."""
    setups = [step for step in steps if isinstance(step, dict) and action_matches(step, CLOUDSMITH_SETUP_ACTIONS)]
    if not setups:
        return []
    package_cache = has_package_cache(steps)
    # Only a cache whose ecosystem this job sends through Cloudsmith is billed: uv in a job whose
    # setup-cloudsmith sets only npm-repository downloads from PyPI, and the reverse for npm.
    # A setup step that names neither repository (not a working configuration) counts as both.
    through_cloudsmith: set[str] = set()
    for setup in setups:
        named = {ecosystem for ecosystem in ("npm", "python") if input_value(setup, f"{ecosystem}-repository")}
        through_cloudsmith |= named or {"npm", "python"}
    findings: list[Finding] = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        uses = text(step.get("uses"))
        if (
            "npm" in through_cloudsmith
            and action_matches(step, [SETUP_NODE])
            and input_value(step, "cache") in EXACT_MATCH_NODE_CACHES
        ):
            if package_cache:
                trace = (
                    f"`{uses}` sets `cache: {input_value(step, 'cache')}` alongside `setup-cloudsmith` "
                    "`package-cache: true`, which caches the same packages twice."
                )
            else:
                trace = (
                    f"`{uses}` sets `cache: {input_value(step, 'cache')}`, which restores only when the lockfile "
                    "hash matches exactly, and `setup-cloudsmith` does not set `package-cache: true`."
                )
        elif (
            "python" in through_cloudsmith
            and action_matches(step, [SETUP_UV])
            and input_value(step, "enable-cache") == "true"
        ):
            if package_cache:
                trace = (
                    f"`{uses}` sets `enable-cache: true` alongside `setup-cloudsmith` `package-cache: true`, "
                    "which caches the same wheels twice."
                )
            else:
                trace = (
                    f"`{uses}` sets `enable-cache: true`, which restores only when the lockfile hash matches "
                    "exactly, and `setup-cloudsmith` does not set `package-cache: true`."
                )
        else:
            continue
        findings.append(Finding("CS012", relative_file, job_name, step_label(step, index), trace))
    return findings


def lint_cache_rules(
    workflow: dict,
    relative_file: str,
    job_name: str,
    job: dict,
    steps: list,
    observations: list[InstallObservation],
    has_default_branch_cache_warmer: bool = False,
    warmed_package_cache_suffixes: set[str] | None = None,
) -> list[Finding]:
    if not uses_cloudsmith(job, steps):
        return []

    findings: list[Finding] = []
    has_setup_uv = any(action_matches(step, [SETUP_UV]) for step in steps)
    has_setup_python = any(action_matches(step, [SETUP_PYTHON]) for step in steps)
    # setup-cloudsmith's package-cache is the package cache: setup-node, setup-python and setup-uv need none of their own.
    package_cache = has_package_cache(steps)

    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        label = step_label(step, index)
        if action_matches(step, [SETUP_UV]):
            enable = input_value(step, "enable-cache")
            if package_cache and not (enable is not None and is_expression(enable)):
                # When enable == "true", exact_match_cache_findings reports CS012 (double-caching).
                continue
            for code, trace, note in setup_uv_findings(step):
                findings.append(Finding(code, relative_file, job_name, label, trace, note))
            continue

        if action_matches(step, [ACTIONS_CACHE]):
            uses = text(step.get("uses"))
            major = action_major_version(uses)
            path = text(mapping(step.get("with")).get("path"))
            if (
                major is not None
                and major < ACTIONS_CACHE_MIN_MAJOR
                and any(pattern.search(path) for pattern in CACHE_PATH_PATTERNS.values())
            ):
                trace = f"`{uses}` caches `{path}` using the retired GitHub Actions Cache v1 API."
                findings.append(Finding("CS009", relative_file, job_name, label, trace, ACTIONS_CACHE_UPGRADE))
            continue

        for pattern, installs, ecosystem in (
            (SETUP_NODE, NODE_INSTALL, "node"),
            (SETUP_BUN, NODE_INSTALL, "node"),
            (SETUP_PYTHON, PYTHON_INSTALL, "python"),
        ):
            if not action_matches(step, [pattern]):
                continue
            cache = input_value(step, "cache")
            if package_cache or (cache not in (None, "") and cache != "false"):
                continue
            later = [
                observation
                for observation in observations
                if observation.index > index and not observation.unknown and installs.search(observation.command)
            ]
            if later and not has_working_actions_cache(steps, later[0].index, ecosystem):
                trace = f"`{text(step.get('uses'))}` has no `cache:` input and `{later[0].command}` installs after it."
                findings.append(Finding("CS009", relative_file, job_name, label, trace))

    if has_setup_python and not has_setup_uv and not package_cache:
        uv_installs = [
            observation
            for observation in observations
            if not observation.unknown and UV_INSTALL.search(observation.command)
        ]
        if uv_installs and not has_working_actions_cache(steps, uv_installs[0].index, "uv"):
            first = uv_installs[0]
            label = step_label(steps[first.index], first.index)
            trace = (
                f"`{first.command}` installs via uv without `astral-sh/setup-uv` "
                "or an `actions/cache@v4+` step for `~/.cache/uv`."
            )
            findings.append(Finding("CS007", relative_file, job_name, label, trace))

    findings.extend(exact_match_cache_findings(relative_file, job_name, steps))
    findings.extend(uv_after_package_cache_findings(relative_file, job_name, steps))
    findings.extend(cache_busting_findings(workflow, relative_file, job_name, job, steps))

    events = workflow_events(workflow)
    is_pr_only = bool(events & {"pull_request", "pull_request_target"}) and not (events & {"push", "schedule"})
    if is_pr_only:
        pc_steps = package_cache_suffixes(steps)
        if pc_steps and warmed_package_cache_suffixes is not None:
            for _step_index, step_name, suffix in pc_steps:
                if is_expression(suffix):
                    if not warmed_package_cache_suffixes:
                        trace = (
                            "This workflow triggers only on pull requests (`on: pull_request`), and no workflow in "
                            "the repository warms a `setup-cloudsmith` `package-cache` on `push` or `schedule`."
                        )
                        findings.append(Finding("CS010", relative_file, job_name, step_name, trace))
                    continue
                if "*" not in warmed_package_cache_suffixes and suffix not in warmed_package_cache_suffixes:
                    shown = f"`cache-key-suffix: {suffix}`" if suffix else "the default cache key suffix"
                    trace = (
                        f"This workflow triggers only on pull requests (`on: pull_request`) and uses {shown}, "
                        "but no workflow in the repository warms that `package-cache` suffix on `push` or `schedule`."
                    )
                    findings.append(Finding("CS010", relative_file, job_name, step_name, trace))
        elif not has_default_branch_cache_warmer:
            cached = job_first_working_cache_step(steps)
            if cached is not None:
                _cache_index, cache_label = cached
                trace = (
                    "This workflow triggers only on pull requests (`on: pull_request`), and no workflow in the "
                    "repository warms a Cloudsmith package cache on `push` or `schedule`."
                )
                findings.append(Finding("CS010", relative_file, job_name, cache_label, trace))

    return findings


def lint_job(
    root: Path,
    workflow: dict,
    relative_file: str,
    job_name: str,
    job: dict,
    has_default_branch_cache_warmer: bool = False,
    warmed_package_cache_suffixes: set[str] | None = None,
) -> list[Finding]:
    steps = job.get("steps")
    if "uses" in job or not isinstance(steps, list) or env_flag(job, EXEMPT_VARIABLE):
        return []

    observations = [
        observation
        for index, step in enumerate(steps)
        for observation in install_observations(root, workflow, job, step, index)
    ]

    findings: list[Finding] = []
    reported: set[tuple[str, int]] = set()

    def report(code: str, observation: InstallObservation) -> None:
        if (code, observation.index) in reported:
            return
        reported.add((code, observation.index))
        step = step_label(steps[observation.index], observation.index)
        findings.append(Finding(code, relative_file, job_name, step, observation.trace))

    oidc_missing = permission_value(workflow, job, "id-token") != "write"
    allow_public = env_flag(job, ALLOW_PUBLIC_VARIABLE)

    for observation in observations:
        if observation.unknown:
            report("CS004", observation)
            continue

        prior_steps = steps[:observation.index]
        shared_setup = any(action_matches(step, CLOUDSMITH_SETUP_ACTIONS) for step in prior_steps)
        oidc_auth = shared_setup or any(action_matches(step, CLOUDSMITH_AUTH_ACTIONS) for step in prior_steps)
        registry_configuration = (
            cloudsmith_configuration(job.get("env"))
            or any(cloudsmith_configuration(step) for step in prior_steps)
            or cloudsmith_configuration(observation.source_text)
        )
        if not (shared_setup or (oidc_auth and registry_configuration)):
            report("CS001", observation)

        # Permissions belong to the job, so report them once, on its first resolved install.
        if oidc_missing and not any(code == "CS002" for code, _index in reported):
            report("CS002", observation)

        public_before_install = (
            public_registry(job.get("env"))
            or any(public_registry(step) for step in steps[:observation.index + 1])
            or public_registry(observation.source_text)
        )
        if public_before_install and not allow_public:
            report("CS003", observation)

        if POETRY_COMMAND.search(observation.command) and not poetry_uses_cloudsmith(root, observation.directory):
            report("CS005", observation)

    for index, step in enumerate(steps):
        for deploy in deploy_observations(root, workflow, job, step, index):
            if not deploy.configured:
                report("CS006", InstallObservation(index, "", deploy.trace, "", root))

    findings.extend(
        lint_cache_rules(
            workflow,
            relative_file,
            job_name,
            job,
            steps,
            observations,
            has_default_branch_cache_warmer,
            warmed_package_cache_suffixes,
        )
    )
    return findings


def parse_workflow(path: Path) -> dict:
    try:
        content = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        raise LintError(f"Cannot read {path}: {error}") from error
    except yaml.YAMLError as error:
        raise LintError(f"Cannot parse {path}: {error}") from error
    if not isinstance(content, dict):
        raise LintError(f"Cannot lint {path}: the workflow is not a YAML mapping.")
    return content


def workflow_files(root: Path) -> list[Path]:
    base = root / ".github" / "workflows"
    files = [
        Path(directory, name)
        for directory, _subdirectories, names in os.walk(base)
        for name in names
        if Path(name).suffix in (".yml", ".yaml") and Path(directory, name).is_file()
    ]
    return sorted(files, key=lambda path: path.parts)


def lint_workflow_mapping(
    root: Path,
    relative_file: str,
    workflow: dict,
    has_default_branch_cache_warmer: bool = False,
    warmed_package_cache_suffixes: set[str] | None = None,
) -> list[Finding]:
    jobs = workflow.get("jobs")
    if jobs is None:
        return []
    if not isinstance(jobs, dict):
        raise LintError(f"Cannot lint {root / relative_file}: jobs is not a mapping.")

    findings = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            raise LintError(f"Cannot lint {root / relative_file}: job {job_name} is not a mapping.")
        findings.extend(
            lint_job(
                root,
                workflow,
                relative_file,
                text(job_name),
                job,
                has_default_branch_cache_warmer,
                warmed_package_cache_suffixes,
            )
        )
    return findings


def lint_workflow(
    root: Path,
    path: Path,
    has_default_branch_cache_warmer: bool = False,
    warmed_package_cache_suffixes: set[str] | None = None,
) -> list[Finding]:
    workflow = parse_workflow(path)
    relative_file = str(path.relative_to(root))
    return lint_workflow_mapping(
        root, relative_file, workflow, has_default_branch_cache_warmer, warmed_package_cache_suffixes
    )


def lint_repository(root: Path) -> tuple[list[Finding], list[tuple[str, str]]]:
    # One unreadable workflow is reported and skipped. It must not fail a
    # required check that is still in warning mode.
    parsed: list[tuple[str, dict]] = []
    findings, skipped = [], []
    for path in workflow_files(root):
        relative_file = str(path.relative_to(root))
        try:
            parsed.append((relative_file, parse_workflow(path)))
        except LintError as error:
            skipped.append((relative_file, str(error)))

    has_default_branch_cache_warmer = any(workflow_warms_default_branch_cache(workflow) for _rel, workflow in parsed)
    warmed_package_cache_suffixes: set[str] = set()
    for _rel, workflow in parsed:
        warmed_package_cache_suffixes |= workflow_warmed_package_cache_suffixes(workflow)
    for relative_file, workflow in parsed:
        try:
            findings.extend(
                lint_workflow_mapping(
                    root, relative_file, workflow, has_default_branch_cache_warmer, warmed_package_cache_suffixes
                )
            )
        except LintError as error:
            skipped.append((relative_file, str(error)))
    return findings, skipped


def escape_command(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def emit(finding: Finding, mode: str) -> None:
    level = "error" if mode == "error" else "warning"
    title = f"Cloudsmith CI lint {finding.code}"
    detail = "\n".join([
        finding.message,
        f"Job: {finding.job}.",
        f"Step: {finding.step}.",
        f"Resolution: {finding.trace}",
        f"Fix: {finding.fix}",
    ])
    print(f"::{level} file={escape_command(finding.file)},title={escape_command(title)}::{escape_command(detail)}")
    print(f"{finding.file}: {finding.code}: {finding.message}")
    print(f"  Job: {finding.job}")
    print(f"  Step: {finding.step}")
    print(f"  Resolution: {finding.trace}")
    print(f"  Fix: {finding.fix}")


def repo_root_argument(value: str) -> tuple[str, Path]:
    name, _separator, path = value.partition("=")
    if not name or not path:
        raise argparse.ArgumentTypeError(f"expected NAME=PATH, got {value!r}")
    directory = normalize(Path(path).expanduser())
    if not directory.is_dir():
        raise argparse.ArgumentTypeError(f"{value} (not a directory)")
    return name, directory


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Repository root.")
    parser.add_argument(
        "--mode", choices=["warn", "error"], default="warn", help="Output mode for GitHub workflow findings."
    )
    parser.add_argument(
        "--error-codes",
        default="",
        help="Comma-separated finding codes (for example CS007,CS011,CS108,CS204) to report as errors and fail the "
        "run even when --mode/--render-mode/--docker-mode is warn.",
    )
    parser.add_argument(
        "--render",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Scan Render services in env/iac-managed-workspaces/render (default: on).",
    )
    parser.add_argument(
        "--render-mode",
        choices=["warn", "error"],
        default="warn",
        help="Level for Render findings (default: warn). --mode does not change it.",
    )
    parser.add_argument(
        "--render-repo-root",
        type=repo_root_argument,
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="Local checkout of a Render repo_url (NAME is owner/repo or repo), used to resolve Make targets. "
        "Repeatable.",
    )
    parser.add_argument(
        "--dockerfiles",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Scan Dockerfiles for installs without Cloudsmith (default: on).",
    )
    parser.add_argument(
        "--docker-mode",
        choices=["warn", "error"],
        default="warn",
        help="Level for Dockerfile findings (default: warn). --mode does not change it.",
    )
    parser.add_argument("--json", type=Path, metavar="PATH", help="Also write every finding as a JSON list.")
    return parser.parse_args(argv)


def parse_error_codes(value: str) -> set[str]:
    return {code.strip().upper() for code in value.split(",") if code.strip()}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = normalize(args.root.expanduser())
    error_codes = parse_error_codes(args.error_codes)

    findings, skipped = lint_repository(root)
    level = "error" if args.mode == "error" else "warning"
    for file, reason in skipped:
        print(f"::{level} file={escape_command(file)},title=Cloudsmith CI lint::{escape_command(reason)}")
        print(f"{file}: skipped: {reason}")

    def finding_mode(finding: Finding) -> str:
        return "error" if (args.mode == "error" or finding.code in error_codes) else args.mode

    for finding in findings:
        emit(finding, finding_mode(finding))

    if findings:
        print(f"Cloudsmith CI lint found {len(findings)} issue(s).")
    else:
        print("Cloudsmith CI lint found no issues.")

    render_findings, render_services = [], 0
    if args.render:
        # render_lint imports its helpers from this module. When this file runs
        # as a script it is __main__, so register it under its module name
        # first rather than loading a second copy.
        sys.modules.setdefault("cloudsmith_ci_lint", sys.modules[__name__])
        import render_lint

        render_findings, render_services = render_lint.lint_render(
            root, args.render_mode, dict(args.render_repo_root)
        )
        render_findings = [
            replace(f, level="error") if f.code in error_codes else f for f in render_findings
        ]
        for render_finding in render_findings:
            render_finding.emit()
        if render_services:
            print(render_lint.summary(render_findings, render_services))

    docker_findings = []
    if args.dockerfiles:
        sys.modules.setdefault("cloudsmith_ci_lint", sys.modules[__name__])
        import dockerfile_lint

        docker_findings, docker_files = dockerfile_lint.lint_dockerfiles(root, args.docker_mode)
        docker_findings = [
            replace(f, level="error") if f.code in error_codes else f for f in docker_findings
        ]
        for docker_finding in docker_findings:
            docker_finding.emit()
        if docker_files:
            print(dockerfile_lint.summary(docker_findings, docker_files))

    if args.json:
        records = [finding.record(finding_mode(finding)) for finding in findings]
        records += [render_finding.record() for render_finding in render_findings]
        records += [docker_finding.record() for docker_finding in docker_findings]
        args.json.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")

    failed = (
        (args.mode == "error" and (findings or skipped))
        or any(finding.code in error_codes for finding in findings)
        or any(render_finding.level == "error" for render_finding in render_findings)
        or any(docker_finding.level == "error" for docker_finding in docker_findings)
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
