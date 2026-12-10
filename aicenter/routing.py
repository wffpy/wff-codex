"""Server-side tier selection.

A human chat stays on ``tier_planner``. The plan does not allow a keyword scan of
the user text to choose a tier, and this process does not make a second model
call to classify the sentence. Automation stations are fixed by the server.
"""

from __future__ import annotations

from typing import Any

STATION_TIERS = {
    "developer": "tier_coder_bulk",
    "review": "tier_reviewer",
    "triage": "tier_planner",
}


def tier_for_turn(registry: Any, thread: dict[str, Any] | None, *, internal: bool) -> tuple[str, str]:
    if not internal or not thread or not thread.get("automation_id"):
        return "tier_planner", "default"
    access = registry.automation_access(thread["automation_id"], thread.get("user_id"))
    stations = set()
    for binding in access.get("hosts") or []:
        host = registry.get_remote_host(binding["host_id"], thread.get("user_id"))
        if host and host.get("connector_id"):
            stations.add(host["connector_id"])
    if "merge" in stations and stations <= {"merge"}:
        raise ValueError("merge station cannot start a model turn")
    if "review" in stations:
        return STATION_TIERS["review"], "station"
    if "developer" in stations:
        return STATION_TIERS["developer"], "station"
    return "tier_planner", "station"


def provider_error_can_fallback(message: str) -> bool:
    text = message.lower()
    return any(token in text for token in ("429", "500", "502", "503", "504", "unavailable", "rate limit", "overloaded"))
