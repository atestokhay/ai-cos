"""The final output of a run, validated as data before it can become a record
(architecture §5: model output is data to be validated, not a control command).

An authoring run (a specialist doing a task) may produce a Report or Blocked.
A review run (a manager reviewing a task) may produce only a ReviewResult.
"""

import json
from enum import StrEnum
from typing import Any

import jsonschema
import jsonschema.exceptions

from core.agent_engine.domain.exceptions import OutputValidationError
from core.contracts.records import (
    BlockedPayload,
    RecordKind,
    ReportPayload,
    ReviewResultPayload,
    validate_payload,
)


class RunMode(StrEnum):
    AUTHORING = "authoring"
    REVIEW = "review"


_PAYLOAD_MODELS = {
    RunMode.AUTHORING: {RecordKind.REPORT: ReportPayload, RecordKind.BLOCKED: BlockedPayload},
    RunMode.REVIEW: {RecordKind.REVIEW_RESULT: ReviewResultPayload},
}

# Kinds an authoring run may produce (kept for callers of the Group 4 API).
ALLOWED_OUTPUT_KINDS = tuple(_PAYLOAD_MODELS[RunMode.AUTHORING])


def allowed_kinds(mode: RunMode) -> tuple[RecordKind, ...]:
    return tuple(_PAYLOAD_MODELS[mode])


def output_schema(mode: RunMode) -> dict[str, Any]:
    # Pydantic puts shared definitions (enums) under "$defs" with references
    # relative to the document root, so they are lifted to the root here.
    definitions: dict[str, Any] = {}
    variants = []
    for kind, model in _PAYLOAD_MODELS[mode].items():
        payload = model.model_json_schema()
        definitions.update(payload.pop("$defs", {}))
        variants.append(
            {
                "type": "object",
                "properties": {"kind": {"const": kind.value}, "payload": payload},
                "required": ["kind", "payload"],
                "additionalProperties": False,
            }
        )
    schema: dict[str, Any] = {"oneOf": variants}
    if definitions:
        schema["$defs"] = definitions
    return schema


AGENT_OUTPUT_SCHEMA = output_schema(RunMode.AUTHORING)

OUTPUT_INSTRUCTIONS = (
    "When you have finished, reply with a single JSON object and nothing else: "
    '{"kind": "report", "payload": {"summary": "<what you did>", "deliverable": '
    '"<the work product itself, as Markdown, if it is text>"}} if the work is done, '
    'or {"kind": "blocked", "payload": {"reason": "<what stops you>"}} if you cannot '
    "proceed. A summary is not proof of work: put the actual result in deliverable."
)

REVIEW_INSTRUCTIONS = (
    "You are reviewing work done by someone else. Judge it only against the task's "
    "acceptance criteria and the deliverable recorded for it; the author's own claims "
    "are not evidence. Reply with a single JSON object and nothing else: "
    '{"kind": "review_result", "payload": {"decision": "approved", "comments": "<why>"}} '
    'or {"kind": "review_result", "payload": {"decision": "changes_requested", '
    '"comments": "<the specific changes required>"}}.'
)


def instructions_for(mode: RunMode) -> str:
    return OUTPUT_INSTRUCTIONS if mode is RunMode.AUTHORING else REVIEW_INSTRUCTIONS


def _strip_fence(content: str) -> str:
    """Models often wrap JSON in a Markdown code fence; accept exactly that."""
    stripped = content.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        inner = stripped[3:-3]
        newline = inner.find("\n")
        return inner[newline + 1:] if newline != -1 else inner
    return stripped


def parse_output(
    content: str, mode: RunMode = RunMode.AUTHORING
) -> tuple[RecordKind, dict[str, Any]]:
    """Return the record kind and validated payload, or raise OutputValidationError."""
    try:
        parsed = json.loads(_strip_fence(content))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise OutputValidationError("final output is not valid JSON") from exc
    try:
        jsonschema.validate(instance=parsed, schema=output_schema(mode))
    except jsonschema.exceptions.ValidationError as exc:
        raise OutputValidationError(
            f"final output does not match the record schema: {exc.message}"
        ) from exc
    kind = RecordKind(parsed["kind"])
    try:
        return kind, validate_payload(kind, parsed["payload"])
    except ValueError as exc:  # same rules as the record write path
        raise OutputValidationError(str(exc)) from exc
