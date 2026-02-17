from fastapi import APIRouter, HTTPException, Query
from typing import Optional
from ..models import Plan, PlanCreate, PlanTask, PlanTaskCreate
from .. import config, plan_store

router = APIRouter()


@router.get("")
async def list_plans(project_id: Optional[str] = Query(None)):
    if project_id is not None:
        return plan_store.get_plans_for_project(project_id)
    return plan_store.get_all_plans()


@router.post("", status_code=201)
async def create_plan(body: PlanCreate):
    projects = config.get_projects()
    if not any(p["id"] == body.project_id for p in projects):
        raise HTTPException(404, "Project not found")
    plan = Plan(name=body.name, objective=body.objective, project_id=body.project_id)
    plan_dict = plan.model_dump()
    plan_store.upsert_plan(plan_dict)
    return plan_dict


@router.get("/{plan_id}")
async def get_plan(plan_id: str):
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")
    return plan


@router.delete("/{plan_id}")
async def delete_plan(plan_id: str):
    if not plan_store.delete_plan(plan_id):
        raise HTTPException(404, "Plan not found")
    return {"ok": True}


@router.post("/{plan_id}/tasks", status_code=201)
async def add_task(plan_id: str, body: PlanTaskCreate):
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")

    # Validate depends_on references
    task_ids = {t["id"] for t in plan["tasks"]}
    for dep in body.depends_on:
        if dep not in task_ids:
            raise HTTPException(400, f"Unknown dependency: {dep}")

    task = PlanTask(prompt=body.prompt, role=body.role, depends_on=body.depends_on, snapshot_ids=body.snapshot_ids)
    plan["tasks"].append(task.model_dump())
    plan_store.upsert_plan(plan)
    return task.model_dump()


@router.put("/{plan_id}/tasks/{task_id}")
async def update_task(plan_id: str, task_id: str, body: dict):
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")
    task = next((t for t in plan["tasks"] if t["id"] == task_id), None)
    if not task:
        raise HTTPException(404, "Task not found")
    if task["status"] == "running":
        raise HTTPException(409, "Cannot update a running task")

    allowed_fields = {"prompt", "role", "depends_on", "snapshot_ids"}
    for k, v in body.items():
        if k in allowed_fields:
            task[k] = v
    plan_store.upsert_plan(plan)
    return task


@router.delete("/{plan_id}/tasks/{task_id}")
async def delete_task(plan_id: str, task_id: str):
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")
    before = len(plan["tasks"])
    plan["tasks"] = [t for t in plan["tasks"] if t["id"] != task_id]
    if len(plan["tasks"]) == before:
        raise HTTPException(404, "Task not found")
    # Remove this task from other tasks' depends_on
    for t in plan["tasks"]:
        if task_id in t.get("depends_on", []):
            t["depends_on"].remove(task_id)
    plan_store.upsert_plan(plan)
    return {"ok": True}


@router.post("/{plan_id}/start")
async def start_plan(plan_id: str):
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")
    if not plan["tasks"]:
        raise HTTPException(400, "Plan has no tasks")
    from .. import orchestrator
    try:
        await orchestrator.start_plan(plan_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return plan_store.get_plan(plan_id)


@router.post("/{plan_id}/tasks/{task_id}/retry")
async def retry_task(plan_id: str, task_id: str):
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")
    task = next((t for t in plan["tasks"] if t["id"] == task_id), None)
    if not task:
        raise HTTPException(404, "Task not found")
    if task["status"] != "error":
        raise HTTPException(400, "Only errored tasks can be retried")

    from .. import orchestrator
    await orchestrator.retry_task(plan, task)
    return plan_store.get_plan(plan_id)


@router.post("/{plan_id}/validate")
async def validate_plan(plan_id: str):
    """Manually trigger validation on a plan — checks if completed work actually runs."""
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")
    from .. import orchestrator
    try:
        agent_id = await orchestrator.validate_plan(plan_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"agent_id": agent_id, "message": "Validation agent spawned"}


@router.post("/{plan_id}/generate")
async def generate_plan_tasks(plan_id: str):
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise HTTPException(404, "Plan not found")

    from .. import orchestrator
    try:
        agent_id = await orchestrator.trigger_generate(plan_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"agent_id": agent_id, "message": "Planner agent spawned"}
