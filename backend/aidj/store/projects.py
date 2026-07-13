"""Project repository.

Projects own transition candidates, persisted local plans, and render artifacts.
The table began as a schema stub; this module is now its typed store boundary.
"""

from __future__ import annotations

import json
from typing import Any

from aidj.store import db
from aidj.store.models import LocalSetPlan, Project


def create(
    name: str,
    *,
    intent: str | None = None,
    plan: dict[str, Any] | None = None,
) -> Project:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("project name must be non-empty")
    cur = db.execute(
        "INSERT INTO projects(name, intent, plan_json) VALUES (?, ?, ?)",
        (
            clean_name,
            intent.strip() if isinstance(intent, str) and intent.strip() else None,
            json.dumps(plan) if plan is not None else None,
        ),
    )
    project = get(int(cur.lastrowid))
    if project is None:  # pragma: no cover - just inserted
        raise RuntimeError("created project could not be loaded")
    return project


def get(project_id: int) -> Project | None:
    row = db.fetch_one("SELECT * FROM projects WHERE id=?", (project_id,))
    return Project.from_row(row) if row else None


def list_recent(*, limit: int = 100) -> list[Project]:
    rows = db.fetch_all(
        "SELECT * FROM projects ORDER BY updated_at DESC, id DESC LIMIT ?",
        (limit,),
    )
    return [Project.from_row(r) for r in rows]


def save_plan(project_id: int, plan: LocalSetPlan) -> Project | None:
    """Persist a canonical local plan and advance the project's update clock."""
    if plan.project_id != project_id:
        raise ValueError("plan project_id does not match the project being updated")
    validated = LocalSetPlan.model_validate(plan.model_dump())
    cur = db.execute(
        "UPDATE projects SET plan_json=?, updated_at=datetime('now') WHERE id=?",
        (validated.model_dump_json(), project_id),
    )
    if cur.rowcount == 0:
        return None
    return get(project_id)


def clear_plan(project_id: int) -> Project | None:
    cur = db.execute(
        "UPDATE projects SET plan_json=NULL, updated_at=datetime('now') WHERE id=?",
        (project_id,),
    )
    if cur.rowcount == 0:
        return None
    return get(project_id)


def delete(project_id: int) -> bool:
    cur = db.execute("DELETE FROM projects WHERE id=?", (project_id,))
    return cur.rowcount > 0
