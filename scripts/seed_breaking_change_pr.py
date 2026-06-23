"""Seed a labeled breaking-change PR in the fork, mirroring apache/superset#40931.

Recreates the upstream PR's end state on a branch via the GitHub Git Data API
(no clone), opens it against the fork's default branch, and labels it
`risk:breaking-change` -- the "issue" the automation remediates.

Env (from .env): GITHUB_TOKEN.
Usage:
  python scripts/seed_breaking_change_pr.py            # seed + apply the label
  python scripts/seed_breaking_change_pr.py --no-label # seed only; you label it
    by hand to fire the webhook (the label is still ensured to exist in the repo
    so it shows up in GitHub's label dropdown).
"""

import json
import os
import sys
import urllib.error
import urllib.request

UPSTREAM = "apache/superset"
SOURCE_PR = 40931
BRANCH = os.environ.get("SEED_BRANCH", "feat/locale-aware-currency-symbol-position")
LABEL = "risk:breaking-change"

TITLE = "fix(currency): derive default symbol position from locale when unset"
BODY = """\
### SUMMARY

Mirrors apache/superset#40931 in this fork for automation testing.

When a chart's currency control leaves the **Prefix or suffix** field empty,
`CurrencyFormatter` previously always placed the symbol as a **suffix**. This
change derives the default symbol position from the deployment locale via
`Intl.NumberFormat`, falling back to `prefix` for unknown currency codes.

**This is a backwards-incompatible change** for charts that relied on the
previous always-suffix default for an unset position. It ships with **no
opt-out / compatibility path** -- existing charts silently change rendering on
upgrade (e.g. `56.1M $` becomes `$ 56.1M` under en-US).

This PR is intentionally seeded to be remediated: a backward-compatibility
shim (an off-by-default legacy-suffix flag) should be added before this could
merge outside a breaking-release window.
"""

API = "https://api.github.com"


def gh(token, method, path, body=None):
    url = path if path.startswith("http") else f"{API}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def raw(repo, sha, path):
    url = f"https://raw.githubusercontent.com/{repo}/{sha}/{path}"
    with urllib.request.urlopen(url) as r:
        return r.read().decode()


def main():
    apply_label = "--no-label" not in sys.argv[1:]
    token = os.environ["GITHUB_TOKEN"]
    fork = os.environ.get("GITHUB_FORK", "parikhu/superset")

    # 1. Upstream PR head SHA + changed files.
    _, pr = gh(token, "GET", f"/repos/{UPSTREAM}/pulls/{SOURCE_PR}")
    head_sha = pr["head"]["sha"]
    files = []
    page = 1
    while True:
        _, batch = gh(token, "GET", f"/repos/{UPSTREAM}/pulls/{SOURCE_PR}/files?per_page=100&page={page}")
        if not batch:
            break
        files.extend(batch)
        page += 1
    changed = [f for f in files if f["status"] != "removed"]
    print(f"source PR #{SOURCE_PR} head={head_sha[:10]} files={len(changed)}")

    # 2. Fork default branch + base commit/tree.
    _, fork_repo = gh(token, "GET", f"/repos/{fork}")
    base_branch = fork_repo["default_branch"]
    _, ref = gh(token, "GET", f"/repos/{fork}/git/ref/heads/{base_branch}")
    base_commit_sha = ref["object"]["sha"]
    _, base_commit = gh(token, "GET", f"/repos/{fork}/git/commits/{base_commit_sha}")
    base_tree_sha = base_commit["tree"]["sha"]
    print(f"fork {fork} base={base_branch}@{base_commit_sha[:10]}")

    # 3. Build a tree with the upstream end-state contents.
    tree = []
    for f in changed:
        content = raw(UPSTREAM, head_sha, f["filename"])
        tree.append({"path": f["filename"], "mode": "100644", "type": "blob", "content": content})
    _, new_tree = gh(token, "POST", f"/repos/{fork}/git/trees", {"base_tree": base_tree_sha, "tree": tree})
    if "sha" not in new_tree:
        print("tree creation failed:", new_tree)
        sys.exit(1)

    # 4. Commit + branch ref.
    _, commit = gh(token, "POST", f"/repos/{fork}/git/commits", {
        "message": TITLE,
        "tree": new_tree["sha"],
        "parents": [base_commit_sha],
    })
    status, made_ref = gh(token, "POST", f"/repos/{fork}/git/refs", {
        "ref": f"refs/heads/{BRANCH}",
        "sha": commit["sha"],
    })
    if status >= 300 and "Reference already exists" in json.dumps(made_ref):
        gh(token, "PATCH", f"/repos/{fork}/git/refs/heads/{BRANCH}", {"sha": commit["sha"], "force": True})
        print(f"branch {BRANCH} updated -> {commit['sha'][:10]}")
    else:
        print(f"branch {BRANCH} created -> {commit['sha'][:10]}")

    # 5. Open the PR (or reuse existing).
    status, pr_new = gh(token, "POST", f"/repos/{fork}/pulls", {
        "title": TITLE,
        "head": BRANCH,
        "base": base_branch,
        "body": BODY,
    })
    if status >= 300:
        _, existing = gh(token, "GET", f"/repos/{fork}/pulls?head={fork.split('/')[0]}:{BRANCH}&state=open")
        if existing:
            pr_new = existing[0]
        else:
            print("PR creation failed:", pr_new)
            sys.exit(1)
    number = pr_new["number"]
    print(f"PR #{number}: {pr_new['html_url']}")

    # 6. Ensure the label exists (so it's selectable in the UI), then apply it
    #    unless --no-label was passed.
    lstatus, _ = gh(token, "GET", f"/repos/{fork}/labels/{urllib.request.quote(LABEL)}")
    if lstatus >= 300:
        gh(token, "POST", f"/repos/{fork}/labels", {"name": LABEL, "color": "d93f0b",
                                                    "description": "Issue introduces breaking changes"})
        print(f"label {LABEL!r} created")
    if apply_label:
        gh(token, "POST", f"/repos/{fork}/issues/{number}/labels", {"labels": [LABEL]})
        print(f"label {LABEL!r} applied to #{number}")
    else:
        print(f"label {LABEL!r} NOT applied (--no-label) -- label #{number} by hand to fire the webhook")
    print(f"\nDONE. Seeded breaking-change PR: {pr_new['html_url']}")


if __name__ == "__main__":
    main()
