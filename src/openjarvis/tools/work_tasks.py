"""Work Assistant task tools: list, add and change the tasks the Work page shows.

Thin wrappers over ``openjarvis.work.tasks``. In work mode they are free only
while a person is chatting (``work.free_list.FREE_WHEN_USER_PRESENT``); in an
unattended run each call waits in the approval gate. With work mode off they
refuse and touch nothing.
"""

from __future__ import annotations

import json
from typing import Any

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec

_STATUSES = "pending (to do), active (doing), waiting, completed (done)"
_PROJECT = {"type": "string", "description": "Project name; empty for none"}
_DUE = {"type": "string", "description": "Due date, YYYY-MM-DD"}


class _WorkTaskTool(BaseTool):
    name = ""
    description = ""
    properties: dict[str, dict] = {}
    required: tuple[str, ...] = ()

    def __init__(
        self,
    ) -> None:  # no arguments: the runner rebuilds it from the registry
        pass

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            parameters={
                "type": "object",
                "properties": self.properties,
                "required": list(self.required),
            },
            category="work",
        )

    def _result(self, content: str, success: bool = True) -> ToolResult:
        return ToolResult(tool_name=self.name, content=content, success=success)

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.work import tasks
        from openjarvis.work.policy import work_mode

        if not work_mode():
            return self._result("Work mode only", success=False)
        extra = sorted(set(params) - set(self.properties))
        if extra:
            return self._result(f"Unexpected parameter(s): {', '.join(extra)}", False)
        missing = [k for k in self.required if k not in params]
        if missing:
            return self._result(f"Missing parameter(s): {', '.join(missing)}", False)
        if not all(isinstance(v, str) for v in params.values()):
            return self._result("All parameters must be strings", success=False)
        try:
            with tasks.open_manager() as manager:
                out = self._run(tasks, manager, params)
        except tasks.TaskError as exc:
            return self._result(str(exc), success=False)
        return self._result(json.dumps(out, default=str))

    def _run(self, tasks: Any, manager: Any, params: dict) -> Any:
        raise NotImplementedError


@ToolRegistry.register("work_task_list")
class WorkTaskListTool(_WorkTaskTool):
    tool_id = "work_task_list"
    name = "work_task_list"
    description = "List the Work Assistant's tasks (the Work page's task board)."
    properties = {
        "status": {"type": "string", "description": f"Only this status: {_STATUSES}"},
        "project": {"type": "string", "description": "Only this project"},
    }

    def _run(self, tasks: Any, manager: Any, params: dict) -> Any:
        return tasks.list_tasks(manager, **params)


@ToolRegistry.register("work_task_add")
class WorkTaskAddTool(_WorkTaskTool):
    tool_id = "work_task_add"
    name = "work_task_add"
    description = "Add a task to the Work Assistant's task board (status: to do)."
    properties = {
        "description": {"type": "string", "description": "What needs doing"},
        "project": _PROJECT,
        "due": _DUE,
    }
    required = ("description",)

    def _run(self, tasks: Any, manager: Any, params: dict) -> Any:
        return tasks.add_task(manager, params.pop("description"), **params)


@ToolRegistry.register("work_task_update")
class WorkTaskUpdateTool(_WorkTaskTool):
    tool_id = "work_task_update"
    name = "work_task_update"
    description = (
        "Change a Work Assistant task: status, description, project or due date. "
        "Only the fields given change."
    )
    properties = {
        "task_id": {"type": "string", "description": "Task id from work_task_list"},
        "status": {"type": "string", "description": f"New status: {_STATUSES}"},
        "description": {"type": "string"},
        "project": _PROJECT,
        "due": {"type": "string", "description": 'YYYY-MM-DD; "" clears the date'},
    }
    required = ("task_id",)

    def _run(self, tasks: Any, manager: Any, params: dict) -> Any:
        return tasks.update_task(manager, params.pop("task_id"), **params)
