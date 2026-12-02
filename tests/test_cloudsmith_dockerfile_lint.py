#!/usr/bin/env python3
"""Tests for the Dockerfile scan of the Cloudsmith CI lint (CS201-CS203)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1] / ".github" / "actions" / "cloudsmith-ci-lint"
SCRIPT = ACTION / "cloudsmith_ci_lint.py"
sys.path.insert(0, str(ACTION))

import dockerfile_lint  # noqa: E402

PYTHON_INDEX = "https://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/"
NPM_REGISTRY = "https://npm.cloudsmith.io/georgian/georgian-main/"


def dedent(text: str) -> str:
    return textwrap.dedent(text).lstrip("\n")


def codes(stdout: str) -> list[str]:
    return re.findall(r"^\S+: (CS2\d+):", stdout, re.MULTILINE)


class DockerfileLintTest(unittest.TestCase):
    def lint(
        self,
        dockerfile: str,
        name: str = "Dockerfile",
        mode: str = "warn",
        args: tuple[str, ...] = (),
        files: dict[str, str] | None = None,
        json_output: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as root:
            Path(root, name).parent.mkdir(parents=True, exist_ok=True)
            Path(root, name).write_text(dedent(dockerfile))
            for path, content in (files or {}).items():
                Path(root, path).parent.mkdir(parents=True, exist_ok=True)
                Path(root, path).write_text(content)
            command = [sys.executable, str(SCRIPT), "--root", root, "--no-render", *args]
            if mode != "warn":
                command += ["--docker-mode", mode]
            if json_output:
                command += ["--json", f"{root}/findings.json"]
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if json_output:
                result.records = json.loads(Path(root, "findings.json").read_text())
            return result

    def assert_codes(self, result: subprocess.CompletedProcess[str], expected: list[str]) -> None:
        self.assertEqual(codes(result.stdout), expected, result.stdout)

    # CS201: installs without Cloudsmith ---------------------------------

    def test_reports_install_commands_without_cloudsmith(self) -> None:
        commands = [
            "pip install -r requirements.txt",
            "pip3 install flask",
            "python -m pip install --upgrade pip",
            "uv sync --frozen",
            "uv pip install -r requirements.txt",
            "poetry install --no-root",
            "pipenv install --deploy",
            "npm ci",
            "npm install -g openclaw@1.2.3",
            "pnpm install --frozen-lockfile",
            "yarn install --immutable",
            "yarn",
        ]
        for command in commands:
            with self.subTest(command=command):
                result = self.lint(f"FROM python:3.12-slim\nRUN {command}\n")

                self.assertEqual(result.returncode, 0, result.stdout)
                self.assert_codes(result, ["CS201"])

    def test_message_names_file_line_and_fix(self) -> None:
        result = self.lint("FROM node:22\nWORKDIR /app\nRUN npm ci\n", json_output=True)

        out = result.stdout
        self.assertIn("Dockerfile:3: CS201: This Dockerfile RUN installs npm packages without Cloudsmith", out)
        self.assertIn("::warning file=Dockerfile,line=3,title=Cloudsmith Dockerfile lint CS201::", out)
        self.assertIn("Command: npm ci", out)
        self.assertIn("--mount=type=secret,id=cloudsmith_npmrc", out)
        self.assertIn(f"NPM_CONFIG_REGISTRY={NPM_REGISTRY} npm ci", out)
        self.assertIn("Never pass the token with --build-arg", out)
        self.assertIn("Docs: docs/cloudsmith-ci.md#dockerfile-builds", out)
        self.assertIn("Cloudsmith Dockerfile lint found 1 issue(s) in 1 Dockerfile(s).", out)
        record = next(item for item in result.records if item["code"] == "CS201")
        self.assertEqual(record["line"], 3)
        self.assertEqual(record["command"], "npm ci")
        self.assertTrue(record["fingerprint"])

    def test_python_fix_uses_the_netrc_secret_and_the_index(self) -> None:
        result = self.lint("FROM python:3.12\nRUN uv sync --frozen\n")

        self.assertIn("--mount=type=secret,id=cloudsmith_netrc,target=/root/.netrc", result.stdout)
        self.assertIn(f"UV_INDEX_URL={PYTHON_INDEX}", result.stdout)

    def test_ignores_operating_system_package_managers(self) -> None:
        dockerfile = """
            FROM debian:12
            RUN apt-get update && apt-get install -y --no-install-recommends python3-pip nodejs npm
            RUN apk add --no-cache git
            RUN yum install -y gcc && dnf install -y make
            RUN dpkg -i package.deb && rm -rf /var/lib/apt/lists/*
        """

        result = self.lint(dockerfile)

        self.assert_codes(result, [])
        self.assertIn("Cloudsmith Dockerfile lint found no issues in 1 Dockerfile(s).", result.stdout)

    def test_ignores_commands_that_only_mention_installs(self) -> None:
        dockerfile = """
            FROM node:22
            # RUN npm ci
            RUN echo "npm ci" && npm run build && pip list && npm publish
            LABEL note="pip install later"
        """

        self.assert_codes(self.lint(dockerfile), [])

    def test_finds_install_after_an_apt_chain_in_one_run(self) -> None:
        dockerfile = """
            FROM python:3.12
            RUN apt-get update \\
                && apt-get install -y git \\
                # a comment inside the continuation
                && pip install -r requirements.txt \\
                && rm -rf /var/lib/apt/lists/*
        """

        result = self.lint(dockerfile)

        self.assert_codes(result, ["CS201"])
        self.assertIn("Dockerfile:2: CS201", result.stdout)
        self.assertIn("Command: pip install -r requirements.txt", result.stdout)

    def test_reports_each_run_with_an_install(self) -> None:
        dockerfile = """
            FROM node:22
            RUN npm ci
            RUN pip install uv
        """

        result = self.lint(dockerfile)

        self.assert_codes(result, ["CS201", "CS201"])

    def test_reports_installs_in_heredoc_run(self) -> None:
        dockerfile = """
            FROM python:3.12
            RUN <<EOF
            set -e
            pip install -r requirements.txt
            EOF
        """

        self.assert_codes(self.lint(dockerfile), ["CS201"])

    def test_accepts_secret_mount_with_index(self) -> None:
        dockerfile = f"""
            FROM python:3.12
            RUN --mount=type=secret,id=cloudsmith_netrc,target=/root/.netrc \\
                PIP_INDEX_URL={PYTHON_INDEX} \\
                pip install -r requirements.txt
        """

        self.assert_codes(self.lint(dockerfile), [])

    def test_accepts_npm_secret_mount(self) -> None:
        dockerfile = f"""
            FROM node:22
            RUN --mount=type=secret,id=cloudsmith_npmrc,target=/root/.npmrc \\
                --mount=type=secret,id=cloudsmith_api_key,env=CLOUDSMITH_API_KEY \\
                NPM_CONFIG_REGISTRY={NPM_REGISTRY} npm ci
        """

        self.assert_codes(self.lint(dockerfile), [])

    def test_accepts_registry_environment_variables(self) -> None:
        cases = {
            "python": (f"ENV PIP_INDEX_URL={PYTHON_INDEX}", "pip install flask"),
            "uv": (f"ENV UV_INDEX_URL={PYTHON_INDEX}", "uv sync"),
            "uv default": (f"ENV UV_DEFAULT_INDEX={PYTHON_INDEX}", "uv sync"),
            "npm": (f"ENV NPM_CONFIG_REGISTRY={NPM_REGISTRY}", "npm ci"),
            "arg": ("ARG PIP_INDEX_URL", "pip install flask"),
            "named uv index": (
                "ARG UV_INDEX_GEORGIAN_MAIN_USERNAME=token",
                "UV_INDEX_GEORGIAN_MAIN_USERNAME=token UV_INDEX_GEORGIAN_MAIN_PASSWORD=$(cat /run/secrets/t) uv sync",
            ),
        }
        for label, (setting, command) in cases.items():
            with self.subTest(label):
                self.assert_codes(self.lint(f"FROM python:3.12\n{setting}\nRUN {command}\n"), [])

    def test_accepts_inline_index_option_and_registry_flag(self) -> None:
        for command in (
            f"pip install --index-url {PYTHON_INDEX} flask",
            f"npm ci --registry={NPM_REGISTRY}",
            f"npm config set registry {NPM_REGISTRY} && npm ci",
        ):
            with self.subTest(command=command):
                self.assert_codes(self.lint(f"FROM node:22\nRUN {command}\n"), [])

    def test_registry_for_the_wrong_ecosystem_does_not_count(self) -> None:
        dockerfile = f"""
            FROM node:22
            ENV PIP_INDEX_URL={PYTHON_INDEX}
            RUN npm ci
        """

        self.assert_codes(self.lint(dockerfile), ["CS201"])

    def test_extra_index_url_does_not_count(self) -> None:
        dockerfile = f"FROM python:3.12\nENV PIP_EXTRA_INDEX_URL={PYTHON_INDEX}\nRUN pip install flask\n"

        self.assert_codes(self.lint(dockerfile), ["CS201"])

    def test_cloudsmith_name_in_a_foreign_url_does_not_count(self) -> None:
        dockerfile = "FROM python:3.12\nRUN pip install --index-url https://evil.example/dl.cloudsmith.io/ flask\n"

        self.assert_codes(self.lint(dockerfile), ["CS201"])

    def test_public_registry_in_the_run_is_reported(self) -> None:
        dockerfile = f"""
            FROM python:3.12
            ENV PIP_INDEX_URL={PYTHON_INDEX}
            RUN pip install --index-url https://pypi.org/simple flask
        """

        self.assert_codes(self.lint(dockerfile), ["CS201"])

    def test_config_in_a_later_stage_does_not_cover_an_earlier_one(self) -> None:
        dockerfile = f"""
            FROM node:22 AS build
            RUN npm ci
            FROM node:22 AS other
            ENV NPM_CONFIG_REGISTRY={NPM_REGISTRY}
            RUN npm ci
        """

        result = self.lint(dockerfile)

        self.assert_codes(result, ["CS201"])
        self.assertIn("Dockerfile:2: CS201", result.stdout)

    def test_stage_inherits_registry_from_its_base_stage(self) -> None:
        dockerfile = f"""
            FROM python:3.12 AS base
            ENV PIP_INDEX_URL={PYTHON_INDEX}
            FROM base AS app
            RUN pip install flask
        """

        self.assert_codes(self.lint(dockerfile), [])

    def test_accepts_project_config_that_names_cloudsmith(self) -> None:
        dockerfile = "FROM python:3.12\nCOPY pyproject.toml uv.lock ./\nRUN uv sync --frozen\n"
        pyproject = f'[[tool.uv.index]]\nname = "georgian-main"\nurl = "{PYTHON_INDEX}"\ndefault = true\n'

        result = self.lint(dockerfile, files={"pyproject.toml": pyproject})

        self.assert_codes(result, [])

    def test_project_config_without_cloudsmith_does_not_count(self) -> None:
        result = self.lint(
            "FROM python:3.12\nRUN uv sync\n", files={"pyproject.toml": '[project]\nname = "app"\n'}
        )

        self.assert_codes(result, ["CS201"])

    def test_offline_installs_are_ignored(self) -> None:
        dockerfile = "FROM python:3.12\nRUN pip install --no-index --find-links /wheels flask && uv sync --offline\n"

        self.assert_codes(self.lint(dockerfile), [])

    def test_finds_every_dockerfile_name(self) -> None:
        for name in ("Dockerfile.api", "docker/Dockerfile", "api.Dockerfile", "Containerfile"):
            with self.subTest(name=name):
                result = self.lint("FROM node:22\nRUN npm ci\n", name=name)

                self.assert_codes(result, ["CS201"])
                self.assertIn(f"{name}:2: CS201", result.stdout)

    def test_skips_dependency_directories(self) -> None:
        result = self.lint(
            "FROM scratch\n", files={"node_modules/pkg/Dockerfile": "FROM node:22\nRUN npm ci\n"}
        )

        self.assert_codes(result, [])

    def test_exemption_comment_with_reason_skips_the_run(self) -> None:
        dockerfile = """
            FROM node:22
            # cloudsmith-lint-exempt: Builds a public release image, reviewed in SEC-1.
            RUN npm ci
            RUN npm ci --ignore-scripts
        """

        result = self.lint(dockerfile)

        self.assert_codes(result, ["CS201"])
        self.assertIn("Dockerfile:4: CS201", result.stdout)

    def test_exemption_without_reason_does_not_skip(self) -> None:
        self.assert_codes(self.lint("FROM node:22\n# cloudsmith-lint-exempt:\nRUN npm ci\n"), ["CS201"])

    def test_docker_mode_error_fails_and_default_does_not(self) -> None:
        dockerfile = "FROM node:22\nRUN npm ci\n"

        self.assertEqual(self.lint(dockerfile).returncode, 0)
        self.assertEqual(self.lint(dockerfile, mode="error").returncode, 1)
        self.assertEqual(self.lint(dockerfile, args=("--mode", "error")).returncode, 0)
        self.assertIn("::error file=Dockerfile", self.lint(dockerfile, mode="error").stdout)

    def test_no_dockerfiles_flag_skips_the_scan(self) -> None:
        result = self.lint("FROM node:22\nRUN npm ci\n", args=("--no-dockerfiles",))

        self.assert_codes(result, [])
        self.assertNotIn("Dockerfile lint", result.stdout)

    # CS202: runtime installs ---------------------------------------------

    def test_reports_runtime_installs_in_entrypoint_and_cmd(self) -> None:
        cases = [
            'ENTRYPOINT ["npx", "-y", "@infisical/mcp"]',
            "CMD npx @google-cloud/gcloud-mcp@1.2.3",
            'ENTRYPOINT ["uvx", "ruff"]',
            'CMD ["sh", "-c", "pip install -r requirements.txt && python app.py"]',
            "ENTRYPOINT pipx run black",
            'CMD ["uv", "run", "--with", "rich", "app.py"]',
        ]
        for line in cases:
            with self.subTest(line=line):
                result = self.lint(f"FROM python:3.12\n{line}\n")

                self.assert_codes(result, ["CS202"])
                self.assertIn("installs packages every time the container starts", result.stdout)

    def test_ignores_entrypoints_without_runtime_installs(self) -> None:
        for line in (
            'ENTRYPOINT ["python", "app.py"]',
            'CMD ["npx", "tsc"]',
            'CMD ["uv", "run", "app.py"]',
            'ENTRYPOINT ["/app/entrypoint.sh"]',
        ):
            with self.subTest(line=line):
                self.assert_codes(self.lint(f"FROM python:3.12\n{line}\n"), [])

    # CS203: credentials in layers -----------------------------------------

    def test_reports_cloudsmith_credentials_in_arg_and_env(self) -> None:
        cases = [
            "ARG CLOUDSMITH_API_KEY",
            "ENV CLOUDSMITH_TOKEN=abc",
            "ARG UV_INDEX_GEORGIAN_MAIN_PASSWORD",
            f"ENV PIP_INDEX_URL=https://token:abc@dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/",
        ]
        for line in cases:
            with self.subTest(line=line):
                result = self.lint(f"FROM python:3.12\n{line}\n")

                self.assert_codes(result, ["CS203"])
                self.assertIn("stays in the image and its build history", result.stdout)

    def test_credential_check_matches_the_cloudsmith_host_exactly(self) -> None:
        leaks = dockerfile_lint.leaks_credential

        self.assertTrue(leaks("PIP_INDEX_URL", "https://token:abc@dl.cloudsmith.io/simple/"))
        self.assertTrue(leaks("PIP_INDEX_URL", "https://token:abc@cloudsmith.io/simple/"))
        self.assertFalse(leaks("PIP_INDEX_URL", "https://token:abc@evilcloudsmith.io/simple/"))
        self.assertFalse(leaks("PIP_INDEX_URL", "https://token:abc@example.com/dl.cloudsmith.io/"))

    def test_plain_registry_settings_are_not_credentials(self) -> None:
        dockerfile = f"FROM python:3.12\nARG PIP_INDEX_URL\nENV UV_INDEX_URL={PYTHON_INDEX}\nENV TOKEN_TTL=60\n"

        self.assert_codes(self.lint(dockerfile), [])

    # CS204: a cache mount that the same RUN discards ----------------------

    def test_cs204_flags_cache_mount_with_cache_busting(self) -> None:
        for target, command in (
            ("/root/.cache/uv", "uv sync --frozen && uv cache prune --ci"),
            ("/root/.cache/uv", "uv sync --no-cache"),
            ("/root/.cache/pip", "pip install --no-cache-dir -r requirements.txt"),
            ("/root/.cache/uv", "UV_NO_CACHE=1 uv sync"),
            ("/root/.cache", "pip install --no-cache-dir -r requirements.txt"),
            ("/root/.cache/uv", "uv sync \\\n    --no-cache"),
        ):
            with self.subTest(command=command):
                result = self.lint(f"FROM python:3.12\nRUN --mount=type=cache,target={target} {command}\n")

                self.assertIn("CS204", codes(result.stdout))
                self.assertIn("the mount saves nothing", result.stdout)
                self.assertIn("Docs: docs/cloudsmith-ci.md#dockerfile-builds", result.stdout)

    def test_cs204_ignores_cache_busting_without_a_cache_mount(self) -> None:
        # Without a cache mount each build starts cold, so shrinking the layer costs no extra download.
        for command in (
            "uv sync --frozen && uv cache prune --ci",
            "pip install --no-cache-dir -r requirements.txt",
        ):
            with self.subTest(command=command):
                result = self.lint(f"FROM python:3.12\nRUN {command}\n")

                self.assertNotIn("CS204", codes(result.stdout))

    def test_cs204_ignores_cache_busting_for_a_different_mounted_cache(self) -> None:
        # The Go module mount still saves downloads, so discarding pip's cache does not waste it.
        for mount, command in (
            ("target=/go/pkg/mod", "go mod download && pip install --no-cache-dir -r requirements.txt"),
            ("target=/root/.cache/pip", "uv sync && uv cache prune --ci"),
            ("type=bind,target=/root/.cache/uv", "uv sync --no-cache"),
        ):
            with self.subTest(mount=mount):
                options = mount if mount.startswith("type=") else f"type=cache,{mount}"
                result = self.lint(f"FROM python:3.12\nRUN --mount={options} {command}\n")

                self.assertNotIn("CS204", codes(result.stdout))

    def test_cs204_ignores_cache_mount_without_cache_busting(self) -> None:
        result = self.lint("FROM python:3.12\nRUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen\n")

        self.assertNotIn("CS204", codes(result.stdout))

    def test_cs204_respects_exemption_comment(self) -> None:
        result = self.lint(
            "FROM python:3.12\n# cloudsmith-lint-exempt: reviewed in SEC-1\n"
            "RUN --mount=type=cache,target=/root/.cache/uv uv sync && uv cache prune --ci\n"
        )

        self.assertNotIn("CS204", codes(result.stdout))


class DockerfileParserTest(unittest.TestCase):
    def test_joins_continuations_and_skips_comments(self) -> None:
        content = "FROM a\n# note\nRUN one \\\n  # inner\n  && two\n\nCMD [\"x\"]\n"

        parsed = [(item.keyword, item.args, item.line) for item in dockerfile_lint.parse(content)]

        self.assertEqual(parsed, [("FROM", "a", 1), ("RUN", "one && two", 3), ("CMD", '["x"]', 7)])


if __name__ == "__main__":
    unittest.main()
