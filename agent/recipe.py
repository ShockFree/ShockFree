"""Load the recipe keys the agent needs and resolve prompt/runbook paths."""
from dataclasses import dataclass
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


class RecipeError(Exception):
    pass


@dataclass
class Config:
    recipe: str
    branch: str
    base_url: str
    model: str
    temperature: float
    top_p: float
    max_tokens: int
    max_tool_calls: int
    max_wall_seconds: float
    system_prompt: str
    task: str
    runbook: str
    system_path: str
    task_path: str
    runbook_path: str


def _path(p):
    p = Path(p)
    return p if p.is_absolute() else REPO_ROOT / p


def _read(label, p):
    path = _path(p)
    if not path.is_file():
        raise RecipeError(f"{label} not found: {p}")
    return path, path.read_text(encoding="utf-8")


def load(recipe_path, branch):
    try:
        data = yaml.safe_load(Path(recipe_path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise RecipeError(f"cannot read recipe: {e}")
    if not isinstance(data, dict):
        raise RecipeError("recipe is not a mapping")
    agent = data.get("agent")
    if not isinstance(agent, dict):
        raise RecipeError("recipe has no 'agent' section")
    for k in ("provider", "base_url", "model", "temperature", "max_tool_calls",
              "max_wall_seconds", "system_prompt", "task"):
        if k not in agent:
            raise RecipeError(f"agent.{k} is missing")
    if agent["provider"] != "nvidia-nim":
        raise RecipeError(f"unsupported agent.provider: {agent['provider']}")
    for k in ("temperature", "max_tool_calls", "max_wall_seconds"):
        if isinstance(agent[k], bool) or not isinstance(agent[k], (int, float)):
            raise RecipeError(f"agent.{k} must be a number")
    if agent["max_tool_calls"] < 1 or agent["max_wall_seconds"] <= 0:
        raise RecipeError("agent.max_tool_calls and agent.max_wall_seconds must be positive")
    branches = data.get("branches") or {}
    if branch not in branches or "runbook" not in (branches[branch] or {}):
        raise RecipeError(f"branch '{branch}' has no runbook in the recipe")
    sp, system = _read("system_prompt", agent["system_prompt"])
    tp, task = _read("task", agent["task"])
    rp, runbook = _read("runbook", branches[branch]["runbook"])
    return Config(
        recipe=str(data.get("recipe", "")), branch=branch, base_url=str(agent["base_url"]),
        model=str(agent["model"]), temperature=float(agent["temperature"]),
        top_p=float(agent.get("top_p", 1.0)), max_tokens=int(agent.get("max_tokens", 2048)),
        max_tool_calls=int(agent["max_tool_calls"]), max_wall_seconds=float(agent["max_wall_seconds"]),
        system_prompt=system, task=task, runbook=runbook,
        system_path=str(sp), task_path=str(tp), runbook_path=str(rp),
    )
