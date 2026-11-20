"""Specification analysis output and the plan the founder approves.

The Orchestrator's analysis run returns a JSON document. It is data: it is
validated here and turned into requirements, clarifications and a plan only if
it passes (architecture §5). Rules from business-rules §2 and §7:

- a requirement's quote must appear verbatim in the founder's specification;
  otherwise the requirement is stored as an `assumption` and flagged for the
  founder's approval;
- ambiguity becomes a clarification question, never a guess;
- every planned task links to at least one requirement;
- tasks go to the active departments only.
"""

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

import jsonschema
import jsonschema.exceptions

ACTIVE_DEPARTMENTS = ("engineering", "cybersecurity", "creative_design", "business", "marketing")

# Hard limits keep a plan reviewable on a phone.
MAX_REQUIREMENTS = 60
MAX_TASKS = 40
MAX_CLARIFICATIONS = 15

ANALYSIS_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["requirements", "clarifications", "brief", "tasks", "estimates"],
    "properties": {
        "requirements": {
            "type": "array",
            "maxItems": MAX_REQUIREMENTS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["key", "text", "quote"],
                "properties": {
                    "key": {"type": "string", "pattern": "^R[0-9]{1,3}$"},
                    "text": {"type": "string", "minLength": 1, "maxLength": 1000},
                    "quote": {"type": "string", "maxLength": 2000},
                },
            },
        },
        "clarifications": {
            "type": "array",
            "maxItems": MAX_CLARIFICATIONS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["question", "blocking"],
                "properties": {
                    "question": {"type": "string", "minLength": 1, "maxLength": 1000},
                    "blocking": {"type": "boolean"},
                },
            },
        },
        "brief": {
            "type": "object",
            "additionalProperties": False,
            "required": ["goal", "in_scope", "out_of_scope", "constraints"],
            "properties": {
                "goal": {"type": "string", "maxLength": 2000},
                "in_scope": {"type": "array", "items": {"type": "string", "maxLength": 500}},
                "out_of_scope": {"type": "array", "items": {"type": "string", "maxLength": 500}},
                "constraints": {"type": "array", "items": {"type": "string", "maxLength": 500}},
            },
        },
        "tasks": {
            "type": "array",
            "maxItems": MAX_TASKS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "key", "title", "department", "acceptance_criteria", "requirements",
                    "depends_on",
                ],
                "properties": {
                    "key": {"type": "string", "pattern": "^T[0-9]{1,3}$"},
                    "title": {"type": "string", "minLength": 1, "maxLength": 200},
                    "department": {"enum": list(ACTIVE_DEPARTMENTS)},
                    "acceptance_criteria": {"type": "string", "minLength": 1, "maxLength": 3000},
                    "requirements": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "pattern": "^R[0-9]{1,3}$"},
                    },
                    "depends_on": {
                        "type": "array",
                        "items": {"type": "string", "pattern": "^T[0-9]{1,3}$"},
                    },
                },
            },
        },
        "estimates": {
            "type": "object",
            "additionalProperties": False,
            "required": ["budget_usd", "notes"],
            "properties": {
                "budget_usd": {"type": ["number", "null"], "minimum": 0},
                "notes": {"type": "string", "maxLength": 2000},
            },
        },
    },
}

ANALYSIS_INSTRUCTIONS = (
    "Analyse the founder's specification below. Reply with one JSON object and nothing "
    "else, with exactly these fields:\n"
    '- "requirements": [{"key": "R1", "text": "<requirement>", "quote": "<the exact words '
    'from the specification it comes from, copied verbatim, or \\"\\" if none>"}]\n'
    '- "clarifications": [{"question": "<question for the founder>", "blocking": true|false}]'
    " — ask instead of guessing; blocking questions stop the plan until answered\n"
    '- "brief": {"goal": "...", "in_scope": [...], "out_of_scope": [...], "constraints": [...]}\n'
    '- "tasks": [{"key": "T1", "title": "...", "department": one of '
    + ", ".join(f'"{d}"' for d in ACTIVE_DEPARTMENTS)
    + ', "acceptance_criteria": "<checkable criteria>", "requirements": ["R1"], '
    '"depends_on": ["T0"]}] — empty if any clarification is blocking\n'
    '- "estimates": {"budget_usd": <model spend estimate in USD or null>, "notes": "..."}\n'
    "Never add a requirement the founder did not state: a requirement without a verbatim "
    "quote is an assumption the founder must approve. Every task needs at least one "
    "requirement. Do not plan work that needs code execution, publishing, payments or "
    "external accounts; those are founder actions."
)


class AnalysisValidationError(ValueError):
    """The analysis output is not a valid plan. Nothing is stored."""


@dataclass(frozen=True)
class RequirementDraft:
    key: str
    text: str
    quote: str | None
    anchor: int | None

    @property
    def is_assumption(self) -> bool:
        return self.quote is None


@dataclass(frozen=True)
class ClarificationDraft:
    question: str
    blocking: bool


@dataclass(frozen=True)
class TaskDraft:
    key: str
    title: str
    department: str
    acceptance_criteria: str
    requirement_keys: tuple[str, ...]
    depends_on: tuple[str, ...]


@dataclass(frozen=True)
class Analysis:
    requirements: tuple[RequirementDraft, ...]
    clarifications: tuple[ClarificationDraft, ...]
    brief: dict[str, Any]
    tasks: tuple[TaskDraft, ...]
    budget_usd: Decimal | None
    notes: str
    blocking: bool = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "blocking", any(c.blocking for c in self.clarifications))


def anchor_quote(spec_text: str, quote: str) -> int | None:
    """Offset of the quote in the specification, or None. Verbatim only:
    surrounding whitespace is ignored, nothing else is."""
    needle = quote.strip()
    if not needle:
        return None
    index = spec_text.find(needle)
    return None if index < 0 else index


def strip_code_fence(content: str) -> str:
    stripped = content.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        inner = stripped[3:-3]
        newline = inner.find("\n")
        return inner[newline + 1:] if newline != -1 else inner
    return stripped


def _has_cycle(tasks: tuple[TaskDraft, ...]) -> bool:
    graph = {t.key: set(t.depends_on) for t in tasks}
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(key: str) -> bool:
        if key in done:
            return False
        if key in visiting:
            return True
        visiting.add(key)
        if any(visit(dep) for dep in graph.get(key, ())):
            return True
        visiting.discard(key)
        done.add(key)
        return False

    return any(visit(k) for k in graph)


def parse_analysis(content: str, spec_text: str) -> Analysis:
    try:
        data = json.loads(strip_code_fence(content))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise AnalysisValidationError("the analysis is not valid JSON") from exc
    try:
        jsonschema.validate(instance=data, schema=ANALYSIS_OUTPUT_SCHEMA)
    except jsonschema.exceptions.ValidationError as exc:
        raise AnalysisValidationError(f"the analysis does not match the schema: {exc.message}") from exc

    requirements = []
    for item in data["requirements"]:
        anchor = anchor_quote(spec_text, item["quote"])
        requirements.append(
            RequirementDraft(
                key=item["key"],
                text=item["text"].strip(),
                quote=item["quote"].strip() if anchor is not None else None,
                anchor=anchor,
            )
        )
    keys = [r.key for r in requirements]
    if len(set(keys)) != len(keys):
        raise AnalysisValidationError("requirement keys are not unique")

    tasks = tuple(
        TaskDraft(
            key=t["key"],
            title=t["title"].strip(),
            department=t["department"],
            acceptance_criteria=t["acceptance_criteria"].strip(),
            requirement_keys=tuple(dict.fromkeys(t["requirements"])),
            depends_on=tuple(dict.fromkeys(t["depends_on"])),
        )
        for t in data["tasks"]
    )
    task_keys = [t.key for t in tasks]
    if len(set(task_keys)) != len(task_keys):
        raise AnalysisValidationError("task keys are not unique")
    known_requirements = set(keys)
    known_tasks = set(task_keys)
    for task in tasks:
        missing = set(task.requirement_keys) - known_requirements
        if missing:
            raise AnalysisValidationError(f"task {task.key} cites unknown requirements {sorted(missing)}")
        unknown = set(task.depends_on) - known_tasks
        if unknown or task.key in task.depends_on:
            raise AnalysisValidationError(f"task {task.key} has invalid dependencies")
    if _has_cycle(tasks):
        raise AnalysisValidationError("the task dependencies form a cycle")

    clarifications = tuple(
        ClarificationDraft(question=c["question"].strip(), blocking=c["blocking"])
        for c in data["clarifications"]
    )
    blocking = any(c.blocking for c in clarifications)
    if not blocking and not tasks:
        raise AnalysisValidationError("a plan without blocking questions needs at least one task")
    if not blocking and not requirements:
        raise AnalysisValidationError("a plan needs at least one requirement")

    budget = data["estimates"]["budget_usd"]
    try:
        budget_usd = None if budget is None else Decimal(str(budget)).quantize(Decimal("0.00000001"))
    except InvalidOperation as exc:
        raise AnalysisValidationError("the budget estimate is not a number") from exc
    return Analysis(
        requirements=tuple(requirements),
        clarifications=clarifications,
        brief=data["brief"],
        tasks=() if blocking else tasks,
        budget_usd=budget_usd,
        notes=data["estimates"]["notes"],
    )


def spec_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def plan_approval_payload(
    *,
    plan_id: str,
    project_id: str,
    project_name: str,
    spec_version_id: str,
    spec_version_hash: str,
    task_graph: dict[str, Any],
    budget_envelope: Decimal | None,
) -> dict[str, Any]:
    """The canonical payload of the founder's single L3 decision on brief,
    plan and spending cap (business-rules §7 step 8). Built only from stored
    rows, so opening and consuming the approval produce the same hash."""
    return {
        "action": "approve_plan",
        "plan_id": plan_id,
        "project_id": project_id,
        "project_name": project_name,
        "spec_version_id": spec_version_id,
        "spec_hash": spec_version_hash,
        "brief": task_graph.get("brief", {}),
        "requirements": task_graph.get("requirements", []),
        "tasks": task_graph.get("tasks", []),
        "budget_envelope": None if budget_envelope is None else format(budget_envelope, "f"),
    }


def render_plan(analysis: Analysis, spec_number: int) -> str:
    """The plan as Markdown: the analysis run's deliverable."""
    lines = [f"# Plan for specification v{spec_number}", "", "## Brief", "",
             f"**Goal:** {analysis.brief.get('goal', '')}"]
    for title, key in (("In scope", "in_scope"), ("Out of scope", "out_of_scope"),
                       ("Constraints", "constraints")):
        items = analysis.brief.get(key) or []
        if items:
            lines += ["", f"**{title}:**"] + [f"- {i}" for i in items]
    lines += ["", "## Requirements", ""]
    for r in analysis.requirements:
        flag = " _(assumption — needs founder approval)_" if r.is_assumption else ""
        lines.append(f"- **{r.key}** {r.text}{flag}")
        if r.quote:
            lines.append(f"  > {r.quote}")
    lines += ["", "## Tasks", ""]
    for t in analysis.tasks:
        deps = f" (after {', '.join(t.depends_on)})" if t.depends_on else ""
        lines.append(f"- **{t.key} [{t.department}]** {t.title}{deps} — {', '.join(t.requirement_keys)}")
        lines.append(f"  - Acceptance: {t.acceptance_criteria}")
    if analysis.clarifications:
        lines += ["", "## Questions", ""]
        lines += [f"- {'(blocking) ' if c.blocking else ''}{c.question}" for c in analysis.clarifications]
    budget = "not estimated" if analysis.budget_usd is None else f"${analysis.budget_usd}"
    lines += ["", "## Estimates", "", f"- Model budget: {budget}", f"- {analysis.notes}"]
    return "\n".join(lines)
