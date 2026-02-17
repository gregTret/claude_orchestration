import json
from pathlib import Path
from typing import Dict, Optional, List

SNAPSHOTS_PATH = Path(__file__).resolve().parent.parent.parent / "snapshots.json"

_snapshots: Dict[str, dict] = {}


def load_snapshots():
    global _snapshots
    if SNAPSHOTS_PATH.exists():
        with open(SNAPSHOTS_PATH, "r") as f:
            _snapshots = json.load(f)
    else:
        _snapshots = {}
        save_snapshots()


def save_snapshots():
    with open(SNAPSHOTS_PATH, "w") as f:
        json.dump(_snapshots, f, indent=2)


def get_snapshot(snapshot_id: str) -> Optional[dict]:
    return _snapshots.get(snapshot_id)


def get_all_snapshots() -> List[dict]:
    return list(_snapshots.values())


def get_snapshots_for_project(project_id: str) -> List[dict]:
    return [s for s in _snapshots.values() if s.get("project_id") == project_id]


def upsert_snapshot(snapshot: dict):
    _snapshots[snapshot["id"]] = snapshot
    save_snapshots()


def delete_snapshot(snapshot_id: str) -> bool:
    if snapshot_id in _snapshots:
        del _snapshots[snapshot_id]
        save_snapshots()
        return True
    return False
