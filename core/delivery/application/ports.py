import uuid
from typing import Any, Protocol

from core.delivery.domain.delivery import CheckRun, PullRequest, Repository


class SourceControlPort(Protocol):
    def head_of(self, repository: Repository, branch: str) -> str: ...
    def create_branch(self, repository: Repository, branch: str, from_sha: str) -> None: ...
    def commit_files(self, repository: Repository, branch: str, parent_sha: str,
                     files: dict[str, str], message: str) -> str:
        """One commit with these files on top of parent_sha; moves the branch.
        Returns the new commit SHA."""
        ...

    def open_pull_request(self, repository: Repository, branch: str, title: str,
                          body: str) -> PullRequest: ...
    def get_pull_request(self, repository: Repository, number: int) -> PullRequest: ...
    def checks_for(self, repository: Repository, sha: str) -> list[CheckRun]: ...
    def merge(self, repository: Repository, number: int, expected_head_sha: str) -> str:
        """Merge only if the head is still expected_head_sha. Returns the merge SHA."""
        ...

    def create_deployment(self, repository: Repository, sha: str, environment: str,
                          version: str) -> int: ...


class ReviewFactsPort(Protocol):
    def facts_for(self, task_id: uuid.UUID): ...


class ApprovalConsumerPort(Protocol):
    def consume(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> None:
        """Single-use, payload-hash-bound; raises if not approved, expired,
        already used or the payload differs."""
        ...
