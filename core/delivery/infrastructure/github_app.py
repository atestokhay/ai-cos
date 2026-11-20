"""SourceControlPort over the GitHub REST API, authenticated as a GitHub App
installation (architecture §4.3: the App private key stays in the gateway and
mints short-lived installation tokens, scoped to one repository).

NOT WIRED into the running gateway: no GitHub App is registered yet
(ADR-0008, overnight H). Tests run it against a mock GitHub.
"""

import base64
import json
import time
from datetime import datetime, timezone
from collections.abc import Callable
from typing import Any, TypeVar
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from core.delivery.domain.delivery import (
    CheckConclusion,
    CheckRun,
    DeliveryRefused,
    PullRequest,
    Repository,
)

T = TypeVar("T")
# (scope, purpose, operation(secrets, public)) -> result; the gateway passes
# CredentialVault.use bound to kind "github_app" and the account.
CredentialUse = Callable[[str, str, Callable[[dict, dict], Any]], Any]

_API_VERSION = "2022-11-28"
_TOKEN_MARGIN_SECONDS = 300


class GitHubUnavailable(Exception):
    """Transient: GitHub did not answer or failed."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id: str, private_key_pem: str, now: float) -> str:
    """RS256 JWT identifying the App (valid at most 10 minutes)."""
    key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {"iat": int(now) - 60, "exp": int(now) + 540, "iss": str(app_id)}
    signing_input = ".".join(_b64(json.dumps(x, separators=(",", ":")).encode()) for x in (header, claims))
    signature = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64(signature)}"


_CONCLUSIONS = {c.value: c for c in CheckConclusion}


class GitHubAppClient:
    def __init__(self, client: httpx.Client, credential_use: CredentialUse,
                 clock: Callable[[], float] = time.time) -> None:
        self._client = client
        self._use = credential_use
        self._clock = clock
        self._tokens: dict[str, tuple[str, float]] = {}

    # -- authentication ----------------------------------------------------
    def _token(self, repository: Repository, purpose: str) -> str:
        cached = self._tokens.get(repository.scope)
        now = self._clock()
        if cached and cached[1] - _TOKEN_MARGIN_SECONDS > now:
            return cached[0]

        def mint(secrets: dict, public: dict) -> tuple[str, float]:
            jwt = app_jwt(secrets["app_id"].reveal(), secrets["private_key"].reveal(), now)
            installation = secrets["installation_id"].reveal()
            response = self._send("POST", f"/app/installations/{installation}/access_tokens", jwt,
                                  {"repositories": [repository.name]})
            body = response.json()
            expires = datetime.strptime(body["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc).timestamp()
            return body["token"], expires

        token = self._use(repository.scope, purpose, mint)
        self._tokens[repository.scope] = token
        return token[0]

    def _send(self, method: str, path: str, bearer: str, body: Any = None,
              params: dict | None = None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": _API_VERSION}
        try:
            response = self._client.request(method, path, json=body, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise GitHubUnavailable(type(exc).__name__) from exc
        if response.status_code >= 500 or response.status_code == 429:
            raise GitHubUnavailable(f"GitHub {response.status_code}")
        return response

    def _call(self, repository: Repository, purpose: str, method: str, path: str,
              body: Any = None, params: dict | None = None, ok=(200, 201)) -> httpx.Response:
        response = self._send(method, f"/repos/{repository.owner}/{repository.name}{path}",
                              self._token(repository, purpose), body, params)
        if response.status_code not in ok:
            raise DeliveryRefused(f"GitHub refused {method} {path.split('/')[1]}: {response.status_code}")
        return response

    # -- SourceControlPort ---------------------------------------------------
    def head_of(self, repository: Repository, branch: str) -> str:
        response = self._call(repository, "read", "GET", f"/git/ref/heads/{quote(branch)}")
        return response.json()["object"]["sha"]

    def create_branch(self, repository: Repository, branch: str, from_sha: str) -> None:
        response = self._call(repository, "create_branch", "POST", "/git/refs",
                              {"ref": f"refs/heads/{branch}", "sha": from_sha}, ok=(201, 422))
        if response.status_code == 422 and "already exists" not in response.text:
            raise DeliveryRefused("GitHub refused the branch")

    def commit_files(self, repository: Repository, branch: str, parent_sha: str,
                     files: dict[str, str], message: str) -> str:
        base_tree = self._call(repository, "commit", "GET", f"/git/commits/{parent_sha}").json()["tree"]["sha"]
        tree = self._call(repository, "commit", "POST", "/git/trees", {
            "base_tree": base_tree,
            "tree": [{"path": p, "mode": "100644", "type": "blob", "content": c}
                     for p, c in sorted(files.items())],
        }).json()["sha"]
        commit = self._call(repository, "commit", "POST", "/git/commits",
                            {"message": message, "tree": tree, "parents": [parent_sha]}).json()["sha"]
        # force=false: GitHub refuses if the branch moved meanwhile.
        self._call(repository, "commit", "PATCH", f"/git/refs/heads/{quote(branch)}",
                   {"sha": commit, "force": False})
        return commit

    @staticmethod
    def _pull(body: dict) -> PullRequest:
        return PullRequest(number=body["number"], head_sha=body["head"]["sha"],
                           head_branch=body["head"]["ref"], base_branch=body["base"]["ref"],
                           url=body["html_url"], merged=bool(body.get("merged")))

    def open_pull_request(self, repository: Repository, branch: str, title: str, body: str) -> PullRequest:
        response = self._call(repository, "open_pull_request", "POST", "/pulls",
                              {"title": title, "head": branch, "base": repository.default_branch,
                               "body": body, "draft": False}, ok=(201, 422))
        if response.status_code == 201:
            return self._pull(response.json())
        existing = self._call(repository, "open_pull_request", "GET", "/pulls",
                              params={"head": f"{repository.owner}:{branch}", "state": "open"}).json()
        if not existing:
            raise DeliveryRefused("GitHub refused the pull request")
        return self._pull(existing[0])

    def get_pull_request(self, repository: Repository, number: int) -> PullRequest:
        return self._pull(self._call(repository, "read", "GET", f"/pulls/{int(number)}").json())

    def checks_for(self, repository: Repository, sha: str) -> list[CheckRun]:
        runs = self._call(repository, "read", "GET", f"/commits/{sha}/check-runs").json()["check_runs"]
        return [CheckRun(name=r["name"], head_sha=r["head_sha"],
                         conclusion=CheckConclusion.PENDING if r["status"] != "completed"
                         else _CONCLUSIONS.get(r.get("conclusion") or "", CheckConclusion.OTHER))
                for r in runs]

    def merge(self, repository: Repository, number: int, expected_head_sha: str) -> str:
        response = self._call(repository, "merge_pull_request", "PUT", f"/pulls/{int(number)}/merge",
                              {"sha": expected_head_sha, "merge_method": "squash"}, ok=(200, 409))
        if response.status_code == 409:
            raise DeliveryRefused("the pull request's head changed after review; not merged")
        return response.json()["sha"]

    def create_deployment(self, repository: Repository, sha: str, environment: str, version: str) -> int:
        response = self._call(repository, "deploy_production", "POST", "/deployments", {
            "ref": sha, "environment": environment, "auto_merge": False,
            "production_environment": environment == "production",
            "payload": {"version": version}, "description": f"AI-COS approved deploy of {version}",
        })
        return response.json()["id"]
