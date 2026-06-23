"""Observability: structured event logging, in-memory stats, and the helpers
that join live Devin session state onto the per-PR trace.
"""

import asyncio
import json
import logging
from collections import Counter, deque
from datetime import datetime, timezone

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("Compat-bot")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_event(event: str, level: str = "info", **fields) -> None:
    """Emit one structured JSON log line (null fields dropped)."""
    record = {"ts": _now_iso(), "level": level, "event": event}
    record.update({k: v for k, v in fields.items() if v is not None})
    log.log(getattr(logging, level.upper(), logging.INFO), json.dumps(record))


class Stats:
    """In-memory counters behind `/stats`."""

    def __init__(self) -> None:
        self.last_event_at: str | None = None
        self.events: Counter = Counter()
        self.dispatched: Counter = Counter()  # by stage
        self.skips: Counter = Counter()       # by reason
        # Ordered, per-PR trace: every step from webhook receipt to dispatch.
        # Live session status / opened PRs are joined onto this in /pipeline.
        self.timeline: deque[dict] = deque(maxlen=500)

    def record(self, event: str, *, stage: str | None = None, reason: str | None = None,
               session_id: str | None = None, repo: str | None = None, pr: int | None = None,
               actor: str | None = None, trigger: str | None = None) -> None:
        ts = _now_iso()
        self.events[event] += 1
        self.last_event_at = ts
        if event == "dispatched" and stage:
            self.dispatched[stage] += 1
        if event == "skipped" and reason:
            self.skips[reason] += 1
        if pr is not None:  # attribute the step to its PR's trace
            step = {"ts": ts, "event": event, "repo": repo, "pr": pr, "stage": stage,
                    "reason": reason, "session_id": session_id, "actor": actor, "trigger": trigger}
            self.timeline.append({k: v for k, v in step.items() if v is not None})

    def snapshot(self, session_states: dict | None = None) -> dict:
        """Roll the counters up for `/stats`. `session_states` maps each
        session_id to its live Devin state (or None when unreachable); folding it
        in turns raw dispatch counts into real outcomes: how many sessions are
        running, done, or failed, and how many compat PRs actually landed.
        """
        states = session_states or {}
        tasks: Counter = Counter()
        compat_prs: set[str] = set()
        unavailable = 0
        for data in states.values():
            if data is None:
                unavailable += 1
                continue
            tasks[bucket(data.get("status") or "")] += 1
            for pr in data.get("pull_requests") or []:
                if pr.get("pr_url"):
                    compat_prs.add(pr["pr_url"])

        return {
            "last_event_at": self.last_event_at,
            "throughput": {
                "audits_dispatched": self.dispatched["audit"],
                "applies_dispatched": self.dispatched["apply"],
                "compat_prs_opened": len(compat_prs),
            },
            "tasks": {
                "active": tasks["active"],
                "completed": tasks["completed"],
                "failed": tasks["failed"],
            },
            "reliability": {
                "dispatch_failed": self.events["dispatch_failed"],
                "sessions_unavailable": unavailable,
            },
            "guardrails": {
                "deduped": self.events["deduped"],
                "skipped_bot": self.skips["bot_author"] + self.skips["bot_commenter"],
                "skipped_unauthorized": self.skips["unauthorized_approver"],
                "signature_rejected": self.events["signature_rejected"],
            },
        }


def observe(request, event: str, level: str = "info", **fields) -> None:
    """Log one structured line and tally it into in-memory stats."""
    log_event(event, level, **fields)
    request.app.state.stats.record(
        event, stage=fields.get("stage"), reason=fields.get("reason"),
        session_id=fields.get("session_id"), repo=fields.get("repo"), pr=fields.get("pr"),
        actor=fields.get("actor"), trigger=fields.get("trigger"),
    )


# Devin session.status -> coarse lifecycle bucket.
_ACTIVE_STATUSES = {"new", "claimed", "running", "resuming"}


def bucket(status: str) -> str:
    if status == "exit":
        return "completed"
    if status == "error":
        return "failed"
    if status == "suspended":
        return "suspended"
    if status in _ACTIVE_STATUSES:
        return "active"
    return "unknown"


async def fetch_session_states(devin, session_ids: list[str]) -> dict:
    """session_id -> live Devin state, or None if unreachable. Fetched concurrently."""
    async def fetch(sid: str):
        try:
            return sid, await devin.get_session(sid)
        except Exception:
            return sid, None

    return dict(await asyncio.gather(*(fetch(sid) for sid in session_ids)))
