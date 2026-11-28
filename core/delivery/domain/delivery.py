"""Delivering code through GitHub (business-rules §9.2, §11).

- L1: a branch, a commit and a pull request. Never a push to the default
  branch.
- L2: merging into the default branch, only with an independent approved
  review of the task (the Workflow Engine's ReviewResult: reviewer is not an
  author) and passing CI on the pull request's exact head commit.
- L3: a production deploy, only with the founder's passkey approval of a
  payload naming the exact commit, version and target (§11: "the release
  workflow cannot deploy any commit other than the approved one").

Pure rules; the GitHub client and the stores are ports.
"""

import re
from dataclasses import dataclass
from enum import StrEnum

from core.contracts.governance import PermissionLevel

LEVELS = {
    "open_pull_request": PermissionLevel.L1,
    "merge_pull_request": PermissionLevel.L2,
    "deploy_production": PermissionLevel.L3,
}

_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_BRANCH_PREFIX = "aicos/"
_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")


class DeliveryRefused(Exception):
    """A delivery rule was not met; nothing was changed."""


@dataclass(frozen=True)
class Repository:
    owner: str
    name: str
    default_branch: str = "main"

    def __post_init__(self) -> None:
        if not (_REPO.match(self.owner) and _REPO.match(self.name)):
            raise DeliveryRefused("invalid repository name")

    @property
    def scope(self) -> str:
        """The credential scope this repository needs (core/credentials)."""
        return f"repo:{self.owner}/{self.name}"


def branch_for_task(task_id: str, slug: str) -> str:
    clean = re.sub(r"[^a-z0-9-]+", "-", slug.lower()).strip("-")[:40] or "change"
    return f"{_BRANCH_PREFIX}{task_id[:8]}-{clean}"


def check_branch(repository: Repository, branch: str) -> None:
    if branch == repository.default_branch or not branch.startswith(_BRANCH_PREFIX):
        raise DeliveryRefused(f"agents write only to '{_BRANCH_PREFIX}*' branches, never to "
                              f"'{repository.default_branch}'")
    if ".." in branch or branch.endswith((".lock", "/")) or " " in branch:
        raise DeliveryRefused("invalid branch name")


def check_sha(sha: str) -> str:
    if not _SHA.match(sha or ""):
        raise DeliveryRefused("a full 40-character commit SHA is required")
    return sha


@dataclass(frozen=True)
class PullRequest:
    number: int
    head_sha: str
    head_branch: str
    base_branch: str
    url: str
    merged: bool = False


class CheckConclusion(StrEnum):
    SUCCESS = "success"
    NEUTRAL = "neutral"
    SKIPPED = "skipped"
    FAILURE = "failure"
    PENDING = "pending"
    OTHER = "other"


@dataclass(frozen=True)
class CheckRun:
    name: str
    head_sha: str
    conclusion: CheckConclusion


@dataclass(frozen=True)
class ReviewFacts:
    """What the Workflow Engine recorded for the task (records, not claims)."""

    task_accepted: bool
    reviewer: str | None
    authors: frozenset[str]


def merge_gate(repository: Repository, pull: PullRequest, review: ReviewFacts,
               checks: list[CheckRun]) -> None:
    """Raise DeliveryRefused unless the L2 merge may happen."""
    if pull.merged:
        raise DeliveryRefused("the pull request is already merged")
    if pull.base_branch != repository.default_branch:
        raise DeliveryRefused("only pull requests into the default branch are merged here")
    if not review.task_accepted or review.reviewer is None:
        raise DeliveryRefused("the task has no accepted independent review")
    if review.reviewer in review.authors:
        raise DeliveryRefused("the reviewer is an author of the change")
    on_head = [c for c in checks if c.head_sha == pull.head_sha]
    if not on_head:
        raise DeliveryRefused("no CI result exists for the pull request's head commit")
    failing = [c.name for c in on_head
               if c.conclusion not in (CheckConclusion.SUCCESS, CheckConclusion.NEUTRAL,
                                       CheckConclusion.SKIPPED)]
    if failing:
        raise DeliveryRefused(f"CI is not green on the head commit: {sorted(failing)}")


def deploy_payload(repository: Repository, commit_sha: str, version: str, environment: str) -> dict:
    """The canonical payload the founder approves for a production deploy."""
    if not _VERSION.match(version or ""):
        raise DeliveryRefused("invalid version")
    if environment != "production":
        raise DeliveryRefused("only production deploys need this approval (staging is L2)")
    return {
        "action": "deploy_production",
        "repository": f"{repository.owner}/{repository.name}",
        "commit": check_sha(commit_sha),
        "version": version,
        "environment": environment,
    }
