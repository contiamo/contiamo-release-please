"""Git operations for contiamo-release-please."""

import re
import subprocess
from pathlib import Path

from contiamo_release_please.analyser import BITBUCKET_MERGED_PR_RE

# Field and record separators for multi-field `git log` output. Both are
# ASCII control characters that never appear in commit messages.
_FIELD_SEP = "\x1f"
_RECORD_SEP = "\x1e"
_LOG_FORMAT = f"%H{_FIELD_SEP}%s{_FIELD_SEP}%b{_RECORD_SEP}"


class GitError(Exception):
    """Raised when git operations fail."""

    pass


def redact_credentials(remote_url: str) -> str:
    """Replace the user and password in a remote URL with ***.

    CI jobs put an access token in the origin URL to push over https, so the raw
    URL must not reach an error message or a log.
    """
    return re.sub(r"://[^/@]*@", "://***@", remote_url)


def get_git_root() -> Path:
    """Get the root directory of the git repository.

    Returns:
        Path to git repository root

    Raises:
        GitError: If not in a git repository
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],  # noqa: S607 - git is found through PATH
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(result.stdout.strip())
    except subprocess.CalledProcessError as e:
        error_msg = e.stderr.strip()
        if "not a git repository" in error_msg.lower():
            raise GitError(
                "Not in a git repository. Please run this command from within a git repository.\n"
                "To initialise a git repository, run: git init"
            )
        raise GitError(f"Git command failed: {error_msg}")
    except FileNotFoundError:
        raise GitError("Git not found. Please ensure git is installed.")


def _run_git_command(args: list[str], cwd: Path | str | None = None) -> str:
    """Run a git command and return output.

    Args:
        args: Git command arguments (e.g., ['log', '--oneline'])
        cwd: Working directory for git command (default: git repository root)

    Returns:
        Command output as string

    Raises:
        GitError: If git command fails
    """
    # Default to git repository root
    if cwd is None:
        cwd = get_git_root()

    try:
        result = subprocess.run(  # noqa: S603 - argument list, no shell
            ["git"] + args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        raise GitError(f"Git command failed: {e.stderr.strip()}")
    except FileNotFoundError:
        raise GitError("Git not found. Please ensure git is installed.")


def get_latest_tag(
    cwd: Path | None = None, version_prefix: str = ""
) -> str | None:
    """Get the latest semver git tag reachable from the current branch.

    Automatically fetches tags from remote to ensure up-to-date results.
    This is important for CI environments with shallow clones and local
    development where tags may not have been pulled recently.

    Uses --match to filter for semver-shaped tags only, preventing
    non-semver tags (e.g., 'v1', 'latest') from being picked up.
    The match pattern is built from the configured version prefix.

    Args:
        cwd: Repository directory (default: git root)
        version_prefix: Version prefix from config (e.g., 'v', 'version-', or '')

    Returns:
        Latest tag string (e.g., 'v1.2.3' or '1.2.3') or None if no tags exist

    Raises:
        GitError: If git operations fail
    """
    # Default to git repository root
    if cwd is None:
        cwd = get_git_root()

    # Fetch tags from remote to ensure we have the latest
    # Use --tags to fetch only tags (faster than full fetch)
    try:
        subprocess.run(
            ["git", "fetch", "--tags", "origin"],  # noqa: S607 - git is found through PATH
            cwd=str(cwd),
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError:
        # If fetch fails (e.g., offline, no remote, auth issues),
        # continue with local tags - better than failing completely
        pass
    except FileNotFoundError:
        # Git not found - will fail below anyway
        pass

    try:
        # Build match patterns to only match semver-shaped tags.
        # This prevents non-semver tags like 'v1' or 'latest' from being picked up
        # (e.g., GitHub Actions major version tags).
        # We always include 'v' prefix pattern as a fallback since it's the most
        # common convention, even if the configured prefix differs.
        match_args = [
            "--match", f"{version_prefix}[0-9]*.[0-9]*.[0-9]*",
            "--match", "v[0-9]*.[0-9]*.[0-9]*",
        ]

        # Get the latest tag reachable from HEAD
        # --abbrev=0 shows only the tag name without commit info
        output = _run_git_command(
            ["describe", "--tags", "--abbrev=0"] + match_args,
            cwd=cwd,
        )
        return output if output else None
    except GitError:
        # No tags exist yet or no tags reachable from HEAD
        return None


def normalise_commit_subject(subject: str, body: str) -> str:
    """Return the subject line the rest of the tool should analyse.

    Most hosts put the conventional-commit text in the subject line, so the
    subject is returned unchanged. Bitbucket Cloud is the exception: every
    merged pull request gets the subject "Merged in <branch> (pull request #N)"
    and the PR title is pushed down into the body. For those commits the
    first non-empty body line (the title) is promoted to the subject and the
    PR number is kept as a "(pull request #N)" suffix so it can be turned
    into a changelog link later.

    If the body is empty (someone rewrote the merge message), the raw subject
    is returned and the commit is treated as non-conventional.

    Args:
        subject: Commit subject line (%s)
        body: Commit body (%b), may be empty

    Returns:
        Subject to analyse
    """
    match = BITBUCKET_MERGED_PR_RE.match(subject.strip())
    if not match:
        return subject

    for line in body.splitlines():
        title = line.strip()
        if title:
            return f"{title} (pull request #{match.group('pr_id')})"

    return subject


def _parse_log_records(output: str) -> list[tuple[str, str]]:
    """Parse `git log` output produced with _LOG_FORMAT into (sha, subject) pairs."""
    commits: list[tuple[str, str]] = []
    for record in output.split(_RECORD_SEP):
        if not record.strip():
            continue
        parts = record.lstrip("\n").split(_FIELD_SEP, 2)
        sha = parts[0].strip()
        subject = parts[1].strip() if len(parts) > 1 else ""
        body = parts[2] if len(parts) > 2 else ""
        commits.append((sha, normalise_commit_subject(subject, body)))
    return commits


def get_commits_with_sha_since_tag(
    tag: str | None = None, cwd: Path | None = None
) -> list[tuple[str, str]]:
    """Get commit SHAs and messages since a given tag.

    Subjects are passed through normalise_commit_subject so Bitbucket merge
    commits surface their PR title rather than the generic "Merged in" line.

    Args:
        tag: Git tag to start from (None = get all commits)
        cwd: Repository directory (default: current directory)

    Returns:
        List of (sha, message) tuples

    Raises:
        GitError: If git operations fail
    """
    range_spec = f"{tag}..HEAD" if tag else "HEAD"
    output = _run_git_command(
        ["log", range_spec, f"--pretty=format:{_LOG_FORMAT}"],
        cwd=cwd,
    )
    if not output:
        return []
    return _parse_log_records(output)


def get_commits_since_tag(tag: str | None = None, cwd: Path | None = None) -> list[str]:
    """Get commit messages since a given tag.

    Args:
        tag: Git tag to start from (None = get all commits)
        cwd: Repository directory (default: current directory)

    Returns:
        List of commit messages

    Raises:
        GitError: If git operations fail
    """
    return [msg for _, msg in get_commits_with_sha_since_tag(tag, cwd)]


def get_latest_commit_message(cwd: Path | None = None) -> str:
    """Get the latest commit message (subject line).

    Args:
        cwd: Repository directory (default: git root)

    Returns:
        Latest commit message

    Raises:
        GitError: If unable to get commit message
    """
    output = _run_git_command(
        ["log", "-1", f"--pretty=format:{_LOG_FORMAT}"], cwd=cwd
    )
    records = _parse_log_records(output) if output else []
    if not records:
        raise GitError("No commits found in repository")
    return records[0][1]


def extract_version_from_tag(tag: str) -> str:
    """Extract version number from a git tag.

    Args:
        tag: Git tag (e.g., 'v1.2.3' or '1.2.3')

    Returns:
        Version string without prefix (e.g., '1.2.3')
    """
    # Remove common prefixes like 'v', 'version-', etc.
    version = re.sub(r"^(v|version-?)", "", tag, flags=re.IGNORECASE)
    return version


def get_current_branch(git_root: Path) -> str:
    """Get the name of the current git branch.

    Args:
        git_root: Git repository root path

    Returns:
        Current branch name

    Raises:
        GitError: If unable to determine current branch
    """
    try:
        result = subprocess.run(
            ["git", "branch", "--show-current"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
            text=True,
        )
        branch = result.stdout.strip()
        if not branch:
            raise GitError("Unable to determine current branch (detached HEAD?)")
        return branch
    except subprocess.CalledProcessError as e:
        raise GitError(f"Failed to get current branch: {e.stderr.decode().strip()}")


def tag_exists(tag_name: str, git_root: Path) -> bool:
    """Check if a git tag exists locally or remotely.

    Args:
        tag_name: Name of the tag to check
        git_root: Git repository root path

    Returns:
        True if tag exists, False otherwise
    """
    try:
        # Check if tag exists locally
        result = subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "rev-parse", "--verify", f"refs/tags/{tag_name}"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return True

        # Check if tag exists remotely
        result = subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "ls-remote", "--tags", "origin", tag_name],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            capture_output=True,
            text=True,
            check=False,
        )
        return bool(result.stdout.strip())

    except subprocess.SubprocessError:
        return False


def create_tag(tag_name: str, message: str, git_root: Path) -> None:
    """Create an annotated git tag.

    Args:
        tag_name: Name of the tag (e.g., 'v1.2.3')
        message: Tag annotation message
        git_root: Git repository root path

    Raises:
        GitError: If tag creation fails
    """
    try:
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "tag", "-a", tag_name, "-m", message],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode().strip() if e.stderr else ""
        raise GitError(f"Failed to create tag '{tag_name}': {stderr}")


def create_lightweight_tag(tag_name: str, target: str, git_root: Path) -> None:
    """Create or move a lightweight git tag (force).

    Lightweight tags are used for major version pointers (e.g., 'v1')
    following the GitHub Actions convention.

    Args:
        tag_name: Name of the tag (e.g., 'v1')
        target: Target ref to point the tag at (e.g., 'v1.2.3')
        git_root: Git repository root path

    Raises:
        GitError: If tag creation fails
    """
    try:
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "tag", "-f", tag_name, target],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode().strip() if e.stderr else ""
        raise GitError(f"Failed to create lightweight tag '{tag_name}': {stderr}")


def force_push_tag(tag_name: str, git_root: Path) -> None:
    """Force-push a git tag to remote origin.

    Args:
        tag_name: Name of the tag to push
        git_root: Git repository root path

    Raises:
        GitError: If tag push fails
    """
    try:
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "push", "-f", "origin", tag_name],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode().strip() if e.stderr else ""
        raise GitError(f"Failed to force-push tag '{tag_name}': {stderr}")


def push_tag(tag_name: str, git_root: Path) -> None:
    """Push a git tag to remote origin.

    Args:
        tag_name: Name of the tag to push
        git_root: Git repository root path

    Raises:
        GitError: If tag push fails
    """
    try:
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "push", "origin", tag_name],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode().strip() if e.stderr else ""
        raise GitError(f"Failed to push tag '{tag_name}': {stderr}")


def checkout_branch(branch_name: str, git_root: Path) -> None:
    """Checkout a git branch.

    Args:
        branch_name: Name of the branch to checkout
        git_root: Git repository root path

    Raises:
        GitError: If checkout fails
    """
    try:
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "checkout", branch_name],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode().strip() if e.stderr else ""
        raise GitError(f"Failed to checkout branch '{branch_name}': {stderr}")


def configure_git_identity(user_name: str, user_email: str, git_root: Path) -> None:
    """Configure git user identity for commits.

    Args:
        user_name: Git user name
        user_email: Git user email
        git_root: Git repository root path

    Raises:
        GitError: If git configuration fails
    """
    try:
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "config", "user.name", user_name],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "config", "user.email", user_email],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode().strip() if e.stderr else ""
        raise GitError(f"Failed to configure git identity: {stderr}")


def detect_git_host(git_root: Path) -> str | None:
    """Detect git hosting provider from remote URL.

    Args:
        git_root: Git repository root path

    Returns:
        Git host identifier ('github', 'azure', 'gitlab', 'bitbucket') or None if cannot detect
    """
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
            text=True,
        )
        remote_url = result.stdout.strip().lower()

        # Check for GitHub (github.com or a <tenant>.ghe.com Enterprise Cloud tenant)
        if "github.com" in remote_url or re.search(r"\.ghe\.com[:/]", remote_url):
            return "github"

        # Check for Azure DevOps
        if "dev.azure.com" in remote_url or "visualstudio.com" in remote_url:
            return "azure"

        # Check for GitLab (gitlab.com or custom instances)
        if "gitlab" in remote_url:
            return "gitlab"

        # Check for Bitbucket Cloud
        if "bitbucket.org" in remote_url:
            return "bitbucket"

        return None

    except subprocess.CalledProcessError:
        return None
