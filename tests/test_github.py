"""Tests for GitHub API integration."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from contiamo_release_please.github import (
    GitHubError,
    api_base_url,
    create_github_release,
    create_or_update_pr,
    get_api_base_url,
    get_pr_for_commit,
    parse_remote_url,
)


def test_get_pr_for_commit_found():
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = [
        {"number": 42, "html_url": "https://github.com/owner/repo/pull/42"}
    ]

    with patch("requests.get", return_value=mock_response):
        result = get_pr_for_commit("owner", "repo", "abc123", "test-token")

    assert result == (42, "https://github.com/owner/repo/pull/42")


def test_get_pr_for_commit_uses_first_pr():
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = [
        {"number": 10, "html_url": "https://github.com/owner/repo/pull/10"},
        {"number": 11, "html_url": "https://github.com/owner/repo/pull/11"},
    ]

    with patch("requests.get", return_value=mock_response):
        result = get_pr_for_commit("owner", "repo", "abc123", "test-token")

    assert result == (10, "https://github.com/owner/repo/pull/10")


def test_get_pr_for_commit_not_found():
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = []

    with patch("requests.get", return_value=mock_response):
        result = get_pr_for_commit("owner", "repo", "abc123", "test-token")

    assert result is None


def test_get_pr_for_commit_non_200():
    mock_response = MagicMock()
    mock_response.status_code = 404

    with patch("requests.get", return_value=mock_response):
        result = get_pr_for_commit("owner", "repo", "abc123", "test-token")

    assert result is None


def test_get_pr_for_commit_network_error():
    with patch("requests.get", side_effect=requests.exceptions.ConnectionError()):
        result = get_pr_for_commit("owner", "repo", "abc123", "test-token")

    assert result is None


def test_get_pr_for_commit_sends_correct_headers():
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = []

    with patch("requests.get", return_value=mock_response) as mock_get:
        get_pr_for_commit("owner", "repo", "abc123", "my-token")

    _, kwargs = mock_get.call_args
    assert kwargs["headers"]["Authorization"] == "token my-token"
    assert kwargs["headers"]["Accept"] == "application/vnd.github+json"
    assert "api.github.com" in mock_get.call_args[0][0]


class TestParseRemoteUrl:
    def test_github_https(self):
        assert parse_remote_url("https://github.com/contiamo/x.git") == (
            "github.com",
            "contiamo",
            "x",
        )

    def test_github_ssh(self):
        assert parse_remote_url("git@github.com:contiamo/x.git") == (
            "github.com",
            "contiamo",
            "x",
        )

    def test_ghe_https_without_suffix(self):
        assert parse_remote_url("https://uka.ghe.com/UKA-DE/uka-routerra") == (
            "uka.ghe.com",
            "UKA-DE",
            "uka-routerra",
        )

    def test_ghe_ssh(self):
        assert parse_remote_url("git@uka.ghe.com:UKA-DE/uka-routerra.git") == (
            "uka.ghe.com",
            "UKA-DE",
            "uka-routerra",
        )

    def test_https_with_credentials(self):
        assert parse_remote_url(
            "https://x-access-token:abc@uka.ghe.com/UKA-DE/uka-routerra.git"
        ) == ("uka.ghe.com", "UKA-DE", "uka-routerra")

    def test_other_host_rejected(self):
        with pytest.raises(GitHubError):
            parse_remote_url("https://gitlab.com/a/b.git")

    def test_lookalike_host_rejected(self):
        with pytest.raises(GitHubError):
            parse_remote_url("https://notghe.com/a/b.git")


class TestApiBaseUrl:
    def test_github_com(self):
        assert api_base_url("github.com") == "https://api.github.com"

    def test_ghe_tenant(self):
        assert api_base_url("uka.ghe.com") == "https://api.uka.ghe.com"

    def test_from_ghe_remote(self):
        mock_run = MagicMock()
        mock_run.stdout = "https://uka.ghe.com/UKA-DE/uka-routerra\n"
        with patch("subprocess.run", return_value=mock_run):
            assert get_api_base_url(Path("/repo")) == "https://api.uka.ghe.com"

    def test_unreadable_remote_falls_back_to_github_com(self):
        with patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(2, "git"),
        ):
            assert get_api_base_url(Path("/repo")) == "https://api.github.com"


def test_ghe_requests_go_to_tenant_api():
    mock_response = MagicMock()
    mock_response.status_code = 201
    mock_response.json.return_value = {"html_url": "u", "number": 1}
    get_response = MagicMock()
    get_response.json.return_value = []

    with (
        patch("requests.get", return_value=get_response) as mock_get,
        patch("requests.post", return_value=mock_response) as mock_post,
    ):
        create_or_update_pr(
            "UKA-DE",
            "uka-routerra",
            "title",
            "body",
            "release-please--main",
            "main",
            "tok",
            api_base="https://api.uka.ghe.com",
        )
        create_github_release(
            "UKA-DE",
            "uka-routerra",
            "v1.20.0",
            "v1.20.0",
            "notes",
            "tok",
            api_base="https://api.uka.ghe.com",
        )

    assert mock_get.call_args[0][0] == (
        "https://api.uka.ghe.com/repos/UKA-DE/uka-routerra/pulls"
    )
    urls = [c[0][0] for c in mock_post.call_args_list]
    assert urls == [
        "https://api.uka.ghe.com/repos/UKA-DE/uka-routerra/pulls",
        "https://api.uka.ghe.com/repos/UKA-DE/uka-routerra/releases",
    ]
