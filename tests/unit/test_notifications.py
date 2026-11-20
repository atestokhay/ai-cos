"""Web Push: messages, endpoint allow-list, VAPID, encryption, delivery and
the hooks at the event sources."""

import json
import uuid
from datetime import datetime, timezone

import http_ece
import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from core.contracts.governance import ActionContext, PermissionLevel
from core.contracts.records import RecordKind
from core.governance.application.request_approval import RequestApproval
from core.notifications.application.ports import DeliveryResult, Subscription
from core.notifications.application.use_cases import DispatchNotifications, HealthWatch, Notify
from core.notifications.domain.notifications import (
    Category,
    approval_requested,
    budget_threshold,
    endpoint_allowed,
    task_accepted,
    task_blocked,
)
from core.notifications.infrastructure.web_push import (
    WebPushSender,
    b64url,
    generate_vapid_keys,
    unb64url,
)
from core.workflow_engine.application.records import SubmitRecord
from core.workflow_engine.domain.entities import Task
from core.workflow_engine.domain.states import TaskState

ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123"


class Receiver:
    """The browser side of a subscription."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"

    def subscription(self, endpoint: str = ENDPOINT, categories=frozenset(Category)) -> Subscription:
        public = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return Subscription(id=uuid.uuid4(), endpoint=endpoint, p256dh=b64url(public),
                            auth=b64url(self.auth), categories=frozenset(categories))

    def decrypt(self, body: bytes) -> dict:
        return json.loads(http_ece.decrypt(body, private_key=self.key, auth_secret=self.auth,
                                           version="aes128gcm"))


def _sender(handler, private: str | None = None) -> WebPushSender:
    private = private or generate_vapid_keys()[0]
    return WebPushSender(httpx.Client(transport=httpx.MockTransport(handler)), private,
                         "https://cos.example.ts.net")


class TestMessages:
    def test_each_category_has_a_link_and_no_project_content(self):
        tid = uuid.uuid4()
        cases = [
            (approval_requested(tid, "approve_plan"), Category.APPROVAL, f"#/approval/{tid}"),
            (task_blocked(tid, "Write copy", "0.2"), Category.BLOCKED, f"#/task/{tid}"),
            (budget_threshold("project", "p1", 80, "budget:project:p1"), Category.BUDGET, "#/budget"),
            (task_accepted(tid, "Write copy"), Category.COMPLETION, f"#/task/{tid}"),
        ]
        for notification, category, url in cases:
            assert notification.category is category and notification.url == url
            assert len(json.dumps(notification.payload())) < 1000

    def test_dedupe_keys_separate_occurrences(self):
        tid = uuid.uuid4()
        assert task_blocked(tid, "t", "0.0").dedupe_key != task_blocked(tid, "t", "1.0").dedupe_key
        assert budget_threshold("day", "global", 80, "s").dedupe_key != budget_threshold(
            "day", "global", 100, "s").dedupe_key

    @pytest.mark.parametrize(("endpoint", "allowed"), [
        (ENDPOINT, True),
        ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
        ("https://web.push.apple.com/QGx", True),
        ("https://db5p.notify.windows.com/w/?token=x", True),
        ("http://fcm.googleapis.com/fcm/send/x", False),
        ("https://fcm.googleapis.com:8443/x", False),
        ("https://evil.example/fcm.googleapis.com", False),
        ("https://user@fcm.googleapis.com/x", False),
        ("https://127.0.0.1/x", False),
    ])
    def test_only_browser_push_services(self, endpoint, allowed):
        assert endpoint_allowed(endpoint) is allowed


class TestSender:
    def test_request_is_encrypted_and_vapid_signed(self):
        receiver, seen = Receiver(), []

        def handler(request):
            seen.append(request)
            return httpx.Response(201)

        private, public = generate_vapid_keys()
        sender = _sender(handler, private)
        assert sender.public_key == public
        notification = approval_requested(uuid.uuid4(), "approve_plan")
        assert sender.send(receiver.subscription(), notification) is DeliveryResult.SENT

        request = seen[0]
        assert request.headers["content-encoding"] == "aes128gcm"
        assert request.headers["urgency"] == "high" and int(request.headers["ttl"]) == 86400
        assert receiver.decrypt(request.content) == notification.payload()

        scheme, params = request.headers["authorization"].split(" ", 1)
        values = dict(p.strip().split("=", 1) for p in params.split(","))
        assert scheme == "vapid" and values["k"] == public
        header, claims, signature = values["t"].split(".")
        body = json.loads(unb64url(claims))
        assert body["aud"] == "https://fcm.googleapis.com" and body["sub"] == "https://cos.example.ts.net"
        assert body["exp"] - datetime.now(timezone.utc).timestamp() <= 24 * 3600
        point = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64url(public))
        raw = unb64url(signature)
        point.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                     f"{header}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))

    @pytest.mark.parametrize(("status", "result"), [
        (201, DeliveryResult.SENT), (410, DeliveryResult.GONE), (404, DeliveryResult.GONE),
        (429, DeliveryResult.RETRY), (503, DeliveryResult.RETRY), (400, DeliveryResult.FAILED),
    ])
    def test_status_mapping(self, status, result):
        sender = _sender(lambda request: httpx.Response(status))
        assert sender.send(Receiver().subscription(), task_accepted(uuid.uuid4(), "t")) is result

    def test_disallowed_endpoint_is_never_called(self):
        called = []
        sender = _sender(lambda request: called.append(request) or httpx.Response(201))
        result = sender.send(Receiver().subscription("https://evil.example/x"), task_accepted(uuid.uuid4(), "t"))
        assert result is DeliveryResult.GONE and called == []

    def test_subject_must_be_a_contact(self):
        with pytest.raises(ValueError):
            WebPushSender(httpx.Client(), generate_vapid_keys()[0], "founder")


class FakeOutbox:
    def __init__(self):
        self.rows: dict = {}
        self.ages: dict = {}

    def add(self, notification):
        if any(n.dedupe_key == notification.dedupe_key for n, _ in self.rows.values()):
            return False
        nid = uuid.uuid4()
        self.rows[nid] = (notification.__class__(**{**notification.__dict__, "id": nid}), "pending")
        self.ages[nid] = 0.0
        return True

    def pending(self, limit):
        return [(n, self.ages[i]) for i, (n, s) in self.rows.items() if s == "pending"]

    def finish(self, nid, status):
        self.rows[nid] = (self.rows[nid][0], status)

    def attempted(self, nid):
        n, s = self.rows[nid]
        self.rows[nid] = (n.__class__(**{**n.__dict__, "attempts": n.attempts + 1}), s)


class FakeSubscriptions:
    def __init__(self, subs):
        self.subs = {s.id: s for s in subs}
        self.revoked, self.failures, self.success = set(), {}, set()

    def active_for(self, category):
        return [s for s in self.subs.values() if category in s.categories and s.id not in self.revoked]

    def mark_success(self, sid):
        self.success.add(sid)

    def mark_failure(self, sid, revoke_after):
        self.failures[sid] = self.failures.get(sid, 0) + 1

    def revoke(self, sid):
        self.revoked.add(sid)


class ScriptedSender:
    def __init__(self, results):
        self.results = dict(results)
        self.sent = []

    def send(self, subscription, notification):
        self.sent.append((subscription.id, notification.dedupe_key))
        return self.results.get(subscription.id, DeliveryResult.SENT)


class TestDispatch:
    def test_category_filter_gone_and_retry(self):
        phone, laptop, quiet = Receiver().subscription(), Receiver().subscription(), \
            Receiver().subscription(categories={Category.COMPLETION})
        outbox, subs = FakeOutbox(), FakeSubscriptions([phone, laptop, quiet])
        Notify(outbox)(approval_requested(uuid.uuid4(), "approve_plan"))
        sender = ScriptedSender({laptop.id: DeliveryResult.GONE})
        DispatchNotifications(outbox, subs, sender).execute()
        assert {sid for sid, _ in sender.sent} == {phone.id, laptop.id}  # quiet opted out
        assert laptop.id in subs.revoked and phone.id in subs.success
        assert [s for _, s in outbox.rows.values()] == ["sent"]

    def test_transient_failure_is_retried_then_given_up(self):
        phone = Receiver().subscription()
        outbox, subs = FakeOutbox(), FakeSubscriptions([phone])
        Notify(outbox)(task_accepted(uuid.uuid4(), "t"))
        sender = ScriptedSender({phone.id: DeliveryResult.RETRY})
        for _ in range(4):
            DispatchNotifications(outbox, subs, sender).execute()
        assert [s for _, s in outbox.rows.values()] == ["pending"]
        DispatchNotifications(outbox, subs, sender).execute()
        assert [s for _, s in outbox.rows.values()] == ["expired"]

    def test_without_keys_only_stale_rows_expire(self):
        outbox, subs = FakeOutbox(), FakeSubscriptions([])
        Notify(outbox)(task_accepted(uuid.uuid4(), "t"))
        Notify(outbox)(task_accepted(uuid.uuid4(), "u"))
        old = next(iter(outbox.rows))
        outbox.ages[old] = 25 * 3600
        DispatchNotifications(outbox, subs, None).execute()
        assert sorted(s for _, s in outbox.rows.values()) == ["expired", "pending"]

    def test_notify_never_raises(self):
        class Broken:
            def add(self, notification):
                raise RuntimeError("database down")
        assert Notify(Broken())(task_accepted(uuid.uuid4(), "t")) is False


class TestHealthWatch:
    def test_alerts_on_change_from_cached_subscriptions(self):
        phone = Receiver().subscription(categories={Category.HEALTH})
        subs = FakeSubscriptions([phone])
        statuses = iter(["ok", "ok", "unavailable", "unavailable", "ok"])
        sender = ScriptedSender({})
        watch = HealthWatch(lambda: next(statuses), subs, sender)

        class DownStore(FakeSubscriptions):
            def active_for(self, category):
                raise RuntimeError("database down")

        results = [watch.execute(), watch.execute()]
        watch._subscriptions = DownStore([])  # the database is now unreachable
        results += [watch.execute(), watch.execute()]
        watch._subscriptions = subs
        results.append(watch.execute())
        assert results == [0, 0, 1, 0, 1]
        assert [key.split(":")[2] for _, key in sender.sent] == ["down", "up"]


class RecordingApprovalNotifier:
    def __init__(self):
        self.requests = []

    def approval_requested(self, request):
        self.requests.append(request)


class MemoryApprovals:
    def create_request(self, request):
        self.created = request


def test_approval_request_notifies_at_creation():
    notifier, store = RecordingApprovalNotifier(), MemoryApprovals()
    ctx = ActionContext(tool="approve_plan", arguments={}, actor_id="o", permission_level=PermissionLevel.L3)
    request = RequestApproval(store, notifier).execute(ctx, {"plan": 1}, uuid.uuid4())
    assert notifier.requests == [request] and store.created is request


class TaskStores:
    """Minimal stores around one task for SubmitRecord."""

    def __init__(self, state):
        self.task = Task(id=uuid.uuid4(), department="business", state=state,
                         acceptance_criteria="c", title="Pricing page")
        self.records = []

    def get(self, task_id):
        return self.task

    def append(self, record):
        self.records.append(record)

    def append_with_transition(self, record, expected, new, revision_round=None):
        self.records.append(record)
        return True

    def authors(self, task_id):
        return frozenset({"author"})

    def exists_for(self, task_id):
        return True


class RecordingTaskNotifier:
    def __init__(self):
        self.events = []

    def task_blocked(self, task, reason):
        self.events.append(("blocked", task.id, reason))

    def task_accepted(self, task):
        self.events.append(("accepted", task.id))


def test_blocked_record_and_acceptance_notify():
    stores, notifier = TaskStores(TaskState.RUNNING), RecordingTaskNotifier()
    submit = SubmitRecord(stores, stores, stores, notifier)
    submit.execute(stores.task.id, RecordKind.BLOCKED, {"reason": "no access"}, sender="author")
    review = TaskStores(TaskState.IN_REVIEW)
    SubmitRecord(review, review, review, notifier).execute(
        review.task.id, RecordKind.REVIEW_RESULT, {"decision": "approved"}, sender="manager")
    changes = TaskStores(TaskState.IN_REVIEW)
    SubmitRecord(changes, changes, changes, notifier).execute(
        changes.task.id, RecordKind.REVIEW_RESULT, {"decision": "changes_requested"}, sender="manager")
    assert notifier.events == [("blocked", stores.task.id, "no access"), ("accepted", review.task.id)]


def test_base64_helpers_round_trip():
    assert unb64url(b64url(b"\x00\xffdata")) == b"\x00\xffdata"
