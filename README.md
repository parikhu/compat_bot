# Compat-bot

A two-stage Devin solution for keeping breaking changes backward-compatible.

1. **Audit** — when a PR is labeled `risk:breaking-change`, Devin reads the diff
   and Superset's policy and comments whether the change can be made
   backward-compatible. It writes no code.
2. **Apply** — when a maintainer replies `/devin apply`, Devin writes the
   compatibility shim and commits it onto the PR's branch.

Devin authors every comment and commit through its own GitHub identity, so the
service holds no GitHub token.

![Backward compatibility sequence diagram](Cognition%20Take%20Home%201.png)

## Setup

### Prerequisites

- Python 3.11+ (or Docker)
- A fork of [Apache Superset](https://github.com/apache/superset) in your GitHub org,
  added to Devin's GitHub connection
- [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)
  (`brew install cloudflared`)

### 1. Credentials

```bash
cp .env.example .env
```

Fill in:

- `DEVIN_API_KEY` (`cog_...`) and `DEVIN_ORG_ID` (`org-...`) — the only credentials the service needs.
- `GITHUB_WEBHOOK_SECRET` — a random string you pick; generate with
  `python -c "import secrets; print(secrets.token_hex(32))"`.
- `GITHUB_TOKEN` — optional, only used by the seed script (needs `repo` scope).

### 2. Start the service

```bash
docker compose up --build        # listens on :8000
```

Or with a virtualenv:

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --port 8000
```

### 3. Open a tunnel

```bash
cloudflared tunnel --url http://localhost:8000
```

Copy the `https://<random>.trycloudflare.com` URL (leave it running).

### 4. Register the webhook

On your fork: **Settings → Webhooks → Add webhook**

- **Payload URL:** `https://<random>.trycloudflare.com/webhooks/github`
- **Content type:** `application/json` (not the default form-encoded)
- **Secret:** your `GITHUB_WEBHOOK_SECRET`
- **Events:** **Pull requests** and **Issue comments**

### 5. Seed a breaking-change PR

```bash
set -a && . ./.env && set +a
GITHUB_FORK=your-org/superset python3 scripts/seed_breaking_change_pr.py --no-label
```

Recreates [apache/superset#40931](https://github.com/apache/superset/pull/40931) as a PR in your fork.

### 6. Run it

- Label the PR `risk:breaking-change` → Devin audits and comments.
- Reply `/devin apply` → Devin commits the shim onto the branch.

Check progress: `curl -s localhost:8000/stats | jq` and `curl -s localhost:8000/pipeline | jq`.

### No tunnel?

Replay signed webhooks locally instead (seed *with* the label first):

```bash
GITHUB_FORK=your-org/superset python3 scripts/seed_breaking_change_pr.py
python3 scripts/deliver_local.py label
python3 scripts/deliver_local.py apply
```

## Tests

```bash
.venv/bin/python -m pytest -q
```
