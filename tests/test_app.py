"""Lightweight tests: HMAC verification, prompt content, and webhook routing.

The Devin client is monkeypatched so no real session is created.
"""

import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.devin import build_apply_prompt, build_audit_prompt
from app.github import verify_signature

SECRET = "test-secret"


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


# --- HMAC ---

def test_signature_ok():
    body = b'{"a":1}'
    assert verify_signature(SECRET, body, _sign(body))


def test_signature_bad_secret():
    body = b'{"a":1}'
    assert not verify_signature("other", body, _sign(body))


def test_signature_missing():
    assert not verify_signature(SECRET, b"{}", None)


# --- prompts ---

def test_apply_prompt_commits_to_branch_with_pr_fallback():
    p = build_apply_prompt("o/superset", 7, "feat: x")
    assert "Semantic-Versioning" in p
    assert "TODO: DEPRECATION" in p
    assert "UPDATING.md" in p
    assert "head branch" in p          # Devin resolves the target branch itself
    assert "COMMIT" in p               # primary: commit the shim onto the branch
    assert "atomically" in p
    assert "compat/pr-7" in p          # fallback PR only when it can't push
    assert "fallback" in p.lower()
    assert "session" in p.lower()      # Devin posts its own status comment


def test_audit_prompt_assesses_only_and_invites_apply():
    p = build_audit_prompt("o/superset", 7, "feat: x", "feat-x", "/devin apply")
    assert "AUDIT ONLY" in p
    assert "do NOT open a pull request" in p
    assert "FEASIBLE" in p
    assert "/devin apply" in p
    assert "comment on PR" in p        # Devin, not the service, comments
    assert "session" in p.lower()


# --- webhook routing (with a fake Devin client) ---

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DEVIN_API_KEY", "cog_x")
    monkeypatch.setenv("DEVIN_ORG_ID", "org-x")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)

    from app import main

    created = []

    class FakeDevin:
        def __init__(self, *a, **k):
            # session_id -> live state returned by get_session (defaults to running)
            self.states = {}

        async def create_session(self, prompt, repo, title, tags):
            sid = f"devin-{len(created) + 1}"
            created.append({"repo": repo, "tags": tags, "prompt": prompt, "session_id": sid})
            return {"session_id": sid, "url": f"https://app.devin.ai/sessions/{sid}"}

        async def get_session(self, session_id):
            return self.states.get(
                session_id, {"status": "running", "status_detail": "working", "pull_requests": []}
            )

        async def aclose(self):
            pass

    monkeypatch.setattr(main, "DevinClient", FakeDevin)

    # Context manager runs the lifespan (which sets app.state).
    with TestClient(main.app) as c:
        c._created = created
        yield c


def _labeled_payload(label="risk:breaking-change", author="alice"):
    return {
        "action": "labeled",
        "label": {"name": label},
        "repository": {"full_name": "parikhu/superset"},
        "pull_request": {
            "number": 1, "title": "feat: x", "head": {"ref": "feat-x"},
            "user": {"login": author},
        },
    }


def _opened_payload(labels=("risk:breaking-change",), author="alice"):
    return {
        "action": "opened",
        "repository": {"full_name": "parikhu/superset"},
        "pull_request": {
            "number": 2, "title": "feat: y", "head": {"ref": "feat-y"},
            "user": {"login": author},
            "labels": [{"name": n} for n in labels],
        },
    }


def _comment_payload(body="/devin apply", association="OWNER", author="alice", is_pr=True):
    issue = {"number": 1, "title": "feat: x"}
    if is_pr:
        issue["pull_request"] = {"url": "https://api.github.com/..."}
    return {
        "action": "created",
        "repository": {"full_name": "parikhu/superset"},
        "issue": issue,
        "comment": {"body": body, "user": {"login": author}, "author_association": association},
    }


def _post(client, payload, event="pull_request"):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/github", content=body,
        headers={"X-GitHub-Event": event, "X-Hub-Signature-256": _sign(body),
                 "Content-Type": "application/json"},
    )


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_bad_signature_401(client):
    body = json.dumps(_labeled_payload()).encode()
    r = client.post("/webhooks/github", content=body,
                    headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": "sha256=bad"})
    assert r.status_code == 401


def test_labeled_dispatches_audit(client):
    r = _post(client, _labeled_payload())
    assert r.json()["handled"] is True
    assert r.json()["stage"] == "audit"
    assert len(client._created) == 1
    assert "audit" in client._created[0]["tags"]


def test_wrong_label_ignored(client):
    r = _post(client, _labeled_payload(label="size/M"))
    assert r.json()["handled"] is False
    assert client._created == []


def test_bot_skipped(client):
    r = _post(client, _labeled_payload(author="dependabot[bot]"))
    assert r.json()["handled"] is False
    assert client._created == []


def test_idempotent_audit(client):
    _post(client, _labeled_payload())
    r2 = _post(client, _labeled_payload())
    assert r2.json()["handled"] is False
    assert len(client._created) == 1


def test_opened_with_label_dispatches(client):
    r = _post(client, _opened_payload())
    assert r.json()["handled"] is True
    assert len(client._created) == 1


def test_opened_without_label_ignored(client):
    r = _post(client, _opened_payload(labels=("size/M",)))
    assert r.json()["handled"] is False
    assert client._created == []


# --- apply stage (the human-in-the-loop /devin apply) ---

def test_apply_comment_dispatches_apply(client):
    r = _post(client, _comment_payload(), event="issue_comment")
    assert r.json()["handled"] is True
    assert r.json()["stage"] == "apply"
    assert "apply" in client._created[0]["tags"]


def test_apply_comment_unauthorized_approver(client):
    r = _post(client, _comment_payload(association="NONE"), event="issue_comment")
    assert r.json()["handled"] is False
    assert client._created == []


def test_apply_comment_wrong_command_ignored(client):
    r = _post(client, _comment_payload(body="lgtm, ship it"), event="issue_comment")
    assert r.json()["handled"] is False
    assert client._created == []


def test_apply_comment_not_on_pr_ignored(client):
    r = _post(client, _comment_payload(is_pr=False), event="issue_comment")
    assert r.json()["handled"] is False
    assert client._created == []


def test_apply_comment_idempotent(client):
    _post(client, _comment_payload(), event="issue_comment")
    r2 = _post(client, _comment_payload(), event="issue_comment")
    assert r2.json()["handled"] is False
    assert len(client._created) == 1


def test_audit_then_apply_runs_both_stages(client):
    _post(client, _labeled_payload())
    _post(client, _comment_payload(), event="issue_comment")
    stages = {c["tags"][1] for c in client._created}
    assert stages == {"audit", "apply"}


def test_dispatch_failure_releases_key_for_retry(client):
    async def boom(*a, **k):
        raise RuntimeError("devin unavailable")

    client.app.state.devin.create_session = boom
    with pytest.raises(RuntimeError):
        _post(client, _labeled_payload())

    # key was released on failure, so a redelivery with a healthy Devin retries
    retried = []

    async def ok(prompt, repo, title, tags):
        retried.append(1)
        return {"session_id": "devin-retry", "url": "https://app.devin.ai/sessions/devin-retry"}

    client.app.state.devin.create_session = ok
    r = _post(client, _labeled_payload())
    assert r.json()["handled"] is True
    assert len(retried) == 1


# --- /stats ---

def test_stats_throughput(client):
    _post(client, _labeled_payload())                          # audit
    _post(client, _comment_payload(), event="issue_comment")   # apply (same PR #1)
    s = client.get("/stats").json()
    assert s["throughput"]["audits_dispatched"] == 1
    assert s["throughput"]["applies_dispatched"] == 1
    assert s["throughput"]["compat_prs_opened"] == 0
    assert s["tasks"]["active"] == 2                           # both sessions running
    assert s["reliability"]["dispatch_failed"] == 0
    assert s["last_event_at"] is not None


def test_stats_reports_task_outcomes_and_prs(client):
    _post(client, _labeled_payload())                          # devin-1 (audit)
    _post(client, _comment_payload(), event="issue_comment")   # devin-2 (apply)
    client.app.state.devin.states = {
        "devin-1": {"status": "exit", "pull_requests": []},
        "devin-2": {"status": "running",
                    "pull_requests": [{"pr_url": "https://github.com/o/superset/pull/45"}]},
    }
    s = client.get("/stats").json()
    assert s["tasks"] == {"active": 1, "completed": 1, "failed": 0}
    assert s["throughput"]["compat_prs_opened"] == 1


def test_stats_marks_unavailable_session(client):
    _post(client, _labeled_payload())

    async def boom(session_id):
        raise RuntimeError("devin unavailable")

    client.app.state.devin.get_session = boom
    s = client.get("/stats").json()
    assert s["reliability"]["sessions_unavailable"] == 1


def test_stats_counts_guardrails(client):
    _post(client, _labeled_payload(author="dependabot[bot]"))                    # bot_author
    _post(client, _comment_payload(association="NONE"), event="issue_comment")   # unauthorized
    _post(client, _labeled_payload())
    _post(client, _labeled_payload())                                           # redelivery -> deduped
    s = client.get("/stats").json()
    assert s["guardrails"]["skipped_bot"] == 1
    assert s["guardrails"]["skipped_unauthorized"] == 1
    assert s["guardrails"]["deduped"] == 1


# --- /pipeline (the per-PR end-to-end trace) ---

def test_pipeline_traces_full_path_webhook_to_session(client):
    # Stage 1 then stage 2 on the same PR #1.
    _post(client, _labeled_payload())                          # received + dispatched (audit)
    _post(client, _comment_payload(), event="issue_comment")   # received + dispatched (apply)
    client.app.state.devin.states = {
        "devin-1": {"status": "exit", "status_detail": "finished", "pull_requests": []},
        "devin-2": {"status": "running", "status_detail": "working",
                    "pull_requests": [{"pr_url": "https://github.com/o/superset/pull/45", "pr_state": "open"}]},
    }
    trace = client.get("/pipeline").json()["pipelines"]["parikhu/superset#1"]

    events = [s["event"] for s in trace]
    assert events == ["received", "dispatched", "received", "dispatched"]
    assert trace[0]["trigger"] == "pull_request.labeled"      # path starts at the webhook
    assert trace[2]["trigger"] == "issue_comment.created"

    audit, apply_ = trace[1], trace[3]                        # dispatched steps enriched live
    assert audit["stage"] == "audit" and audit["session_status"] == "exit"
    assert audit["session_state"] == "completed"
    assert apply_["stage"] == "apply" and apply_["session_state"] == "active"
    assert apply_["pull_requests"] == ["https://github.com/o/superset/pull/45"]


def test_pipeline_records_guardrail_skips_in_trace(client):
    _post(client, _comment_payload(association="NONE"), event="issue_comment")  # unauthorized
    trace = client.get("/pipeline").json()["pipelines"]["parikhu/superset#1"]
    assert [s["event"] for s in trace] == ["received", "skipped"]
    assert trace[1]["reason"] == "unauthorized_approver"


def test_pipeline_marks_unreachable_session(client):
    _post(client, _labeled_payload())

    async def boom(session_id):
        raise RuntimeError("devin unavailable")

    client.app.state.devin.get_session = boom
    trace = client.get("/pipeline").json()["pipelines"]["parikhu/superset#1"]
    dispatched = next(s for s in trace if s["event"] == "dispatched")
    assert dispatched["session_status"] == "unavailable"
