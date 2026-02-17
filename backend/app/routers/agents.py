from fastapi import APIRouter, HTTPException, Query, Request
from typing import Optional
from ..models import AgentStatus, AgentDetail, SpawnRequest
from .. import config, agent_manager, agent_store, plan_store, snapshot_store

router = APIRouter()


def _state_to_status(s) -> AgentStatus:
    return AgentStatus(
        id=s.id,
        task_id=s.task_id,
        project_path=s.project_path,
        prompt=s.prompt,
        status=s.status,
        pid=s.pid,
        started_at=s.started_at,
        finished_at=s.finished_at,
        exit_code=s.exit_code,
        output_lines=len(s.output_buffer),
        snapshot_ids=s.snapshot_ids,
        project_id=s.project_id,
    )


def _dict_to_status(d: dict) -> AgentStatus:
    return AgentStatus(
        id=d["id"],
        task_id=d.get("task_id"),
        project_path=d.get("project_path", ""),
        prompt=d.get("prompt", ""),
        status=d.get("status", "done"),
        pid=d.get("pid"),
        started_at=d.get("started_at", ""),
        finished_at=d.get("finished_at"),
        exit_code=d.get("exit_code"),
        output_lines=len(d.get("output_buffer", [])),
        snapshot_ids=d.get("snapshot_ids", []),
        project_id=d.get("project_id"),
    )


@router.get("")
async def list_agents(project_id: Optional[str] = Query(None)) -> list[AgentStatus]:
    # Live agents take priority
    live = {s.id: _state_to_status(s) for s in agent_manager.list_agents()}
    # Merge in persisted agents not already in live
    for d in agent_store.get_all_persisted():
        if d["id"] not in live:
            live[d["id"]] = _dict_to_status(d)
    results = list(live.values())
    if project_id is not None:
        results = [a for a in results if a.project_id == project_id]
    return results


@router.get("/{agent_id}")
async def get_agent(agent_id: str) -> AgentDetail:
    # Try live first
    state = agent_manager.get_agent(agent_id)
    if state:
        status = _state_to_status(state)
        return AgentDetail(**status.model_dump(), output_buffer=state.output_buffer)
    # Fall back to persisted
    d = agent_store.get_persisted_agent(agent_id)
    if d:
        status = _dict_to_status(d)
        return AgentDetail(**status.model_dump(), output_buffer=d.get("output_buffer", []))
    raise HTTPException(404, "Agent not found")


@router.post("/spawn", status_code=201)
async def spawn_agent(body: SpawnRequest) -> AgentStatus:
    # Resolve project path
    projects = config.get_projects()
    project = next((p for p in projects if p["id"] == body.project_id), None)
    if not project:
        raise HTTPException(404, "Project not found")

    # Auto-inject all ready snapshots for this project
    ready_snaps = [
        s for s in snapshot_store.get_snapshots_for_project(body.project_id)
        if s.get("status") == "ready" and s.get("content")
    ]
    snap_ids = [s["id"] for s in ready_snaps]

    enriched_prompt = body.prompt
    if ready_snaps:
        parts = []
        parts.append("## Context Snapshots (codebase reference)")
        parts.append("The following summaries describe this project. Use them to understand the codebase without re-exploring.")
        parts.append("")
        for snap in ready_snaps:
            parts.append(f"### Snapshot: {snap['name']}")
            parts.append(snap["content"])
            parts.append("")
        parts.append("## Your task:")
        parts.append(body.prompt)
        enriched_prompt = "\n".join(parts)

    tools = body.allowed_tools or config.get_default_tools()
    try:
        state = await agent_manager.spawn_agent(
            project_path=project["path"],
            prompt=enriched_prompt,
            allowed_tools=tools,
            snapshot_ids=snap_ids,
            project_id=body.project_id,
        )
    except Exception as e:
        raise HTTPException(500, f"Failed to spawn agent: {e}")
    return _state_to_status(state)


@router.post("/{agent_id}/retry")
async def retry_agent(agent_id: str):
    """Re-spawn a failed agent with the same prompt and project."""
    # Check live agents first, then persisted
    state = agent_manager.get_agent(agent_id)
    if state:
        if state.status == "running":
            raise HTTPException(409, "Agent is still running")
        prompt = state.prompt
        project_path = state.project_path
        task_id = state.task_id
        pid = state.project_id
    else:
        d = agent_store.get_persisted_agent(agent_id)
        if not d:
            raise HTTPException(404, "Agent not found")
        prompt = d.get("prompt", "")
        project_path = d.get("project_path", "")
        task_id = d.get("task_id")
        pid = d.get("project_id")

    if not prompt or not project_path:
        raise HTTPException(400, "Cannot retry: missing prompt or project path")

    tools = config.get_default_tools()
    try:
        new_state = await agent_manager.spawn_agent(
            project_path=project_path,
            prompt=prompt,
            allowed_tools=tools,
            task_id=task_id,
            project_id=pid,
        )
    except Exception as e:
        raise HTTPException(500, f"Failed to spawn agent: {e}")

    # Update any plan task that pointed to the old agent
    for plan in plan_store.get_all_plans():
        for task in plan.get("tasks", []):
            if task.get("agent_id") == agent_id:
                task["agent_id"] = new_state.id
                task["status"] = "running"
                task["result"] = None
                if plan.get("status") in ("error", "done"):
                    plan["status"] = "running"
                plan_store.upsert_plan(plan)
                break

    # Remove the old agent
    agent_manager.remove_agent(agent_id)

    return _state_to_status(new_state)


@router.post("/{agent_id}/continue")
async def continue_agent(agent_id: str, request: Request):
    """Resume a finished agent's session with a follow-up prompt."""
    body = await request.json()
    prompt = body.get("prompt", "").strip()
    if not prompt:
        raise HTTPException(400, "Prompt is required")

    session_id = agent_manager.get_session_id(agent_id)
    if not session_id:
        raise HTTPException(400, "No session ID found — cannot resume conversation")

    state = agent_manager.get_agent(agent_id)
    if state:
        project_path = state.project_path
        task_id = state.task_id
        pid = state.project_id
    else:
        d = agent_store.get_persisted_agent(agent_id)
        if not d:
            raise HTTPException(404, "Agent not found")
        project_path = d.get("project_path", "")
        task_id = d.get("task_id")
        pid = d.get("project_id")

    if not project_path:
        raise HTTPException(400, "Cannot continue: missing project path")

    tools = config.get_default_tools()
    try:
        new_state = await agent_manager.spawn_agent(
            project_path=project_path,
            prompt=prompt,
            allowed_tools=tools,
            task_id=task_id,
            session_id=session_id,
            project_id=pid,
        )
    except Exception as e:
        raise HTTPException(500, f"Failed to continue agent: {e}")

    # Update plan task if applicable
    for plan in plan_store.get_all_plans():
        for task in plan.get("tasks", []):
            if task.get("agent_id") == agent_id:
                task["agent_id"] = new_state.id
                task["status"] = "running"
                if plan.get("status") in ("done", "error"):
                    plan["status"] = "running"
                plan_store.upsert_plan(plan)
                break

    return _state_to_status(new_state)


@router.get("/{agent_id}/session-id")
async def get_session_id(agent_id: str):
    sid = agent_manager.get_session_id(agent_id)
    if not sid:
        raise HTTPException(404, "No session ID found for this agent")
    return {"session_id": sid}


@router.post("/{agent_id}/kill")
async def kill_agent(agent_id: str):
    if not await agent_manager.kill_agent(agent_id):
        raise HTTPException(404, "Agent not found or not running")
    return {"ok": True}


@router.delete("/{agent_id}")
async def remove_agent(agent_id: str):
    if not agent_manager.remove_agent(agent_id):
        raise HTTPException(404, "Agent not found or still running")
    return {"ok": True}
