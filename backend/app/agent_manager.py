import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional, List
from uuid import uuid4

logger = logging.getLogger(__name__)

# Timeouts (seconds) — agents exceeding these are killed by the watchdog
AGENT_IDLE_TIMEOUT = 5 * 60       # 5 min with zero output → hung
AGENT_MAX_RUNTIME = 30 * 60       # 30 min total → kill regardless
WATCHDOG_INTERVAL = 15            # check every 15s


@dataclass
class AgentState:
    id: str
    task_id: Optional[str]
    project_path: str
    prompt: str
    status: str  # "running" | "done" | "error"
    process: asyncio.subprocess.Process
    reader_task: Optional[asyncio.Task]
    pid: int
    started_at: str
    finished_at: Optional[str] = None
    exit_code: Optional[int] = None
    output_buffer: List[dict] = field(default_factory=list)
    snapshot_ids: List[str] = field(default_factory=list)
    project_id: Optional[str] = None
    last_activity_at: Optional[str] = None  # updated on each output line


_agents: Dict[str, AgentState] = {}
_broadcast_fn = None
MAX_OUTPUT_BUFFER = 500


def set_broadcast(fn):
    global _broadcast_fn
    _broadcast_fn = fn


async def _broadcast(msg: dict):
    if _broadcast_fn:
        await _broadcast_fn(msg)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _reconcile_status(state: AgentState):
    """If the process has exited but status is still 'running', fix it.

    This catches any case where the reader task crashed or missed the
    process exit (e.g. exception in _read_output, pipe deadlock, etc.).
    """
    if state.status == "running" and state.process.returncode is not None:
        state.exit_code = state.process.returncode
        state.status = "done" if state.exit_code == 0 else "error"
        if not state.finished_at:
            state.finished_at = _now()
        logger.warning(
            "Agent %s: reconciled stale 'running' -> '%s' (exit_code=%s)",
            state.id, state.status, state.exit_code,
        )


def _state_to_dict(state: AgentState) -> dict:
    _reconcile_status(state)
    return {
        "id": state.id,
        "task_id": state.task_id,
        "project_path": state.project_path,
        "prompt": state.prompt,
        "status": state.status,
        "pid": state.pid,
        "started_at": state.started_at,
        "finished_at": state.finished_at,
        "exit_code": state.exit_code,
        "output_buffer": state.output_buffer,
        "snapshot_ids": state.snapshot_ids,
        "project_id": state.project_id,
    }


def _find_claude() -> str:
    """Find the claude CLI executable."""
    found = shutil.which("claude")
    if found:
        return found
    # Common Windows npm global install locations
    import os
    for candidate in [
        os.path.expanduser("~/.npm-global/bin/claude"),
        os.path.expanduser("~/AppData/Roaming/npm/claude.cmd"),
        os.path.expanduser("~/AppData/Roaming/npm/claude"),
    ]:
        if os.path.exists(candidate):
            return candidate
    return "claude"  # fallback, hope it's in PATH


async def spawn_agent(
    project_path: str,
    prompt: str,
    allowed_tools: str = "Bash,Read,Edit,Write,Glob,Grep",
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
    snapshot_ids: Optional[List[str]] = None,
    project_id: Optional[str] = None,
) -> AgentState:
    agent_id = uuid4().hex[:8]
    claude_bin = _find_claude()

    # Don't put the prompt on the command line — multiline prompts break
    # Windows cmd.exe parsing (newlines split the command).  Instead, pipe
    # the prompt through stdin.
    cmd = [
        claude_bin,
        "--output-format", "stream-json",
        "--verbose",
        "--dangerously-skip-permissions",
        "--allowedTools", allowed_tools,
    ]
    if session_id:
        cmd.extend(["--resume", session_id])

    # Strip CLAUDECODE env var to allow spawning from within a Claude Code session.
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}

    logger.info("Spawning agent %s: claude_bin=%s, cwd=%s", agent_id, claude_bin, project_path)
    logger.info("Command: %s", " ".join(cmd))
    logger.info("Prompt length: %d chars", len(prompt))

    # On Windows, .cmd/.bat files need shell=True or subprocess_shell
    # Use a large limit (10 MiB) for the stream reader because Claude's
    # stream-json output can contain very long lines (e.g. large file contents).
    stream_limit = 50 * 1024 * 1024  # 50 MiB
    if sys.platform == "win32":
        shell_cmd = subprocess.list2cmdline(cmd)
        process = await asyncio.create_subprocess_shell(
            shell_cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=project_path,
            env=env,
            limit=stream_limit,
        )
    else:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=project_path,
            env=env,
            limit=stream_limit,
        )

    # Pipe the prompt via stdin — avoids all shell quoting/newline issues
    process.stdin.write(prompt.encode("utf-8"))
    await process.stdin.drain()
    process.stdin.close()
    await process.stdin.wait_closed()

    logger.info("Agent %s started, PID=%s", agent_id, process.pid)

    now = _now()
    state = AgentState(
        id=agent_id,
        task_id=task_id,
        project_path=project_path,
        prompt=prompt,
        status="running",
        process=process,
        reader_task=None,
        pid=process.pid,
        started_at=now,
        snapshot_ids=snapshot_ids or [],
        project_id=project_id,
        last_activity_at=now,
    )
    _agents[agent_id] = state

    state.reader_task = asyncio.create_task(_read_output(state))

    await _broadcast({
        "type": "agent_spawned",
        "agent_id": agent_id,
        "timestamp": state.started_at,
        "data": {
            "project_path": project_path,
            "prompt": prompt,
            "pid": process.pid,
            "task_id": task_id,
            "snapshot_ids": state.snapshot_ids,
            "project_id": project_id,
        },
    })

    return state


async def _drain_stderr(state: AgentState):
    """Drain stderr continuously to prevent pipe buffer deadlock.

    If we only read stdout and never read stderr, the stderr pipe buffer
    can fill up (~64 KB on Windows).  When that happens the child process
    blocks on its next stderr write, stdout never gets EOF, and the agent
    hangs forever.  This task runs concurrently with the stdout reader.
    """
    chunks = []
    try:
        while True:
            chunk = await state.process.stderr.read(8192)
            if not chunk:
                break
            chunks.append(chunk)
    except Exception:
        pass
    return b"".join(chunks)


async def _read_line_safe(reader) -> bytes:
    """Read a line from the stream, handling oversized lines gracefully.

    asyncio's readline() raises ValueError when a single line exceeds the
    StreamReader's buffer limit.  This drains the oversized line in chunks
    instead of crashing.
    """
    try:
        return await reader.readline()
    except (ValueError, asyncio.LimitOverrunError):
        # Line exceeds buffer limit — drain it in chunks
        chunks = []
        while True:
            try:
                chunk = await reader.read(1024 * 1024)  # 1 MB at a time
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
            except Exception:
                break
        return b"".join(chunks)


async def _read_output(state: AgentState):
    """Read stdout line-by-line, parse JSON, broadcast over WS."""
    # Start draining stderr concurrently to avoid pipe-buffer deadlock
    stderr_task = asyncio.create_task(_drain_stderr(state))

    try:
        while True:
            raw_line = await _read_line_safe(state.process.stdout)
            if not raw_line:
                break  # EOF
            line_str = raw_line.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue
            # Truncate extremely long lines to avoid memory issues
            if len(line_str) > 5_000_000:
                line_str = line_str[:5_000_000]
            try:
                parsed = json.loads(line_str)
            except json.JSONDecodeError:
                parsed = {"type": "raw", "text": line_str[:50000]}

            state.last_activity_at = _now()
            state.output_buffer.append(parsed)
            if len(state.output_buffer) > MAX_OUTPUT_BUFFER:
                state.output_buffer.pop(0)

            try:
                await _broadcast({
                    "type": "agent_output",
                    "agent_id": state.id,
                    "timestamp": _now(),
                    "data": {"line": parsed},
                })
            except Exception:
                logger.warning("Agent %s: failed to broadcast output line", state.id)

        await state.process.wait()
        state.exit_code = state.process.returncode
        state.status = "done" if state.exit_code == 0 else "error"
        state.finished_at = _now()

        # Collect stderr (already drained concurrently)
        stderr_data = await stderr_task
        stderr_text = stderr_data.decode("utf-8", errors="replace").strip()
        if stderr_text:
            logger.warning("Agent %s stderr: %s", state.id, stderr_text[:1000])
            if state.status == "error":
                await _broadcast({
                    "type": "agent_output",
                    "agent_id": state.id,
                    "timestamp": _now(),
                    "data": {"line": {"type": "raw", "text": f"STDERR: {stderr_text[:500]}"}},
                })

        logger.info("Agent %s finished: status=%s exit_code=%s", state.id, state.status, state.exit_code)

        # Persist completed agent to disk
        try:
            from . import agent_store
            agent_store.persist_agent(_state_to_dict(state))
        except Exception:
            logger.exception("Agent %s: failed to persist", state.id)

        # Notify orchestrator of completion
        try:
            from .orchestrator import on_agent_finished
            await on_agent_finished(state.id, state.exit_code or 0, state.output_buffer)
        except Exception:
            logger.exception("Agent %s: orchestrator callback failed", state.id)

    except Exception as e:
        logger.exception("Agent %s reader error", state.id)
        state.status = "error"
        state.finished_at = _now()
        try:
            from . import agent_store
            agent_store.persist_agent(_state_to_dict(state))
        except Exception:
            logger.exception("Agent %s: failed to persist on error", state.id)
        try:
            await _broadcast({
                "type": "error",
                "agent_id": state.id,
                "timestamp": state.finished_at,
                "data": {"message": str(e)},
            })
        except Exception:
            logger.exception("Agent %s failed to broadcast error", state.id)

    try:
        await _broadcast({
            "type": "agent_status",
            "agent_id": state.id,
            "timestamp": state.finished_at or _now(),
            "data": {"status": state.status, "exit_code": state.exit_code},
        })
    except Exception:
        logger.exception("Agent %s failed to broadcast final status", state.id)


async def kill_agent(agent_id: str) -> bool:
    state = _agents.get(agent_id)
    if not state or state.status != "running":
        return False
    state.process.terminate()
    try:
        await asyncio.wait_for(state.process.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        state.process.kill()
    state.status = "error"
    state.exit_code = -1
    state.finished_at = _now()
    if state.reader_task:
        state.reader_task.cancel()
    await _broadcast({
        "type": "agent_killed",
        "agent_id": agent_id,
        "timestamp": state.finished_at,
        "data": {},
    })
    # Notify orchestrator so plan tasks get marked as failed
    try:
        from .orchestrator import on_agent_finished
        await on_agent_finished(agent_id, -1, state.output_buffer)
    except Exception:
        logger.exception("Agent %s: orchestrator callback failed after kill", agent_id)
    return True


def list_agents() -> List[AgentState]:
    for s in _agents.values():
        _reconcile_status(s)
    return list(_agents.values())


def get_agent(agent_id: str) -> Optional[AgentState]:
    state = _agents.get(agent_id)
    if state:
        _reconcile_status(state)
    return state


def get_session_id(agent_id: str) -> Optional[str]:
    """Extract Claude session ID from agent output buffer."""
    state = _agents.get(agent_id)
    if state:
        buf = state.output_buffer
    else:
        from . import agent_store
        d = agent_store.get_persisted_agent(agent_id)
        buf = d.get("output_buffer", []) if d else []
    for line in buf:
        if isinstance(line, dict) and line.get("type") == "system" and line.get("subtype") == "init":
            sid = line.get("session_id")
            if sid:
                return sid
    return None


def remove_agent(agent_id: str) -> bool:
    from . import agent_store
    removed = False
    state = _agents.get(agent_id)
    if state and state.status in ("done", "error"):
        del _agents[agent_id]
        removed = True
    if agent_store.remove_persisted(agent_id):
        removed = True
    return removed


async def kill_all():
    for state in list(_agents.values()):
        if state.status == "running":
            await kill_agent(state.id)


def _parse_iso(ts: str) -> datetime:
    """Parse an ISO timestamp string to datetime."""
    # Handle both +00:00 and Z suffixes
    ts = ts.replace("Z", "+00:00")
    return datetime.fromisoformat(ts)


async def agent_watchdog():
    """Background task: kill agents that are hung (idle too long or exceeded max runtime)."""
    while True:
        await asyncio.sleep(WATCHDOG_INTERVAL)
        try:
            now = datetime.now(timezone.utc)
            for state in list(_agents.values()):
                if state.status != "running":
                    continue

                started = _parse_iso(state.started_at)
                runtime = (now - started).total_seconds()

                last_activity = _parse_iso(state.last_activity_at) if state.last_activity_at else started
                idle = (now - last_activity).total_seconds()

                reason = None
                if runtime > AGENT_MAX_RUNTIME:
                    reason = f"exceeded max runtime ({int(runtime)}s > {AGENT_MAX_RUNTIME}s)"
                elif idle > AGENT_IDLE_TIMEOUT:
                    reason = f"idle too long ({int(idle)}s with no output, limit {AGENT_IDLE_TIMEOUT}s)"

                if reason:
                    logger.warning(
                        "Watchdog killing agent %s (pid=%s): %s",
                        state.id, state.pid, reason,
                    )
                    # Broadcast a clear message before killing so frontend shows why
                    try:
                        await _broadcast({
                            "type": "agent_output",
                            "agent_id": state.id,
                            "timestamp": _now(),
                            "data": {"line": {
                                "type": "raw",
                                "text": f"WATCHDOG: Killing agent — {reason}",
                            }},
                        })
                    except Exception:
                        pass
                    await kill_agent(state.id)
                    # Persist as error so it shows up correctly after restart
                    try:
                        from . import agent_store
                        agent_store.persist_agent(_state_to_dict(state))
                    except Exception:
                        logger.exception("Watchdog: failed to persist killed agent %s", state.id)
        except Exception:
            logger.exception("Agent watchdog error")
