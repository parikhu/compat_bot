"""Replay a GitHub-identical, signed webhook to the local service (no tunnel).

Finds the seeded breaking-change PR, builds the exact payload GitHub sends, signs
it with GITHUB_WEBHOOK_SECRET, and POSTs it.

Env (from .env): GITHUB_WEBHOOK_SECRET; GITHUB_TOKEN only for private forks.
Usage:
  python scripts/deliver_local.py label   # stage 1: pull_request.labeled -> audit
  python scripts/deliver_local.py apply   # stage 2: issue_comment /devin apply -> apply
  (optionally pass a URL; defaults to http://127.0.0.1:8000/webhooks/github)
"""

import hashlib
import hmac
import json
import os
import sys
import urllib.request

API = "https://api.github.com"
LABEL = "risk:breaking-change"
APPLY_COMMAND = os.environ.get("APPLY_COMMAND", "/devin apply")


def gh(token, path):
    req = urllib.request.Request(f"{API}{path}")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    with urllib.request.urlopen(req) as r:
        return json.load(r)


def _build(stage, fork, owner, pr):
    """Return (event, payload) mirroring the real GitHub webhook for the stage."""
    if stage == "label":
        payload = {
            "action": "labeled",
            "label": {"name": LABEL},
            "number": pr["number"],
            "pull_request": {
                "number": pr["number"],
                "title": pr["title"],
                "head": {"ref": pr["head"]["ref"]},
                "user": {"login": pr["user"]["login"]},
                "labels": pr["labels"],
                "html_url": pr["html_url"],
            },
            "repository": {"full_name": fork},
            "sender": {"login": owner},
        }
        return "pull_request", payload

    payload = {
        "action": "created",
        "repository": {"full_name": fork},
        "issue": {"number": pr["number"], "pull_request": {"html_url": pr["html_url"]}},
        "comment": {
            "body": APPLY_COMMAND,
            "user": {"login": owner},
            "author_association": "OWNER",
        },
        "sender": {"login": owner},
    }
    return "issue_comment", payload


def main():
    args = sys.argv[1:]
    stage = args[0] if args and args[0] in ("label", "apply") else "label"
    url = next((a for a in args if a.startswith("http")), "http://127.0.0.1:8000/webhooks/github")

    token = os.environ.get("GITHUB_TOKEN")
    secret = os.environ["GITHUB_WEBHOOK_SECRET"]
    fork = os.environ.get("GITHUB_FORK", "parikhu/superset")
    owner = fork.split("/")[0]

    prs = gh(token, f"/repos/{fork}/pulls?state=open&per_page=100")
    target = next((p for p in prs if any(l["name"] == LABEL for l in p["labels"])), None)
    if not target:
        print(f"No open PR labeled {LABEL!r} in {fork}. Seed one first.")
        sys.exit(1)

    event, payload = _build(stage, fork, owner, target)
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    print(f"delivering {stage} ({event}) for {fork}#{target['number']} -> {url}")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("X-GitHub-Event", event)
    req.add_header("X-Hub-Signature-256", sig)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req) as r:
        print(f"HTTP {r.status}")
        print(json.dumps(json.load(r), indent=2))


if __name__ == "__main__":
    main()
