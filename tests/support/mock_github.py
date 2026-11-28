"""A stateful mock of the GitHub REST endpoints the client uses. Test suite
only; it checks the App JWT and the installation token like GitHub would."""

import base64
import hashlib
import json
import re

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class MockGitHub:
    def __init__(self, app_id: str, installation_id: str, public_key, repo: str = "acme/site") -> None:
        self.app_id, self.installation_id, self.public_key, self.repo = app_id, installation_id, public_key, repo
        base = "a" * 40
        self.refs = {"main": base}
        self.commits = {base: {"tree": "t" * 40, "parents": [], "files": {}}}
        self.pulls: dict[int, dict] = {}
        self.checks: dict[str, list] = {}
        self.deployments: list[dict] = []
        self.tokens: set[str] = set()
        self.token_requests: list[dict] = []
        self.calls: list[tuple[str, str]] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # -- helpers ------------------------------------------------------------
    def _verify_jwt(self, token: str) -> bool:
        header, claims, signature = token.split(".")
        try:
            self.public_key.verify(_unb64(signature), f"{header}.{claims}".encode(),
                                   padding.PKCS1v15(), hashes.SHA256())
        except Exception:
            return False
        return json.loads(_unb64(claims))["iss"] == self.app_id

    @staticmethod
    def _sha(*parts) -> str:
        return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()

    def _pull_json(self, number: int) -> dict:
        pull = self.pulls[number]
        return {"number": number, "head": {"sha": self.refs[pull["head"]], "ref": pull["head"]},
                "base": {"ref": pull["base"]}, "html_url": f"https://github.com/{self.repo}/pull/{number}",
                "merged": pull["merged"]}

    # -- dispatch -----------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        auth = request.headers.get("authorization", "").removeprefix("Bearer ")
        if path == f"/app/installations/{self.installation_id}/access_tokens" and method == "POST":
            if not self._verify_jwt(auth):
                return httpx.Response(401, json={"message": "bad JWT"})
            self.token_requests.append(json.loads(request.content))
            token = f"ghs_{len(self.tokens)}"
            self.tokens.add(token)
            return httpx.Response(201, json={"token": token, "expires_at": "2099-01-01T00:00:00Z"})
        if auth not in self.tokens:
            return httpx.Response(401, json={"message": "Bad credentials"})
        prefix = f"/repos/{self.repo}"
        if not path.startswith(prefix):
            return httpx.Response(404, json={"message": "Not Found"})
        rest = path[len(prefix):]
        body = json.loads(request.content) if request.content else {}

        if m := re.fullmatch(r"/git/ref/heads/(.+)", rest):
            ref = m.group(1)
            return httpx.Response(200, json={"object": {"sha": self.refs[ref]}}) if ref in self.refs \
                else httpx.Response(404, json={})
        if rest == "/git/refs" and method == "POST":
            name = body["ref"].removeprefix("refs/heads/")
            if name in self.refs:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.refs[name] = body["sha"]
            return httpx.Response(201, json={})
        if m := re.fullmatch(r"/git/commits/([0-9a-f]{40})", rest):
            return httpx.Response(200, json={"tree": {"sha": self.commits[m.group(1)]["tree"]}})
        if rest == "/git/trees" and method == "POST":
            sha = self._sha("tree", body)
            self.commits.setdefault("_trees", {})[sha] = {e["path"]: e["content"] for e in body["tree"]}
            return httpx.Response(201, json={"sha": sha})
        if rest == "/git/commits" and method == "POST":
            sha = self._sha("commit", body)
            self.commits[sha] = {"tree": body["tree"], "parents": body["parents"],
                                 "files": self.commits["_trees"][body["tree"]]}
            return httpx.Response(201, json={"sha": sha})
        if (m := re.fullmatch(r"/git/refs/heads/(.+)", rest)) and method == "PATCH":
            name = m.group(1)
            if name == "main":
                return httpx.Response(422, json={"message": "protected"})
            self.refs[name] = body["sha"]
            return httpx.Response(200, json={})
        if rest == "/pulls" and method == "POST":
            if any(p["head"] == body["head"] and not p["merged"] for p in self.pulls.values()):
                return httpx.Response(422, json={"message": "A pull request already exists"})
            number = len(self.pulls) + 1
            self.pulls[number] = {"head": body["head"], "base": body["base"], "merged": False}
            return httpx.Response(201, json=self._pull_json(number))
        if rest == "/pulls" and method == "GET":
            head = request.url.params["head"].split(":", 1)[1]
            return httpx.Response(200, json=[self._pull_json(n) for n, p in self.pulls.items()
                                             if p["head"] == head and not p["merged"]])
        if (m := re.fullmatch(r"/pulls/(\d+)", rest)) and method == "GET":
            return httpx.Response(200, json=self._pull_json(int(m.group(1))))
        if (m := re.fullmatch(r"/pulls/(\d+)/merge", rest)) and method == "PUT":
            number = int(m.group(1))
            pull = self.pulls[number]
            if self.refs[pull["head"]] != body["sha"]:
                return httpx.Response(409, json={"message": "Head branch was modified"})
            merge_sha = self._sha("merge", number, body["sha"])
            self.refs["main"] = merge_sha
            pull["merged"] = True
            return httpx.Response(200, json={"sha": merge_sha, "merged": True})
        if m := re.fullmatch(r"/commits/([0-9a-f]{40})/check-runs", rest):
            return httpx.Response(200, json={"check_runs": self.checks.get(m.group(1), [])})
        if rest == "/deployments" and method == "POST":
            self.deployments.append(body)
            return httpx.Response(201, json={"id": len(self.deployments)})
        return httpx.Response(404, json={"message": "Not Found"})
