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


def evidence_order(ordered: list[str], readiness: set[str], history, rates) -> tuple[list[str], str]:
    """Opt-in stable ranking of code-capable engines. No cold-start guess.

    Use verified review+test outcomes only. Compare estimates only when every
    candidate has enough evidence and user rates for the reported token fields.
    """
    from statistics import median
    candidates = [e for e in ordered if e in readiness and "code" in REGISTRY[e].roles]
    samples = {e: [r for r in history if r.engine == e][-30:] for e in candidates}
    if len(candidates) < 2 or any(len(samples[e]) < 3 for e in candidates):
        return ordered, "Validated routing: insufficient comparable verified samples; preserve approved order"
    quality = {e: (1 + sum(r.outcome == "passed" for r in samples[e]))/(2+len(samples[e])) for e in candidates}
    times = {e: [r.durationMs for r in samples[e] if r.durationMs is not None] for e in candidates}
    use_time = all(times[e] for e in candidates)
    prices = {}
    for e in candidates:
        if e not in rates:
            continue
        rate = rates[e]
        estimates = [(r.inputTokens*rate.inputPerMillion + r.outputTokens*rate.outputPerMillion)/1_000_000
                     for r in samples[e] if r.inputTokens is not None and r.outputTokens is not None]
        if len(estimates) >= 3:
            prices[e] = median(estimates)
    use_price = len(prices) == len(candidates)
    # Quality is dominant at 0.1 buckets, then optional user rate-based
    # estimate, then latency. Original approved order breaks all ties.
    ranked = sorted(candidates, key=lambda e: (-round(quality[e]*10),
                    prices[e] if use_price else 0,
                    median(times[e]) if use_time else 0, ordered.index(e)))
    rest = [e for e in ordered if e not in candidates]
    detail = ", ".join(f"{e}: {sum(r.outcome=='passed' for r in samples[e])}/{len(samples[e])}" for e in ranked)
    return ranked+rest, "Validated routing: " + detail + ("; user-rate estimates used" if use_price else "; cost unknown")


def paired_evidence_order(ordered: list[str], readiness: set[str], trials, rates) -> tuple[list[str], str]:
    """Only conclusive, complete, same-input live-cli pairs may alter ranking.

    Duplicate engine/pair records invalidate the pair rather than amplifying
    evidence. The operator imports a local benchmark report; mode is a label,
    not independent attestation of model identity or provider billing.
    """
    from statistics import median
    candidates = [e for e in ordered if e in readiness and "code" in REGISTRY[e].roles]
    by_pair = {}
    for trial in trials:
        if trial.mode != "live-cli" or trial.engine not in candidates:
            continue
        by_pair.setdefault(trial.pairId, []).append(trial)
    complete = []
    for group in by_pair.values():
        if (len(group) == len(candidates) and {t.engine for t in group} == set(candidates)
                and len({t.caseId for t in group}) == 1
                and all(t.outcome in ("passed", "rejected") for t in group)):
            complete.append(group)
    if len(candidates) < 2 or len(complete) < 3:
        return ordered, "Paired benchmark routing: fewer than 3 comparable live CLI pairs; preserve approved order"
    samples = {e:[next(t for t in group if t.engine==e) for group in complete] for e in candidates}
    quality = {e:sum(t.outcome=="passed" for t in samples[e]) for e in candidates}
    prices = {}
    for e in candidates:
        if e in rates and all(t.inputTokens is not None and t.outputTokens is not None for t in samples[e]):
            rate = rates[e]
            prices[e] = median((t.inputTokens*rate.inputPerMillion+t.outputTokens*rate.outputPerMillion)/1e6 for t in samples[e])
    use_price = len(prices)==len(candidates)
    rank = sorted(candidates,key=lambda e:(-quality[e], prices[e] if use_price else 0,
                                            median(t.durationMs for t in samples[e]), ordered.index(e)))
    detail = ", ".join(f"{e}: {quality[e]}/{len(complete)}" for e in rank)
    return rank+[e for e in ordered if e not in rank], "Paired benchmark routing: "+detail+("; user-rate estimates" if use_price else "; cost unknown")
