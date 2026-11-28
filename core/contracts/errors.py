"""The API's error response (v1). One shape for every error:

    {"error": "<code>", "detail": "<human text>", "request_id": "<id>"}

Status mapping:
    401 unauthenticated          no or expired session
    403 forbidden                wrong session scope, CSRF or origin check failed
    403 step_up_required         the action needs a fresh passkey assertion
    404 not_found
    409 conflict                 state changed, or the action is not allowed now
    409 action_rejected          governance refused the founder action (gateway)
    409 approval_not_consumable  expired, revoked, changed payload or already used
    422 validation_failed        request body or parameters invalid
    429 rate_limited             with Retry-After
    503 gateway_unavailable      the gateway did not answer
    503 provider_not_configured / provider_unavailable (gateway)
    500 internal_error           details only in the server log, under request_id
"""

from pydantic import BaseModel


class ErrorResponse(BaseModel):
    error: str
    detail: str
    request_id: str
