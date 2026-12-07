import hashlib
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
import subprocess
import sys
import tempfile
import threading
import unittest

import yaml

ACTION_DIR = Path(__file__).resolve().parents[1] / ".github" / "actions" / "setup-cloudsmith"
SCRIPT = ACTION_DIR / "configure.py"
INDEX = "https://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/"
PACKAGES = "next@16.3.1\n@types/node@22.10.1\n"


def run(command, env):
    return subprocess.run(
        [sys.executable, str(SCRIPT), command],
        env={"PATH": os.environ.get("PATH", ""), **env},
        capture_output=True, text=True, check=False,
    )


class ConfigureTest(unittest.TestCase):
    def configure(self, npm="georgian-main", python="georgian-main",
                  token="test-token:with/punctuation", temp_suffix="runner temp",
                  bypass="false", reason="", packages=""):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        temp = root / temp_suffix
        env_file = root / "github_env"
        self.summary = root / "step_summary"
        result = run("configure", {
            "NPM_REPOSITORY": npm,
            "PYTHON_REPOSITORY": python,
            "CLOUDSMITH_API_KEY": token,
            "RUNNER_TEMP": str(temp),
            "GITHUB_ENV": str(env_file),
            "COOLDOWN_BYPASS": bypass,
            "COOLDOWN_BYPASS_REASON": reason,
            "COOLDOWN_BYPASS_PACKAGES": packages,
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_TRIGGERING_ACTOR": "octocat",
        })
        return temp, env_file, result

    def test_normal_package_configs_and_protected_files(self):
        for npm, python in (("georgian-main", ""), ("", "georgian-main"), ("georgian-main", "georgian-main")):
            with self.subTest(npm=npm, python=python):
                temp, env_file, result = self.configure(npm=npm, python=python)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout + result.stderr, "")
                exports = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
                config = temp / "cloudsmith"
                expected = {}
                if npm:
                    npmrc = config / "npmrc"
                    expected["NPM_CONFIG_USERCONFIG"] = str(npmrc)
                    self.assertIn("_authToken=${CLOUDSMITH_API_KEY}", npmrc.read_text())
                    self.assertEqual(npmrc.stat().st_mode & 0o777, 0o600)
                if python:
                    netrc = config / "netrc"
                    expected.update({
                        "NETRC": str(netrc),
                        "PIP_INDEX_URL": INDEX,
                        "UV_INDEX_URL": INDEX,
                        "UV_INDEX_USERNAME": "token",
                        "UV_INDEX_PASSWORD": "test-token:with/punctuation",
                        "PIPENV_PYPI_MIRROR": INDEX,
                        "POETRY_HTTP_BASIC_GEORGIAN_MAIN_USERNAME": "token",
                        "POETRY_HTTP_BASIC_GEORGIAN_MAIN_PASSWORD": "test-token:with/punctuation",
                    })
                    self.assertIn("password test-token:with/punctuation", netrc.read_text())
                    self.assertEqual(netrc.stat().st_mode & 0o777, 0o600)
                self.assertEqual(exports, expected)

    def test_requires_a_repository(self):
        _, env_file, result = self.configure(npm="", python="")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(env_file.exists())

    def test_rejects_repository_environment_injection(self):
        for separator in ("\n", "\r", "\r\n"):
            for field in ("npm", "python"):
                with self.subTest(separator=repr(separator), field=field):
                    temp, env_file, result = self.configure(**{field: f"georgian-main{separator}INJECTED=true"})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(env_file.exists())
                    self.assertFalse((temp / "cloudsmith").exists())

    def test_rejects_token_and_path_injection_without_disclosing_token(self):
        for separator in ("\n", "\r", "\r\n", " "):
            for field in ({"token": f"private-token{separator}INJECTED=true"},
                          {"temp_suffix": f"runner{separator}INJECTED=true"}):
                if separator == " " and "temp_suffix" in field:
                    continue  # spaces are valid in paths
                with self.subTest(separator=repr(separator), field=next(iter(field))):
                    temp, env_file, result = self.configure(**field)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(env_file.exists())
                    self.assertFalse((temp / "cloudsmith").exists())
                    self.assertNotIn("private-token", result.stdout + result.stderr)


    def test_bypass_uses_only_the_bypass_repository_and_warns(self):
        reason = "next 16.3.1 fixes CVE-2026-0001, released today (100% needed)"
        _, env_file, result = self.configure(npm="georgian-ci-bypass", python="georgian-ci-bypass",
                                             bypass="true", reason=reason, packages=PACKAGES)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::warning title=Cloudsmith cooldown bypass::", result.stdout)
        self.assertIn("Reason: next 16.3.1 fixes CVE-2026-0001, released today (100%25 needed)", result.stdout)
        summary = self.summary.read_text()
        self.assertIn("Started by: octocat", summary)
        self.assertIn("  - `next@16.3.1`\n  - `@types/node@22.10.1`\n", summary)
        self.assertIn("next@16.3.1, @types/node@22.10.1. Reason:", result.stdout)
        self.assertIn(f"Reason: {reason}", summary)
        self.assertIn("PIP_INDEX_URL=https://dl.cloudsmith.io/basic/georgian/georgian-ci-bypass/python/simple/",
                      env_file.read_text())
        for npm, python in (("georgian-main", ""), ("", "georgian-main"), ("georgian-ci-bypass", "georgian-rnd")):
            with self.subTest(npm=npm, python=python):
                temp, env_file, result = self.configure(npm=npm, python=python, bypass="true", reason=reason,
                                                        packages=PACKAGES)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("georgian-ci-bypass", result.stderr)
                self.assertFalse(env_file.exists())
                self.assertFalse((temp / "cloudsmith").exists())

    def test_bypass_requires_a_single_line_reason(self):
        for reason in ("", "   ", "first line\nINJECTED=1", "first line\r", "x" * 301):
            with self.subTest(reason=reason[:20]):
                temp, env_file, result = self.configure(npm="georgian-ci-bypass", python="",
                                                        bypass="true", reason=reason, packages=PACKAGES)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cooldown-bypass-reason", result.stderr)
                self.assertNotIn("::warning", result.stdout)
                self.assertFalse(env_file.exists())
                self.assertFalse(self.summary.exists())
                self.assertFalse((temp / "cloudsmith").exists())

    def test_bypass_requires_exact_package_versions(self):
        for packages in ("", "next", "next@", "next@16 extra", "next@16.3.1\r", "`next`@1",
                         "next@1\nINJECTED=1 x", "\n".join(f"p{i}@1" for i in range(21))):
            with self.subTest(packages=packages[:20]):
                temp, env_file, result = self.configure(npm="georgian-ci-bypass", python="", bypass="true",
                                                        reason="needed", packages=packages)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cooldown-bypass-packages", result.stderr)
                self.assertFalse(env_file.exists())
                self.assertFalse(self.summary.exists())

    def test_reason_is_ignored_without_bypass(self):
        _, _, result = self.configure(reason="not used")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.summary.exists())


class RequestTest(unittest.TestCase):
    def request(self, reason, packages):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        summary = root / "step_summary"
        result = run("request", {"COOLDOWN_BYPASS_REASON": reason, "COOLDOWN_BYPASS_PACKAGES": packages,
                                 "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_TRIGGERING_ACTOR": "octocat"})
        return result, summary

    def test_shows_reason_and_versions_before_approval(self):
        result, summary = self.request("next 16.3.1 fixes CVE-2026-0001 (100% needed)", PACKAGES)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::warning title=Cloudsmith cooldown bypass requested::", result.stdout)
        self.assertIn("next@16.3.1, @types/node@22.10.1. Reason: next 16.3.1 fixes CVE-2026-0001 (100%25 needed)",
                      result.stdout)
        text = summary.read_text()
        self.assertIn("### Cloudsmith cooldown bypass requested", text)
        self.assertIn("  - `next@16.3.1`\n", text)
        self.assertIn("If this summary is missing, reject the deployment.", text)

    def test_rejects_bad_requests_without_output(self):
        for reason, packages in (("", PACKAGES), ("why", ""), ("why\nINJECTED=1", PACKAGES), ("why", "a b@1")):
            with self.subTest(reason=reason, packages=packages[:15]):
                result, summary = self.request(reason, packages)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertFalse(summary.exists())


class FakeServer:
    """Plays both the OIDC token endpoint (GET /token) and cloudsmith-alerts (POST /bypass-requests)."""

    OIDC = "header.payload.signature"

    def __init__(self, token_status=200, alerts_status=201, alerts_redirect=False):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, status, body=b"", headers=()):
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.requests.append(("GET", self.path, dict(self.headers), None))
                body = json.dumps({"value": outer.OIDC}).encode()
                self.respond(token_status, body if token_status == 200 else b"")

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                outer.requests.append(("POST", self.path, dict(self.headers), body))
                if alerts_redirect:
                    location = f"http://127.0.0.1:{outer.port}/elsewhere"
                    self.respond(302, headers=[("Location", location)])
                else:
                    self.respond(alerts_status, b"{}")

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class NotifyTest(unittest.TestCase):
    def server(self, **options):
        server = FakeServer(**options)
        self.addCleanup(server.close)
        return server

    def notify(self, server=None, reason="next 16.3.1 fixes CVE-2026-0001", packages=PACKAGES, oidc=True):
        server = server or self.server()
        env = {"COOLDOWN_BYPASS_REASON": reason, "COOLDOWN_BYPASS_PACKAGES": packages,
               "CLOUDSMITH_ALERTS_URL": f"http://127.0.0.1:{server.port}/bypass-requests"}
        if oidc:
            env["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"http://127.0.0.1:{server.port}/token?api-version=2.0"
            env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "runner-request-token"
        return server, run("notify", env)

    def assert_warns_and_succeeds(self, result, *needles):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::warning title=Cloudsmith bypass Slack notification::", result.stdout)
        for needle in needles:
            self.assertIn(needle, result.stdout)
        warnings = [line for line in result.stdout.splitlines() if not line.startswith("::add-mask::")]
        self.assertNotIn(FakeServer.OIDC, "\n".join(warnings))
        self.assertNotIn("runner-request-token", result.stdout + result.stderr)

    def test_posts_reason_and_packages_with_an_audience_scoped_token(self):
        server, result = self.notify()
        self.assertEqual(result.returncode, 0, result.stderr)
        token_request, post = server.requests
        self.assertIn("api-version=2.0&audience=cloudsmith-alerts-bypass", token_request[1])
        self.assertEqual(token_request[2]["Authorization"], "Bearer runner-request-token")
        self.assertEqual(post[1], "/bypass-requests")
        self.assertEqual(post[2]["Authorization"], f"Bearer {FakeServer.OIDC}")
        self.assertEqual(post[3], {"reason": "next 16.3.1 fixes CVE-2026-0001",
                                   "packages": ["next@16.3.1", "@types/node@22.10.1"],
                                   "repository": "georgian-ci-bypass"})
        self.assertIn(f"::add-mask::{FakeServer.OIDC}", result.stdout)
        self.assertNotIn("::warning", result.stdout)

    def test_alerts_failures_only_warn(self):
        for status in (404, 500):
            with self.subTest(status=status):
                _, result = self.notify(self.server(alerts_status=status))
                self.assert_warns_and_succeeds(result, f"HTTP {status}", "approve the deployment in GitHub")

    def test_a_redirect_is_not_followed(self):
        server = self.server(alerts_redirect=True)
        _, result = self.notify(server)
        self.assert_warns_and_succeeds(result, "HTTP 302")
        self.assertEqual([request[0] for request in server.requests], ["GET", "POST"])

    def test_unreachable_alerts_service_only_warns(self):
        server = FakeServer()
        port = server.port
        server.close()
        result = run("notify", {
            "ACTIONS_ID_TOKEN_REQUEST_URL": f"http://127.0.0.1:{port}/token",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "runner-request-token",
            "COOLDOWN_BYPASS_REASON": "why", "COOLDOWN_BYPASS_PACKAGES": PACKAGES,
            "CLOUDSMITH_ALERTS_URL": f"http://127.0.0.1:{port}/bypass-requests",
        })
        self.assert_warns_and_succeeds(result)

    def test_token_failure_only_warns_and_posts_nothing(self):
        server = self.server(token_status=403)
        _, result = self.notify(server)
        self.assert_warns_and_succeeds(result, "did not issue an OIDC token")
        self.assertEqual([request[0] for request in server.requests], ["GET"])

    def test_missing_id_token_permission_only_warns(self):
        server, result = self.notify(oidc=False)
        self.assert_warns_and_succeeds(result, "id-token: write")
        self.assertEqual(server.requests, [])

    def test_invalid_input_only_warns_and_posts_nothing(self):
        for reason, packages in (("", PACKAGES), ("why", ""), ("why\nINJECTED=1", PACKAGES), ("why", "a b@1")):
            with self.subTest(reason=reason, packages=packages[:15]):
                server, result = self.notify(reason=reason, packages=packages)
                self.assert_warns_and_succeeds(result)
                self.assertEqual(server.requests, [])


class IdentityTest(unittest.TestCase):
    def slug(self, repository, bypass=None):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "github_output"
            env = {"GITHUB_REPOSITORY": repository, "GITHUB_OUTPUT": str(output)}
            if bypass is not None:
                env["COOLDOWN_BYPASS"] = bypass
            result = run("identity", env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return output.read_text()

    def test_selects_pull_or_bypass_identity(self):
        self.assertEqual(self.slug("georgian-io/Supa_DBA", "false"), "service-slug=ci-pull-supa-dba\n")
        self.assertEqual(self.slug("georgian-io/Supa_DBA", "true"), "service-slug=ci-bypass-supa-dba\n")
        candidate = "ci-bypass-" + "a" * 80
        digest = hashlib.sha256(candidate.encode()).hexdigest()[:8]
        self.assertEqual(self.slug("georgian-io/" + "a" * 80, "true"), f"service-slug={candidate[:55]}-{digest}\n")

    def test_rejects_other_bypass_values(self):
        for value in ("", "yes", "TRUE", "true\nINJECTED=1"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as root:
                output = Path(root) / "github_output"
                result = run("identity", {"GITHUB_REPOSITORY": "georgian-io/supa-dba",
                                          "GITHUB_OUTPUT": str(output), "COOLDOWN_BYPASS": value})
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(output.exists())

    def test_matches_terraform_service_names(self):
        # Expected values follow ci_service_slugs in the itsec cloudsmith_repositories module.
        self.assertEqual(self.slug("georgian-io/supa-dba"), "service-slug=ci-pull-supa-dba\n")
        self.assertEqual(self.slug("georgian-io/Terraform_Infra"), "service-slug=ci-pull-terraform-infra\n")
        self.assertEqual(
            self.slug("georgian-io/A-Very_Long.Repository-Name-That-Keeps-Going-And-Going-Past-The-Limit"),
            "service-slug=ci-pull-a-very-long-repository-name-that-keeps-going-an-5d8022cf\n",
        )


class PackageCacheTest(unittest.TestCase):
    def configure(self, npm="georgian-main", python="georgian-main", files=None, extra=None, enable="true"):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        workspace = root / "workspace"
        workspace.mkdir()
        for name, content in (files if files is not None else {"package-lock.json": "{}"}).items():
            target = workspace / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        self.home = root / "home dir"
        self.out = root / "github_output"
        self.env_file = root / "github_env"
        self.temp = root / "temp"
        env = {
            "NPM_REPOSITORY": npm, "PYTHON_REPOSITORY": python,
            "CLOUDSMITH_API_KEY": "test-token", "RUNNER_TEMP": str(self.temp),
            "GITHUB_ENV": str(self.env_file), "GITHUB_OUTPUT": str(self.out),
            "GITHUB_WORKSPACE": str(workspace), "HOME": str(self.home),
            "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64",
        }
        if enable is not None:
            env["PACKAGE_CACHE"] = enable
        env.update(extra or {})
        self.workspace = workspace
        return run("configure", env)

    def exports(self):
        return dict(line.split("=", 1) for line in self.env_file.read_text().splitlines())

    def outputs(self):
        text = self.out.read_text()
        paths = text.split("cache-paths<<CLOUDSMITH_EOF\n", 1)[1].split("\nCLOUDSMITH_EOF\n", 1)[0].split("\n")
        rest = text.replace("cache-paths<<CLOUDSMITH_EOF\n" + "\n".join(paths) + "\nCLOUDSMITH_EOF\n", "")
        values = dict(line.split("=", 1) for line in rest.splitlines())
        return paths, values["cache-key"], values["cache-restore-key"]

    def cache_root(self):
        return self.home / ".cache" / "cloudsmith-ci"

    def test_off_by_default_changes_nothing(self):
        for enable in (None, "", "false"):
            with self.subTest(enable=enable):
                result = self.configure(enable=enable)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout + result.stderr, "")
                self.assertEqual(set(self.exports()), {
                    "NPM_CONFIG_USERCONFIG", "NETRC", "PIP_INDEX_URL", "UV_INDEX_URL", "UV_INDEX_USERNAME",
                    "UV_INDEX_PASSWORD", "PIPENV_PYPI_MIRROR", "POETRY_HTTP_BASIC_GEORGIAN_MAIN_USERNAME",
                    "POETRY_HTTP_BASIC_GEORGIAN_MAIN_PASSWORD",
                })
                self.assertEqual(
                    (self.temp / "cloudsmith" / "npmrc").read_text(),
                    "registry=https://npm.cloudsmith.io/georgian/georgian-main/\n"
                    "//npm.cloudsmith.io/georgian/georgian-main/:_authToken=${CLOUDSMITH_API_KEY}\n"
                    "always-auth=true\n",
                )
                self.assertFalse(self.out.exists())
                self.assertFalse(self.cache_root().exists())

    def test_npm_only(self):
        result = self.configure(python="")
        self.assertEqual(result.returncode, 0, result.stderr)
        root = self.cache_root()
        exports = self.exports()
        self.assertEqual(exports["YARN_CACHE_FOLDER"], str(root / "yarn"))
        self.assertEqual(exports["BUN_INSTALL_CACHE_DIR"], str(root / "bun"))
        # pnpm 11 ignores store-dir in npmrc files and reads this instead.
        self.assertEqual(exports["pnpm_config_store_dir"], str(root / "pnpm-store"))
        self.assertNotIn("PIP_CACHE_DIR", exports)
        npmrc = (self.temp / "cloudsmith" / "npmrc").read_text()
        self.assertIn(f"\ncache={root / 'npm'}\n", npmrc)
        self.assertIn(f"\nstore-dir={root / 'pnpm-store'}\n", npmrc)
        self.assertIn("_authToken=${CLOUDSMITH_API_KEY}", npmrc)
        self.assertEqual((self.temp / "cloudsmith" / "npmrc").stat().st_mode & 0o777, 0o600)
        paths, key, prefix = self.outputs()
        self.assertEqual(paths, [str(root / name) for name in ("npm", "pnpm-store", "yarn", "bun")])
        self.assertTrue(all(Path(path).is_dir() for path in paths))
        self.assertTrue(key.startswith("cloudsmith-v1-Linux-X64-georgian-main-none-default-"))

    def test_python_only(self):
        result = self.configure(npm="")
        self.assertEqual(result.returncode, 0, result.stderr)
        root = self.cache_root()
        exports = self.exports()
        self.assertEqual(exports["PIP_CACHE_DIR"], str(root / "pip"))
        self.assertEqual(exports["UV_CACHE_DIR"], str(root / "uv"))
        self.assertEqual(exports["POETRY_CACHE_DIR"], str(root / "poetry"))
        self.assertNotIn("YARN_CACHE_FOLDER", exports)
        self.assertNotIn("NPM_CONFIG_USERCONFIG", exports)
        paths, key, _ = self.outputs()
        self.assertEqual(paths, [str(root / name) for name in ("pip", "uv", "poetry")])
        self.assertTrue(all(Path(path).is_dir() for path in paths))
        self.assertTrue(key.startswith("cloudsmith-v1-Linux-X64-none-georgian-main-default-"))

    def test_both_ecosystems(self):
        result = self.configure()
        self.assertEqual(result.returncode, 0, result.stderr)
        paths, key, prefix = self.outputs()
        self.assertEqual(len(paths), 7)
        self.assertEqual(self.exports()["UV_CACHE_DIR"], str(self.cache_root() / "uv"))
        self.assertIn("store-dir=", (self.temp / "cloudsmith" / "npmrc").read_text())
        self.assertEqual(prefix, "cloudsmith-v1-Linux-X64-georgian-main-georgian-main-default-")
        self.assertTrue(key.startswith(prefix))

    def test_key_is_stable_and_follows_lockfile_changes(self):
        files = {"package-lock.json": "{}", "services/api/uv.lock": "a", "package.json": "{}"}
        self.configure(files=files)
        first = self.outputs()[1:]
        self.configure(files=files)
        self.assertEqual(self.outputs()[1:], first)
        self.configure(files={**files, "services/api/uv.lock": "b"})
        changed = self.outputs()[1:]
        self.assertNotEqual(changed[0], first[0])
        # Only the hash changes, so the restore prefix still finds the previous cache.
        self.assertEqual(changed[1], first[1])
        self.assertTrue(changed[0].startswith(changed[1]))

    def test_node_modules_and_unrelated_files_are_not_hashed(self):
        files = {"package-lock.json": "{}", "src/index.js": "1"}
        self.configure(files=files)
        first = self.outputs()[1]
        self.configure(files={**files, "src/index.js": "2", "node_modules/x/package.json": "{}"})
        self.assertEqual(self.outputs()[1], first)

    def test_polyglot_repo_does_not_cross_bust_ecosystem_caches(self):
        files = {
            "services/ui/package.json": '{"version":"1.0.0"}',
            "services/ui/pnpm-lock.yaml": "lockfileVersion: '9.0'",
            "pyproject.toml": '[project]\nname = "app"\n',
            "uv.lock": "version = 1\n",
        }
        # Python-only job ignores npm manifest/lockfile changes.
        self.configure(npm="", python="georgian-main", files=files)
        py_first = self.outputs()[1]
        self.configure(
            npm="",
            python="georgian-main",
            files={**files, "services/ui/package.json": '{"version":"2.0.0"}', "services/ui/pnpm-lock.yaml": "v2"},
        )
        self.assertEqual(self.outputs()[1], py_first)
        self.configure(npm="", python="georgian-main", files={**files, "uv.lock": "version = 2\n"})
        self.assertNotEqual(self.outputs()[1], py_first)

        # npm-only job ignores Python manifest/lockfile changes.
        self.configure(npm="georgian-main", python="", files=files)
        npm_first = self.outputs()[1]
        self.configure(
            npm="georgian-main",
            python="",
            files={**files, "uv.lock": "version = 2\n", "pyproject.toml": '[project]\nname = "app2"\n'},
        )
        self.assertEqual(self.outputs()[1], npm_first)
        self.configure(npm="georgian-main", python="", files={**files, "services/ui/pnpm-lock.yaml": "v2"})
        self.assertNotEqual(self.outputs()[1], npm_first)

    def test_custom_dependency_path_and_suffix(self):
        files = {"a/lock": "1", "b/lock": "1", "package-lock.json": "{}"}
        self.configure(files=files, extra={"CACHE_DEPENDENCY_PATH": "a/lock\n\n!b/**\n", "CACHE_KEY_SUFFIX": "web"})
        first = self.outputs()[1:]
        self.assertTrue(first[1].endswith("-web-"))
        self.configure(files={**files, "b/lock": "2", "package-lock.json": "x"},
                       extra={"CACHE_DEPENDENCY_PATH": "a/lock\n\n!b/**\n", "CACHE_KEY_SUFFIX": "web"})
        self.assertEqual(self.outputs()[1:], first)
        self.configure(files={**files, "a/lock": "2"},
                       extra={"CACHE_DEPENDENCY_PATH": "a/lock\n\n!b/**\n", "CACHE_KEY_SUFFIX": "web"})
        self.assertNotEqual(self.outputs()[1], first[0])

    def test_no_matching_files_still_produces_a_key_and_a_notice(self):
        result = self.configure(files={})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::notice", result.stdout)
        self.assertTrue(self.outputs()[1].startswith(self.outputs()[2]))

    def test_bypass_jobs_never_share_a_cache_with_normal_jobs(self):
        self.configure(python="")
        normal = self.outputs()[2]
        reason = "next 16.3.1 fixes CVE-2026-0001"
        result = self.configure(npm="georgian-ci-bypass", python="", extra={
            "COOLDOWN_BYPASS": "true", "COOLDOWN_BYPASS_REASON": reason, "COOLDOWN_BYPASS_PACKAGES": PACKAGES})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.outputs()[2], normal)
        self.assertIn("georgian-ci-bypass", self.outputs()[2])

    def test_rejects_invalid_values_without_writing_anything(self):
        cases = [
            {"enable": "yes"}, {"enable": "TRUE"}, {"enable": "true\nINJECTED=1"},
            {"extra": {"CACHE_KEY_SUFFIX": "a b"}}, {"extra": {"CACHE_KEY_SUFFIX": "x\nINJECTED=1"}},
            {"extra": {"CACHE_KEY_SUFFIX": "x" * 65}},
            {"extra": {"CACHE_DEPENDENCY_PATH": "/etc/passwd"}}, {"extra": {"CACHE_DEPENDENCY_PATH": "../x"}},
            {"extra": {"CACHE_DEPENDENCY_PATH": "!**/node_modules/**"}},
            {"extra": {"CACHE_DEPENDENCY_PATH": "\n".join(f"f{i}" for i in range(51))}},
        ]
        for case in cases:
            with self.subTest(case=str(case)[:60]):
                result = self.configure(**case)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.env_file.exists())
                self.assertFalse(self.out.exists())
                self.assertFalse((self.temp / "cloudsmith").exists())
                self.assertFalse(self.cache_root().exists())
                self.assertNotIn("INJECTED", result.stdout + result.stderr)
                self.assertNotIn("test-token", result.stdout + result.stderr)

    def test_action_wires_the_cache_step_and_inputs(self):
        action = yaml.safe_load((ACTION_DIR / "action.yml").read_text())
        self.assertEqual(action["inputs"]["package-cache"]["default"], "false")
        self.assertEqual(action["inputs"]["cache-key-suffix"]["default"], "")
        self.assertEqual(action["inputs"]["cache-dependency-path"]["default"], "")
        self.assertIn("cache-hit", action["outputs"])
        configure, cache = [step for step in action["runs"]["steps"] if step.get("id") in ("configure", "package-cache")]
        self.assertEqual(configure["env"]["PACKAGE_CACHE"], "${{ inputs.package-cache }}")
        self.assertEqual(cache["if"], "inputs.package-cache == 'true'")
        self.assertRegex(cache["uses"], r"^actions/cache@[0-9a-f]{40}$")
        self.assertEqual(cache["with"]["path"], "${{ steps.configure.outputs.cache-paths }}")
        self.assertEqual(cache["with"]["restore-keys"].strip(), "${{ steps.configure.outputs.cache-restore-key }}")


class ActionTest(unittest.TestCase):
    def test_request_action_runs_the_request_command(self):
        action = yaml.safe_load((ACTION_DIR.parent / "cloudsmith-bypass-request" / "action.yml").read_text())
        steps = action["runs"]["steps"]
        self.assertEqual([step["run"] for step in steps], [
            'python3 "$GITHUB_ACTION_PATH/../setup-cloudsmith/configure.py" request',
            'python3 "$GITHUB_ACTION_PATH/../setup-cloudsmith/configure.py" notify',
        ])
        self.assertTrue(all("${{" not in step["run"] for step in steps))

    def test_notify_step_is_optional_and_needs_no_secrets(self):
        action = yaml.safe_load((ACTION_DIR.parent / "cloudsmith-bypass-request" / "action.yml").read_text())
        self.assertEqual(action["inputs"]["notify"]["default"], "true")
        self.assertFalse(action["inputs"]["notify"]["required"])
        request, notify = action["runs"]["steps"]
        self.assertNotIn("if", request)
        self.assertEqual(notify["if"], "inputs.notify == 'true'")
        self.assertNotIn("secrets.", json.dumps(action["runs"]))

    def test_run_steps_call_the_script(self):
        steps = yaml.safe_load((ACTION_DIR / "action.yml").read_text())["runs"]["steps"]
        runs = [step["run"] for step in steps if "run" in step]
        self.assertEqual(runs, [
            'python3 "$GITHUB_ACTION_PATH/configure.py" identity',
            'python3 "$GITHUB_ACTION_PATH/configure.py" configure',
        ])


if __name__ == "__main__":
    unittest.main()


BODY = """Fixes the build.

### Cloudsmith bypass
Reason: next 16.3.1 fixes CVE-2026-0001 and is still in the cooldown
- next@16.3.1
- `@types/node@22.10.1`

### Testing
- npm test
"""


class AutoModeTest(unittest.TestCase):
    def event(self, root, labels, body=BODY):
        path = Path(root) / "event.json"
        path.write_text(json.dumps({"pull_request": {
            "labels": [{"name": name} for name in labels], "body": body}}))
        return str(path)

    def configure(self, labels, body=BODY, npm="georgian-main", python="georgian-main"):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env_file = root / "github_env"
        result = run("configure", {
            "NPM_REPOSITORY": npm, "PYTHON_REPOSITORY": python,
            "CLOUDSMITH_API_KEY": "test-token", "RUNNER_TEMP": str(root / "temp"),
            "GITHUB_ENV": str(env_file), "COOLDOWN_BYPASS": "auto",
            "GITHUB_EVENT_PATH": self.event(root, labels, body),
            "GITHUB_STEP_SUMMARY": str(root / "summary"), "GITHUB_TRIGGERING_ACTOR": "octocat",
        })
        return env_file, result

    def test_label_switches_to_the_bypass_repository_with_the_description_request(self):
        env_file, result = self.configure(["bug", "cloudsmith-bypass"])
        self.assertEqual(result.returncode, 0, result.stderr)
        env = env_file.read_text()
        self.assertIn("georgian-ci-bypass/python/simple/", env)
        self.assertNotIn("georgian-main", env)
        self.assertIn("next@16.3.1, @types/node@22.10.1. Reason: next 16.3.1 fixes CVE-2026-0001", result.stdout)

    def test_without_the_label_the_job_is_normal(self):
        env_file, result = self.configure(["bug"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("georgian-main/python/simple/", env_file.read_text())
        self.assertNotIn("::warning", result.stdout)

    def test_label_without_a_description_section_fails(self):
        env_file, result = self.configure(["cloudsmith-bypass"], body="No section here.")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cooldown-bypass-reason", result.stderr)
        self.assertFalse(env_file.exists())

    def test_identity_follows_the_label(self):
        for labels, prefix in ((["cloudsmith-bypass"], "ci-bypass-"), ([], "ci-pull-")):
            with self.subTest(labels=labels), tempfile.TemporaryDirectory() as root:
                output = Path(root) / "out"
                result = run("identity", {"GITHUB_REPOSITORY": "georgian-io/app", "GITHUB_OUTPUT": str(output),
                                          "COOLDOWN_BYPASS": "auto", "GITHUB_EVENT_PATH": self.event(root, labels)})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output.read_text(), f"service-slug={prefix}app\n")

    def test_request_reads_the_description_when_inputs_are_empty(self):
        with tempfile.TemporaryDirectory() as root:
            result = run("request", {"GITHUB_EVENT_PATH": self.event(root, ["cloudsmith-bypass"]),
                                     "GITHUB_STEP_SUMMARY": str(Path(root) / "summary")})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("next@16.3.1, @types/node@22.10.1", result.stdout)
