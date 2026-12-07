"""Select the job's Cloudsmith identity and configure package clients safely.

`identity` prints the service slug for GITHUB_REPOSITORY to GITHUB_OUTPUT.
`configure` writes npm, pip, uv, Poetry and Pipenv configuration and the
matching GitHub environment records. Neither prints rejected values.

With PACKAGE_CACHE=true `configure` also points every client of the configured
ecosystems at fixed directories under $HOME/.cache/cloudsmith-ci, creates them,
and writes the directory list and an actions/cache key (and its restore prefix)
to GITHUB_OUTPUT. The key hash is computed here, over the files matched by
CACHE_DEPENDENCY_PATH, because hashFiles() cannot take a multi-line input as
separate patterns and cannot be tested outside a runner.

With COOLDOWN_BYPASS=true both use the repository's ci-bypass- identity, which
Cloudsmith trusts only in the approved cloudsmith-bypass environment, and
`configure` requires georgian-ci-bypass, a one-line reason and the exact
package versions. `request` validates the same reason and versions and shows
them on the run in an earlier job, so the reviewer sees them before approving.
`notify` then tells #cloudsmith-alerts about the request, best effort: it
never fails the job, because approval in GitHub must not depend on Slack.

With COOLDOWN_BYPASS=auto the pull request decides: a `cloudsmith-bypass`
label turns the bypass on, every repository input becomes georgian-ci-bypass,
and the reason and versions come from a "Cloudsmith bypass" section of the pull
request description unless they are set explicitly. Without the label the job
is a normal one. A repository adds the label-aware jobs once, and developers
never edit a workflow to request a bypass.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

NAMESPACE = "georgian"
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
# The token also enters netrc. Reject whitespace and quoting characters rather
# than allowing them to create additional netrc fields or records.
TOKEN = re.compile(r"[A-Za-z0-9._~+/=:-]+")
BYPASS_REPOSITORY = "georgian-ci-bypass"
MAX_REASON = 300
MAX_PACKAGES = 20
ALERTS_URL = "https://cloudsmith-alerts.onrender.com/bypass-requests"
ALERTS_AUDIENCE = "cloudsmith-alerts-bypass"
NOTIFY_TIMEOUT = 15
# name@version, with an optional npm scope. No whitespace, quotes or backticks,
# so a value can't add Markdown, annotations or environment records.
BYPASS_LABEL = "cloudsmith-bypass"
# The cache key and directory names are written to GITHUB_OUTPUT, so they stay
# within a small, boring character set.
KEY_SUFFIX = re.compile(r"[A-Za-z0-9._-]{0,64}")
KEY_PART = re.compile(r"[A-Za-z0-9._-]{1,32}")
CACHE_ROOT = Path(".cache") / "cloudsmith-ci"
KEY_PREFIX = "cloudsmith-v1"
MAX_CACHE_PATTERNS = 50
MAX_HASHED_FILE = 16 * 1024 * 1024
# Directories that never hold lockfiles worth hashing; always skipped.
SKIPPED_DIRECTORIES = {".git", "node_modules"}
NPM_CACHE_DEPENDENCY_PATTERNS = [
    "**/package-lock.json",
    "**/pnpm-lock.yaml",
    "**/yarn.lock",
    "**/bun.lock",
    "**/bun.lockb",
    "**/package.json",
]
PYTHON_CACHE_DEPENDENCY_PATTERNS = [
    "**/uv.lock",
    "**/poetry.lock",
    "**/requirements*.txt",
    "**/pyproject.toml",
]
CACHE_DEPENDENCY_EXCLUDES = ["!**/node_modules/**"]
DEFAULT_CACHE_DEPENDENCY_PATH = "\n".join(
    NPM_CACHE_DEPENDENCY_PATTERNS + PYTHON_CACHE_DEPENDENCY_PATTERNS + CACHE_DEPENDENCY_EXCLUDES
)


def default_cache_dependency_path(npm, python):
    """Default globs scoped to the configured ecosystem(s), so polyglot repos don't cross-bust caches."""
    patterns = []
    if npm:
        patterns.extend(NPM_CACHE_DEPENDENCY_PATTERNS)
    if python:
        patterns.extend(PYTHON_CACHE_DEPENDENCY_PATTERNS)
    patterns.extend(CACHE_DEPENDENCY_EXCLUDES)
    return "\n".join(patterns)
PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._-]{0,63}/)?[A-Za-z0-9][A-Za-z0-9._-]{0,99}@[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}")


def pull_request(env):
    """The triggering pull request from the event payload, or {} for any other event."""
    path = env.get("GITHUB_EVENT_PATH", "")
    if not path:
        return {}
    try:
        with open(single_line(path), encoding="utf-8") as event:
            payload = json.load(event)
    except (OSError, ValueError):
        return {}
    request = payload.get("pull_request") if isinstance(payload, dict) else None
    return request if isinstance(request, dict) else {}


def labelled(env):
    labels = pull_request(env).get("labels") or []
    return any(isinstance(label, dict) and label.get("name") == BYPASS_LABEL for label in labels)


def cooldown_bypass(env):
    value = env.get("COOLDOWN_BYPASS", "false")
    if value not in ("true", "false", "auto"):
        raise ValueError("cooldown-bypass must be true, false or auto.")
    if value == "auto":
        return labelled(env)
    return value == "true"


def description_request(env):
    """Reason and versions from the pull request description's "Cloudsmith bypass" section:

        ### Cloudsmith bypass
        Reason: next 16.3.1 fixes CVE-2026-0001
        - next@16.3.1
    """
    body = pull_request(env).get("body") or ""
    if not isinstance(body, str):
        return "", ""
    lines = body.replace("\r\n", "\n").split("\n")
    start = next((i for i, line in enumerate(lines)
                  if re.fullmatch(r"#+\s*cloudsmith bypass\s*", line.strip(), re.IGNORECASE)), None)
    if start is None:
        return "", ""
    reason, packages = "", []
    for line in lines[start + 1:]:
        text = line.strip()
        if text.startswith("#"):
            break
        match = re.fullmatch(r"reason:\s*(.*)", text, re.IGNORECASE)
        if match and not reason:
            reason = match.group(1).strip()
        elif re.fullmatch(r"[-*]\s+`?[^`\s]+`?", text):
            packages.append(text[1:].strip().strip("`"))
    return reason, "\n".join(packages)


def bypass_request(env):
    """The reason and package versions of a bypass, validated. Never echoes a rejected value.

    Explicit inputs win; otherwise a labelled pull request's description supplies them.
    """
    if not env.get("COOLDOWN_BYPASS_REASON", "").strip() and not env.get("COOLDOWN_BYPASS_PACKAGES", "").strip():
        reason, packages = description_request(env)
        env = {**env, "COOLDOWN_BYPASS_REASON": reason, "COOLDOWN_BYPASS_PACKAGES": packages}
    reason = env.get("COOLDOWN_BYPASS_REASON", "")
    # A reviewer may approve their own bypass run, so the reason is the
    # written record of why it was needed.
    if not reason.strip() or "\r" in reason or "\n" in reason or len(reason) > MAX_REASON:
        raise ValueError(f"Set cooldown-bypass-reason to one line of at most {MAX_REASON} characters.")
    text = env.get("COOLDOWN_BYPASS_PACKAGES", "")
    packages = [line.strip() for line in text.split("\n") if line.strip()]
    if "\r" in text or not 1 <= len(packages) <= MAX_PACKAGES or not all(PACKAGE.fullmatch(p) for p in packages):
        raise ValueError(f"Set cooldown-bypass-packages to 1 to {MAX_PACKAGES} lines of name@version.")
    return reason, packages


def write_summary(env, text):
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(single_line(summary), "a", encoding="utf-8") as output:
            output.write(text)


def bypass_record(env, title, lead, reason, packages, closing):
    """A warning annotation plus a job summary, both visible on the run page."""
    escaped = reason.replace("%", "%25")
    print(f"::warning title={title}::{lead} {', '.join(packages)}. Reason: {escaped}")
    actor = env.get("GITHUB_TRIGGERING_ACTOR") or env.get("GITHUB_ACTOR") or "unknown"
    listed = "".join(f"  - `{package}`\n" for package in packages)
    write_summary(env, f"### {title}\n\n- Started by: {actor}\n- Packages:\n{listed}- Reason: {reason}\n\n{closing}\n")


def request(env):
    """Run in a job before the gated one: the reviewer reads this while approving."""
    reason, packages = bypass_request(env)
    bypass_record(
        env, "Cloudsmith cooldown bypass requested", "A later job in this run waits for approval to install", reason, packages,
        "Approve the `cloudsmith-bypass` deployment only if these versions and this reason match the change. "
        "If this summary is missing, reject the deployment.",
    )


def service_slug(repository, prefix="ci-pull"):
    """Match ci_service_slugs in itsec/modules/cloudsmith_repositories/main.tf."""
    candidate = re.sub(r"[^a-z0-9]+", "-", f"{prefix}-{repository}".lower()).strip("-")
    if len(candidate) > 64:
        digest = hashlib.sha256(candidate.encode()).hexdigest()[:8]
        candidate = f"{candidate[:55].strip('-')}-{digest}"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", candidate):
        raise ValueError("Invalid Cloudsmith service slug.")
    return candidate


def single_line(value):
    if "\r" in value or "\n" in value:
        raise ValueError("Configuration values must be single-line.")
    return value


def poetry_source_variable(repository):
    # Poetry reads credentials for a source named "georgian-main" from
    # POETRY_HTTP_BASIC_GEORGIAN_MAIN_USERNAME and _PASSWORD.
    return "POETRY_HTTP_BASIC_" + repository.upper().replace("-", "_")


def http_json(url, headers, body=None):
    """GET, or POST a JSON body, and return (status, parsed JSON or None). No redirects are followed."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=NOTIFY_TIMEOUT) as response:
            status, raw = response.status, response.read(65536)
    except urllib.error.HTTPError as error:
        status, raw = error.code, b""
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def notify_slack(env):
    """Send the validated reason and versions to cloudsmith-alerts, authenticated by this job's OIDC token."""
    reason, packages = bypass_request(env)
    request_url = env.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    request_token = env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if not request_url or not request_token:
        raise RuntimeError("the job needs `id-token: write` permission")
    separator = "&" if "?" in request_url else "?"
    status, issued = http_json(
        f"{request_url}{separator}audience={urllib.parse.quote(ALERTS_AUDIENCE)}",
        {"Authorization": f"Bearer {request_token}", "Accept": "application/json"},
    )
    token = issued.get("value") if isinstance(issued, dict) else None
    if status != 200 or not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise RuntimeError(f"GitHub did not issue an OIDC token (HTTP {status})")
    print(f"::add-mask::{token}")
    body = {"reason": reason, "packages": packages, "repository": BYPASS_REPOSITORY}
    url = env.get("CLOUDSMITH_ALERTS_URL") or ALERTS_URL
    status, _ = http_json(url, {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, body)
    if status not in (200, 201):
        raise RuntimeError(f"cloudsmith-alerts answered HTTP {status}")


def notify(env):
    """Best effort: any failure is a warning, never a failed job. Messages never include the token."""
    try:
        notify_slack(env)
    except ValueError as error:
        print(f"::warning title=Cloudsmith bypass Slack notification::Not sent: {error}")
    except Exception as error:
        why = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f"::warning title=Cloudsmith bypass Slack notification::Not sent ({why}). "
              "Reviewers can still approve the deployment in GitHub.")
    else:
        print("Notified #cloudsmith-alerts of the bypass request.")


def glob_regex(pattern):
    """Translate a workflow-style glob (`**/` spans directories, `*` and `?` stay within one) to a regex."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def cache_patterns(text):
    """(includes, excludes) regexes from a newline list of globs; `!` excludes. Rejects anything outside the workspace."""
    includes, excludes = [], []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        negated = line.startswith("!")
        glob = line[1:] if negated else line
        glob = glob[2:] if glob.startswith("./") else glob
        if (not glob or glob.startswith("/") or "\\" in glob or ".." in glob.split("/")
                or any(ord(character) < 32 for character in glob)):
            raise ValueError("cache-dependency-path must list relative globs inside the workspace.")
        (excludes if negated else includes).append(glob_regex(glob))
    if len(includes) + len(excludes) > MAX_CACHE_PATTERNS or not includes:
        raise ValueError(f"cache-dependency-path must list 1 to {MAX_CACHE_PATTERNS} globs, at least one not starting with !.")
    return includes, excludes


def dependency_hash(workspace, text):
    """sha256 over the sorted relative paths and contents of the matching files, plus how many matched."""
    includes, excludes = cache_patterns(text)
    root = Path(workspace)
    matched = []
    for directory, names, files in os.walk(root, followlinks=False):
        relative = Path(directory).relative_to(root).as_posix()
        relative = "" if relative == "." else relative + "/"
        # Prune directories an exclude glob would drop entirely (and .git, node_modules).
        names[:] = sorted(
            name for name in names
            if name not in SKIPPED_DIRECTORIES and not any(e.fullmatch(f"{relative}{name}/x") for e in excludes)
        )
        for name in files:
            path = f"{relative}{name}"
            if any(i.fullmatch(path) for i in includes) and not any(e.fullmatch(path) for e in excludes):
                matched.append(path)
    digest = hashlib.sha256()
    count = 0
    for path in sorted(matched):
        full = root / path
        if full.is_symlink() or not full.is_file() or full.stat().st_size > MAX_HASHED_FILE:
            continue
        digest.update(path.encode() + b"\0" + hashlib.sha256(full.read_bytes()).digest())
        count += 1
    return digest.hexdigest()[:32], count


def cache_key(env, npm, python, workspace, patterns):
    """(restore prefix, full key, matched file count). The prefix drops only the lockfile hash."""
    suffix = env.get("CACHE_KEY_SUFFIX", "").strip()
    if not KEY_SUFFIX.fullmatch(suffix):
        raise ValueError("cache-key-suffix must be at most 64 characters of letters, digits, '.', '_' or '-'.")
    parts = [KEY_PREFIX, env.get("RUNNER_OS", ""), env.get("RUNNER_ARCH", ""), npm or "none", python or "none", suffix or "default"]
    if not all(KEY_PART.fullmatch(part) for part in parts):
        raise ValueError("Invalid cache key component.")
    digest, count = dependency_hash(workspace, patterns)
    prefix = "-".join(parts) + "-"
    return prefix, prefix + digest, count


def package_cache(env):
    value = env.get("PACKAGE_CACHE", "false") or "false"
    if value not in ("true", "false"):
        raise ValueError("package-cache must be true or false.")
    return value == "true"


def write_output(env, name, value):
    """Append a GITHUB_OUTPUT record; a multi-line value uses a delimiter no validated value can contain."""
    with open(single_line(env["GITHUB_OUTPUT"]), "a", encoding="utf-8") as output:
        if "\n" in value:
            output.write(f"{name}<<CLOUDSMITH_EOF\n{value}\nCLOUDSMITH_EOF\n")
        else:
            output.write(f"{name}={value}\n")


def identity(env):
    repository = env["GITHUB_REPOSITORY"].split("/", 1)[-1]
    # Cloudsmith trusts the ci-bypass- identity only for a token with the
    # cloudsmith-bypass environment claim, so a job outside that approved
    # environment fails at authentication.
    slug = service_slug(repository, "ci-bypass" if cooldown_bypass(env) else "ci-pull")
    with open(single_line(env["GITHUB_OUTPUT"]), "a", encoding="utf-8") as output:
        output.write(f"service-slug={slug}\n")


def configure(env):
    npm = env.get("NPM_REPOSITORY", "")
    python = env.get("PYTHON_REPOSITORY", "")
    if not npm and not python:
        raise ValueError("Set npm-repository or python-repository.")
    for repository in (npm, python):
        if repository and not SLUG.fullmatch(repository):
            raise ValueError("Invalid Cloudsmith repository slug.")

    caching = package_cache(env)

    bypass = cooldown_bypass(env)
    if bypass and env.get("COOLDOWN_BYPASS") == "auto":
        # The label is the visible switch; the bypass identity reads only
        # georgian-ci-bypass, so every configured client moves there.
        npm = BYPASS_REPOSITORY if npm else ""
        python = BYPASS_REPOSITORY if python else ""
    if bypass:
        # The bypass identity can read only georgian-ci-bypass. Naming it keeps
        # the bypass visible in the workflow diff.
        if any(repository and repository != BYPASS_REPOSITORY for repository in (npm, python)):
            raise ValueError(f"With cooldown-bypass, set each repository input to {BYPASS_REPOSITORY}.")
        reason, packages = bypass_request(env)

    if caching:
        # Validate everything before any file is written. The key names the final
        # repositories, so a bypass job (georgian-ci-bypass) never shares a cache
        # with normal jobs: packages the cooldown hides must not reach them.
        home = single_line(env["HOME"])
        workspace = single_line(env["GITHUB_WORKSPACE"])
        patterns = env.get("CACHE_DEPENDENCY_PATH", "").strip() or default_cache_dependency_path(npm, python)
        prefix, key, matched = cache_key(env, npm, python, workspace, patterns)
        single_line(env["GITHUB_OUTPUT"])

    token = env["CLOUDSMITH_API_KEY"]
    if not TOKEN.fullmatch(token):
        raise ValueError("Invalid Cloudsmith credential format.")
    config_dir = Path(single_line(env["RUNNER_TEMP"])) / "cloudsmith"
    environment_file = single_line(env["GITHUB_ENV"])

    if bypass:
        bypass_record(
            env, "Cloudsmith cooldown bypass", f"This approved job installs from {BYPASS_REPOSITORY}, skipping the cooldown, for",
            reason, packages, "Approver: see this run's deployment review for the `cloudsmith-bypass` environment.",
        )

    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    values = {}
    cache_dirs = []

    def cache_directory(name):
        """A fixed per-client directory, created now so actions/cache never fails on a missing path."""
        path = Path(home) / CACHE_ROOT / name
        path.mkdir(parents=True, exist_ok=True)
        cache_dirs.append(str(path))
        return str(path)

    def write_config(name, content):
        path = config_dir / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(content)
        return str(path)

    if npm:
        registry = f"https://npm.cloudsmith.io/{NAMESPACE}/{npm}/"
        npmrc = (
            f"registry={registry}\n"
            f"//npm.cloudsmith.io/{NAMESPACE}/{npm}/:_authToken=${{CLOUDSMITH_API_KEY}}\n"
            "always-auth=true\n"
        )
        if caching:
            # npm and pnpm both read this user config (that is how auth reaches both).
            # pnpm 8-10 take store-dir from it; pnpm 11 reads only auth and
            # registry from npmrc files and takes the store from
            # pnpm_config_store_dir instead, so set both.
            npm_cache, pnpm_store = cache_directory("npm"), cache_directory("pnpm-store")
            npmrc = f"{npmrc}cache={npm_cache}\nstore-dir={pnpm_store}\n"
            values["pnpm_config_store_dir"] = pnpm_store
            values["YARN_CACHE_FOLDER"] = cache_directory("yarn")
            values["BUN_INSTALL_CACHE_DIR"] = cache_directory("bun")
        values["NPM_CONFIG_USERCONFIG"] = write_config("npmrc", npmrc)
    if python:
        index = f"https://dl.cloudsmith.io/basic/{NAMESPACE}/{python}/python/simple/"
        values["NETRC"] = write_config(
            "netrc", f"machine dl.cloudsmith.io\nlogin token\npassword {token}\n"
        )
        poetry = poetry_source_variable(python)
        values.update({
            "PIP_INDEX_URL": index,
            "UV_INDEX_URL": index,
            "UV_INDEX_USERNAME": "token",
            "UV_INDEX_PASSWORD": token,
            "PIPENV_PYPI_MIRROR": index,
            # Poetry ignores the variables above. It only uses Cloudsmith when
            # pyproject.toml declares this repository as its primary source.
            f"{poetry}_USERNAME": "token",
            f"{poetry}_PASSWORD": token,
        })
        if caching:
            values.update({
                "PIP_CACHE_DIR": cache_directory("pip"),
                "UV_CACHE_DIR": cache_directory("uv"),
                "POETRY_CACHE_DIR": cache_directory("poetry"),
            })

    with open(environment_file, "a", encoding="utf-8") as output:
        # Slugs, credentials and paths were validated above. None can contain
        # CR/LF, so each assignment is exactly one environment line.
        output.writelines(f"{name}={value}\n" for name, value in values.items())

    if caching:
        if not matched:
            print("::notice title=Cloudsmith package cache::No dependency files matched cache-dependency-path, "
                  "so the cache key has no lockfile hash.")
        write_output(env, "cache-paths", "\n".join(cache_dirs))
        write_output(env, "cache-key", key)
        write_output(env, "cache-restore-key", prefix)


COMMANDS = {"identity": identity, "configure": configure, "request": request, "notify": notify}

if __name__ == "__main__":
    try:
        COMMANDS[sys.argv[1]](os.environ)
    except ValueError as error:
        # Messages name the input that failed, never its value.
        print(f"Cloudsmith setup failed: {error}", file=sys.stderr)
        sys.exit(1)
    except (KeyError, IndexError):
        print("Cloudsmith setup failed: invalid or missing input.", file=sys.stderr)
        sys.exit(1)
