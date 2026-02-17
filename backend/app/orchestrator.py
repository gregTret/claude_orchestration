import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from uuid import uuid4
from typing import Optional, Tuple

from . import plan_store, config, snapshot_store

logger = logging.getLogger(__name__)

# Maps validator agent_id -> (plan_id, reviewer_task_id)
_active_validators: dict = {}

# Maps triage agent_id -> (original_agent_id, project_path, snapshot_ids)
_active_triages: dict = {}

# Set of agent IDs that are internal (planner, validator, triage, builder) — never triage these
_internal_agents: set = set()


async def plan_watchdog():
    """Background task: every 5s, reconcile plan status and spawn ready tasks.

    This catches every edge case — missed callbacks, stale statuses, race
    conditions.  If a plan's status doesn't match its task states, fix it.
    """
    while True:
        await asyncio.sleep(5)
        try:
            for plan in plan_store.get_all_plans():
                if plan.get("status") not in ("running", "error"):
                    continue

                old_status = plan["status"]
                _update_plan_status(plan)
                changed = plan["status"] != old_status

                if plan["status"] == "running":
                    ready = _get_ready_tasks(plan)
                    if ready:
                        logger.info("Watchdog: plan %s has %d ready tasks, spawning", plan["id"], len(ready))
                        await _spawn_ready_tasks(plan)
                        changed = True

                if changed:
                    plan_store.upsert_plan(plan)
                    await _broadcast_plan_update(plan)
        except Exception:
            logger.exception("Plan watchdog error")


def _build_task_prompt(plan: dict, task: dict) -> str:
    """Build enriched prompt with plan context, snapshots, and predecessor results."""
    parts = []
    parts.append(f"## Plan: {plan['name']}")
    parts.append(f"## Objective: {plan['objective']}")
    parts.append("")

    # Inject context snapshots
    task_snap_ids = task.get("snapshot_ids", [])
    if task_snap_ids:
        parts.append("## Context Snapshots (codebase reference)")
        parts.append("The following summaries describe the codebase. Use them to understand the project without re-exploring.")
        parts.append("")
        for sid in task_snap_ids:
            snap = snapshot_store.get_snapshot(sid)
            if snap and snap.get("status") == "ready" and snap.get("content"):
                parts.append(f"### Snapshot: {snap['name']}")
                parts.append(snap["content"])
                parts.append("")

    dep_ids = task.get("depends_on", [])
    if dep_ids:
        task_map = {t["id"]: t for t in plan["tasks"]}
        parts.append("## Results from prerequisite tasks:")
        for dep_id in dep_ids:
            dep = task_map.get(dep_id)
            if dep and dep.get("result"):
                parts.append(f"### Task: {dep['prompt'][:200]}")
                parts.append(dep["result"])
                parts.append("")

    if task.get("role") == "reviewer":
        parts.append("## Your role: REVIEWER")
        parts.append("Review the work done by the preceding tasks. Identify issues, suggest improvements, and provide a summary assessment.")
        parts.append("")
    elif task.get("role") == "plan-update":
        parts.append("## Your role: PLAN UPDATE")
        parts.append("Investigate the codebase and the work done so far. Your findings will be used to generate additional tasks for this plan.")
        parts.append("Be thorough and specific — mention exact file paths, function names, and what needs to change.")
        parts.append("")

    parts.append("## Your task:")
    parts.append(task["prompt"])

    return "\n".join(parts)


def _get_ready_tasks(plan: dict) -> list:
    """Return pending tasks whose dependencies are all done."""
    task_map = {t["id"]: t for t in plan["tasks"]}
    ready = []
    for t in plan["tasks"]:
        if t["status"] != "pending":
            continue
        deps_met = all(
            task_map.get(dep_id, {}).get("status") == "done"
            for dep_id in t.get("depends_on", [])
        )
        if deps_met:
            ready.append(t)
    return ready


def _extract_result(output_buffer: list) -> str:
    """Extract final result text from Claude CLI stream-json output."""
    # 1. Look for the result type line (stream-json final output)
    for line in reversed(output_buffer):
        if isinstance(line, dict) and line.get("type") == "result":
            result = line.get("result", "")
            if isinstance(result, str):
                return result[:50000]
            return str(result)[:50000]
    # 2. Fallback: last assistant text
    for line in reversed(output_buffer):
        if isinstance(line, dict) and line.get("type") == "assistant":
            texts = [
                b.get("text", "")
                for b in (line.get("message", {}).get("content", []))
                if b.get("type") == "text"
            ]
            if texts:
                return "\n".join(texts)[:50000]
    # 3. Fallback: concatenate all raw text lines
    raw_parts = []
    for line in output_buffer:
        if isinstance(line, dict) and line.get("type") == "raw":
            raw_parts.append(line.get("text", ""))
    if raw_parts:
        return "\n".join(raw_parts)[:50000]
    return "(no result captured)"


def _parse_json_array(text: str):
    """Try to extract and parse a JSON array from text. Returns list or None."""
    if not text or "[" not in text:
        return None
    # Strip markdown code fences if present
    cleaned = re.sub(r'```(?:json)?\s*', '', text)
    cleaned = re.sub(r'```', '', cleaned)
    match = re.search(r'\[.*\]', cleaned, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group())
        if isinstance(data, list):
            return data
    except json.JSONDecodeError:
        pass
    return None


def _find_task_by_agent(agent_id: str) -> Tuple[Optional[dict], Optional[dict]]:
    for plan in plan_store.get_all_plans():
        for task in plan.get("tasks", []):
            if task.get("agent_id") == agent_id:
                return plan, task
    return None, None


def _find_plan_by_planner_agent(agent_id: str) -> Optional[dict]:
    for plan in plan_store.get_all_plans():
        if plan.get("planner_agent_id") == agent_id:
            return plan
    return None


def _find_snapshot_by_agent(agent_id: str) -> Optional[dict]:
    for snap in snapshot_store.get_all_snapshots():
        if snap.get("agent_id") == agent_id:
            return snap
    return None


def _update_plan_status(plan: dict):
    # Don't finalize plan while a validator is still running for it
    if any(v[0] == plan["id"] for v in _active_validators.values()):
        return
    statuses = [t["status"] for t in plan["tasks"]]
    if not statuses:
        return
    if all(s == "done" for s in statuses):
        plan["status"] = "done"
    elif any(s in ("running", "pending") for s in statuses):
        # Tasks still in progress — plan should be running, not error
        plan["status"] = "running"
    elif any(s == "error" for s in statuses):
        ready = _get_ready_tasks(plan)
        running = any(s == "running" for s in statuses)
        if not ready and not running:
            plan["status"] = "error"


async def retry_task(plan: dict, task: dict):
    """Reset a failed task to pending and re-trigger spawning."""
    task["status"] = "pending"
    task["agent_id"] = None
    task["result"] = None

    # If the plan was in error state, move it back to running
    if plan["status"] == "error":
        plan["status"] = "running"

    plan_store.upsert_plan(plan)
    await _spawn_ready_tasks(plan)

    # Broadcast plan update
    try:
        from .ws.handler import broadcast
        await broadcast({
            "type": "plan_update",
            "plan_id": plan["id"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": plan,
        })
    except Exception:
        logger.exception("Failed to broadcast plan update after retry")


async def start_plan(plan_id: str):
    """Start executing a plan by spawning agents for ready tasks."""
    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise ValueError("Plan not found")
    if plan["status"] not in ("draft", "error"):
        raise ValueError(f"Plan is already {plan['status']}")

    plan["status"] = "running"
    plan_store.upsert_plan(plan)

    await _spawn_ready_tasks(plan)


async def _spawn_ready_tasks(plan: dict):
    """Spawn agents for all tasks whose dependencies are met."""
    from . import agent_manager

    ready = _get_ready_tasks(plan)
    project = next((p for p in config.get_projects() if p["id"] == plan["project_id"]), None)
    if not project:
        logger.error("Plan %s references unknown project %s", plan["id"], plan["project_id"])
        return

    for task in ready:
        prompt = _build_task_prompt(plan, task)
        task["status"] = "running"

        state = await agent_manager.spawn_agent(
            project_path=project["path"],
            prompt=prompt,
            allowed_tools=config.get_default_tools(),
            task_id=task["id"],
            snapshot_ids=task.get("snapshot_ids", []),
            project_id=plan["project_id"],
        )
        task["agent_id"] = state.id
        plan_store.upsert_plan(plan)


async def on_agent_finished(agent_id: str, exit_code: int, output_buffer: list):
    """Called by agent_manager when any agent finishes."""
    # Check if this was a triage agent
    if agent_id in _active_triages:
        orig_agent_id, project_path, snap_ids = _active_triages.pop(agent_id)
        await _on_triage_finished(orig_agent_id, project_path, snap_ids, exit_code, output_buffer)
        return

    # Check if this was a validator agent
    if agent_id in _active_validators:
        plan_id, reviewer_task_id = _active_validators.pop(agent_id)
        plan = plan_store.get_plan(plan_id)
        if plan:
            await _on_validator_finished(plan, reviewer_task_id, exit_code, output_buffer)
        return

    # Check if this was a planner agent
    plan = _find_plan_by_planner_agent(agent_id)
    if plan:
        await _on_planner_finished(plan, output_buffer)
        return

    # Check if this was a snapshot builder agent
    snap = _find_snapshot_by_agent(agent_id)
    if snap:
        await _on_builder_finished(snap, exit_code, output_buffer)
        return

    # Check if this was a plan task agent
    plan, task = _find_task_by_agent(agent_id)
    if not plan or not task:
        # Standalone agent — auto-triage its result
        if exit_code == 0 and agent_id not in _internal_agents:
            try:
                await _spawn_triage_agent(agent_id, output_buffer)
            except Exception:
                logger.exception("Failed to spawn triage agent for standalone agent %s", agent_id)
        return

    task["result"] = _extract_result(output_buffer)
    task["status"] = "done" if exit_code == 0 else "error"

    # If a reviewer finished successfully, spawn a validation agent
    # before updating plan status (prevents premature "done")
    if task.get("role") == "reviewer" and task["status"] == "done":
        plan_store.upsert_plan(plan)
        try:
            await _spawn_validation_agent(plan, task)
        except Exception:
            logger.exception("Failed to spawn validation agent for plan %s, falling through to normal flow", plan["id"])
            _update_plan_status(plan)
            plan_store.upsert_plan(plan)
        # Still spawn any other ready tasks in parallel
        if plan["status"] == "running":
            await _spawn_ready_tasks(plan)
        await _broadcast_plan_update(plan)
        return

    # If a plan-update task finished successfully, re-trigger task generation
    if task.get("role") == "plan-update" and task["status"] == "done":
        plan_store.upsert_plan(plan)
        try:
            await trigger_generate(plan["id"])
        except Exception:
            logger.exception("Failed to trigger re-generation after plan-update task in plan %s", plan["id"])
        # Still spawn any other ready tasks in parallel
        if plan["status"] == "running":
            await _spawn_ready_tasks(plan)
        await _broadcast_plan_update(plan)
        return

    _update_plan_status(plan)
    plan_store.upsert_plan(plan)

    if plan["status"] == "running":
        await _spawn_ready_tasks(plan)

    await _broadcast_plan_update(plan)


async def _on_builder_finished(snap: dict, exit_code: int, output_buffer: list):
    """Parse builder agent output and populate snapshot content."""
    result_text = _extract_result(output_buffer)
    logger.info("Builder result for snapshot %s (%d chars)", snap["id"], len(result_text))

    if exit_code == 0 and result_text and result_text != "(no result captured)":
        snap["content"] = result_text
        snap["status"] = "ready"
    else:
        snap["status"] = "error"

    snap["agent_id"] = None
    snap["updated_at"] = datetime.now(timezone.utc).isoformat()
    snapshot_store.upsert_snapshot(snap)

    try:
        from .ws.handler import broadcast
        await broadcast({
            "type": "snapshot_update",
            "snapshot_id": snap["id"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": snap,
        })
    except Exception:
        logger.exception("Failed to broadcast snapshot update")


async def _broadcast_plan_update(plan: dict):
    """Broadcast plan state to connected frontends."""
    try:
        from .ws.handler import broadcast
        await broadcast({
            "type": "plan_update",
            "plan_id": plan["id"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": plan,
        })
    except Exception:
        logger.exception("Failed to broadcast plan update")


def _build_validation_prompt(plan: dict, reviewer_task: dict) -> str:
    """Build prompt for validation agent that checks if reviewed work actually runs."""
    parts = []
    parts.append(f"## Plan: {plan['name']}")
    parts.append(f"## Objective: {plan['objective']}")
    parts.append("")

    # Include snapshots for context
    for sid in reviewer_task.get("snapshot_ids", []):
        snap = snapshot_store.get_snapshot(sid)
        if snap and snap.get("status") == "ready" and snap.get("content"):
            parts.append(f"## Context Snapshot: {snap['name']}")
            parts.append(snap["content"])
            parts.append("")

    # Include the work that was reviewed (predecessor results)
    dep_ids = reviewer_task.get("depends_on", [])
    if dep_ids:
        task_map = {t["id"]: t for t in plan["tasks"]}
        parts.append("## Work that was completed:")
        for dep_id in dep_ids:
            dep = task_map.get(dep_id)
            if dep and dep.get("result"):
                parts.append(f"### Task: {dep['prompt'][:300]}")
                parts.append(dep["result"])
                parts.append("")

    # Include the reviewer's assessment
    parts.append("## Reviewer's Assessment:")
    parts.append(reviewer_task.get("result", "(no result)"))
    parts.append("")

    # Snapshot index reference for fix tasks
    plan_snapshot_ids = plan.get("snapshot_ids", [])
    snapshot_section = ""
    if plan_snapshot_ids:
        snap_lines = []
        for idx, sid in enumerate(plan_snapshot_ids):
            snap = snapshot_store.get_snapshot(sid)
            if snap:
                snap_lines.append(f'  [{idx}] "{snap["name"]}"')
        if snap_lines:
            snapshot_section = "\nAvailable snapshots for fix tasks:\n" + "\n".join(snap_lines) + "\n"

    parts.append(f"""## Your task: VALIDATION

You are a strict validation agent. Your ONLY job is to find what is broken and create fix tasks.

IMPORTANT: Do NOT trust the descriptions above at face value. The reviewer found issues. You must verify independently.

### Step 1: Check every file mentioned in the work above
- Use Read/Glob to confirm files that were supposedly created or modified actually exist
- If a file is missing, that is a fix task

### Step 2: Check all imports and references
- For Python: run `python -c "import module_name"` for each new/modified module
- For JS/TS: check that all import paths resolve to real files
- For any language: verify that functions, classes, and variables referenced across files actually exist

### Step 3: Try to run the code
- If there are tests, run them
- If there is a build step, run it
- If there is a main entry point, try running it and look for import errors or crashes
- Use Bash to actually execute things — do not just read and guess

### Step 4: Check integration between files
- If file A imports from file B, verify the exported names match what A expects
- Check for mismatched function signatures, missing parameters, wrong return types

EVERY issue you find MUST become a fix task. Do NOT dismiss issues or assume they will be fine.
{snapshot_section}
After completing ALL checks above, respond with ONLY a JSON array.

If you found issues (you almost certainly will — look harder if you think there are none):
[
  {{"prompt": "Fix: <detailed description of what is broken, the exact error message, the file and line number, and exactly how to fix it>", "role": "worker", "depends_on_index": [], "snapshot_indices": []}}
]

Only if every single check above passed with zero errors, return an empty array:
[]

Respond with ONLY the JSON array, no other text.""")

    return "\n".join(parts)


async def _spawn_validation_agent(plan: dict, reviewer_task: dict):
    """Spawn a validation agent after a reviewer task completes."""
    from . import agent_manager

    project = next((p for p in config.get_projects() if p["id"] == plan["project_id"]), None)
    if not project:
        logger.error("Validation: plan %s references unknown project %s", plan["id"], plan["project_id"])
        return

    prompt = _build_validation_prompt(plan, reviewer_task)
    snap_ids = reviewer_task.get("snapshot_ids", [])

    state = await agent_manager.spawn_agent(
        project_path=project["path"],
        prompt=prompt,
        allowed_tools=config.get_default_tools(),
        snapshot_ids=snap_ids,
        project_id=plan["project_id"],
    )

    _active_validators[state.id] = (plan["id"], reviewer_task["id"])
    logger.info("Spawned validation agent %s for plan %s (reviewer task %s)",
                state.id, plan["id"], reviewer_task["id"])


async def _on_validator_finished(plan: dict, reviewer_task_id: str, exit_code: int, output_buffer: list):
    """Parse validation agent output. If issues found, add fix tasks to the plan."""
    result_text = _extract_result(output_buffer)
    logger.info("Validator result for plan %s (%d chars): %s",
                plan["id"], len(result_text), result_text[:500])

    if exit_code != 0:
        logger.warning("Validator agent failed (exit %d) for plan %s, proceeding without validation",
                        exit_code, plan["id"])
        _update_plan_status(plan)
        plan_store.upsert_plan(plan)
        if plan["status"] == "running":
            await _spawn_ready_tasks(plan)
        await _broadcast_plan_update(plan)
        return

    tasks_data = _parse_json_array(result_text)

    # Fallback: search raw output buffer lines for JSON (same as planner)
    if tasks_data is None:
        for line in output_buffer:
            if isinstance(line, dict):
                text = ""
                if line.get("type") == "result":
                    text = str(line.get("result", ""))
                elif line.get("type") == "assistant":
                    text = " ".join(
                        b.get("text", "")
                        for b in line.get("message", {}).get("content", [])
                        if b.get("type") == "text"
                    )
                elif line.get("type") == "raw":
                    text = line.get("text", "")
                tasks_data = _parse_json_array(text)
                if tasks_data is not None:
                    break

    if tasks_data is None or len(tasks_data) == 0:
        # Validation passed — no fix tasks needed
        logger.info("Validation passed for plan %s (reviewer %s)", plan["id"], reviewer_task_id)
        _update_plan_status(plan)
        plan_store.upsert_plan(plan)
        if plan["status"] == "running":
            await _spawn_ready_tasks(plan)
        await _broadcast_plan_update(plan)
        return

    # Validation found issues — add fix tasks to the current plan
    logger.info("Validation found %d issues for plan %s, adding fix tasks",
                len(tasks_data), plan["id"])

    plan_snapshot_ids = plan.get("snapshot_ids", [])
    index_to_id = {}

    for i, td in enumerate(tasks_data):
        if not isinstance(td, dict) or "prompt" not in td:
            continue
        task_id = uuid4().hex[:8]
        index_to_id[i] = task_id

        # Map snapshot_indices to actual snapshot IDs
        task_snapshot_ids = []
        for si in td.get("snapshot_indices", []):
            if isinstance(si, int) and 0 <= si < len(plan_snapshot_ids):
                task_snapshot_ids.append(plan_snapshot_ids[si])

        # Internal deps between fix tasks + always depend on the reviewer for context
        internal_deps = [index_to_id[j] for j in td.get("depends_on_index", []) if j in index_to_id]
        deps = list(set([reviewer_task_id] + internal_deps))

        plan["tasks"].append({
            "id": task_id,
            "prompt": td["prompt"],
            "role": td.get("role", "worker"),
            "depends_on": deps,
            "snapshot_ids": task_snapshot_ids,
            "status": "pending",
            "agent_id": None,
            "result": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

    plan_store.upsert_plan(plan)

    # Spawn the newly-added fix tasks (reviewer is already done, so deps are met)
    if plan["status"] == "running":
        await _spawn_ready_tasks(plan)

    await _broadcast_plan_update(plan)


async def validate_plan(plan_id: str):
    """Manually trigger validation on a plan. Gathers all completed task results
    and spawns a validation agent to check if the work actually runs."""
    from . import agent_manager

    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise ValueError("Plan not found")

    project = next((p for p in config.get_projects() if p["id"] == plan["project_id"]), None)
    if not project:
        raise ValueError("Project not found")

    # Check if a validator is already running for this plan
    if any(v[0] == plan_id for v in _active_validators.values()):
        raise ValueError("Validator already running for this plan")

    # Build a synthetic reviewer-like context from ALL completed tasks
    parts = []
    parts.append(f"## Plan: {plan['name']}")
    parts.append(f"## Objective: {plan['objective']}")
    parts.append("")

    # Include snapshots
    for sid in plan.get("snapshot_ids", []):
        snap = snapshot_store.get_snapshot(sid)
        if snap and snap.get("status") == "ready" and snap.get("content"):
            parts.append(f"## Context Snapshot: {snap['name']}")
            parts.append(snap["content"])
            parts.append("")

    # Include all completed task results
    completed = [t for t in plan["tasks"] if t["status"] == "done" and t.get("result")]
    if not completed:
        raise ValueError("No completed tasks to validate")

    parts.append("## Completed work:")
    for t in completed:
        parts.append(f"### Task ({t['role']}): {t['prompt'][:300]}")
        parts.append(t["result"])
        parts.append("")

    # Snapshot index reference for fix tasks
    plan_snapshot_ids = plan.get("snapshot_ids", [])
    snapshot_section = ""
    if plan_snapshot_ids:
        snap_lines = []
        for idx, sid in enumerate(plan_snapshot_ids):
            snap = snapshot_store.get_snapshot(sid)
            if snap:
                snap_lines.append(f'  [{idx}] "{snap["name"]}"')
        if snap_lines:
            snapshot_section = "\nAvailable snapshots for fix tasks:\n" + "\n".join(snap_lines) + "\n"

    parts.append(f"""## Your task: VALIDATION

You are a strict validation agent. Your ONLY job is to find what is broken and create fix tasks.

IMPORTANT: Do NOT trust the task descriptions or results above at face value. You must verify independently by actually checking the filesystem and running the code.

### Step 1: Check every file mentioned in the work above
- Use Read/Glob to confirm files that were supposedly created or modified actually exist
- If a file is missing, that is a fix task

### Step 2: Check all imports and references
- For Python: run `python -c "import module_name"` for each new/modified module
- For JS/TS: check that all import paths resolve to real files
- For any language: verify that functions, classes, and variables referenced across files actually exist

### Step 3: Try to run the code
- If there are tests, run them
- If there is a build step, run it
- If there is a main entry point, try running it and look for import errors or crashes
- Use Bash to actually execute things — do not just read and guess

### Step 4: Check integration between files
- If file A imports from file B, verify the exported names match what A expects
- Check for mismatched function signatures, missing parameters, wrong return types

EVERY issue you find MUST become a fix task. Do NOT dismiss issues or assume they will be fine.
{snapshot_section}
After completing ALL checks above, respond with ONLY a JSON array.

If you found issues (you almost certainly will — look harder if you think there are none):
[
  {{"prompt": "Fix: <detailed description of what is broken, the exact error message, the file and line number, and exactly how to fix it>", "role": "worker", "depends_on_index": [], "snapshot_indices": []}}
]

Only if every single check above passed with zero errors, return an empty array:
[]

Respond with ONLY the JSON array, no other text.""")

    prompt = "\n".join(parts)

    # Ensure plan is in running state so fix tasks can be spawned
    if plan["status"] in ("done", "error"):
        plan["status"] = "running"
        plan_store.upsert_plan(plan)

    plan_snap_ids = plan.get("snapshot_ids", [])
    state = await agent_manager.spawn_agent(
        project_path=project["path"],
        prompt=prompt,
        allowed_tools=config.get_default_tools(),
        snapshot_ids=plan_snap_ids,
        project_id=plan["project_id"],
    )

    # Use the last completed task's ID as the dependency anchor for any fix tasks
    last_completed_id = completed[-1]["id"]
    _active_validators[state.id] = (plan["id"], last_completed_id)
    logger.info("Spawned manual validation agent %s for plan %s", state.id, plan["id"])

    return state.id


async def _spawn_triage_agent(agent_id: str, output_buffer: list):
    """Spawn a lightweight triage agent to decide if a standalone agent's result needs follow-up.

    If follow-up is needed, auto-creates a plan and triggers task generation.
    """
    from . import agent_manager

    state = agent_manager.get_agent(agent_id)
    if not state:
        return

    result_text = _extract_result(output_buffer)
    if not result_text or result_text == "(no result captured)":
        return

    # Don't triage very short results — likely just confirmations
    if len(result_text.strip()) < 100:
        return

    project_path = state.project_path
    snap_ids = list(state.snapshot_ids)

    # Find the project ID from the path
    project = next((p for p in config.get_projects() if p["path"] == project_path), None)
    if not project:
        return

    triage_prompt = f"""You are a triage agent for an AI orchestration system. An agent just finished a task and produced the result below. Your job is to decide: does this result require follow-up work?

## Agent's Original Task
{state.prompt[:2000]}

## Agent's Result
{result_text[:10000]}

## Your Decision

Analyze the result above. Does it describe:
- Bugs, errors, or issues that need fixing?
- Implementation suggestions that haven't been done yet?
- Missing files, imports, or configurations?
- Incomplete work that needs more steps?

If YES — follow-up work is needed — respond with a JSON object:
{{"action": "create_plan", "name": "<short plan name>", "objective": "<what needs to be done based on the findings>"}}

If NO — the result is purely informational, a completed task, or just a status report — respond with:
{{"action": "none"}}

Respond with ONLY the JSON object, no other text."""

    triage_state = await agent_manager.spawn_agent(
        project_path=project_path,
        prompt=triage_prompt,
        allowed_tools="",
        snapshot_ids=snap_ids,
        project_id=project["id"],
    )

    _active_triages[triage_state.id] = (agent_id, project_path, snap_ids)
    _internal_agents.add(triage_state.id)
    logger.info("Spawned triage agent %s for standalone agent %s", triage_state.id, agent_id)


async def _on_triage_finished(orig_agent_id: str, project_path: str, snap_ids: list,
                               exit_code: int, output_buffer: list):
    """Handle triage agent result — create a plan if follow-up is needed."""
    result_text = _extract_result(output_buffer)
    logger.info("Triage result for agent %s: %s", orig_agent_id, result_text[:500])

    if exit_code != 0 or not result_text:
        return

    # Parse the JSON decision
    try:
        cleaned = re.sub(r'```(?:json)?\s*', '', result_text)
        cleaned = re.sub(r'```', '', cleaned)
        match = re.search(r'\{.*\}', cleaned, re.DOTALL)
        if not match:
            return
        decision = json.loads(match.group())
    except (json.JSONDecodeError, AttributeError):
        logger.warning("Triage agent for %s returned unparseable result", orig_agent_id)
        return

    if decision.get("action") != "create_plan":
        logger.info("Triage for agent %s: no follow-up needed", orig_agent_id)
        return

    # Auto-create a plan from the triage decision
    plan_name = decision.get("name", "Follow-up")[:100]
    objective = decision.get("objective", "")[:2000]
    if not objective:
        return

    # Find project ID
    project = next((p for p in config.get_projects() if p["path"] == project_path), None)
    if not project:
        return

    from .models import Plan
    plan = Plan(name=plan_name, objective=objective, project_id=project["id"], snapshot_ids=snap_ids)
    plan_dict = plan.model_dump()
    plan_store.upsert_plan(plan_dict)

    logger.info("Triage auto-created plan '%s' (%s) for agent %s", plan_name, plan_dict["id"], orig_agent_id)

    # Broadcast the new plan
    try:
        from .ws.handler import broadcast
        await broadcast({
            "type": "plan_update",
            "plan_id": plan_dict["id"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": plan_dict,
        })
    except Exception:
        logger.exception("Failed to broadcast triage plan creation")

    # Auto-trigger task generation
    try:
        await trigger_generate(plan_dict["id"])
    except Exception:
        logger.exception("Failed to auto-generate tasks for triage plan %s", plan_dict["id"])


async def trigger_generate(plan_id: str):
    """Re-trigger task generation for a plan. Used after plan-update tasks and from the API.

    Includes existing task results in the prompt so the planner knows what's already done.
    """
    from . import agent_manager

    plan = plan_store.get_plan(plan_id)
    if not plan:
        raise ValueError("Plan not found")

    if plan.get("planner_agent_id"):
        raise ValueError("Planner agent already running")

    project = next((p for p in config.get_projects() if p["id"] == plan["project_id"]), None)
    if not project:
        raise ValueError("Project not found")

    # Gather ready snapshots
    project_snaps = [
        s for s in snapshot_store.get_snapshots_for_project(plan["project_id"])
        if s.get("status") == "ready" and s.get("content")
    ]
    plan["snapshot_ids"] = [s["id"] for s in project_snaps]

    # Build snapshot context
    snapshot_content_section = ""
    snapshot_index_section = ""
    if project_snaps:
        content_parts = []
        for idx, snap in enumerate(project_snaps):
            content_parts.append(f'### Snapshot [{idx}]: {snap["name"]}')
            content_parts.append(snap.get("content", ""))
            content_parts.append("")
        snapshot_content_section = "## Context Snapshots (codebase reference)\n"
        snapshot_content_section += "Use these summaries to understand the project structure, files, and patterns. Do NOT re-explore what is already described here.\n\n"
        snapshot_content_section += "\n".join(content_parts)

        snap_lines = [f'  [{idx}] "{snap["name"]}"' for idx, snap in enumerate(project_snaps)]
        snapshot_index_section = "\nSnapshot indices for task assignment:\n"
        snapshot_index_section += "\n".join(snap_lines)
        snapshot_index_section += "\nAttach relevant snapshots to each task so sub-agents have context without re-exploring.\n"

    # Include existing tasks and their results so the planner knows what's already done
    existing_tasks_section = ""
    existing = [t for t in plan.get("tasks", []) if t.get("status") in ("done", "running", "error")]
    if existing:
        parts = ["## Existing tasks (already created — do NOT duplicate these):"]
        for i, t in enumerate(existing):
            status = t["status"]
            result_preview = ""
            if t.get("result"):
                result_preview = f"\n  Result: {t['result'][:300]}{'...' if len(t.get('result', '')) > 300 else ''}"
            parts.append(f"  [{i+1}] ({t['role']}, {status}) {t['prompt'][:200]}{result_preview}")
        parts.append("")
        parts.append("Generate ONLY NEW tasks that are not already covered above. Do not re-create existing tasks.")
        existing_tasks_section = "\n".join(parts)

    planner_prompt = f"""You are a planning agent. You have full context about this project from the snapshots below. Use that knowledge to break the objective into concrete, specific subtasks.

## Objective
{plan['objective']}

{snapshot_content_section}
{existing_tasks_section}
{snapshot_index_section}
Return ONLY a JSON array of NEW tasks to add. Each task has:
- "prompt": detailed instruction for an agent — reference specific files, functions, modules, and line numbers from the snapshots above. Be precise.
- "role": "worker" or "reviewer"
- "depends_on_index": array of 0-based indices of NEW tasks in THIS array this depends on ([] if none)
- "snapshot_indices": array of 0-based indices of context snapshots to attach to this task ([] if none)

Example:
[
  {{"prompt": "Implement the login form component in src/components/LoginForm.tsx with email and password fields, calling the /api/auth/login endpoint defined in src/routes/auth.py", "role": "worker", "depends_on_index": [], "snapshot_indices": [0]}},
  {{"prompt": "Review the implementation and tests for correctness, edge cases, and integration issues", "role": "reviewer", "depends_on_index": [0], "snapshot_indices": [0]}}
]

Respond with ONLY the JSON array, no other text."""

    state = await agent_manager.spawn_agent(
        project_path=project["path"],
        prompt=planner_prompt,
        allowed_tools="Read,Glob,Grep",
        snapshot_ids=plan["snapshot_ids"],
        project_id=plan["project_id"],
    )

    plan["planner_agent_id"] = state.id
    plan_store.upsert_plan(plan)
    await _broadcast_plan_update(plan)

    logger.info("Triggered task generation for plan %s (agent %s)", plan_id, state.id)
    return state.id


async def _on_planner_finished(plan: dict, output_buffer: list):
    """Parse planner agent output and add tasks to the plan."""
    result_text = _extract_result(output_buffer)
    logger.info("Planner result for plan %s (%d chars): %s", plan["id"], len(result_text), result_text[:500])

    # Try to find a JSON array — first in extracted result, then in raw buffer
    tasks_data = _parse_json_array(result_text)

    if tasks_data is None:
        # Fallback: search each output line individually for JSON
        for line in output_buffer:
            if isinstance(line, dict):
                text = ""
                if line.get("type") == "result":
                    text = str(line.get("result", ""))
                elif line.get("type") == "assistant":
                    text = " ".join(
                        b.get("text", "")
                        for b in line.get("message", {}).get("content", [])
                        if b.get("type") == "text"
                    )
                elif line.get("type") == "raw":
                    text = line.get("text", "")
                tasks_data = _parse_json_array(text)
                if tasks_data is not None:
                    break

    if tasks_data is None:
        error_msg = "Planner agent did not return a valid task list."
        if "?" in result_text:
            error_msg += " The agent asked questions instead of generating tasks — this usually means the prompt was not delivered correctly."
        logger.error("Planner failed for plan %s: %s. Output: %s", plan["id"], error_msg, result_text[:1000])
        plan["planner_agent_id"] = None
        plan_store.upsert_plan(plan)
        # Broadcast the error so the frontend can show it
        try:
            from .ws.handler import broadcast
            await broadcast({
                "type": "plan_error",
                "plan_id": plan["id"],
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data": {"message": error_msg},
            })
        except Exception:
            pass
        return

    if not isinstance(tasks_data, list) or len(tasks_data) == 0:
        logger.error("Planner for plan %s returned empty or non-list JSON", plan["id"])
        plan["planner_agent_id"] = None
        plan_store.upsert_plan(plan)
        return

    plan_snapshot_ids = plan.get("snapshot_ids", [])
    index_to_id = {}
    for i, td in enumerate(tasks_data):
        if not isinstance(td, dict) or "prompt" not in td:
            continue
        task_id = uuid4().hex[:8]
        index_to_id[i] = task_id

        # Map snapshot_indices to actual snapshot IDs
        task_snapshot_ids = []
        for si in td.get("snapshot_indices", []):
            if isinstance(si, int) and 0 <= si < len(plan_snapshot_ids):
                task_snapshot_ids.append(plan_snapshot_ids[si])

        plan["tasks"].append({
            "id": task_id,
            "prompt": td["prompt"],
            "role": td.get("role", "worker"),
            "depends_on": [index_to_id[j] for j in td.get("depends_on_index", []) if j in index_to_id],
            "snapshot_ids": task_snapshot_ids,
            "status": "pending",
            "agent_id": None,
            "result": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

    logger.info("Planner for plan %s generated %d tasks", plan["id"], len(plan["tasks"]))
    plan["planner_agent_id"] = None
    plan_store.upsert_plan(plan)

    # Broadcast updated plan
    try:
        from .ws.handler import broadcast
        await broadcast({
            "type": "plan_update",
            "plan_id": plan["id"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": plan,
        })
    except Exception:
        logger.exception("Failed to broadcast plan update after planner")
