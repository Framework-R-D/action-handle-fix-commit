"""Prepare tracked-file fixes in an isolated Git repository and push one snapshot."""

from __future__ import annotations

import base64
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path


def clean_environment(home: Path) -> dict[str, str]:
    """Exclude inherited credentials, Git overrides, and executable configuration."""
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "github-actions[bot]",
        "GIT_COMMITTER_NAME": "github-actions[bot]",
        "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    }


def git_result(
    cwd: Path, args: list[str], env: dict[str, str], *, input: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run Git without printing subprocess output or secret-bearing arguments."""
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=cwd,
        env=env,
        input=input,
        capture_output=True,
        check=False,
    )


def git(cwd: Path, args: list[str], env: dict[str, str], *, check: bool = True) -> bytes:
    """Return successful Git output while keeping diagnostics private."""
    result = git_result(cwd, args, env)
    if check and result.returncode:
        raise ValueError("Git operation failed; no subprocess output was disclosed")
    return result.stdout if result.returncode == 0 else b""


def push_snapshot(
    cwd: Path,
    env: dict[str, str],
    repository: str,
    branch: str,
    sha: str,
    commit: str,
    token: str,
    attempts: int,
) -> bool:
    """Retry only against the approved SHA, never fetch or rebase onto a new head."""
    url = f"https://github.com/{repository}.git"
    ref = f"refs/heads/{branch}"
    expected_head = f"{sha}\t{ref}\n".encode()
    expected_commit = f"{commit}\t{ref}\n".encode()
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    network_env = env | {
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": f"http.{url}.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {auth}",
        "GIT_CONFIG_KEY_1": "http.followRedirects",
        "GIT_CONFIG_VALUE_1": "false",
        "GIT_CONFIG_KEY_2": "credential.helper",
        "GIT_CONFIG_VALUE_2": "",
    }
    for _ in range(attempts):
        lookup = git_result(cwd, ["ls-remote", "--refs", url, ref], network_env)
        if lookup.returncode:
            continue
        if lookup.stdout == expected_commit:
            return True  # An interrupted push may already have succeeded.
        if lookup.stdout != expected_head:
            return False
        push = git_result(
            cwd,
            [
                "push",
                "--porcelain",
                "--recurse-submodules=no",
                f"--force-with-lease={ref}:{sha}",
                url,
                f"{commit}:{ref}",
            ],
            network_env,
        )
        if push.returncode == 0:
            return True
        lookup = git_result(cwd, ["ls-remote", "--refs", url, ref], network_env)
        if lookup.returncode:
            continue
        if lookup.stdout == expected_commit:
            return True
        if lookup.stdout != expected_head:
            return False
    return False


def reject_checkout_filters(
    work_tree: Path, git_directory: Path, head: str, env: dict[str, str]
) -> None:
    """Reject active checkout filters before staging can normalize files."""
    paths = git(git_directory, ["ls-tree", "-r", "-z", "--name-only", head], env).split(b"\0")
    paths = [path for path in paths if path]
    if not paths:
        return
    path_input = b"\0".join(paths) + b"\0"
    for cached in (True, False):
        args = ["check-attr", "-z"]
        if cached:
            args.append("--cached")
        args.extend(["--stdin", "filter"])
        result = git_result(work_tree, args, env, input=path_input)
        if result.returncode:
            raise ValueError("Unable to validate checkout filters")
        fields = result.stdout.split(b"\0")
        if fields and fields[-1] == b"":
            fields.pop()
        if len(fields) != len(paths) * 3:
            raise ValueError("Unable to validate checkout filters")
        for index in range(0, len(fields), 3):
            if fields[index] != paths[index // 3]:
                raise ValueError("Unable to validate checkout filters")
            attribute, value = fields[index + 1 : index + 3]
            if attribute != b"filter":
                raise ValueError("Unable to validate checkout filters")
            if value not in (b"unspecified", b"unset"):
                raise ValueError("Filtered checkouts are not supported")


def reject_source_info_attributes(*git_directories: Path) -> None:
    """Reject nonempty or unverifiable source attributes hidden by isolated Git state."""
    for git_directory in git_directories:
        if not git_directory.is_absolute():
            raise ValueError("Unable to validate source Git attributes")
        attributes = git_directory / "info" / "attributes"
        try:
            metadata = attributes.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise ValueError("Unable to validate source Git attributes") from None
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Unable to validate source Git attributes")
        if metadata.st_size:
            raise ValueError("Source Git info/attributes overrides are not supported")


def handle(source: Path, settings: dict[str, str], *, patch_only: bool = False) -> dict[str, str]:
    """Commit only tracked changes, leaving source Git config, refs, and index intact."""
    repository = settings["PR_REPO"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid target repository")
    if repository.split("/")[1] in {".", ".."}:
        raise ValueError("Invalid target repository")
    branch = settings["PR_REF"]
    if not branch or branch.startswith(("-", "refs/")) or any(ord(c) < 32 for c in branch):
        raise ValueError("Invalid target branch")
    approved = settings.get("PR_SHA", "")
    if approved and not re.fullmatch(r"[0-9a-f]{40}", approved):
        raise ValueError("Expected a full immutable source SHA")
    attempts_text = settings.get("RETRY_ATTEMPTS", "6")
    if not re.fullmatch(r"[1-9][0-9]?", attempts_text) or int(attempts_text) > 20:
        raise ValueError("retry-attempts must be between 1 and 20")
    tool = settings["TOOL"]
    if not tool or len(tool) > 100 or any(ord(c) < 32 for c in tool):
        raise ValueError("Invalid tool label")

    with tempfile.TemporaryDirectory(prefix="handle-fix-commit-") as temp:
        isolated = Path(temp)
        env = clean_environment(isolated)
        git(source, ["check-ref-format", f"refs/heads/{branch}"], env)
        head = git(source, ["rev-parse", "--verify", "HEAD^{commit}"], env).decode().strip()
        if approved and head != approved:
            raise ValueError("Checkout HEAD does not match the approved source SHA")
        sparse = git(
            source, ["config", "--bool", "--get", "core.sparseCheckout"], env, check=False
        )
        if sparse.strip() == b"true":
            raise ValueError("Sparse checkouts are not supported")
        work_tree = Path(os.fsdecode(git(source, ["rev-parse", "--show-toplevel"], env)).strip())
        source_git_directory = Path(
            os.fsdecode(git(source, ["rev-parse", "--absolute-git-dir"], env)).strip()
        )
        common = git(source, ["rev-parse", "--path-format=absolute", "--git-common-dir"], env)
        common_directory = Path(os.fsdecode(common).strip())
        reject_source_info_attributes(source_git_directory, common_directory)
        objects = common_directory / "objects"
        if any(c in str(objects) for c in "\r\n"):
            raise ValueError("Invalid Git object directory")
        git(isolated, ["init", "--quiet", "--template="], env)
        # Only objects are shared; source hooks, remotes, credential helpers and filters are not.
        (isolated / ".git/objects/info/alternates").write_text(f"{objects}\n", encoding="utf-8")
        env = env | {"GIT_WORK_TREE": str(work_tree), "GIT_DIR": str(isolated / ".git")}
        git(isolated, ["read-tree", head], env)
        reject_checkout_filters(work_tree, isolated, head, env)
        git(source, ["add", "-u", "--", "."], env)
        patch = git(
            isolated, ["diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", head], env
        )
        if not patch:
            return {"changes": "false", "pushed": "false"}
        tree = git(isolated, ["write-tree"], env).decode().strip()
        commit = git(isolated, ["commit-tree", tree, "-p", head, "-m", f"Apply {tool} fixes"], env)
        commit_sha = commit.decode().strip()
        token = settings.get("TOKEN", "")
        if (
            not patch_only
            and approved
            and token
            and push_snapshot(
                isolated, env, repository, branch, approved, commit_sha, token, int(attempts_text)
            )
        ):
            return {
                "changes": "true",
                "pushed": "true",
                "commit_sha": commit_sha,
                "commit_sha_short": commit_sha[:7],
            }
        # Exclusive creation prevents overwriting target files or following a pre-existing symlink.
        descriptor = os.open(source / "fix.patch", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as patch_file:
            patch_file.write(patch)
        return {"changes": "true", "pushed": "false", "patch_name": "fix.patch"}


def main() -> None:
    """Publish only validated fixed-name outputs; never expose underlying Git diagnostics."""
    outputs = handle(
        Path.cwd(), dict(os.environ), patch_only=os.environ.get("PATCH_ONLY") == "true"
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output_file:
        for name, value in outputs.items():
            output_file.write(f"{name}={value}\n")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError):
        raise SystemExit(
            "Fix handling failed closed; check approved snapshot and patch destination"
        ) from None
