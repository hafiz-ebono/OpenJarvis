"""Work Assistant tasks: upstream ``agent_tasks`` rows of one managed agent.

``progress`` keeps ``project`` (may be empty) and ``due`` (``YYYY-MM-DD``);
other keys survive updates.
"""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from datetime import date
from typing import Any, Iterator, Literal, Optional, TypeVar, get_args

from openjarvis.agents.manager import AgentManager
from openjarvis.core.paths import get_config_dir
from openjarvis.work import activity
from openjarvis.work.policy import work_mode

AGENT_NAME = "Work Assistant"
STATUSES = ("pending", "active", "waiting", "completed")
T = TypeVar("T")
Who = Literal["user", "assistant", "system"]
# ponytail: per-process lock; across processes "oldest wins" heals duplicates.
_LOCK = threading.Lock()


class TaskError(ValueError):
    """A task change the work assistant refuses."""


@contextmanager
def open_manager(config: Any = None) -> Iterator[AgentManager]:
    if config is None:
        from openjarvis.core.config import load_config

        config = load_config()
    path = config.agent_manager.db_path or str(get_config_dir() / "agents.db")
    manager = AgentManager(path)
    try:
        yield manager
    finally:
        manager.close()


def _find_agent(manager: AgentManager) -> Optional[str]:
    agents = [a for a in manager.list_agents() if a["name"] == AGENT_NAME]
    return min(agents, key=lambda a: a["created_at"])["id"] if agents else None


def work_agent_id(manager: AgentManager) -> str:
    """The oldest non-archived "Work Assistant" agent, created if missing."""
    with _LOCK:
        found = _find_agent(manager)
        if found:
            return found
        return manager.create_agent(AGENT_NAME, config={"schedule_type": "manual"})[
            "id"
        ]


def _check_status(status: Optional[str]) -> None:
    if status is not None and status not in STATUSES:
        raise TaskError(f"Unknown status {status!r}; use one of {', '.join(STATUSES)}")


def _check_due(due: Optional[str]) -> None:
    if not due:
        return
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
            raise ValueError
        date.fromisoformat(due)
    except (TypeError, ValueError):
        raise TaskError(f"Due date {due!r} must be YYYY-MM-DD") from None


def _check_who(who: str) -> None:
    if who not in get_args(Who):
        raise TaskError(f"Unknown actor {who!r}")


def _clean(description: str) -> str:
    text = (description or "").strip()
    if not text:
        raise TaskError("A task needs a description")
    return text


def list_tasks(
    manager: AgentManager,
    *,
    status: Optional[str] = None,
    project: Optional[str] = None,
) -> list[dict]:
    _check_status(status)
    found = manager.list_tasks(work_agent_id(manager), status=status)
    if project is not None:
        found = [t for t in found if t["progress"].get("project", "") == project]
    return found


def add_task(
    manager: AgentManager,
    description: str,
    *,
    project: str = "",
    due: Optional[str] = None,
    who: Who = "assistant",
) -> dict:
    _check_who(who)
    text = _clean(description)
    _check_due(due)
    progress = {"project": project}
    if due:
        progress["due"] = due
    task = manager.create_task(work_agent_id(manager), text)
    task = manager.update_task(task["id"], progress=progress)
    activity.log(who, "task", f"Added task: {text}")
    return task


def update_task(
    manager: AgentManager,
    task_id: str,
    *,
    status: Optional[str] = None,
    description: Optional[str] = None,
    project: Optional[str] = None,
    due: Optional[str] = None,
    who: Who = "assistant",
) -> dict:
    """Change a Work Assistant task. ``due=""`` clears the due date."""
    _check_who(who)
    _check_status(status)
    _check_due(due)
    task = next((t for t in list_tasks(manager) if t["id"] == task_id), None)
    if task is None:
        raise TaskError(f"No work task {task_id!r}")
    changes: dict[str, Any] = {}
    if description is not None and _clean(description) != task["description"]:
        changes["description"] = _clean(description)
    if status is not None and status != task["status"]:
        changes["status"] = status
    progress = dict(task["progress"])
    if project is not None:
        progress["project"] = project
    if due == "":
        progress.pop("due", None)
    elif due is not None:
        progress["due"] = due
    if progress != task["progress"]:
        changes["progress"] = progress
    if not changes:
        return task
    task = manager.update_task(task_id, **changes)
    activity.log(who, "task", f"Changed task: {task['description']}")
    return task


def task_event(manager: AgentManager, agent_id: str, task: T, action: str) -> T:
    """Upstream task-route hook: log a person's change to a Work Assistant task.

    ``task`` is the route's result (a task dict, or ``None``), or for a delete
    the task id, read here before the row goes. Returned unchanged.
    """
    if task is None or not work_mode():
        return task
    owner = _find_agent(manager)  # never creates the agent from a hook
    if owner is None:
        return task
    if isinstance(task, str):
        row = next((t for t in manager.list_tasks(owner) if t["id"] == task), None)
    elif isinstance(task, dict) and task.get("agent_id") == owner:
        row = task
    else:
        row = None
    if row is not None:
        activity.log(
            "user", "task", f"{action.capitalize()} task: {row['description']}"
        )
    return task
