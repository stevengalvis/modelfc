"""Offline, isolated Git and subprocess tests of trusted fresh-release deployment."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "ops/vps/deploy_main.py"
spec = importlib.util.spec_from_file_location("deploy_main_offline", SOURCE)
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def cmd(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def effective_exec(*args):
    legacy = ("{ path=" + args[0] + " ; argv[]=" + " ".join(args)
            + " ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] "
            "; pid=0 ; code=(null) ; status=0/0 }")
    return legacy + "\nExecStartEx=" + legacy.replace("ignore_errors=no", "flags=")


def invalid_exec_ex(*args):
    value = effective_exec(*args).split("\nExecStartEx=", 1)[1]
    return [None, "[unprintable]", *(value.replace("flags=", "flags=" + flag)
            for flag in ("privileged", "no-setuid", "ignore-failure", "no-env-expand", "+")),
            value.replace("path=/usr/bin/python3", "path=/bin/sh"),
            value.replace(" ; flags=", " extra ; flags=")]


def legacy_empty_credentials(unit, interface, signatures):
    # Explicit-empty legacy fixtures supply no evidence for omitted arrays.
    if interface != "Service" or signatures != deploy.CREDENTIAL_TYPES:
        raise deploy.Failure("STATE_BOUNDARY_FAILED")
    return {name: [] for name in signatures}


class RuntimeReleaseProvenanceTest(unittest.TestCase):
    def setUp(self):
        from modelfc import ledger_storage
        self.storage = ledger_storage
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # The test host may expose /workspace as 0777. Model only its ancestors
        # as protected; all release/.git/metadata checks use real filesystem modes.
        ancestor_ids = {(p.stat().st_dev, p.stat().st_ino) for p in self.root.parents}
        real_fstat = os.fstat
        def fixture_fstat(fd):
            info = real_fstat(fd)
            if (info.st_dev, info.st_ino) in ancestor_ids:
                fields = list(info)
                fields[0] &= ~0o022
                return os.stat_result(fields)
            return info
        stub = patch.object(ledger_storage.os, "fstat", side_effect=fixture_fstat)
        stub.start()
        self.addCleanup(stub.stop)
        self.releases = self.root / "releases"
        self.releases.mkdir(mode=0o755)
        for stub in (patch.object(ledger_storage, "DEPLOYMENT_RELEASES", self.releases),
                     patch.object(ledger_storage.pwd, "getpwnam",
                                  return_value=type("Account", (), {"pw_uid": os.geteuid()})())):
            stub.start()
            self.addCleanup(stub.stop)

    def release(self, sha, nonce="1" * 12):
        release = self.releases / (sha + "-" + nonce)
        (release / ".git").mkdir(parents=True, mode=0o755)
        (release / "src/modelfc").mkdir(parents=True)
        (release / "src/modelfc/ledger_storage.py").touch()
        deploy.release_metadata(release, sha, create=True)
        return release

    def read(self, release):
        with patch.object(self.storage, "__file__", str(release / "src/modelfc/ledger_storage.py")):
            return self.storage.git_commit_sha()

    def test_successive_nonce_releases_ignore_git_ownership_rejection(self):
        first = self.release("a" * 40)
        second = self.release("b" * 40, "2" * 12)
        current = self.root / "current"
        with patch.object(self.storage.subprocess, "run", side_effect=subprocess.CalledProcessError(
                128, "git", stderr="detected dubious ownership")) as git:
            for release in (first, second):
                current.unlink(missing_ok=True)
                current.symlink_to(release, target_is_directory=True)
                self.assertEqual(self.read(current), release.name[:40])
            git.assert_not_called()

    def test_invalid_missing_or_writable_metadata_never_supplies_a_sha(self):
        release = self.release("a" * 40)
        metadata = release / ".git/modelfc-deployed-sha"
        for value in ("b" * 40, "a" * 39, "a" * 40 + "\n", "z" * 40, None):
            if metadata.exists():
                metadata.chmod(0o644)
                metadata.unlink()
            if value is not None:
                metadata.write_text(value)
                metadata.chmod(0o444)
            with self.subTest(value=value), patch.object(self.storage.subprocess, "run",
                    side_effect=subprocess.CalledProcessError(128, "git")):
                self.assertEqual(self.read(release), "unknown")
        metadata.write_text("a" * 40)
        for mode in (0o644, 0o666):
            metadata.chmod(mode)
            with self.subTest(mode=mode), patch.object(self.storage.subprocess, "run",
                    return_value=subprocess.CompletedProcess([], 0, stdout="git-fallback\n")):
                self.assertEqual(self.read(release), "git-fallback")
        metadata.unlink()
        outside = self.root / "outside"
        outside.write_text("a" * 40)
        outside.chmod(0o444)
        metadata.symlink_to(outside)
        with patch.object(self.storage.subprocess, "run", side_effect=subprocess.CalledProcessError(128, "git")):
            self.assertEqual(self.read(release), "unknown")

    def test_development_checkout_retains_git_fallback(self):
        development = self.root / "development"
        (development / "src/modelfc").mkdir(parents=True)
        with patch.object(self.storage.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout="abc123\n")) as git:
            self.assertEqual(self.read(development), "abc123")
            git.assert_called_once()

    def test_provenance_fixtures_are_outside_source_tree(self):
        self.assertFalse(self.root.is_relative_to(SOURCE.parents[2]))


class FreshReleaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.deploy_root = self.root / "deployment"
        self.releases = self.deploy_root / "releases"
        self.releases.mkdir(parents=True)
        self.current = self.deploy_root / "current"
        self.control = self.root / "control"
        self.control.mkdir()
        (self.control / "reports").mkdir(mode=0o700)
        self.legacy = self.root / "old-checkout"
        self.legacy.mkdir()
        (self.legacy / "E1_2627.csv").write_text("historical evidence unchanged\n")
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "capture.json").write_text("immutable evidence\n")
        cmd("git", "init", "--bare", "--initial-branch=main", str(self.remote))
        cmd("git", "init", "--initial-branch=main", str(self.seed))
        cmd("git", "config", "user.email", "offline@example.invalid", cwd=self.seed)
        cmd("git", "config", "user.name", "Offline Tester", cwd=self.seed)
        cmd("git", "remote", "add", "origin", str(self.remote), cwd=self.seed)
        (self.seed / ".gitignore").write_text(".venv/\n__pycache__/\n*.pyc\n")
        (self.seed / "requirements.txt").write_text("example>=1\n")
        (self.seed / "requirements-deploy.lock").write_text("--require-hashes\n--only-binary=:all:\n")
        (self.seed / "example.txt").write_text("one\n")
        package = self.seed / "src/modelfc"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "ledger_storage.py").write_bytes(
            (SOURCE.parents[2] / "src/modelfc/ledger_storage.py").read_bytes())
        cmd("git", "add", ".", cwd=self.seed)
        cmd("git", "commit", "-m", "initial", cwd=self.seed)
        cmd("git", "push", "-u", "origin", "main", cwd=self.seed)
        self.a = cmd("git", "rev-parse", "HEAD", cwd=self.seed)
        (self.seed / "example.txt").write_text("two\n")
        cmd("git", "add", ".", cwd=self.seed)
        cmd("git", "commit", "-m", "second", cwd=self.seed)
        cmd("git", "push", "origin", "main", cwd=self.seed)
        self.b = cmd("git", "rev-parse", "HEAD", cwd=self.seed)
        self.staging = self.root / "acquisition"
        self.mount_events = []
        self.created = []
        self.tested = []
        self.real_tests = deploy.tests
        self.real_acquisition = deploy.run_acquisition
        self.patches = [patch.object(deploy, "CONTROL", self.control),
                        patch.object(deploy, "api_handoff"),
                        patch.object(deploy, "ACQUISITION", self.staging),
                        patch.object(deploy, "REMOTE", str(self.remote)),
                        patch.object(deploy, "acquisition_mount", side_effect=self.fake_mount),
                        patch.object(deploy, "run_acquisition", side_effect=lambda ident, previous:
                                     deploy.staged_acquisition(ident, previous, remote=str(self.remote))),
                        patch.object(deploy, "dependencies", side_effect=self.fake_dependencies),
                        patch.object(deploy, "tests", side_effect=self.fake_tests)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def fake_mount(self, action, ident):
        self.mount_events.append(action)
        if action == "mount":
            if self.staging.exists():
                raise deploy.Failure("STATE_BOUNDARY_FAILED")
            self.staging.mkdir()
        elif action == "unmount":
            shutil.rmtree(self.staging)
        elif not self.staging.is_dir():
            raise deploy.Failure("STATE_BOUNDARY_FAILED")

    def fake_dependencies(self, release):
        self.created.append(release)
        (release / ".venv/bin").mkdir(parents=True)
        (release / ".venv/bin/python").write_text("fresh runtime")
        return "INSTALLED"

    def fake_tests(self, release, sha):
        self.tested.append((release, sha))
        return 600

    def run_deploy(self, sha):
        return deploy.deploy(sha, root=self.deploy_root, releases=self.releases,
                             current=self.current, control=self.control,
                             remote=str(self.remote), check_boundary=lambda: None,
                             test_runner=deploy.tests, tip_reader=lambda _: sha)

    def test_wait_revalidation_retains_lock_and_rejects_changed_boundaries(self):
        for fault,reason in (("source","SOURCE_INVALID"),("target","ADMISSION_TARGET_SUPERSEDED"),
                             ("boundary","STATE_BOUNDARY_FAILED"),("interrupt",None)):
            with self.subTest(fault=fault):
                request=self.control/"test-request.json"
                output=self.control/"reports/test-result.json"
                failure=self.control/"last-test-failure.json"
                for path in (request,output,failure):path.write_bytes(b"retained evidence")
                changed=[False]
                def boundary():
                    if changed[0] and fault == "boundary":
                        raise deploy.Failure("STATE_BOUNDARY_FAILED")
                def tip(_):return self.a if changed[0] and fault == "target" else self.b
                def admission(*,revalidate):
                    # Another descriptor cannot take the still-held deployment lock.
                    with (self.control/"deploy.lock").open("a+") as lock:
                        with self.assertRaises(BlockingIOError):
                            deploy.fcntl.flock(lock,deploy.fcntl.LOCK_EX|deploy.fcntl.LOCK_NB)
                    changed[0]=True
                    if fault == "source":
                        (self.created[-1]/"example.txt").write_text("changed during wait")
                    if fault == "interrupt":raise KeyboardInterrupt
                    revalidate()
                    self.fail("changed admission boundary accepted")
                def runner(release,sha,*,revalidate):
                    return self.real_tests(release,sha,request=request,output=output,revalidate=revalidate)
                with patch.object(deploy,"tests",side_effect=runner), patch.object(
                        deploy,"test_admission_window",side_effect=admission), patch.object(deploy,"run_service") as service:
                    def invoke():
                        return deploy.deploy(self.b,root=self.deploy_root,releases=self.releases,
                            current=self.current,control=self.control,remote=str(self.remote),
                            check_boundary=boundary,tip_reader=tip)
                    if fault == "interrupt":
                        with self.assertRaises(KeyboardInterrupt):invoke()
                    else:
                        result=invoke()
                        self.assertEqual(result["reason"],reason)
                        self.assertEqual(result["tests_run"],0)
                        self.assertEqual(result["status"],"FAIL")
                    service.assert_not_called()
                for path in (request,output,failure):self.assertEqual(path.read_bytes(),b"retained evidence")
                with (self.control/"deploy.lock").open("a+") as lock:
                    deploy.fcntl.flock(lock,deploy.fcntl.LOCK_EX|deploy.fcntl.LOCK_NB)
                self.assertEqual(list(self.releases.iterdir()),[])

    def test_acquisition_precedes_persistent_candidate_and_preserves_git(self):
        original = deploy.staged_acquisition
        def staged(*args, **kwargs):
            self.assertEqual(list(self.releases.iterdir()), [])
            result = original(*args, **kwargs)
            self.assertTrue((self.staging / "repo/.git").is_dir())
            self.assertEqual(deploy.git_env(self.staging / "repo")["TMPDIR"], str(self.staging / "tmp"))
            return result
        with patch.object(deploy, "staged_acquisition", side_effect=staged):
            result = self.run_deploy(self.a)  # Queued SHA older than fetched main.
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(deploy.head(self.current.resolve()), self.a)
        deploy.verify_source(self.current.resolve(), self.a)
        self.assertTrue((self.current / ".git/objects").is_dir())
        self.assertFalse(self.staging.exists())
        self.assertEqual(self.mount_events[-1], "unmount")

    def test_acquisition_failures_preserve_active_and_retained_releases(self):
        self.assertEqual(self.run_deploy(self.a)["status"], "PASS")
        before = os.readlink(self.current)
        retained = set(self.releases.iterdir())
        for label, error in (("bytes", OSError(28, "capacity")),
                             ("inodes", OSError(28, "inode capacity")),
                             ("fetch", deploy.Failure("FETCH_FAILED"))):
            with self.subTest(label=label), patch.object(deploy, "run_acquisition", side_effect=error):
                result = self.run_deploy(self.b)
            self.assertEqual(result["status"], "FAIL")
            self.assertIn(result["reason"], ("STORAGE_LIMIT_FAILED", "FETCH_FAILED"))
            self.assertEqual(len(self.created), 1)
            self.assertEqual(len(self.tested), 1)
            self.assertEqual(os.readlink(self.current), before)
            self.assertEqual(set(self.releases.iterdir()), retained)
            self.assertFalse(self.staging.exists())

    def test_unmount_failure_blocks_dependencies_tests_and_promotion(self):
        def fail_unmount(action, ident):
            if action == "unmount":
                raise deploy.Failure("STATE_BOUNDARY_FAILED")
            self.fake_mount(action, ident)
        with patch.object(deploy, "acquisition_mount", side_effect=fail_unmount):
            result = self.run_deploy(self.b)
        self.assertEqual(result["reason"], "STATE_BOUNDARY_FAILED")
        self.assertEqual(list(self.releases.iterdir()), [])
        self.assertEqual(self.created, [])
        self.assertEqual(self.tested, [])
        self.assertFalse(self.current.exists())
        self.assertTrue(self.staging.exists())  # Deliberate fail-closed stale state.

    def test_export_failure_cleans_only_attempt(self):
        self.run_deploy(self.a)
        before = os.readlink(self.current)
        retained = set(self.releases.iterdir())
        def fail(repo, release):
            (release / "partial").write_bytes(b"incomplete")
            raise OSError(28, "full")
        with patch.object(deploy, "export_repository", side_effect=fail):
            result = self.run_deploy(self.b)
        self.assertEqual(result["reason"], "STORAGE_LIMIT_FAILED")
        self.assertEqual(os.readlink(self.current), before)
        self.assertEqual(set(self.releases.iterdir()), retained)
        self.assertFalse(self.staging.exists())
        self.assertEqual(len(self.created), 1)
        self.assertEqual(len(self.tested), 1)

    def test_staged_export_limits_block_execution(self):
        original = deploy.run_acquisition.side_effect
        for limit in ("bytes", "entries"):
            with self.subTest(limit=limit):
                def large(ident, previous):
                    result = original(ident, previous)
                    if limit == "bytes":
                        with (self.staging / "repo/large").open("wb") as stream:
                            stream.truncate(128 * 1024**2 + 1)
                    return result
                with patch.object(deploy, "run_acquisition", side_effect=large), patch.object(
                        deploy, "MAX_EXPORT_ENTRIES", 1 if limit == "entries" else 16384):
                    result = self.run_deploy(self.b)
                self.assertEqual(result["reason"], "STORAGE_LIMIT_FAILED")
                self.assertFalse(self.current.exists())
                self.assertEqual(list(self.releases.iterdir()), [])
                self.assertFalse(self.staging.exists())
                self.assertEqual(self.created, [])
                self.assertEqual(self.tested, [])

    def test_export_preserves_source_symlinks_without_following(self):
        (self.seed / "external").symlink_to(self.state, target_is_directory=True)
        cmd("git", "add", "external", cwd=self.seed)
        cmd("git", "commit", "-m", "symlink", cwd=self.seed)
        cmd("git", "push", "origin", "main", cwd=self.seed)
        sha = cmd("git", "rev-parse", "HEAD", cwd=self.seed)
        self.assertEqual(self.run_deploy(sha)["status"], "PASS")
        self.assertTrue((self.current / "external").is_symlink())
        self.assertEqual(os.readlink(self.current / "external"), str(self.state))
        self.assertEqual((self.state / "capture.json").read_text(), "immutable evidence\n")

    def test_export_reverifies_source_at_permanent_path(self):
        original = deploy.export_repository
        def alter(repo, release):
            original(repo, release)
            (release / "example.txt").write_text("changed")
        with patch.object(deploy, "export_repository", side_effect=alter):
            self.assertEqual(self.run_deploy(self.b)["reason"], "SOURCE_INVALID")
        self.assertEqual(self.created, [])
        self.assertEqual(self.tested, [])
        self.assertFalse(self.current.exists())
        self.assertEqual(list(self.releases.iterdir()), [])

    def test_stale_staging_fails_closed_and_is_not_removed(self):
        self.staging.mkdir()
        (self.staging / "foreign").write_text("leave intact")
        self.assertEqual(self.run_deploy(self.b)["reason"], "STATE_BOUNDARY_FAILED")
        self.assertEqual((self.staging / "foreign").read_text(), "leave intact")
        self.assertEqual(self.created, [])
        self.assertEqual(self.tested, [])

    def test_candidate_collision_never_removes_existing_release(self):
        existing = self.releases / (self.b + "-" + "a" * 12)
        existing.mkdir()
        (existing / "retained").write_text("leave intact")
        with patch.object(deploy.secrets, "token_hex", return_value="a" * 12):
            self.assertEqual(self.run_deploy(self.b)["reason"], "STORAGE_LIMIT_FAILED")
        self.assertEqual((existing / "retained").read_text(), "leave intact")
        self.assertFalse(self.staging.exists())

    def test_systemd_acquisition_entrypoint_preserves_complete_offline_git_flow(self):
        staged = deploy.staged_acquisition
        def service(unit):
            prefix, suffix = deploy.ACQUISITION_SERVICE.split("{}")
            self.assertTrue(unit.startswith(prefix) and unit.endswith(suffix))
            deploy.acquire_service(unit[len(prefix):-len(suffix)])
        with patch.object(deploy, "run_acquisition", side_effect=self.real_acquisition), patch.object(
                deploy, "acquisition_boundary"), patch.object(deploy, "run_service", side_effect=service), patch.object(
                deploy, "staged_acquisition", side_effect=lambda ident, previous:
                staged(ident, previous, remote=str(self.remote))):
            result = self.run_deploy(self.a)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(deploy.head(self.current.resolve()), self.a)
        self.assertFalse(self.staging.exists())

    def test_live_descendant_blocks_candidate_cleanup_and_lock_release(self):
        self.assertEqual(self.run_deploy(self.a)["status"], "PASS")
        previous = os.readlink(self.current)
        state = {"active": False}
        events = []
        original_command = deploy.command
        def command(args, **kwargs):
            if args[:3] == ["sudo", "-n", "/usr/bin/systemctl"]:
                events.append(args[3])
                if args[3] == "start":
                    state["active"] = True
                    raise deploy.Failure("INTERNAL_ERROR")  # systemctl wait timed out.
                return ""  # Simulate a stubborn descendant despite stop completion.
            return original_command(args, **kwargs)
        def waiting(seconds):
            self.assertTrue(state["active"])
            self.assertTrue(self.created[-1].is_dir())
            self.assertEqual(os.readlink(self.current), previous)
            self.assertTrue((self.control / "service-pending.json").exists())
            with (self.control / "deploy.lock").open("a+") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            events.append("confirmed-lock-and-candidate-retained")
            state["active"] = False  # OS/admin finally confirms cgroup termination.
        def candidate_tests(release, sha):
            deploy.run_service(deploy.SERVICE)
            self.fail("A failed termination must never produce passing tests")
        with patch.object(deploy, "PENDING_SERVICE", self.control / "service-pending.json"), patch.object(
                deploy, "command", side_effect=command), patch.object(
                deploy, "service_inactive", side_effect=lambda _: not state["active"]), patch.object(
                deploy, "time", __import__("types").SimpleNamespace(sleep=waiting)), patch.object(
                deploy, "tests", side_effect=candidate_tests), patch.object(deploy, "promote") as promote:
            result = self.run_deploy(self.b)
        self.assertEqual(result["reason"], "STATE_BOUNDARY_FAILED")
        self.assertEqual(events, ["start", "stop", "confirmed-lock-and-candidate-retained"])
        promote.assert_not_called()
        self.assertEqual(os.readlink(self.current), previous)
        self.assertEqual(list(self.releases.iterdir()), [Path(previous)])
        self.assertFalse((self.control / "service-pending.json").exists())

    def test_acquisition_resource_rejection_and_worker_failure_clean_staging(self):
        self.assertEqual(self.run_deploy(self.a)["status"], "PASS")
        previous = os.readlink(self.current)
        for failure in ("boundary", "worker"):
            with self.subTest(failure=failure), patch.object(
                    deploy, "run_acquisition", side_effect=self.real_acquisition), patch.object(
                    deploy, "acquisition_boundary", side_effect=deploy.Failure("STATE_BOUNDARY_FAILED")
                    if failure == "boundary" else None), patch.object(
                    deploy, "run_service", side_effect=deploy.Failure("INTERNAL_ERROR")) as run, patch.object(
                    deploy, "promote") as promote:
                result = self.run_deploy(self.b)
            self.assertEqual(result["reason"], "STATE_BOUNDARY_FAILED" if failure == "boundary" else "FETCH_FAILED")
            self.assertEqual(len(self.created), 1)
            self.assertEqual(len(self.tested), 1)
            self.assertFalse(self.staging.exists())
            self.assertEqual(os.readlink(self.current), previous)
            self.assertEqual(list(self.releases.iterdir()), [Path(previous)])
            promote.assert_not_called()
            if failure == "boundary":
                run.assert_not_called()

    def test_umask_0077_export_and_runtime_environment_are_nonowner_readable(self):
        module = self.seed / "src/modelfc/nested"
        module.mkdir()
        (module / "sample.py").write_text("VALUE = 42\n")
        executable = self.seed / "tool.sh"
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        outside = self.root / "outside"
        outside.mkdir(mode=0o700)
        (outside / "secret").write_text("unchanged")
        (outside / "secret").chmod(0o600)
        (self.seed / "outside-link").symlink_to(outside, target_is_directory=True)
        cmd("git", "add", ".", cwd=self.seed)
        cmd("git", "commit", "-m", "nested runtime permission fixture", cwd=self.seed)
        cmd("git", "push", "origin", "main", cwd=self.seed)
        sha = cmd("git", "rev-parse", "HEAD", cwd=self.seed)
        self.root.chmod(0o755)  # Public ancestor of the disposable deployment root.
        previous_mask = os.umask(0o077)
        try:
            release, _ = deploy.create_release(sha, releases=self.releases, remote=str(self.remote))
            cmd(sys.executable, "-m", "venv", "--without-pip", str(release / ".venv"))
            (release / ".venv/outside-link").symlink_to(outside, target_is_directory=True)
            deploy.normalize_runtime_permissions(release / ".venv")
        finally:
            os.umask(previous_mask)
        for directory, dirs, files in os.walk(release, followlinks=False):
            path = Path(directory)
            self.assertEqual(path.stat().st_mode & 0o777, 0o755)
            for name in files:
                entry = path / name
                if not entry.is_symlink():
                    self.assertEqual(entry.stat().st_mode & 0o022, 0)
                    self.assertEqual(entry.stat().st_mode & 0o444, 0o444)
        self.assertEqual((release / "tool.sh").stat().st_mode & 0o777, 0o755)
        self.assertEqual((release / "src/modelfc/nested/sample.py").stat().st_mode & 0o111, 0)
        self.assertTrue((release / "outside-link").is_symlink())
        self.assertTrue((release / ".venv/outside-link").is_symlink())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o700)
        self.assertEqual((outside / "secret").stat().st_mode & 0o777, 0o600)
        deploy.verify_source(release, sha)
        # Distinct-UID execution where the test host permits credential dropping.
        # On non-root CI the POSIX 'other' mode assertions above prove access.
        credentials = dict(user=65534, group=65534, extra_groups=[]) if os.geteuid() == 0 else {}
        environment = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(release / "src"),
                       "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_COUNT": "1",
                       "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": str(release)}
        program = ("from modelfc.nested.sample import VALUE; "
                   "from modelfc.ledger_storage import git_commit_sha; "
                   f"assert VALUE == 42; assert git_commit_sha() == {sha!r}")
        arguments = [str(release / ".venv/bin/python"), "-B", "-c", program]
        try:
            result = subprocess.run(arguments, cwd=release, env=environment, capture_output=True, **credentials)
        except PermissionError as error:
            if error.errno != 1 or not credentials:
                raise  # EACCES from a bad mode must still fail the test.
            # Some root containers cannot change UID/GID (EPERM). Retain all
            # non-owner mode assertions and run the interpreter/source check;
            # actual cross-UID execution then remains a VPS acceptance check.
            result = subprocess.run(arguments, cwd=release, env=environment, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_ancestor_distinguishes_exit_status_and_errors(self):
        self.assertTrue(deploy.ancestor(self.seed, self.a, self.b))
        self.assertFalse(deploy.ancestor(self.seed, self.b, self.a))
        for code, output in ((128, b""), (-9, b""), (0, b"unexpected"),
                             (1, b"unexpected"), ("1", b"")):
            with self.subTest(code=code, output=output), patch.object(
                    deploy.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], code, stdout=output)):
                with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
                    deploy.ancestor(self.seed, self.a, self.b)
        for error in (OSError("execution failure"), subprocess.TimeoutExpired("git", 120)):
            with self.subTest(error=type(error).__name__), patch.object(
                    deploy.subprocess, "run", side_effect=error):
                with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
                    deploy.ancestor(self.seed, self.a, self.b)

    def test_supersession_git_error_cannot_test_or_promote_older_release(self):
        self.run_deploy(self.b)
        previous = os.readlink(self.current)
        original_run = subprocess.run
        for failure in (128, OSError("execution failure"),
                        subprocess.TimeoutExpired("git", 120)):
            def fail_supersession(args, **kwargs):
                if args[-4:] == ["merge-base", "--is-ancestor", self.a, self.b]:
                    # Discovery also tests a against main, so fail only the
                    # second occurrence, the actual rollback protection check.
                    calls[0] += 1
                    if calls[0] == 2:
                        if isinstance(failure, Exception):
                            raise failure
                        return subprocess.CompletedProcess(args, failure, stdout=b"")
                return original_run(args, **kwargs)
            calls = [0]
            with self.subTest(failure=str(failure)), patch.object(
                    deploy.subprocess, "run", side_effect=fail_supersession), patch.object(
                    deploy, "promote") as promote:
                result = self.run_deploy(self.a)
                promote.assert_not_called()
            self.assertEqual(result["reason"], "SOURCE_INVALID")
            self.assertEqual(result["status"], "FAIL")
            self.assertEqual(result["tests_status"], "NOT_RUN")
            self.assertEqual(os.readlink(self.current), previous)
            self.assertEqual(len(self.tested), 1)

    def test_forward_direct_and_multicommit_descendants(self):
        self.assertEqual(self.run_deploy(self.a)["status"], "PASS")
        self.assertEqual(self.run_deploy(self.b)["status"], "PASS")
        for index in range(2):
            (self.seed / "example.txt").write_text(f"forward {index}\n")
            cmd("git", "add", ".", cwd=self.seed)
            cmd("git", "commit", "-m", "forward", cwd=self.seed)
        tip = cmd("git", "rev-parse", "HEAD", cwd=self.seed)
        cmd("git", "push", "origin", "main", cwd=self.seed)
        self.assertEqual(self.run_deploy(tip)["status"], "PASS")
        self.assertEqual(deploy.head(self.current.resolve()), tip)

    def test_divergent_merged_side_branch_never_tests_or_promotes(self):
        self.assertEqual(self.run_deploy(self.b)["status"], "PASS")
        previous = os.readlink(self.current)
        cmd("git", "checkout", "-b", "side", self.a, cwd=self.seed)
        (self.seed / "side.txt").write_text("side branch\n")
        cmd("git", "add", ".", cwd=self.seed)
        cmd("git", "commit", "-m", "side", cwd=self.seed)
        side = cmd("git", "rev-parse", "HEAD", cwd=self.seed)
        cmd("git", "checkout", "main", cwd=self.seed)
        cmd("git", "merge", "--no-ff", "side", "-m", "merge side", cwd=self.seed)
        cmd("git", "push", "origin", "main", cwd=self.seed)
        with patch.object(deploy, "dependencies") as dependencies, patch.object(
                deploy, "tests") as tests, patch.object(deploy, "promote") as promote:
            result = self.run_deploy(side)
            dependencies.assert_not_called()
            tests.assert_not_called()
            promote.assert_not_called()
        self.assertEqual((result["status"], result["reason"]), ("FAIL", "SOURCE_INVALID"))
        self.assertEqual(os.readlink(self.current), previous)

    def test_forward_ancestry_error_never_tests_or_promotes(self):
        self.assertEqual(self.run_deploy(self.a)["status"], "PASS")
        previous = os.readlink(self.current)
        original = deploy.ancestor
        calls = []
        def fail_forward(release, older, newer, **kwargs):
            calls.append((older, newer))
            if (older, newer) == (self.a, self.b) and calls.count((older, newer)) == 2:
                raise deploy.Failure("SOURCE_INVALID")
            return original(release, older, newer, **kwargs)
        with patch.object(deploy, "ancestor", side_effect=fail_forward), patch.object(
                deploy, "dependencies") as dependencies, patch.object(
                deploy, "tests") as tests, patch.object(deploy, "promote") as promote:
            result = self.run_deploy(self.b)
            dependencies.assert_not_called()
            tests.assert_not_called()
            promote.assert_not_called()
        self.assertEqual((result["status"], result["reason"]), ("FAIL", "SOURCE_INVALID"))
        self.assertEqual(os.readlink(self.current), previous)

    def test_exact_sha_creates_independent_git_and_promotes_atomically(self):
        result = self.run_deploy(self.b)
        self.assertEqual((result["status"], result["reason"], result["final_sha"],
                          result["promotion_status"], result["tests_run"]),
                         ("PASS", "OK", self.b, "PROMOTED", 600))
        release = self.created[0]
        self.assertTrue(self.current.is_symlink())
        self.assertEqual(os.readlink(self.current), str(release))
        self.assertEqual(release.parent, self.releases)
        self.assertTrue((release / ".git/objects").is_dir())
        self.assertEqual(cmd("git", "rev-parse", "--git-dir", cwd=release), ".git")
        self.assertEqual(cmd("git", "rev-parse", "HEAD", cwd=release), self.b)
        self.assertFalse((release / "E1_2627.csv").exists())
        self.assertEqual((self.legacy / "E1_2627.csv").read_text(), "historical evidence unchanged\n")
        self.assertEqual((self.state / "capture.json").read_text(), "immutable evidence\n")

    def test_same_sha_does_not_rebuild_or_test(self):
        self.run_deploy(self.b)
        release = self.created[0]
        result = self.run_deploy(self.b)
        self.assertEqual((result["status"], result["reason"], result["tests_run"],
                          result["release_created"], os.readlink(self.current)),
                         ("PASS", "ALREADY_CURRENT", 0, False, str(release)))
        self.assertEqual(len(self.created), 1)
        self.assertEqual(len(self.tested), 1)

    def test_diagnostics_never_authorize_promotion_and_success_still_promotes(self):
        self.run_deploy(self.a)
        previous = os.readlink(self.current)
        request = self.control / "test-request.json"
        output = self.control / "reports/test-result.json"
        diagnostics = {"failures":0,"errors":0,"test_ids":[],"truncated":False,
                       "classification":"TIMEOUT", "count_known":False, "last_test_id":None}
        def report(*args):
            value = json.loads(request.read_text())
            output.write_text(json.dumps(dict(sha=value["sha"], release_id=value["release_id"],
                tests_status="FAIL", tests_run=1, state_boundary_enforced=True, diagnostics=diagnostics)))
        def runner(release, sha):
            return self.real_tests(release, sha, request=request, output=output)
        with patch.object(deploy, "test_admission_window"), patch.object(deploy, "tests", side_effect=runner), patch.object(deploy, "run_service", side_effect=report):
            result = self.run_deploy(self.b)
        self.assertEqual((result["status"], result["reason"], result["promotion_status"]),
                         ("FAIL", "TESTS_FAILED", "NOT_ATTEMPTED"))
        self.assertEqual(os.readlink(self.current), previous)
        self.assertEqual(result["failure_diagnostics"]["classification"], "TIMEOUT")
        self.assertIsNone(result["failure_diagnostics"]["tests_run"])
        self.assertTrue((self.control / "last-test-failure.json").is_file())
        self.assertEqual(self.run_deploy(self.b)["promotion_status"], "PROMOTED")

    def test_cleanup_failure_drops_optional_test_evidence_preserving_original_reason(self):
        self.run_deploy(self.a)
        info = dict(classification="TIMEOUT", count_known=False, tests_run=None,
                    failures=None, errors=None, test_ids=[], truncated=False, last_test_id=None)
        with patch.object(deploy, "tests", side_effect=deploy.Failure("TESTS_FAILED", 0, info)), \
             patch.object(deploy.shutil, "rmtree", side_effect=OSError("private error")):
            result = self.run_deploy(self.b)
        self.assertEqual(result["reason"], "INTERNAL_ERROR")
        self.assertNotIn("failure_diagnostics", result)
        self.assertEqual(result["promotion_status"], "NOT_ATTEMPTED")

    def test_older_main_event_superseded_without_switching(self):
        self.run_deploy(self.b)
        release = self.created[0]
        result = self.run_deploy(self.a)
        self.assertEqual((result["status"], result["reason"], result["final_sha"]),
                         ("SUPERSEDED", "SUPERSEDED", self.b))
        self.assertEqual(os.readlink(self.current), str(release))
        self.assertEqual(list(self.releases.iterdir()), [release])
        self.assertEqual(len(self.tested), 1)

    def test_wrong_sha_rejected_before_checkout(self):
        result = self.run_deploy("d" * 40)
        self.assertEqual(result["reason"], "SHA_NOT_ON_MAIN")
        self.assertFalse(self.current.exists())
        self.assertEqual(list(self.releases.iterdir()), [])
        self.assertEqual(self.created, [])

    def test_invalid_sha_and_lock_busy(self):
        self.assertEqual(self.run_deploy("../bad")["reason"], "INVALID_REQUEST")
        with (self.control / "deploy.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_deploy(self.b)["reason"], "DEPLOYMENT_BUSY")

    def test_locked_inode_survives_test_service_and_concurrent_run_stays_busy(self):
        lock_path = self.control / "deploy.lock"
        def test_while_locked(release, sha):
            inode = lock_path.stat().st_ino
            self.assertEqual(self.run_deploy(sha)["reason"], "DEPLOYMENT_BUSY")
            self.assertEqual(lock_path.stat().st_ino, inode)
            self.assertTrue(lock_path.exists())
            return 7
        with patch.object(deploy, "tests", side_effect=test_while_locked):
            result = self.run_deploy(self.b)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["tests_run"], 7)

    def test_active_sha_must_belong_to_fetched_main(self):
        self.run_deploy(self.a)
        release = self.created[0]
        (release / "example.txt").write_text("local-only change\n")
        cmd("git", "-c", "user.email=offline@example.invalid", "-c",
            "user.name=Offline Tester", "commit", "-am", "local", cwd=release)
        self.assertEqual(self.run_deploy(self.b)["reason"], "SOURCE_INVALID")
        self.assertEqual(os.readlink(self.current), str(release))

    def test_local_only_active_commit_is_not_superseded_successfully(self):
        self.run_deploy(self.a)
        release = self.created[0]
        (release / "example.txt").write_text("local-only change\n")
        cmd("git", "-c", "user.email=offline@example.invalid", "-c",
            "user.name=Offline Tester", "commit", "-am", "local", cwd=release)
        local_sha = cmd("git", "rev-parse", "HEAD", cwd=release)
        renamed = release.with_name(local_sha + release.name[40:])
        release.rename(renamed)
        self.current.unlink()
        self.current.symlink_to(renamed)
        result = self.run_deploy(self.a)
        self.assertEqual((result["status"], result["reason"], result["final_sha"]),
                         ("FAIL", "ACTIVE_SHA_NOT_ON_MAIN", local_sha))
        self.assertEqual(os.readlink(self.current), str(renamed))
        self.assertEqual(list(self.releases.iterdir()), [renamed])

    def test_release_id_collision_never_deletes_preexisting_release(self):
        preexisting = self.releases / (self.b + "-000000000000")
        preexisting.mkdir()
        (preexisting / "note").write_text("keep")
        with patch.object(deploy.secrets, "token_hex", return_value="000000000000"):
            result = self.run_deploy(self.b)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual((preexisting / "note").read_text(), "keep")

    def test_source_from_existing_checkout_never_copied(self):
        (self.legacy / ".venv").mkdir()
        (self.legacy / ".venv/old-package").write_text("obsolete")
        (self.legacy / "__pycache__").mkdir()
        (self.legacy / "__pycache__/payload.pyc").write_bytes(b"ignored")
        (self.legacy / ".git").mkdir()
        (self.legacy / ".git/config").write_text("untrusted config")
        self.run_deploy(self.b)
        release = self.created[0]
        self.assertFalse((release / ".venv/old-package").exists())
        self.assertFalse((release / "__pycache__").exists())
        self.assertNotEqual((release / ".git/config").read_text(), "untrusted config")
        self.assertTrue((self.legacy / "__pycache__/payload.pyc").exists())

    def test_fetch_failure_and_broken_current_fail_without_mutating_legacy(self):
        original = deploy.git
        def fail_fetch(release, *args, **kwargs):
            if args[0] == "fetch":
                raise deploy.Failure("FETCH_FAILED")
            return original(release, *args, **kwargs)
        with patch.object(deploy, "git", side_effect=fail_fetch):
            result = self.run_deploy(self.b)
        self.assertEqual(result["reason"], "FETCH_FAILED")
        self.assertFalse(self.current.exists())
        self.assertEqual(list(self.releases.iterdir()), [])
        self.assertEqual((self.legacy / "E1_2627.csv").read_text(), "historical evidence unchanged\n")

    def test_dependency_failure_does_not_promote_or_reuse_old_venv(self):
        self.run_deploy(self.a)
        previous = self.created[0]
        def fail(release):
            self.assertNotEqual(release, previous)
            (release / ".venv").mkdir()
            raise deploy.Failure("DEPENDENCY_SYNC_FAILED")
        with patch.object(deploy, "dependencies", side_effect=fail):
            result = self.run_deploy(self.b)
        self.assertEqual((result["reason"], result["dependency_sync"]),
                         ("DEPENDENCY_SYNC_FAILED", "NOT_ATTEMPTED"))
        self.assertEqual(os.readlink(self.current), str(previous))
        self.assertEqual(list(self.releases.iterdir()), [previous])
        self.assertTrue((previous / ".venv/bin/python").exists())

    def test_dependency_backend_cannot_modify_reviewed_source_and_pass(self):
        self.run_deploy(self.a)
        previous = self.created[0]
        for hidden_flag in (None, "--assume-unchanged", "--skip-worktree"):
            with self.subTest(hidden_flag=hidden_flag):
                def mutate(release):
                    self.fake_dependencies(release)
                    (release / "example.txt").write_text("changed by package build\n")
                    if hidden_flag:
                        cmd("git", "update-index", hidden_flag, "example.txt", cwd=release)
                    return "INSTALLED"
                with patch.object(deploy, "dependencies", side_effect=mutate):
                    result = self.run_deploy(self.b)
                self.assertEqual((result["status"], result["reason"]), ("FAIL", "SOURCE_INVALID"))
                self.assertEqual(os.readlink(self.current), str(previous))
                self.assertEqual(list(self.releases.iterdir()), [previous])
                self.assertEqual(len(self.tested), 1)

    def test_source_checked_again_after_tests_and_before_promotion(self):
        self.run_deploy(self.a)
        previous = self.created[0]
        def mutate_in_test(release, sha):
            (release / "example.txt").write_text("tampered during testing\n")
            return 600
        with patch.object(deploy, "tests", side_effect=mutate_in_test):
            result = self.run_deploy(self.b)
        self.assertEqual((result["status"], result["reason"]), ("FAIL", "SOURCE_INVALID"))
        self.assertEqual(os.readlink(self.current), str(previous))

    def test_dependency_backend_cannot_inject_ignored_importable_source(self):
        def inject(release):
            self.fake_dependencies(release)
            cache = release / "src/modelfc/__pycache__/payload.pyc"
            cache.parent.mkdir(parents=True)
            cache.write_bytes(b"unreviewed bytecode")
            return "INSTALLED"
        with patch.object(deploy, "dependencies", side_effect=inject):
            result = self.run_deploy(self.b)
        self.assertEqual((result["status"], result["reason"]), ("FAIL", "SOURCE_INVALID"))
        self.assertFalse(self.current.exists())
        self.assertFalse(self.tested)

    def test_failed_tests_and_zero_tests_never_promote(self):
        self.run_deploy(self.a)
        previous = self.created[0]
        for failure in (deploy.Failure("TESTS_FAILED", 31), 0):
            with self.subTest(failure=failure):
                with patch.object(deploy, "tests", side_effect=(
                        [failure] if isinstance(failure, Exception) else None),
                        return_value=failure if isinstance(failure, int) else None):
                    result = self.run_deploy(self.b)
                self.assertEqual(result["reason"], "TESTS_FAILED")
                self.assertEqual(result["tests_status"], "FAIL")
                self.assertEqual(os.readlink(self.current), str(previous))
                self.assertEqual(list(self.releases.iterdir()), [previous])

    def test_failed_candidate_retry_gets_new_clean_release(self):
        with patch.object(deploy, "tests", side_effect=deploy.Failure("TESTS_FAILED")):
            first = self.run_deploy(self.b)
        self.assertEqual(first["status"], "FAIL")
        self.assertEqual(list(self.releases.iterdir()), [])
        second = self.run_deploy(self.b)
        self.assertEqual(second["status"], "PASS")

    def test_promotion_keeps_previous_and_checks_target(self):
        self.run_deploy(self.a)
        previous = self.created[0]
        self.run_deploy(self.b)
        self.assertEqual(set(self.releases.iterdir()), set(self.created))
        self.assertEqual(os.readlink(self.current), str(self.created[1]))
        self.assertTrue(previous.is_dir())
        self.current.unlink()
        self.current.symlink_to(self.legacy, target_is_directory=True)
        self.assertEqual(self.run_deploy(self.b)["reason"], "SOURCE_INVALID")

    def test_failed_postpublication_check_preserves_pinned_candidate(self):
        self.assertEqual(self.run_deploy(self.a)["status"], "PASS")
        previous = self.created[0]
        original_current_release = deploy.current_release
        original_replace = os.replace
        pinned = []
        selections = []

        def track_replace(source, destination):
            # Both selection and rollback replace a symlink atomically. There
            # must be no missing-current interval between them.
            if destination == self.current:
                self.assertTrue(self.current.is_symlink())
                selections.append(os.readlink(source))
            return original_replace(source, destination)

        def fail_after_launcher_pin(*args, **kwargs):
            if self.current.is_symlink() and self.created[-1] != previous:
                candidate = self.created[-1]
                if os.readlink(self.current) == str(candidate):
                    # A trusted launcher resolves the physical release while
                    # current selects it, then verification fails.
                    pinned.append(Path(os.readlink(self.current)))
                    self.assertEqual((pinned[0] / "example.txt").read_text(), "two\n")
                    raise deploy.Failure("FINAL_SHA_MISMATCH")
            return original_current_release(*args, **kwargs)

        with patch.object(deploy, "current_release", side_effect=fail_after_launcher_pin), patch.object(
                deploy.os, "replace", side_effect=track_replace):
            result = self.run_deploy(self.b)
        candidate = self.created[1]
        self.assertEqual(pinned, [candidate])
        self.assertEqual(selections, [str(candidate), str(previous)])
        self.assertEqual(os.readlink(self.current), str(previous))
        self.assertEqual((result["status"], result["reason"], result["final_sha"],
                          result["promotion_status"], result["previous_sha"]),
                         ("FAIL", "PROMOTION_FAILED", self.a, "NOT_ATTEMPTED", self.a))
        self.assertEqual(set(self.releases.iterdir()), {previous, candidate})
        self.assertEqual((pinned[0] / "example.txt").read_text(), "two\n")
        self.assertEqual((pinned[0] / ".git/modelfc-deployed-sha").read_text(), self.b)
        self.assertEqual((self.legacy / "E1_2627.csv").read_text(), "historical evidence unchanged\n")
        self.assertEqual((self.state / "capture.json").read_text(), "immutable evidence\n")

    def test_failure_before_publication_still_cleans_candidate(self):
        self.assertEqual(self.run_deploy(self.a)["status"], "PASS")
        previous = self.created[0]
        # Promotion's protected marker check fails before current could select
        # the candidate; only this run's incomplete candidate may be removed.
        with patch.object(deploy, "promote", side_effect=deploy.Failure("FINAL_SHA_MISMATCH")):
            result = self.run_deploy(self.b)
        self.assertEqual((result["status"], result["reason"]), ("FAIL", "FINAL_SHA_MISMATCH"))
        self.assertEqual(os.readlink(self.current), str(previous))
        self.assertEqual(list(self.releases.iterdir()), [previous])

    def test_uncertain_atomic_replace_retains_possible_published_candidate(self):
        self.assertEqual(self.run_deploy(self.a)["status"], "PASS")
        previous = self.created[0]
        original_replace = os.replace
        attempted = False

        def replace_then_report_failure(source, destination):
            nonlocal attempted
            original_replace(source, destination)
            if destination == self.current and not attempted:
                attempted = True
                self.assertEqual(os.readlink(self.current), str(self.created[-1]))
                raise OSError("publication completed before reported failure")

        with patch.object(deploy.os, "replace", side_effect=replace_then_report_failure):
            result = self.run_deploy(self.b)
        self.assertTrue(attempted)
        self.assertEqual((result["status"], result["reason"]), ("FAIL", "PROMOTION_FAILED"))
        self.assertEqual(os.readlink(self.current), str(previous))
        self.assertEqual(set(self.releases.iterdir()), set(self.created))
        self.assertEqual((self.created[1] / "example.txt").read_text(), "two\n")

    def test_controller_metadata_is_exclusive_verified_and_promotion_required(self):
        release, _ = deploy.create_release(self.b, releases=self.releases, remote=str(self.remote))
        metadata = release / ".git/modelfc-deployed-sha"
        self.assertEqual(metadata.read_bytes(), self.b.encode())
        self.assertEqual(metadata.stat().st_mode & 0o777, 0o444)
        deploy.verify_source(release, self.b)
        with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
            deploy.release_metadata(release, self.b, create=True)
        metadata.chmod(0o644)
        metadata.write_text(self.a)
        metadata.chmod(0o444)
        with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
            deploy.promote(release, self.b, current=self.current, releases=self.releases)
        self.assertFalse(self.current.exists())

    def test_provenance_resolves_through_current_symlink(self):
        self.run_deploy(self.b)
        code = "from modelfc.ledger_storage import git_commit_sha; print(git_commit_sha())"
        env = dict(os.environ, PYTHONPATH=str(self.current / "src"))
        observed = subprocess.run([sys.executable, "-c", code], cwd=self.current,
                                  env=env, capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(observed, self.b)

    def test_fixed_report_is_sanitized(self):
        with patch.object(deploy, "tests", side_effect=RuntimeError("apiKey=offline-secret")):
            value = self.run_deploy(self.b)
        self.assertEqual(value["reason"], "INTERNAL_ERROR")
        self.assertEqual(set(value), set(deploy.FIELDS))
        self.assertNotIn("offline-secret", json.dumps(value))
        self.assertEqual(list(self.releases.iterdir()), [])

    def test_reviewed_lock_identity_and_rejections(self):
        release, _ = deploy.create_release(self.b, releases=self.releases, remote=str(self.remote))
        deploy.checkout_release(release, self.b)
        lock = release / "requirements-deploy.lock"
        original = lock.read_bytes()
        deploy.verify_dependency_lock(release, self.b)
        for kind in ("missing", "symlink", "altered"):
            with self.subTest(kind=kind):
                lock.unlink()
                if kind == "symlink":
                    lock.symlink_to(self.seed / lock.name)
                elif kind == "altered":
                    lock.write_bytes(original + b"changed")
                with self.assertRaisesRegex(deploy.Failure, "DEPENDENCY_SYNC_FAILED"):
                    deploy.verify_dependency_lock(release, self.b)
                if lock.exists() or lock.is_symlink():
                    lock.unlink()
                lock.write_bytes(original)
        # File exists in the worktree but is absent from the requested tree.
        cmd("git", "rm", lock.name, cwd=release)
        cmd("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-m", "remove lock", cwd=release)
        lock.write_bytes(original)
        with self.assertRaisesRegex(deploy.Failure, "DEPENDENCY_SYNC_FAILED"):
            deploy.verify_dependency_lock(release, deploy.head(release))

    def test_low_space_prevents_candidate_creation(self):
        usage = shutil._ntuple_diskusage(2**32, 0, deploy.MIN_FREE_BYTES - 1)
        with patch.object(deploy.shutil, "disk_usage", return_value=usage), patch.object(
                deploy, "create_release") as create:
            result = self.run_deploy(self.b)
        self.assertEqual(result["reason"], "STORAGE_LIMIT_FAILED")
        create.assert_not_called()
        self.assertFalse(self.current.exists())

    def test_environment_limit_prevents_tests_and_cleans_only_candidate(self):
        self.run_deploy(self.a)
        previous = os.readlink(self.current)
        tested = len(self.tested)
        with patch.object(deploy, "verify_venv_size", side_effect=deploy.Failure("STORAGE_LIMIT_FAILED")):
            result = self.run_deploy(self.b)
        self.assertEqual(result["reason"], "STORAGE_LIMIT_FAILED")
        self.assertEqual(len(self.tested), tested)
        self.assertEqual(os.readlink(self.current), previous)
        self.assertEqual(list(self.releases.iterdir()), [Path(previous)])
        self.assertEqual((self.state / "capture.json").read_text(), "immutable evidence\n")

    def test_source_verified_before_dependency_execution(self):
        original = deploy.checkout_release
        def corrupt(release, sha):
            original(release, sha)
            (release / "requirements-deploy.lock").write_text("unreviewed")
        with patch.object(deploy, "checkout_release", side_effect=corrupt):
            result = self.run_deploy(self.b)
        self.assertEqual(result["reason"], "SOURCE_INVALID")
        self.assertEqual(self.created, [])
        self.assertEqual(self.tested, [])


class IsolatedBoundaryTest(unittest.TestCase):
    def setUp(self):
        admission = patch.object(deploy, "test_admission_window")
        admission.start(); self.addCleanup(admission.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.control = self.root / "control"
        self.control.mkdir()
        (self.control / "reports").mkdir(mode=0o700)
        self.releases = self.root / "releases"
        self.releases.mkdir()
        self.sha = "a" * 40
        self.release = self.releases / (self.sha + "-123456789abc")
        self.release.mkdir()
        (self.release / "requirements-deploy.lock").write_text("reviewed fixture lock\n")
        account = type("Account", (), {"pw_gid": 1001})()
        group = type("Group", (), {"gr_gid": 1001})()
        for stub in (patch.object(deploy, "bus_properties", side_effect=legacy_empty_credentials),
                     patch.object(deploy.pwd, "getpwnam", return_value=account),
                     patch.object(deploy.grp, "getgrnam", return_value=group),
                     patch.object(deploy.os, "getgrouplist", return_value=[1001]),
                     patch.object(deploy, "PENDING_SERVICE", self.control / "service-pending.json"),
                     patch.object(deploy, "service_inactive", return_value=True)):
            stub.start()
            self.addCleanup(stub.stop)
        lock_check = patch.object(deploy, "verify_dependency_lock")
        lock_check.start()
        self.addCleanup(lock_check.stop)

    def test_nss_group_allowlist_and_lookup_failures_block_services(self):
        deploy.deployment_account_groups()
        cases = [
            ("docker", patch.object(deploy.os, "getgrouplist", return_value=[1001, 999])),
            ("sudo", patch.object(deploy.os, "getgrouplist", return_value=[1001, 27])),
            ("arbitrary", patch.object(deploy.os, "getgrouplist", return_value=[1001, 2345])),
            ("missing expected", patch.object(deploy.os, "getgrouplist", return_value=[])),
            ("NSS failure", patch.object(deploy.os, "getgrouplist", side_effect=OSError())),
            ("account missing", patch.object(deploy.pwd, "getpwnam", side_effect=KeyError())),
            ("group missing", patch.object(deploy.grp, "getgrnam", side_effect=KeyError())),
            ("wrong primary", patch.object(deploy.pwd, "getpwnam",
                return_value=type("Account", (), {"pw_gid": 0})())),
        ]
        for label, stub in cases:
            with self.subTest(case=label), stub, patch.object(deploy, "command") as commands, patch.object(
                    deploy, "tests") as tests, patch.object(deploy, "promote") as promote:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependency_boundary(self.release, releases=self.releases)
                result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                    current=self.root / "current", control=self.control,
                    check_boundary=lambda: deploy.boundary(
                        root=self.root, releases=self.releases, control=self.control),
                    test_runner=tests)
                self.assertEqual(result["reason"], "STATE_BOUNDARY_FAILED")
                commands.assert_not_called()
                tests.assert_not_called()
                promote.assert_not_called()
                self.assertFalse((self.root / "current").exists())

    def test_report_read_rejects_symlinks_nonregular_and_oversize_before_parse(self):
        output = self.control / "reports/result.json"
        target = self.control / "target.json"
        target.write_text('{"tests_run": 1}')
        for kind in ("symlink", "fifo", "directory", "oversize"):
            with self.subTest(kind=kind):
                if kind == "symlink":
                    output.symlink_to(target)
                elif kind == "fifo":
                    os.mkfifo(output)
                elif kind == "directory":
                    output.mkdir()
                else:
                    output.write_bytes(b"x" * 4097)
                with patch.object(deploy.json, "loads") as parse:
                    with self.assertRaises((OSError, deploy.Failure)):
                        deploy.read_test_report(output)
                    parse.assert_not_called()
                if kind == "directory":
                    output.rmdir()
                else:
                    output.unlink()
        output.write_text('{"tests_run": 1}')
        self.assertEqual(deploy.read_test_report(output), {"tests_run": 1})
        self.assertEqual(target.read_text(), '{"tests_run": 1}')

    def test_report_growth_still_uses_bounded_read(self):
        output = self.control / "reports/result.json"
        output.write_bytes(b"x" * 4097)
        fake_stat = type("Info", (), {"st_mode": 0o100600, "st_size": 10})()
        with patch.object(deploy.os, "fstat", return_value=fake_stat), patch.object(
                deploy.json, "loads") as parse:
            with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                deploy.read_test_report(output)
            parse.assert_not_called()

    def test_untrusted_release_roots_prevent_deployment(self):
        identity = type("Person", (), {"pw_name": "modelfc-deploy"})()
        real_stat = os.stat
        for bad_path in (self.root, self.releases):
            for kind in ("owner", "group_write", "world_write", "symlink"):
                def owned_stat(path, *args, **kwargs):
                    result = real_stat(path, *args, **kwargs)
                    if str(path) in map(str, (self.root, self.releases, self.control,
                                             self.control / "reports")):
                        uid, mode = 1001, result.st_mode
                        if str(path) == str(bad_path):
                            if kind == "owner":
                                uid = 1002
                            elif kind == "group_write":
                                mode |= 0o020
                            elif kind == "world_write":
                                mode |= 0o002
                            elif kind == "symlink":
                                mode = 0o120777
                        return type("Owned", (), {"st_uid": uid, "st_mode": mode})()
                    return result
                with self.subTest(path=bad_path, kind=kind), patch.object(
                        deploy.os, "geteuid", return_value=1001), patch.object(
                        deploy.pwd, "getpwuid", return_value=identity), patch.object(
                        deploy.os, "access", return_value=False), patch.object(
                        deploy.os, "stat", side_effect=owned_stat), patch.object(
                        deploy, "command") as command, patch.object(
                        deploy, "create_release") as create, patch.object(
                        deploy, "promote") as promote:
                    result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                        current=self.root / "current", control=self.control,
                        check_boundary=lambda: deploy.boundary(root=self.root,
                            releases=self.releases, control=self.control))
                    self.assertEqual(result["reason"], "STATE_BOUNDARY_FAILED")
                    command.assert_not_called()
                    create.assert_not_called()
                    promote.assert_not_called()

    def test_invalid_reports_modes_prevent_tests_and_promotion(self):
        reports = self.control / "reports"
        identity = type("Person", (), {"pw_name": "modelfc-deploy"})()
        real_stat = os.stat
        def owned_stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if str(path) in map(str, (self.root, self.releases, self.control, reports)):
                return type("Owned", (), {"st_uid": 1001, "st_mode": result.st_mode})()
            return result
        # No owner access, no owner write, and extra group/world permissions.
        for mode in (0o000, 0o500, 0o600, 0o720, 0o702, 0o750, 0o705):
            reports.chmod(mode)
            try:
                with self.subTest(mode=oct(mode)), patch.object(
                        deploy.os, "geteuid", return_value=1001), patch.object(
                        deploy.pwd, "getpwuid", return_value=identity), patch.object(
                        deploy.os, "access", return_value=False), patch.object(
                        deploy.os, "stat", side_effect=owned_stat), patch.object(
                        deploy, "command") as command, patch.object(
                        deploy, "tests") as tests, patch.object(deploy, "promote") as promote:
                    result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                        current=self.root / "current", control=self.control,
                        check_boundary=lambda: deploy.boundary(root=self.root,
                            releases=self.releases, control=self.control), test_runner=tests)
                    self.assertEqual(result["reason"], "STATE_BOUNDARY_FAILED")
                    command.assert_not_called()
                    tests.assert_not_called()
                    promote.assert_not_called()
                    self.assertEqual(reports.stat().st_mode & 0o777, mode)
            finally:
                reports.chmod(0o700)


    def test_storage_preflight_exact_boundary_and_error(self):
        for available in (deploy.MIN_FREE_BYTES, deploy.MIN_FREE_BYTES + 1):
            with patch.object(deploy.shutil, "disk_usage", return_value=
                    shutil._ntuple_diskusage(2**32, 0, available)):
                deploy.storage_preflight(self.release)
        with patch.object(deploy.shutil, "disk_usage", side_effect=OSError("private error")):
            with self.assertRaisesRegex(deploy.Failure, "STORAGE_LIMIT_FAILED"):
                deploy.storage_preflight(self.release)

    def test_second_space_check_prevents_install(self):
        def create(args, **kwargs):
            (self.release / ".venv/bin").mkdir(parents=True)
            (self.release / ".venv/bin/python").write_text("runtime")
            (self.release / ".venv/pyvenv.cfg").write_text("config")
            return ""
        with patch.object(deploy, "storage_preflight", side_effect=[None, deploy.Failure("STORAGE_LIMIT_FAILED")]), patch.object(
                deploy, "command", side_effect=create) as run:
            with self.assertRaisesRegex(deploy.Failure, "STORAGE_LIMIT_FAILED"):
                deploy.dependencies(self.release, check_boundary=lambda _: None)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][:3], ["/usr/bin/python3", "-m", "venv"])

    def test_environment_size_logical_allocated_and_entries(self):
        venv = self.release / ".venv"
        venv.mkdir()
        target = venv / "file"
        target.write_bytes(b"small")
        deploy.verify_venv_size(venv)
        for field in ("logical", "allocated", "entries"):
            class Entry:
                path = str(target)
                def stat(self, *, follow_symlinks):
                    self_outer.assertFalse(follow_symlinks)
                    return type("Info", (), dict(st_mode=0o100600,
                        st_size=deploy.MAX_VENV_BYTES + 1 if field == "logical" else 1,
                        st_blocks=deploy.MAX_VENV_BYTES // 512 + 1 if field == "allocated" else 1))()
            self_outer = self
            from contextlib import nullcontext
            count = deploy.MAX_VENV_ENTRIES + 1 if field == "entries" else 1
            with self.subTest(field=field), patch.object(deploy.os, "scandir", return_value=nullcontext(iter([Entry()] * count))):
                with self.assertRaisesRegex(deploy.Failure, "STORAGE_LIMIT_FAILED"):
                    deploy.verify_venv_size(venv)

    def test_environment_measurement_does_not_follow_symlinks(self):
        venv = self.release / ".venv"
        venv.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        with (outside / "huge").open("wb") as output:
            output.truncate(deploy.MAX_VENV_BYTES + 1)
        (venv / "external-directory").symlink_to(outside)
        (venv / "python").symlink_to(sys.executable)
        deploy.verify_venv_size(venv)
        self.assertTrue((outside / "huge").exists())

    def test_dependency_tmpfs_requires_exact_effective_limits(self):
        expected = self.dependency_properties()
        correct = " ".join(sorted(deploy.DEPENDENCY_TMPFS))
        with patch.object(deploy, "command", return_value=expected):
            deploy.dependency_boundary(self.release, releases=self.releases)
        for value in ("", "/tmp", correct.replace("268435456", "536870912"),
                      correct.replace("16384", "0"), correct + " /other:rw,size=1M",
                      correct.replace("rw", "ro")):
            properties = expected.replace(next(line for line in expected.splitlines()
                if line.startswith("TemporaryFileSystem=")), "TemporaryFileSystem=" + value)
            with self.subTest(value=value), patch.object(deploy, "command", return_value=properties):
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependency_boundary(self.release, releases=self.releases)
        unit = (SOURCE.parents[2] / "deploy/modelfc-postmerge-dependencies@.service").read_text()
        for entry in deploy.DEPENDENCY_TMPFS:
            self.assertIn("TemporaryFileSystem=" + entry, unit)

    def test_workflow_preserves_locked_ci_and_bounds_ssh(self):
        workflow = (SOURCE.parents[2] / ".github/workflows/tests.yml").read_text()
        for value in ("runs-on: ubuntu-24.04", 'python-version: "3.12"',
                      "--require-hashes --only-binary=:all: --no-cache-dir -r requirements-deploy.lock",
                      "--check-installed", "-m pip check", "needs: [test, frontend]", "timeout-minutes: 75",
                      "-o ConnectTimeout=15", "-o ServerAliveInterval=15", "-o ServerAliveCountMax=4",
                      '"STORAGE_LIMIT_FAILED"'):
            self.assertIn(value, workflow)
        self.assertNotIn("-r requirements.txt", workflow)

    def test_dependency_timeout_covers_internal_budgets(self):
        unit = (SOURCE.parents[2] / "deploy/modelfc-postmerge-dependencies@.service").read_text()
        timeout = int(next(line.split("=", 1)[1] for line in unit.splitlines()
                           if line.startswith("TimeoutStartSec=")))
        # Git HEAD (120), Python version (15), pip install (300), pip check (30).
        self.assertGreaterEqual(timeout, 120 + 15 + 300 + 30 + 30)
        self.assertLessEqual(timeout, 540)

    def test_fresh_venv_at_permanent_release_path(self):
        (self.release / "requirements.txt").write_text("fastapi>=0.115,<1\n")
        def fake_command(args, **kwargs):
            if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                self.assertEqual(args[3], str(self.release / ".venv"))
                (self.release / ".venv/bin").mkdir(parents=True)
                (self.release / ".venv/bin/python").write_text("new")
                (self.release / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
            return "3.12"
        with patch.object(deploy, "CONTROL", self.control), patch.object(
                deploy, "command", side_effect=fake_command) as run:
            self.assertEqual(deploy.dependencies(self.release, check_boundary=lambda _: None), "INSTALLED")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0], [
                "sudo", "-n", "/usr/bin/systemctl", "start", "--wait",
                deploy.DEPENDENCY_SERVICE.format(self.release.name)])
            for call in run.call_args_list:
                if "env" in call.kwargs:
                    self.assertNotIn("ODDSPAPI_API_KEY", call.kwargs["env"])
                    self.assertNotIn("GITHUB_TOKEN", call.kwargs["env"])
        self.assertTrue((self.release / ".venv/bin/python").exists())
        with self.assertRaisesRegex(deploy.Failure, "DEPENDENCY_SYNC_FAILED"):
            deploy.dependencies(self.release)

    def test_dependency_normalizes_bootstrap_and_installed_files_under_private_umask(self):
        outside = self.root / "private-target"
        outside.write_text("do not chmod")
        outside.chmod(0o600)
        def command(args, **kwargs):
            self.assertEqual(args[:3], ["/usr/bin/python3", "-m", "venv"])
            (self.release / ".venv/bin").mkdir(parents=True)
            (self.release / ".venv/bin/python").write_text("trusted bootstrap")
            (self.release / ".venv/bin/python").chmod(0o700)
            (self.release / ".venv/pyvenv.cfg").write_text("version=3.12")
            return ""
        def install(unit):
            self.assertEqual((self.release / ".venv/bin").stat().st_mode & 0o777, 0o755)
            package = self.release / ".venv/lib/site-packages/sample"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("VALUE=1")
            (package / "link").symlink_to(outside)
        old = os.umask(0o077)
        try:
            with patch.object(deploy, "command", side_effect=command), patch.object(deploy, "run_service", side_effect=install):
                self.assertEqual(deploy.dependencies(self.release, check_boundary=lambda _: None), "INSTALLED")
        finally:
            os.umask(old)
        self.assertEqual((self.release / ".venv/lib/site-packages/sample").stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.release / ".venv/lib/site-packages/sample/__init__.py").stat().st_mode & 0o777, 0o644)
        self.assertEqual(outside.stat().st_mode & 0o777, 0o600)

    def dependency_properties(self):
        return ("Environment=\nEnvironmentFiles=\nPassEnvironment=\n"
                      "UnsetEnvironment=ODDSPAPI_API_KEY GITHUB_TOKEN SSH_AUTH_SOCK LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT PYTHONPATH PYTHONHOME\n"
                      "StandardInput=null\nUser=modelfc-deploy\nGroup=modelfc-deploy\nSupplementaryGroups=\nProtectSystem=strict\n"
                      f"ReadOnlyPaths={self.releases}\n"
                      f"ReadWritePaths={self.release / '.venv'}\n"
                      "InaccessiblePaths=/var/lib/modelfc /var/lib/modelfc/state /var/lib/modelfc/history "
                      "/var/lib/modelfc-deploy\n"
                      "PrivateTmp=no\nPrivateDevices=yes\nNoNewPrivileges=yes\nKillMode=control-group\n"
                      "TimeoutStartUSec=8min 30s\nTimeoutStopUSec=30s\nSendSIGKILL=yes\n"
                      "BindPaths=\nBindReadOnlyPaths=\nMountImages=\nLoadCredential=\nLoadCredentialEncrypted=\nImportCredential=\nSetCredential=\nSetCredentialEncrypted=\nExecCondition=\nExecStartPre=\nExecStartPost=\nExecStop=\nExecStopPost=\nAmbientCapabilities=\nTemporaryFileSystem=/tmp:rw,mode=1777,size=268435456,nr_inodes=16384 /var/tmp:rw,mode=1777,size=268435456,nr_inodes=16384\n"
                      "MemoryMax=2147483648\nTasksMax=64\n"
                      "ExecStart=" + effective_exec("/usr/bin/python3", "-I", str(deploy.TRUSTED),
                                                    "--install-dependencies", self.release.name) + "\n")

    def test_dependency_service_effective_write_boundary(self):
        properties = self.dependency_properties()
        with patch.object(deploy, "command", return_value=properties) as show:
            deploy.dependency_boundary(self.release, releases=self.releases)
            self.assertEqual(show.call_args.args[0][2],
                             deploy.DEPENDENCY_SERVICE.format(self.release.name))
            self.assertIn("NoNewPrivileges", show.call_args.args[0])
            self.assertIn("StandardInput", show.call_args.args[0])
            self.assertIn("ExecStartEx", show.call_args.args[0])
            self.assertIn("KillMode", show.call_args.args[0])
            self.assertIn("MountImages", show.call_args.args[0])
            self.assertIn("--all", show.call_args.args[0])
            self.assertIn("Group", show.call_args.args[0])
            self.assertIn("SupplementaryGroups", show.call_args.args[0])
            self.assertIn("BindReadOnlyPaths", show.call_args.args[0])
            for name in ("ExecCondition", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost", "AmbientCapabilities"):
                self.assertIn(name, show.call_args.args[0])
        for old, new in (("User=modelfc-deploy", "User=root"),
                         ("\nGroup=modelfc-deploy\n", "\nGroup=root\n"),
                         ("\nGroup=modelfc-deploy\n", "\n"),
                         ("SupplementaryGroups=\n", "SupplementaryGroups=docker\n"),
                         ("SupplementaryGroups=\n", ""),
                         ("ProtectSystem=strict", "ProtectSystem=full"),
                         (f"ReadOnlyPaths={self.releases}", "ReadOnlyPaths=/tmp"),
                         (f"ReadWritePaths={self.release / '.venv'}",
                          f"ReadWritePaths={self.releases}"),
                         (f"ReadWritePaths={self.release / '.venv'}",
                          f"ReadWritePaths={self.release / '.venv'} {self.releases.parent / 'current'}"),
                         (f"ReadWritePaths={self.release / '.venv'}\n", ""),
                         ("/var/lib/modelfc-deploy", "/tmp/control"),
                         ("/var/lib/modelfc/state", "/tmp"),
                         ("/var/lib/modelfc/history", "/tmp"),
                         ("/var/lib/modelfc ", ""),
                         ("PrivateTmp=no", "PrivateTmp=yes"),
                         ("PrivateDevices=yes", "PrivateDevices=no"),
                         ("NoNewPrivileges=yes", "NoNewPrivileges=no"),
                         ("BindPaths=", "BindPaths=/tmp:/srv/modelfc/current"),
                         ("BindReadOnlyPaths=", "BindReadOnlyPaths=/tmp:/srv/modelfc/current"),
                         ("TemporaryFileSystem=", "TemporaryFileSystem=/srv/modelfc"),
                         ("Environment=\n", "Environment=LD_PRELOAD=/tmp/evil.so\n"),
                         ("EnvironmentFiles=\n", "EnvironmentFiles=/tmp/env\n"),
                         ("PassEnvironment=\n", "PassEnvironment=LD_PRELOAD\n"),
                         ("Environment=\n", ""),
                         ("EnvironmentFiles=\n", ""),
                         ("PassEnvironment=\n", ""),
                         ("TimeoutStopUSec=30s", "TimeoutStopUSec=90s"),
                         ("TimeoutStopUSec=30s\n", ""),
                         ("TimeoutStartUSec=8min 30s", "TimeoutStartUSec=infinity"),
                         ("SendSIGKILL=yes", "SendSIGKILL=no"),
                         ("MemoryMax=2147483648", "MemoryMax=infinity"),
                         ("MemoryMax=2147483648", "MemoryMax=1073741824"),
                         ("MemoryMax=2147483648\n", ""),
                         ("TasksMax=64", "TasksMax=infinity"),
                         ("TasksMax=64", "TasksMax=128"),
                         ("TasksMax=64\n", ""),
                         ("/opt/modelfc-deploy/deploy_main.py", "/tmp/evil.py"),
                         (f"--install-dependencies {self.release.name}", "--install-dependencies other"),
                         (" ; ignore_errors=no", " --extra ; ignore_errors=no"),
                         ("path=/usr/bin/python3", "path=/bin/sh")):
            with self.subTest(old=old), patch.object(deploy, "command",
                                                     return_value=properties.replace(old, new)):
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependency_boundary(self.release, releases=self.releases)
        unit = (SOURCE.parents[2] / "deploy/modelfc-postmerge-dependencies@.service").read_text()
        for required in ("ProtectSystem=strict", "ReadOnlyPaths=/srv/modelfc/releases",
                         "ReadWritePaths=/srv/modelfc/releases/%i/.venv",
                         "InaccessiblePaths=/var/lib/modelfc-deploy",
                         "InaccessiblePaths=/var/lib/modelfc/state",
                         "InaccessiblePaths=/var/lib/modelfc/history", "NoNewPrivileges=yes",
                         "PrivateDevices=yes", "MemoryMax=2G", "TasksMax=64"):
            self.assertIn(required, unit)

    def test_dependency_group_failure_prevents_install_service_start(self):
        # These cases exercise security rejection, not host temporary-disk capacity.
        # Keep the real storage guard; supply an adequate synthetic release filesystem.
        capacity = shutil._ntuple_diskusage(2 * 1024**3, 0, 2 * 1024**3)
        for index, (old, new) in enumerate((
                ("\nGroup=modelfc-deploy\n", "\nGroup=root\n"),
                ("SupplementaryGroups=\n", "SupplementaryGroups=docker\n"))):
            candidate = self.releases / (self.sha + f"-{index:012x}")
            candidate.mkdir()
            properties = self.dependency_properties().replace(str(self.release), str(candidate))
            properties = properties.replace(self.release.name, candidate.name).replace(old, new)
            def fake_command(args, **kwargs):
                if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                    (candidate / ".venv/bin").mkdir(parents=True)
                    (candidate / ".venv/bin/python").write_text("fresh runtime")
                    (candidate / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
                    return ""
                if args[:2] == ["systemctl", "show"]:
                    return properties
                self.fail("Dependency installation must not start after a group boundary failure")
            with self.subTest(group=new), patch.object(deploy, "command", side_effect=fake_command) as run, patch.object(
                    deploy.shutil, "disk_usage", return_value=capacity) as space:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependencies(candidate, check_boundary=lambda release:
                        deploy.dependency_boundary(release, releases=self.releases))
                space.assert_called_once_with(candidate)
                self.assertEqual(run.call_count, 2)

    def test_dependency_resource_failure_prevents_install_service_start(self):
        for index, (old, new) in enumerate((
                ("Environment=\n", "Environment=LD_PRELOAD=/tmp/evil.so\n"),
                         ("EnvironmentFiles=\n", "EnvironmentFiles=/tmp/env\n"),
                         ("PassEnvironment=\n", "PassEnvironment=LD_PRELOAD\n"),
                         ("Environment=\n", ""),
                         ("EnvironmentFiles=\n", ""),
                         ("PassEnvironment=\n", ""),
                         ("TimeoutStopUSec=30s", "TimeoutStopUSec=90s"),
                ("TimeoutStopUSec=30s\n", ""),
                ("TimeoutStartUSec=8min 30s", "TimeoutStartUSec=infinity"),
                ("SendSIGKILL=yes", "SendSIGKILL=no"),
                ("MemoryMax=2147483648", "MemoryMax=infinity"),
                ("MemoryMax=2147483648", "MemoryMax=1073741824"),
                ("MemoryMax=2147483648\n", ""),
                ("TasksMax=64", "TasksMax=infinity"),
                ("TasksMax=64", "TasksMax=128"),
                ("TasksMax=64\n", ""))):
            candidate = self.releases / (self.sha + f"-{index + 10:012x}")
            candidate.mkdir()
            properties = self.dependency_properties().replace(str(self.release), str(candidate))
            properties = properties.replace(self.release.name, candidate.name).replace(old, new)
            def fake_command(args, **kwargs):
                if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                    (candidate / ".venv/bin").mkdir(parents=True)
                    (candidate / ".venv/bin/python").write_text("fresh runtime")
                    (candidate / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
                    return ""
                if args[:2] == ["systemctl", "show"]:
                    return properties
                self.fail("Dependency installation must not start after a resource boundary failure")
            with self.subTest(property=new), patch.object(
                    deploy, "command", side_effect=fake_command) as run:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependencies(candidate, check_boundary=lambda release:
                        deploy.dependency_boundary(release, releases=self.releases))
                self.assertEqual(run.call_count, 2)

    def test_dependency_killmode_failure_prevents_install_service_start(self):
        for index, (old, new) in enumerate((
                ("KillMode=control-group\n", ""),
                ("KillMode=control-group", "KillMode=process"),
                ("KillMode=control-group", "KillMode=mixed"),
                ("KillMode=control-group", "KillMode=none"),
                ("KillMode=control-group", "KillMode="),
                ("KillMode=control-group", "KillMode=unexpected"))):
            candidate = self.releases / (self.sha + f"-{index + 10:012x}")
            candidate.mkdir()
            properties = self.dependency_properties().replace(str(self.release), str(candidate))
            properties = properties.replace(self.release.name, candidate.name).replace(old, new)
            def fake_command(args, **kwargs):
                if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                    (candidate / ".venv/bin").mkdir(parents=True)
                    (candidate / ".venv/bin/python").write_text("fresh runtime")
                    (candidate / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
                    return ""
                if args[:2] == ["systemctl", "show"]:
                    return properties
                self.fail("Dependency installation must not start after a KillMode boundary failure")
            with self.subTest(property=new), patch.object(
                    deploy, "command", side_effect=fake_command) as run:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependencies(candidate, check_boundary=lambda release:
                        deploy.dependency_boundary(release, releases=self.releases))
                self.assertEqual(run.call_count, 2)

    def test_dependency_mountimages_failure_prevents_install_service_start(self):
        for index, (old, new) in enumerate((
                ("MountImages=\n", ""),
                ("MountImages=", "MountImages=/tmp/image:/opt/modelfc-deploy"),
                ("MountImages=", "MountImages=/tmp/image:/srv/modelfc/releases"),
                ("MountImages=", "MountImages=/tmp/image:/tmp"))):
            candidate = self.releases / (self.sha + f"-{index + 10:012x}")
            candidate.mkdir()
            properties = self.dependency_properties().replace(str(self.release), str(candidate))
            properties = properties.replace(self.release.name, candidate.name).replace(old, new)
            def fake_command(args, **kwargs):
                if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                    (candidate / ".venv/bin").mkdir(parents=True)
                    (candidate / ".venv/bin/python").write_text("fresh runtime")
                    (candidate / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
                    return ""
                if args[:2] == ["systemctl", "show"]:
                    return properties
                self.fail("Dependency installation must not start after a MountImages boundary failure")
            with self.subTest(property=new), patch.object(
                    deploy, "command", side_effect=fake_command) as run:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependencies(candidate, check_boundary=lambda release:
                        deploy.dependency_boundary(release, releases=self.releases))
                self.assertEqual(run.call_count, 2)

    def test_dependency_credentials_prevent_install_service_start(self):
        # Isolate this security fixture from bounded host temporary filesystems.
        # The real storage guard still runs and has separate low-space coverage.
        capacity = shutil._ntuple_diskusage(2 * 1024**3, 0, 2 * 1024**3)
        cases = [(name + "=\n", replacement) for name in
                 ("LoadCredential", "LoadCredentialEncrypted", "ImportCredential", "SetCredential", "SetCredentialEncrypted")
                 for replacement in ("", name + "=unexpected\n")]
        original = effective_exec("/usr/bin/python3", "-I", str(deploy.TRUSTED),
                                  "--install-dependencies", self.release.name).split("\nExecStartEx=", 1)[1]
        cases.extend(("ExecStartEx=" + original + "\n",
                      "" if value is None else "ExecStartEx=" + value + "\n")
                     for value in invalid_exec_ex("/usr/bin/python3", "-I", str(deploy.TRUSTED),
                                                  "--install-dependencies", self.release.name))
        cases.extend(("StandardInput=null\n",
                      "" if value is None else "StandardInput=" + value + "\n")
                     for value in (None, "", "[unprintable]", "file:/root/secret",
                                   "socket", "tty", "data", "inherit"))
        for index, (old, new) in enumerate(cases):
            candidate = self.releases / (self.sha + f"-{index + 10:012x}")
            candidate.mkdir()
            properties = self.dependency_properties().replace(old, new)
            properties = properties.replace(str(self.release), str(candidate)).replace(self.release.name, candidate.name)
            def fake_command(args, **kwargs):
                if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                    (candidate / ".venv/bin").mkdir(parents=True)
                    (candidate / ".venv/bin/python").write_text("fresh runtime")
                    (candidate / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
                    return ""
                if args[:2] == ["systemctl", "show"]:
                    return properties
                self.fail("Dependency installation must not start after a credential boundary failure")
            with self.subTest(property=new), patch.object(
                    deploy, "command", side_effect=fake_command) as run, patch.object(
                    deploy.shutil, "disk_usage", return_value=capacity) as space:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependencies(candidate, check_boundary=lambda release:
                        deploy.dependency_boundary(release, releases=self.releases))
                space.assert_called_once_with(candidate)
                self.assertEqual(run.call_count, 2)

    def test_dependency_hooks_and_ambient_caps_prevent_service_start(self):
        cases = [(name + "=\n", replacement) for name in
                 ("ExecCondition", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost", "AmbientCapabilities")
                 for replacement in ("", name + "=unexpected\n")]
        cases.extend(("AmbientCapabilities=\n", "AmbientCapabilities=" + caps + "\n")
                     for caps in ("cap_sys_admin", "cap_dac_override",
                                  "cap_sys_admin cap_dac_override"))
        for index, (old, new) in enumerate(cases):
            candidate = self.releases / (self.sha + f"-{index + 10:012x}")
            candidate.mkdir()
            properties = self.dependency_properties().replace(str(self.release), str(candidate))
            properties = properties.replace(self.release.name, candidate.name).replace(old, new)
            def fake_command(args, **kwargs):
                if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                    (candidate / ".venv/bin").mkdir(parents=True)
                    (candidate / ".venv/bin/python").write_text("fresh runtime")
                    (candidate / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
                    return ""
                if args[:2] == ["systemctl", "show"]:
                    return properties
                self.fail("Dependency installation must not start after a lifecycle/capability boundary failure")
            with self.subTest(property=new), patch.object(
                    deploy, "command", side_effect=fake_command) as run:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependencies(candidate, check_boundary=lambda release:
                        deploy.dependency_boundary(release, releases=self.releases))
                self.assertEqual(run.call_count, 2)

    def test_dependency_install_cannot_change_venv_bootstrap(self):
        mutations = ("interpreter", "symlink", "configuration")
        for index, mutation in enumerate(mutations):
            candidate = self.releases / (self.sha + f"-{index + 20:012x}")
            candidate.mkdir()
            def fake_command(args, **kwargs):
                if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                    (candidate / ".venv/bin").mkdir(parents=True)
                    (candidate / ".venv/bin/python3.12").write_text("trusted interpreter")
                    (candidate / ".venv/bin/python").symlink_to("python3.12")
                    (candidate / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
                    return ""
                if args[:4] == ["sudo", "-n", "/usr/bin/systemctl", "start"]:
                    if mutation == "interpreter":
                        (candidate / ".venv/bin/python3.12").write_text("replaced")
                    elif mutation == "symlink":
                        (candidate / ".venv/bin/python").unlink()
                        (candidate / ".venv/bin/python").symlink_to("/tmp/replaced")
                    else:
                        (candidate / ".venv/pyvenv.cfg").write_text("home = /tmp/replaced\n")
                    return ""
                self.fail(f"unexpected command: {args}")
            with self.subTest(mutation=mutation), patch.object(
                    deploy, "command", side_effect=fake_command):
                with self.assertRaisesRegex(deploy.Failure, "DEPENDENCY_SYNC_FAILED"):
                    deploy.dependencies(candidate, check_boundary=lambda _: None)

    def test_dependency_command_mismatch_prevents_install_service_start(self):
        expected = self.dependency_properties()
        for command in (
                effective_exec("/bin/sh", "-c", "/usr/bin/python3 -I " + str(deploy.TRUSTED)
                               + " --install-dependencies " + self.release.name),
                effective_exec("/usr/bin/python3", "-I", str(deploy.TRUSTED),
                               "--install-dependencies", self.release.name, "--extra"),
                effective_exec("/usr/local/bin/python3", "-I", str(deploy.TRUSTED),
                               "--install-dependencies", self.release.name)):
            properties = expected.replace("ExecStart=" + effective_exec(
                "/usr/bin/python3", "-I", str(deploy.TRUSTED),
                "--install-dependencies", self.release.name), "ExecStart=" + command)
            def fake_command(args, **kwargs):
                if args[:3] == ["/usr/bin/python3", "-m", "venv"]:
                    (self.release / ".venv/bin").mkdir(parents=True)
                    (self.release / ".venv/bin/python").write_text("fresh runtime")
                    (self.release / ".venv/pyvenv.cfg").write_text("version = 3.12\n")
                    return ""
                if args[:2] == ["systemctl", "show"]:
                    return properties
                self.fail("Dependency installation started with an untrusted command")
            with self.subTest(command=command), patch.object(deploy, "command", side_effect=fake_command) as run:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.dependencies(self.release, check_boundary=lambda release:
                        deploy.dependency_boundary(release, releases=self.releases))
                self.assertEqual(run.call_count, 2)
            shutil.rmtree(self.release / ".venv")

    def test_dependency_entrypoint_keeps_build_code_in_sandbox(self):
        (self.release / ".venv/bin").mkdir(parents=True)
        (self.release / ".venv/bin/python").write_text("new")
        (self.release / "requirements.txt").write_text("fastapi>=0.115,<1\n")
        with patch.object(deploy, "RELEASES", self.releases), patch.object(
                deploy, "head", return_value=self.sha), patch.object(
                deploy, "command", return_value="3.12") as execute, patch.object(
                deploy, "verify_dependency_tmpfs"), patch.dict(
                os.environ, {"ODDSPAPI_API_KEY": "offline-secret", "GITHUB_TOKEN": "secret"}):
            self.assertTrue(deploy.run_dependency_install(self.release.name))
            self.assertEqual(execute.call_count, 3)
            pip_install = execute.call_args_list[1]
            self.assertEqual(pip_install.args[0], [
                str(self.release / ".venv/bin/python"), "-m", "pip", "install",
                "--require-hashes", "--only-binary=:all:", "--no-cache-dir", "-r",
                str(self.release / "requirements-deploy.lock")])
            self.assertEqual(pip_install.kwargs["cwd"], "/")
            self.assertEqual(pip_install.kwargs["env"]["PIP_NO_CACHE_DIR"], "1")
            self.assertNotIn("ODDSPAPI_API_KEY", pip_install.kwargs["env"])
            self.assertNotIn("GITHUB_TOKEN", pip_install.kwargs["env"])
        with patch.object(deploy, "RELEASES", self.releases), patch.object(
                deploy, "head", return_value=self.sha), patch.object(
                deploy, "verify_dependency_tmpfs"), patch.object(
                deploy, "command", side_effect=deploy.Failure("INTERNAL_ERROR")):
            self.assertFalse(deploy.run_dependency_install(self.release.name))
        with patch.object(deploy, "RELEASES", self.releases), patch.object(deploy, "verify_dependency_tmpfs"):
            self.assertFalse(deploy.run_dependency_install("../../current"))

    def test_failed_dependency_install_keeps_failed_candidate_unpromoted(self):
        (self.release / "requirements.txt").write_text("other\n")
        with patch.object(deploy, "command", side_effect=deploy.Failure("INTERNAL_ERROR")):
            with self.assertRaisesRegex(deploy.Failure, "DEPENDENCY_SYNC_FAILED"):
                deploy.dependencies(self.release)
        self.assertFalse((self.root / "current").exists())

    def test_effective_service_properties_enforced(self):
        properties = ("Environment=PYTHONDONTWRITEBYTECODE=1\nEnvironmentFiles=\nPassEnvironment=\n"
                      "UnsetEnvironment=ODDSPAPI_API_KEY GITHUB_TOKEN SSH_AUTH_SOCK LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT PYTHONPATH PYTHONHOME\n"
                      "TimeoutStartUSec=10min 30s\nTimeoutStopUSec=30s\nSendSIGKILL=yes\n"
                      "PrivateNetwork=yes\nPrivateTmp=yes\nNoNewPrivileges=yes\nKillMode=control-group\nInaccessiblePaths=/var/lib/modelfc /var/lib/modelfc/state "
                      "/var/lib/modelfc/history /etc/modelfc-validator\nProtectSystem=strict\n"
                      f"ReadOnlyPaths={self.releases} {self.control}\nReadWritePaths="
                      f"{self.control / 'reports'}\nBindPaths=\nBindReadOnlyPaths=\nMountImages=\nLoadCredential=\nLoadCredentialEncrypted=\nImportCredential=\nSetCredential=\nSetCredentialEncrypted=\nExecCondition=\nExecStartPre=\nExecStartPost=\nExecStop=\nExecStopPost=\nAmbientCapabilities=\nTemporaryFileSystem=\n"
                      "MemoryMax=2147483648\nTasksMax=64\n"
                      "StandardInput=null\nUser=modelfc-deploy\nGroup=modelfc-deploy\nSupplementaryGroups=\nExecStart=" + effective_exec(
                          "/usr/bin/python3", "-I", str(deploy.TRUSTED), "--run-tests") + "\n")
        identity = type("Person", (), {"pw_name": "modelfc-deploy"})()
        real_stat = os.stat
        def owned_stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if str(path) in (str(self.root), str(self.releases), str(self.control), str(self.control / "reports")):
                return type("Owned", (), {"st_uid": 1001, "st_mode": result.st_mode})()
            return result
        with patch.object(deploy.os, "geteuid", return_value=1001), patch.object(
                deploy.pwd, "getpwuid", return_value=identity), patch.object(
                deploy.os, "access", return_value=False), patch.object(
                deploy.os, "stat", side_effect=owned_stat), patch.object(
                deploy, "command", return_value=properties) as show:
            deploy.boundary(root=self.root, releases=self.releases, control=self.control)
            self.assertIn("StandardInput", show.call_args.args[0])
            self.assertIn("ExecStartEx", show.call_args.args[0])
            self.assertIn("KillMode", show.call_args.args[0])
            self.assertIn("MountImages", show.call_args.args[0])
            self.assertIn("--all", show.call_args.args[0])
            self.assertIn("PrivateTmp", show.call_args.args[0])
            self.assertIn("NoNewPrivileges", show.call_args.args[0])
            self.assertIn("Group", show.call_args.args[0])
            self.assertIn("SupplementaryGroups", show.call_args.args[0])
        for mode in (None, "process", "mixed", "none", "", "unexpected"):
            changed = properties.replace("KillMode=control-group\n",
                                         "" if mode is None else f"KillMode={mode}\n")
            with self.subTest(kill_mode=mode), patch.object(
                    deploy.os, "geteuid", return_value=1001), patch.object(
                    deploy.pwd, "getpwuid", return_value=identity), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy.os, "stat", side_effect=owned_stat), patch.object(
                    deploy, "command", return_value=changed) as commands, patch.object(
                    deploy, "create_release") as create, patch.object(
                    deploy, "tests") as tests, patch.object(
                    deploy, "promote") as promote:
                result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                    current=self.root / "current", control=self.control, remote="unused",
                    check_boundary=lambda: deploy.boundary(
                        root=self.root, releases=self.releases, control=self.control))
                self.assertEqual((result["status"], result["reason"]),
                                 ("FAIL", "STATE_BOUNDARY_FAILED"))
                create.assert_not_called()
                tests.assert_not_called()
                promote.assert_not_called()
                self.assertFalse((self.root / "current").is_symlink())
                self.assertFalse((self.root / "current").exists())
                self.assertTrue(all(call.args[0][:2] == ["systemctl", "show"]
                                    for call in commands.call_args_list))
        for mode in (None, "no", "", "unexpected"):
            changed = properties.replace("PrivateTmp=yes\n",
                                         "" if mode is None else f"PrivateTmp={mode}\n")
            with self.subTest(private_tmp=mode), patch.object(
                    deploy.os, "geteuid", return_value=1001), patch.object(
                    deploy.pwd, "getpwuid", return_value=identity), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy.os, "stat", side_effect=owned_stat), patch.object(
                    deploy, "command", return_value=changed) as commands, patch.object(
                    deploy, "create_release") as create, patch.object(
                    deploy, "tests") as tests, patch.object(
                    deploy, "promote") as promote:
                result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                    current=self.root / "current", control=self.control, remote="unused",
                    check_boundary=lambda: deploy.boundary(
                        root=self.root, releases=self.releases, control=self.control))
                self.assertEqual((result["status"], result["reason"]),
                                 ("FAIL", "STATE_BOUNDARY_FAILED"))
                create.assert_not_called()
                tests.assert_not_called()
                promote.assert_not_called()
                self.assertFalse((self.root / "current").is_symlink())
                self.assertFalse((self.root / "current").exists())
                self.assertTrue(all(call.args[0][:2] == ["systemctl", "show"]
                                    for call in commands.call_args_list))
        for mode in (None, "/tmp/image:/opt/modelfc-deploy",
                     "/tmp/image:/srv/modelfc/releases", "/tmp/image:/tmp"):
            changed = properties.replace("MountImages=\n",
                                         "" if mode is None else f"MountImages={mode}\n")
            with self.subTest(mount_images=mode), patch.object(
                    deploy.os, "geteuid", return_value=1001), patch.object(
                    deploy.pwd, "getpwuid", return_value=identity), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy.os, "stat", side_effect=owned_stat), patch.object(
                    deploy, "command", return_value=changed) as commands, patch.object(
                    deploy, "create_release") as create, patch.object(
                    deploy, "tests") as tests, patch.object(
                    deploy, "promote") as promote:
                result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                    current=self.root / "current", control=self.control, remote="unused",
                    check_boundary=lambda: deploy.boundary(
                        root=self.root, releases=self.releases, control=self.control))
                self.assertEqual((result["status"], result["reason"]),
                                 ("FAIL", "STATE_BOUNDARY_FAILED"))
                create.assert_not_called()
                tests.assert_not_called()
                promote.assert_not_called()
                self.assertFalse((self.root / "current").is_symlink())
                self.assertFalse((self.root / "current").exists())
                self.assertTrue(all(call.args[0][:2] == ["systemctl", "show"]
                                    for call in commands.call_args_list))
        for name in ("LoadCredential", "LoadCredentialEncrypted", "ImportCredential", "SetCredential", "SetCredentialEncrypted"):
            self.assertIn(name, show.call_args.args[0])
        for name, mode in ((name, mode) for name in
                           ("LoadCredential", "LoadCredentialEncrypted", "ImportCredential", "SetCredential", "SetCredentialEncrypted")
                           for mode in (None, "unexpected")):
            changed = properties.replace(name + "=\n",
                                         "" if mode is None else f"{name}={mode}\n")
            with self.subTest(credential=name, value=mode), patch.object(
                    deploy.os, "geteuid", return_value=1001), patch.object(
                    deploy.pwd, "getpwuid", return_value=identity), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy.os, "stat", side_effect=owned_stat), patch.object(
                    deploy, "command", return_value=changed) as commands, patch.object(
                    deploy, "create_release") as create, patch.object(
                    deploy, "tests") as tests, patch.object(
                    deploy, "promote") as promote:
                result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                    current=self.root / "current", control=self.control, remote="unused",
                    check_boundary=lambda: deploy.boundary(
                        root=self.root, releases=self.releases, control=self.control))
                self.assertEqual((result["status"], result["reason"]),
                                 ("FAIL", "STATE_BOUNDARY_FAILED"))
                create.assert_not_called()
                tests.assert_not_called()
                promote.assert_not_called()
                self.assertFalse((self.root / "current").is_symlink())
                self.assertFalse((self.root / "current").exists())
                self.assertTrue(all(call.args[0][:2] == ["systemctl", "show"]
                                    for call in commands.call_args_list))
        for name in ("ExecCondition", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost", "AmbientCapabilities"):
            self.assertIn(name, show.call_args.args[0])
        cases = [(name, value) for name in
                 ("ExecCondition", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost", "AmbientCapabilities")
                 for value in (None, "unexpected")]
        cases.extend(("AmbientCapabilities", caps)
                     for caps in ("cap_sys_admin", "cap_dac_override",
                                  "cap_sys_admin cap_dac_override"))
        cases.extend(("ExecStartEx", value) for value in invalid_exec_ex(
            "/usr/bin/python3", "-I", str(deploy.TRUSTED), "--run-tests"))
        cases.append(("InaccessiblePaths", "/var/lib/modelfc/state /var/lib/modelfc/history /etc/modelfc-validator"))
        cases.extend(("StandardInput", value) for value in
                     (None, "", "[unprintable]", "file:/root/secret", "socket", "tty", "data", "inherit"))
        for name, mode in cases:
            original = next(line for line in properties.splitlines() if line.startswith(name + "="))
            changed = properties.replace(original + "\n",
                                         "" if mode is None else f"{name}={mode}\n")
            with self.subTest(property=name, value=mode), patch.object(
                    deploy.os, "geteuid", return_value=1001), patch.object(
                    deploy.pwd, "getpwuid", return_value=identity), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy.os, "stat", side_effect=owned_stat), patch.object(
                    deploy, "command", return_value=changed) as commands, patch.object(
                    deploy, "create_release") as create, patch.object(
                    deploy, "tests") as tests, patch.object(
                    deploy, "promote") as promote:
                result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                    current=self.root / "current", control=self.control, remote="unused",
                    check_boundary=lambda: deploy.boundary(
                        root=self.root, releases=self.releases, control=self.control))
                self.assertEqual((result["status"], result["reason"]),
                                 ("FAIL", "STATE_BOUNDARY_FAILED"))
                create.assert_not_called()
                tests.assert_not_called()
                promote.assert_not_called()
                self.assertFalse((self.root / "current").is_symlink())
                self.assertFalse((self.root / "current").exists())
                self.assertTrue(all(call.args[0][:2] == ["systemctl", "show"]
                                    for call in commands.call_args_list))
        for old, new in (("ProtectSystem=strict", "ProtectSystem=full"),
                         (f"ReadOnlyPaths={self.releases} {self.control}", "ReadOnlyPaths=/tmp"),
                         (f"ReadOnlyPaths={self.releases} {self.control}",
                          f"ReadOnlyPaths={self.releases}"),
                         ("PrivateNetwork=yes", "PrivateNetwork=no"),
                         ("NoNewPrivileges=yes", "NoNewPrivileges=no"),
                         ("NoNewPrivileges=yes", "NoNewPrivileges=unexpected"),
                         ("NoNewPrivileges=yes\n", ""),
                         ("/var/lib/modelfc/state", "/tmp"),
                         ("/var/lib/modelfc/history", "/tmp"),
                         ("/var/lib/modelfc ", ""),
                         ("User=modelfc-deploy", "User=root"),
                         ("Group=modelfc-deploy", "Group=root"),
                         ("Group=modelfc-deploy\n", ""),
                         ("SupplementaryGroups=\n", "SupplementaryGroups=docker\n"),
                         ("MemoryMax=2147483648", "MemoryMax=infinity"),
                         ("TimeoutStopUSec=30s", "TimeoutStopUSec=90s"),
                         ("TimeoutStopUSec=30s\n", ""),
                         ("Environment=PYTHONDONTWRITEBYTECODE=1\n", "Environment=LD_PRELOAD=/tmp/evil.so\n"),
                         ("EnvironmentFiles=\n", "EnvironmentFiles=/tmp/env\n"),
                         ("PassEnvironment=\n", "PassEnvironment=LD_PRELOAD\n"),
                         ("Environment=PYTHONDONTWRITEBYTECODE=1\n", ""),
                         ("EnvironmentFiles=\n", ""),
                         ("PassEnvironment=\n", ""),
                         ("TimeoutStartUSec=10min 30s", "TimeoutStartUSec=infinity"),
                         ("SendSIGKILL=yes", "SendSIGKILL=no"),
                         ("MemoryMax=2147483648", "MemoryMax=4294967296"),
                         ("MemoryMax=2147483648\n", ""),
                         ("TasksMax=64", "TasksMax=infinity"),
                         ("TasksMax=64", "TasksMax=1024"),
                         ("TasksMax=64\n", ""),
                         ("/opt/modelfc-deploy/deploy_main.py", "/tmp/evil.py"),
                         ("BindPaths=", "BindPaths=/tmp:/srv/modelfc/releases"),
                         ("BindReadOnlyPaths=", "BindReadOnlyPaths=/tmp:/srv/modelfc/current"),
                         (" ; ignore_errors=no", " --extra ; ignore_errors=no"),
                         ("path=/usr/bin/python3", "path=/bin/sh"),
                         (" ; ignore_errors=no", " ; ignore_errors=no } { path=/bin/sh"),
                         (f"ReadWritePaths={self.control / 'reports'}",
                          f"ReadWritePaths={self.control}"),
                         (f"ReadWritePaths={self.control / 'reports'}",
                          f"ReadWritePaths={self.control / 'reports'} {self.control}"),
                         (f"ReadWritePaths={self.control / 'reports'}",
                          "ReadWritePaths=/srv/modelfc")):
            with self.subTest(old=old), patch.object(deploy.os, "geteuid", return_value=1001), patch.object(
                    deploy.pwd, "getpwuid", return_value=identity), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy.os, "stat", side_effect=owned_stat), patch.object(
                    deploy, "command", return_value=properties.replace(old, new)):
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.boundary(root=self.root, releases=self.releases, control=self.control)
        for args in (("/bin/sh", "-c", "python3 -I " + str(deploy.TRUSTED) + " --run-tests"),
                     ("/usr/bin/python3", "-I", str(deploy.TRUSTED), "--run-tests", "--extra"),
                     ("/usr/local/bin/python3", "-I", str(deploy.TRUSTED), "--run-tests")):
            original = effective_exec("/usr/bin/python3", "-I", str(deploy.TRUSTED), "--run-tests")
            changed = properties.replace("ExecStart=" + original, "ExecStart=" + effective_exec(*args))
            with self.subTest(command=args), patch.object(deploy.os, "geteuid", return_value=1001), patch.object(
                    deploy.pwd, "getpwuid", return_value=identity), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy.os, "stat", side_effect=owned_stat), patch.object(
                    deploy, "command", return_value=changed):
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.boundary(root=self.root, releases=self.releases, control=self.control)

        changed = properties.replace("ExecStart=" + effective_exec(
            "/usr/bin/python3", "-I", str(deploy.TRUSTED), "--run-tests"),
            "ExecStart=" + effective_exec(
                "/bin/sh", "-c", "/usr/bin/python3 -I " + str(deploy.TRUSTED) + " --run-tests"))
        with patch.object(deploy.os, "geteuid", return_value=1001), patch.object(
                deploy.pwd, "getpwuid", return_value=identity), patch.object(
                deploy.os, "access", return_value=False), patch.object(
                deploy.os, "stat", side_effect=owned_stat), patch.object(
                deploy, "command", return_value=changed), patch.object(
                deploy, "create_release", side_effect=AssertionError("candidate must not be created")), patch.object(
                deploy, "tests", side_effect=AssertionError("tests must not execute")):
            result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                current=self.root / "current", control=self.control, remote="unused",
                check_boundary=lambda: deploy.boundary(
                    root=self.root, releases=self.releases, control=self.control))
        self.assertEqual((result["status"], result["reason"]), ("FAIL", "STATE_BOUNDARY_FAILED"))
        self.assertFalse((self.root / "current").exists())
        unit = (SOURCE.parents[2] / "deploy/modelfc-postmerge-tests.service").read_text()
        for required in ("PrivateNetwork=yes", "ProtectSystem=strict",
                         "MemoryMax=2G", "TasksMax=64",
                         "ReadOnlyPaths=/srv/modelfc/releases",
                         "ReadOnlyPaths=/var/lib/modelfc-deploy",
                         "ReadWritePaths=/var/lib/modelfc-deploy/reports",
                         "InaccessiblePaths=/var/lib/modelfc/state",
                         "InaccessiblePaths=/var/lib/modelfc/history", "KillMode=control-group"):
            self.assertIn(required, unit)

    def test_test_service_privilege_failure_prevents_tests_and_promotion(self):
        base = ("PrivateNetwork=yes\nNoNewPrivileges=yes\nInaccessiblePaths=/var/lib/modelfc /var/lib/modelfc/state "
                "/var/lib/modelfc/history /etc/modelfc-validator\nProtectSystem=strict\n"
                f"ReadOnlyPaths={self.releases} {self.control}\nReadWritePaths="
                f"{self.control / 'reports'}\nBindPaths=\nBindReadOnlyPaths=\nMountImages=\nLoadCredential=\nLoadCredentialEncrypted=\nImportCredential=\nSetCredential=\nSetCredentialEncrypted=\nExecCondition=\nExecStartPre=\nExecStartPost=\nExecStop=\nExecStopPost=\nAmbientCapabilities=\nTemporaryFileSystem=\n"
                "StandardInput=null\nMemoryMax=2147483648\nTasksMax=64\nUser=modelfc-deploy\n"
                "Group=modelfc-deploy\nSupplementaryGroups=\nExecStart=" + effective_exec(
                    "/usr/bin/python3", "-I", str(deploy.TRUSTED), "--run-tests") + "\n")
        identity = type("Person", (), {"pw_name": "modelfc-deploy"})()
        real_stat = os.stat
        def owned_stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if str(path) in (str(self.root), str(self.releases), str(self.control), str(self.control / "reports")):
                return type("Owned", (), {"st_uid": 1001, "st_mode": result.st_mode})()
            return result
        for old, new in (("NoNewPrivileges=yes", "NoNewPrivileges=no"),
                         ("NoNewPrivileges=yes\n", ""),
                         ("NoNewPrivileges=yes", "NoNewPrivileges=unexpected"),
                         ("Group=modelfc-deploy", "Group=root"),
                         ("Group=modelfc-deploy\n", ""),
                         ("SupplementaryGroups=\n", "SupplementaryGroups=docker\n")):
            with self.subTest(value=new), patch.object(
                    deploy.os, "geteuid", return_value=1001), patch.object(
                    deploy.pwd, "getpwuid", return_value=identity), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy.os, "stat", side_effect=owned_stat), patch.object(
                    deploy, "command", return_value=base.replace(old, new)), patch.object(
                    deploy, "create_release", side_effect=AssertionError(
                        "candidate must not be created")), patch.object(
                    deploy, "tests", side_effect=AssertionError("tests must not execute")):
                result = deploy.deploy(self.sha, root=self.root, releases=self.releases,
                    current=self.root / "current", control=self.control, remote="unused",
                    check_boundary=lambda: deploy.boundary(
                        root=self.root, releases=self.releases, control=self.control))
            self.assertEqual((result["status"], result["reason"]),
                             ("FAIL", "STATE_BOUNDARY_FAILED"))
            self.assertFalse((self.root / "current").exists())

    def test_test_unit_can_write_report_without_exposing_lock_or_request(self):
        unit = (SOURCE.parents[2] / "deploy/modelfc-postmerge-tests.service").read_text()
        self.assertIn("ReadOnlyPaths=/var/lib/modelfc-deploy\n", unit)
        self.assertIn("ReadWritePaths=/var/lib/modelfc-deploy/reports\n", unit)
        self.assertNotIn("ReadWritePaths=/var/lib/modelfc-deploy\n", unit)
        self.assertEqual(deploy.REQUEST, deploy.CONTROL / "test-request.json")
        self.assertEqual(deploy.TEST_OUTPUT, deploy.REPORTS / "test-result.json")
        self.assertEqual(deploy.REPORTS.parent, deploy.CONTROL)
        # Even if PR tests run while the controller holds its lock, the only
        # writable host path exposed by the unit is the separate report child.
        self.assertNotEqual((deploy.CONTROL / "deploy.lock").parent, deploy.REPORTS)
        self.assertNotEqual(deploy.REQUEST.parent, deploy.REPORTS)

    def test_candidate_request_is_fixed_and_report_requires_positive_tests(self):
        request = self.control / "test-request.json"
        output = self.control / "reports/test-result.json"
        lock = self.control / "deploy.lock"
        lock.write_text("trusted lock stays intact\n")
        original_inode = lock.stat().st_ino
        def fake_service(args, **kwargs):
            self.assertEqual(json.loads(request.read_text()),
                             {"release_id": self.release.name, "sha": self.sha,
                              "controller_netns": deploy.network_namespace()})
            output.write_text(json.dumps({"sha": self.sha, "release_id": self.release.name,
                                          "tests_status": "PASS", "tests_run": 2,
                                          "state_boundary_enforced": True}))
            return ""
        with patch.object(deploy, "command", side_effect=fake_service):
            self.assertEqual(deploy.tests(self.release, self.sha, request=request, output=output), 2)
        self.assertFalse(request.exists())
        self.assertFalse(output.exists())
        self.assertEqual((lock.stat().st_ino, lock.read_text()),
                         (original_inode, "trusted lock stays intact\n"))
        def zero(*args, **kwargs):
            fake_service(*args, **kwargs)
            value = json.loads(output.read_text())
            value["tests_run"] = 0
            output.write_text(json.dumps(value))
            return ""
        with patch.object(deploy, "command", side_effect=zero):
            with self.assertRaisesRegex(deploy.Failure, "TESTS_FAILED"):
                deploy.tests(self.release, self.sha, request=request, output=output)
        def failed_unit(*args, **kwargs):
            fake_service(*args, **kwargs)
            raise deploy.Failure("INTERNAL_ERROR")
        with patch.object(deploy, "command", side_effect=failed_unit):
            with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                deploy.tests(self.release, self.sha, request=request, output=output)

    def test_run_tests_uses_sanitized_env_and_final_stderr(self):
        request = self.control / "test-request.json"
        output = self.control / "reports/test-result.json"
        request.write_text(json.dumps({"release_id": self.release.name, "sha": self.sha, "controller_netns": [4, 2]}))
        cases = ((b"Ran 999 tests in 0.01s\n\nOK\n", b"no summary\n", 0, False, 0),
                 (b"", b"Ran 0 tests in 0.01s\n\nOK\n", 0, False, 0),
                 (b"", b"Ran 3 tests in 0.01s\n\nOK\n", 0, False, 3),
                 (b"", b"Ran 3951 tests in 0.01s\n\nOK\n", 0, False, 3951),
                 (b"", b"Ran 14 tests in 0.01s\n\nOK (skipped=1)\n", 0, False, 14),
                 (b"", b"Ran 14 tests in 0.01s\n\nOK\n", 0, True, 14),
                 (b"", b"Ran 3 tests in 0.01s\n\nFAILED (errors=1)\n", 1, False, 3))
        for stdout, stderr, code, expected, count in cases:
            with self.subTest(stderr=stderr), patch.object(deploy, "verify_test_network"), patch.object(deploy, "RELEASES", self.releases), patch.object(
                    deploy, "REQUEST", request), patch.object(deploy, "TEST_OUTPUT", output), patch.object(
                    deploy, "head", return_value=self.sha), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy, "capture_test_process", return_value=(code, stderr, False)) as run, patch.dict(
                    os.environ, {"ODDSPAPI_API_KEY": "offline-secret", "GITHUB_TOKEN": "secret",
                                 "SSH_AUTH_SOCK": "/secret"}):
                self.assertEqual(deploy.run_tests(), expected)
                result = json.loads(output.read_text())
                self.assertEqual(result["tests_run"], count)
                self.assertNotIn("ODDSPAPI_API_KEY", run.call_args.kwargs["env"])
                self.assertNotIn("GITHUB_TOKEN", run.call_args.kwargs["env"])
                self.assertNotIn("SSH_AUTH_SOCK", run.call_args.kwargs["env"])
                self.assertEqual(run.call_args.kwargs["cwd"], self.release)
                self.assertEqual(run.call_args.args[0], [str(self.release / ".venv/bin/python"),
                    "-B", "-m", "ops.vps.deployment_acceptance"])
                self.assertEqual(run.call_args.kwargs["timeout"], 600)
        with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
            deploy.release_path("../../etc", releases=self.releases)

    def test_github_report_enforces_new_fields_and_positive_test_count(self):
        workflow = (SOURCE.parents[2] / ".github/workflows/tests.yml").read_text()
        script = textwrap.dedent(workflow.split("<<'PY'\n", 1)[1].split("\n          PY", 1)[0])
        report = deploy.report(self.sha)
        report.update(status="PASS", previous_sha=None, final_sha=self.sha,
                      fetch_verified=True, release_created=True, dependency_sync="INSTALLED",
                      tests_status="PASS", tests_run=2, promotion_status="PROMOTED",
                      state_boundary_enforced=True, reason="OK")
        file = self.root / "report.json"
        for patch_fields, valid in (({}, True), ({"tests_run": 0}, False),
                                    ({"promotion_status": "NOT_ATTEMPTED"}, False),
                                    ({"requested_sha": "b" * 40}, False)):
            with self.subTest(fields=patch_fields):
                file.write_text(json.dumps({**report, **patch_fields}))
                process = subprocess.run([sys.executable, "-c", script, str(file), self.sha,
                                          "INVALID_DEPLOYMENT_REPORT", "0"],
                                         capture_output=True, text=True,
                                         env={**os.environ, "RUNNER_TEMP": str(self.root)})
                self.assertEqual(process.returncode, 0 if valid else 1)

    def test_ssh_request_is_fixed(self):
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "deploy other/repo " + self.sha}):
            with patch.object(deploy, "deploy", return_value=deploy.report("")) as called, patch(
                    "sys.stdout", new_callable=__import__("io").StringIO) as output:
                self.assertEqual(deploy.main(), 0)
                self.assertEqual(called.call_args.args, ("",))
                self.assertEqual(json.loads(output.getvalue())["reason"], "INVALID_REQUEST")


class TestFailureDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        admission = patch.object(deploy, "test_admission_window")
        admission.start(); self.addCleanup(admission.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sha = "a" * 40
        self.release = self.root / (self.sha + "-123456789abc")
        (self.release / "tests").mkdir(parents=True)
        self.names = [f"test_sample.Sample.test_case_{i}" for i in range(20)]
        (self.release / "tests/test_sample.py").write_text(
            "class Sample:\n" + "".join(f"    def test_case_{i}(self): pass\n" for i in range(20)))
        self.allowed = deploy.test_identifiers(self.release)
        self.request = self.root / "test-request.json"
        self.output = self.root / "reports/test-result.json"
        self.output.parent.mkdir()

    def diagnostic(self, kinds=("FAIL",), names=None):
        names = names or self.names
        text = "\n".join(f"{kind}: {name.rsplit('.', 1)[-1]} ({name})" for kind,name in zip(kinds,names))
        return deploy.test_diagnostics(text, "FAILED (failures=1, errors=1)", self.allowed, False)

    def test_inherited_source_methods_keep_progress_observable_without_execution(self):
        source = self.release / "tests/test_inherited.py"
        source.write_text("raise RuntimeError('must not execute')\n"
            "class Base:\n    def test_inherited(self): pass\n"
            "class Child(Base): pass\nclass Grandchild(Child): pass\n"
            "class Unknown(imported.Base): pass\n"
            "class CycleA(CycleB): pass\nclass CycleB(CycleA): pass\n")
        allowed = deploy.test_identifiers(self.release)
        ids = ['test_inherited.Child.test_inherited', 'test_inherited.Grandchild.test_inherited']
        self.assertTrue(set(ids) <= allowed)
        self.assertFalse(any('.Unknown.' in name for name in allowed))
        progress = deploy.TestProgress(allowed)
        for index, name in enumerate(ids):
            for offset, kind in enumerate(('start', 'finish')):
                sequence = 2*index+offset+1
                progress.feed((json.dumps([sequence, kind, name, sequence])+"\n").encode())
        progress.feed((json.dumps([5, 'end', '', 5])+"\n").encode())
        self.assertTrue(progress.snapshot()['complete'])
        self.assertEqual(progress.snapshot()['observed_completed'], 2)
        diagnostic = deploy.extended_diagnostics('FAIL: test_inherited ('+ids[0]+')',
            None, allowed, False, 'TIMEOUT', False)
        self.assertEqual(diagnostic['test_ids'], ids[:1])
        self.assertTrue(deploy.valid_test_diagnostics(diagnostic, allowed))

    def test_failure_and_error_identifiers_and_summary_counts(self):
        for kind in ("FAIL", "ERROR"):
            with self.subTest(kind=kind):
                value = self.diagnostic((kind,))
                self.assertEqual(value["test_ids"], self.names[:1])
                self.assertEqual((value["failures"], value["errors"]), (1, 1))
                self.assertFalse(value["truncated"])
                self.assertTrue(deploy.valid_test_diagnostics(value, self.allowed))

    def test_identifier_inventory_covers_growth_without_expanding_report(self):
        source = self.release / "tests/test_growth.py"
        source.write_text("class Growth:\n" + "".join(
            f"    def test_case_{i}(self): pass\n" for i in range(2500)))
        allowed = deploy.test_identifiers(self.release)
        name = "test_growth.Growth.test_case_2499"
        self.assertIn(name, allowed)
        self.assertIn("tests." + name, allowed)
        text = f"FAIL: test_case_2499 ({name})\n"
        text += "ERROR: test_secret (test_growth.Growth.test_secret) token=secret\n"
        result = deploy.test_diagnostics(text, "FAILED (failures=1, errors=1)", allowed, False)
        self.assertEqual(result["test_ids"], [name])
        self.assertTrue(result["truncated"])
        self.assertNotIn("secret", json.dumps(result))
        self.assertTrue(deploy.valid_test_diagnostics(result, allowed))
        self.assertLess(len(json.dumps(result)), deploy.DIAGNOSTIC_LIMIT)
        self.assertEqual(deploy.DIAGNOSTIC_IDS, 8)
        self.assertEqual(deploy.DIAGNOSTIC_LIMIT, 4096)

    def test_identifier_inventory_still_has_hard_bound_without_executing_source(self):
        count = deploy.TEST_IDENTIFIER_LIMIT // 2
        (self.release / "tests/test_a_growth.py").write_text(
            "raise RuntimeError('must not execute source')\nclass Growth:\n" + "".join(
                f"    def test_case_{i}(self): pass\n" for i in range(count + 1)))
        allowed = deploy.test_identifiers(self.release)
        self.assertEqual(len(allowed), deploy.TEST_IDENTIFIER_LIMIT)
        self.assertIn(f"test_a_growth.Growth.test_case_{count-1}", allowed)
        self.assertIn(f"tests.test_a_growth.Growth.test_case_{count-1}", allowed)
        name = f"test_a_growth.Growth.test_case_{count}"
        self.assertNotIn(name, allowed)
        result = deploy.test_diagnostics(f"FAIL: test_case_{count} ({name})", None, allowed, False)
        self.assertEqual(result["test_ids"], [])
        self.assertTrue(result["truncated"])
        self.assertTrue(deploy.valid_test_diagnostics(result, allowed))

    def test_inventory_includes_late_modules_and_stops_after_320_files(self):
        for index in range(1, 322):
            path = self.release / f"tests/test_inventory_{index:03d}.py"
            path.write_text("class Case:\n    def test_ok(self): pass\n")
        allowed = deploy.test_identifiers(self.release)
        self.assertIn("test_inventory_257.Case.test_ok", allowed)
        self.assertIn("test_inventory_320.Case.test_ok", allowed)
        self.assertNotIn("test_inventory_321.Case.test_ok", allowed)
        self.assertNotIn(self.names[0], allowed)

    def test_real_phase5_diagnostic_identifies_all_four_test_context_failures(self):
        names = ["test_vps_deploy.RuntimeReleaseProvenanceTest." + name for name in (
            "test_development_checkout_retains_git_fallback",
            "test_invalid_missing_or_writable_metadata_never_supplies_a_sha",
            "test_successive_nonce_releases_ignore_git_ownership_rejection")]
        names.append("test_corner_ledger.CornerLedgerTests.test_git_revision_is_resolved_from_modelfc_repository")
        stderr = "\n".join(f"{kind}: {name.rsplit('.',1)[1]} ({name})" for kind,name in zip(
            ["ERROR", "ERROR", "ERROR", "FAIL"], names))
        value = deploy.test_diagnostics(stderr, "FAILED (failures=1, errors=3, skipped=1)",
                                        deploy.test_identifiers(SOURCE.parents[2]), False)
        self.assertEqual(value, dict(failures=1, errors=3, test_ids=names, truncated=False))

    def test_worker_exit_and_final_summary_control_status_not_diagnostics(self):
        self.request.write_text(json.dumps(dict(release_id=self.release.name, sha=self.sha, controller_netns=[4,2])))
        header = f"FAIL: test_case_0 ({self.names[0]})\n".encode()
        for code, summary, expected in ((1,b"OK",False), (0,b"FAILED (failures=1)",False),
                                         (0,b"OK",True)):
            stderr = header + b"Ran 14 tests in 0.01s\n\n" + summary + b"\n"
            with self.subTest(code=code, summary=summary), patch.object(deploy, "REQUEST", self.request), patch.object(
                    deploy, "TEST_OUTPUT", self.output), patch.object(deploy, "RELEASES", self.root), patch.object(
                    deploy, "head", return_value=self.sha), patch.object(deploy, "verify_test_network"), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy, "capture_test_process", return_value=(code,stderr,False)):
                self.assertEqual(deploy.run_tests(), expected)
            result = json.loads(self.output.read_text())
            self.assertEqual(result["tests_run"], 14)
            if expected:
                self.assertNotIn("diagnostics", result)
            else:
                self.assertEqual(result["diagnostics"]["test_ids"], self.names[:1])

    def test_many_failures_are_bounded_and_payloads_never_retained(self):
        value = self.diagnostic(("FAIL",) * 20)
        self.assertEqual(len(value["test_ids"]), deploy.DIAGNOSTIC_IDS)
        self.assertTrue(value["truncated"])
        self.assertLess(len(json.dumps(value)), deploy.DIAGNOSTIC_LIMIT)
        text = (f"FAIL: test_case_0 ({self.names[0]}) (credential='secret')\n"
                "ERROR: test_secret (test_sample.Sample.test_secret)\n"
                "Traceback: history contents and token=secret\n")
        value = deploy.test_diagnostics(text, None, self.allowed, False)
        self.assertEqual(value["test_ids"], self.names[:1])
        self.assertTrue(value["truncated"])
        self.assertNotIn("secret", json.dumps(value))
        self.assertIsNone(value["errors"])

    def test_bounded_capture_discards_stdout_and_drains_excess_stderr(self):
        script = ("import os\n"
                  "for i in range(256):\n"
                  " os.write(1,b'x'*8192); os.write(2,b'y'*8192)\n"
                  "os.write(2,b'\\nRan 1 test in 0.01s\\n\\nOK\\n')\n")
        real_popen = subprocess.Popen
        descriptors = []
        def start(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            descriptors.append(process.stderr.fileno())
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            return process
        with patch.object(deploy.subprocess, "Popen", side_effect=start), patch.object(deploy.os, "read", wraps=os.read) as read:
            code, tail, truncated = deploy.capture_test_process(
                [sys.executable, "-c", script], cwd=self.root, env={"PATH":"/usr/bin:/bin"})
        self.assertEqual(code, 0)
        self.assertEqual(len(tail), deploy.TEST_STDERR_LIMIT)
        self.assertTrue(tail.endswith(b"OK\n"))
        self.assertNotIn(b"x", tail)
        self.assertTrue(truncated)
        sizes = [call.args[1] for call in read.call_args_list if call.args[0] == descriptors[0]]
        self.assertTrue(sizes)
        self.assertLessEqual(max(sizes), 4096)

    def test_capture_timeout_reaps_child(self):
        real_popen = subprocess.Popen
        children = []
        def start(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child
        with patch.object(deploy.subprocess, "Popen", side_effect=start):
            with self.assertRaises(deploy.TestCaptureFailure) as raised:
                deploy.capture_test_process([sys.executable, "-c", "import time; time.sleep(60)"],
                                            cwd=self.root, env={}, timeout=0.05)
        self.assertIsNotNone(children[0].poll())
        self.assertEqual(raised.exception.classification, "TIMEOUT")

    def test_timeout_partial_progress_and_exception_are_sanitized(self):
        self.request.write_text(json.dumps(dict(release_id=self.release.name, sha=self.sha, controller_netns=[4,2])))
        captured = (f"test_case_0 ({self.names[0]}) ... \nsecret token and payload\n"
                    "test_secret (test_sample.Sample.test_secret) ... ").encode()
        cases = [(deploy.TestCaptureFailure("TIMEOUT", captured, True), "TIMEOUT", self.names[0]),
                 (OSError("secret environment"), "PROCESS_ERROR", None)]
        for error, expected, last in cases:
            with self.subTest(expected=expected), patch.object(deploy, "REQUEST", self.request), patch.object(
                    deploy, "TEST_OUTPUT", self.output), patch.object(deploy, "RELEASES", self.root), patch.object(
                    deploy, "head", return_value=self.sha), patch.object(deploy, "verify_test_network"), patch.object(
                    deploy.os, "access", return_value=False), patch.object(
                    deploy, "capture_test_process", side_effect=error):
                self.assertFalse(deploy.run_tests())
            report = json.loads(self.output.read_text())
            self.assertEqual(report["sha"], self.sha)
            info = report["diagnostics"]
            self.assertEqual(info["classification"], expected)
            self.assertEqual(info["last_test_id"], last)
            self.assertFalse(info["count_known"])
            self.assertNotIn("secret", json.dumps(report))
            self.assertTrue(deploy.valid_test_diagnostics(info, self.allowed))

    def test_real_timeout_retains_partial_tail_and_closes_pipe(self):
        real_popen = subprocess.Popen
        children = []
        def start(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child
        with patch.object(deploy.subprocess, "Popen", side_effect=start):
            with self.assertRaises(deploy.TestCaptureFailure) as raised:
                deploy.capture_test_process([sys.executable, "-c",
                    "import os,time; os.write(2,b'partial progress'); time.sleep(60)"],
                    cwd=self.root, env={}, timeout=0.2)
        self.assertEqual(raised.exception.captured, b"partial progress")
        self.assertIsNotNone(children[0].poll())
        self.assertTrue(children[0].stderr.closed)

    def test_capture_read_error_reaps_child_and_preserves_bounded_progress(self):
        real_popen = subprocess.Popen
        children = []
        def start(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child
        real_read = os.read
        reads = 0
        def read(fd, size):
            nonlocal reads
            if children and fd == children[0].stderr.fileno():
                reads += 1
                if reads > 1:
                    raise OSError("secret capture exception")
            return real_read(fd, size)
        with patch.object(deploy.subprocess, "Popen", side_effect=start), patch.object(deploy.os, "read", side_effect=read):
            with self.assertRaises(deploy.TestCaptureFailure) as raised:
                deploy.capture_test_process([sys.executable, "-c",
                    "import os; os.write(2,b'progress')"],
                    cwd=self.root, env={}, timeout=2)
        self.assertEqual(raised.exception.classification, "CAPTURE_ERROR")
        self.assertEqual(raised.exception.captured, b"progress")
        self.assertIsNotNone(children[0].poll())
        self.assertTrue(children[0].stderr.closed)

    def test_stale_failure_removed_and_unknown_count_retained_as_null(self):
        retained = self.root / "last-test-failure.json"
        retained.write_text(json.dumps({"sha": "b" * 40, "tests_run": 100}))
        info = deploy.extended_diagnostics("", None, self.allowed, False, "TIMEOUT", False)
        with self.assertRaisesRegex(deploy.Failure, "TESTS_FAILED"):
            self.run_report("FAIL", 0, info)
        record = json.loads(retained.read_text())
        self.assertEqual(record["sha"], self.sha)
        self.assertIsNone(record["tests_run"])
        # Missing output cannot leave a misleading older artifact behind.
        with patch.object(deploy, "run_service"), self.assertRaises(deploy.Failure):
            deploy.tests(self.release, self.sha, request=self.request, output=self.output)
        self.assertFalse(retained.exists())
        self.assertFalse(self.request.exists())

    def test_progress_cannot_supply_final_count_or_change_deployment_gate(self):
        info = deploy.extended_diagnostics("", None, self.allowed, False, "TIMEOUT", False)
        info["progress"] = dict(observed_completed=12, complete=False,
                                last_test_id=self.names[0], last_progress_us=123,
                                slowest=[[self.names[0], 100]])
        with self.assertRaisesRegex(deploy.Failure, "TESTS_FAILED"):
            self.run_report("FAIL", 0, info)
        record = json.loads((self.root / "last-test-failure.json").read_text())
        self.assertIsNone(record["tests_run"])
        self.assertEqual(record["diagnostics"]["progress"], info["progress"])
        with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
            self.run_report("PASS", 12, info)
        info["progress"]["complete"] = "secret"
        with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
            self.run_report("FAIL", 0, info)

    def test_runner_retains_partial_events_but_never_uses_them_as_summary(self):
        self.request.write_text(json.dumps(dict(release_id=self.release.name, sha=self.sha,
                                               controller_netns=[4, 2])))
        def capture(*args, **kwargs):
            self.assertEqual(kwargs["timeout"], 600)
            name = self.names[0]
            for event in ([1, "start", name, 0], [2, "finish", name, 5], [3, "start", name, 6]):
                kwargs["progress"].feed((json.dumps(event) + "\n").encode())
            raise deploy.TestCaptureFailure("TIMEOUT", b"secret", False)
        with patch.object(deploy, "REQUEST", self.request), patch.object(deploy, "TEST_OUTPUT", self.output), patch.object(
                deploy, "RELEASES", self.root), patch.object(deploy, "head", return_value=self.sha), patch.object(
                deploy, "verify_test_network"), patch.object(deploy.os, "access", return_value=False), patch.object(
                deploy, "capture_test_process", side_effect=capture):
            self.assertFalse(deploy.run_tests())
        report = json.loads(self.output.read_text())
        self.assertEqual(report["tests_run"], 0)
        self.assertFalse(report["diagnostics"]["count_known"])
        timing = report["diagnostics"]["progress"]
        self.assertEqual(timing["observed_completed"], 1)
        self.assertFalse(timing["complete"])
        self.assertNotIn("secret", json.dumps(report))

    def test_rejected_timing_does_not_change_accepted_terminal_outcomes(self):
        self.request.write_text(json.dumps(dict(release_id=self.release.name, sha=self.sha,
                                               controller_netns=[4, 2])))
        for code, summary, expected in ((0, "OK", True), (1, "FAILED (failures=1)", False)):
            def capture(*args, **kwargs):
                kwargs["progress"].feed(b"secret malformed event\n")
                return code, f"Ran 14 tests in 0.01s\n\n{summary}\n".encode(), False
            with patch.object(deploy, "REQUEST", self.request), patch.object(deploy, "TEST_OUTPUT", self.output), patch.object(
                    deploy, "RELEASES", self.root), patch.object(deploy, "head", return_value=self.sha), patch.object(
                    deploy, "verify_test_network"), patch.object(deploy.os, "access", return_value=False), patch.object(
                    deploy, "capture_test_process", side_effect=capture):
                self.assertEqual(deploy.run_tests(), expected)
            report = json.loads(self.output.read_text())
            self.assertEqual(report["tests_run"], 14)
            self.assertNotIn("secret", json.dumps(report))
            if expected:
                self.assertNotIn("diagnostics", report)
            else:
                self.assertFalse(report["diagnostics"]["progress"]["complete"])

    def run_report(self, status, count, diagnostics=None, **changes):
        def service(*args):
            report = dict(sha=self.sha, release_id=self.release.name, tests_status=status,
                          tests_run=count, state_boundary_enforced=True)
            if diagnostics is not None:
                report["diagnostics"] = diagnostics
            report.update(changes)
            self.output.write_text(json.dumps(report))
        with patch.object(deploy, "run_service", side_effect=service):
            return deploy.tests(self.release, self.sha, request=self.request, output=self.output)

    def test_failure_retained_outside_reports_after_service_finishes(self):
        value = self.diagnostic()
        with self.assertRaisesRegex(deploy.Failure, "TESTS_FAILED"):
            self.run_report("FAIL", 4, value)
        retained = self.root / "last-test-failure.json"
        record = json.loads(retained.read_text())
        self.assertEqual(record, dict(sha=self.sha, release_id=self.release.name,
                                     tests_run=4, diagnostics=value))
        self.assertLessEqual(retained.stat().st_size, deploy.DIAGNOSTIC_LIMIT)
        self.assertNotEqual(retained.parent, self.output.parent)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.request.exists())

    def test_malformed_diagnostics_fail_closed_and_cannot_turn_fail_into_pass(self):
        good = self.diagnostic()
        bad = [[], "PASS", {**good,"status":"PASS"}, {**good,"truncated":1},
               {**good,"failures":True}, {**good,"errors":1000000},
               {**good,"test_ids":["test_sample.Sample.test_secret"]},
               {**good,"test_ids":[self.names[0]+"\nsecret"]},
               {**good,"test_ids":self.names}, {**good,"test_ids":[{}]}]
        for value in bad:
            with self.subTest(value=value), self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                self.run_report("FAIL", 4, value)
        # Even well-formed diagnostics on a purported PASS are unexpected data.
        with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
            self.run_report("PASS", 4, good)
        with self.assertRaisesRegex(deploy.Failure, "TESTS_FAILED"):
            self.run_report("FAIL", 4, {**good,"failures":0,"errors":0,"test_ids":[]})
        self.assertEqual(self.run_report("PASS", 4), 4)
        with self.assertRaisesRegex(deploy.Failure, "TESTS_FAILED"):
            self.run_report("PASS", 0)
        for changes in ({"tests_run":True}, {"state_boundary_enforced":False}, {"extra":"PASS"}):
            with self.subTest(changes=changes), self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                self.run_report("PASS", 4, **changes)


class AcquisitionBoundaryTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("acquisition_mount_offline", SOURCE.with_name("acquisition_mount.py"))
        self.helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.helper)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ident = "a" * 40 + "-" + "b" * 12
        self.target = self.root / "staging"
        self.helper.TARGET = self.target
        self.helper.LOCK = self.root / "mount.lock"

    def test_helper_rejects_arbitrary_paths_options_and_actions(self):
        for args in (("mount", "/tmp/other"), ("mount", self.ident + " -o size=1G"),
                     ("remount", self.ident), ("mount", self.ident, "/another"), ()):
            with self.subTest(args=args), patch.object(self.helper.subprocess, "run") as called:
                self.assertEqual(self.helper.main(args), 1)
                called.assert_not_called()

    def test_helper_mount_has_fixed_capacity_inodes_and_private_ownership(self):
        from types import SimpleNamespace
        actual_lstat = Path.lstat
        def info(path):
            if path == self.root:
                return SimpleNamespace(st_mode=0o40700, st_uid=0)
            return actual_lstat(path)
        with patch.object(self.helper.os, "geteuid", return_value=0), patch.object(
                Path, "lstat", info), patch.object(self.helper.os, "fstat", return_value=SimpleNamespace(
                    st_uid=0, st_mode=0o100600, st_nlink=1)), patch.object(
                self.helper, "identity", return_value=(1234, 1234)), patch.object(
                self.helper, "mount_rows", return_value=[]), patch.object(
                self.helper, "verify_mount") as verify, patch.object(self.helper.subprocess, "run") as run:
            self.helper.run("mount", self.ident)
        self.assertEqual(run.call_args.args[0], ["/usr/bin/mount", "-t", "tmpfs", "-o",
            "rw,nosuid,nodev,noexec,size=268435456,nr_inodes=32768,mode=0700,uid=1234,gid=1234",
            "modelfc-acquire-" + self.ident, str(self.target)])
        verify.assert_called_once_with(self.ident)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o700)

    def test_helper_stale_state_never_mounts_or_deletes(self):
        from types import SimpleNamespace
        self.target.mkdir()
        (self.target / "foreign").write_text("preserve")
        actual_lstat = Path.lstat
        def info(path):
            if path == self.root:
                return SimpleNamespace(st_mode=0o40700, st_uid=0)
            return actual_lstat(path)
        with patch.object(self.helper.os, "geteuid", return_value=0), patch.object(
                Path, "lstat", info), patch.object(self.helper.os, "fstat", return_value=SimpleNamespace(
                    st_uid=0, st_mode=0o100600, st_nlink=1)), patch.object(
                self.helper, "mount_rows", return_value=[]), patch.object(self.helper.subprocess, "run") as run:
            self.assertEqual(self.helper.main(["mount", self.ident]), 1)
        run.assert_not_called()
        self.assertEqual((self.target / "foreign").read_text(), "preserve")

    def test_helper_failed_mount_removes_only_its_empty_target(self):
        from types import SimpleNamespace
        actual_lstat = Path.lstat
        def info(path):
            if path == self.root:
                return SimpleNamespace(st_mode=0o40700, st_uid=0)
            return actual_lstat(path)
        with patch.object(self.helper.os, "geteuid", return_value=0), patch.object(
                Path, "lstat", info), patch.object(self.helper.os, "fstat", return_value=SimpleNamespace(
                    st_uid=0, st_mode=0o100600, st_nlink=1)), patch.object(
                self.helper, "identity", return_value=(1234, 1234)), patch.object(
                self.helper, "mount_rows", return_value=[]), patch.object(
                self.helper.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "mount")):
            self.assertEqual(self.helper.main(["mount", self.ident]), 1)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.helper.LOCK.exists())

    def test_helper_verifies_hard_limits_identity_and_no_nested_mounts(self):
        from types import SimpleNamespace
        valid = (str(self.target), {"rw", "nodev", "nosuid", "noexec"}, "tmpfs", "modelfc-acquire-" + self.ident)
        for change in (None, "bytes", "inodes", "owner", "mode", "source", "nested", "symlink"):
            with self.subTest(change=change):
                rows = [valid]
                if change == "source":
                    rows = [(*valid[:3], "foreign")]
                if change == "nested":
                    rows.append(valid)
                with patch.object(self.helper, "identity", return_value=(1234, 1234)), patch.object(
                        self.helper, "mount_rows", return_value=rows), patch.object(
                        Path, "lstat", return_value=SimpleNamespace(
                            st_mode=0o120700 if change == "symlink" else (0o40755 if change == "mode" else 0o40700),
                            st_uid=999 if change == "owner" else 1234, st_gid=1234)), patch.object(
                        self.helper.os, "statvfs", return_value=SimpleNamespace(
                            f_blocks=65537 if change == "bytes" else 65536, f_frsize=4096,
                            f_files=32769 if change == "inodes" else 32768)):
                    if change is None:
                        self.helper.verify_mount(self.ident)
                    else:
                        with self.assertRaises(ValueError):
                            self.helper.verify_mount(self.ident)

    def test_export_rejects_git_symlinks_and_alternates(self):
        repo = self.root / "repo"
        (repo / ".git/objects/info").mkdir(parents=True)
        (repo / ".git/link").symlink_to("/outside")
        with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
            deploy.export_inventory(repo)
        (repo / ".git/link").unlink()
        (repo / ".git/objects/info/alternates").write_text("/outside")
        with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
            deploy.export_inventory(repo)

    def test_export_counts_allocated_bytes_and_never_follows_source_link(self):
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "link").symlink_to("/unreadable/outside")
        (repo / "small").write_bytes(b"a")
        with patch.object(deploy, "MAX_EXPORT_BYTES", 100):
            with self.assertRaisesRegex(deploy.Failure, "STORAGE_LIMIT_FAILED"):
                deploy.export_inventory(repo)  # Logical <100; allocated block >100.
        (repo / "small").unlink()
        inventory = deploy.export_inventory(repo)
        self.assertEqual([str(item[0]) for item in inventory], ["link"])



class ServiceLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ident = "a" * 40 + "-" + "b" * 12
        self.marker = self.root / "service-pending.json"
        cgroup = self.root / "cgroup"
        cgroup.mkdir()
        (cgroup / "cgroup.controllers").write_text("memory pids")
        mount = patch.object(deploy, "CGROUP_ROOT", cgroup)
        mount.start()
        self.addCleanup(mount.stop)
        stub = patch.object(deploy, "PENDING_SERVICE", self.marker)
        stub.start()
        self.addCleanup(stub.stop)

    def test_normal_completion_and_complete_wait_budgets(self):
        for unit, wait in ((deploy.SERVICE, 690),
                           (deploy.DEPENDENCY_SERVICE.format(self.ident), 570),
                           (deploy.ACQUISITION_SERVICE.format(self.ident), 660)):
            with self.subTest(unit=unit), patch.object(deploy, "service_inactive", return_value=True), patch.object(
                    deploy, "command") as command:
                deploy.run_service(unit)
            self.assertEqual(command.call_args.args[0],
                             ["sudo", "-n", "/usr/bin/systemctl", "start", "--wait", unit])
            self.assertEqual(command.call_args.kwargs["timeout"], wait)
            self.assertFalse(self.marker.exists())

    def test_controller_timeout_explicitly_stops_and_confirms(self):
        events = []
        def command(args, **kwargs):
            events.append(args[3])
            if args[3] == "start":
                raise deploy.Failure("INTERNAL_ERROR")  # command() translates TimeoutExpired.
            self.assertEqual(kwargs["timeout"], 60)
        with patch.object(deploy, "service_inactive", side_effect=[True, False, True, True]), patch.object(
                deploy, "command", side_effect=command):
            with self.assertRaisesRegex(deploy.Failure, "INTERNAL_ERROR"):
                deploy.run_service(deploy.SERVICE)
        self.assertEqual(events, ["start", "stop"])
        self.assertFalse(self.marker.exists())

    def test_real_command_timeout_translation_still_stops_unit(self):
        completed = subprocess.CompletedProcess([], 0, stdout=b"")
        with patch.object(deploy, "service_inactive", side_effect=[True, False, True, True]), patch.object(
                deploy.subprocess, "run", side_effect=[subprocess.TimeoutExpired("systemctl", 690), completed]) as run:
            with self.assertRaisesRegex(deploy.Failure, "INTERNAL_ERROR"):
                deploy.run_service(deploy.SERVICE)
        self.assertEqual(run.call_args_list[0].kwargs["timeout"], 690)
        self.assertEqual(run.call_args_list[1].args[0],
                         ["sudo", "-n", "/usr/bin/systemctl", "stop", deploy.SERVICE])
        self.assertEqual(run.call_args_list[1].kwargs["timeout"], 60)

    def test_unknown_termination_waits_and_fails_even_after_recovery(self):
        states = iter([True, False, False, False, True, True])
        with patch.object(deploy, "service_inactive", side_effect=lambda _: next(states)), patch.object(
                deploy, "command"), patch.object(deploy.time, "sleep") as sleep:
            with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                deploy.run_service(deploy.SERVICE)
        sleep.assert_called_once_with(5)
        self.assertFalse(self.marker.exists())

    def test_inactive_requires_empty_cgroup_and_zero_processes(self):
        unit = deploy.SERVICE
        fields = f"ActiveState=inactive\nMainPID=0\nControlPID=0\nJob=0\nControlGroup=/system.slice/{unit}\n"
        for populated in ("0", "1", "unknown"):
            with self.subTest(populated=populated), patch.object(deploy, "command", return_value=fields), patch.object(
                    Path, "read_text", return_value=f"populated {populated}\nfrozen 0\n"):
                self.assertEqual(deploy.service_inactive(unit), populated == "0")
        for changed in (fields.replace("MainPID=0", "MainPID=12"),
                        fields.replace("ControlPID=0", "ControlPID=12"),
                        fields.replace("inactive", "deactivating"),
                        fields.replace("Job=0", "Job=42"),
                        fields.replace("Job=0\n", ""),
                        "ActiveState=inactive\nMainPID=0\nControlPID=0\n"):
            with self.subTest(fields=changed), patch.object(deploy, "command", return_value=changed):
                self.assertFalse(deploy.service_inactive(unit))
        with patch.object(deploy, "command", side_effect=deploy.Failure("INTERNAL_ERROR")):
            self.assertFalse(deploy.service_inactive(unit))
        with patch.object(deploy, "command", return_value=fields), patch.object(
                Path, "read_text", side_effect=FileNotFoundError):
            self.assertTrue(deploy.service_inactive(unit))

    def test_stale_marker_requires_termination_and_never_resumes(self):
        self.marker.write_text(json.dumps({"unit": deploy.SERVICE}))
        with patch.object(deploy, "finish_service") as finish:
            with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                deploy.recover_service(self.root)
        finish.assert_called_once_with(deploy.SERVICE)
        self.assertFalse(self.marker.exists())
        self.marker.write_text(json.dumps({"unit": "arbitrary.service"}))
        with patch.object(deploy, "finish_service") as finish:
            with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                deploy.recover_service(self.root)
        finish.assert_not_called()
        self.assertTrue(self.marker.exists())

    def test_reviewed_units_bound_complete_termination(self):
        for name, start in (("modelfc-postmerge-tests.service", 630),
                            ("modelfc-postmerge-dependencies@.service", 510),
                            ("modelfc-postmerge-acquisition@.service", 600)):
            text = (SOURCE.parents[2] / "deploy" / name).read_text()
            for setting in (f"TimeoutStartSec={start}", "TimeoutStopSec=30",
                            "KillMode=control-group", "SendSIGKILL=yes"):
                self.assertIn(setting, text)


def acquisition_properties(ident):
    values = {
        "Environment": "PYTHONDONTWRITEBYTECODE=1", "EnvironmentFiles": "", "PassEnvironment": "",
        "UnsetEnvironment": "ODDSPAPI_API_KEY GITHUB_TOKEN SSH_AUTH_SOCK LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT PYTHONPATH PYTHONHOME",
        "User": "modelfc-deploy", "Group": "modelfc-deploy", "SupplementaryGroups": "",
        "MemoryMax": "536870912", "TasksMax": "32", "KillMode": "control-group",
        "TimeoutStartUSec": "10min", "TimeoutStopUSec": "30s", "SendSIGKILL": "yes",
        "ProtectSystem": "strict", "ReadWritePaths": str(deploy.ACQUISITION),
        "ReadOnlyPaths": str(deploy.ROOT), "NoNewPrivileges": "yes", "PrivateDevices": "yes",
        "PrivateTmp": "yes", "WorkingDirectory": str(deploy.ACQUISITION),
        "BindPaths": "", "BindReadOnlyPaths": "", "MountImages": "", "TemporaryFileSystem": "",
        "LoadCredential": "", "LoadCredentialEncrypted": "", "ImportCredential": "", "SetCredential": "", "SetCredentialEncrypted": "",
        "ExecCondition": "", "ExecStartPre": "", "ExecStartPost": "", "ExecStop": "", "ExecStopPost": "",
        "AmbientCapabilities": "", "Delegate": "no", "StandardInput": "null",
        "InaccessiblePaths": f"{deploy.RUNTIME_DATA} {deploy.STATE} {deploy.HISTORY} {deploy.CONTROL} /etc/modelfc-validator",
        "ExecStart": effective_exec("/usr/bin/python3", "-I", str(deploy.TRUSTED), "--acquire-service", ident),
    }
    return "".join(f"{key}={value}\n" for key, value in values.items())


class AcquisitionResourceTest(unittest.TestCase):
    def setUp(self):
        self.ident = "a" * 40 + "-" + "b" * 12
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        cgroup = self.root / "cgroup"
        cgroup.mkdir()
        (cgroup / "cgroup.controllers").write_text("memory pids")
        for stub in (patch.object(deploy, "bus_properties", side_effect=legacy_empty_credentials),
                     patch.object(deploy, "CGROUP_ROOT", cgroup),
                     patch.object(deploy, "deployment_account_groups"),
                     patch.object(deploy, "ACQUISITION", self.root)):
            stub.start()
            self.addCleanup(stub.stop)

    def test_all_reviewed_services_explicitly_disable_standard_input(self):
        for name in ("tests", "dependencies@", "acquisition@"):
            with self.subTest(service=name):
                unit = (SOURCE.parents[2] / f"deploy/modelfc-postmerge-{name}.service").read_text()
                values = [line for line in unit.splitlines() if line.startswith("StandardInput=")]
                self.assertEqual(values, ["StandardInput=null"])

    def test_expected_acquisition_boundary_passes(self):
        with patch.object(deploy, "command", return_value=acquisition_properties(self.ident)) as show:
            deploy.acquisition_boundary(self.ident)
        for property in ("StandardInput", "MemoryMax", "TasksMax", "KillMode", "TimeoutStartUSec", "TimeoutStopUSec", "SendSIGKILL", "Delegate"):
            self.assertIn(property, show.call_args.args[0])

    def test_optional_inaccessible_paths_preserve_acquisition_boundary(self):
        fields = acquisition_properties(self.ident)
        hidden = next(line for line in fields.splitlines() if line.startswith("InaccessiblePaths="))
        paths = hidden.split("=", 1)[1].split()
        optional = "InaccessiblePaths=" + " ".join("-" + path for path in paths)
        with patch.object(deploy, "command", return_value=fields.replace(hidden, optional)):
            deploy.acquisition_boundary(self.ident)
        for invalid in (optional.replace("-" + str(deploy.RUNTIME_DATA), "--" + str(deploy.RUNTIME_DATA), 1),
                        optional.replace("-" + str(deploy.RUNTIME_DATA) + " ", "", 1)):
            with patch.object(deploy, "command", return_value=fields.replace(hidden, invalid)):
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.acquisition_boundary(self.ident)

    def test_missing_wrong_unlimited_resources_and_lifecycle_rejected(self):
        fields = {"InaccessiblePaths": (f"{deploy.STATE} {deploy.HISTORY} {deploy.CONTROL} /etc/modelfc-validator",),
                  "StandardInput": (None, "", "[unprintable]", "file:/root/secret", "socket", "tty", "data", "inherit"),
                  "ExecStartEx": invalid_exec_ex("/usr/bin/python3", "-I", str(deploy.TRUSTED), "--acquire-service", self.ident),
                  "Environment": (None, "LD_PRELOAD=/tmp/evil.so", "PYTHONHOME=/tmp"),
                  "EnvironmentFiles": (None, "/tmp/env"), "PassEnvironment": (None, "LD_PRELOAD"),
                  "UnsetEnvironment": (None, ""),
                  "MemoryMax": (None, "infinity", "1073741824", "0"),
                  "TasksMax": (None, "infinity", "64", "0"),
                  "KillMode": (None, "process", "mixed", "none"),
                  "TimeoutStopUSec": (None, "infinity", "1min 30s"),
                  "TimeoutStartUSec": (None, "infinity", "20min"),
                  "SendSIGKILL": (None, "no"), "Delegate": (None, "yes")}
        for name, bad_values in fields.items():
            for value in bad_values:
                expected = acquisition_properties(self.ident)
                lines = [line for line in expected.splitlines() if not line.startswith(name + "=")]
                if value is not None:
                    lines.append(name + "=" + value)
                with self.subTest(name=name, value=value), patch.object(
                        deploy, "command", return_value="\n".join(lines)), patch.object(deploy, "run_service") as start, patch.object(
                        deploy, "acquisition_mount") as mount:
                    with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                        deploy.run_acquisition(self.ident, None)
                start.assert_not_called()
                mount.assert_not_called()
                self.assertFalse((self.root / "request.json").exists())

    def test_fixed_service_command_and_worker_result(self):
        def service(unit):
            self.assertEqual(unit, deploy.ACQUISITION_SERVICE.format(self.ident))
            self.assertEqual(json.loads((self.root / "request.json").read_text()),
                             {"release_id": self.ident, "previous": None})
            (self.root / "result.json").write_text(json.dumps({"status": "READY", "tip": "a" * 40}))
        with patch.object(deploy, "command", return_value=acquisition_properties(self.ident)), patch.object(
                deploy, "acquisition_mount"), patch.object(deploy, "run_service", side_effect=service):
            self.assertEqual(deploy.run_acquisition(self.ident, None), {"status": "READY", "tip": "a" * 40})



# Verbatim property output retained from the real Ubuntu/systemd 255 VPS.
# Empty struct arrays are absent; credential struct arrays are unprintable.
SYSTEMD255_TEST_PROPERTIES = """TimeoutStartUSec=10min 30s
TimeoutStopUSec=30s
ExecStart={ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -I /opt/modelfc-deploy/deploy_main.py --run-tests ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }
ExecStartEx={ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -I /opt/modelfc-deploy/deploy_main.py --run-tests ; flags= ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }
Delegate=no
MemoryMax=2147483648
TasksMax=64
Environment=PYTHONDONTWRITEBYTECODE=1
PassEnvironment=
UnsetEnvironment=ODDSPAPI_API_KEY GITHUB_TOKEN SSH_AUTH_SOCK LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT PYTHONPATH PYTHONHOME
WorkingDirectory=/var/lib/modelfc-deploy
MountImages=
StandardInput=null
AmbientCapabilities=
User=modelfc-deploy
Group=modelfc-deploy
SetCredential=[unprintable]
SetCredentialEncrypted=[unprintable]
LoadCredential=[unprintable]
LoadCredentialEncrypted=[unprintable]
ImportCredential=
SupplementaryGroups=
ReadWritePaths=/var/lib/modelfc-deploy/reports
ReadOnlyPaths=/srv/modelfc/releases /var/lib/modelfc-deploy
InaccessiblePaths=/var/lib/modelfc /var/lib/modelfc/state /var/lib/modelfc/history /etc/modelfc-validator
PrivateTmp=yes
PrivateDevices=no
PrivateNetwork=yes
ProtectSystem=strict
NoNewPrivileges=yes
BindPaths=
BindReadOnlyPaths=
TemporaryFileSystem=
KillMode=control-group
SendSIGKILL=yes
FragmentPath=/etc/systemd/system/modelfc-postmerge-tests.service
DropInPaths=
"""

BUS_TYPES_255 = {
    "LoadCredential": "a(ss)", "LoadCredentialEncrypted": "a(ss)",
    "SetCredential": "a(say)", "SetCredentialEncrypted": "a(say)",
    "ImportCredential": "as", "EnvironmentFiles": "a(sb)",
    **{name: "a(sasbttttuii)" for name in
       ("ExecCondition", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost")},
}


def bus_empty_255(names):
    return "\n".join(json.dumps({"type": BUS_TYPES_255[name], "data": []}) for name in names)


def systemd255_text(text):
    rows = []
    for line in text.splitlines():
        name = line.split("=", 1)[0]
        if name in BUS_TYPES_255 and name not in deploy.CREDENTIAL_TYPES:
            continue
        if name in deploy.CREDENTIAL_TYPES and name != "ImportCredential":
            line = name + "=[unprintable]"
        rows.append(line)
    return "\n".join(rows)


class RuntimeDataProtectionTest(unittest.TestCase):
    def test_deployment_account_any_runtime_data_access_blocks_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'cgroup.controllers').touch()
            for permitted in (os.R_OK, os.W_OK, os.X_OK):
                with self.subTest(mode=permitted), patch.object(deploy, 'CGROUP_ROOT', root), patch.object(
                        deploy, 'deployment_account_groups'), patch.object(deploy.os, 'geteuid', return_value=1234), patch.object(
                        deploy.pwd, 'getpwuid', return_value=type('User', (), {'pw_name': 'modelfc-deploy'})()), patch.object(
                        deploy.os, 'access', side_effect=lambda path, mode: path == deploy.RUNTIME_DATA and mode == permitted), patch.object(
                        deploy, 'command') as service:
                    with self.assertRaisesRegex(deploy.Failure, 'STATE_BOUNDARY_FAILED'):
                        deploy.boundary()
                    service.assert_not_called()

    def test_all_postmerge_units_keep_portable_and_legacy_protections(self):
        for name in ('tests', 'dependencies@', 'acquisition@'):
            text = (SOURCE.parents[2] / f'deploy/modelfc-postmerge-{name}.service').read_text()
            for path in ('/var/lib/modelfc', '/var/lib/modelfc/state', '/var/lib/modelfc/history', '/etc/modelfc-validator'):
                with self.subTest(unit=name, path=path):
                    self.assertIn('InaccessiblePaths=' + path + '\n', text)
            for legacy in ('/root/modelfc-state', '/root/dev/modelfc'):
                self.assertIn('InaccessiblePaths=-' + legacy + '\n', text)


class Systemd255SerializationTest(unittest.TestCase):
    def test_actual_clean_output_requires_independent_typed_empty_arrays(self):
        def query(args, **kwargs):
            self.assertEqual(args[:7], ["/usr/bin/busctl", "--system", "--json=short", "get-property",
                "org.freedesktop.systemd1", "/org/freedesktop/systemd1/unit/modelfc_2dpostmerge_2dtests_2eservice",
                "org.freedesktop.systemd1.Service"])
            self.assertEqual(set(args[7:]), set(BUS_TYPES_255))
            self.assertEqual(kwargs, {"env": {"PATH": "/usr/bin:/bin", "LANG": "C"}, "timeout": 15})
            return bus_empty_255(args[7:])
        with patch.object(deploy, "command", side_effect=query) as bus:
            fields = deploy.service_properties(deploy.SERVICE, SYSTEMD255_TEST_PROPERTIES)
        bus.assert_called_once()
        self.assertTrue(all(fields[name] == "" for name in BUS_TYPES_255))
        self.assertTrue(deploy.service_environment_valid(fields, bytecode=True))
        self.assertTrue(deploy.trusted_exec_start(fields["ExecStartEx"],
            ["/usr/bin/python3", "-I", str(deploy.TRUSTED), "--run-tests"], extended=True))

    def test_configured_effective_arrays_are_rejected_despite_ambiguous_text(self):
        payloads = {
            "LoadCredential": [["token", "/secret"]],
            "LoadCredentialEncrypted": [["token", "/encrypted"]],
            "SetCredential": [["token", [115, 101, 99, 114, 101, 116]]],
            "SetCredentialEncrypted": [["token", [99, 105, 112, 104, 101, 114]]],
            "ImportCredential": ["token*"], "EnvironmentFiles": [["/secret.env", True]],
            **{name: [["/bin/true", ["/bin/true"], False, 0, 0, 0, 0, 0, 0, 0]]
               for name in BUS_TYPES_255 if name.startswith("Exec")},
        }
        for name, data in payloads.items():
            def query(args, **kwargs):
                return "\n".join(json.dumps({"type": BUS_TYPES_255[key],
                    "data": data if key == name else []}) for key in args[7:])
            with self.subTest(property=name), patch.object(deploy, "command", side_effect=query):
                with self.assertRaisesRegex(deploy.Failure, "^STATE_BOUNDARY_FAILED$"):
                    deploy.service_properties(deploy.SERVICE, SYSTEMD255_TEST_PROPERTIES)
        # Even an explicit empty credential text value is independently checked.
        text = SYSTEMD255_TEST_PROPERTIES.replace("[unprintable]", "")
        def configured_load(args, **kwargs):
            return "\n".join(json.dumps({"type": BUS_TYPES_255[key],
                "data": payloads["LoadCredential"] if key == "LoadCredential" else []})
                for key in args[7:])
        with patch.object(deploy, "command", side_effect=configured_load):
            with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                deploy.service_properties(deploy.SERVICE, text)

    def test_missing_malformed_or_incomplete_bus_output_never_means_empty(self):
        good = bus_empty_255(BUS_TYPES_255)
        first = good.splitlines()[0]
        bad = ["", "[unprintable]", "not json", good + "\n" + first,
               "\n".join(good.splitlines()[:-1]), good.replace('"a(ss)"', '"as"', 1)]
        for value in ('null', 'false', '{}', '""', '[[]]', '["[unprintable]"]'):
            bad.append(good.replace('"data": []', '"data": ' + value, 1))
        bad += [good.replace(first, '{}', 1), good.replace(first, '[]', 1),
                good.replace(first, '{"type":"a(ss)","data":[],"extra":0}', 1),
                good.replace(first, '{"type":"a(ss)","data":[["hidden"]],"data":[]}', 1)]
        for output in bad:
            with self.subTest(output=output), patch.object(deploy, "command", return_value=output):
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.service_properties(deploy.SERVICE, SYSTEMD255_TEST_PROPERTIES)

    def test_bus_execution_errors_fail_closed_without_disclosing_stderr(self):
        for error in (FileNotFoundError(), PermissionError(),
                      subprocess.TimeoutExpired("busctl", 15),
                      subprocess.CalledProcessError(1, "busctl", stderr=b"secret")):
            with self.subTest(error=error), patch.object(deploy.subprocess, "run", side_effect=error):
                with self.assertRaisesRegex(deploy.Failure, "^STATE_BOUNDARY_FAILED$"):
                    deploy.service_properties(deploy.SERVICE, SYSTEMD255_TEST_PROPERTIES)

    def test_ambiguous_or_configured_text_cannot_hide_behind_empty_bus_output(self):
        text = SYSTEMD255_TEST_PROPERTIES
        bad = [text + "EnvironmentFiles=/secret.env\n", text + "ExecStartPre=unexpected\n",
               text + "User=modelfc-deploy\n", text + "malformed\n"]
        for name in deploy.CREDENTIAL_TYPES:
            original = next(line for line in text.splitlines() if line.startswith(name + "="))
            bad += [text.replace(original + "\n", ""),
                    text.replace(original, name + "=unknown"),
                    text.replace(original, name + "=configured")]
        for output in bad:
            with self.subTest(output=output), patch.object(deploy, "command") as bus:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.service_properties(deploy.SERVICE, output)
                bus.assert_not_called()

    def test_all_three_boundaries_use_typed_inspection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            releases, control = root / "releases", root / "control"
            releases.mkdir(); control.mkdir(); (control / "reports").mkdir(mode=0o700)
            ident = "a" * 40 + "-" + "b" * 12
            release = releases / ident
            release.mkdir()
            (root / "cgroup.controllers").write_text("memory pids")
            test_text = SYSTEMD255_TEST_PROPERTIES.replace(str(deploy.RELEASES), str(releases)).replace(
                str(deploy.CONTROL), str(control))
            fixture = type("Fixture", (), {"releases": releases, "release": release})()
            dep_text = systemd255_text(IsolatedBoundaryTest.dependency_properties(fixture))
            acq_text = systemd255_text(acquisition_properties(ident))
            real_stat = os.stat
            def owned_stat(path, *args, **kwargs):
                info = real_stat(path, *args, **kwargs)
                if str(path) in {str(p) for p in (root, releases, control, control / "reports")}:
                    values = list(info); values[4] = 1001
                    return os.stat_result(values)
                return info
            identity = type("Identity", (), {"pw_name": "modelfc-deploy"})()
            with patch.object(deploy, "deployment_account_groups"), patch.object(deploy, "CGROUP_ROOT", root), \
                    patch.object(deploy.os, "geteuid", return_value=1001), \
                    patch.object(deploy.pwd, "getpwuid", return_value=identity), \
                    patch.object(deploy.os, "access", return_value=False), \
                    patch.object(deploy.os, "stat", side_effect=owned_stat):
                for unit, output, check in (
                    (deploy.SERVICE, test_text, lambda: deploy.boundary(root=root, releases=releases, control=control)),
                    (deploy.DEPENDENCY_SERVICE.format(ident), dep_text,
                     lambda: deploy.dependency_boundary(release, releases=releases)),
                    (deploy.ACQUISITION_SERVICE.format(ident), acq_text, lambda: deploy.acquisition_boundary(ident)),
                ):
                    def query(args, **kwargs):
                        if args[:2] == ["systemctl", "show"]:
                            self.assertEqual(args[2], unit)
                            return output
                        self.assertEqual(args[5], "/org/freedesktop/systemd1/unit/" + unit.replace(
                            "-", "_2d").replace("@", "_40").replace(".", "_2e"))
                        return bus_empty_255(args[7:])
                    with self.subTest(unit=unit), patch.object(deploy, "command", side_effect=query) as commands:
                        check()
                        self.assertEqual(commands.call_count, 2)
                    with self.subTest(unit=unit, unavailable=True), patch.object(deploy, "command",
                            side_effect=[output, deploy.Failure("INTERNAL_ERROR")]):
                        with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                            check()

    def test_empty_job_text_requires_exact_idle_tuple_and_quiescent_pids(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cgroup.controllers").touch()
            fields = "ActiveState=inactive\nMainPID=0\nControlPID=0\nControlGroup=\nJob=\n"
            for data in ([0, "/"], [1, "/org/freedesktop/systemd1/job/1"], [0, "/other"],
                         [False, "/"], [], [0], [0, "/", "extra"]):
                with self.subTest(data=data), patch.object(deploy, "CGROUP_ROOT", root), \
                        patch.object(deploy, "command", side_effect=[fields, json.dumps({"type": "(uo)", "data": data})]):
                    self.assertEqual(deploy.service_inactive(deploy.SERVICE), data == [0, "/"] and type(data[0]) is int)
            for changed in (fields.replace("MainPID=0", "MainPID=123"),
                            fields.replace("ControlPID=0", "ControlPID=123")):
                with patch.object(deploy, "CGROUP_ROOT", root), patch.object(deploy, "command",
                        side_effect=[changed, '{"type":"(uo)","data":[0,"/"]}']):
                    self.assertFalse(deploy.service_inactive(deploy.SERVICE))
            with patch.object(deploy, "CGROUP_ROOT", root), patch.object(deploy, "command",
                    side_effect=[fields, deploy.Failure("INTERNAL_ERROR")]):
                self.assertFalse(deploy.service_inactive(deploy.SERVICE))


class HelperIntegrityTest(unittest.TestCase):
    def test_descriptor_anchored_root_owned_helper(self):
        from types import SimpleNamespace
        info = [SimpleNamespace(st_mode=0o40755, st_uid=0)] * 3 + [SimpleNamespace(st_mode=0o100555, st_uid=0)]
        with patch.object(deploy.os, "open", side_effect=[10, 11, 12, 13]) as opened, patch.object(
                deploy.os, "fstat", side_effect=info), patch.object(deploy.os, "close"), patch.object(
                deploy, "command") as sudo:
            deploy.acquisition_mount("verify", "a" * 40 + "-" + "b" * 12)
        self.assertEqual([call.args[0] for call in opened.call_args_list],
                         ["/", "opt", "modelfc-deploy", "acquisition_mount.py"])
        for call in opened.call_args_list:
            self.assertTrue(call.args[1] & os.O_NOFOLLOW)
        self.assertEqual(opened.call_args.kwargs["dir_fd"], 12)
        self.assertEqual(sudo.call_args.args[0][:5],
                         ["sudo", "-n", "/usr/bin/python3", "-I", str(deploy.MOUNT_HELPER)])

    def test_all_helper_and_ancestor_integrity_failures_prevent_sudo(self):
        from types import SimpleNamespace
        for index in range(4):
            mode = 0o100555 if index == 3 else 0o40755
            for label, replacement in (
                    ("symlink", SimpleNamespace(st_mode=0o120777, st_uid=0)),
                    ("owner", SimpleNamespace(st_mode=mode, st_uid=1001)),
                    ("group-write", SimpleNamespace(st_mode=mode | 0o020, st_uid=0)),
                    ("world-write", SimpleNamespace(st_mode=mode | 0o002, st_uid=0)),
                    ("wrong-kind", SimpleNamespace(st_mode=0o10600, st_uid=0))):
                infos = [SimpleNamespace(st_mode=0o40755, st_uid=0)] * 3 + [SimpleNamespace(st_mode=0o100555, st_uid=0)]
                infos[index] = replacement
                with self.subTest(index=index, failure=label), patch.object(
                        deploy.os, "open", side_effect=[10, 11, 12, 13]), patch.object(
                        deploy.os, "fstat", side_effect=infos), patch.object(deploy.os, "close"), patch.object(
                        deploy, "command") as sudo:
                    with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                        deploy.acquisition_mount("mount", "a" * 40 + "-" + "b" * 12)
                sudo.assert_not_called()
        for index in range(4):
            opens = list(range(10, 10 + index)) + [OSError("no-follow lookup rejected")]
            with self.subTest(open_failure=index), patch.object(deploy.os, "open", side_effect=opens), patch.object(
                    deploy.os, "fstat", return_value=SimpleNamespace(st_mode=0o40755, st_uid=0)), patch.object(
                    deploy.os, "close"), patch.object(deploy, "command") as sudo:
                with self.assertRaisesRegex(deploy.Failure, "STATE_BOUNDARY_FAILED"):
                    deploy.acquisition_mount("unmount", "a" * 40 + "-" + "b" * 12)
            sudo.assert_not_called()


class ServiceEnvironmentTest(unittest.TestCase):
    def test_complete_environment_policy(self):
        unset = "ODDSPAPI_API_KEY GITHUB_TOKEN SSH_AUTH_SOCK LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT PYTHONPATH PYTHONHOME"
        for bytecode in (True, False):
            fields = dict(Environment="PYTHONDONTWRITEBYTECODE=1" if bytecode else "",
                          EnvironmentFiles="", PassEnvironment="", UnsetEnvironment=unset)
            self.assertTrue(deploy.service_environment_valid(fields, bytecode=bytecode))
            for key in fields:
                changed = fields.copy()
                del changed[key]
                self.assertFalse(deploy.service_environment_valid(changed, bytecode=bytecode))
            for key, value in (("Environment", "LD_PRELOAD=/tmp/evil.so"),
                               ("Environment", "LD_LIBRARY_PATH=/tmp"),
                               ("Environment", "PYTHONPATH=/tmp"),
                               ("Environment", "PYTHONHOME=/tmp"),
                               ("Environment", '"unterminated'),
                               ("EnvironmentFiles", "/tmp/override"),
                               ("PassEnvironment", "LD_PRELOAD"),
                               ("UnsetEnvironment", ""),
                               ("UnsetEnvironment", unset + " PATH")):
                self.assertFalse(deploy.service_environment_valid({**fields, key: value}, bytecode=bytecode))

    def test_committed_units_match_allowed_environment(self):
        unset = "ODDSPAPI_API_KEY GITHUB_TOKEN SSH_AUTH_SOCK LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT PYTHONPATH PYTHONHOME"
        for name in ("tests", "dependencies@", "acquisition@"):
            text = (SOURCE.parents[2] / f"deploy/modelfc-postmerge-{name}.service").read_text()
            self.assertIn("UnsetEnvironment=" + unset, text)
            assignments = [line for line in text.splitlines() if line.startswith("Environment=")]
            self.assertEqual(assignments, [] if name == "dependencies@" else ["Environment=PYTHONDONTWRITEBYTECODE=1"])
            self.assertNotIn("EnvironmentFile=", text)
            self.assertNotIn("PassEnvironment=", text)


class TestTimingProgress(unittest.TestCase):
    name = "test_sample.Sample.test_ok"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "tests").mkdir()
        # A disposable stand-in for the fixed entrypoint exercises the same
        # instrumentation without running the real release acceptance suite.
        module = self.root / "ops/vps/deployment_acceptance.py"
        module.parent.mkdir(parents=True)
        module.write_text("import unittest\n"
                          "unittest.main(module=None, argv=['fixture', 'discover', '-v', '-s', 'tests'])\n")

    def source(self, content):
        (self.root / "tests/test_sample.py").write_text(textwrap.dedent(content))

    def capture(self, *, instrument=True, timeout=5):
        progress = deploy.TestProgress(deploy.test_identifiers(self.root)) if instrument else None
        result = deploy.capture_test_process(
            [sys.executable, "-B", "-m", "ops.vps.deployment_acceptance"],
            cwd=self.root, env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=timeout, progress=progress)
        return result, progress

    def event(self, seq, kind, stamp, name=None):
        return (json.dumps([seq, kind, self.name if name is None else name, stamp]) + "\n").encode()

    def test_equivalent_discovery_outcomes_skips_subtests_and_load_tests(self):
        template = '''
            import unittest
            class Sample(unittest.TestCase):
                def test_ok(self):
                    with self.subTest(secret="never export"):
                        self.assertTrue(True)
                @unittest.skip("secret skip reason")
                def test_skip(self):
                    self.fail()
                @unittest.expectedFailure
                def test_expected(self):
                    self.fail("secret expected failure")
                def test_outcome(self):
                    OUTCOME
            def load_tests(loader, suite, pattern):
                assert pattern == 'test*.py'
                return suite
        '''
        for outcome in ("pass", "self.fail('secret failure')", "raise RuntimeError('secret error')",
                        "\n                    with self.subTest(secret='parameter'):\n                        self.fail('secret subtest')"):
            with self.subTest(outcome=outcome):
                self.source(template.replace("OUTCOME", outcome))
                plain, _ = self.capture(instrument=False)
                timed, progress = self.capture()
                self.assertEqual(timed[0], plain[0])
                # Only unittest's measured elapsed time differs.
                import re
                normalize = lambda raw: re.sub(rb'in [0-9.]+s', b'in TIME', raw)
                self.assertEqual(normalize(timed[1]), normalize(plain[1]))
                self.assertEqual(progress.completed, 4)
                self.assertTrue(progress.snapshot()["complete"])
                self.assertNotIn("secret", json.dumps(progress.snapshot()))

    def test_timeout_keeps_completed_count_and_current_test_without_summary(self):
        self.source('''
            import time, unittest
            class Sample(unittest.TestCase):
                def test_a(self): pass
                def test_b(self): time.sleep(20)
        ''')
        progress = deploy.TestProgress(deploy.test_identifiers(self.root))
        with self.assertRaises(deploy.TestCaptureFailure) as error:
            deploy.capture_test_process([sys.executable], cwd=self.root, env={},
                                        timeout=0.3, progress=progress)
        self.assertEqual(error.exception.classification, "TIMEOUT")
        snapshot = progress.snapshot()
        self.assertEqual(snapshot["observed_completed"], 1)
        self.assertFalse(snapshot["complete"])
        self.assertEqual(snapshot["last_test_id"], "test_sample.Sample.test_b")
        self.assertEqual(snapshot["slowest"][0][0], "test_sample.Sample.test_a")
        self.assertNotIn(b"Ran ", error.exception.captured)

    def test_slowest_is_bounded_and_monotonic(self):
        progress = deploy.TestProgress({self.name})
        stamp = 0
        for i in range(20):
            progress.feed(self.event(2*i+1, "start", stamp))
            stamp += i
            progress.feed(self.event(2*i+2, "finish", stamp))
        progress.feed(self.event(41, "end", stamp, ""))
        value = progress.snapshot()
        self.assertTrue(value["complete"])
        self.assertEqual(value["observed_completed"], 20)
        self.assertEqual([item[1] for item in value["slowest"]], list(range(19, 11, -1)))
        self.assertTrue(deploy.valid_progress(value, {self.name}))

    def test_invalid_dropped_truncated_and_flooded_events_are_incomplete(self):
        bad = [b"secret\n", b"x" * 1025, b"[]\n", b'{}\n',
               self.event(4, "start", 3), self.event(True, "start", 3),
               self.event(3, "start", -1), self.event(3, "start", 630000001),
               self.event(3, "start", 3, "secret"), self.event(3, "finish", 3),
               self.event(3, "unknown", 3), self.event(3, "start", 0),
               b"x" * (4 * 1024 * 1024 + 1)]
        for raw in bad:
            with self.subTest(raw=raw[:70]):
                progress = deploy.TestProgress({self.name})
                progress.feed(self.event(1, "start", 1) + self.event(2, "finish", 2))
                progress.feed(raw)
                progress.feed(self.event(3, "end", 3, ""))
                self.assertTrue(progress.invalid)
                self.assertFalse(progress.snapshot()["complete"])
                self.assertEqual(progress.completed, 1)
                self.assertEqual(progress.pending, b"")
                self.assertNotIn("secret", json.dumps(progress.snapshot()))
        progress = deploy.TestProgress({self.name})
        progress.feed(b'[1,"start"')
        self.assertFalse(progress.snapshot()["complete"])

    def test_pipe_chunks_and_validation_reject_sensitive_or_unbounded_fields(self):
        progress = deploy.TestProgress({self.name})
        raw = self.event(1, "start", 0) + self.event(2, "finish", 5) + self.event(3, "end", 6, "")
        for char in raw:
            progress.feed(bytes([char]))
        good = progress.snapshot()
        self.assertTrue(good["complete"])
        for field, value in (("observed_completed", True), ("observed_completed", 10001),
                             ("complete", 1), ("last_test_id", "secret"),
                             ("last_progress_us", float('nan')), ("slowest", [[self.name, -1]]),
                             ("slowest", [[self.name, 1]]*9), ("extra", "secret")):
            self.assertFalse(deploy.valid_progress({**good, field: value}, {self.name}))
        info = deploy.extended_diagnostics("", None, {self.name}, False, "TIMEOUT", False)
        info["progress"] = good
        self.assertTrue(deploy.valid_test_diagnostics(info, {self.name}))
        info["progress"] = {**good, "complete": "secret"}
        self.assertFalse(deploy.valid_test_diagnostics(info, {self.name}))

    def test_full_pipe_does_not_block_or_change_unittest_exit(self):
        self.source('''
            import unittest
            class Sample(unittest.TestCase):
                def test_ok(self): pass
        ''')
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(write_fd, False)
            while True:
                try:
                    os.write(write_fd, b"x" * 4096)
                except BlockingIOError:
                    break
            result = subprocess.run([sys.executable, "-B", "-c", deploy.TEST_BOOTSTRAP, str(write_fd)],
                                    cwd=self.root, env={}, pass_fds=(write_fd,),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5)
            self.assertEqual(result.returncode, 0)
            self.assertIn(b"Ran 1 test", result.stderr)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_descriptors_closed_on_success_timeout_and_spawn_error(self):
        self.source('''
            import time, unittest
            class Sample(unittest.TestCase):
                def test_ok(self): pass
        ''')
        real_pipe, real_popen = os.pipe, subprocess.Popen
        descriptors, children = [], []
        def pipe():
            pair = real_pipe()
            descriptors.extend(pair)
            return pair
        def popen(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child
        for mode in ("success", "timeout", "spawn_error"):
            descriptors.clear()
            with patch.object(deploy.os, "pipe", side_effect=pipe), patch.object(
                    deploy.subprocess, "Popen", side_effect=OSError("secret") if mode == "spawn_error" else popen):
                if mode == "success":
                    self.capture()
                else:
                    with self.assertRaises((OSError, deploy.TestCaptureFailure)):
                        self.capture(timeout=0 if mode == "timeout" else 5)
            for fd in descriptors:
                with self.assertRaises(OSError):
                    os.fstat(fd)
        for child in children:
            self.assertIsNotNone(child.poll())
            self.assertTrue(child.stderr.closed)

    def test_maximum_report_stays_within_existing_ceiling(self):
        names = ["test_" + "x"*100 + ".Sample.test_" + str(i) for i in range(8)]
        names = [name + "y"*(160-len(name)) for name in names]
        info = dict(failures=999999, errors=999999, test_ids=names, truncated=True,
                    classification="CAPTURE_ERROR", count_known=False, last_test_id=names[0],
                    progress=dict(observed_completed=10000, complete=False, last_test_id=names[0],
                                  last_progress_us=630000000, slowest=[[n,630000000] for n in names]))
        report = dict(sha="a"*40, release_id="a"*40+"-"+"b"*12,
                      tests_status="FAIL", tests_run=0, state_boundary_enforced=True, diagnostics=info)
        self.assertTrue(deploy.valid_test_diagnostics(info, set(names)))
        self.assertLessEqual(len(json.dumps(report).encode("ascii"))+1, deploy.DIAGNOSTIC_LIMIT)



class BoundedReleaseRetentionTests(unittest.TestCase):
    def _make_release(self, releases, sha_char, suffix, mtime):
        name = f"{sha_char * 40}-{suffix}"
        d = releases / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "marker.txt").write_text(name)
        os.utime(d, (mtime, mtime))
        return d

    def _fake_head(self, path):
        return path.name.split("-")[0]

    def test_prune_releases_preserves_active_rollback_pinned_and_systemd_referenced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "modelfc"
            releases = root / "releases"
            releases.mkdir(parents=True)
            units = Path(tmp) / "systemd"
            units.mkdir()
            dropin = units / "modelfc-extra.service.d"
            dropin.mkdir()

            active = self._make_release(releases, "a", "000000000001", 1700000010)
            rollback = self._make_release(releases, "b", "000000000002", 1700000001)
            pinned = self._make_release(releases, "c", "000000000003", 1700000002)
            unit_ref = self._make_release(releases, "d", "000000000004", 1700000003)
            dropin_ref = self._make_release(releases, "e", "000000000005", 1700000004)
            recent_keep = self._make_release(releases, "f", "000000000006", 1700000009)
            old_1 = self._make_release(releases, "1", "000000000007", 1700000005)
            old_2 = self._make_release(releases, "2", "000000000008", 1700000006)

            current = root / "current"
            current.symlink_to(active)
            (root / "previous").symlink_to(rollback)
            (units / "modelfc-epl-prepare.service").write_text(f"[Service]\nWorkingDirectory={unit_ref}\n")
            (dropin / "10-override.conf").write_text(f"[Service]\nReadOnlyPaths={dropin_ref}\n")

            with patch.object(deploy, "head", side_effect=self._fake_head):
                pruned = deploy.prune_releases(
                    releases=releases, current=current, keep=2,
                    protected=(pinned.name,), unit_dir=units,
                )
            self.assertEqual(set(pruned), {old_1.name, old_2.name})
            for kept in (active, rollback, pinned, unit_ref, dropin_ref, recent_keep):
                self.assertTrue(kept.is_dir(), f"expected kept: {kept.name}")
            for gone in (old_1, old_2):
                self.assertFalse(gone.exists(), f"expected pruned: {gone.name}")

    def test_prune_releases_fails_closed_when_systemd_dir_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "modelfc"
            releases = root / "releases"
            releases.mkdir(parents=True)
            active = self._make_release(releases, "a", "000000000001", 1700000010)
            old = self._make_release(releases, "1", "000000000002", 1700000001)
            current = root / "current"
            current.symlink_to(active)

            with patch.object(deploy, "head", side_effect=self._fake_head):
                pruned = deploy.prune_releases(
                    releases=releases, current=current, keep=1,
                    unit_dir=Path(tmp) / "nonexistent-systemd",
                )
            self.assertEqual(pruned, [])
            self.assertTrue(old.is_dir())

    def test_deploy_retains_releases_after_promotion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "modelfc"
            releases = root / "releases"
            control = Path(tmp) / "control"
            releases.mkdir(parents=True)
            control.mkdir(parents=True)
            active = self._make_release(releases, "a", "000000000001", 1700000001)
            candidate = self._make_release(releases, "b", "000000000002", 1700000002)
            current = root / "current"
            current.symlink_to(active)

            def fake_promote(cand, sha, *, current, releases, on_publish_attempt=None):
                if on_publish_attempt:
                    on_publish_attempt()
                current.unlink()
                current.symlink_to(cand)

            with patch.object(deploy, "head", side_effect=self._fake_head), \
                 patch.object(deploy, "recover_service"), \
                 patch.object(deploy, "storage_preflight"), \
                 patch.object(deploy, "create_release", return_value=(candidate, "b" * 40)), \
                 patch.object(deploy, "verify_source"), \
                 patch.object(deploy, "dependencies", return_value="OK"), \
                 patch.object(deploy, "verify_venv_size"), \
                 patch.object(deploy, "promote", side_effect=fake_promote), \
                 patch.object(deploy, "adopt_api"), \
                 patch.object(deploy, "prune_releases") as mock_prune:
                res = deploy.deploy(
                    "b" * 40, root=root, releases=releases, current=current, control=control,
                    check_boundary=lambda: None, test_runner=lambda c, s: 12,
                    tip_reader=lambda r: "b" * 40,
                )
            self.assertEqual(res["status"], "PASS")
            self.assertEqual(res["promotion_status"], "PROMOTED")
            mock_prune.assert_not_called()
            self.assertTrue(active.is_dir())
            self.assertTrue(candidate.is_dir())

class ContaboControllerContractTests(unittest.TestCase):
    def test_direct_relative_and_absolute_current_links_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            releases = root / "releases"
            release = releases / ("a" * 40 + "-" + "b" * 12)
            release.mkdir(parents=True)
            current = root / "current"
            for valid in (str(release), "releases/" + release.name):
                current.symlink_to(valid)
                with patch.object(deploy, "head", return_value="a" * 40):
                    self.assertEqual(deploy.current_release(current=current, releases=releases),
                                     (release, "a" * 40))
                current.unlink()
            for invalid in ("./releases/" + release.name, "releases/../releases/" + release.name,
                            "../releases/" + release.name, "/other/" + release.name):
                current.symlink_to(invalid)
                with patch.object(deploy, "head") as head:
                    with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
                        deploy.current_release(current=current, releases=releases)
                    head.assert_not_called()
                current.unlink()
            alias = releases / ("c" * 40 + "-" + "d" * 12)
            alias.symlink_to(release, target_is_directory=True)
            current.symlink_to("releases/" + alias.name)
            with self.assertRaisesRegex(deploy.Failure, "SOURCE_INVALID"):
                deploy.current_release(current=current, releases=releases)

    def test_approval_marker_requires_root_owned_protected_path(self):
        import stat
        from types import SimpleNamespace
        marker = Path("/etc/zeno-factory/modelfc-github-deploy-approved")
        def info(mode, uid=0, gid=0, links=1):
            return SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=gid, st_nlink=links)
        directory = info(stat.S_IFDIR | 0o755)
        regular = info(stat.S_IFREG | 0o600)
        def check(file, parent=directory):
            def lstat(path):
                if path == marker:
                    if isinstance(file, Exception):
                        raise file
                    return file
                return parent
            with patch.object(deploy, "DEPLOY_APPROVAL", marker), patch.object(Path, "lstat", lstat):
                return deploy.deployment_approved()
        self.assertTrue(check(regular))
        for invalid in (FileNotFoundError(), info(stat.S_IFLNK | 0o777),
                        info(stat.S_IFREG | 0o622), info(stat.S_IFREG | 0o600, uid=1001),
                        info(stat.S_IFREG | 0o600, gid=1001), info(stat.S_IFREG | 0o600, links=2)):
            self.assertFalse(check(invalid))
        for parent in (info(stat.S_IFDIR | 0o777), info(stat.S_IFDIR | 0o755, uid=1001),
                       info(stat.S_IFLNK | 0o777)):
            self.assertFalse(check(regular, parent))

    def test_ssh_binding_probe_and_fenced_deploy_do_not_start_deploy(self):
        import io
        sha = "a" * 40
        for request, expected in (
                ("verify modelfc-ssh-binding", {"status": "PASS", "check": "modelfc-ssh-binding"}),
                ("deploy stevengalvis/modelfc " + sha,
                 {**deploy.report(sha), "reason": "STATE_BOUNDARY_FAILED"})):
            with self.subTest(request=request), patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": request}), patch.object(
                    deploy, "deployment_approved", return_value=False), patch.object(
                    deploy, "deploy") as execute, patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(deploy.main(), 0)
                self.assertEqual(json.loads(output.getvalue()), expected)
                execute.assert_not_called()
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "deploy stevengalvis/modelfc " + sha}), patch.object(
                deploy, "deployment_approved", return_value=True), patch.object(
                deploy, "deploy", return_value=deploy.report(sha)) as execute, patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(deploy.main(), 0)
            execute.assert_called_once_with(sha)


if __name__ == "__main__":
    unittest.main()
