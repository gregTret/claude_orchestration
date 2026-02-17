import logging
from fastapi import APIRouter, HTTPException
from datetime import datetime, timezone
from ..models import ContextSnapshot, ContextSnapshotCreate
from .. import config, agent_manager, snapshot_store

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("")
async def list_snapshots(project_id: str = None):
    if project_id:
        return snapshot_store.get_snapshots_for_project(project_id)
    return snapshot_store.get_all_snapshots()


@router.post("", status_code=201)
async def create_snapshot(body: ContextSnapshotCreate):
    projects = config.get_projects()
    if not any(p["id"] == body.project_id for p in projects):
        raise HTTPException(404, "Project not found")
    snapshot = ContextSnapshot(project_id=body.project_id, name=body.name, focus=body.focus)
    snap_dict = snapshot.model_dump()
    snapshot_store.upsert_snapshot(snap_dict)
    return snap_dict


@router.get("/{snapshot_id}")
async def get_snapshot(snapshot_id: str):
    snap = snapshot_store.get_snapshot(snapshot_id)
    if not snap:
        raise HTTPException(404, "Snapshot not found")
    return snap


@router.patch("/{snapshot_id}")
async def update_snapshot(snapshot_id: str, body: dict):
    snap = snapshot_store.get_snapshot(snapshot_id)
    if not snap:
        raise HTTPException(404, "Snapshot not found")
    for key in ("name", "focus"):
        if key in body:
            snap[key] = body[key]
    snap["updated_at"] = datetime.now(timezone.utc).isoformat()
    snapshot_store.upsert_snapshot(snap)
    return snap


@router.delete("/{snapshot_id}")
async def delete_snapshot_endpoint(snapshot_id: str):
    if not snapshot_store.delete_snapshot(snapshot_id):
        raise HTTPException(404, "Snapshot not found")
    return {"ok": True}


@router.post("/{snapshot_id}/build")
async def build_snapshot(snapshot_id: str):
    snap = snapshot_store.get_snapshot(snapshot_id)
    if not snap:
        raise HTTPException(404, "Snapshot not found")
    if snap.get("status") == "building":
        raise HTTPException(409, "Snapshot is already being built")

    project = next((p for p in config.get_projects() if p["id"] == snap["project_id"]), None)
    if not project:
        raise HTTPException(404, "Project not found")

    name = snap.get("name", "").strip()
    focus = snap.get("focus", "").strip()
    logger.info("Building snapshot %s name=%r focus=%r", snapshot_id, name, focus[:200] if focus else "(none)")

    if focus:
        # Explicit focus instructions provided
        builder_prompt = f"""You are a codebase analyst producing a FOCUSED context snapshot called "{name}" for other AI agents.

## Scope: {name}
## Focus Instructions
{focus}

You MUST analyze ONLY the parts of this project described above. IGNORE everything else.

For every file in scope, document:
- Full file path
- Every exported function/class/variable with its signature
- Every import and what it brings in
- How it connects to other in-scope files (calls, imports, data flow)

Also document:
- Data structures, schemas, and type definitions in scope
- Route paths and HTTP methods (if applicable)
- Configuration and dependencies specific to this area

Do NOT mention or describe files outside the focus area. Go deep, not wide.

Respond with ONLY the summary text, no preamble."""
    else:
        # No explicit focus — use the snapshot name to infer scope
        builder_prompt = f"""You are a codebase analyst producing a context snapshot called "{name}" for other AI agents.

The snapshot name "{name}" defines your scope. Analyze ONLY the parts of this project that match that name/topic. For example:
- "Front End" or "Frontend" → only HTML, CSS, JS/TS files in the frontend/client directory
- "Back End" or "Backend" → only server-side code, routes, API logic
- "Database" → only schemas, models, migrations, storage logic
- "Auth" → only authentication/authorization code

If the name clearly implies a specific area, focus ONLY on that area and ignore the rest.
If the name is generic (like "Full Overview"), cover the whole project.

For every file in scope, document:
- Full file path
- Every exported function/class/variable with its signature
- Every import and what it brings in
- How it connects to other in-scope files

Also document:
- Data structures, schemas, and type definitions in scope
- Route paths and HTTP methods (if applicable)
- Patterns and conventions used in this area

Go deep on what's in scope. Do NOT pad with information outside your scope.

Respond with ONLY the summary text, no preamble."""

    state = await agent_manager.spawn_agent(
        project_path=project["path"],
        prompt=builder_prompt,
        allowed_tools="Read,Glob,Grep,Bash",
        project_id=snap["project_id"],
    )

    snap["status"] = "building"
    snap["agent_id"] = state.id
    snap["updated_at"] = datetime.now(timezone.utc).isoformat()
    snapshot_store.upsert_snapshot(snap)

    return {"agent_id": state.id, "message": "Builder agent spawned"}


@router.post("/{snapshot_id}/refresh")
async def refresh_snapshot(snapshot_id: str):
    snap = snapshot_store.get_snapshot(snapshot_id)
    if not snap:
        raise HTTPException(404, "Snapshot not found")
    snap["content"] = ""
    snapshot_store.upsert_snapshot(snap)
    return await build_snapshot(snapshot_id)
