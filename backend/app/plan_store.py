import json
from pathlib import Path
from typing import Dict, Optional, List

PLANS_PATH = Path(__file__).resolve().parent.parent.parent / "plans.json"

_plans: Dict[str, dict] = {}


def load_plans():
    global _plans
    if PLANS_PATH.exists():
        with open(PLANS_PATH, "r") as f:
            _plans = json.load(f)
    else:
        _plans = {}
        save_plans()
    # Any task/plan stuck as "running" when the server starts is dead
    dirty = False
    for plan in _plans.values():
        if plan.get("planner_agent_id"):
            plan["planner_agent_id"] = None
            dirty = True
        for task in plan.get("tasks", []):
            if task.get("status") == "running":
                task["status"] = "error"
                task["result"] = "(agent died — server restarted while task was running)"
                dirty = True
        # Recompute plan status
        statuses = [t["status"] for t in plan.get("tasks", [])]
        if statuses:
            if plan.get("status") == "running":
                if all(s == "done" for s in statuses):
                    plan["status"] = "done"
                elif any(s == "error" for s in statuses) and not any(s == "running" for s in statuses):
                    plan["status"] = "error"
                    dirty = True
    if dirty:
        save_plans()


def save_plans():
    with open(PLANS_PATH, "w") as f:
        json.dump(_plans, f, indent=2)


def _reconcile_plan(plan: dict) -> bool:
    """Check running tasks against live agents. Returns True if anything changed."""
    from . import agent_manager
    dirty = False
    for task in plan.get("tasks", []):
        if task.get("status") != "running":
            continue
        agent_id = task.get("agent_id")
        if not agent_id:
            task["status"] = "error"
            task["result"] = "(no agent assigned)"
            dirty = True
            continue
        agent = agent_manager.get_agent(agent_id)
        if not agent:
            # Agent not in memory — it's gone
            task["status"] = "error"
            task["result"] = "(agent lost — process no longer tracked)"
            dirty = True
        elif agent.status in ("done", "error"):
            # Agent finished but task wasn't updated (orchestrator callback missed)
            task["status"] = agent.status
            if not task.get("result"):
                task["result"] = "(agent finished but result not captured)"
            dirty = True
    if dirty:
        # Recompute plan status
        statuses = [t["status"] for t in plan.get("tasks", [])]
        if plan.get("status") == "running" and statuses:
            if all(s == "done" for s in statuses):
                plan["status"] = "done"
            elif any(s == "error" for s in statuses) and not any(s == "running" for s in statuses):
                plan["status"] = "error"
        save_plans()
    return dirty


def get_plan(plan_id: str) -> Optional[dict]:
    plan = _plans.get(plan_id)
    if plan:
        _reconcile_plan(plan)
    return plan


def get_all_plans() -> List[dict]:
    for plan in _plans.values():
        _reconcile_plan(plan)
    return list(_plans.values())


def get_plans_for_project(project_id: str) -> List[dict]:
    results = []
    for plan in _plans.values():
        if plan.get("project_id") == project_id:
            _reconcile_plan(plan)
            results.append(plan)
    return results


def upsert_plan(plan: dict):
    _plans[plan["id"]] = plan
    save_plans()


def delete_plan(plan_id: str) -> bool:
    if plan_id in _plans:
        del _plans[plan_id]
        save_plans()
        return True
    return False
