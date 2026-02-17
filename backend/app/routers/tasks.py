from fastapi import APIRouter, HTTPException
from typing import Dict
from ..models import Task, TaskCreate, TaskAssign, AgentStatus
from .. import config, agent_manager

router = APIRouter()

_tasks: Dict[str, Task] = {}


@router.get("")
async def list_tasks() -> list[Task]:
    return list(_tasks.values())


@router.post("", status_code=201)
async def create_task(body: TaskCreate) -> Task:
    task = Task(prompt=body.prompt, project_id=body.project_id)
    _tasks[task.id] = task
    return task


@router.post("/{task_id}/assign")
async def assign_task(task_id: str, body: TaskAssign) -> AgentStatus:
    task = _tasks.get(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    if task.status == "running":
        raise HTTPException(409, "Task already running")

    project_id = body.project_id or task.project_id
    if not project_id:
        raise HTTPException(400, "No project specified")

    projects = config.get_projects()
    project = next((p for p in projects if p["id"] == project_id), None)
    if not project:
        raise HTTPException(404, "Project not found")

    tools = body.allowed_tools or config.get_default_tools()
    state = await agent_manager.spawn_agent(
        project_path=project["path"],
        prompt=task.prompt,
        allowed_tools=tools,
        task_id=task_id,
        project_id=project_id,
    )

    task.status = "running"
    task.agent_id = state.id
    task.project_id = project_id

    from .agents import _state_to_status
    return _state_to_status(state)


@router.delete("/{task_id}")
async def delete_task(task_id: str):
    task = _tasks.get(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    if task.status == "running":
        raise HTTPException(409, "Cannot delete a running task")
    del _tasks[task_id]
    return {"ok": True}
