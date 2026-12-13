#!/usr/bin/env python3
# tests/test_git_credential_mechanics.py — W3 hardening.
#
# The leak: clone_repo() handed `http://oauth2:<token>@host/…` to `git clone`,
# and git writes the clone URL verbatim into .git/config — every cloned repository held
# the live admin PAT at mode 0644. The existing suite asserts the SHAPE of a
# clean .git/config; this file pins the MECHANISM that keeps it clean, because
# the shape assertion passes for a clone that never authenticated at all.
#
# Four properties, each a separate way the fix could be undone by a later edit:
#   * the token is not in argv (/proc/<pid>/cmdline is world-readable)
#   * the token reaches git as env-only config, which git does NOT copy into
#     the new repo — unlike `git clone -c key=value`, which it deliberately
#     persists, and which would reintroduce the exact bug
#   * a URL that already embeds a credential is stripped before we store it
#   * credential fields carrying CR/LF/NUL are refused (git-credential is a
#     newline-delimited protocol; a newline injects extra fields)
#
# Offline: git._run is replaced with a capture. No token value is real — the
# strings below are constructed in-process.

import base64
import os
import unittest
from unittest.mock import patch

from _bootstrap import TempTreeTestCase, assert_no_credentials

import git as gitlib

FAKE_TOKEN = "glpat-" + "FAKEtokenFAKEtokenFK"
CLEAN_URL = "https://git.example.net/initech/feed-ms.git"


class UrlHygieneTests(unittest.TestCase):

    def test_userinfo_is_stripped_from_an_api_supplied_url(self):
        """Anyone who can create a project on the instance controls this
        string, so a project whose http_url_to_repo already embeds a
        credential would otherwise have it written into .git/config by us."""
        dirty = f"https://oauth2:{FAKE_TOKEN}@git.example.net/initech/feed-ms.git"
        self.assertEqual(gitlib.strip_userinfo(dirty), CLEAN_URL)

    def test_stripping_is_idempotent_and_leaves_a_clean_url_alone(self):
        self.assertEqual(gitlib.strip_userinfo(CLEAN_URL), CLEAN_URL)
        self.assertEqual(
            gitlib.strip_userinfo(gitlib.strip_userinfo(
                f"http://u:p@git.example.net/x.git")), "http://git.example.net/x.git")

    def test_base_url_is_the_scheme_host_pair_git_matches_config_on(self):
        self.assertEqual(gitlib.base_url(CLEAN_URL), "https://git.example.net/")
        self.assertEqual(gitlib.base_url("https://h:8929/a/b.git"),
                         "https://h:8929/")

    def test_legacy_inject_token_only_accepts_https(self):
        """Compatibility helper for HTTPS URLs; never use for persisted URLs."""
        out = gitlib.inject_token(CLEAN_URL, FAKE_TOKEN)
        self.assertIn("oauth2:", out)
        self.assertIn("DANGEROUS", gitlib.inject_token.__doc__ or "")
        plaintext = "http://git.example.net/initech/feed-ms.git"
        self.assertEqual(gitlib.inject_token(plaintext, FAKE_TOKEN), plaintext)

    def test_inject_token_does_not_double_inject(self):
        once = gitlib.inject_token(CLEAN_URL, FAKE_TOKEN)
        self.assertEqual(gitlib.inject_token(once, FAKE_TOKEN), once)


def git_config(env):
    return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(int(env["GIT_CONFIG_COUNT"]))}


AUTH_KEY = "http.https://git.example.net/.extraHeader"


class AuthEnvTests(unittest.TestCase):

    def test_the_token_is_carried_as_an_env_only_http_header(self):
        env = gitlib._auth_env(CLEAN_URL, FAKE_TOKEN)
        config = git_config(env)
        self.assertTrue(config[AUTH_KEY].startswith("Authorization: Basic "))
        self.assertEqual(config["http.followRedirects"], "false")
        self.assertEqual(config["http.sslVerify"], "true")
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")

    def test_the_header_actually_authenticates_as_oauth2(self):
        """A header that decodes to the wrong thing would fail closed at clone
        time, which is exactly what a silent refactor here would cause."""
        env = gitlib._auth_env(CLEAN_URL, FAKE_TOKEN)
        blob = git_config(env)[AUTH_KEY].split("Basic ", 1)[1]
        self.assertEqual(base64.b64decode(blob).decode(),
                         f"oauth2:{FAKE_TOKEN}")

    def test_the_header_is_scoped_to_one_exact_host(self):
        """Unscoped, a redirect to another host would carry the credential."""
        first = git_config(gitlib._auth_env(CLEAN_URL, FAKE_TOKEN))
        other = git_config(gitlib._auth_env("https://elsewhere.example.net/x.git", FAKE_TOKEN))
        self.assertEqual({k for k in first if k.endswith(".extraHeader")}, {AUTH_KEY})
        self.assertEqual({k for k in other if k.endswith(".extraHeader")},
                         {"http.https://elsewhere.example.net/.extraHeader"})

    def test_the_authenticated_process_replaces_inherited_config_overrides(self):
        inherited = {"GIT_CONFIG_COUNT": "20", "GIT_CONFIG_KEY_19": "http.followRedirects",
                     "GIT_CONFIG_VALUE_19": "true", "GIT_SSL_NO_VERIFY": "1"}
        with patch.dict(os.environ, inherited), patch.object(gitlib.subprocess, "run") as run:
            run.return_value = gitlib.subprocess.CompletedProcess([], 0, "", "")
            gitlib._run([gitlib.GIT_BIN, "--version"], env_extra=gitlib._auth_env(CLEAN_URL, FAKE_TOKEN))
        effective = run.call_args.kwargs["env"]
        self.assertLess(int(effective["GIT_CONFIG_COUNT"]), 20)
        self.assertEqual(git_config(effective)["http.followRedirects"], "false")
        self.assertNotIn("GIT_SSL_NO_VERIFY", effective)

    def test_a_token_containing_a_newline_is_refused(self):
        """An HTTP header cannot contain CR/LF — this is a header-injection
        guard, not cosmetics."""
        for bad in ("tok\nen", "tok\ren", "tok\x00en"):
            self.assertEqual(gitlib._auth_env(CLEAN_URL, bad), {})

    def test_no_token_yields_no_auth_environment(self):
        self.assertEqual(gitlib._auth_env(CLEAN_URL, ""), {})


class CloneArgvTests(TempTreeTestCase):
    """git._run is captured, so this runs offline and asserts what would have
    been handed to git."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self._run = gitlib._run
        save = patch.object(gitlib, "save_credential")
        self.save = save.start()
        self.addCleanup(save.stop)
        known = patch.object(gitlib, "credential_known")
        self.known = known.start()
        self.addCleanup(known.stop)

        def fake_run(args, cwd=None, timeout=None, env_extra=None):
            self.calls.append({"args": list(args), "env": dict(env_extra or {})})
            if "--get-url" in args:
                return 0, args[-1], ""  # Git reports no configured URL rewrite.
            if "clone" in args:
                target = args[-1]
                os.makedirs(os.path.join(target, ".git"), exist_ok=True)
                with open(os.path.join(target, ".git", "config"), "w") as fh:
                    fh.write('[remote "origin"]\n\turl = '
                             f'{args[-2]}\n')
            return 0, "", ""
        gitlib._run = fake_run

    def tearDown(self):
        gitlib._run = self._run
        super().tearDown()

    def clone(self, url=CLEAN_URL, token=FAKE_TOKEN):
        target = os.path.join(self.dest, "initech", "feed-ms")
        ok = gitlib.clone_repo(token, url, target)
        # clone_repo also runs post-clone checks through _run; pick the clone.
        clone_calls = [c for c in self.calls if "clone" in c["args"]]
        self.assertTrue(ok)
        self.assertTrue(clone_calls, "git clone was never invoked")
        self.save.assert_not_called()
        self.known.assert_not_called()
        return ok, target, clone_calls[-1]

    def test_the_token_never_appears_in_the_command_line(self):
        """/proc/<pid>/cmdline is readable by every local account; the old
        tokenised URL argument exposed the PAT to all of them."""
        self.clone()
        for call in self.calls:
            self.assertNotIn(FAKE_TOKEN, " ".join(call["args"]))

    def test_the_url_handed_to_git_is_the_clean_one(self):
        _, _, call = self.clone()
        self.assertIn(CLEAN_URL, call["args"])

    def test_a_credential_bearing_api_url_is_cleaned_before_git_sees_it(self):
        dirty = f"https://oauth2:{FAKE_TOKEN}@git.example.net/initech/feed-ms.git"
        _, _, call = self.clone(url=dirty)
        self.assertNotIn(FAKE_TOKEN, " ".join(call["args"]))
        self.assertIn(CLEAN_URL, call["args"])

    def test_the_double_dash_separator_is_present(self):
        """Without `--`, a URL beginning with `-` is consumed as an option;
        `--upload-pack=<cmd>` is a real RCE."""
        _, _, call = self.clone()
        self.assertIn("--", call["args"])
        self.assertLess(call["args"].index("--"), call["args"].index(CLEAN_URL))

    def test_the_credential_travels_in_the_environment_instead(self):
        _, _, call = self.clone()
        self.assertIn(AUTH_KEY, git_config(call["env"]))

    def test_the_clone_is_not_given_persisting_dash_c_config(self):
        """`git clone -c http.…extraHeader=…` is persisted into .git/config by
        design — using it here would reintroduce the whole defect."""
        _, _, call = self.clone()
        self.assertNotIn("-c", call["args"])

    def test_the_resulting_config_holds_no_credential(self):
        _, target, _ = self.clone()
        assert_no_credentials(self, target)

    def test_the_new_repository_config_is_not_world_readable(self):
        _, target, _ = self.clone()
        mode = os.stat(os.path.join(target, ".git", "config")).st_mode & 0o777
        self.assertEqual(mode, 0o600, f"config left at {oct(mode)}")

    def test_a_refused_url_is_never_cloned(self):
        ok = gitlib.clone_repo(FAKE_TOKEN, "ext::sh -c id",
                               os.path.join(self.dest, "x"))
        self.assertFalse(ok)
        self.assertEqual(self.calls, [], "an unsafe URL reached git")


class CredentialProtocolTests(unittest.TestCase):
    """git-credential is a newline-delimited key=value protocol."""

    def test_a_field_containing_a_newline_is_refused(self):
        for bad_url in ("https://git.example.\nnet/x.git",):
            self.assertFalse(gitlib.save_credential(bad_url, FAKE_TOKEN))
        self.assertFalse(gitlib.save_credential(CLEAN_URL, "tok\nen"))
        self.assertFalse(gitlib.save_credential(CLEAN_URL, "tok\x00en"))

    def test_a_non_http_scheme_is_refused(self):
        self.assertFalse(gitlib.save_credential("ssh://git@h/x.git", FAKE_TOKEN))

    def test_an_empty_token_is_refused(self):
        self.assertFalse(gitlib.save_credential(CLEAN_URL, ""))


class PersistedCredentialDetectionTests(TempTreeTestCase):
    """The belt-and-braces post-clone check must actually detect a credential,
    otherwise it is decoration."""

    def test_a_tokenised_origin_is_detected(self):
        repo = self.make_repo(
            "initech/leaky",
            origin=f"http://oauth2:{FAKE_TOKEN}@git.example.net/initech/leaky.git")
        self.assertTrue(gitlib.remote_has_userinfo(repo))

    def test_a_clean_origin_is_not_flagged(self):
        repo = self.make_project_clone("initech/feed-ms")
        self.assertFalse(gitlib.remote_has_userinfo(repo))

    def test_a_directory_with_no_origin_is_not_flagged(self):
        repo = self.make_repo("initech/no-origin")
        self.assertFalse(gitlib.remote_has_userinfo(repo))


if __name__ == "__main__":
    unittest.main(verbosity=2)
