"""Approval of relaxed governance.

When a pull request widens what data may be used for (more purposes, uses,
providers or regions, longer retention, no erasure, a declassified field, a
weaker policy pack), someone listed in ``approvers`` must approve it. The
approvers are read from the *base* branch, so a pull request cannot approve
itself by editing the list.

SchemaBot itself never calls the GitHub API. The Action fetches the pull
request's reviews (and, when its token can, the members of approver teams)
into a JSON file and passes it with ``--reviews``. Without that file, or when a
team's members cannot be read, a relaxation is reported as a warning instead
of blocking.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .contract import Contract
from .governance import PolicyPack


@dataclass
class Reviews:
    """Who approved the pull request, and the members of the approver teams the token could read."""

    approved_by: set[str] = field(default_factory=set)
    teams: dict[str, set[str]] = field(default_factory=dict)  # "org/team" -> logins

    @classmethod
    def from_data(cls, data: object) -> "Reviews":
        """Build from raw GitHub reviews (a list) or ``{"reviews": [...], "teams": {...}}``."""
        teams_raw: dict = {}
        reviews_raw: object = data
        if isinstance(data, dict):
            reviews_raw = data.get("reviews", [])
            teams_raw = data.get("teams") or {}
        if not isinstance(reviews_raw, list) or not isinstance(teams_raw, dict):
            raise ValueError("expected a list of reviews or {\"reviews\": [...], \"teams\": {...}}")
        # The latest approving or blocking review of each user counts; comments do not change it.
        state: dict[str, str] = {}
        for review in reviews_raw:
            if not isinstance(review, dict):
                continue
            login = ((review.get("user") or {}).get("login") or "").lower()
            verdict = (review.get("state") or "").upper()
            if login and verdict in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                state[login] = verdict
        return cls(
            approved_by={u for u, s in state.items() if s == "APPROVED"},
            teams={
                str(k).lstrip("@").lower(): {str(m).lower() for m in (v or [])}
                for k, v in teams_raw.items()
            },
        )


def load_reviews(path: str | Path) -> Reviews:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read reviews from {path}: {exc}") from exc
    return Reviews.from_data(data)


@dataclass
class Verdict:
    approved_by: list[str]  # "alice", or "alice (@acme/privacy)"
    unresolved: list[str]  # approver teams whose members could not be read


def check_approvers(required: list[str], reviews: Reviews) -> Verdict:
    approved: list[str] = []
    unresolved: list[str] = []
    for entry in required:
        name = entry.strip().lstrip("@").lower()
        if "/" in name:
            members = reviews.teams.get(name)
            if members is None:
                unresolved.append(f"@{name}")
                continue
            approved += [f"{u} (@{name})" for u in sorted(members & reviews.approved_by)]
        elif name in reviews.approved_by:
            approved.append(name)
    return Verdict(sorted(set(approved)), unresolved)


def _widened(label: str, old: list[str], new: list[str]) -> list[str]:
    """An allow-list got wider: new entries, or emptied (which means no restriction)."""
    if old and not new:
        return [f"{label} removed (was {', '.join(old)}), so any value is allowed"]
    added = sorted(set(new) - set(old))
    if old and added:
        return [f"{label} added {', '.join(added)}"]
    return []


def contract_relaxations(base: Contract, head: Contract | None) -> list[str]:
    """How ``head`` loosens the governance ``base`` declared; empty when it does not."""
    old = base.governance
    if old is None:
        return []
    if head is None:
        return ["contract deleted, so its governance no longer applies"]
    new = head.governance
    if new is None:
        return ["governance block removed"]
    out: list[str] = []
    out += _widened("purposes", old.purposes, new.purposes)
    out += _widened("allowedUses", list(old.allowed_uses), list(new.allowed_uses))
    out += _widened("allowedProviders", old.allowed_providers, new.allowed_providers)
    out += _widened("residency", old.residency, new.residency)
    old_ret, new_ret = old.retention, new.retention
    if old_ret and old_ret.erasure and not (new_ret and new_ret.erasure):
        out.append("erasure no longer required")
    old_days = old_ret.days if old_ret else None
    new_days = new_ret.days if new_ret else None
    if old_days is not None and (new_days is None or new_days > old_days):
        out.append(f"retention extended from {old_days} days to {f'{new_days} days' if new_days else 'no limit'}")
    if old.deletion and not new.deletion:
        out.append("deletion path removed")
    if old.legal_basis and new.legal_basis != old.legal_basis:
        out.append(f"legalBasis changed from {old.legal_basis} to {new.legal_basis or 'none'}")
    removed = sorted(set(old.approvers) - set(new.approvers))
    if removed:
        out.append(f"approvers removed: {', '.join(removed)}")
    for f in base.fields:
        after = head.field(f.name)
        if f.sensitive and after is not None and not after.sensitive:
            out.append(f"`{f.name}` no longer classified {f.classification}")
    return out


def policy_relaxations(base: PolicyPack | None, head: PolicyPack | None) -> list[str]:
    if base is None:
        return []
    if head is None:
        return ["policy pack deleted"]
    out: list[str] = []
    if base.require_governance and not head.require_governance:
        out.append("requireGovernance turned off")
    old_forbidden = {(r.classification.lower(), u) for r in base.forbidden_uses for u in r.uses}
    new_forbidden = {(r.classification.lower(), u) for r in head.forbidden_uses for u in r.uses}
    for cls, use in sorted(old_forbidden - new_forbidden):
        out.append(f"{use} no longer forbidden for {cls}")
    new_allowed = {r.classification.lower(): {p.lower() for p in r.providers} for r in head.allowed_providers}
    for rule in base.allowed_providers:
        cls = rule.classification.lower()
        if cls not in new_allowed:
            out.append(f"provider allow-list for {cls} removed")
            continue
        added = sorted(new_allowed[cls] - {p.lower() for p in rule.providers})
        if added:
            out.append(f"{', '.join(added)} allowed for {cls}")
    removed = sorted(set(base.approvers) - set(head.approvers))
    if removed:
        out.append(f"approvers removed: {', '.join(removed)}")
    return out
