import os
from fastapi import APIRouter, HTTPException
from ..models import Project, ProjectCreate
from .. import config

router = APIRouter()


@router.get("")
async def list_projects() -> list[Project]:
    return [Project(**p) for p in config.get_projects()]


@router.post("", status_code=201)
async def add_project(body: ProjectCreate) -> Project:
    path = os.path.normpath(body.path)
    if not os.path.isdir(path):
        raise HTTPException(400, f"Directory does not exist: {path}")
    # Check for duplicate paths
    for p in config.get_projects():
        if os.path.normpath(p["path"]) == path:
            raise HTTPException(409, f"Project already added: {path}")
    name = body.name or os.path.basename(path)
    project = Project(path=path, name=name)
    config.add_project(project.model_dump())
    return project


@router.delete("/{project_id}")
async def delete_project(project_id: str):
    if not config.remove_project(project_id):
        raise HTTPException(404, "Project not found")
    if config.get_last_project_id() == project_id:
        config.set_last_project_id(None)
    return {"ok": True}


@router.get("/last")
async def get_last_project():
    return {"last_project_id": config.get_last_project_id()}


@router.put("/last/{project_id}")
async def set_last_project(project_id: str):
    projects = config.get_projects()
    if not any(p["id"] == project_id for p in projects):
        raise HTTPException(404, "Project not found")
    config.set_last_project_id(project_id)
    return {"ok": True}
