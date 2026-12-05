"""Exceptions for vcspull."""

from __future__ import annotations


class VCSPullError(Exception):
    """Standard exception raised by vcspull."""


class MultipleConfigError(VCSPullError):
    """Multiple eligible config files found at the same time.

    Examples
    --------
    >>> str(MultipleConfigError())
    'Multiple configs found in home directory use only one. .yaml, .json.'
    """

    message = "Multiple configs found in home directory use only one. .yaml, .json."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.message)


class WorktreeError(VCSPullError):
    """Base exception for worktree operations."""


class WorktreeConfigError(WorktreeError):
    """Invalid worktree configuration."""

    def __init__(self, message: str, *args: object, **kwargs: object) -> None:
        super().__init__(message)


class WorktreeRefNotFoundError(WorktreeError):
    """Reference (tag, branch, or commit) not found in repository."""

    def __init__(self, ref: str, ref_type: str, repo_path: str) -> None:
        super().__init__(
            f"{ref_type.capitalize()} '{ref}' not found in repository at {repo_path}"
        )
        self.ref = ref
        self.ref_type = ref_type
        self.repo_path = repo_path


class WorktreeDirtyError(WorktreeError):
    """Worktree has uncommitted changes and cannot be modified."""

    def __init__(self, path: str) -> None:
        super().__init__(f"Worktree at {path} has uncommitted changes")
        self.path = path
