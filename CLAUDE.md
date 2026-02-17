# Claude Code Project Instructions

## What This Project Is
This is **Claude Orchestrator** — a desktop app that spawns and coordinates multiple Claude Code CLI agents in parallel. See ARCHITECTURE.md for full details.

**Key principle:** Agents should NEVER dump raw findings for the user to read. Every agent result gets triaged automatically. If follow-up work is needed, a plan is auto-created with tasks. The user manages the system, not individual agent outputs.

## IMPORTANT: Do NOT start servers or background processes
- NEVER start the backend server, frontend, or any long-running processes yourself
- NEVER run taskkill or process management commands
- Instead, tell the user to start/stop things manually
- Backend and frontend are separate processes:
  - Backend: `cd backend && python run.py`
  - Frontend: `cd frontend && npm start`
- Starting servers from Claude Code leaves orphan processes that block ports and cause conflicts
