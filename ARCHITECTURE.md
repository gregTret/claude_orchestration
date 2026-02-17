# Claude Orchestrator

A desktop application that orchestrates multiple Claude Code CLI agents to work on coding tasks in parallel. Instead of running one Claude Code session at a time, this app spawns, coordinates, and manages many agents simultaneously — each with targeted context about the codebase.

## Core Concept

The orchestrator solves three problems:

1. **Context management** — Snapshots capture specific areas of a codebase (frontend, backend, database, etc.) and are automatically injected into every agent so they don't waste time re-exploring.
2. **Task coordination** — Plans break objectives into DAG-based task graphs with dependencies, roles (worker/reviewer/plan-update), and automatic execution.
3. **Autonomous follow-up** — Agent results are automatically triaged. If an agent finds issues or suggests changes, a plan is auto-created and tasks are generated without human intervention.

## Architecture

```
┌─────────────────────────────────────────────┐
│  Electron Frontend (vanilla HTML/CSS/JS)     │
│  - Sidebar: projects, snapshots, plans, agents│
│  - Main area: agent output, plan detail, etc │
│  - WebSocket for real-time streaming         │
└──────────────────┬──────────────────────────┘
                   │ HTTP + WS (port 8765)
┌──────────────────▼──────────────────────────┐
│  FastAPI Backend                              │
│  ├── Routers: agents, plans, snapshots, projects │
│  ├── Orchestrator: plan execution, triage,    │
│  │   validation, task generation              │
│  ├── Agent Manager: spawns Claude CLI         │
│  │   subprocesses, streams output             │
│  └── Stores: JSON file persistence            │
└──────────────────┬──────────────────────────┘
                   │ stdin/stdout (stream-json)
┌──────────────────▼──────────────────────────┐
│  Claude Code CLI Agents                       │
│  - Each is a separate `claude` process        │
│  - --output-format stream-json                │
│  - --dangerously-skip-permissions             │
│  - Scoped to a project directory              │
└───────────────────────────────────────────────┘
```

## Key Components

### Snapshots
AI-generated codebase summaries scoped to specific areas. A project might have:
- "Frontend" — only HTML/CSS/JS, component structure, event handlers
- "Backend" — only Python routes, models, API logic
- "Database" — only schemas, migrations, storage

Snapshots are built by dedicated builder agents and injected into every agent that works on that project. They prevent agents from wasting context window exploring the codebase from scratch.

### Plans
DAG-based task execution with dependency resolution:
- **Tasks** have prompts, roles, dependencies, and assigned snapshots
- **Workers** do the actual coding
- **Reviewers** check the work, then a validation agent verifies it runs
- **Plan-update** tasks investigate the codebase and auto-trigger re-planning
- The orchestrator auto-spawns agents when dependencies are met
- A watchdog runs every 5s to catch missed spawns and reconcile status

### Standalone Agents
Agents spawned directly from the prompt bar (not part of a plan). These automatically receive all ready snapshots for the project. When they finish, a triage agent analyzes their result and auto-creates a follow-up plan if action is needed.

### Agent Lifecycle
1. User types prompt or plan starts → agent spawned
2. Agent runs with snapshot context injected
3. Output streams in real-time over WebSocket
4. On completion:
   - Plan task → update plan status, spawn next tasks
   - Reviewer → spawn validation agent
   - Plan-update → re-trigger task generation
   - Standalone → triage agent decides if follow-up plan needed

## Running

```bash
# Backend (Python/FastAPI)
cd backend && python run.py

# Frontend (Electron)
cd frontend && npm start
```

## File Structure

```
backend/
  app/
    routers/          # REST API endpoints
      agents.py       # spawn, kill, retry, continue, session-id
      plans.py        # CRUD, generate, start, validate
      snapshots.py    # CRUD, build, refresh
      projects.py     # project management
    orchestrator.py   # plan execution, triage, validation, task generation
    agent_manager.py  # subprocess management, output streaming
    models.py         # Pydantic models
    config.py         # project config
    *_store.py        # JSON file persistence

frontend/
  index.html          # app shell, modals, context menus
  renderer.js         # all UI logic, WebSocket handling
  styles.css          # dark theme styling
  main.js             # Electron main process
```
