import logging
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .config import load_config
from .plan_store import load_plans
from .snapshot_store import load_snapshots
from .agent_store import load_agents as load_persisted_agents
from .agent_manager import kill_all, set_broadcast, agent_watchdog
from .ws.handler import broadcast, websocket_endpoint
from .routers import projects, agents, tasks, plans, snapshots

LOG_FILE = Path(__file__).resolve().parent.parent.parent / "orchestrator.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio
    from .orchestrator import plan_watchdog
    load_config()
    load_plans()
    load_snapshots()
    load_persisted_agents()
    set_broadcast(broadcast)
    watchdog = asyncio.create_task(plan_watchdog())
    agent_wd = asyncio.create_task(agent_watchdog())
    yield
    watchdog.cancel()
    agent_wd.cancel()
    await kill_all()


app = FastAPI(title="Claude Orchestrator", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(projects.router, prefix="/api/projects", tags=["projects"])
app.include_router(agents.router, prefix="/api/agents", tags=["agents"])
app.include_router(tasks.router, prefix="/api/tasks", tags=["tasks"])
app.include_router(plans.router, prefix="/api/plans", tags=["plans"])
app.include_router(snapshots.router, prefix="/api/snapshots", tags=["snapshots"])
app.add_api_websocket_route("/ws", websocket_endpoint)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": str(exc)})


@app.get("/api/health")
async def health():
    from .agent_manager import list_agents
    running = sum(1 for a in list_agents() if a.status == "running")
    return {"status": "ok", "agents_running": running}
