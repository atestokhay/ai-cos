"""The final output of an authoring run, validated as data before it can
become a record (architecture §5: model output is data to be validated, not a
control command)."""

import json
from typing import Any

import jsonschema
import jsonschema.exceptions

from core.agent_engine.domain.exceptions import OutputValidationError
from core.contracts.records import BlockedPayload, RecordKind, ReportPayload, validate_payload

# What an authoring run may produce. ReviewResult needs a review job and
# Proposal has no schema; neither exists yet.
ALLOWED_OUTPUT_KINDS = (RecordKind.REPORT, RecordKind.BLOCKED)

_PAYLOAD_MODELS = {RecordKind.REPORT: ReportPayload, RecordKind.BLOCKED: BlockedPayload}

AGENT_OUTPUT_SCHEMA: dict[str, Any] = {
    "oneOf": [
        {
            "type": "object",
            "properties": {
                "kind": {"const": kind.value},
                "payload": model.model_json_schema(),
            },
            "required": ["kind", "payload"],
            "additionalProperties": False,
        }
        for kind, model in _PAYLOAD_MODELS.items()
    ]
}

OUTPUT_INSTRUCTIONS = (
    "When you have finished, reply with a single JSON object and nothing else: "
    '{"kind": "report", "payload": {"summary": "<what you did>"}} if the work is '
    'done, or {"kind": "blocked", "payload": {"reason": "<what stops you>"}} if '
    "you cannot proceed."
)


def parse_output(content: str) -> tuple[RecordKind, dict[str, Any]]:
    """Return the record kind and validated payload, or raise OutputValidationError."""
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise OutputValidationError("final output is not valid JSON") from exc
    try:
        jsonschema.validate(instance=parsed, schema=AGENT_OUTPUT_SCHEMA)
    except jsonschema.exceptions.ValidationError as exc:
        raise OutputValidationError(
            f"final output does not match the record schema: {exc.message}"
        ) from exc
    kind = RecordKind(parsed["kind"])
    try:
        return kind, validate_payload(kind, parsed["payload"])
    except ValueError as exc:  # same rules as the record write path
        raise OutputValidationError(str(exc)) from exc
