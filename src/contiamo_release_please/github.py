"""GitHub API integration for pull request creation."""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import requests

from contiamo_release_please.git import redact_credentials


class GitHubError(Exception):
    """Raised when GitHub API operations fail."""


def get_github_token(config: dict[str, Any]) -> str:
    """Get GitHub token from environment or config.

    Args:
        config: Configuration dict

    Returns:
        GitHub token

    Raises:
        GitHubError: If no token is found
    """
    # Environment variable takes precedence
    token = os.getenv("GITHUB_TOKEN")
    if token:
        return token

    # Fall back to config
    github_config = config.get("github", {})
    token = github_config.get("token")
    if token:
        return token

    raise GitHubError(
        "GitHub token not found. Set GITHUB_TOKEN environment variable or "
        "add 'github.token' to config file. Token needs 'repo' scope for "
        "private repos, 'public_repo' for public repos."
    )


GITHUB_API_URL = "https://api.github.com"

# github.com, or a GitHub Enterprise Cloud tenant with data residency
# (<tenant>.ghe.com), as https or ssh remote.
_REMOTE_RE = re.compile(
    r"^(?:https://(?:[^@/]+@)?|ssh://git@|git@)"
    r"(?P<host>github\.com|[a-z0-9-]+\.ghe\.com)"
    r"[:/](?P<owner>[^/]+)/(?P<repo>.+?)(?:\.git)?/?$",
    re.IGNORECASE,
)


def _get_remote_url(git_root: Path) -> str:
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],  # noqa: S607 - git is found through PATH
        cwd=git_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def parse_remote_url(remote_url: str) -> tuple[str, str, str]:
    """Split a GitHub remote URL into (host, owner, repo).

    Accepts github.com and GitHub Enterprise Cloud tenants on ghe.com, e.g.
    https://github.com/owner/repo.git, git@github.com:owner/repo.git or
    https://acme.ghe.com/owner/repo.

    Raises:
        GitHubError: If the URL is not a GitHub remote
    """
    match = _REMOTE_RE.match(remote_url)
    if not match:
        raise GitHubError(
            f"Could not parse GitHub owner/repo from remote URL: {redact_credentials(remote_url)}"
        )
    return match.group("host").lower(), match.group("owner"), match.group("repo")


def api_base_url(host: str) -> str:
    """REST API base URL for a GitHub host.

    github.com uses api.github.com; a ghe.com tenant uses api.<tenant>.ghe.com.
    """
    if host.lower() == "github.com":
        return GITHUB_API_URL
    return f"https://api.{host.lower()}"


def get_repo_info(git_root: Path) -> tuple[str, str]:
    """Extract owner and repo name from git remote URL.

    Args:
        git_root: Git repository root path

    Returns:
        Tuple of (owner, repo_name)

    Raises:
        GitHubError: If remote URL cannot be parsed
    """
    try:
        _, owner, repo = parse_remote_url(_get_remote_url(git_root))
        return owner, repo
    except subprocess.CalledProcessError as e:
        raise GitHubError(f"Failed to get git remote URL: {e}")


def get_api_base_url(git_root: Path) -> str:
    """REST API base URL for the origin remote's GitHub host.

    Falls back to api.github.com when the remote cannot be read or parsed;
    get_repo_info reports that case.
    """
    try:
        host, _, _ = parse_remote_url(_get_remote_url(git_root))
    except (OSError, subprocess.CalledProcessError, GitHubError):
        return GITHUB_API_URL
    return api_base_url(host)


def find_existing_pr(
    owner: str,
    repo: str,
    head_branch: str,
    base_branch: str,
    token: str,
    api_base: str = GITHUB_API_URL,
) -> int | None:
    """Find existing PR by head and base branches.

    Args:
        owner: Repository owner
        repo: Repository name
        head_branch: Source branch
        base_branch: Target branch
        token: GitHub token

    Returns:
        PR number if found, None otherwise

    Raises:
        GitHubError: If API request fails
    """
    url = f"{api_base}/repos/{owner}/{repo}/pulls"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    params = {
        "state": "open",
        "head": f"{owner}:{head_branch}",
        "base": base_branch,
    }

    try:
        response = requests.get(url, headers=headers, params=params, timeout=30)
        response.raise_for_status()

        prs = response.json()
        if prs and len(prs) > 0:
            return prs[0]["number"]

        return None

    except requests.exceptions.RequestException as e:
        raise GitHubError(f"Failed to check for existing PR: {e}")


def create_pull_request(
    owner: str,
    repo: str,
    title: str,
    body: str,
    head_branch: str,
    base_branch: str,
    token: str,
    api_base: str = GITHUB_API_URL,
) -> dict[str, Any]:
    """Create a new pull request.

    Args:
        owner: Repository owner
        repo: Repository name
        title: PR title
        body: PR description
        head_branch: Source branch
        base_branch: Target branch
        token: GitHub token

    Returns:
        PR data from GitHub API

    Raises:
        GitHubError: If PR creation fails
    """
    url = f"{api_base}/repos/{owner}/{repo}/pulls"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
        "Content-Type": "application/json",
    }
    payload = {
        "title": title,
        "body": body,
        "head": head_branch,
        "base": base_branch,
    }

    try:
        response = requests.post(
            url,
            headers=headers,
            data=json.dumps(payload),
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    except requests.exceptions.RequestException as e:
        error_msg = f"Failed to create pull request: {e}"
        if hasattr(e, "response") and e.response is not None:
            try:
                error_data = e.response.json()
                if "message" in error_data:
                    error_msg += f" - {error_data['message']}"
            except Exception:  # noqa: S110 - the HTTP error is raised below
                pass
        raise GitHubError(error_msg)


def update_pull_request(
    owner: str,
    repo: str,
    pr_number: int,
    title: str,
    body: str,
    token: str,
    api_base: str = GITHUB_API_URL,
) -> dict[str, Any]:
    """Update an existing pull request.

    Args:
        owner: Repository owner
        repo: Repository name
        pr_number: PR number to update
        title: New PR title
        body: New PR description
        token: GitHub token

    Returns:
        Updated PR data from GitHub API

    Raises:
        GitHubError: If PR update fails
    """
    url = f"{api_base}/repos/{owner}/{repo}/pulls/{pr_number}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
        "Content-Type": "application/json",
    }
    payload = {
        "title": title,
        "body": body,
    }

    try:
        response = requests.patch(
            url,
            headers=headers,
            data=json.dumps(payload),
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    except requests.exceptions.RequestException as e:
        error_msg = f"Failed to update pull request: {e}"
        if hasattr(e, "response") and e.response is not None:
            try:
                error_data = e.response.json()
                if "message" in error_data:
                    error_msg += f" - {error_data['message']}"
            except Exception:  # noqa: S110 - the HTTP error is raised below
                pass
        raise GitHubError(error_msg)


def create_github_release(
    owner: str,
    repo: str,
    tag_name: str,
    release_name: str,
    body: str,
    token: str,
    dry_run: bool = False,
    verbose: bool = False,
    api_base: str = GITHUB_API_URL,
) -> dict[str, Any] | None:
    """Create a GitHub release.

    Args:
        owner: Repository owner
        repo: Repository name
        tag_name: Git tag name for the release
        release_name: Name of the release
        body: Release description (markdown)
        token: GitHub token
        dry_run: If True, only show what would be done
        verbose: If True, show detailed output

    Returns:
        Release data from GitHub API, or None if dry_run

    Raises:
        GitHubError: If release creation fails
    """
    if dry_run:
        return None

    url = f"{api_base}/repos/{owner}/{repo}/releases"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
        "Content-Type": "application/json",
    }
    payload = {
        "tag_name": tag_name,
        "name": release_name,
        "body": body,
        "draft": False,
        "prerelease": False,
    }

    try:
        if verbose:
            print(f"Creating GitHub release for tag {tag_name}")

        response = requests.post(
            url,
            headers=headers,
            data=json.dumps(payload),
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    except requests.exceptions.RequestException as e:
        error_msg = f"Failed to create GitHub release: {e}"
        if hasattr(e, "response") and e.response is not None:
            try:
                error_data = e.response.json()
                if "message" in error_data:
                    error_msg += f" - {error_data['message']}"
            except Exception:  # noqa: S110 - the HTTP error is raised below
                pass
        raise GitHubError(error_msg)


def get_pr_for_commit(
    owner: str,
    repo: str,
    sha: str,
    token: str,
    api_base: str = GITHUB_API_URL,
) -> tuple[int, str] | None:
    """Return (pr_number, pr_url) for the first PR associated with a commit SHA, or None.

    Failures are silently suppressed so a missing or inaccessible PR never blocks a release.
    """
    url = f"{api_base}/repos/{owner}/{repo}/commits/{sha}/pulls"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }

    try:
        response = requests.get(url, headers=headers, timeout=30)
        if response.status_code != 200:
            return None
        prs = response.json()
        if prs:
            pr = prs[0]
            return pr["number"], pr["html_url"]
        return None
    except requests.exceptions.RequestException:
        return None


def create_or_update_pr(
    owner: str,
    repo: str,
    title: str,
    body: str,
    head_branch: str,
    base_branch: str,
    token: str,
    dry_run: bool = False,
    verbose: bool = False,
    api_base: str = GITHUB_API_URL,
) -> dict[str, Any] | None:
    """Create a new PR or update existing one.

    Args:
        owner: Repository owner
        repo: Repository name
        title: PR title
        body: PR description
        head_branch: Source branch
        base_branch: Target branch
        token: GitHub token
        dry_run: If True, only show what would be done
        verbose: If True, show detailed output

    Returns:
        PR data from GitHub API, or None if dry_run

    Raises:
        GitHubError: If PR creation/update fails
    """
    if dry_run:
        return None

    # Check if PR already exists
    existing_pr = find_existing_pr(
        owner, repo, head_branch, base_branch, token, api_base
    )

    if existing_pr:
        if verbose:
            print(f"Updating existing PR #{existing_pr}")
        return update_pull_request(
            owner, repo, existing_pr, title, body, token, api_base
        )
    else:
        if verbose:
            print(f"Creating new PR from {head_branch} to {base_branch}")
        return create_pull_request(
            owner, repo, title, body, head_branch, base_branch, token, api_base
        )
