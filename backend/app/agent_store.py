import json
from pathlib import Path
from typing import Dict, Optional, List

AGENTS_PATH = Path(__file__).resolve().parent.parent.parent / "agents.json"

_agents: Dict[str, dict] = {}


def load_agents():
    global _agents
    if AGENTS_PATH.exists():
        with open(AGENTS_PATH, "r") as f:
            _agents = json.load(f)
    else:
        _agents = {}
        save_agents()
    # Any agent persisted as "running" crashed with the server — mark as error
    dirty = False
    for agent in _agents.values():
        if agent.get("status") == "running":
            agent["status"] = "error"
            agent["exit_code"] = -1
            dirty = True
    if dirty:
        save_agents()


def save_agents():
    with open(AGENTS_PATH, "w") as f:
        json.dump(_agents, f, indent=2)


def persist_agent(agent_dict: dict):
    _agents[agent_dict["id"]] = agent_dict
    save_agents()


def get_persisted_agent(agent_id: str) -> Optional[dict]:
    return _agents.get(agent_id)


def get_all_persisted() -> List[dict]:
    return list(_agents.values())


def remove_persisted(agent_id: str) -> bool:
    if agent_id in _agents:
        del _agents[agent_id]
        save_agents()
        return True
    return False
