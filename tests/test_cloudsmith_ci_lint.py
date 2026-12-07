#!/usr/bin/env python3
"""Tests for the Cloudsmith CI lint."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "actions" / "cloudsmith-ci-lint" / "cloudsmith_ci_lint.py"
SPEC = importlib.util.spec_from_file_location("cloudsmith_ci_lint", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def dedent(text: str) -> str:
    return textwrap.dedent(text).lstrip("\n")


class CloudsmithCiLintTest(unittest.TestCase):
    def lint(
        self, workflow: str, mode: str = "error", files: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root, ".github", "workflows")
            directory.mkdir(parents=True)
            (directory / "ci.yml").write_text(workflow)
            for path, content in (files or {}).items():
                target = Path(root, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            return subprocess.run(
                [sys.executable, str(SCRIPT), "--root", root, "--mode", mode],
                capture_output=True,
                text=True,
                check=False,
            )

    def test_accepts_setup_before_install(self) -> None:
        workflow = dedent("""
            permissions:
              contents: read
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                    with:
                      npm-repository: javascript-all
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0)
        self.assertIn("found no issues", result.stdout)

    def test_rejects_install_without_setup(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS001", result.stdout)
        self.assertIn("Add the shared setup-cloudsmith action", result.stdout)

    def test_recognizes_supported_install_commands(self) -> None:
        commands = [
            "npm ci",
            "pnpm install --frozen-lockfile",
            "yarn install --immutable",
            "pip install -r requirements.txt",
            "pip3 install -r requirements.txt",
            "python -m pip install -r requirements.txt",
            "npm install -g actionlint",
            "uv sync",
            "uv pip install -r requirements.txt",
            "uv tool install actionlint",
            "poetry install",
            "pipenv install",
        ]

        for command in commands:
            with self.subTest(command=command):
                workflow = dedent(f"""
                    jobs:
                      test:
                        runs-on: ubuntu-latest
                        steps:
                          - run: {command}
                """)

                result = self.lint(workflow)

                self.assertNotEqual(result.returncode, 0, command)
                self.assertIn("CS001", result.stdout, command)

    def test_ignores_non_install_commands(self) -> None:
        commands = [
            "npm publish",
            "npm run test",
            "pip list",
            "echo npm install",
        ]

        for command in commands:
            with self.subTest(command=command):
                workflow = dedent(f"""
                    jobs:
                      test:
                        runs-on: ubuntu-latest
                        steps:
                          - run: {command}
                """)

                result = self.lint(workflow)

                self.assertEqual(result.returncode, 0, command)
                self.assertIn("found no issues", result.stdout, command)

    def test_detects_installs_in_compound_commands(self) -> None:
        for command in ["npm ci && npm test", "echo ready; pip install six", "uv sync || echo failed"]:
            with self.subTest(command=command):
                result = self.lint(dedent(f"""
                    jobs:
                      test:
                        runs-on: ubuntu-latest
                        steps:
                          - run: {command}
                """))

                self.assertNotEqual(result.returncode, 0, command)
                self.assertIn("CS001", result.stdout, command)

    def test_rejects_setup_after_install(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - run: uv sync
                  - uses: cloudsmith-io/cloudsmith-cli-action@v2
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS001", result.stdout)

    def test_rejects_missing_oidc_permission(self) -> None:
        workflow = dedent("""
            permissions:
              contents: read
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: cloudsmith-io/cloudsmith-cli-action@v2
                  - run: pip install -r requirements.txt
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS002", result.stdout)
        self.assertIn("permissions.id-token", result.stdout)

    def test_job_permissions_do_not_inherit_omitted_workflow_permission(self) -> None:
        workflow = dedent("""
            permissions:
              contents: read
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                permissions:
                  contents: read
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS002", result.stdout)

    def test_accepts_job_write_all_permission(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                permissions: write-all
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                    with:
                      npm-repository: georgian-test
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("found no issues", result.stdout)

    def test_rejects_job_read_all_permission(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                permissions: read-all
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS002", result.stdout)

    def test_accepts_public_setup_action(self) -> None:
        workflow = dedent("""
            permissions:
              contents: read
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: georgian-io/global-github-actions-public/.github/actions/setup-cloudsmith@main
                    with:
                      npm-repository: georgian-test
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0)
        self.assertIn("found no issues", result.stdout)

    def test_reports_setup_and_oidc_findings_together(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS001", result.stdout)
        self.assertIn("CS002", result.stdout)

    def test_rejects_public_registry_in_install_job(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - run: npm ci --registry https://registry.npmjs.org
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS003", result.stdout)

    def test_allows_reviewed_public_registry_reason(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              release:
                runs-on: ubuntu-latest
                env:
                  CLOUDSMITH_LINT_ALLOW_PUBLIC_REGISTRY: Public npm release.
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - run: npm ci --registry https://registry.npmjs.org
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0)
        self.assertIn("found no issues", result.stdout)

    def test_ignores_public_registry_in_publish_only_job(self) -> None:
        workflow = dedent("""
            jobs:
              release:
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/setup-node@v4
                    with:
                      registry-url: https://registry.npmjs.org
                  - run: npm publish
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0)
        self.assertIn("found no issues", result.stdout)

    def test_ignores_public_registry_after_cloudsmith_install(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              release:
                runs-on: ubuntu-latest
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - run: npm ci
                  - uses: actions/setup-node@v4
                    with:
                      registry-url: https://registry.npmjs.org
                  - run: npm publish
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0)
        self.assertIn("found no issues", result.stdout)

    def test_accepts_direct_auth_with_registry_configuration(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                env:
                  NPM_CONFIG_REGISTRY: https://npm.cloudsmith.io/georgian/javascript-all/
                steps:
                  - uses: cloudsmith-io/cloudsmith-cli-action@v2
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0)
        self.assertIn("found no issues", result.stdout)

    def test_resolves_make_install_target(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - name: Install dependencies
                    run: make install-dev
        """)

        result = self.lint(workflow, files={"Makefile": "install-dev:\n\tuv sync --all-extras\n"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS001", result.stdout)
        self.assertIn("CS002", result.stdout)
        self.assertIn("Makefile", result.stdout)
        self.assertIn("uv sync --all-extras", result.stdout)

    def test_accepts_make_install_after_cloudsmith_setup(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - name: Install dependencies
                    run: make install-dev
        """)

        result = self.lint(workflow, files={"Makefile": "install-dev:\n\tuv sync --all-extras\n"})

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("found no issues", result.stdout)

    def test_reports_public_registry_in_resolved_make_recipe(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - name: Install dependencies
                    run: make install-dev
        """)

        result = self.lint(
            workflow,
            files={"Makefile": "install-dev:\n\tuv sync --index-url https://pypi.org/simple\n"},
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS003", result.stdout)
        self.assertIn("Makefile", result.stdout)

    def test_resolves_make_working_directory(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - name: Install dependencies
                    working-directory: services/api
                    run: make install-dev
        """)

        result = self.lint(workflow, files={"services/api/Makefile": "install-dev:\n\tuv sync\n"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS001", result.stdout)
        self.assertIn("services/api/Makefile", result.stdout)

    def test_detects_uv_run_with_external_project_dependencies(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - name: Run generator
                    run: uv run scripts/generate.py
        """)

        result = self.lint(
            workflow,
            files={"pyproject.toml": '[project]\nname = "demo"\ndependencies = [\n  "requests",\n]\n'},
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS001", result.stdout)
        self.assertIn("CS002", result.stdout)
        self.assertIn("project metadata", result.stdout)

    def test_ignores_uv_run_with_no_sync(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - run: uv run --no-sync scripts/generate.py
        """)

        result = self.lint(
            workflow,
            files={"pyproject.toml": '[project]\nname = "demo"\ndependencies = [\n  "requests",\n]\n'},
        )

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("found no issues", result.stdout)

    def test_ignores_uv_run_without_external_dependencies(self) -> None:
        workflow = dedent("""
            jobs:
              release:
                runs-on: ubuntu-latest
                steps:
                  - run: uv run scripts/create_archive.py
        """)

        result = self.lint(
            workflow,
            files={
                "pyproject.toml": '[project]\nname = "demo"\ndependencies = []\n',
                "uv.lock": 'version = 1\n\n[[package]]\nname = "demo"\n',
            },
        )

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("found no issues", result.stdout)

    def test_detects_uv_run_with_ephemeral_package(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - run: uv run --no-project --with pytest scripts/test.py
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS001", result.stdout)
        self.assertIn("CS002", result.stdout)

    def test_reports_unresolved_make_install_wrapper(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - name: Install dependencies
                    run: make install-ci
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS004", result.stdout)
        self.assertNotIn("CS001", result.stdout)

    def test_accepts_direct_auth_with_cloudsmith_source_in_makefile(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: cloudsmith-io/cloudsmith-cli-action@v2
                  - run: make install-dev
        """)

        result = self.lint(
            workflow,
            files={
                "Makefile": "install-dev:\n\tuv sync --index-url https://dl.cloudsmith.io/georgian/python/georgian-test/simple/\n"
            },
        )

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("found no issues", result.stdout)

    def test_rejects_direct_auth_without_registry_configuration(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: cloudsmith-io/cloudsmith-cli-action@v2
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS001", result.stdout)

    def test_warn_mode_reports_without_failure(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - run: poetry install
        """)

        result = self.lint(workflow, mode="warn")

        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning", result.stdout)
        self.assertIn("CS001", result.stdout)

    def test_checks_every_install_in_a_job(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - name: Install npm packages
                    run: npm ci
                  - name: Install from PyPI
                    run: pip install --index-url https://pypi.org/simple six
        """)

        result = self.lint(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS003", result.stdout)
        self.assertIn("  Step: Install from PyPI\n", result.stdout)
        self.assertNotIn("  Step: Install npm packages\n", result.stdout)

    def test_reports_missing_setup_for_install_before_setup(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - name: Early install
                    run: npm ci
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - name: Later install
                    run: pip install six
        """)

        result = self.lint(workflow)

        self.assertIn("CS001", result.stdout)
        self.assertIn("  Step: Early install\n", result.stdout)
        self.assertNotIn("  Step: Later install\n", result.stdout)

    def test_unresolved_wrapper_does_not_hide_later_installs(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - name: Wrapper
                    run: make install-ci
                  - name: Direct install
                    run: npm ci
        """)

        result = self.lint(workflow)

        self.assertIn("CS004", result.stdout)
        self.assertIn("  Step: Wrapper\n", result.stdout)
        self.assertIn("CS001", result.stdout)
        self.assertIn("  Step: Direct install\n", result.stdout)
        self.assertIn("found 2 issue(s)", result.stdout)

    def test_reports_unresolved_wrapper_after_install(self) -> None:
        workflow = dedent("""
            permissions:
              id-token: write
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                  - run: npm ci
                  - name: Wrapper
                    run: make install-ci
        """)

        result = self.lint(workflow)

        self.assertIn("CS004", result.stdout)
        self.assertIn("  Step: Wrapper\n", result.stdout)
        self.assertIn("found 1 issue(s)", result.stdout)

    def test_does_not_repeat_identical_findings(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - name: Install twice
                    run: npm ci && npm install
                  - name: Install again
                    run: pip install six
        """)

        result = self.lint(workflow)

        self.assertEqual(result.stdout.count(": CS001:"), 2)
        self.assertEqual(result.stdout.count(": CS002:"), 1)
        self.assertIn("found 3 issue(s)", result.stdout)

    def poetry_workflow(self, command: str = "poetry install", setup: bool = True) -> str:
        setup_step = "      - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main\n" if setup else ""
        return (
            "permissions:\n  id-token: write\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"{setup_step}      - run: {command}\n"
        )

    def poetry_source(self, extra: str) -> str:
        return (
            '[tool.poetry]\nname = "demo"\n\n[[tool.poetry.source]]\nname = "georgian-main"\n'
            'url = "https://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/"\n' + extra
        )

    def test_rejects_poetry_install_without_cloudsmith_source(self) -> None:
        result = self.lint(self.poetry_workflow(), files={"pyproject.toml": '[tool.poetry]\nname = "demo"\n'})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CS005", result.stdout)
        self.assertNotIn("CS001", result.stdout)

    def test_rejects_poetry_install_without_pyproject(self) -> None:
        result = self.lint(self.poetry_workflow())

        self.assertIn("CS005", result.stdout)

    def test_accepts_poetry_with_primary_cloudsmith_source(self) -> None:
        files = {"pyproject.toml": self.poetry_source('priority = "primary"\n')}

        result = self.lint(self.poetry_workflow(), files=files)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("found no issues", result.stdout)

    def test_accepts_poetry_with_legacy_default_cloudsmith_source(self) -> None:
        files = {"pyproject.toml": self.poetry_source("default = true\n")}

        result = self.lint(self.poetry_workflow(), files=files)

        self.assertEqual(result.returncode, 0, result.stdout)

    def test_rejects_poetry_with_supplemental_cloudsmith_source(self) -> None:
        files = {"pyproject.toml": self.poetry_source('priority = "supplemental"\n')}

        result = self.lint(self.poetry_workflow(), files=files)

        self.assertIn("CS005", result.stdout)

    def test_rejects_poetry_with_primary_non_cloudsmith_source(self) -> None:
        pyproject = '[[tool.poetry.source]]\nname = "mirror"\nurl = "https://mirror.example/simple/"\npriority = "primary"\n'

        result = self.lint(self.poetry_workflow(), files={"pyproject.toml": pyproject})

        self.assertIn("CS005", result.stdout)

    def test_rejects_poetry_sources_that_only_mention_cloudsmith(self) -> None:
        for url in (
            "https://evil.example/cloudsmith.io/georgian/main/python/simple/",
            "https://dl.cloudsmith.io.evil.example/basic/georgian/main/python/simple/",
            "https://evilcloudsmith.io/basic/georgian/main/python/simple/",
            "http://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/",
            "https://dl.cloudsmith.io/basic/someone-else/main/python/simple/",
        ):
            with self.subTest(url=url):
                pyproject = f'[[tool.poetry.source]]\nname = "mirror"\nurl = "{url}"\npriority = "primary"\n'

                result = self.lint(self.poetry_workflow(), files={"pyproject.toml": pyproject})

                self.assertIn("CS005", result.stdout)

    def test_poetry_still_requires_setup_action(self) -> None:
        files = {"pyproject.toml": self.poetry_source('priority = "primary"\n')}

        result = self.lint(self.poetry_workflow(setup=False), files=files)

        self.assertIn("CS001", result.stdout)
        self.assertNotIn("CS005", result.stdout)

    def test_uses_pyproject_from_working_directory_for_poetry(self) -> None:
        workflow = self.poetry_workflow().replace("- run: poetry install", "- run: poetry install\n        working-directory: app")
        files = {
            "pyproject.toml": '[tool.poetry]\nname = "root"\n',
            "app/pyproject.toml": self.poetry_source('priority = "primary"\n'),
        }

        result = self.lint(workflow, files=files)

        self.assertEqual(result.returncode, 0, result.stdout)

    def test_checks_other_poetry_commands(self) -> None:
        for command in ["poetry add requests", "poetry lock", "poetry update", "poetry sync"]:
            with self.subTest(command=command):
                result = self.lint(self.poetry_workflow(command), files={"pyproject.toml": '[tool.poetry]\nname = "demo"\n'})

                self.assertIn("CS005", result.stdout, command)

    def test_poetry_sources_without_tomllib(self) -> None:
        content = self.poetry_source('priority = "primary"  # Cloudsmith\n') + '\n[tool.other]\nurl = "x"\n'

        with mock.patch.object(MODULE, "tomllib", None):
            sources = MODULE.poetry_sources(content)

        self.assertEqual(sources, [{
            "name": "georgian-main",
            "url": "https://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/",
            "priority": "primary",
        }])
        self.assertEqual(MODULE.poetry_sources(content), sources)

    def test_exemption_with_reason_skips_job(self) -> None:
        workflow = dedent("""
            jobs:
              test:
                runs-on: ubuntu-latest
                env:
                  CLOUDSMITH_LINT_EXEMPT: Vendored installer, tracked in SEC-123.
                steps:
                  - run: npm ci
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("found no issues", result.stdout)

    def test_false_like_exemption_values_do_not_exempt(self) -> None:
        for value in ["false", "False", '"false"', '"0"', "0", '""', "''", "", '"  "']:
            with self.subTest(value=value):
                workflow = dedent(f"""
                    jobs:
                      test:
                        runs-on: ubuntu-latest
                        env:
                          CLOUDSMITH_LINT_EXEMPT: {value}
                        steps:
                          - run: npm ci
                """)

                result = self.lint(workflow)

                self.assertIn("CS001", result.stdout, value)

    def test_false_like_public_registry_reasons_do_not_allow(self) -> None:
        for value in ["false", '"false"', "0", '""']:
            with self.subTest(value=value):
                workflow = dedent(f"""
                    permissions:
                      id-token: write
                    jobs:
                      release:
                        runs-on: ubuntu-latest
                        env:
                          CLOUDSMITH_LINT_ALLOW_PUBLIC_REGISTRY: {value}
                        steps:
                          - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                          - run: npm ci --registry https://registry.npmjs.org
                """)

                result = self.lint(workflow)

                self.assertIn("CS003", result.stdout, value)

    def test_skips_invalid_yaml_without_traceback(self) -> None:
        for mode, returncode in (("warn", 0), ("error", 1)):
            with self.subTest(mode=mode):
                result = self.lint("jobs: [\n  test: {\n", mode=mode)

                self.assertEqual(result.returncode, returncode)
                self.assertIn("skipped: Cannot parse", result.stdout)
                self.assertNotIn("Traceback", result.stdout + result.stderr)

    def test_skips_non_mapping_workflow_without_traceback(self) -> None:
        for workflow in ["just text\n", "jobs: [build]\n", "jobs:\n  build: run npm ci\n"]:
            with self.subTest(workflow=workflow):
                result = self.lint(workflow, mode="warn")

                self.assertEqual(result.returncode, 0)
                self.assertIn("::warning file=.github/workflows/ci.yml", result.stdout)
                self.assertIn("not a", result.stdout)
                self.assertNotIn("Traceback", result.stdout + result.stderr)

    def test_unreadable_workflow_does_not_hide_other_findings(self) -> None:
        result = self.lint(
            "just text\n",
            mode="warn",
            files={".github/workflows/build.yml": "jobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npm ci\n"},
        )

        self.assertEqual(result.returncode, 0)
        self.assertIn("skipped", result.stdout)
        self.assertIn("CS001", result.stdout)

    # CS006: Cloud Functions and Cloud Run source deploys ----------------

    def deploy_workflow(self, step: str, preamble: str = "") -> str:
        return dedent("""
            permissions:
              id-token: write
            jobs:
              deploy:
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/checkout@v4
        """) + preamble + textwrap.indent(textwrap.dedent(step).strip("\n"), "      ") + "\n"

    def test_reports_gcloud_functions_deploy(self) -> None:
        for command in (
            "gcloud functions deploy fn --runtime python312 --trigger-http",
            "gcloud beta functions deploy fn --gen2 --source=. --runtime=python312",
            "gcloud run deploy api --source . --region us-central1",
            "gcloud run deploy api --source=services/api",
        ):
            with self.subTest(command=command):
                workflow = self.deploy_workflow(f"- run: {command}")

                result = self.lint(workflow, files={"requirements.txt": "flask\n", "services/api/requirements.txt": "flask\n"})

                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("CS006", result.stdout)
                self.assertIn(f"Workflow command `{command}`.", result.stdout)
                self.assertIn("GOOGLE_VENDOR_PIP_DEPENDENCIES", result.stdout)

    def test_cs006_runs_in_warn_mode(self) -> None:
        result = self.lint(
            self.deploy_workflow("- run: gcloud functions deploy fn --runtime python312"), mode="warn"
        )

        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning file=.github/workflows/ci.yml,title=Cloudsmith CI lint CS006::", result.stdout)

    def test_reports_multiline_gcloud_command(self) -> None:
        workflow = self.deploy_workflow("""
            - run: |
                gcloud functions deploy fn \\
                  --runtime python312 \\
                  --trigger-http
        """)

        self.assertIn("CS006", self.lint(workflow).stdout)

    def test_accepts_vendored_dependencies(self) -> None:
        workflow = self.deploy_workflow("""
            - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
              with:
                python-repository: georgian-main
            - run: |
                python3 -m pip download -r requirements.txt -d vendor --only-binary=:all: --platform manylinux2014_x86_64 --python-version 3.12
            - run: gcloud functions deploy fn --runtime python312 --set-build-env-vars GOOGLE_VENDOR_PIP_DEPENDENCIES=vendor
        """)

        result = self.lint(workflow)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("found no issues", result.stdout)

    def test_vendoring_download_still_needs_cloudsmith_setup(self) -> None:
        workflow = self.deploy_workflow("""
            - run: |
                pip download -r requirements.txt -d vendor --only-binary=:all:
            - run: gcloud functions deploy fn --runtime python312 --set-build-env-vars GOOGLE_VENDOR_PIP_DEPENDENCIES=vendor
        """)

        result = self.lint(workflow)

        self.assertIn("CS001", result.stdout)
        self.assertNotIn("CS006", result.stdout)

    def test_accepts_cloudsmith_build_index(self) -> None:
        index = "https://token:${CLOUDSMITH_API_KEY}@dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/"
        workflow = self.deploy_workflow(
            f"- run: gcloud functions deploy fn --runtime python312 --set-build-env-vars PIP_INDEX_URL={index}"
        )

        self.assertNotIn("CS006", self.lint(workflow).stdout)

    def test_build_index_that_is_not_cloudsmith_is_reported(self) -> None:
        workflow = self.deploy_workflow(
            "- run: gcloud functions deploy fn --runtime python312 --set-build-env-vars PIP_INDEX_URL=https://pypi.org/simple"
        )

        self.assertIn("CS006", self.lint(workflow).stdout)

    def test_accepts_requirements_index_url_for_cloudsmith(self) -> None:
        requirements = "--index-url https://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/\nflask\n"
        workflow = self.deploy_workflow("- run: gcloud functions deploy fn --runtime python312")

        result = self.lint(workflow, files={"requirements.txt": requirements})

        self.assertNotIn("CS006", result.stdout)

    def test_extra_index_url_in_requirements_is_not_enough(self) -> None:
        requirements = "--extra-index-url https://dl.cloudsmith.io/basic/georgian/georgian-main/python/simple/\nflask\n"
        workflow = self.deploy_workflow("- run: gcloud functions deploy fn --runtime python312")

        self.assertIn("CS006", self.lint(workflow, files={"requirements.txt": requirements}).stdout)

    def test_reports_deploy_actions(self) -> None:
        for step in (
            """
            - uses: google-github-actions/deploy-cloud-functions@v3
              with:
                name: fn
                runtime: python39
                source_dir: src/fn
            """,
            """
            - uses: google-github-actions/deploy-cloudrun@v2
              with:
                service: api
                source: services/api
            """,
        ):
            with self.subTest(step=step):
                workflow = self.deploy_workflow(step)

                result = self.lint(workflow, files={"src/fn/requirements.txt": "flask\n", "services/api/requirements.txt": "flask\n"})

                self.assertIn("CS006", result.stdout)
                self.assertIn("deploys source from", result.stdout)

    def test_accepts_deploy_action_with_vendored_build_variable(self) -> None:
        workflow = self.deploy_workflow("""
            - uses: google-github-actions/deploy-cloud-functions@v3
              with:
                name: fn
                runtime: python312
                build_environment_variables: |-
                  GOOGLE_VENDOR_PIP_DEPENDENCIES=vendor
        """)

        self.assertNotIn("CS006", self.lint(workflow).stdout)

    def test_ignores_deploys_that_are_not_python_source_deploys(self) -> None:
        cases = {
            "image deploy": ("- run: gcloud run deploy api --image gcr.io/p/api:1", {}),
            "node function": ("- run: gcloud functions deploy fn --runtime nodejs22", {}),
            "cloud run image action": (
                "- uses: google-github-actions/deploy-cloudrun@v2\n  with:\n    service: api\n    image: gcr.io/p/api:1",
                {},
            ),
            "dockerfile source": ("- run: gcloud run deploy api --source .", {"Dockerfile": "FROM python:3.12\n"}),
            "node source": ("- run: gcloud run deploy api --source .", {"package.json": "{}"}),
            "other gcloud command": ("- run: gcloud functions describe fn && gcloud run services list", {}),
        }
        for label, (step, files) in cases.items():
            with self.subTest(label):
                result = self.lint(self.deploy_workflow(step), files=files)

                self.assertNotIn("CS006", result.stdout, label)

    def test_resolves_gcloud_deploy_through_make(self) -> None:
        makefile = "deploy:\n\t@gcloud functions deploy $(NAME) --runtime python312\n"
        workflow = self.deploy_workflow("- run: make deploy")

        result = self.lint(workflow, files={"Makefile": makefile})

        self.assertIn("CS006", result.stdout)
        self.assertIn("`make deploy` ->", result.stdout)

    def test_resolves_deploy_in_make_define_block(self) -> None:
        makefile = (
            "define deploy-function\n\t@gcloud functions deploy $(1)\nendef\n"
            ".PHONY: deploy\ndeploy:\n\t$(call deploy-function,fn)\n"
        )
        workflow = self.deploy_workflow("- run: make deploy")

        result = self.lint(workflow, files={"Makefile": makefile, "requirements.txt": "flask\n"})

        self.assertIn("CS006", result.stdout)

    def test_exempt_job_skips_cs006(self) -> None:
        workflow = self.deploy_workflow(
            "- run: gcloud functions deploy fn --runtime python312",
        ).replace("    runs-on: ubuntu-latest", "    runs-on: ubuntu-latest\n    env:\n      CLOUDSMITH_LINT_EXEMPT: reviewed")

        self.assertNotIn("CS006", self.lint(workflow).stdout)

    def test_workflow_install_recognizes_pip_download(self) -> None:
        for command in ("pip download -r requirements.txt -d vendor", "python3 -m pip wheel -r requirements.txt"):
            with self.subTest(command=command):
                workflow = dedent(f"""
                    jobs:
                      test:
                        runs-on: ubuntu-latest
                        steps:
                          - run: {command}
                """)

                self.assertIn("CS001", self.lint(workflow).stdout)

    def cache_workflow(self, steps: str, setup: bool = True) -> str:
        header = dedent("""
            permissions:
              contents: read
              id-token: write
            jobs:
              test:
                runs-on: blacksmith-4vcpu-ubuntu-2404
                steps:
        """)
        setup_step = "- uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main\n" if setup else ""
        body = setup_step + dedent(steps)
        return header + textwrap.indent(body, "      ")

    def test_cs007_setup_uv_without_enable_cache(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v6
            - run: uv sync
        """)

        result = self.lint(workflow, mode="warn")

        self.assertEqual(result.returncode, 0)
        self.assertIn("CS007", result.stdout)
        self.assertIn("Add `enable-cache: true` and `prune-cache: false` to astral-sh/setup-uv", result.stdout)
        self.assertIn("Cloudsmith bills every download", result.stdout)

    def test_cs007_setup_uv_with_invalid_cache_input(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v6
              with:
                cache: true
            - run: uv sync
        """)

        result = self.lint(workflow, mode="warn")

        self.assertIn("CS007", result.stdout)
        self.assertIn("`cache:` is not a setup-uv input", result.stdout)

    def test_cs007_setup_uv_enable_cache_auto_or_false(self) -> None:
        for value in ("auto", "false"):
            with self.subTest(value=value):
                workflow = self.cache_workflow(f"""
                    - uses: astral-sh/setup-uv@v6
                      with:
                        enable-cache: {value}
                        prune-cache: false
                    - run: uv sync
                """)

                self.assertIn("CS007", self.lint(workflow, mode="warn").stdout)

    def test_cs008_setup_uv_prune_cache_default(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v6
              with:
                enable-cache: true
            - run: uv sync
        """)

        result = self.lint(workflow, mode="warn")

        self.assertIn("CS008", result.stdout)
        self.assertNotIn("CS007", result.stdout)
        self.assertIn("Add `prune-cache: false` to astral-sh/setup-uv", result.stdout)

    def test_cs008_setup_uv_prune_cache_true(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v6
              with:
                enable-cache: true
                prune-cache: true
            - run: uv sync
        """)

        self.assertIn("CS008", self.lint(workflow, mode="warn").stdout)

    def test_setup_uv_correctly_configured_is_clean(self) -> None:
        for version in ("v5", "v6", "v7", "0123456789abcdef0123456789abcdef01234567"):
            with self.subTest(version=version):
                workflow = self.cache_workflow(f"""
                    - uses: astral-sh/setup-uv@{version}
                      with:
                        enable-cache: true
                        prune-cache: false
                    - run: uv sync
                """)

                result = self.lint(workflow, mode="warn")

                self.assertNotIn("CS007", result.stdout)
                self.assertNotIn("CS008", result.stdout)
                self.assertNotIn("upgrade", result.stdout)

    def test_setup_uv_expression_values_are_accepted(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v6
              with:
                enable-cache: ${{ github.event_name != 'schedule' }}
                prune-cache: ${{ false }}
            - run: uv sync
        """)

        result = self.lint(workflow, mode="warn")

        self.assertNotIn("CS007", result.stdout)
        self.assertNotIn("CS008", result.stdout)

    def test_setup_uv_v4_flags_retired_cache_v1_even_when_enabled(self) -> None:
        # v4 uses GitHub's retired Actions Cache v1 API and silently fails to save/restore.
        for version in ("v3", "v4"):
            with self.subTest(version=version):
                workflow = self.cache_workflow(f"""
                    - uses: astral-sh/setup-uv@{version}
                      with:
                        enable-cache: true
                        prune-cache: false
                    - run: uv sync
                """)

                result = self.lint(workflow, mode="warn")

                self.assertIn("CS007", result.stdout)
                self.assertIn("retired GitHub Actions Cache v1 API", result.stdout)
                self.assertIn("upgrade to astral-sh/setup-uv@v5 or later", result.stdout)

    def test_setup_uv_before_v5_asks_for_an_upgrade(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v2
              with:
                enable-cache: true
            - run: uv sync
        """)

        result = self.lint(workflow, mode="warn")

        self.assertIn("CS008", result.stdout)
        self.assertIn("upgrade to astral-sh/setup-uv@v5 or later", result.stdout)

    def test_uv_install_without_setup_uv_requires_actions_cache(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-python@v5
              with:
                python-version: "3.12"
            - run: |
                curl -LsSf https://astral.sh/uv/install.sh | sh
                uv sync --locked
        """)

        result = self.lint(workflow, mode="warn")

        self.assertIn("CS007", result.stdout)
        self.assertIn("actions/cache@v4+", result.stdout)

    def test_uv_install_without_setup_uv_accepts_actions_cache_v4(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-python@v5
              with:
                python-version: "3.12"
            - uses: actions/cache@v4
              with:
                path: ~/.cache/uv
                key: uv-${{ hashFiles('uv.lock') }}
            - run: |
                curl -LsSf https://astral.sh/uv/install.sh | sh
                uv sync --locked
        """)

        result = self.lint(workflow, mode="warn")

        self.assertNotIn("CS007", result.stdout)
        self.assertNotIn("CS009", result.stdout)

    def test_cache_rules_skip_jobs_that_do_not_use_cloudsmith(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v6
            - uses: actions/setup-node@v4
            - run: npm ci
        """, setup=False)

        result = self.lint(workflow, mode="warn")

        for code in ("CS007", "CS008", "CS009", "CS010"):
            self.assertNotIn(code, result.stdout)

    def test_cache_rules_respect_job_exemption(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v6
        """).replace(
            "    runs-on: blacksmith-4vcpu-ubuntu-2404",
            "    runs-on: blacksmith-4vcpu-ubuntu-2404\n    env:\n      CLOUDSMITH_LINT_EXEMPT: reviewed",
        )

        self.assertNotIn("CS007", self.lint(workflow, mode="warn").stdout)

    def test_cache_rules_keep_warn_mode_non_failing(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v6
        """)

        self.assertEqual(self.lint(workflow, mode="warn").returncode, 0)
        self.assertNotEqual(self.lint(workflow, mode="error").returncode, 0)

    def test_cs009_setup_node_without_cache(self) -> None:
        for command in ("npm ci", "pnpm install", "yarn install"):
            with self.subTest(command=command):
                workflow = self.cache_workflow(f"""
                    - uses: actions/setup-node@v4
                      with:
                        node-version: 20
                    - run: {command}
                """)

                result = self.lint(workflow, mode="warn")

                self.assertIn("CS009", result.stdout)
                self.assertIn("Add `cache: npm`", result.stdout)

    def test_cs009_setup_python_without_cache(self) -> None:
        for command in ("pip install -r requirements.txt", ".venv/bin/python -m pip install -r requirements.txt"):
            with self.subTest(command=command):
                workflow = self.cache_workflow(f"""
                    - uses: actions/setup-python@v5
                      with:
                        python-version: "3.12"
                    - run: {command}
                """)

                self.assertIn("CS009", self.lint(workflow, mode="warn").stdout)

    def test_cs009_accepts_cache_input(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-node@v4
              with:
                node-version: 20
                cache: npm
            - uses: actions/setup-python@v5
              with:
                cache: pip
            - run: npm ci
            - run: pip install -r requirements.txt
        """)

        self.assertNotIn("CS009", self.lint(workflow, mode="warn").stdout)

    def test_cs009_accepts_manual_actions_cache_v4(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-node@v4
              with:
                node-version: 20
            - uses: actions/cache@v4
              with:
                path: ${{ runner.temp }}/npm-cache
                key: npm-${{ hashFiles('package-lock.json') }}
            - run: npm ci
        """)

        self.assertNotIn("CS009", self.lint(workflow, mode="warn").stdout)

    def test_cs009_flags_retired_actions_cache_v3(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-node@v4
              with:
                node-version: 20
            - uses: actions/cache@v3
              with:
                path: ~/.npm
                key: npm-${{ hashFiles('package-lock.json') }}
            - run: npm ci
        """)

        result = self.lint(workflow, mode="warn")

        self.assertIn("CS009", result.stdout)
        self.assertIn("upgrade to actions/cache@v4 or later", result.stdout)

    def test_cs009_ignores_setup_without_a_matching_install(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-node@v4
            - uses: actions/setup-python@v5
            - run: npm ci
        """)

        result = self.lint(workflow, mode="warn")
        findings = [line for line in result.stdout.splitlines() if ": CS009:" in line]

        self.assertEqual(len(findings), 1)
        self.assertIn("setup-node", result.stdout)

    def test_cs010_flags_pr_only_workflow_without_push_warmer(self) -> None:
        workflow = "on:\n  pull_request:\n" + self.cache_workflow("""
            - uses: astral-sh/setup-uv@v7
              with:
                enable-cache: true
                prune-cache: false
            - run: uv sync
        """)

        result = self.lint(workflow, mode="warn")

        self.assertIn("CS010", result.stdout)
        self.assertIn("push: branches: [main]", result.stdout)

    def test_cs010_accepts_workflow_with_push_trigger(self) -> None:
        workflow = "on:\n  pull_request:\n  push:\n    branches: [main]\n" + self.cache_workflow("""
            - uses: astral-sh/setup-uv@v7
              with:
                enable-cache: true
                prune-cache: false
            - run: uv sync
        """)

        self.assertNotIn("CS010", self.lint(workflow, mode="warn").stdout)

    def test_cs010_accepts_pr_only_workflow_when_separate_warmer_exists(self) -> None:
        pr_workflow = "on:\n  pull_request:\n" + self.cache_workflow("""
            - uses: astral-sh/setup-uv@v7
              with:
                enable-cache: true
                prune-cache: false
            - run: uv sync
        """)
        warmer_workflow = "on:\n  push:\n    branches: [main]\n" + self.cache_workflow("""
            - uses: astral-sh/setup-uv@v7
              with:
                enable-cache: true
                prune-cache: false
            - run: uv sync
        """)

        result = self.lint(pr_workflow, files={".github/workflows/warm-uv-cache.yml": warmer_workflow}, mode="warn")

        self.assertNotIn("CS010", result.stdout)


    def package_cache_workflow(self, steps: str, on: str = "") -> str:
        """A workflow whose setup-cloudsmith step has `package-cache: true`."""
        workflow = self.cache_workflow(steps).replace(
            "setup-cloudsmith@main\n",
            "setup-cloudsmith@main\n        with:\n          npm-repository: javascript-all\n"
            "          package-cache: true\n",
        )
        return on + workflow

    def test_package_cache_replaces_the_cache_rules(self) -> None:
        workflow = self.package_cache_workflow("""
            - uses: actions/setup-node@v4
              with:
                node-version: 20
            - uses: actions/setup-python@v5
            - uses: astral-sh/setup-uv@v7
            - run: npm ci
            - run: pip install -r requirements.txt
        """)

        result = self.lint(workflow, mode="warn")

        self.assertIn("found no issues", result.stdout)

    def test_package_cache_covers_uv_installs_after_setup_python(self) -> None:
        workflow = self.package_cache_workflow("""
            - uses: actions/setup-python@v5
            - run: uv sync
        """)

        self.assertIn("found no issues", self.lint(workflow, mode="warn").stdout)

    def test_package_cache_false_does_not_count(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-node@v4
            - run: npm ci
        """).replace("setup-cloudsmith@main\n", "setup-cloudsmith@main\n        with:\n          package-cache: false\n")

        self.assertIn("CS009", self.lint(workflow, mode="warn").stdout)

    def test_cs012_flags_setup_node_cache_that_restores_only_exact_matches(self) -> None:
        for cache in ("npm", "pnpm", "yarn"):
            with self.subTest(cache=cache):
                workflow = self.cache_workflow(f"""
                    - uses: actions/setup-node@v4
                      with:
                        node-version: 20
                        cache: {cache}
                    - run: {cache} install
                """)

                result = self.lint(workflow, mode="warn")

                self.assertEqual(result.returncode, 0)
                self.assertIn("CS012", result.stdout)
                self.assertIn("exact lockfile match", result.stdout)
                self.assertIn("Set `package-cache: true` on setup-cloudsmith", result.stdout)
                self.assertIn("same files are cached twice", result.stdout)
                self.assertNotIn("CS009", result.stdout)

    def test_cs012_flags_setup_uv_enable_cache(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v7
              with:
                enable-cache: true
                prune-cache: false
            - run: uv sync
        """)

        result = self.lint(workflow, mode="warn")

        self.assertIn("CS012", result.stdout)
        self.assertEqual(len([line for line in result.stdout.splitlines() if ": CS012:" in line]), 1)

    def test_cs012_is_an_error_in_error_mode_like_other_cache_rules(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-node@v4
              with:
                cache: npm
            - run: npm ci
        """)

        self.assertIn("CS012", self.lint(workflow, mode="error").stdout)
        self.assertEqual(self.lint(workflow, mode="warn").returncode, 0)

    def test_cs012_ignores_setup_python_pip_cache_and_non_matching_setups(self) -> None:
        workflow = self.cache_workflow("""
            - uses: actions/setup-python@v5
              with:
                cache: pip
            - uses: actions/setup-node@v4
              with:
                node-version: 20
            - uses: astral-sh/setup-uv@v7
              with:
                enable-cache: false
            - run: pip install -r requirements.txt
        """)

        self.assertNotIn("CS012", self.lint(workflow, mode="warn").stdout)

    def test_cs012_flags_only_ecosystems_the_job_sends_through_cloudsmith(self) -> None:
        steps = """
            - uses: actions/setup-node@v4
              with:
                cache: npm
            - uses: astral-sh/setup-uv@v7
              with:
                enable-cache: true
            - run: npm ci && uv run --with pytest pytest
        """
        node, uv = "`actions/setup-node@v4` sets", "`astral-sh/setup-uv@v7` sets"
        for repository, flagged, ignored in (("npm-repository", node, uv), ("python-repository", uv, node)):
            with self.subTest(repository=repository):
                workflow = self.cache_workflow(steps).replace(
                    "setup-cloudsmith@main\n", f"setup-cloudsmith@main\n        with:\n          {repository}: georgian-main\n"
                )

                out = self.lint(workflow, mode="warn").stdout

                self.assertEqual(len([line for line in out.splitlines() if ": CS012:" in line]), 1, out)
                self.assertIn(flagged, out)
                self.assertNotIn(ignored, out)

    def test_cs013_flags_setup_uv_after_a_python_package_cache(self) -> None:
        workflow = self.cache_workflow("""
            - uses: astral-sh/setup-uv@v5
              with:
                enable-cache: false
            - run: uv sync
        """).replace(
            "setup-cloudsmith@main\n",
            "setup-cloudsmith@main\n        with:\n          python-repository: georgian-main\n          package-cache: true\n",
        )

        out = self.lint(workflow, mode="warn").stdout

        self.assertIn("CS013", out)
        self.assertIn("Move the astral-sh/setup-uv step before setup-cloudsmith", out)

    def test_cs013_ignores_setup_uv_first_npm_only_caches_and_no_cache(self) -> None:
        uv_first = dedent("""
            permissions:
              contents: read
              id-token: write
            jobs:
              test:
                runs-on: blacksmith-4vcpu-ubuntu-2404
                steps:
                  - uses: astral-sh/setup-uv@v5
                    with:
                      enable-cache: false
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                    with:
                      python-repository: georgian-main
                      package-cache: true
                  - run: uv sync
        """)
        steps = """
            - uses: astral-sh/setup-uv@v5
              with:
                enable-cache: false
            - run: uv sync
        """
        npm_only = self.cache_workflow(steps).replace(
            "setup-cloudsmith@main\n",
            "setup-cloudsmith@main\n        with:\n          npm-repository: georgian-main\n          package-cache: true\n",
        )
        no_cache = self.cache_workflow(steps).replace(
            "setup-cloudsmith@main\n", "setup-cloudsmith@main\n        with:\n          python-repository: georgian-main\n"
        )
        for name, workflow in (("uv first", uv_first), ("npm only", npm_only), ("no package-cache", no_cache)):
            with self.subTest(name):
                self.assertNotIn("CS013", self.lint(workflow, mode="warn").stdout)

    def test_cs012_skips_jobs_that_do_not_use_cloudsmith_or_are_exempt(self) -> None:
        steps = """
            - uses: actions/setup-node@v4
              with:
                cache: npm
            - run: npm ci
        """

        self.assertNotIn("CS012", self.lint(self.cache_workflow(steps, setup=False), mode="warn").stdout)
        exempt = self.cache_workflow(steps).replace(
            "    runs-on: blacksmith-4vcpu-ubuntu-2404",
            "    runs-on: blacksmith-4vcpu-ubuntu-2404\n    env:\n      CLOUDSMITH_LINT_EXEMPT: reviewed",
        )
        self.assertNotIn("CS012", self.lint(exempt, mode="warn").stdout)

    def test_cs010_counts_package_cache_as_a_cache(self) -> None:
        steps = """
            - run: npm ci
        """
        pr_only = self.package_cache_workflow(steps, on="on:\n  pull_request:\n")
        on_push = self.package_cache_workflow(steps, on="on:\n  pull_request:\n  push:\n    branches: [main]\n")

        self.assertIn("CS010", self.lint(pr_only, mode="warn").stdout)
        self.assertNotIn("CS010", self.lint(on_push, mode="warn").stdout)

    def test_cs011_flags_cache_busting_commands(self) -> None:
        commands = [
            "uv sync --package app && uv cache prune --ci",
            "uv cache prune --ci",
            "uv cache clean",
            "uv sync --no-cache",
            "uv pip install -r requirements.txt -n",
            "pip install --no-cache-dir -r requirements.txt",
            "python -m pip install --no-cache-dir .",
            "UV_NO_CACHE=1 uv sync",
            "export PIP_NO_CACHE_DIR=true",
            "uv --no-cache sync",
            "uv -n sync --frozen",
            "uv --quiet --no-cache pip install -r requirements.txt",
            "env UV_NO_CACHE=1 uv sync",
            "CI=1 UV_NO_CACHE=true uv sync",
            "python -m pip --no-cache-dir install .",
            "pip3 -q --no-cache-dir download -r requirements.txt",
            "uv -n run pytest",
        ]
        for command in commands:
            with self.subTest(command=command):
                workflow = self.cache_workflow(f"- run: {command}\n")

                result = self.lint(workflow, mode="warn")

                self.assertEqual(result.returncode, 0)
                self.assertIn("CS011", result.stdout)
                self.assertIn("discards the package cache", result.stdout)
                self.assertIn("Cloudsmith bills every download", result.stdout)

    def test_cs011_flags_no_cache_environment_variables(self) -> None:
        step_env = self.cache_workflow("""
            - run: uv sync
              env:
                UV_NO_CACHE: "1"
        """)
        job_env = self.cache_workflow("- run: uv sync\n").replace(
            "    runs-on: blacksmith-4vcpu-ubuntu-2404",
            "    runs-on: blacksmith-4vcpu-ubuntu-2404\n    env:\n      PIP_NO_CACHE_DIR: true",
        )
        workflow_env = "env:\n  UV_NO_CACHE: 'yes'\n" + self.cache_workflow("- run: uv sync\n")

        for name, workflow in (("step", step_env), ("job", job_env), ("workflow", workflow_env)):
            with self.subTest(scope=name):
                self.assertIn("CS011", self.lint(workflow, mode="warn").stdout)

    def test_cs011_ignores_plain_prune_comments_and_unrelated_commands(self) -> None:
        commands = [
            "uv cache prune",
            "# uv cache prune --ci",
            "uv sync  # not --no-cache",
            "echo 'uv cache prune --ci'",
            "uv run pytest -n 4",
            "uv sync --frozen",
            "pip install -r requirements.txt",
            "npm ci --no-audit",
            "UV_NO_CACHE=0 uv sync",
            "export PIP_NO_CACHE_DIR=false",
            "echo UV_NO_CACHE=1",
            "printf PIP_NO_CACHE_DIR=true",
            "uv run pytest -n 4 --no-cov",
            "uv --no-cache version",
            "uv --no-cache cache dir",
            "pip --no-cache-dir freeze",
            "echo 'docs && uv sync --no-cache .'",
            'echo "uv cache prune --ci; done"',
        ]
        for command in commands:
            with self.subTest(command=command):
                workflow = self.cache_workflow(f"- run: |\n    {command}\n")

                self.assertNotIn("CS011", self.lint(workflow, mode="warn").stdout)

    def test_cs011_job_env_overrides_workflow_env(self) -> None:
        overridden = "env:\n  UV_NO_CACHE: '1'\n" + self.cache_workflow("- run: uv sync\n").replace(
            "    runs-on: blacksmith-4vcpu-ubuntu-2404",
            "    runs-on: blacksmith-4vcpu-ubuntu-2404\n    env:\n      UV_NO_CACHE: '0'",
        )
        enabled = "env:\n  UV_NO_CACHE: '0'\n" + self.cache_workflow("- run: uv sync\n").replace(
            "    runs-on: blacksmith-4vcpu-ubuntu-2404",
            "    runs-on: blacksmith-4vcpu-ubuntu-2404\n    env:\n      UV_NO_CACHE: '1'",
        )

        self.assertNotIn("CS011", self.lint(overridden, mode="warn").stdout)
        self.assertIn("CS011", self.lint(enabled, mode="warn").stdout)

    def test_cs011_joins_shell_line_continuations(self) -> None:
        workflow = self.cache_workflow("- run: |\n    uv sync \\\n      --frozen \\\n      --no-cache\n")

        self.assertIn("CS011", self.lint(workflow, mode="warn").stdout)

    def test_cs011_skips_jobs_that_do_not_use_cloudsmith(self) -> None:
        workflow = self.cache_workflow("- run: uv cache prune --ci\n", setup=False)

        self.assertNotIn("CS011", self.lint(workflow, mode="warn").stdout)

    def test_cs011_respects_job_exemption(self) -> None:
        workflow = self.cache_workflow("- run: uv cache prune --ci\n").replace(
            "    runs-on: blacksmith-4vcpu-ubuntu-2404",
            "    runs-on: blacksmith-4vcpu-ubuntu-2404\n    env:\n      CLOUDSMITH_LINT_EXEMPT: reviewed",
        )

        self.assertNotIn("CS011", self.lint(workflow, mode="warn").stdout)

    def test_cs010_requires_matching_package_cache_suffix_warmer(self) -> None:
        pr_workflow = """
            on: pull_request
            jobs:
              script-tests:
                runs-on: ubuntu-latest
                permissions:
                  contents: read
                  id-token: write
                steps:
                  - uses: actions/checkout@v4
                  - uses: astral-sh/setup-uv@v7
                    with:
                      enable-cache: false
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                    with:
                      python-repository: georgian-main
                      package-cache: true
                      cache-key-suffix: script-tests
                  - run: uv run --no-project --with pytest pytest
        """
        default_warmer = """
            on:
              push:
                branches: [main]
            jobs:
              warm:
                runs-on: ubuntu-latest
                permissions:
                  contents: read
                  id-token: write
                steps:
                  - uses: actions/checkout@v4
                  - uses: astral-sh/setup-uv@v7
                    with:
                      enable-cache: false
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                    with:
                      python-repository: georgian-main
                      package-cache: true
                  - run: uv sync
        """
        matching_warmer = dedent(default_warmer).replace(
            "package-cache: true",
            "package-cache: true\n          cache-key-suffix: script-tests",
        )
        result = self.lint(
            dedent(pr_workflow),
            mode="warn",
            files={".github/workflows/warm.yml": dedent(default_warmer)},
        )
        self.assertIn("CS010", result.stdout)
        self.assertIn("script-tests", result.stdout)

        result = self.lint(
            dedent(pr_workflow),
            mode="warn",
            files={".github/workflows/warm.yml": matching_warmer},
        )
        self.assertNotIn("CS010", result.stdout)

    def test_cs012_flags_double_caching_with_package_cache(self) -> None:
        double_node = """
            on: push
            jobs:
              build:
                runs-on: ubuntu-latest
                permissions:
                  contents: read
                  id-token: write
                steps:
                  - uses: actions/checkout@v4
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                    with:
                      npm-repository: georgian-main
                      package-cache: true
                  - uses: actions/setup-node@v4
                    with:
                      node-version: 22
                      cache: npm
                  - run: npm ci
        """
        double_uv = """
            on: push
            jobs:
              test:
                runs-on: ubuntu-latest
                permissions:
                  contents: read
                  id-token: write
                steps:
                  - uses: actions/checkout@v4
                  - uses: astral-sh/setup-uv@v7
                    with:
                      enable-cache: true
                      prune-cache: false
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                    with:
                      python-repository: georgian-main
                      package-cache: true
                  - run: uv sync
        """
        for name, workflow in (("node", double_node), ("uv", double_uv)):
            with self.subTest(ecosystem=name):
                result = self.lint(workflow, mode="warn")
                self.assertIn("CS012", result.stdout)
                self.assertIn("twice", result.stdout)

    def test_cs009_flags_uncached_bun_install_and_accepts_package_cache(self) -> None:
        uncached = """
            on: push
            jobs:
              build:
                runs-on: ubuntu-latest
                permissions:
                  contents: read
                  id-token: write
                steps:
                  - uses: actions/checkout@v4
                  - uses: georgian-io/terraform-infra/.github/actions/setup-cloudsmith@main
                    with:
                      npm-repository: georgian-main
                  - uses: oven-sh/setup-bun@v2
                  - run: bun install --frozen-lockfile
        """
        cached = uncached.replace(
            "npm-repository: georgian-main",
            "npm-repository: georgian-main\n          package-cache: true",
        )
        self.assertIn("CS009", self.lint(uncached, mode="warn").stdout)
        self.assertNotIn("CS009", self.lint(cached, mode="warn").stdout)

    def test_error_codes_fail_selected_rules_in_warn_mode(self) -> None:
        cs001_only = """
            on: push
            jobs:
              test:
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/checkout@v4
                  - run: npm ci
        """
        cs011_workflow = self.cache_workflow("- run: uv cache prune --ci\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wf = root / ".github" / "workflows"
            wf.mkdir(parents=True)
            (wf / "ci.yml").write_text(textwrap.dedent(cs001_only).lstrip(), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--root", str(root), "--mode", "warn", "--error-codes", "CS011"],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("::warning", result.stdout)
            self.assertNotIn("::error", result.stdout)

            (wf / "ci.yml").write_text(textwrap.dedent(cs011_workflow).lstrip(), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--root", str(root), "--mode", "warn", "--error-codes", "CS011"],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("::error", result.stdout)
            self.assertIn("CS011", result.stdout)


if __name__ == "__main__":
    unittest.main()
