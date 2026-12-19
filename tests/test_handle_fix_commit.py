"""Verify commit isolation, destination binding, and fail-closed retry behavior."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from handle_fix_commit import clean_environment, git, git_result, handle, push_snapshot


class HandleFixCommitTests(unittest.TestCase):
    """Use ephemeral repositories and mocked networking without live credentials."""

    def setUp(self) -> None:
        """Create a tracked file and one modified working-tree snapshot."""
        temp = tempfile.TemporaryDirectory(prefix="fix-commit-test-")
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name)
        self.env = clean_environment(self.source)
        git(self.source, ["init", "--quiet", "--template="], self.env)
        self.file = self.source / "example.txt"
        self.file.write_text("before\n", encoding="utf-8")
        git(self.source, ["add", "example.txt"], self.env)
        git(
            self.source,
            ["-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "base"],
            self.env,
        )
        self.sha = git(self.source, ["rev-parse", "HEAD"], self.env).decode().strip()
        self.file.write_text("after\n", encoding="utf-8")
        self.settings = {
            "PR_REPO": "Example/target",
            "PR_REF": "feature/test",
            "PR_SHA": self.sha,
            "TOOL": "formatter",
            "TOKEN": "TEST_SENTINEL",
            "RETRY_ATTEMPTS": "2",
        }

    def test_missing_approval_produces_patch_without_network(self) -> None:
        """Generate a local patch instead of contacting GitHub without approval."""
        self.settings["PR_SHA"] = ""
        with patch("handle_fix_commit.push_snapshot") as network:
            outputs = handle(self.source, self.settings)
        network.assert_not_called()
        self.assertEqual(
            outputs, {"changes": "true", "pushed": "false", "patch_name": "fix.patch"}
        )
        self.assertIn(b"+after", (self.source / "fix.patch").read_bytes())

    def test_no_tracked_changes_are_reported_without_a_patch(self) -> None:
        """Report an unchanged tracked checkout so the action can preserve outputs."""
        self.file.write_text("before\n", encoding="utf-8")
        outputs = handle(self.source, self.settings)
        self.assertEqual(outputs, {"changes": "false", "pushed": "false"})
        self.assertFalse((self.source / "fix.patch").exists())

    def test_source_credential_config_index_and_head_are_not_used_for_push(self) -> None:
        """Isolate push preparation from source Git credentials and state."""
        git(
            self.source,
            ["config", "credential.helper", "store --file=ignored-credentials"],
            self.env,
        )
        config_before = (self.source / ".git/config").read_bytes()
        index_before = (self.source / ".git/index").read_bytes()
        captured = []

        def fake_network(cwd, env, *args):
            self.assertNotIn("TOKEN", env)
            self.assertNotIn(b"ignored-credentials", (cwd / ".git/config").read_bytes())
            captured.append(cwd)
            return True

        with patch("handle_fix_commit.push_snapshot", side_effect=fake_network):
            outputs = handle(self.source, self.settings)
        self.assertEqual(outputs["pushed"], "true")
        self.assertFalse(captured[0].exists())
        self.assertEqual(config_before, (self.source / ".git/config").read_bytes())
        self.assertEqual(index_before, (self.source / ".git/index").read_bytes())
        self.assertEqual(
            git(self.source, ["rev-parse", "HEAD"], self.env).decode().strip(), self.sha
        )

    def test_active_checkout_filter_fails_before_staging(self) -> None:
        """Reject a filtered checkout before any staging command can normalize it."""
        attributes = self.source / ".gitattributes"
        attributes.write_text("*.txt filter=lfs\n", encoding="utf-8")
        git(self.source, ["add", ".gitattributes"], self.env)
        git(
            self.source,
            ["-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "filter attributes"],
            self.env,
        )
        self.sha = git(self.source, ["rev-parse", "HEAD"], self.env).decode().strip()
        self.settings["PR_SHA"] = self.sha
        commands = []

        def record_git_result(cwd, args, env, *, input=None):
            commands.append(args)
            return git_result(cwd, args, env, input=input)

        with (
            patch("handle_fix_commit.git_result", side_effect=record_git_result),
            patch("handle_fix_commit.push_snapshot") as network,
        ):
            with self.assertRaisesRegex(ValueError, "Filtered checkouts are not supported"):
                handle(self.source, self.settings)
        network.assert_not_called()
        self.assertFalse(any(args[:1] == ["add"] for args in commands))

    def test_nonempty_source_info_attributes_fail_before_staging(self) -> None:
        """Reject benign source Git attribute overrides before staging or network access."""
        git_directory_output = git(self.source, ["rev-parse", "--absolute-git-dir"], self.env)
        git_directory = Path(git_directory_output.decode().strip())
        attributes = git_directory / "info" / "attributes"
        attributes.parent.mkdir(parents=True, exist_ok=True)
        attributes.write_text("*.txt text\n", encoding="utf-8")
        commands = []

        def record_git_result(cwd, args, env, *, input=None):
            commands.append(args)
            return git_result(cwd, args, env, input=input)

        with (
            patch("handle_fix_commit.git_result", side_effect=record_git_result),
            patch("handle_fix_commit.push_snapshot") as network,
        ):
            with self.assertRaisesRegex(ValueError, "Source Git info/attributes"):
                handle(self.source, self.settings)
        network.assert_not_called()
        self.assertFalse(any(args[:1] in (["init"], ["add"]) for args in commands))

    def test_worktree_filter_attribute_fails_closed(self) -> None:
        """Reject a worktree-only filter attribute before staging the attribute change."""
        attributes = self.source / ".gitattributes"
        attributes.write_text("*.txt text\n", encoding="utf-8")
        git(self.source, ["add", ".gitattributes"], self.env)
        git(
            self.source,
            ["-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "base attributes"],
            self.env,
        )
        self.sha = git(self.source, ["rev-parse", "HEAD"], self.env).decode().strip()
        self.settings["PR_SHA"] = self.sha
        attributes.write_text("*.txt filter=lfs\n", encoding="utf-8")
        with patch("handle_fix_commit.push_snapshot") as network:
            with self.assertRaisesRegex(ValueError, "Filtered checkouts are not supported"):
                handle(self.source, self.settings)
        network.assert_not_called()

    def test_wrong_checkout_sha_and_malformed_inputs_fail_closed(self) -> None:
        """Reject mismatched or malformed authorization inputs before network access."""
        for key, value in [
            ("PR_SHA", "a" * 40),
            ("PR_REPO", "Example/target\nspoof=true"),
            ("PR_REF", "x:refs/heads/main"),
            ("RETRY_ATTEMPTS", "0"),
        ]:
            with self.subTest(key=key), patch("handle_fix_commit.push_snapshot") as network:
                with self.assertRaises(ValueError):
                    handle(self.source, self.settings | {key: value})
                network.assert_not_called()

    def test_existing_patch_symlink_cannot_clobber_another_file(self) -> None:
        """Refuse an existing patch symlink without overwriting its destination."""
        victim = self.source / "victim"
        victim.write_text("unchanged\n", encoding="utf-8")
        (self.source / "fix.patch").symlink_to(victim)
        with self.assertRaises(FileExistsError):
            handle(self.source, self.settings, patch_only=True)
        self.assertEqual(victim.read_text(), "unchanged\n")

    def test_nested_working_directory_preserves_files_outside_staging_scope(self) -> None:
        """Preserve unrelated tracked files when staging from a nested directory."""
        with tempfile.TemporaryDirectory(prefix="nested-fix-test-") as temporary:
            root = Path(temporary)
            env = clean_environment(root)
            git(root, ["init", "--quiet", "--template="], env)
            outside = root / "README.md"
            outside.write_text("outside\n", encoding="utf-8")
            nested = root / "pkg"
            nested.mkdir()
            target = nested / "code.py"
            target.write_text("before\n", encoding="utf-8")
            git(root, ["add", "README.md", "pkg/code.py"], env)
            git(
                root,
                ["-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "base"],
                env,
            )
            sha = git(root, ["rev-parse", "HEAD"], env).decode().strip()
            target.write_text("after\n", encoding="utf-8")

            def verify_commit(
                cwd, push_env, repository, branch, approved, commit, token, attempts
            ):
                self.assertEqual(git(cwd, ["show", f"{commit}:README.md"], push_env), b"outside\n")
                self.assertEqual(git(cwd, ["show", f"{commit}:pkg/code.py"], push_env), b"after\n")
                return True

            with patch("handle_fix_commit.push_snapshot", side_effect=verify_commit):
                outputs = handle(
                    nested,
                    self.settings | {"PR_SHA": sha},
                )
            self.assertEqual(outputs["pushed"], "true")

    def test_sparse_checkout_fails_before_staging(self) -> None:
        """Reject sparse checkouts before preparing or pushing a formatter commit."""
        git(self.source, ["config", "core.sparseCheckout", "true"], self.env)
        with patch("handle_fix_commit.push_snapshot") as network:
            with self.assertRaisesRegex(ValueError, "Sparse checkouts are not supported"):
                handle(self.source, self.settings)
        network.assert_not_called()

    def test_tracked_deletions_remain_supported_in_complete_checkout(self) -> None:
        """Include tracked deletions in the locally generated patch."""
        self.file.unlink()
        outputs = handle(self.source, self.settings, patch_only=True)
        self.assertEqual(outputs["patch_name"], "fix.patch")
        patch_text = (self.source / "fix.patch").read_text(encoding="utf-8")
        self.assertIn("--- a/example.txt", patch_text)
        self.assertIn("+++ /dev/null", patch_text)

    def test_moved_head_including_another_trusted_formatter_never_rebases(self) -> None:
        """Reject moved destination heads rather than rebasing an approved snapshot."""
        for moved in ["a" * 40, "b" * 40]:
            with (
                self.subTest(moved=moved),
                patch(
                    "handle_fix_commit.git_result",
                    return_value=subprocess.CompletedProcess(
                        [], 0, f"{moved}\trefs/heads/feature/test\n".encode(), b""
                    ),
                ) as mocked,
            ):
                result = push_snapshot(
                    self.source,
                    self.env,
                    "Example/target",
                    "feature/test",
                    self.sha,
                    "c" * 40,
                    "TEST_SENTINEL",
                    2,
                )
                self.assertFalse(result)
                self.assertEqual(mocked.call_count, 1)

    def test_successful_lookup_of_missing_ref_fails_closed(self) -> None:
        """Treat a successful empty remote lookup as a confirmed absent ref."""
        with patch(
            "handle_fix_commit.git_result",
            return_value=subprocess.CompletedProcess([], 0, b"", b""),
        ) as mocked:
            self.assertFalse(
                push_snapshot(
                    self.source,
                    self.env,
                    "Example/target",
                    "feature/test",
                    self.sha,
                    "c" * 40,
                    "TEST_SENTINEL",
                    2,
                )
            )
        self.assertEqual(mocked.call_count, 1)

    def test_transient_lookup_errors_retry_without_changing_the_lease(self) -> None:
        """Retry transient transport failures while retaining the approved lease."""
        ref = "refs/heads/feature/test"
        expected = f"{self.sha}\t{ref}\n".encode()
        commit = "c" * 40
        with patch(
            "handle_fix_commit.git_result",
            side_effect=[
                subprocess.CompletedProcess([], 128, b"", b"temporary transport error"),
                subprocess.CompletedProcess([], 0, expected, b""),
                subprocess.CompletedProcess([], 0, b"pushed", b""),
            ],
        ) as commands:
            self.assertTrue(
                push_snapshot(
                    self.source,
                    self.env,
                    "Example/target",
                    "feature/test",
                    self.sha,
                    commit,
                    "TEST_SENTINEL",
                    2,
                )
            )
        self.assertEqual(commands.call_count, 3)
        push_args = commands.call_args_list[-1].args[1]
        self.assertIn(f"--force-with-lease={ref}:{self.sha}", push_args)

    def test_failed_push_and_transient_confirmation_retry_same_snapshot(self) -> None:
        """Retry an ambiguous push after lookup transport errors with the same lease."""
        ref = "refs/heads/feature/test"
        expected = f"{self.sha}\t{ref}\n".encode()
        with patch(
            "handle_fix_commit.git_result",
            side_effect=[
                subprocess.CompletedProcess([], 0, expected, b""),
                subprocess.CompletedProcess([], 1, b"", b"temporary push error"),
                subprocess.CompletedProcess([], 128, b"", b"temporary lookup error"),
                subprocess.CompletedProcess([], 0, expected, b""),
                subprocess.CompletedProcess([], 0, b"pushed", b""),
            ],
        ) as commands:
            self.assertTrue(
                push_snapshot(
                    self.source,
                    self.env,
                    "Example/target",
                    "feature/test",
                    self.sha,
                    "c" * 40,
                    "TEST_SENTINEL",
                    2,
                )
            )
        pushes = [call.args[1] for call in commands.call_args_list if call.args[1][0] == "push"]
        self.assertEqual(len(pushes), 2)
        for args in pushes:
            self.assertIn(f"--force-with-lease={ref}:{self.sha}", args)

    def test_retry_keeps_explicit_destination_and_immutable_lease(self) -> None:
        """Retain the authorized destination and expected head through retries."""
        commit = "c" * 40
        ref = "refs/heads/feature/test"
        expected = f"{self.sha}\t{ref}\n".encode()
        with patch(
            "handle_fix_commit.git_result",
            side_effect=[
                subprocess.CompletedProcess([], 0, expected, b""),
                subprocess.CompletedProcess([], 1, b"", b"failed"),
                subprocess.CompletedProcess([], 0, expected, b""),
                subprocess.CompletedProcess([], 0, expected, b""),
                subprocess.CompletedProcess([], 0, b"pushed", b""),
            ],
        ) as commands:
            self.assertTrue(
                push_snapshot(
                    self.source,
                    self.env,
                    "Example/target",
                    "feature/test",
                    self.sha,
                    commit,
                    "TEST_SENTINEL",
                    2,
                )
            )
        pushes = [call.args[1] for call in commands.call_args_list if call.args[1][0] == "push"]
        self.assertEqual(len(pushes), 2)
        for args in pushes:
            self.assertIn(f"--force-with-lease={ref}:{self.sha}", args)
            self.assertIn("https://github.com/Example/target.git", args)
            self.assertNotIn("TEST_SENTINEL", " ".join(args))

    def test_acknowledged_push_succeeds_without_a_followup_lookup(self) -> None:
        """Accept an acknowledged push without requiring another remote lookup."""
        ref = "refs/heads/feature/test"
        expected = f"{self.sha}\t{ref}\n".encode()
        with patch(
            "handle_fix_commit.git_result",
            side_effect=[
                subprocess.CompletedProcess([], 0, expected, b""),
                subprocess.CompletedProcess([], 0, b"pushed", b""),
            ],
        ) as commands:
            self.assertTrue(
                push_snapshot(
                    self.source,
                    self.env,
                    "Example/target",
                    "feature/test",
                    self.sha,
                    "c" * 40,
                    "TEST_SENTINEL",
                    2,
                )
            )
        self.assertEqual(commands.call_count, 2)

    def test_ambiguous_push_is_recovered_by_remote_ref(self) -> None:
        """Accept a nonzero push only when the destination now names the commit."""
        ref = "refs/heads/feature/test"
        expected = f"{self.sha}\t{ref}\n".encode()
        pushed = f"{'c' * 40}\t{ref}\n".encode()
        with patch(
            "handle_fix_commit.git_result",
            side_effect=[
                subprocess.CompletedProcess([], 0, expected, b""),
                subprocess.CompletedProcess([], 1, b"", b"connection lost"),
                subprocess.CompletedProcess([], 0, pushed, b""),
            ],
        ) as commands:
            self.assertTrue(
                push_snapshot(
                    self.source,
                    self.env,
                    "Example/target",
                    "feature/test",
                    self.sha,
                    "c" * 40,
                    "TEST_SENTINEL",
                    2,
                )
            )
        self.assertEqual(commands.call_count, 3)

    def test_action_entry_points_use_isolated_python(self) -> None:
        """Launch both credential-bearing script paths with isolated Python."""
        action = Path(__file__).resolve().parents[1] / "action.yaml"
        invocations = [
            line.strip()
            for line in action.read_text(encoding="utf-8").splitlines()
            if '"$GITHUB_ACTION_PATH/handle_fix_commit.py"' in line
        ]
        self.assertEqual(
            invocations,
            [
                'python3 -I "$GITHUB_ACTION_PATH/handle_fix_commit.py"',
                'python3 -I "$GITHUB_ACTION_PATH/handle_fix_commit.py"',
            ],
        )

    def test_inherited_secret_and_git_environment_is_not_forwarded(self) -> None:
        """Exclude inherited credentials and Git overrides from the clean environment."""
        with patch.dict(os.environ, {"GH_TOKEN": "sentinel", "GIT_CONFIG_COUNT": "99"}):
            env = clean_environment(self.source)
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GIT_CONFIG_COUNT", env)


if __name__ == "__main__":
    unittest.main()
