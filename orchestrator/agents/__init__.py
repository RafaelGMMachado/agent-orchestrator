from __future__ import annotations

from ..integrations import resolve_backend
from .analyst import AnalystAgent
from .base import Agent
from .developer import DeveloperAgent
from .local_agent import LocalAgent
from .planner import PlannerAgent
from .reviewer import ReviewerAgent

AGENTS: dict[str, type[Agent]] = {
    "planner": PlannerAgent,
    "developer": DeveloperAgent,
    "reviewer": ReviewerAgent,
    "local": LocalAgent,
    "analyst": AnalystAgent,
}


def create_agent(role: str, cfg: dict, console, dry_run: bool = False) -> Agent:
    backend = resolve_backend(role, cfg, console, dry_run)
    limits = (cfg.get("engine") or {}).get("max_concurrent_per_backend")
    return AGENTS[role](backend, console, cfg.get("safety"), limits=limits)


__all__ = ["AGENTS", "Agent", "create_agent"]
