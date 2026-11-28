"""GitHub delivery against a mock GitHub (no App is registered yet):
L1 branch/commit/PR, L2 merge behind independent review and green CI on the
exact head, L3 deploy of exactly the approved commit."""

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from core.contracts.governance import ActionContext, PermissionLevel
from core.credentials.application.vault import CredentialVault
from core.credentials.domain.credentials import build_credential
from core.delivery.application.use_cases import (
    DeployApprovedCommit,
    MergeReviewedChange,
    ProposeChange,
)
from core.delivery.domain.delivery import (
    DeliveryRefused,
    Repository,
    ReviewFacts,
    branch_for_task,
    check_branch,
    deploy_payload,
)
from core.delivery.infrastructure.github_app import GitHubAppClient
from core.governance.application.consume_approval import ApprovalConsumeError, ConsumeApproval
from core.governance.application.request_approval import RequestApproval
from core.governance.domain.enums import ApprovalStatus
from tests.support.mock_github import MockGitHub

REPO = Repository("acme", "site")
TASK = uuid.UUID("01a1fa40-0000-7000-8000-000000000001")


@pytest.fixture
def github():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    mock = MockGitHub("12345", "678", key.public_key())
    used = []

    class Audit:
        def credential_used(self, *args):
            used.append(args)

    vault = CredentialVault([build_credential(
        kind="github_app", account="acme", owner="company", product=None, scopes=[REPO.scope],
        secrets={"app_id": "12345", "installation_id": "678", "private_key": pem})], Audit())
    client = GitHubAppClient(
        httpx.Client(transport=mock.transport(), base_url="https://api.github.com"),
        lambda scope, purpose, op: vault.use("github_app", "acme", scope, purpose, op),
    )
    mock.audit = used
    return mock, client


class Reviews:
    def __init__(self, facts):
        self.facts = facts

    def facts_for(self, task_id):
        return self.facts


INDEPENDENT = ReviewFacts(task_accepted=True, reviewer="manager", authors=frozenset({"specialist"}))


def _propose(client):
    return ProposeChange(client).execute(
        REPO, branch_for_task(str(TASK), "Pricing page"), {"src/pricing.html": "<h1>Pricing</h1>"},
        "Add pricing page", "Pricing page", "Task 01a1fa40")


def _green(mock, sha):
    mock.checks[sha] = [{"name": "ci", "head_sha": sha, "status": "completed", "conclusion": "success"}]


class TestL1:
    def test_branch_commit_and_pull_request(self, github):
        mock, client = github
        pull = _propose(client)
        assert pull.base_branch == "main" and pull.head_branch.startswith("aicos/01a1fa40-pricing-page")
        assert mock.commits[pull.head_sha]["files"] == {"src/pricing.html": "<h1>Pricing</h1>"}
        assert mock.refs["main"] == "a" * 40  # the default branch is untouched
        assert mock.token_requests == [{"repositories": ["site"]}]  # token scoped to one repo
        assert {a[2] for a in mock.audit} == {"repo:acme/site"}

    def test_rerun_reuses_branch_and_pull_request(self, github):
        _, client = github
        first, second = _propose(client), _propose(client)
        assert first.number == second.number

    @pytest.mark.parametrize("branch", ["main", "feature/x", "aicos/../main", "aicos/x.lock"])
    def test_agents_never_write_the_default_branch(self, branch):
        with pytest.raises(DeliveryRefused):
            check_branch(REPO, branch)

    def test_paths_stay_in_the_repository(self, github):
        _, client = github
        with pytest.raises(DeliveryRefused):
            ProposeChange(client).execute(REPO, "aicos/x", {".git/config": "x"}, "m", "t", "b")

    def test_unscoped_repository_cannot_use_the_credential(self, github):
        _, client = github
        from core.credentials.domain.credentials import CredentialError
        with pytest.raises(CredentialError, match="not permitted"):
            client.head_of(Repository("acme", "other"), "main")


class TestL2:
    def test_merge_needs_independent_review(self, github):
        mock, client = github
        pull = _propose(client)
        _green(mock, pull.head_sha)
        same_person = ReviewFacts(task_accepted=True, reviewer="specialist", authors=frozenset({"specialist"}))
        for facts in (same_person, ReviewFacts(False, None, frozenset({"specialist"}))):
            with pytest.raises(DeliveryRefused):
                MergeReviewedChange(client, Reviews(facts)).execute(REPO, pull.number, TASK)
        assert not mock.pulls[pull.number]["merged"]

    @pytest.mark.parametrize("checks", [
        [],
        [{"name": "ci", "status": "completed", "conclusion": "failure"}],
        [{"name": "ci", "status": "in_progress", "conclusion": None}],
    ])
    def test_merge_needs_green_ci_on_the_head(self, github, checks):
        mock, client = github
        pull = _propose(client)
        mock.checks[pull.head_sha] = [c | {"head_sha": pull.head_sha} for c in checks]
        with pytest.raises(DeliveryRefused, match="CI"):
            MergeReviewedChange(client, Reviews(INDEPENDENT)).execute(REPO, pull.number, TASK)

    def test_merge_is_pinned_to_the_reviewed_head(self, github):
        mock, client = github
        pull = _propose(client)
        _green(mock, pull.head_sha)

        class MovingHead:
            """The branch moves between the review check and the merge."""

            def facts_for(self, task_id):
                mock.refs[pull.head_branch] = "b" * 40
                return INDEPENDENT

        with pytest.raises(DeliveryRefused, match="head changed"):
            MergeReviewedChange(client, MovingHead()).execute(REPO, pull.number, TASK)

    def test_merge(self, github):
        mock, client = github
        pull = _propose(client)
        _green(mock, pull.head_sha)
        merge_sha = MergeReviewedChange(client, Reviews(INDEPENDENT)).execute(REPO, pull.number, TASK)
        assert mock.refs["main"] == merge_sha and mock.pulls[pull.number]["merged"]


class MemoryApprovals:
    def __init__(self):
        self.rows = {}

    def create_request(self, request):
        self.rows[request.id] = request

    def get_by_id(self, request_id):
        return self.rows.get(request_id)

    def consume(self, request_id, consumed_time):
        row = self.rows[request_id]
        if row.status is not ApprovalStatus.APPROVED or row.consumed_time is not None:
            raise ValueError("not consumable")
        self.rows[request_id] = row.__class__(**{**row.__dict__, "status": ApprovalStatus.CONSUMED,
                                                 "consumed_time": consumed_time})

    def approve(self, request_id):
        row = self.rows[request_id]
        self.rows[request_id] = row.__class__(**{**row.__dict__, "status": ApprovalStatus.APPROVED})


class Consumer:
    def __init__(self, store):
        self.consume_approval = ConsumeApproval(store)

    def consume(self, approval_id, payload):
        self.consume_approval.execute(approval_id, payload)


class TestL3:
    def _approved(self, store, sha, version="1.4.0"):
        ctx = ActionContext(tool="deploy_production", arguments={}, actor_id="orchestrator",
                            permission_level=PermissionLevel.L3)
        request = RequestApproval(store).execute(ctx, deploy_payload(REPO, sha, version, "production"),
                                                 uuid.uuid4())
        store.approve(request.id)  # the founder's passkey decision, made in the gateway
        return request.id

    def test_deploys_exactly_the_approved_commit_once(self, github):
        mock, client = github
        store = MemoryApprovals()
        sha = "c" * 40
        approval = self._approved(store, sha)
        deploy = DeployApprovedCommit(client, Consumer(store))
        assert deploy.execute(REPO, approval, sha, "1.4.0") == 1
        assert mock.deployments[0]["ref"] == sha and mock.deployments[0]["payload"] == {"version": "1.4.0"}
        with pytest.raises(ApprovalConsumeError):  # single use
            deploy.execute(REPO, approval, sha, "1.4.0")

    @pytest.mark.parametrize(("sha", "version"), [("d" * 40, "1.4.0"), ("c" * 40, "1.4.1")])
    def test_another_commit_or_version_is_refused(self, github, sha, version):
        mock, client = github
        store = MemoryApprovals()
        approval = self._approved(store, "c" * 40)
        with pytest.raises(ApprovalConsumeError, match="payload"):
            DeployApprovedCommit(client, Consumer(store)).execute(REPO, approval, sha, version)
        assert mock.deployments == []

    def test_unapproved_or_expired_is_refused(self, github):
        mock, client = github
        store = MemoryApprovals()
        ctx = ActionContext(tool="deploy_production", arguments={}, actor_id="o",
                            permission_level=PermissionLevel.L3)
        pending = RequestApproval(store).execute(ctx, deploy_payload(REPO, "c" * 40, "1.0.0", "production"),
                                                 uuid.uuid4())
        with pytest.raises(ApprovalConsumeError):
            DeployApprovedCommit(client, Consumer(store)).execute(REPO, pending.id, "c" * 40, "1.0.0")
        store.approve(pending.id)
        row = store.rows[pending.id]
        store.rows[pending.id] = row.__class__(**{**row.__dict__,
                                                  "expiry": datetime.now(timezone.utc) - timedelta(seconds=1)})
        with pytest.raises(ApprovalConsumeError, match="expired"):
            DeployApprovedCommit(client, Consumer(store)).execute(REPO, pending.id, "c" * 40, "1.0.0")
        assert mock.deployments == []

    @pytest.mark.parametrize(("sha", "environment"), [("c" * 7, "production"), ("c" * 40, "staging")])
    def test_payload_rules(self, sha, environment):
        with pytest.raises(DeliveryRefused):
            deploy_payload(REPO, sha, "1.0.0", environment)


def test_github_is_not_wired_into_the_running_gateway():
    import inspect

    import apps.gateway.main as gateway_main
    source = inspect.getsource(gateway_main)
    assert "GitHubAppClient" not in source and "core.delivery" not in source
