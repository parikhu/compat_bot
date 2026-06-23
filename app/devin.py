"""Devin v3 client and the two prompts that drive the remediation.

  - build_audit_prompt: Devin assesses feasibility and comments. It touches no
    code and opens no PR.
  - build_apply_prompt: once a maintainer approves, Devin commits the smallest
    possible compat shim straight onto the breaking-change PR's branch, so the
    fix ships atomically with it (and only falls back to a compat PR when it
    genuinely can't push).
"""

import httpx

WIKI = "https://github.com/apache/superset/wiki/Semantic-Versioning"


def build_audit_prompt(
    repo: str, pr_number: int, pr_title: str, branch: str, apply_command: str
) -> str:
    return f"""\
You are working in the GitHub repository {repo} (a fork of apache/superset).

Pull request #{pr_number} ("{pr_title}", branch `{branch}`) is labeled
`risk:breaking-change`. AUDIT ONLY: assess whether this breaking change can be
made backward-compatible per Apache Superset's deprecation policy. Do NOT modify
code and do NOT open a pull request in this session.

FIRST, before reading anything, post a brief comment on PR #{pr_number} (from
your own Devin GitHub identity) saying that Devin is now assessing whether this
breaking change can be made backward-compatible, and include a link to this
Devin session so reviewers can follow along.

Then read:
  1. {WIKI}
  2. UPDATING.md at the repo root
  3. The full diff of PR #{pr_number}

Then post a SECOND comment on PR #{pr_number} containing:
  - Feasibility: one of FEASIBLE / PARTIAL / INFEASIBLE.
  - The decision point the change introduced and where the legacy behavior
    would be gated (file + function).
  - A 2-4 bullet summary of the smallest shim you would implement (an
    off-by-default opt-out, a one-time deprecation warning, a greppable
    `TODO: DEPRECATION` tag, an UPDATING.md entry, and a test).
  - Any risks or reasons it may be PARTIAL / INFEASIBLE.
  - A final line, exactly: "Reply `{apply_command}` to have Devin implement this."

Keep the comments concise; a reviewer should read the feasibility one in under a
minute. Put the same verdict and summary in your final structured output.
Implement nothing.
"""


def build_apply_prompt(repo: str, pr_number: int, pr_title: str) -> str:
    return f"""\
You are working in the GitHub repository {repo} (a fork of apache/superset).

Pull request #{pr_number} ("{pr_title}") is labeled `risk:breaking-change` and a
maintainer has approved making it backward-compatible. Implement the fix,
following Apache Superset's deprecation policy.

FIRST, post a brief comment on PR #{pr_number} (from your own Devin GitHub
identity) saying that Devin is now implementing the backward-compatibility shim,
and include a link to this Devin session.

Then read:
  1. {WIKI}
  2. UPDATING.md at the repo root
  3. The full diff of PR #{pr_number}, and note its head branch (call it BASE).

Implement the SMALLEST change that preserves prior behavior:
  1. Add an OFF-BY-DEFAULT opt-out (feature flag / config alias / shim) that
     restores the pre-PR behavior. Locate the single decision point the change
     introduced and gate the old behavior behind the flag there.
  2. Emit a one-time deprecation warning (the project's idiomatic equivalent)
     when the legacy path is used.
  3. Add a greppable `// TODO: DEPRECATION` (or `# TODO: DEPRECATION`) comment
     with the target removal version and instructions for the future remover.
  4. Add an UPDATING.md entry documenting the opt-out / migration path.
  5. Add a test proving the old behavior is restored when the flag is enabled,
     and that the new default behavior is unchanged when it is off.
  6. Do NOT modify unrelated code.

Then COMMIT the shim DIRECTLY onto PR #{pr_number}'s own head branch (BASE), so
the compat path ships atomically with the breaking change and the change can
never be merged without it:
  - Commit to BASE with the message
    "compat: backward-compatibility for #{pr_number}".
  - Keep it to a SINGLE, self-contained commit so a reviewer can revert just the
    shim with one `git revert` if they reject it.
  - Push to BASE. Do NOT open a separate pull request and do NOT target the
    default branch.

FALLBACK, used only if you genuinely cannot push to BASE (it lives in an external
contributor's fork, or the branch is protected): create branch
`compat/pr-{pr_number}` from BASE and open a pull request FROM it TARGETING BASE
(NOT the default branch), titled "compat: backward-compatibility for #{pr_number}".
Note in that PR that it MUST be merged before #{pr_number}, or the shim is lost.

FINALLY, post a comment on PR #{pr_number} summarizing the remediation: the
commit SHA (or fallback PR link), the files touched, the name of the
off-by-default opt-out and how to enable it, and the migration note. This comment
is the observable record of what Devin did.

If a safe shim is genuinely impossible, commit nothing; say so in a comment on
PR #{pr_number} and explain why in your final structured output instead.
"""


class DevinClient:
    def __init__(self, api_key: str, org_id: str) -> None:
        self._org = org_id
        self._client = httpx.AsyncClient(
            base_url="https://api.devin.ai/v3",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=30.0,
        )

    async def create_session(self, prompt: str, repo: str, title: str, tags: list[str]) -> dict:
        r = await self._client.post(
            f"/organizations/{self._org}/sessions",
            json={"prompt": prompt, "repos": [repo], "title": title, "tags": tags,
                  "bypass_approval": True},
        )
        r.raise_for_status()
        return r.json()

    async def get_session(self, session_id: str) -> dict:
        """Fetch one session's live state (status, status_detail, pull_requests)."""
        r = await self._client.get(f"/organizations/{self._org}/sessions/{session_id}")
        r.raise_for_status()
        return r.json()

    async def aclose(self) -> None:
        await self._client.aclose()
