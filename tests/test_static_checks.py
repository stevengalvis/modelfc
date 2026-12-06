import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
CI = REPO / "ops/ci"
RUNNER = CI / "run_static_checks.py"


class StaticChecksTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="modelfc-static-test-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.git_env = {
            key: value for key, value in os.environ.items() if not key.startswith("GIT_")
        }
        self.git("init", "--quiet")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, env=self.git_env, check=True)

    def write(self, name, content="", *, track=True):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if track:
            self.git("add", "--", name)
        return path

    def run_checks(self, runner=RUNNER, *, fixture=True, expected=0):
        root = self.root if fixture else REPO
        result = subprocess.run(
            [sys.executable, "-B", str(runner), "--root", str(root)],
            cwd=root, env=self.git_env if fixture else None,
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(expected, result.returncode, result.stdout + result.stderr)
        return result.stdout

    def test_current_checkout(self):
        output = self.run_checks(fixture=False)
        self.assertIn("check_reachable: PASS", output)
        self.assertIn("check_md_links: PASS", output)

    def test_tracked_unreached_code_and_test_imports(self):
        self.write("src/demo/__init__.py")
        self.write("src/demo/__main__.py")
        self.write("src/demo/unused.py")
        self.write("ops/bounded_worker/isolated.py", "import demo.unused\n")
        self.write("tests/test_demo.py", "import demo.unused\n")
        self.write("ops/test_demo.py", "import demo.unused\n")
        self.write("ops/bounded_worker/test_demo.py", "import demo.unused\n")
        self.write("src/demo/untracked.py", track=False)
        output = self.run_checks(expected=1)
        self.assertEqual(
            [
                "  Unreached Python file: ops/bounded_worker/isolated.py",
                "  Unreached Python file: src/demo/unused.py",
            ],
            [line for line in output.splitlines() if "Unreached Python file:" in line],
        )

    def test_roots_and_literal_edges(self):
        self.write(".github/workflows/test.yml", "run: python -m demo.entry\n")
        self.write("deploy/api.service", "ExecStart=uvicorn demo.api:app\n")
        self.write("deploy/probe.timer", "ExecStart=python ops/bounded_worker/probe.py\n")
        self.write("deploy/worker.conf", 'module = "demo.configured"\n')
        self.write("scripts/launch.sh", "python -m demo.shell\n")
        self.write("ops/launch.py", "import demo.ops_import\n")
        self.write("src/demo/__main__.py", "from demo import main_import\n")
        self.write(
            "src/demo/entry.py",
            "from . import sibling\n"
            "from importlib import import_module as load\n"
            "from importlib.util import spec_from_file_location\n"
            "import runpy\n"
            "load('demo.dynamic')\n"
            "load('.relative', package=__package__)\n"
            "__import__('demo.builtin')\n"
            "__import__('demo', fromlist=['from_list'])\n"
            "spec_from_file_location('fixture', 'src/demo/file_loaded.py')\n"
            "runpy.run_path(path_name='script.py')\n"
            "runpy.run_module('demo.run_module_target')\n"
            "from subprocess import run as launch\n"
            "from sys import executable\n"
            "module = 'demo.launched' if enabled else 'demo.fallback'\n"
            "launch([executable, '-B', '-m', module])\n"
            "app = 'demo.literal_app:app'\n",
        )
        for name in (
            "api", "configured", "shell", "ops_import", "main_import", "sibling",
            "dynamic", "relative", "builtin", "from_list", "file_loaded", "script",
            "literal_app", "launched", "fallback", "run_module_target",
        ):
            self.write(f"src/demo/{name}.py")
        self.write("ops/bounded_worker/probe.py")
        self.run_checks()

    def test_examples_and_unrelated_python_literals_do_not_create_edges(self):
        self.write(
            ".github/workflows/test.yml",
            "jobs: {}\n"
            "# Example only: python -m demo.comment_only\n"
            "  # Example only: python src/demo/comment_path.py\n",
        )
        self.write(
            "src/demo/__main__.py",
            "import os\n"
            "import subprocess\n"
            "from importlib import import_module as load\n"
            "flag = '-m'\n"
            "label = 'demo.label_only'\n"
            "def import_module(name): pass\n"
            "import_module('demo.fake_import')\n"
            "custom.import_module('demo.fake_attribute')\n"
            "def worker(load):\n"
            "    load('demo.shadowed_import')\n"
            "subprocess.run(['echo', '-m', 'demo.non_python'])\n"
            "os.execv('/bin/echo', ['python', '-m', 'demo.fake_exec'])\n"
            "subprocess.run(['python', 'script.py', '-m', 'demo.script_arg'])\n",
        )
        names = (
            "comment_only", "comment_path", "fake_attribute", "fake_exec",
            "fake_import", "label_only", "non_python", "script_arg", "shadowed_import",
        )
        for name in names:
            self.write(f"src/demo/{name}.py")
        output = self.run_checks(expected=1)
        self.assertEqual(
            [f"  Unreached Python file: src/demo/{name}.py" for name in names],
            [line for line in output.splitlines() if "Unreached Python file:" in line],
        )

    def test_shell_roots_require_invocations(self):
        self.write(
            ".github/workflows/launch.yml",
            "        run: 'python -m demo.workflow'\n"
            '        name: "python -m demo.workflow_label"\n',
        )
        self.write(
            "scripts/launch.sh",
            'echo "-m demo.hidden" src/demo/hidden_path.py\n'
            'echo "python -m demo.quoted; python src/demo/quoted_path.py"\n'
            'python -B -m demo.entry && python -I src/demo/script.py\n'
            'python -c "pass" -m demo.program_arg\n'
            'echo done # comment; python -m demo.inline_comment\n'
            "cat <<'EOF'\n"
            'python -m demo.heredoc\n'
            'EOF\n',
        )
        self.write("src/demo/entry.py")
        self.write("src/demo/script.py")
        self.write("src/demo/workflow.py")
        names = (
            "heredoc", "hidden", "hidden_path", "inline_comment", "program_arg",
            "quoted", "quoted_path", "workflow_label",
        )
        for name in names:
            self.write(f"src/demo/{name}.py")
        output = self.run_checks(expected=1)
        self.assertEqual(
            [f"  Unreached Python file: src/demo/{name}.py" for name in names],
            [line for line in output.splitlines() if "Unreached Python file:" in line],
        )

    def test_literal_import_aliases_use_lexical_scope(self):
        self.write(
            "src/demo/__main__.py",
            "from importlib import import_module as load\n"
            "load('demo.real')\n"
            "def unrelated(load):\n"
            "    load('demo.shadowed')\n"
            "def nested():\n"
            "    load('demo.inherited')\n"
            "    from importlib import import_module as local_load\n"
            "    local_load('demo.local')\n"
            "local_load('demo.outside')\n",
        )
        for name in ("real", "inherited", "local", "shadowed", "outside"):
            self.write(f"src/demo/{name}.py")
        output = self.run_checks(expected=1)
        self.assertEqual(
            [
                "  Unreached Python file: src/demo/outside.py",
                "  Unreached Python file: src/demo/shadowed.py",
            ],
            [line for line in output.splitlines() if "Unreached Python file:" in line],
        )

    def test_folded_workflow_run_preserves_shell_boundaries(self):
        self.write(
            ".github/workflows/launch.yml",
            "jobs:\n"
            "  demo:\n"
            "    steps:\n"
            "      - run: >- # Fold consecutive lines\n"
            "          python -m\n"
            "          demo.workflow\n"
            "\n"
            "          python -m demo.paragraph\n"
            "      - run: >\n"
            "          echo first\n"
            "            python -m demo.indented\n"
            "      - run: |\n"
            "          echo first\n"
            "          python -m demo.literal\n"
            "      - run: >\n"
            "          echo\n"
            "          python -m demo.echo_argument\n",
        )
        for name in ("workflow", "paragraph", "indented", "literal", "echo_argument"):
            self.write(f"src/demo/{name}.py")
        output = self.run_checks(expected=1)
        self.assertEqual(
            ["  Unreached Python file: src/demo/echo_argument.py"],
            [line for line in output.splitlines() if "Unreached Python file:" in line],
        )

    def test_docker_exec_form_uses_literal_arguments(self):
        self.write(
            "Dockerfile",
            'FROM python:3.12\n'
            'RUN ["python", "src/demo/script with spaces.py"]\n'
            'ENTRYPOINT ["python", "-m", "demo.container"]\n'
            'CMD ["echo", "first; python -m demo.hidden"]\n',
        )
        for name in ("container", "script with spaces", "hidden"):
            self.write(f"src/demo/{name}.py")
        output = self.run_checks(expected=1)
        self.assertEqual(
            ["  Unreached Python file: src/demo/hidden.py"],
            [line for line in output.splitlines() if "Unreached Python file:" in line],
        )

    def test_exec_uses_executable_evidence(self):
        self.write(
            "src/demo/__main__.py",
            "import os\n"
            "import sys\n"
            "program = '/bin/echo'\n"
            "os.execv(program, ['echo', '-m', 'demo.fake_exec'])\n"
            "os.execv(unknown(), ['python', '-m', 'demo.unknown_exec'])\n"
            "def run():\n"
            "    program = '/usr/bin/python3'\n"
            "    os.execv(program, ['python', '-m', 'demo.real_exec'])\n"
            "os.execv(sys.executable, ['ignored', '-m', 'demo.sys_exec'])\n",
        )
        for name in ("fake_exec", "unknown_exec", "real_exec", "sys_exec"):
            self.write(f"src/demo/{name}.py")
        output = self.run_checks(expected=1)
        self.assertEqual(
            [
                "  Unreached Python file: src/demo/fake_exec.py",
                "  Unreached Python file: src/demo/unknown_exec.py",
            ],
            [line for line in output.splitlines() if "Unreached Python file:" in line],
        )

    def test_baseline_stale_after_module_becomes_reachable_or_is_removed(self):
        self.write("src/demo/unused.py")
        self.write(
            "ops/ci/reachable_baseline.json",
            json.dumps([{
                "file": "src/demo/unused.py", "owner": "operator",
                "reason": "Awaiting review.", "expiry": "9999-12-31",
            }]),
        )
        self.run_checks()
        self.write("src/demo/__main__.py", "from . import unused\n")
        message = "Stale reachability baseline: src/demo/unused.py"
        self.assertIn(message, self.run_checks(expected=1))
        self.git("rm", "--quiet", "--cached", "src/demo/unused.py")
        (self.root / "src/demo/unused.py").unlink()
        self.assertIn(message, self.run_checks(expected=1))

    def test_explicit_entrypoint_reaches_dependencies_until_expiry(self):
        self.write("ops/bounded_worker/manual.py", "from . import helper\n")
        self.write("ops/bounded_worker/helper.py")
        path = "ops/ci/ENTRYPOINTS.json"
        record = {
            "file": "ops/bounded_worker/manual.py", "owner": "operator",
            "reason": "Documented manual command.", "expiry": "9999-12-31",
        }
        self.write(path, json.dumps([record]))
        self.run_checks()
        record["expiry"] = "2000-01-01"
        self.write(path, json.dumps([record]))
        output = self.run_checks(expected=1)
        self.assertIn("ops/bounded_worker/manual.py expired on 2000-01-01", output)

    def test_relative_markdown_links(self):
        self.write("docs/target (one).md")
        self.write("docs/present.md")
        self.write(
            "docs/example.md",
            "[valid](<target (one).md#heading>) [encoded](target%20%28one%29.md)\n"
            "[external](https://example.test/a) [absolute](/not-local)\n"
            "[anchor](#heading) [mail](mailto:a@example.test)\n"
            "````markdown\n"
            "[ignored](ignored.md)\n"
            "```\n"
            "[still ignored](still-ignored.md)\n"
            "````\n"
            "~~~\n"
            "[ignored](tilde.md)\n"
            "~~~\n"
            "`[inline code](ignore.md)`\n"
            "[`present`](present.md#any-heading)\n"
            "[broken](missing.md#heading)\n"
            "[reference]: other-missing.md\n"
            "[multiline](\n"
            "  last-missing.md)\n"
            "literal ](ignored.md)\n",
        )
        self.write("docs/untracked.md", "[broken](also-missing.md)\n", track=False)
        output = self.run_checks(expected=1)
        self.assertEqual(
            [
                "  docs/example.md:14: missing relative target missing.md#heading",
                "  docs/example.md:15: missing relative target other-missing.md",
                "  docs/example.md:16: missing relative target last-missing.md",
            ],
            [line for line in output.splitlines() if "missing relative target" in line],
        )

    def test_markdown_container_fences_and_balanced_destinations(self):
        self.write("docs/present(a(b)).md")
        self.write(
            "docs/example.md",
            "> ```markdown\n"
            "> [ignored](missing-inside-fence.md)\n"
            "> ```\n"
            "- > ~~~\n"
            "  > [ignored](missing-in-list-quote.md)\n"
            "  > ~~~\n"
            "1. List item\n"
            "   ```\n"
            "   [ignored](missing-in-list.md)\n"
            "   ```\n"
            "> ```\n"
            "> [ignored](missing-in-unclosed-quote.md)\n"
            '[valid](present(a(b)).md "title") [broken](missing(a(b)).md)\n'
            "[reference]: missing-ref(a(b(c))).md\n",
        )
        output = self.run_checks(expected=1)
        self.assertEqual(
            [
                "  docs/example.md:13: missing relative target missing(a(b)).md",
                "  docs/example.md:14: missing relative target missing-ref(a(b(c))).md",
            ],
            [line for line in output.splitlines() if "missing relative target" in line],
        )

    def test_markdown_balanced_nested_labels(self):
        self.write("docs/present.md")
        self.write(
            "docs/example.md",
            "[outer [inner [nested]]](missing.md)\n"
            "[outer [inner [nested]]](present.md)\n"
            r"[escaped \[ label](also-missing.md)" "\n",
        )
        output = self.run_checks(expected=1)
        self.assertEqual(
            [
                "  docs/example.md:1: missing relative target missing.md",
                "  docs/example.md:3: missing relative target also-missing.md",
            ],
            [line for line in output.splitlines() if "missing relative target" in line],
        )

    def test_markdown_destination_character_references(self):
        self.write("docs/file&more.md")
        self.write("docs/file&amp;more.md")
        self.write("docs/file&ampunknown;more.md")
        self.write(
            "docs/example.md",
            "[named](file&amp;more.md) [numeric](file&#x26;more.md)\n"
            r"[escaped](file\&amp;more.md)" "\n"
            "[unknown reference](file&ampunknown;more.md)\n"
            "[external](https&colon;//example.test/path) [anchor](&#35;heading)\n",
        )
        self.run_checks()

    def test_markdown_code_spans_across_lines(self):
        self.write("docs/present.md")
        self.write(
            "docs/example.md",
            "Text with ``inline code\n"
            "[example](ignored.md) and a single ` backtick``.\n"
            "[A `multiline\n"
            "label`](present.md) [broken](missing.md)\n"
            "An unmatched ` before a paragraph break.\n"
            "\n"
            "[broken](also-missing.md) and another unmatched `.\n",
        )
        output = self.run_checks(expected=1)
        self.assertEqual(
            [
                "  docs/example.md:4: missing relative target missing.md",
                "  docs/example.md:7: missing relative target also-missing.md",
            ],
            [line for line in output.splitlines() if "missing relative target" in line],
        )

    def test_shell_heredocs_ignore_quoted_markers_and_consume_multiple_bodies(self):
        self.write("src/demo/__init__.py")
        self.write("src/demo/entry.py")
        self.write("src/demo/after.py")
        self.write("src/demo/orphan.py")
        self.write(
            "deploy/quoted.sh",
            '#!/bin/sh\necho "literal <<END"\npython -m demo.entry\n',
        )
        self.write(
            "deploy/multi.sh",
            "#!/bin/sh\n"
            "cat <<FIRST <<SECOND\n"
            "first body\n"
            "FIRST\n"
            "python -m demo.orphan\n"
            "SECOND\n"
            "python -m demo.after\n",
        )
        output = self.run_checks(expected=1)
        self.assertIn("Unreached Python file: src/demo/orphan.py", output)
        self.assertNotIn("src/demo/entry.py", output)
        self.assertNotIn("src/demo/after.py", output)

    def test_toml_root_with_trailing_comment_is_reachable(self):
        self.write("src/demo/__init__.py")
        self.write("src/demo/configured.py")
        self.write(
            "ops/worker.toml",
            'module = "demo.configured" # worker implementation\n',
        )
        self.run_checks()

    def test_systemd_prefixed_bare_interpreter_is_reachable(self):
        self.write("src/demo/__init__.py")
        self.write("src/demo/service.py")
        self.write(
            "deploy/demo.service",
            "[Service]\nExecStart=-python3 -m demo.service\n",
        )
        self.run_checks()

    def test_markdown_escaped_quote_and_multiline_titles_check_destinations(self):
        self.write("docs/present.md")
        self.write(
            "docs/example.md",
            '[ok](present.md "say \\"hi\\"")\n'
            '[escaped](missing-escaped.md "say \\"hi\\"")\n'
            '[multiline](missing-multiline.md "line one\n'
            'line two")\n',
        )
        output = self.run_checks(expected=1)
        self.assertEqual(
            [
                "  docs/example.md:2: missing relative target missing-escaped.md",
                "  docs/example.md:3: missing relative target missing-multiline.md",
            ],
            [line for line in output.splitlines() if "missing relative target" in line],
        )

    def test_runner_discovers_only_check_modules_and_reports_errors(self):
        runner = self.write("ops/ci/run_static_checks.py", track=False)
        shutil.copyfile(RUNNER, runner)
        self.write(
            "ops/ci/check_example.py",
            "def check(root, paths):\n    return ['example failure']\n",
        )
        self.write("ops/ci/check_import_error.py", "raise RuntimeError('import failed')\n")
        self.write("ops/ci/test_check_example.py", "raise AssertionError('test imported')\n")
        self.write("ops/ci/check_example_test.py", "raise AssertionError('test imported')\n")
        self.write("ops/ci/other_helper.py", "raise AssertionError('helper imported')\n")
        output = self.run_checks(runner, expected=1)
        self.assertEqual(
            [
                "check_example: FAIL",
                "  example failure",
                "check_import_error: FAIL",
                "  RuntimeError: import failed",
            ],
            output.splitlines(),
        )
