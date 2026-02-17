from pydantic import BaseModel, Field
from typing import Optional, Literal, List
from uuid import uuid4
from datetime import datetime, timezone


# ── Projects ──────────────────────────────────────────────

class Project(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:8])
    path: str
    name: str
    added_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class ProjectCreate(BaseModel):
    path: str
    name: Optional[str] = None


# ── Tasks ─────────────────────────────────────────────────

class Task(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:8])
    prompt: str
    project_id: Optional[str] = None
    agent_id: Optional[str] = None
    status: Literal["pending", "running", "done", "error"] = "pending"
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class TaskCreate(BaseModel):
    prompt: str
    project_id: Optional[str] = None


class TaskAssign(BaseModel):
    project_id: Optional[str] = None
    allowed_tools: Optional[str] = None


# ── Agents ────────────────────────────────────────────────

class AgentStatus(BaseModel):
    id: str
    task_id: Optional[str] = None
    project_path: str
    prompt: str
    status: Literal["running", "done", "error"] = "running"
    pid: Optional[int] = None
    started_at: str
    finished_at: Optional[str] = None
    exit_code: Optional[int] = None
    output_lines: int = 0
    snapshot_ids: List[str] = []
    project_id: Optional[str] = None


class AgentDetail(AgentStatus):
    output_buffer: List[dict] = []


class SpawnRequest(BaseModel):
    project_id: str
    prompt: str
    allowed_tools: Optional[str] = None


# ── Plans ────────────────────────────────────────────────

class PlanTask(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:8])
    prompt: str
    role: Literal["worker", "reviewer"] = "worker"
    depends_on: List[str] = []
    snapshot_ids: List[str] = []
    status: Literal["pending", "running", "done", "error"] = "pending"
    agent_id: Optional[str] = None
    result: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class Plan(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:8])
    name: str
    objective: str
    project_id: str
    snapshot_ids: List[str] = []
    status: Literal["draft", "running", "done", "error"] = "draft"
    tasks: List[PlanTask] = []
    planner_agent_id: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class PlanCreate(BaseModel):
    name: str
    objective: str
    project_id: str


class PlanTaskCreate(BaseModel):
    prompt: str
    role: Literal["worker", "reviewer"] = "worker"
    depends_on: List[str] = []
    snapshot_ids: List[str] = []


# ── Context Snapshots ────────────────────────────────────

class ContextSnapshot(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex[:8])
    project_id: str
    name: str
    focus: str = ""
    content: str = ""
    status: Literal["pending", "building", "ready", "error"] = "pending"
    agent_id: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: Optional[str] = None


class ContextSnapshotCreate(BaseModel):
    project_id: str
    name: str
    focus: str = ""
