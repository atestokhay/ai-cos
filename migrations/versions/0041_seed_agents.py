"""Seed the starting agent definitions and department managers.

Revision ID: 0041
Revises: 0040
"""

from alembic import op

revision: str = "0041"
down_revision: str | None = "0040"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # One Orchestrator, and for each department a Manager and a Specialist, each
    # with one active version. These are starting definitions; changing them is
    # an L2 change and has no flow yet (ADR-0007), so they are replaced by a
    # later migration, not edited in place.
    #
    # Tiers: the seeded `reason` model cannot call tools, so only the `fast`
    # specialists request a tool.
    op.execute("""
        INSERT INTO agent (id, role, department) VALUES
            ('00000000-0000-7000-8000-0000000000a0', 'orchestrator', 'orchestrator')
        ON CONFLICT (id) DO NOTHING
    """)
    op.execute("""
        INSERT INTO agent_version (id, agent_id, instructions, tier, status)
        VALUES (
            '00000000-0000-7000-8000-0000000001a0',
            '00000000-0000-7000-8000-0000000000a0',
            'You are the Orchestrator of a company run by its founder. You turn the '
            'founder''s specification into requirements and a task plan. You never add '
            'requirements the founder did not state: anything not quoted from the '
            'specification is an assumption, and anything unclear is a clarification '
            'question for the founder.',
            'reason', 'active'
        )
        ON CONFLICT (id) DO NOTHING
    """)
    departments = [
        ("engineering", "Engineering", "1"),
        ("cybersecurity", "Cybersecurity", "2"),
        ("creative_design", "Creative & Design", "3"),
        ("business", "Business", "4"),
        ("marketing", "Marketing", "5"),
    ]
    for key, name, n in departments:
        manager = f"00000000-0000-7000-8000-0000000000b{n}"
        specialist = f"00000000-0000-7000-8000-0000000000c{n}"
        op.execute(
            f"INSERT INTO agent (id, role, department) VALUES "
            f"('{manager}', 'manager', '{key}') ON CONFLICT (id) DO NOTHING"
        )
        op.execute(
            f"INSERT INTO agent (id, role, department, manager) VALUES "
            f"('{specialist}', 'specialist', '{key}', '{manager}') ON CONFLICT (id) DO NOTHING"
        )
        op.execute(
            f"INSERT INTO agent_version (id, agent_id, instructions, tier, status) VALUES ("
            f"'00000000-0000-7000-8000-0000000001b{n}', '{manager}', "
            f"'You are the {name} Manager. You review the work of your specialists against "
            f"the task''s acceptance criteria and the evidence recorded for it. Approve only "
            f"work that meets the criteria; otherwise request specific changes.', "
            f"'reason', 'active') ON CONFLICT (id) DO NOTHING"
        )
        op.execute(
            f"INSERT INTO agent_version "
            f"(id, agent_id, instructions, requested_tools, tier, status) VALUES ("
            f"'00000000-0000-7000-8000-0000000001c{n}', '{specialist}', "
            f"'You are a {name} specialist. You do exactly the task you are assigned, "
            f"within its acceptance criteria, and report what you produced. If you cannot "
            f"proceed, say what blocks you.', "
            f"ARRAY['read_task_history'], 'fast', 'active') ON CONFLICT (id) DO NOTHING"
        )
        op.execute(
            f"UPDATE department SET manager_agent_id = '{manager}' WHERE key = '{key}'"
        )


def downgrade() -> None:
    # Agent definitions are immutable history: a seeded definition that a job
    # or a task already references stays; only unused ones are removed. The
    # upgrade skips rows that are still present.
    op.execute("UPDATE department SET manager_agent_id = NULL")
    op.execute(
        "DELETE FROM agent_version v WHERE v.id::text LIKE '00000000-0000-7000-8000-0000000001%' "
        "AND NOT EXISTS (SELECT 1 FROM job j WHERE j.pinned_agent_version = v.id)"
    )
    op.execute(
        "DELETE FROM agent a WHERE a.id::text LIKE '00000000-0000-7000-8000-0000000000%' "
        "AND NOT EXISTS (SELECT 1 FROM agent_version v WHERE v.agent_id = a.id) "
        "AND NOT EXISTS (SELECT 1 FROM task t WHERE t.owner_agent_id = a.id) "
        "AND NOT EXISTS (SELECT 1 FROM agent s WHERE s.manager = a.id::text)"
    )
