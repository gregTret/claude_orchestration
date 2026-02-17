import json
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "config.json"

_config = {
    "projects": [],
    "default_allowed_tools": "Bash,Read,Edit,Write,Glob,Grep",
    "last_project_id": None,
}


def load_config():
    global _config
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r") as f:
            _config = json.load(f)
    else:
        save_config()


def save_config():
    with open(CONFIG_PATH, "w") as f:
        json.dump(_config, f, indent=2)


def get_config() -> dict:
    return _config


def get_projects() -> list:
    return _config.get("projects", [])


def add_project(project: dict):
    _config["projects"].append(project)
    save_config()


def remove_project(project_id: str) -> bool:
    before = len(_config["projects"])
    _config["projects"] = [p for p in _config["projects"] if p["id"] != project_id]
    if len(_config["projects"]) < before:
        save_config()
        return True
    return False


def get_default_tools() -> str:
    return _config.get("default_allowed_tools", "Bash,Read,Edit,Write,Glob,Grep")


def get_last_project_id():
    return _config.get("last_project_id")


def set_last_project_id(project_id):
    _config["last_project_id"] = project_id
    save_config()
