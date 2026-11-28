"""The founder's push subscriptions (architecture §8). The API stores them;
the gateway, which alone holds the VAPID key, delivers."""

import uuid

from fastapi import APIRouter, Depends, Request

from apps.api.security import ApiError, require_founder, session_token
from core.contracts.api import PushCategoriesUpdate, PushSubscriptionRequest
from core.notifications.domain.notifications import Category, endpoint_allowed

router = APIRouter(prefix="/api/push", tags=["push"], dependencies=[Depends(require_founder)])


def _store(request: Request):
    return request.app.state.push_subscriptions


@router.get("/config")
def config(request: Request) -> dict:
    key = request.app.state.gateway.request("GET", "/push/public-key", session_token(request) or "")
    return {"public_key": key.get("public_key"), "categories": [c.value for c in Category]}


@router.get("/subscriptions")
def subscriptions(request: Request) -> list[dict]:
    return _store(request).list()


@router.post("/subscriptions", status_code=201)
def subscribe(body: PushSubscriptionRequest, request: Request) -> dict:
    if not endpoint_allowed(body.endpoint):
        raise ApiError(422, "validation_failed", "this push service is not supported")
    subscription_id = _store(request).upsert(
        body.endpoint, body.keys.p256dh, body.keys.auth, body.label.strip(),
        sorted(set(body.categories)),
    )
    return {"id": str(subscription_id)}


@router.post("/subscriptions/{subscription_id}")
def update(subscription_id: uuid.UUID, body: PushCategoriesUpdate, request: Request) -> dict:
    if not _store(request).set_categories(subscription_id, sorted(set(body.categories))):
        raise ApiError(404, "not_found", "no such active subscription")
    return {"id": str(subscription_id), "categories": sorted(set(body.categories))}


@router.post("/subscriptions/{subscription_id}/revoke")
def revoke(subscription_id: uuid.UUID, request: Request) -> dict:
    _store(request).revoke(subscription_id)
    return {"revoked": str(subscription_id)}


@router.post("/test")
def test(request: Request) -> dict:
    return request.app.state.gateway.request("POST", "/push/test", session_token(request) or "")
