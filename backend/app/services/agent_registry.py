"""Capability registry and deterministic, opt-in scheduling policy.

Availability means executable discovered / key configured, not verified login.
No probing model endpoints (or spending tokens) during capability discovery.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from typing import Callable

from app.services import code_runner, codex_runner, deepseek_harness_runner


@dataclass(frozen=True)
class Capability:
    id: str
    label: str
    provider: str
    roles: tuple[str, ...]
    resume: bool
    model_selection: str
    auth: str
    launcher: Callable[[], list[str]] | None = None


REGISTRY = {
    c.id: c for c in (
        Capability("deepseek-harness", "DeepSeek Harness", "deepseek", ("analysis", "code", "review"), True,
                   "headless-profile", "headless profile or DEEPSEEK_API_KEY", deepseek_harness_runner._dsh_prefix),
        Capability("codex-code", "Codex CLI", "local-codex", ("analysis", "code", "review"), True,
                   "cli-default", "local CLI login", codex_runner._codex_prefix),
        Capability("claude-code", "Claude Code", "local-claude", ("code",), False,
                   "cli-default", "local CLI login", lambda: [code_runner._find_claude_code_executable()]),
        Capability("native-tools", "MAG Native Tools", "deepseek", ("analysis", "code"), False,
                   "configured API model", "DEEPSEEK_API_KEY"),
    )
}


def available(cap: Capability, *, has_deepseek_key: bool = False) -> bool:
    if cap.launcher is None:
        return has_deepseek_key or bool(os.environ.get("DEEPSEEK_API_KEY"))
    try:
        cmd = cap.launcher()
        return bool(cmd and (os.path.isfile(cmd[0]) or shutil.which(cmd[0])))
    except (ValueError, RuntimeError, OSError):
        return False
    except Exception:
        # Adapters raise ProviderError for a missing command. Discovery never
        # reveals executable paths, environment values or exception details.
        return False


def capabilities(*, has_deepseek_key: bool = False) -> list[dict]:
    return [
        {"id": c.id, "label": c.label, "provider": c.provider, "roles": list(c.roles),
         "supportsResume": c.resume, "modelSelection": c.model_selection, "auth": c.auth,
         "available": available(c, has_deepseek_key=has_deepseek_key),
         "authVerified": False, "requiresApiKey": c.launcher is None}
        for c in REGISTRY.values()
    ]


class NoEligibleAgent(ValueError):
    pass


def choose_agent(ordered: list[str], role: str, readiness: set[str], *,
                 prior: str | None = None, reviewer_of: str | None = None) -> tuple[Capability, str]:
    eligible = [REGISTRY[e] for e in ordered if e in readiness and role in REGISTRY[e].roles]
    if not eligible:
        raise NoEligibleAgent(f"No authorized available agent supports {role}. Install/configure one or change the dispatch allowlist.")
    if role == "review" and reviewer_of:
        other = next((c for c in eligible if c.id != reviewer_of), None)
        if other:
            return other, f"Independent reviewer (different engine from {reviewer_of})"
        return eligible[0], "Independent fresh review session (same engine; no alternative)"
    if role == "code" and prior:
        idx = next((i for i, c in enumerate(eligible) if c.id == prior), None)
        if idx is not None:
            if idx + 1 < len(eligible):
                return eligible[idx + 1], f"Review/test rejection: escalate from {prior}"
            return eligible[idx], "Review/test rejection: retry last eligible engine"
        # A disappearing candidate may no longer be available. No crossing
        # outside explicitly approved choices; always start a new session.
        return eligible[0], f"Prior engine {prior} unavailable; choose authorized replacement"
    return eligible[0], f"First authorized available engine supporting {role}"
