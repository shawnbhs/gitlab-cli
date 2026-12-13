"""Offline checks for the configured GitLab credential boundary."""
import base64
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import _bootstrap  # noqa: F401
import clone
import git
import remotes


ORIGIN = "https://git.example.test:8443"
REPO = ORIGIN + "/team/project.git"
SAMPLE = "fixture-only"


class GitHttpsScopeTests(unittest.TestCase):
    def test_authenticated_clone_explicitly_sanitizes_the_child_environment(self):
        parent = {"GITLAB_TOKEN_FIXTURE": SAMPLE, "UNRELATED_SECRET": "fixture-parent",
                  "GIT_DIR": "unused-fixture.git", "GIT_TRACE_CURL": "1"}
        with TemporaryDirectory() as temp, patch.dict(os.environ, parent), \
                patch.object(git.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, REPO + "\n", ""),
                    subprocess.CompletedProcess([], 1, "", "offline stub"),
                ]) as run:
            git.clone_repo_detailed(SAMPLE, REPO, str(Path(temp) / "tree"))

        args, env = run.call_args.args[0], run.call_args.kwargs["env"]
        self.assertIn("clone", args)
        encoded = base64.b64encode(f"oauth2:{SAMPLE}".encode()).decode()
        self.assertIn(f"Authorization: Basic {encoded}", env.values())
        self.assertNotIn(SAMPLE, " ".join(args))
        self.assertNotIn(encoded, " ".join(args))
        self.assertFalse(parent.keys() & env.keys())

    def test_authenticated_fetch_disables_repository_command_settings(self):
        with TemporaryDirectory() as temp, \
                patch.object(git, "is_shallow", return_value=True), \
                patch.object(git, "shallow_depth", return_value=1), \
                patch.object(git, "_git", return_value=(0, REPO, "")), \
                patch.object(git.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, REPO + "\n", ""),
                    subprocess.CompletedProcess([], 1, "", "offline stub"),
                ]) as run:
            (Path(temp) / ".git").mkdir()
            self.assertEqual(git.deepen_repo(temp, token=SAMPLE, origin=ORIGIN)["steps"], 1)

        self.assertIn("fetch", run.call_args.args[0])
        args = run.call_args.args[0]
        config = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "-c")
        self.assertEqual(config.get("core.hooksPath"), os.devnull)
        self.assertEqual(config.get("core.fsmonitor"), "false")
        self.assertEqual(config.get("core.sshCommand"), "")
        self.assertEqual(config.get("maintenance.auto"), "false")
        self.assertEqual(config.get("core.alternateRefsCommand"), "")

    def test_lfs_subprocesses_do_not_inherit_the_configured_token(self):
        encoded = base64.b64encode(f"oauth2:{SAMPLE}".encode()).decode()
        parent = {"GITLAB_TOKEN_FIXTURE": SAMPLE, "UNRELATED_SECRET": "fixture-parent",
                  "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                  "GIT_CONFIG_VALUE_0": f"Authorization: Basic {encoded}"}
        with TemporaryDirectory() as temp, patch.dict(os.environ, parent), \
                patch.object(git.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, "", ""),
                    subprocess.CompletedProcess([], 0, "git-lfs/fixture", ""),
                    subprocess.CompletedProcess([], 0, "some pointer", ""),
                    subprocess.CompletedProcess([], 0, "", ""),
                ]) as run, patch.object(git, "_LFS_PROBE", [None, None]):
            self.assertEqual(git._complete_lfs(temp, REPO, SAMPLE), "")

        calls = [call for call in run.call_args_list if "lfs" in call.args[0]]
        self.assertEqual([call.args[0][-1] for call in calls], ["version", "ls-files", "pull"])
        for call in calls:
            with self.subTest(command=call.args[0][-1]):
                self.assertNotIn(SAMPLE, str(call.args[0]))
                env = call.kwargs["env"]
                self.assertNotIn(SAMPLE, env.values())
                self.assertNotIn(f"Authorization: Basic {encoded}", env.values())
                self.assertNotIn("GITLAB_TOKEN_FIXTURE", env)
                self.assertNotIn("UNRELATED_SECRET", env)

    def test_authenticated_plaintext_clone_never_runs_or_stores_credentials(self):
        with TemporaryDirectory() as temp, \
                patch.object(git, "_run", return_value=(1, "", "offline stub")) as run, \
                patch.object(git, "save_credential") as save:
            result = git.clone_repo_detailed(SAMPLE, "http://git.example.test/team/p.git",
                                             str(Path(temp) / "tree"))
        self.assertNotEqual(result["status"], "ok")
        run.assert_not_called()
        save.assert_not_called()

    def test_configured_clone_rejects_other_origin(self):
        for url in ("https://mirror.example.test/p.git", "https://git.example.test/p.git"):
            with self.subTest(url=url), patch.object(git, "clone_repo_detailed") as run:
                result = clone._clone(SAMPLE, url, "not-written", origin=ORIGIN)
                self.assertNotEqual(result["status"], "ok")
                run.assert_not_called()

    def test_authenticated_git_config_disables_redirects_and_insecure_transport(self):
        env = git._auth_env(REPO, SAMPLE)
        config = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                  for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertIn(f"http.{ORIGIN}/.extraHeader", config)
        self.assertEqual(config.get("http.followRedirects"), "false")
        self.assertEqual(env.get("GIT_ALLOW_PROTOCOL"), "https")
        self.assertEqual(config.get("credential.helper"), "")
        self.assertEqual(config.get("filter.lfs.process"), "")
        self.assertEqual(config.get("filter.lfs.smudge"), "")
        self.assertEqual(config.get("filter.lfs.required"), "false")

    def test_rewritten_clone_target_never_reaches_authenticated_git(self):
        with TemporaryDirectory() as temp, \
                patch.object(git, "save_credential") as save, \
                patch.object(git, "_run", return_value=(0, "https://mirror.example.test/p.git", "")) as run:
            result = git.clone_repo_detailed(SAMPLE, REPO, str(Path(temp) / "tree"))
        self.assertNotEqual(result["status"], "ok")
        self.assertEqual(run.call_count, 1)
        self.assertIn("--get-url", run.call_args.args[0])
        self.assertNotIn(SAMPLE, str(run.call_args))
        save.assert_not_called()

    def test_lfs_pull_never_gets_configured_credential(self):
        with patch.object(git, "_lfs_used", return_value=True), \
                patch.object(git, "lfs_available", return_value=True), \
                patch.object(git, "_harden_repo_config"), \
                patch.object(git, "_run", return_value=(0, "", "")) as run:
            self.assertEqual(git._complete_lfs("not-written", REPO, SAMPLE), "")
        self.assertNotIn("extraHeader", str(run.call_args.kwargs.get("env_extra")))

    def test_plaintext_remote_is_not_enrolled_in_credential_helper(self):
        with patch.object(remotes.subprocess, "run", return_value=type("Result", (), {"returncode": 0})()) as run:
            self.assertFalse(remotes._credential_approve("http://git.example.test/p.git", SAMPLE))
        run.assert_not_called()

    def test_unauthenticated_http_clone_keeps_existing_transport_behavior(self):
        with TemporaryDirectory() as temp, patch.object(git, "_run", return_value=(0, "", "")) as run, \
                patch.object(git, "_finish_clone"), patch.object(git, "_complete_lfs", return_value=""), \
                patch.object(git, "is_shallow", return_value=False), patch.object(git, "shallow_depth", return_value=0):
            dest = str(Path(temp) / "tree")
            url = "http://git.example.test/team/p.git"
            self.assertEqual(git.clone_repo_detailed("", url, dest)["status"], "ok")
        self.assertIn(url, run.call_args.args[0])
        self.assertNotIn("GIT_ALLOW_PROTOCOL", run.call_args.kwargs.get("env_extra", {}))


    def test_deepen_refuses_auth_for_unverified_origin(self):
        with TemporaryDirectory() as temp, patch.object(git, "is_shallow", return_value=True), \
                patch.object(git, "shallow_depth", return_value=1), \
                patch.object(git, "_git", return_value=(0, REPO, "")), \
                patch.object(git, "_run", return_value=(1, "", "offline stub")) as run:
            (Path(temp) / ".git").mkdir()
            result = git.deepen_repo(temp, token=SAMPLE)
        self.assertEqual(result["steps"], 0)
        self.assertFalse(result["complete"])
        run.assert_not_called()

    def test_matching_origin_allows_process_only_auth(self):
        with TemporaryDirectory() as temp, patch.object(git, "_run") as run, \
                patch.object(git, "_finish_clone"), patch.object(git, "_complete_lfs", return_value=""), \
                patch.object(git, "is_shallow", return_value=False), \
                patch.object(git, "shallow_depth", return_value=0), \
                patch.object(git, "save_credential") as save:
            run.side_effect = [(0, REPO, ""), (0, "", "")]
            result = clone._clone(SAMPLE, REPO, str(Path(temp) / "tree"), origin=ORIGIN)
        self.assertEqual(result["status"], "ok")
        self.assertIn("--get-url", run.call_args_list[0].args[0])
        self.assertNotIn("env_extra", run.call_args_list[0].kwargs)
        self.assertIn("clone", run.call_args.args[0])
        self.assertNotIn(SAMPLE, run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env_extra"].get("GIT_ALLOW_PROTOCOL"), "https")
        save.assert_not_called()
