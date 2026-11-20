"""L1 change proposal, L2 merge, L3 production deploy."""

import logging
import uuid

from core.delivery.application.ports import (
    ApprovalConsumerPort,
    ReviewFactsPort,
    SourceControlPort,
)
from core.delivery.domain.delivery import (
    DeliveryRefused,
    PullRequest,
    Repository,
    check_branch,
    check_sha,
    deploy_payload,
    merge_gate,
)

_log = logging.getLogger(__name__)

MAX_FILES_PER_CHANGE = 200


class ProposeChange:
    """L1: branch + one commit + pull request. Idempotent per branch: an
    existing branch gets a new commit on top."""

    def __init__(self, scm: SourceControlPort) -> None:
        self._scm = scm

    def execute(self, repository: Repository, branch: str, files: dict[str, str],
                message: str, title: str, body: str) -> PullRequest:
        check_branch(repository, branch)
        if not files or len(files) > MAX_FILES_PER_CHANGE:
            raise DeliveryRefused("a change has between 1 and 200 files")
        if any(p.startswith(("/", ".git/")) or ".." in p.split("/") for p in files):
            raise DeliveryRefused("file paths must stay inside the repository")
        base = self._scm.head_of(repository, repository.default_branch)
        self._scm.create_branch(repository, branch, base)
        parent = self._scm.head_of(repository, branch)
        self._scm.commit_files(repository, branch, parent, files, message)
        pull = self._scm.open_pull_request(repository, branch, title, body)
        _log.info("delivery.pull_request_opened repo=%s/%s number=%s",
                  repository.owner, repository.name, pull.number)
        return pull


class MergeReviewedChange:
    """L2: only after an independent accepted review and green CI on the exact
    head; the merge itself is pinned to that head."""

    def __init__(self, scm: SourceControlPort, reviews: ReviewFactsPort) -> None:
        self._scm = scm
        self._reviews = reviews

    def execute(self, repository: Repository, number: int, task_id: uuid.UUID) -> str:
        pull = self._scm.get_pull_request(repository, number)
        merge_gate(repository, pull, self._reviews.facts_for(task_id),
                   self._scm.checks_for(repository, pull.head_sha))
        return self._scm.merge(repository, number, pull.head_sha)


class DeployApprovedCommit:
    """L3: the founder's approval must be for exactly this commit, version and
    environment; consumption is single-use and payload-bound."""

    def __init__(self, scm: SourceControlPort, approvals: ApprovalConsumerPort) -> None:
        self._scm = scm
        self._approvals = approvals

    def execute(self, repository: Repository, approval_id: uuid.UUID, commit_sha: str,
                version: str, environment: str = "production") -> int:
        payload = deploy_payload(repository, check_sha(commit_sha), version, environment)
        self._approvals.consume(approval_id, payload)
        deployment = self._scm.create_deployment(repository, commit_sha, environment, version)
        _log.warning("delivery.production_deploy repo=%s/%s commit=%s version=%s",
                     repository.owner, repository.name, commit_sha, version)
        return deployment
