"""Runtime inputs for the Assembly route recommender."""

from __future__ import annotations

from typing import Any

import yaml

from app.configuration import descriptors_root


def load_assembly_route_knowledge() -> dict[str, Any]:
    root = descriptors_root() / "knowledge_packs" / "assembly" / "route_selector"
    rules_path = root / "rules.yaml"
    rules = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    actions = rules.get("allowed_actions") if isinstance(rules, dict) else None
    if not actions or not isinstance(actions, list):
        raise ValueError(f"Expected Assembly route actions in {rules_path}")
    return {
        "rules": rules,
        "allowed_actions": actions,
        "skill_text": (root / "SKILL.md").read_text(encoding="utf-8"),
    }
