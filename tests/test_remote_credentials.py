"""Access tokens in the origin URL must not reach parsed values or error messages."""

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from contiamo_release_please.azure import AzureDevOpsError, get_azure_repo_info
from contiamo_release_please.bitbucket import BitbucketError, get_bitbucket_repo_info
from contiamo_release_please.git import redact_credentials
from contiamo_release_please.github import GitHubError, get_repo_info
from contiamo_release_please.gitlab import GitLabError, get_gitlab_repo_info


def repo_with_origin(path: Path, url: str) -> Path:
    subprocess.run(["git", "init", "-q", str(path)], check=True)  # noqa: S603, S607 - fixed arguments
    subprocess.run(  # noqa: S603 - fixed arguments
        ["git", "remote", "add", "origin", url],  # noqa: S607 - git is found through PATH
        cwd=path,
        check=True,
    )
    return path


def test_gitlab_host_excludes_credentials(tmp_path: Path):
    repo = repo_with_origin(
        tmp_path, "https://oauth2:fake-token@gitlab.example.com/group/sub/project.git"
    )

    assert get_gitlab_repo_info(repo) == ("gitlab.example.com", "group/sub/project")


def test_azure_visualstudio_org_excludes_credentials(tmp_path: Path):
    repo = repo_with_origin(
        tmp_path, "https://build:fake-token@myorg.visualstudio.com/proj/_git/repo"
    )

    assert get_azure_repo_info(repo) == ("myorg", "proj", "repo")


def test_redaction_keeps_host_when_path_contains_at():
    url = "https://gitlab.example.com/group/pkg@v2/repo.git"

    assert redact_credentials(url) == url


@pytest.mark.parametrize(
    ("get_info", "error"),
    [
        (get_repo_info, GitHubError),
        (get_azure_repo_info, AzureDevOpsError),
        (get_gitlab_repo_info, GitLabError),
        (get_bitbucket_repo_info, BitbucketError),
    ],
)
def test_unparseable_remote_error_hides_credentials(
    tmp_path: Path,
    get_info: Callable[[Path], tuple[str, ...]],
    error: type[Exception],
):
    repo = repo_with_origin(tmp_path, "https://user:fake-token@example.com/a/b.git")

    with pytest.raises(error, match=r"https://\*\*\*@example\.com/a/b\.git") as exc:
        get_info(repo)

    assert "fake-token" not in str(exc.value)
