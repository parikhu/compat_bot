"""FastAPI webhook for a two-stage, human-in-the-loop backward-compatibility workflow.

  Stage 1 (audit): a PR is labeled `risk:breaking-change`, so we open a Devin
    session that comments on the PR with whether the change can be kept
    backward-compatible.
  Stage 2 (apply): a maintainer replies `/devin apply`, so we open a Devin
    session that commits the compatibility shim onto the PR's branch.

Devin authors every comment and commit through its own GitHub identity, so this
service never needs a GitHub token of its own.
"""

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request

from .config import get_settings
from .devin import DevinClient, build_apply_prompt, build_audit_prompt
from .github import verify_signature
from .observability import (
    Stats,
    bucket,
    fetch_session_states,
    log_event,
    observe,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    app.state.settings = s
    app.state.devin = DevinClient(s.devin_api_key, s.devin_org_id)
    app.state.handled = set()  # (repo, pr, stage) tuples we've already dispatched, so redeliveries don't double-fire
    app.state.stats = Stats()
    log_event("ready")
    try:
        yield
    finally:
        await app.state.devin.aclose()


app = FastAPI(title="Compat-bot", lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


async def _live_states(request, timeline) -> dict:
    """Fetch the live Devin state for every session referenced in `timeline`."""
    session_ids = [s["session_id"] for s in timeline if s.get("session_id")]
    if not session_ids:
        return {}
    return await fetch_session_states(request.app.state.devin, session_ids)


@app.get("/stats")
async def stats(request: Request) -> dict:
    """Leader-facing scoreboard: throughput, task outcomes, reliability, guardrails.
    Each session's live Devin state is folded onto the dispatch counters, so the
    numbers reflect real remediation, not just webhooks that fired. `/pipeline`
    shows the same data per PR."""
    st = request.app.state.stats
    states = await _live_states(request, st.timeline)
    return st.snapshot(states)


@app.get("/pipeline")
async def pipeline(request: Request) -> dict:
    """Per-PR trace: webhook receipt -> guardrail decision -> Devin dispatch. Each
    dispatched step is enriched with its session's live status and any PR it
    opened, so you can follow one PR end to end instead of off aggregate counters."""
    timeline = list(request.app.state.stats.timeline)
    states = await _live_states(request, timeline)

    pipelines: dict[str, list[dict]] = {}
    for step in timeline:
        key = f"{step.get('repo')}#{step['pr']}"
        entry = {k: v for k, v in step.items() if k not in ("repo", "pr")}
        sid = step.get("session_id")
        if sid and sid in states:
            data = states[sid]
            if data is None:
                entry["session_status"] = "unavailable"
            else:
                entry["session_status"] = data.get("status") or "unknown"
                entry["session_state"] = bucket(entry["session_status"])
                prs = [pr.get("pr_url") for pr in (data.get("pull_requests") or []) if pr.get("pr_url")]
                if prs:
                    entry["pull_requests"] = prs
        pipelines.setdefault(key, []).append(entry)
    return {"pipelines": pipelines}


@app.post("/webhooks/github")
async def github_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
) -> dict:
    s = request.app.state.settings
    body = await request.body()

    if not verify_signature(s.github_webhook_secret, body, x_hub_signature_256):
        observe(request, "signature_rejected", level="warning")
        raise HTTPException(status_code=401, detail="invalid signature")

    payload = json.loads(body)
    if x_github_event == "pull_request":
        return await _handle_pull_request(request, s, payload)
    if x_github_event == "issue_comment":
        return await _handle_issue_comment(request, s, payload)
    observe(request, "skipped", reason="ignored_event")
    return {"handled": False, "reason": "ignored_event"}


async def _dispatch(request, *, repo: str, number: int, stage: str, prompt: str,
                    actor: str | None = None) -> dict:
    """Idempotently create a Devin session for one stage."""
    key = (repo, number, stage)
    if key in request.app.state.handled:
        observe(request, "deduped", repo=repo, pr=number, stage=stage)
        return {"handled": False, "reason": "already_dispatched"}
    request.app.state.handled.add(key)
    try:
        session = await request.app.state.devin.create_session(
            prompt=prompt,
            repo=repo,
            title=f"compat {stage}: {repo}#{number}",
            tags=["superset-compat", stage, f"pr-{number}"],
        )
    except Exception as exc:
        request.app.state.handled.discard(key)  # release so a redelivery can retry
        observe(request, "dispatch_failed", level="error", repo=repo, pr=number, stage=stage,
                error=type(exc).__name__)
        raise
    observe(request, "dispatched", repo=repo, pr=number, stage=stage,
            session_id=session["session_id"], actor=actor)
    return {"handled": True, "stage": stage,
            "session_id": session["session_id"], "session_url": session["url"]}


async def _handle_pull_request(request, s, payload) -> dict:
    """Dispatch the audit stage when a PR is labeled, or opened/reopened while
    already carrying the label."""
    action = payload.get("action")
    pr = payload.get("pull_request") or {}
    repo = (payload.get("repository") or {}).get("full_name")
    number = pr.get("number")

    if number is not None:
        observe(request, "received", repo=repo, pr=number, stage="audit",
                trigger=f"pull_request.{action}", actor=(pr.get("user") or {}).get("login"))

    if action == "labeled":
        triggered = (payload.get("label") or {}).get("name") == s.breaking_label
    elif action in ("opened", "reopened"):
        triggered = any(lbl.get("name") == s.breaking_label for lbl in pr.get("labels", []))
    else:
        triggered = False

    if not triggered:
        reason = "wrong_label" if action == "labeled" else "no_trigger"
        observe(request, "skipped", repo=repo, pr=number, stage="audit", reason=reason)
        return {"handled": False, "reason": reason}

    author = pr["user"]["login"]
    if author in s.bots:
        observe(request, "skipped", repo=repo, pr=number, stage="audit", reason="bot_author", actor=author)
        return {"handled": False, "reason": "bot_author"}

    prompt = build_audit_prompt(repo, number, pr["title"], pr["head"]["ref"], s.apply_command)
    return await _dispatch(request, repo=repo, number=number, stage="audit", prompt=prompt, actor=author)


async def _handle_issue_comment(request, s, payload) -> dict:
    """Dispatch the apply stage when a maintainer comments `/devin apply` on the PR."""
    repo = (payload.get("repository") or {}).get("full_name")
    issue = payload.get("issue") or {}
    number = issue.get("number")

    if number is not None:
        observe(request, "received", repo=repo, pr=number, stage="apply",
                trigger=f"issue_comment.{payload.get('action')}",
                actor=((payload.get('comment') or {}).get('user') or {}).get('login'))

    if payload.get("action") != "created":
        observe(request, "skipped", repo=repo, pr=number, stage="apply", reason="ignored_comment_action")
        return {"handled": False, "reason": "ignored_comment_action"}

    if "pull_request" not in issue:
        observe(request, "skipped", repo=repo, pr=number, stage="apply", reason="comment_not_pr")
        return {"handled": False, "reason": "comment_not_pr"}

    comment = payload.get("comment") or {}
    if not (comment.get("body") or "").strip().lower().startswith(s.apply_command.lower()):
        observe(request, "skipped", repo=repo, pr=number, stage="apply", reason="not_apply_command")
        return {"handled": False, "reason": "not_apply_command"}

    commenter = (comment.get("user") or {}).get("login")
    if commenter in s.bots:
        observe(request, "skipped", repo=repo, pr=number, stage="apply", reason="bot_commenter", actor=commenter)
        return {"handled": False, "reason": "bot_commenter"}
    if comment.get("author_association") not in s.approvers:
        observe(request, "skipped", level="warning", repo=repo, pr=number, stage="apply",
                reason="unauthorized_approver", actor=commenter)
        return {"handled": False, "reason": "unauthorized_approver"}

    # The issue_comment payload carries the PR title but not its head branch, so
    # Devin resolves the branch by inspecting PR #number itself.
    prompt = build_apply_prompt(repo, number, issue.get("title", f"PR #{number}"))
    return await _dispatch(request, repo=repo, number=number, stage="apply", prompt=prompt, actor=commenter)
