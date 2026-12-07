"""Render service scan for the Cloudsmith CI lint (CS101-CS108).

Render services build from the same repositories as CI, but on Render's
builders, so the GitHub setup action does not cover them. This module reads
env/iac-managed-workspaces/render/*.tf as text with a small HCL scanner
(strings, comments, heredocs and balanced brackets) instead of a Terraform
parser, and reuses the workflow lint's install patterns and Make resolver.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from cloudsmith_ci_lint import (
    CLOUDSMITH_HOSTS,
    ENV_PREFIX,
    MAKE_COMMAND,
    UV_EPHEMERAL,
    UV_NO_PROJECT,
    UV_NO_SYNC,
    UV_RUN,
    UV_RUN_PLAYWRIGHT,
    cache_busting_commands,
    cache_busting_variable,
    direct_install_command,
    escape_command,
    fingerprint,
    install_like_target,
    normalize,
    parse_make_invocation,
    path_within,
    public_registry,
    read_file,
    shell_segments,
    source_configuration_text,
    uv_run_install,
)

RENDER_DIRECTORY = Path("env", "iac-managed-workspaces", "render")
RENDER_DOCS = "docs/cloudsmith-ci.md#render-builds"
SERVICE_TYPES = {
    "render_web_service",
    "render_private_service",
    "render_background_worker",
    "render_cron_job",
    "render_static_site",
}
PHASES = ("build_command", "pre_deploy_command", "start_command")

# ---------------------------------------------------------------------------
# HCL text scanner
# ---------------------------------------------------------------------------

HEREDOC = re.compile(r"<<-?([A-Za-z_]\w*)[ \t]*\n")
BLOCK = re.compile(r'^[ \t]*(resource|data|locals)((?:[ \t]+"[^"\n]*")*)[ \t]*\{', re.MULTILINE)
ATTRIBUTE = re.compile(r'^[ \t]*"?([A-Za-z_][\w-]*)"?[ \t]*=(?!=)[ \t]*', re.MULTILINE)
# Characters that carry structure outside strings; neutralized inside them.
STRUCTURAL = str.maketrans({char: " " for char in "{}[](),=\n"})
UNESCAPE = {'"': '"', "\\": "\\", "n": "\n", "t": "\t"}


def _string_end(text: str, index: int) -> int:
    """Index just after the string that opens at text[index]. Interpolations may nest strings and braces."""
    index += 1
    depth = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            if depth == 0:
                return index + 1
            index = _string_end(text, index)
            continue
        if depth == 0 and text.startswith(("${", "%{"), index):
            depth, index = 1, index + 2
            continue
        if depth and char == "{":
            depth += 1
        elif depth and char == "}":
            depth -= 1
        index += 1
    return len(text)


def _region_end(text: str, index: int) -> tuple[int, bool | None] | None:
    """End of the string, comment or heredoc at index, and True for a string, False for a comment, None for a heredoc."""
    char = text[index]
    if char == '"':
        return _string_end(text, index), True
    if char == "#" or text.startswith("//", index):
        end = text.find("\n", index)
        return (len(text) if end < 0 else end), False
    if text.startswith("/*", index):
        end = text.find("*/", index + 2)
        return (len(text) if end < 0 else end + 2), False
    heredoc = HEREDOC.match(text, index) if char == "<" else None
    if heredoc:
        terminator = re.compile(rf"^[ \t]*{re.escape(heredoc[1])}[ \t]*$", re.MULTILINE).search(text, heredoc.end())
        return (terminator.end() if terminator else len(text)), None
    return None


def mask(text: str) -> str:
    """Return text with the same offsets, where brackets, commas, `=` and newlines are structural.

    Comments are blanked and heredocs filled with `x`, so a heredoc stays one
    opaque, non-blank value. Strings keep their words (so quoted keys and
    labels still match) but lose structural characters.
    """
    parts, start, index = [], 0, 0
    while index < len(text):
        region = _region_end(text, index)
        if region is None:
            index += 1
            continue
        end, is_string = region
        chunk = text[index:end]
        masked = {True: chunk.translate(STRUCTURAL), False: " " * len(chunk), None: "x" * len(chunk)}[is_string]
        parts += [text[start:index], masked]
        start = index = end
    parts.append(text[start:])
    return "".join(parts)


def _close(masked: str, index: int) -> int:
    """Index of the bracket that closes the one at masked[index]."""
    depth = 0
    for position in range(index, len(masked)):
        if masked[position] in "([{":
            depth += 1
        elif masked[position] in ")]}":
            depth -= 1
            if depth == 0:
                return position
    return len(masked)


def _top_level(masked: str) -> str:
    """Blank everything nested inside brackets, keeping offsets and newlines."""
    result, depth = [], 0
    for char in masked:
        if char in ")]}":
            depth -= 1
        result.append(char if depth <= 0 or char == "\n" else " ")
        if char in "([{":
            depth += 1
    return "".join(result)


def _expression_end(masked: str, index: int) -> int:
    """An expression runs to the end of its line or the next comma, extended across brackets."""
    depth = 0
    for position in range(index, len(masked)):
        char = masked[position]
        if depth == 0 and char in "\n,":
            return position
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth < 0:
                return position
    return len(masked)


def attributes(body: str, nested: bool = False) -> dict[str, str]:
    """`key = expression` pairs of a body; with nested, also those inside nested objects (first wins)."""
    masked = mask(body)
    scan = masked if nested else _top_level(masked)
    result: dict[str, str] = {}
    for match in ATTRIBUTE.finditer(scan):
        start = match.end()
        # Trim on the masked text, which drops a trailing comment.
        end = start + len(masked[start:_expression_end(masked, start)].rstrip())
        result.setdefault(match[1], body[start:end].strip())
    return result


def string_literals(text: str) -> list[str]:
    literals, index = [], text.find('"')
    while index >= 0:
        end = _string_end(text, index)
        literals.append(re.sub(r'\\(["\\nt])', lambda match: UNESCAPE[match[1]], text[index + 1:end - 1]))
        index = text.find('"', end)
    return literals


def string_value(expression: str | None) -> tuple[str, str] | None:
    """Evaluate the string forms used for Render attributes.

    Returns the value and how it was read: a literal, a join() call, or an
    approximation that joins every string literal of an unsupported expression.
    """
    expression = (expression or "").strip()
    if not expression:
        return None
    if expression.startswith('"') and _string_end(expression, 0) == len(expression):
        return string_literals(expression)[0], "literal"
    join = re.match(r"join\s*\(", expression)
    bracket = expression.find("[", join.end()) if join else -1
    if bracket >= 0:
        separator = (string_literals(expression[join.end():bracket]) or [""])[0]
        items = expression[bracket + 1:_close(mask(expression), bracket)]
        return separator.join(string_literals(items)), "join"
    literals = string_literals(expression)
    return (" ".join(literals), "approximate") if literals else None


def string_of(expression: str | None) -> str | None:
    value = string_value(expression)
    return value[0] if value else None


def object_attributes(expression: str | None) -> dict[str, str]:
    expression = (expression or "").strip()
    if not expression.startswith("{"):
        return {}
    return attributes(expression[1:_close(mask(expression), 0)])


@dataclass
class Block:
    kind: str
    labels: list[str]
    body: str
    line: int


def blocks(text: str) -> list[Block]:
    masked, found, position = mask(text), [], 0
    while match := BLOCK.search(masked, position):
        close = _close(masked, match.end() - 1)
        labels = re.findall(r'"([^"]*)"', text[match.start(2):match.end(2)])
        found.append(Block(match[1], labels, text[match.end():close], text.count("\n", 0, match.start()) + 1))
        position = close + 1
    return found


# ---------------------------------------------------------------------------
# Render model
# ---------------------------------------------------------------------------


@dataclass
class Command:
    value: str
    form: str


@dataclass
class Service:
    type: str
    label: str
    name: str
    file: str
    line: int
    commands: dict[str, Command]
    env: dict[str, str]
    repo_url: str | None = None
    runtime: str | None = None
    image: str | None = None
    dockerfile: str | None = None

    @property
    def address(self) -> str:
        return f"{self.type}.{self.label}"

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9-]+", "-", self.name.lower())

    @property
    def repository(self) -> tuple[str, str] | None:
        """(owner, name) of a GitHub repo_url."""
        match = re.search(r'github\.com[/:]([^/\s"]+)/([^/\s"]+?)(?:\.git)?/?\Z', self.repo_url or "")
        return (match[1], match[2]) if match else None

    @property
    def repository_name(self) -> str | None:
        return "/".join(self.repository) if self.repository else None


@dataclass
class EnvGroup:
    label: str
    name: str
    env: dict[str, str]


@dataclass
class RenderContext:
    services: list[Service] = field(default_factory=list)
    groups: dict[str, EnvGroup] = field(default_factory=dict)
    links: list[tuple[str, list[str]]] = field(default_factory=list)
    locals: dict[str, str] = field(default_factory=dict)

    def linked_groups(self, service: Service) -> list[EnvGroup]:
        return [
            self.groups[group]
            for group, addresses in self.links
            if service.address in addresses and group in self.groups
        ]

    def service_env(self, service: Service) -> dict[str, str]:
        """The service's env_vars over those of its linked env groups."""
        env: dict[str, str] = {}
        for group in self.linked_groups(service):
            env.update(group.env)
        return {**env, **service.env}

    def resolve_locals(self, text: str) -> str:
        for _ in range(5):  # locals may refer to other locals
            resolved = re.sub(r"\blocal\.(\w+)", lambda match: self.locals.get(match[1], match[0]), text)
            if resolved == text:
                break
            text = resolved
        return text


def load_context(root: Path) -> RenderContext:
    context = RenderContext()
    for path in sorted((root / RENDER_DIRECTORY).glob("*.tf")):
        content = read_file(path) if path.is_file() else None
        for block in blocks(content or ""):
            if block.kind == "locals":
                context.locals.update(attributes(block.body))
            if block.kind != "resource" or len(block.labels) != 2:
                continue

            kind, label = block.labels
            top, nested = attributes(block.body), attributes(block.body, nested=True)
            name = string_of(top.get("name")) or label
            if kind in SERVICE_TYPES:
                image, tag = string_of(nested.get("image_url")), string_of(nested.get("tag"))
                context.services.append(Service(
                    type=kind,
                    label=label,
                    name=name,
                    file=str(path.relative_to(root)),
                    line=block.line,
                    commands={
                        phase: Command(*value)
                        for phase in PHASES
                        if (value := string_value(nested.get(phase)))
                    },
                    env=object_attributes(top.get("env_vars")),
                    repo_url=string_of(nested.get("repo_url")),
                    runtime=string_of(nested.get("runtime")),
                    image=f"{image}:{tag}" if image and tag else image,
                    dockerfile=(string_of(nested.get("dockerfile_path")) or "Dockerfile")
                    if nested.get("docker", "").startswith("{") else None,
                ))
            elif kind == "render_env_group":
                context.groups[label] = EnvGroup(label, name, object_attributes(top.get("env_vars")))
            elif kind == "render_env_group_link":
                group = re.search(r"render_env_group\.([\w-]+)\.", nested.get("env_group_id", ""))
                services = re.findall(r"(render_[a-z_]+\.[\w-]+)\.id", nested.get("service_ids", ""))
                if group:
                    context.links.append((group[1], services))
    return context


# ---------------------------------------------------------------------------
# Install detection
# ---------------------------------------------------------------------------

# Installers that fetch packages when they run, so they matter in start and
# pre-deploy commands. They stay out of INSTALL_COMMANDS, which keeps the
# workflow scan unchanged.
RUNTIME_INSTALL = re.compile(r"\A(?:uvx|uv\s+tool\s+run|pipx\s+run|pnpm\s+dlx|yarn\s+dlx)(?:\s|\Z)")
UV_SYNC = re.compile(r"\Auv\s+(?:sync|pip\s+(?:install|sync))(?:\s|\Z)")
NPX = re.compile(r"\Anpx(?:\s|\Z)")
CD = re.compile(r"\Acd(?:\s+(.*))?\Z")
BARE_NPM_INSTALL = re.compile(r"\Anpm\s+(?:install|i)((?:\s+-\S+)*)\s*\Z")
MAKE_VALUE_OPTIONS = {"-C", "--directory", "-f", "--file", "-I", "--include-dir", "-o", "-W"}

ECOSYSTEMS = [
    ("npm", re.compile(r"\A(?:npm|npx|pnpm|yarn)(?:\s|\Z)")),
    ("uv_tool", re.compile(r"\A(?:uvx|uv\s+tool)(?:\s|\Z)")),
    ("uv", re.compile(r"\Auv(?:\s|\Z)")),
    ("pip", re.compile(r"\A(?:pip3?|pipx|pipenv|poetry|python3?\s+-m\s+pip)(?:\s|\Z)")),
]


def ecosystem(command: str) -> str:
    return next((name for name, pattern in ECOSYSTEMS if pattern.search(command)), "unknown")


def render_segments(command: str) -> list[str]:
    """Like shell_segments, but also splits on a single `|`, so `uv sync | tee log` is its own step."""
    parts = (part.strip() for part in re.split(r"&&|\|\||;|\||\n", command))
    return [ENV_PREFIX.sub("", part, count=1) for part in parts if part]


def change_directory(current: str | None, target: str | None) -> str | None:
    """Follow `cd` relative to the repository root; None when it cannot be known statically."""
    value = (target or "").strip().strip("\"'")
    if current is None or not value or "$" in value or value.startswith(("~", "/")):
        return None
    path = posixpath.normpath(posixpath.join(current, value))
    if path == ".." or path.startswith("../"):
        return None
    return "" if path == "." else path


def plain_uv_run(command: str) -> bool:
    return bool(UV_RUN.search(command)) and not UV_EPHEMERAL.search(command)


def npx_downloads(command: str, node_installed: bool) -> bool:
    """npx runs a local binary after a Node install, unless told to download or given a pinned version."""
    if not NPX.search(command):
        return False
    arguments = command.split()[1:]
    if any(token in ("-y", "--yes", "-p") or token.startswith("--package") for token in arguments):
        return True
    package = next((token for token in arguments if not token.startswith("-")), "")
    return "@" in package.removeprefix("@") or not node_installed


OPAQUE_SCRIPT = re.compile(r"\A(?:\./\S+|(?:ba|z)?sh\s+(?!-c\b)\S+)", re.ASCII)
RUNTIME_ECOSYSTEM = {"python": "python", "node": "npm"}


def opaque_build_steps(service: Service, repo_root: Path | None) -> list[tuple[str, str]]:
    """Build steps of a Python or Node service that may install packages but that the scan cannot read.

    These are scripts (`./build.sh`, `bash build.sh`) and Make targets that are
    not named like an install (`make build`) and that no checkout resolves.
    Returns (segment, trace) pairs.
    """
    build = service.commands.get("build_command")
    if not build or service.runtime not in RUNTIME_ECOSYSTEM or not service.repo_url:
        return []
    steps: list[tuple[str, str]] = []
    cwd: str | None = ""
    for segment in render_segments(build.value):
        if cd := CD.match(segment):
            cwd = change_directory(cwd, cd[1])
            continue
        if OPAQUE_SCRIPT.search(segment):
            steps.append((segment, "a script the linter cannot read"))
        elif MAKE_COMMAND.search(segment) and not any(install_like_target(target) for target in make_targets(segment)):
            directory = checkout_directory(repo_root, cwd)
            if directory and repo_root and not parse_make_invocation(segment, directory).unknown:
                continue  # Resolved in the checkout: any install in it was already observed.
            steps.append((segment, "a Make target the linter cannot read, not named like an install"))
    return steps


def make_targets(segment: str) -> list[str]:
    try:
        tokens = shlex.split(segment)[1:]
    except ValueError:
        return []
    targets, skip = [], False
    for token in tokens:
        if skip:
            skip = False
        elif token in MAKE_VALUE_OPTIONS:
            skip = True
        elif not token.startswith("-") and "=" not in token:
            targets.append(token)
    return targets or ["all"]


@dataclass
class Observation:
    phase: str
    command: str
    trace: str
    ecosystem: str
    source_text: str
    directory: Path | None = None
    unresolved: bool = False


@dataclass
class InstallState:
    """Earlier steps of one service: a Node install in any phase, a uv sync in this phase."""

    node_installed: bool = False
    uv_synced: bool = False

    def is_install(self, command: str, runtime_phase: bool, repo_root: Path | None, directory: Path | None) -> bool:
        install = self._is_install(command, runtime_phase, repo_root, directory)
        self.node_installed |= direct_install_command(command) and ecosystem(command) == "npm"
        self.uv_synced |= bool(UV_SYNC.search(command)) or (install and plain_uv_run(command))
        return install

    def _is_install(self, command: str, runtime_phase: bool, repo_root: Path | None, directory: Path | None) -> bool:
        if direct_install_command(command) or RUNTIME_INSTALL.search(command):
            return True
        if npx_downloads(command, self.node_installed):
            return True
        if not UV_RUN.search(command):
            return False
        if not plain_uv_run(command):
            return True
        # A project `uv run` syncs the project first. That is a no-op after an
        # earlier sync in the same chain, and in start and pre-deploy commands,
        # which run after the build installed everything.
        if runtime_phase or self.uv_synced:
            return False
        if repo_root and directory:
            return uv_run_install(command, repo_root, directory)
        return not (UV_RUN_PLAYWRIGHT.search(command) or UV_NO_SYNC.search(command) or UV_NO_PROJECT.search(command))


def checkout_directory(repo_root: Path | None, cwd: str | None) -> Path | None:
    if repo_root is None or cwd is None:
        return None
    directory = normalize(repo_root / cwd)
    return directory if path_within(repo_root, directory) else None


def make_observations(
    service: Service, phase: str, segment: str, directory: Path | None, repo_root: Path | None, state: InstallState
) -> list[Observation]:
    repository = service.repository_name or service.repo_url or "the service repository"
    if directory and repo_root:
        invocation = parse_make_invocation(segment, directory)
        if not invocation.unknown:
            observations = []
            for resolved in invocation.commands:
                trace = f"via `{segment}` -> {resolved.trace.replace(f'{repo_root}/', f'{repository}:', 1)}"
                for command in shell_segments(resolved.command):
                    if state.is_install(command, phase != "build_command", repo_root, directory):
                        source_text = f"{segment}\n{resolved.source_text}"
                        observations.append(Observation(phase, command, trace, ecosystem(command), source_text, directory))
            return observations

    if not any(install_like_target(target) for target in make_targets(segment)):
        return []
    if directory:
        reason = f"the local checkout of {repository} does not define it statically"
    elif repo_root:
        reason = "the command's working directory could not be resolved in the local checkout"
    else:
        name = service.repository[1] if service.repository else "NAME"
        reason = (
            f"the Makefile lives in {repository}, which is not available offline; "
            f"pass --render-repo-root {name}=PATH to resolve it"
        )
    runtime = {"python": "python", "node": "npm"}.get(service.runtime or "", "unknown")
    trace = f"unresolved remote Make target: {reason}. The target name suggests a package install"
    return [Observation(phase, segment, trace, runtime, segment, directory, unresolved=True)]


def install_observations(service: Service, repo_root: Path | None) -> list[Observation]:
    observations: list[Observation] = []
    state = InstallState()
    for phase, command in service.commands.items():
        runtime_phase = phase != "build_command"
        state.uv_synced = False
        cwd: str | None = ""
        for segment in render_segments(command.value):
            if cd := CD.match(segment):
                cwd = change_directory(cwd, cd[1])
                continue
            directory = checkout_directory(repo_root, cwd)
            if MAKE_COMMAND.search(segment):
                observations += make_observations(service, phase, segment, directory, repo_root, state)
                continue
            if not state.is_install(segment, runtime_phase, repo_root, directory):
                continue

            trace = "run directly" + (
                " (working directory unknown)" if cwd is None else f" in {cwd}" if cwd else ""
            )
            if plain_uv_run(segment) and not repo_root:
                trace += "; `uv run` syncs the project first, and no local checkout shows whether it has dependencies"
            observations.append(Observation(phase, segment, trace, ecosystem(segment), segment, directory))
    return observations


# ---------------------------------------------------------------------------
# Cloudsmith configuration
# ---------------------------------------------------------------------------

NPM_VARIABLES = ("NPM_CONFIG_REGISTRY",)
UV_VARIABLES = ("UV_DEFAULT_INDEX", "UV_INDEX_URL")
PIP_VARIABLES = ("PIP_INDEX_URL",)
ALL_VARIABLES = NPM_VARIABLES + UV_VARIABLES + PIP_VARIABLES
REGISTRY_VARIABLES = {
    "npm": NPM_VARIABLES,
    "uv": UV_VARIABLES,
    "uv_tool": UV_VARIABLES,
    "pip": PIP_VARIABLES,
    "python": UV_VARIABLES + PIP_VARIABLES,
}
PYTHON_HOSTS = ("dl.cloudsmith.io",)
CONFIG_HOSTS = {"npm": ("npm.cloudsmith.io",), "uv": PYTHON_HOSTS, "uv_tool": PYTHON_HOSTS, "pip": PYTHON_HOSTS, "python": PYTHON_HOSTS}
INTERPOLATION = re.compile(r"[$%]\{[^}]*\}")
URL = re.compile(r"(?:[a-z][a-z0-9+.-]*:)?//[^\s\"'`<>]+", re.IGNORECASE)


def names_host(text: str, hosts) -> bool:
    """True when a URL in text has one of these exact hostnames.

    Parse each URL instead of searching for the host name, so
    "https://evil.example/npm.cloudsmith.io/" doesn't count. Terraform
    interpolations (such as a token in the userinfo) are blanked first.
    """
    for match in URL.finditer(INTERPOLATION.sub("x", text)):
        url = match.group(0)
        try:
            host = urlsplit(url if not url.startswith("//") else "https:" + url).hostname or ""
        except ValueError:
            continue
        if host in hosts:
            return True
    return False


REFERENCE = re.compile(r"\b(?:var|local|data|module)\.[a-z0-9_.\-\[\"\]]+")


def cloudsmith_registry_value(value: str, context: RenderContext) -> bool:
    """A value names a Cloudsmith host, after resolving locals, or refers to a Cloudsmith registry by name.

    A reference passes when its name says Cloudsmith and registry, index, url
    or npm, so var.cloudsmith_npm_registry passes and local.cloudsmith_token
    does not.
    """
    content = context.resolve_locals(value).lower()
    if names_host(content, CLOUDSMITH_HOSTS):
        return True
    return any(
        "cloudsmith" in reference and re.search(r"registry|index|url|npm", reference)
        for reference in REFERENCE.findall(content)
    )


def named_uv_credentials(env: dict[str, str]) -> bool:
    """UV_INDEX_<NAME>_USERNAME and _PASSWORD for a named index declared in pyproject.toml."""
    keys = {key.upper() for key in env}
    return any(
        (match := re.fullmatch(r"UV_INDEX_(\w+)_PASSWORD", key)) and f"UV_INDEX_{match[1]}_USERNAME" in keys
        for key in keys
    )


def cloudsmith_configured(
    service: Service, observation: Observation, context: RenderContext, repo_root: Path | None
) -> bool:
    if public_registry(observation.command):
        return False

    env = context.service_env(service)
    wanted = REGISTRY_VARIABLES.get(observation.ecosystem, ALL_VARIABLES)
    if any(key.upper() in wanted and cloudsmith_registry_value(value, context) for key, value in env.items()):
        return True

    checkout_text = (
        source_configuration_text(repo_root, observation.directory or repo_root).lower() if repo_root else ""
    )
    if observation.ecosystem in ("uv", "python", "unknown") and named_uv_credentials(env):
        # Without a checkout the index URL in pyproject.toml cannot be read, so the pair is trusted.
        if not repo_root or names_host(checkout_text, PYTHON_HOSTS):
            return True

    # An env group named for Cloudsmith that sets none of the known registry
    # variables is trusted: its registry may come from something the lint
    # cannot read. One that sets a known variable was judged above.
    for group in context.linked_groups(service):
        if "cloudsmith" in f"{group.label} {group.name}".lower() and not any(
            key.upper() in ALL_VARIABLES for key in group.env
        ):
            return True

    if not repo_root:
        return False
    text = f"{observation.source_text.lower()}\n{checkout_text}"
    return names_host(text, CONFIG_HOSTS.get(observation.ecosystem, CLOUDSMITH_HOSTS))


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------


class Code(NamedTuple):
    label: str
    message: str
    why: str


PUBLIC_WHY = (
    "Production installs from public registries bypass Cloudsmith's package policies "
    "(such as blocks on vulnerable or malicious versions) and per-service download attribution."
)

# In order of severity. A grouped finding takes the most severe code.
RENDER_CODES = {
    "CS101": Code(
        "install without a Cloudsmith registry",
        "This Render {phase} installs packages without a Cloudsmith registry in the service env.",
        PUBLIC_WHY,
    ),
    "CS102": Code(
        "unresolved remote Make target, likely an install",
        "This Render {phase} calls a Make target the linter cannot read; it is likely a package install, "
        "and the service env does not set a Cloudsmith registry.",
        PUBLIC_WHY,
    ),
    "CS103": Code(
        "runtime install",
        "This Render {phase} installs packages at runtime, on every deploy or restart.",
        "Runtime installs fetch packages on every deploy or restart, outside the reviewed build, so a newly "
        "published bad version or a registry outage reaches production without a new build.",
    ),
    "CS104": Code(
        "`npm install` in a build",
        "This Render {phase} runs `npm install`, which can resolve versions outside the lockfile.",
        "`npm install` can resolve versions outside package-lock.json, so production can ship dependency "
        "versions that no one reviewed.",
    ),
    "CS106": Code(
        "opaque build with no Cloudsmith registry",
        "This Render {phase} runs a script or Make target the linter cannot read, and the service env sets no "
        "Cloudsmith registry; a Python or Node service build probably installs packages.",
        PUBLIC_WHY,
    ),
    "CS107": Code(
        "build discards the package cache",
        "This Render {phase} throws away the package cache, so every build downloads all packages again.",
        "Render keeps the uv, pip and npm caches between builds, so an unchanged build downloads almost nothing. "
        "Pruning or bypassing the cache forces every build to fetch every package from Cloudsmith again, and "
        "Cloudsmith bills every byte it delivers, edge cache hits included.",
    ),
    "CS108": Code(
        "package store not kept between builds",
        "This Render {phase} installs with pnpm or bun, whose package store is outside what Render keeps "
        "between builds, so every build downloads all packages again.",
        "Render keeps ~/.cache and npm's ~/.npm between builds, but pnpm's and bun's default stores live "
        "elsewhere. Each build then fetches every package from Cloudsmith again, and Cloudsmith bills every "
        "byte it delivers, edge cache hits included.",
    ),
    "CS105": Code(
        "image or Dockerfile service",
        "This Render service runs from a {source}; its package sources need a separate review.",
        "Image contents come from the image registry, outside Cloudsmith's package policies and attribution, "
        "and this linter cannot see them.",
    ),
}
SEVERITY = list(RENDER_CODES)

PYTHON_INDEX = "https://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/"
NPM_AUTH_LINE = "//npm.cloudsmith.io/georgian/georgian-main/:_authToken=${CLOUDSMITH_NPM_TOKEN}"


# Installs that fill a package store: pnpm and bun keep theirs outside ~/.cache.
STORE_INSTALL = re.compile(r"\A(?:\S*/)?(pnpm|bun)\s+(?:install|i|add|ci)\b")
# What moves each store under ~/.cache. pnpm 8-10 read store-dir from the
# npmrc, pnpm 11 only pnpm_config_store_dir (local.cloudsmith_pnpm_store_setup
# sets both); bun reads BUN_INSTALL_CACHE_DIR.
STORE_SETTINGS = {"pnpm": ("store-dir", "pnpm_config_store_dir"), "bun": ("bun_install_cache_dir",)}


def uncached_store_installs(service: Service, context: RenderContext, build: str) -> list[tuple[str, str]]:
    """pnpm and bun installs in the build whose store would not survive to the next build."""
    configured = (context.resolve_locals(build) + "\n" + "\n".join(context.service_env(service))).lower()
    found = []
    for segment in render_segments(build):
        match = STORE_INSTALL.search(segment)
        if match and not all(setting in configured for setting in STORE_SETTINGS[match[1]]):
            found.append((segment, match[1]))
    return found


def by_severity(codes: list[str]) -> list[str]:
    return sorted(codes, key=SEVERITY.index)


def env_snippet(entries: list[tuple[str, str]]) -> str:
    width = max(len(name) for name, _value in entries)
    return "\n".join(f"  {name.ljust(width)} = {{ value = {value} }}" for name, value in entries)


def registry_fix_steps(service: Service, ecosystem_name: str) -> list[str]:
    slug = service.slug
    token = f'data.infisical_secrets.cloudsmith_render_build["{slug}"].secrets["CLOUDSMITH_TOKEN"].value'
    index_with_token = f'"https://token:${{{token}}}@{PYTHON_INDEX.removeprefix("https://")}"'
    identity = (
        f"Add `{slug}` to the map in `env/iac-managed-workspaces/itsec/cloudsmith_render_builds.tf`. "
        f"infra-itsec creates the Cloudsmith entitlement token `render-pull-{slug}` and writes it to Infisical "
        f"`cloudsmith` / prod / `/managed/render-builds/{slug}/CLOUDSMITH_TOKEN`; infra-render reads it as "
        f'`data.infisical_secrets.cloudsmith_render_build["{slug}"]` '
        "(env/iac-managed-workspaces/render/cloudsmith_builds.tf)."
    )
    npm = [
        identity,
        "Add to the service's Terraform `env_vars`:\n"
        + env_snippet([("CLOUDSMITH_NPM_TOKEN", token), ("NPM_CONFIG_REGISTRY", "local.cloudsmith_npm_registry")]),
        "Prefix the build command with `${local.cloudsmith_npm_setup} && ` and install with `npm ci`. The setup "
        f"writes `{NPM_AUTH_LINE}` to $HOME/.npmrc, a literal reference that npm expands.\n"
        "Do not commit an `.npmrc`: it breaks laptops without the variable and overrides the device-delivered "
        "token. Keep the lockfile: npm 9+ `replace-registry-host` sends registry.npmjs.org URLs to the registry.",
    ]
    uv = [
        identity,
        "Add to the repository's pyproject.toml (the uv workspace root), then run `uv lock` and commit uv.lock:\n"
        f'  [[tool.uv.index]]\n  name = "georgian-main"\n  url = "{PYTHON_INDEX}"\n  default = true',
        "Add to the service's Terraform `env_vars` (the username is the literal string `token`):\n"
        + env_snippet([("UV_INDEX_GEORGIAN_MAIN_USERNAME", '"token"'), ("UV_INDEX_GEORGIAN_MAIN_PASSWORD", token)]),
    ]
    pip = "Add to the service's Terraform `env_vars`, building the index URL with the token in Terraform:\n"
    steps = {
        "npm": npm,
        "uv": uv,
        "uv_tool": [
            identity,
            "uvx and `uv tool` ignore the project's pyproject.toml. " + pip
            + env_snippet([("UV_DEFAULT_INDEX", index_with_token)]),
        ],
        "pip": [identity, pip + env_snippet([("PIP_INDEX_URL", index_with_token)])],
        "python": uv + [
            "If the target installs with pip rather than uv, set `PIP_INDEX_URL` instead:\n"
            + env_snippet([("PIP_INDEX_URL", index_with_token)])
        ],
    }
    return steps.get(ecosystem_name, uv + npm[1:])


@dataclass
class RenderFinding:
    code: str
    level: str
    service: Service
    message: str
    fix: list[str]
    phase: str | None = None
    command: Command | None = None
    also: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    source: str = ""

    @property
    def file(self) -> str:
        return self.service.file

    @property
    def line(self) -> int:
        return self.service.line

    @property
    def why(self) -> str:
        return RENDER_CODES[self.code].why

    @property
    def command_text(self) -> str | None:
        if not self.command:
            return None
        form = "" if self.command.form == "literal" else f" (read from a {self.command.form} expression)"
        return f"{self.command.value}{form}"

    @property
    def fingerprint(self) -> str:
        # Code, resource, phase and command: stable across line moves and wording changes.
        command = " ".join(self.command.value.split()) if self.command else self.source
        return fingerprint(self.code, self.service.address, self.phase or "", command)

    def details(self) -> list[str]:
        lines = [f"Service: {self.service.name} ({self.service.address})"]
        lines += [f"Phase: {self.phase}"] if self.phase else []
        lines += [f"Command: {self.command_text}"] if self.command else []
        lines += [f"Also: {'; '.join(self.also)}"] if self.also else []
        lines += ["Steps:", *(f"  - {step}" for step in self.steps)] if self.steps else []
        lines += [f"Why: {self.why}", "Fix:"]
        for number, step in enumerate(self.fix, start=1):
            first, *rest = step.split("\n")
            lines += [f"  {number}. {first}", *(f"     {line}" for line in rest)]
        return lines + [f"Docs: {RENDER_DOCS}"]

    def emit(self) -> None:
        title = f"Cloudsmith Render lint {self.code}"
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
            "service": self.service.name,
            "resource": self.service.address,
            "phase": self.phase,
            "command": self.command.value if self.command else None,
            "repo": self.service.repository_name,
            "also": self.also,
            "steps": self.steps,
            "fingerprint": self.fingerprint,
        }


@dataclass
class StepItem:
    command: str
    codes: list[str] = field(default_factory=list)
    traces: list[str] = field(default_factory=list)
    ecosystems: list[str] = field(default_factory=list)


def _add_unique(items: list[str], value: str | None) -> None:
    if value and value not in items:
        items.append(value)


def phase_items(service: Service, context: RenderContext, repo_root: Path | None) -> dict[str, list[StepItem]]:
    """Every offending step of a service, grouped by phase and keyed by command."""
    items: dict[tuple[str, str], StepItem] = {}

    def add(phase: str, command: str, code: str, trace: str | None, ecosystem_name: str | None = None) -> None:
        item = items.setdefault((phase, command), StepItem(command))
        _add_unique(item.codes, code)
        _add_unique(item.traces, trace)
        _add_unique(item.ecosystems, ecosystem_name)

    observations = install_observations(service, repo_root)
    for observation in observations:
        if not cloudsmith_configured(service, observation, context, repo_root):
            code = "CS102" if observation.unresolved else "CS101"
            add(observation.phase, observation.command, code, observation.trace, observation.ecosystem)
        if observation.phase != "build_command" and not observation.unresolved:
            add(observation.phase, observation.command, "CS103", observation.trace)

    # An opaque step matters only when the build shows no install of its own.
    build_installs = any(observation.phase == "build_command" for observation in observations)
    for segment, reason in [] if build_installs else opaque_build_steps(service, repo_root):
        runtime_ecosystem = RUNTIME_ECOSYSTEM[service.runtime or ""]
        observation = Observation("build_command", segment, reason, runtime_ecosystem, segment)
        if not cloudsmith_configured(service, observation, context, repo_root):
            add("build_command", segment, "CS106", reason, runtime_ecosystem)

    build = service.commands.get("build_command")
    for segment in render_segments(build.value if build else ""):
        match = BARE_NPM_INSTALL.search(segment)
        if match and not {"-g", "--global"} & set(match[1].split()):
            known = ("build_command", segment) in items
            add("build_command", segment, "CS104", None if known else "run directly")

    # Cache busting matters in the build, which is where packages are downloaded.
    if build:
        for segment, reason in cache_busting_commands(build.value):
            add("build_command", segment, "CS107", reason)
        for name, expression in context.service_env(service).items():
            value = string_of(object_attributes(expression).get("value"))
            if value is not None and (reason := cache_busting_variable(name, value)):
                add("build_command", f"env {name.upper()}={value}", "CS107", f"the service env sets {reason}")
        # Only Cloudsmith downloads are billed: an install that already lacks a
        # Cloudsmith registry (CS101/CS102) is not also a cache finding.
        for segment, manager in uncached_store_installs(service, context, build.value):
            existing = items.get(("build_command", segment))
            if not (existing and {"CS101", "CS102"} & set(existing.codes)):
                add("build_command", segment, "CS108", f"{manager}'s store is not under ~/.cache")

    grouped: dict[str, list[StepItem]] = {}
    for (phase, _command), item in items.items():
        grouped.setdefault(phase, []).append(item)
    return grouped


def phase_finding(
    service: Service, phase: str, items: list[StepItem], level: str, repo_root: Path | None
) -> RenderFinding:
    codes = by_severity(list({code for item in items for code in item.codes}))
    ecosystems = [eco for item in items if {"CS101", "CS102", "CS106"} & set(item.codes) for eco in item.ecosystems]
    fix: list[str] = []
    for eco in dict.fromkeys(ecosystems):
        for step in registry_fix_steps(service, eco):
            _add_unique(fix, step)
    if "CS102" in codes and not repo_root:
        name = service.repository[1] if service.repository else "NAME"
        fix.append(f"To confirm the Make target first, rerun with `--render-repo-root {name}=PATH` on a local checkout.")
    if "CS103" in codes:
        fix.append(
            "Move runtime installs into build_command, or bake a pinned tool into the image, so they run once "
            "at build time against Cloudsmith."
        )
    if "CS107" in codes:
        fix.append(
            "Remove the cache-busting command or env var (`uv cache prune --ci`, `uv cache clean`, `--no-cache`, "
            "`--no-cache-dir`, `UV_NO_CACHE`, `PIP_NO_CACHE_DIR`). Render keeps the package cache between builds, "
            "so an unchanged build downloads almost nothing."
        )
    if "CS108" in codes:
        fix.append(
            "pnpm: add `${local.cloudsmith_pnpm_store_setup} && ` right after `${local.cloudsmith_npm_setup} && `; "
            "it moves the store to ~/.cache/pnpm-store for pnpm 8 to 11. bun: start the build with "
            "`export BUN_INSTALL_CACHE_DIR=$HOME/.cache/bun && `."
        )
    if "CS104" in codes:
        fix.append("Replace `npm install` with `npm ci` so the build installs exactly package-lock.json.")

    return RenderFinding(
        code=codes[0],
        level=level,
        service=service,
        message=RENDER_CODES[codes[0]].message.format(phase=phase),
        fix=fix,
        phase=phase,
        command=service.commands[phase],
        also=[f"{code} ({RENDER_CODES[code].label})" for code in codes[1:]],
        steps=[f"[{', '.join(by_severity(item.codes))}] `{item.command}`: {'; '.join(item.traces)}" for item in items],
    )


def repo_root_for(service: Service, repo_roots: dict[str, Path]) -> Path | None:
    if not service.repository:
        return None
    return repo_roots.get(service.repository_name or "") or repo_roots.get(service.repository[1])


def lint_service(
    service: Service, context: RenderContext, render_mode: str, repo_roots: dict[str, Path]
) -> list[RenderFinding]:
    level = "error" if render_mode == "error" else "warning"
    repo_root = repo_root_for(service, repo_roots)
    grouped = phase_items(service, context, repo_root)
    findings = [phase_finding(service, phase, grouped[phase], level, repo_root) for phase in PHASES if phase in grouped]

    if service.image or service.dockerfile:
        source = f"prebuilt image `{service.image}`" if service.image else f"Dockerfile `{service.dockerfile}`"
        findings.append(RenderFinding(
            code="CS105",
            level="notice",
            service=service,
            message=RENDER_CODES["CS105"].message.format(source=source),
            fix=["Review the image or Dockerfile separately: pin a digest and confirm how its packages are sourced."],
            source=source,
        ))
    return findings


def lint_render(
    root: Path, render_mode: str = "warn", repo_roots: dict[str, Path] | None = None
) -> tuple[list[RenderFinding], int]:
    """Return the Render findings and the number of services scanned."""
    context = load_context(root)
    findings = [
        finding
        for service in context.services
        for finding in lint_service(service, context, render_mode, repo_roots or {})
    ]
    return findings, len(context.services)


def summary(findings: list[RenderFinding], services: int) -> str:
    notices = sum(finding.level == "notice" for finding in findings)
    issues = len(findings) - notices
    text = f"{issues} issue(s)" if issues else "no issues"
    if notices:
        text += f" and {notices} notice(s)"
    return f"Cloudsmith Render lint found {text} in {services} service(s)."
