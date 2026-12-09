"""Release branch creation and management for contiamo-release-please."""

import re
import subprocess
from pathlib import Path
from typing import Any

import click

from contiamo_release_please.analyser import (
    AZURE_MERGED_PR_RE,
    BITBUCKET_PR_SUFFIX_RE,
    ParsedCommit,
    analyse_commits,
    get_commit_type_summary,
    is_release_commit,
    parse_commit_message,
)
from contiamo_release_please.bumper import bump_files
from contiamo_release_please.changelog import (
    extract_changelog_for_version,
    format_changelog_entry,
    prepend_to_changelog,
)
from contiamo_release_please.config import load_config
from contiamo_release_please.git import (
    checkout_branch,
    configure_git_identity,
    create_lightweight_tag,
    create_tag,
    detect_git_host,
    force_push_tag,
    get_commits_with_sha_since_tag,
    get_current_branch,
    get_git_root,
    get_latest_commit_message,
    get_latest_tag,
    push_tag,
    tag_exists,
)
from contiamo_release_please.version import get_next_version, parse_version


class ReleaseError(Exception):
    """Raised when release operations fail."""

    pass


def branch_exists(branch_name: str, git_root: Path) -> bool:
    """Check if a branch exists locally or remotely.

    Args:
        branch_name: Name of the branch to check
        git_root: Git repository root path

    Returns:
        True if branch exists (local or remote), False otherwise
    """
    try:
        # Check if branch exists locally or remotely
        result = subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "show-ref", "--verify", f"refs/heads/{branch_name}"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return True

        # Check remote
        result = subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "show-ref", "--verify", f"refs/remotes/origin/{branch_name}"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            capture_output=True,
            check=False,
        )
        return result.returncode == 0

    except subprocess.SubprocessError:
        return False


def create_or_reset_release_branch(
    branch_name: str,
    source_branch: str,
    git_root: Path,
    dry_run: bool = False,
) -> None:
    """Force create or reset release branch from source branch.

    This uses git checkout -B to create a new branch or reset an existing one
    to match the source branch exactly, avoiding any merge conflicts.

    Args:
        branch_name: Name of the release branch
        source_branch: Name of the source branch to branch from
        git_root: Git repository root path
        dry_run: If True, don't actually create/reset the branch

    Raises:
        ReleaseError: If git operations fail
    """
    if dry_run:
        return

    try:
        # Fetch latest from remote
        subprocess.run(
            ["git", "fetch", "origin"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )

        # Force create/reset branch from source
        # This creates a new branch or resets existing one to match source
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "checkout", "-B", branch_name, f"origin/{source_branch}"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )

    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode() if e.stderr else ""
        raise ReleaseError(
            f"Failed to create/reset release branch '{branch_name}' from '{source_branch}': {stderr}"
        )


def write_version_file(git_root: Path, version: str) -> None:
    """Write version to version.txt file in repository root.

    Args:
        git_root: Git repository root path
        version: Version string (with prefix if configured, e.g., 'v0.1.0' or '0.1.0')

    Raises:
        ReleaseError: If writing fails
    """
    version_file = git_root / "version.txt"
    try:
        version_file.write_text(f"{version}\n")
    except Exception as e:
        raise ReleaseError(f"Failed to write version.txt: {e}")


def stage_and_commit_release_changes(
    version: str,
    source_branch: str,
    git_root: Path,
    dry_run: bool = False,
) -> None:
    """Stage all changes and commit with release message.

    Args:
        version: Version number (without prefix)
        source_branch: Source branch name for commit message scope
        git_root: Git repository root path
        dry_run: If True, don't actually commit

    Raises:
        ReleaseError: If git operations fail
    """
    if dry_run:
        return

    try:
        # Stage all changes
        subprocess.run(
            ["git", "add", "-A"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )

        # Check if there are changes to commit
        result = subprocess.run(
            ["git", "diff", "--cached", "--quiet"],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=False,
            capture_output=True,
        )

        # If no changes, nothing to commit
        if result.returncode == 0:
            return

        # Commit with conventional commit message
        commit_message = f"chore({source_branch}): update files for release {version}"
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "commit", "-m", commit_message],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )

    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode() if e.stderr else ""
        raise ReleaseError(f"Failed to commit release changes: {stderr}")


def push_release_branch(
    branch_name: str,
    git_root: Path,
    dry_run: bool = False,
) -> None:
    """Force push release branch to remote.

    Args:
        branch_name: Name of the release branch
        git_root: Git repository root path
        dry_run: If True, don't actually push

    Raises:
        ReleaseError: If git push fails
    """
    if dry_run:
        return

    try:
        subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "push", "-f", "origin", branch_name],  # noqa: S607 - git is found through PATH
            cwd=git_root,
            check=True,
            capture_output=True,
        )

    except subprocess.CalledProcessError as e:
        stderr = e.stderr.decode() if e.stderr else ""
        raise ReleaseError(f"Failed to push release branch '{branch_name}': {stderr}")


def _enrich_commits_with_pr_info(
    commits_with_sha: list[tuple[str, str]],
    git_host: str,
    host_context: dict,
    token: str,
) -> list[ParsedCommit]:
    """Parse commits and enrich each with a PR/MR number and link.

    Failures in individual PR lookups are silently ignored so the release
    workflow is not blocked by transient API errors.
    """
    if git_host.lower() == "azure":
        from contiamo_release_please.azure import get_azure_pr_url

        org = host_context.get("org", "")
        project = host_context.get("project", "")
        repo = host_context.get("repo", "")

        result: list[ParsedCommit] = []
        for _sha, message in commits_with_sha:
            parsed = parse_commit_message(message)
            m = AZURE_MERGED_PR_RE.match(message.strip())
            if m:
                pr_id = int(m.group(1))
                parsed["pr_number"] = pr_id
                parsed["pr_url"] = get_azure_pr_url(org, project, repo, pr_id)
            result.append(parsed)
        return result

    if git_host.lower() == "bitbucket":
        # Bitbucket merge subjects have already been normalised to
        # "<PR title> (pull request #N)" (see git.normalise_commit_subject and
        # bitbucket.resolve_merge_commit_titles), so the PR id is in the
        # message itself and no API call is needed here.
        from contiamo_release_please.bitbucket import (
            extract_pr_id,
            get_bitbucket_pr_url,
        )

        workspace = host_context.get("workspace", "")
        repo_slug = host_context.get("repo_slug", "")

        bb_result: list[ParsedCommit] = []
        for _sha, message in commits_with_sha:
            parsed = parse_commit_message(message)
            pr_id = extract_pr_id(message)
            if pr_id is not None:
                parsed["description"] = BITBUCKET_PR_SUFFIX_RE.sub(
                    "", parsed["description"]
                )
                parsed["pr_number"] = pr_id
                parsed["pr_url"] = get_bitbucket_pr_url(workspace, repo_slug, pr_id)
            bb_result.append(parsed)
        return bb_result

    if git_host.lower() == "github":
        from contiamo_release_please.github import (
            GITHUB_API_URL,
            get_pr_for_commit,
        )

        owner = host_context.get("owner", "")
        repo = host_context.get("repo", "")
        api_base = host_context.get("api_base", GITHUB_API_URL)

        def lookup(sha: str) -> tuple[int, str] | None:
            return get_pr_for_commit(owner, repo, sha, token, api_base)

    elif git_host.lower() == "gitlab":
        from contiamo_release_please.gitlab import get_mr_for_commit

        host = host_context.get("host", "")
        project_path = host_context.get("project_path", "")

        def lookup(sha: str) -> tuple[int, str] | None:  # type: ignore[no-redef]
            return get_mr_for_commit(host, project_path, sha, token)
    else:
        return [parse_commit_message(msg) for _, msg in commits_with_sha]

    _trailing_pr_re = re.compile(r"\s*\(#\d+\)\s*$")

    result = []
    for sha, message in commits_with_sha:
        parsed = parse_commit_message(message)
        parsed["description"] = _trailing_pr_re.sub("", parsed["description"])
        try:
            pr_info = lookup(sha)
            if pr_info:
                parsed["pr_number"], parsed["pr_url"] = pr_info
        except Exception:  # noqa: S110 - the PR link is optional
            pass
        result.append(parsed)
    return result


def create_release_branch_workflow(
    config_path: str | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    git_host: str | None = None,
) -> dict[str, Any]:
    """Orchestrate the full release branch creation/update workflow.

    This function:
    1. Determines the next version
    2. Creates/resets the release branch from source
    3. Generates changelog and bumps version files
    4. Commits and pushes changes
    5. Creates/updates pull request (if git_host specified)

    Args:
        config_path: Path to config file (optional)
        dry_run: If True, show what would be done without doing it
        verbose: If True, show detailed output
        git_host: Git hosting provider for PR creation (e.g., 'github')

    Returns:
        Dictionary with workflow results

    Raises:
        ReleaseError: If workflow fails
    """
    # Load configuration
    git_root = get_git_root()
    if config_path:
        config_file = Path(config_path)
    else:
        config_file = git_root / "contiamo-release-please.yaml"

    config = load_config(config_file)

    # Configure git identity for commits
    git_user_name = config.get_git_user_name()
    git_user_email = config.get_git_user_email()
    configure_git_identity(git_user_name, git_user_email, git_root)

    # Get configuration values
    source_branch = config.get_source_branch()
    release_branch = config.get_release_branch_name()
    version_prefix = config.get_version_prefix()
    changelog_path = config.get_changelog_path()
    extra_files = config.get_extra_files()

    # Determine next version
    latest_tag = get_latest_tag(git_root, version_prefix=version_prefix)
    if latest_tag:
        # parse_version returns Version object, convert to string
        current_version_obj = parse_version(latest_tag)
        current_version_str = str(current_version_obj)
    else:
        current_version_str = None

    # Get all commits since last tag (with SHAs for PR/MR link enrichment)
    all_commits_with_sha = get_commits_with_sha_since_tag(latest_tag, git_root)
    if not all_commits_with_sha:
        raise ReleaseError("No commits since last release")

    # Determine git host (auto-detect if not explicitly provided)
    determined_git_host = git_host
    if not determined_git_host:
        from contiamo_release_please.git import detect_git_host

        determined_git_host = detect_git_host(git_root)

    # Validate git host was determined
    if determined_git_host is None:
        raise ReleaseError(
            "Could not detect git hosting provider from remote URL. "
            "Supported providers: github.com, <tenant>.ghe.com, dev.azure.com, gitlab.com (or custom GitLab instances), bitbucket.org. "
            "Use --git-host to specify provider explicitly: --git-host github|azure|gitlab|bitbucket"
        )

    # Validate credentials and resolve host context (even in dry-run)
    host_token: str = ""
    host_context: dict = {}

    if determined_git_host.lower() == "github":
        from contiamo_release_please.github import (
            GitHubError,
            get_api_base_url,
            get_github_token,
            get_repo_info,
        )

        try:
            host_token = get_github_token(config._config)
            owner, repo_name = get_repo_info(git_root)
            host_context = {
                "owner": owner,
                "repo": repo_name,
                "api_base": get_api_base_url(git_root),
            }
        except GitHubError as e:
            raise ReleaseError(f"GitHub detected but authentication failed: {e}")

    elif determined_git_host.lower() == "azure":
        from contiamo_release_please.azure import (
            AzureDevOpsError,
            get_azure_repo_info,
            get_azure_token,
        )

        try:
            host_token = get_azure_token(config._config)
            az_org, az_project, az_repo = get_azure_repo_info(git_root)
            host_context = {"org": az_org, "project": az_project, "repo": az_repo}
        except AzureDevOpsError as e:
            raise ReleaseError(f"Azure DevOps detected but authentication failed: {e}")

    elif determined_git_host.lower() == "gitlab":
        from contiamo_release_please.gitlab import (
            GitLabError,
            get_gitlab_repo_info,
            get_gitlab_token,
        )

        try:
            host_token = get_gitlab_token(config._config)
            gl_host, project_path = get_gitlab_repo_info(git_root)
            host_context = {"host": gl_host, "project_path": project_path}
        except GitLabError as e:
            raise ReleaseError(f"GitLab detected but authentication failed: {e}")

    elif determined_git_host.lower() == "bitbucket":
        from contiamo_release_please.bitbucket import (
            BitbucketError,
            get_bitbucket_repo_info,
            get_bitbucket_token,
            resolve_merge_commit_titles,
        )

        try:
            host_token = get_bitbucket_token(config._config)
            workspace, repo_slug = get_bitbucket_repo_info(git_root)
            host_context = {"workspace": workspace, "repo_slug": repo_slug}
        except BitbucketError as e:
            raise ReleaseError(f"Bitbucket detected but authentication failed: {e}")

        # Bitbucket merge commits carry the PR title in the body, not the
        # subject. git.py already promoted the body line; now replace it with
        # the authoritative title from the API before analysing anything.
        all_commits_with_sha = resolve_merge_commit_titles(
            all_commits_with_sha, workspace, repo_slug, host_token
        )

    # Filter out release infrastructure commits
    commits_with_sha = [
        (sha, msg)
        for sha, msg in all_commits_with_sha
        if not is_release_commit(msg, release_branch)
    ]

    # Check if only release commits exist (user forgot to run tag-release)
    if not commits_with_sha and all_commits_with_sha:
        raise ReleaseError(
            "Only release infrastructure commits found since last tag. "
            "Please run 'contiamo-release-please tag-release' to tag the merged release."
        )

    if not commits_with_sha:
        raise ReleaseError("No commits since last release")

    # Extract just messages for analysis (SHA not needed here)
    commit_messages = [msg for _, msg in commits_with_sha]

    # Analyse commits (returns release type string)
    release_type = analyse_commits(commit_messages, config)
    if not release_type:
        raise ReleaseError("No releasable commits found")

    # Get commit summary
    commit_summary = get_commit_type_summary(commit_messages, config)

    # Calculate next version (handles first release correctly)
    next_version = get_next_version(
        current_version_str,
        release_type,
        bump_minor_pre_major=config.get_bump_minor_pre_major(),
    )
    next_version_prefixed = f"{version_prefix}{next_version}"

    # Parse commits and enrich with PR/MR links from the git host
    parsed_commits = _enrich_commits_with_pr_info(
        commits_with_sha, determined_git_host, host_context, host_token
    )

    # Generate changelog entry (needed for both dry-run and actual run)
    grouped_commits = {}
    for section_config in config.get_changelog_sections():
        commit_type_key = section_config["type"]
        section_name = section_config["section"]

        matching = [c for c in parsed_commits if c["type"] == commit_type_key]
        if matching:
            if section_name not in grouped_commits:
                grouped_commits[section_name] = []
            grouped_commits[section_name].extend(matching)

    changelog_entry = format_changelog_entry(next_version, grouped_commits, config)

    # Show what will be done
    if verbose or dry_run:
        click.echo(f"Source branch: {source_branch}")
        click.echo(f"Release branch: {release_branch}")
        click.echo(f"Current version: {current_version_str or 'none'}")
        click.echo(f"Next version: {next_version_prefixed}")
        click.echo(f"Release type: {release_type}")
        click.echo(f"\nCommits to include: {len(commit_messages)}")

        if verbose:
            for commit_type, count in commit_summary.items():
                click.echo(f"  {commit_type}: {count}")

    if dry_run:
        click.echo(
            f"\nWould force-reset branch '{release_branch}' from '{source_branch}'"
        )
        click.echo(f"Would update {len(extra_files)} extra files")
        click.echo(f"Would update {changelog_path}")
        click.echo("Would update version.txt")
        click.echo(
            f"Would commit: chore({source_branch}): update files for release {next_version}"
        )
        click.echo(f"Would force-push to origin/{release_branch}")

        # Always show PR creation (git host is now validated above)
        pr_title = f"chore({source_branch}): release {next_version}"
        click.echo(f"\nWould create/update {determined_git_host.upper()} PR:")
        click.echo(f"  Title: {pr_title}")
        click.echo(f"  Head: {release_branch}")
        click.echo(f"  Base: {source_branch}")
        click.echo(f"  Body:\n{changelog_entry}")

        return {
            "dry_run": True,
            "version": next_version,
            "version_prefixed": next_version_prefixed,
        }

    # Create or reset release branch
    if verbose:
        click.echo(f"\nCreating/resetting release branch '{release_branch}'...")

    create_or_reset_release_branch(release_branch, source_branch, git_root, dry_run)

    # Changelog entry already generated above (needed for dry-run)
    if verbose:
        click.echo("Updating changelog file...")

    # Update changelog file
    changelog_file = git_root / changelog_path
    prepend_to_changelog(changelog_file, changelog_entry)

    if verbose:
        click.echo(f"Updated {changelog_path}")

    # Write version.txt
    write_version_file(git_root, next_version_prefixed)

    if verbose:
        click.echo("Updated version.txt")

    # Bump version in extra files
    if extra_files:
        if verbose:
            click.echo(f"Bumping version in {len(extra_files)} files...")

        bump_results = bump_files(extra_files, next_version, git_root, dry_run=False)

        for warning in bump_results["warnings"]:
            click.echo(f"  WARN: {warning}", err=True)

        if bump_results["errors"]:
            raise ReleaseError(f"File bumping errors: {bump_results['errors']}")

        if verbose:
            for updated in bump_results["updated"]:
                click.echo(f"  ✓ {updated}")

    # Commit changes
    if verbose:
        click.echo("\nCommitting changes...")

    stage_and_commit_release_changes(next_version, source_branch, git_root, dry_run)

    # Push to remote
    if verbose:
        click.echo(f"Pushing to origin/{release_branch}...")

    push_release_branch(release_branch, git_root, dry_run)

    # Create or update pull request (git host is always determined at this point)
    pr_url = None
    if determined_git_host.lower() == "github":
        from contiamo_release_please.github import GitHubError, create_or_update_pr

        try:
            if verbose:
                click.echo("\nCreating/updating GitHub pull request...")

            pr_data = create_or_update_pr(
                owner=host_context["owner"],
                repo=host_context["repo"],
                title=f"chore({source_branch}): release {next_version}",
                body=changelog_entry,
                head_branch=release_branch,
                base_branch=source_branch,
                token=host_token,
                dry_run=dry_run,
                verbose=verbose,
                api_base=host_context["api_base"],
            )

            if pr_data:
                pr_url = pr_data.get("html_url")
                pr_number = pr_data.get("number")
                click.echo(f"\n✓ Pull request created/updated: #{pr_number}")
                click.echo(f"  {pr_url}")

        except GitHubError as e:
            raise ReleaseError(f"GitHub PR creation failed: {e}")

    elif determined_git_host.lower() == "azure":
        from contiamo_release_please.azure import AzureDevOpsError, create_or_update_pr

        try:
            if verbose:
                click.echo("\nCreating/updating Azure DevOps pull request...")

            pr_data = create_or_update_pr(
                org=host_context["org"],
                project=host_context["project"],
                repo=host_context["repo"],
                title=f"chore({source_branch}): release {next_version}",
                body=changelog_entry,
                head_branch=release_branch,
                base_branch=source_branch,
                token=host_token,
                dry_run=dry_run,
                verbose=verbose,
            )

            if pr_data:
                pr_url = pr_data.get("url")
                pr_id = pr_data.get("pullRequestId")
                click.echo(f"\n✓ Pull request created/updated: #{pr_id}")
                click.echo(f"  {pr_url}")

        except AzureDevOpsError as e:
            raise ReleaseError(f"Azure DevOps PR creation failed: {e}")

    elif determined_git_host.lower() == "gitlab":
        from contiamo_release_please.gitlab import GitLabError, create_or_update_pr

        try:
            if verbose:
                click.echo("\nCreating/updating GitLab merge request...")

            mr_data = create_or_update_pr(
                host=host_context["host"],
                project_path=host_context["project_path"],
                title=f"chore({source_branch}): release {next_version}",
                body=changelog_entry,
                head_branch=release_branch,
                base_branch=source_branch,
                token=host_token,
                dry_run=dry_run,
                verbose=verbose,
            )

            if mr_data:
                pr_url = mr_data.get("web_url")
                mr_iid = mr_data.get("iid")
                click.echo(f"\n✓ Merge request created/updated: !{mr_iid}")
                click.echo(f"  {pr_url}")

        except GitLabError as e:
            raise ReleaseError(f"GitLab MR creation failed: {e}")

    elif determined_git_host.lower() == "bitbucket":
        from contiamo_release_please.bitbucket import (
            BitbucketError,
            create_or_update_pr,
        )

        try:
            if verbose:
                click.echo("\nCreating/updating Bitbucket pull request...")

            pr_data = create_or_update_pr(
                workspace=host_context["workspace"],
                repo_slug=host_context["repo_slug"],
                title=f"chore({source_branch}): release {next_version}",
                body=changelog_entry,
                head_branch=release_branch,
                base_branch=source_branch,
                token=host_token,
                dry_run=dry_run,
                verbose=verbose,
            )

            if pr_data:
                pr_url = pr_data.get("links", {}).get("html", {}).get("href")
                pr_id = pr_data.get("id")
                click.echo(f"\n✓ Pull request created/updated: #{pr_id}")
                click.echo(f"  {pr_url}")

        except BitbucketError as e:
            raise ReleaseError(f"Bitbucket PR creation failed: {e}")

    # Switch back to source branch
    if verbose:
        click.echo(f"\nSwitching back to '{source_branch}'...")

    checkout_branch(source_branch, git_root)

    # Success message
    click.echo(f"\n✓ Release branch created/updated: {release_branch}")
    click.echo(f"✓ Version: {next_version_prefixed}")
    click.echo(f"✓ Switched back to: {source_branch}")

    # PR is always created at this point, no need for manual steps message

    return {
        "success": True,
        "version": next_version,
        "version_prefixed": next_version_prefixed,
        "release_branch": release_branch,
        "source_branch": source_branch,
        "pr_url": pr_url,
    }


def tag_release_workflow(
    config_path: str | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    git_host: str | None = None,
) -> dict[str, Any]:
    """Create and push git tag for a merged release.

    This function should be run after merging a release PR to the source branch.
    It reads the version from version.txt and creates an annotated git tag.

    Args:
        config_path: Path to config file (optional)
        dry_run: If True, show what would be done without doing it
        verbose: If True, show detailed output
        git_host: Git hosting provider (optional, auto-detected if not specified)

    Returns:
        Dictionary with workflow results

    Raises:
        ReleaseError: If workflow fails
    """
    # Load configuration
    git_root = get_git_root()
    if config_path:
        config_file = Path(config_path)
    else:
        config_file = git_root / "contiamo-release-please.yaml"

    config = load_config(config_file)

    # Configure git identity for commits
    git_user_name = config.get_git_user_name()
    git_user_email = config.get_git_user_email()
    configure_git_identity(git_user_name, git_user_email, git_root)

    # Get configuration values
    release_branch = config.get_release_branch_name()

    # Validation 1: Check we're NOT on the release branch
    current_branch = get_current_branch(git_root)
    if current_branch == release_branch:
        raise ReleaseError(
            f"Cannot create tag from release branch '{release_branch}'. "
            f"Please merge the release PR first and run from the source branch."
        )

    # Validation 2: Check that latest commit is a release PR merge
    latest_commit = get_latest_commit_message(git_root)
    if not is_release_commit(latest_commit, release_branch):
        source_branch = config.get_source_branch()
        raise ReleaseError(
            f"Cannot create release tag: Latest commit is not a release PR merge.\n\n"
            f"Latest commit message:\n  {latest_commit}\n\n"
            f"Expected patterns:\n"
            f"  • Squash merge: chore({source_branch}): update files for release X.Y.Z\n"
            f"  • PR title: chore({source_branch}): release X.Y.Z\n"
            f"  • Merge commit: Merge branch '{release_branch}' into {source_branch}\n"
            f"  • Azure DevOps: Merged PR N: chore({source_branch}): release X.Y.Z\n"
            f"  • Bitbucket: Merged in {release_branch} (pull request #N)\n\n"
            f"The tag-release command should only be run after merging a release PR.\n\n"
            f"To create a release:\n"
            f"  1. Run: contiamo-release-please release\n"
            f"  2. Review and merge the release PR\n"
            f"  3. Run: contiamo-release-please tag-release\n\n"
            f"If you need to create a tag manually, use 'git tag' directly."
        )

    # Validation 3: Read version from version.txt
    version_file = git_root / "version.txt"
    if not version_file.exists():
        raise ReleaseError(
            "version.txt not found. Please run 'contiamo-release-please release' first "
            "and merge the release PR before creating a tag."
        )

    try:
        version = version_file.read_text().strip()
    except Exception as e:
        raise ReleaseError(f"Failed to read version.txt: {e}")

    if not version:
        raise ReleaseError("version.txt is empty")

    # Validation 4: Check if tag already exists
    if tag_exists(version, git_root):
        raise ReleaseError(
            f"Tag '{version}' already exists. "
            f"If you need to recreate the tag, delete it first with: git tag -d {version} && git push origin :refs/tags/{version}"
        )

    # Show what will be done
    if verbose or dry_run:
        click.echo(f"Current branch: {current_branch}")
        click.echo(f"Version from version.txt: {version}")
        click.echo(f"Tag to create: {version}")

    if dry_run:
        click.echo(f"\nWould create annotated tag '{version}'")
        click.echo("Would push tag to origin")
        return {
            "dry_run": True,
            "version": version,
            "current_branch": current_branch,
        }

    # Create annotated tag
    if verbose:
        click.echo(f"\nCreating tag '{version}'...")

    tag_message = f"Release {version}"
    create_tag(version, tag_message, git_root)

    if verbose:
        click.echo("✓ Tag created")

    # Push tag to remote
    if verbose:
        click.echo("Pushing tag to origin...")

    push_tag(version, git_root)

    if verbose:
        click.echo("✓ Tag pushed")

    # Determine git host (auto-detect if not explicitly provided)
    determined_git_host = git_host
    if not determined_git_host:
        determined_git_host = detect_git_host(git_root)
    release_url = None

    if determined_git_host == "github":
        try:
            from contiamo_release_please.github import (
                create_github_release,
                get_api_base_url,
                get_github_token,
                get_repo_info,
            )

            # Get GitHub credentials
            token = get_github_token(config._config)
            owner, repo = get_repo_info(git_root)

            # Extract version without prefix for changelog lookup
            # The changelog always uses versions without prefix (e.g., "## [1.2.3]")
            # but version.txt contains the prefixed version (e.g., "v1.2.3" or "release-1.2.3")
            version_prefix = config.get_version_prefix()
            if version_prefix and version.startswith(version_prefix):
                version_without_prefix = version[len(version_prefix) :]
            else:
                version_without_prefix = version

            # Get changelog content for this version
            changelog_path = config.get_changelog_path()
            changelog_file = git_root / changelog_path
            changelog_body = extract_changelog_for_version(
                changelog_file, version_without_prefix
            )

            # If no changelog found, use a simple message
            if not changelog_body:
                changelog_body = f"Release {version}"

            if verbose:
                click.echo(f"\nCreating GitHub release for {version}...")

            # Create GitHub release
            if not dry_run:
                release_data = create_github_release(
                    owner=owner,
                    repo=repo,
                    tag_name=version,
                    release_name=version,
                    body=changelog_body,
                    token=token,
                    dry_run=dry_run,
                    verbose=verbose,
                    api_base=get_api_base_url(git_root),
                )

                if release_data:
                    release_url = release_data.get("html_url")
                    if verbose:
                        click.echo(f"✓ GitHub release created: {release_url}")
            else:
                if verbose:
                    click.echo(f"Would create GitHub release for tag {version}")

        except Exception as e:
            # Don't fail the entire workflow if GitHub release creation fails
            if verbose:
                click.echo(f"Warning: Failed to create GitHub release: {e}")

    elif determined_git_host == "gitlab":
        try:
            from contiamo_release_please.gitlab import (
                create_gitlab_release,
                get_gitlab_repo_info,
                get_gitlab_token,
            )

            # Get GitLab credentials
            token = get_gitlab_token(config._config)
            host, project_path = get_gitlab_repo_info(git_root)

            # Extract version without prefix for changelog lookup
            version_prefix = config.get_version_prefix()
            if version_prefix and version.startswith(version_prefix):
                version_without_prefix = version[len(version_prefix) :]
            else:
                version_without_prefix = version

            # Get changelog content for this version
            changelog_path = config.get_changelog_path()
            changelog_file = git_root / changelog_path
            changelog_body = extract_changelog_for_version(
                changelog_file, version_without_prefix
            )

            # If no changelog found, use a simple message
            if not changelog_body:
                changelog_body = f"Release {version}"

            if verbose:
                click.echo(f"\nCreating GitLab release for {version}...")

            # Create GitLab release
            if not dry_run:
                release_data = create_gitlab_release(
                    host=host,
                    project_path=project_path,
                    tag_name=version,
                    release_name=version,
                    description=changelog_body,
                    token=token,
                    dry_run=dry_run,
                    verbose=verbose,
                )

                if release_data:
                    release_url = release_data.get("_links", {}).get("self")
                    if verbose:
                        click.echo(f"✓ GitLab release created: {release_url}")
            else:
                if verbose:
                    click.echo(f"Would create GitLab release for tag {version}")

        except Exception as e:
            # Don't fail the entire workflow if GitLab release creation fails
            if verbose:
                click.echo(f"Warning: Failed to create GitLab release: {e}")

    elif determined_git_host == "bitbucket":
        # Bitbucket Cloud has no release objects; the tag is the release.
        if verbose:
            click.echo(
                "\nBitbucket Cloud has no releases; the pushed tag is the release."
            )

    # Update major version tag if configured
    major_version_tag = None
    if config.get_update_major_version_tag():
        version_prefix = config.get_version_prefix()
        # Strip prefix to get bare version, then extract major component
        bare_version = version
        if version_prefix and version.startswith(version_prefix):
            bare_version = version[len(version_prefix) :]

        parts = bare_version.split(".")
        if len(parts) >= 1:
            major_version_tag = f"{version_prefix}{parts[0]}"

            if verbose or dry_run:
                click.echo(
                    f"\nUpdating major version tag '{major_version_tag}' → {version}"
                )

            if not dry_run:
                create_lightweight_tag(major_version_tag, version, git_root)
                force_push_tag(major_version_tag, git_root)

                if verbose:
                    click.echo(f"✓ Major version tag '{major_version_tag}' updated")

    # Success message
    click.echo(f"\n✓ Tag created and pushed: {version}")
    click.echo(f"✓ Branch: {current_branch}")
    if major_version_tag:
        click.echo(f"✓ Major version tag updated: {major_version_tag}")
    if release_url:
        release_provider = (
            "GitHub"
            if determined_git_host == "github"
            else "GitLab"
            if determined_git_host == "gitlab"
            else "Release"
        )
        click.echo(f"✓ {release_provider} release: {release_url}")

    return {
        "success": True,
        "version": version,
        "current_branch": current_branch,
        "release_url": release_url,
        "major_version_tag": major_version_tag,
    }
