# Claude Orchestrator

A simple attempt at agent orchestration — spinning up and running multiple Claude Code CLI agents at the same time on a Windows machine.

## What It Does

- Spawns multiple Claude Code agents in parallel instead of one at a time
- Gives each agent context about the codebase so they don't start from scratch
- Breaks work into tasks with dependencies so agents run in the right order
- Auto-triages results and creates follow-up tasks when needed

## Stack

- **Backend:** Python / FastAPI
- **Frontend:** Electron (vanilla HTML/CSS/JS)
- **Agents:** Claude Code CLI subprocesses

## Running

```bash
# Start the backend
cd backend && python run.py

# Start the frontend (separate terminal)
cd frontend && npm start
```

## Project Structure

```
backend/     # FastAPI server, agent management, orchestration logic
frontend/    # Electron app, UI, WebSocket streaming
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full breakdown.
