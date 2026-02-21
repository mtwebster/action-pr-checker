#!/usr/bin/env python3

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

APP_NAME = "action-pr-checker"

def get_dirs():
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))

    return {
        "config": config_home / APP_NAME,
        "state": state_home / APP_NAME,
        "data": data_home / APP_NAME,
    }

def setup_logging(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    log_file = state_dir / "reviewer.log"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_file),
            logging.StreamHandler(sys.stderr),
        ],
    )

def load_config(dirs):
    config_path = dirs["config"] / "config.yml"

    if not config_path.exists():
        example = dirs["data"] / "config.yml.example"
        logging.error("Config not found: %s", config_path)
        logging.error("Copy the example and fill in your token:")
        logging.error("  mkdir -p %s", dirs["config"])
        logging.error("  cp %s %s", example, config_path)
        sys.exit(1)

    with open(config_path) as f:
        config = yaml.safe_load(f)

    token = config.get("github_token") or os.environ.get("GITHUB_TOKEN", "")
    if not token:
        logging.error("No GitHub token configured. Set github_token in config.yml or GITHUB_TOKEN env var.")
        sys.exit(1)

    config["github_token"] = token
    config.setdefault("repo", "linuxmint/cinnamon-spices-actions")
    config.setdefault("poll_interval", 300)
    config.setdefault("model", "sonnet")

    return config

def load_state(state_dir):
    state_file = state_dir / "state.json"
    if state_file.exists():
        with open(state_file) as f:
            return json.load(f)
    return {}

def save_state(state_dir, state):
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / "state.json"
    with open(state_file, "w") as f:
        json.dump(state, f, indent=2)

class GitHubAPI:
    def __init__(self, token, repo):
        self.token = token
        self.repo = repo
        self.base_url = f"https://api.github.com/repos/{repo}"
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        })

    def _request(self, method, endpoint, **kwargs):
        url = f"{self.base_url}{endpoint}"
        resp = self.session.request(method, url, **kwargs)

        remaining = resp.headers.get("X-RateLimit-Remaining")
        if remaining is not None and int(remaining) < 10:
            reset_time = int(resp.headers.get("X-RateLimit-Reset", 0))
            wait = max(0, reset_time - int(time.time())) + 1
            logging.warning("Rate limit low (%s remaining), sleeping %ds", remaining, wait)
            time.sleep(wait)

        resp.raise_for_status()
        return resp.json()

    def list_open_prs(self):
        return self._request("GET", "/pulls?state=open&sort=updated&per_page=100")

    def get_pr_files(self, pr_number):
        return self._request("GET", f"/pulls/{pr_number}/files?per_page=100")

    def post_comment(self, pr_number, body):
        data = self._request("POST", f"/issues/{pr_number}/comments", json={"body": body})
        return data["id"]

    def edit_comment(self, comment_id, body):
        self._request("PATCH", f"/issues/comments/{comment_id}", json={"body": body})

    def get_comment_node_id(self, comment_id):
        data = self._request("GET", f"/issues/comments/{comment_id}")
        return data["node_id"]

    def minimize_comment(self, comment_id):
        node_id = self.get_comment_node_id(comment_id)
        query = """
            mutation($id: ID!) {
                minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) {
                    minimizedComment {
                        isMinimized
                    }
                }
            }
        """
        url = "https://api.github.com/graphql"
        resp = self.session.post(url, json={"query": query, "variables": {"id": node_id}})
        resp.raise_for_status()
        data = resp.json()
        if "errors" in data:
            logging.error("GraphQL minimize_comment errors: %s", data["errors"])
            raise RuntimeError(f"GraphQL error: {data['errors']}")
        logging.info("minimize_comment result: %s", data.get("data"))

    def get_pr_comments(self, pr_number, since=None):
        endpoint = f"/issues/{pr_number}/comments?per_page=100"
        if since:
            endpoint += f"&since={since}"
        return self._request("GET", endpoint)

    def add_reaction(self, comment_id, reaction):
        self._request("POST", f"/issues/comments/{comment_id}/reactions",
                       json={"content": reaction})

def extract_action_uuids(changed_files):
    uuids = set()
    for f in changed_files:
        filename = f.get("filename", "")
        parts = filename.split("/")
        if parts and "@" in parts[0]:
            uuids.add(parts[0])
    return uuids

def sparse_checkout(repo, pr_number, base_branch, uuids):
    tmpdir = tempfile.mkdtemp(prefix="nemo-review-")
    git = lambda *args: subprocess.run(["git", "-C", tmpdir] + list(args), check=True, capture_output=True)
    try:
        git_url = f"https://github.com/{repo}.git"
        subprocess.run(["git", "init", tmpdir], check=True, capture_output=True)
        git("remote", "add", "origin", git_url)
        git("sparse-checkout", "init")
        git("sparse-checkout", "set", *uuids)
        # Fetch both the PR head and the base branch so git diff works
        git("fetch", "origin",
            f"pull/{pr_number}/head:pr-review",
            f"{base_branch}:base",
            "--depth=1")
        git("checkout", "pr-review")
        return tmpdir
    except subprocess.CalledProcessError as e:
        logging.error("Sparse checkout failed for PR #%d: %s", pr_number, e.stderr.decode() if e.stderr else str(e))
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None

def run_claude_review(pr, checkout_dir, config, data_dir):
    context_file = data_dir / "nemo-action-context.md"
    if not context_file.exists():
        logging.error("Context file not found: %s", context_file)
        return None

    context = context_file.read_text()

    prompt = (
        f"/pr-review-toolkit:review-pr\n\n"
        f"This is PR #{pr['number']}: \"{pr['title']}\" by @{pr['user']['login']}\n"
        f"Repository: {config['repo']}\n"
    )

    cmd = [
        "claude", "-p", prompt,
        "--append-system-prompt", context,
        "--output-format", "text",
        "--permission-mode", "bypassPermissions",
        "--no-session-persistence",
    ]

    model = config.get("model")
    if model:
        cmd.extend(["--model", model])

    try:
        result = subprocess.run(
            cmd,
            capture_output=True, text=True,
            timeout=600,
            cwd=checkout_dir,
        )
    except subprocess.TimeoutExpired:
        logging.error("Claude review timed out for PR #%d", pr["number"])
        return None

    review = result.stdout.strip()
    if not review:
        if result.stderr:
            logging.warning("Claude stderr for PR #%d: %s", pr["number"], result.stderr[:500])
        return None

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"## Nemo Action Review\n\n"
        f"{review}\n\n"
        f"---\n"
        f"*Automated review of {pr['head']['sha'][:7]} — "
        f"last updated {timestamp}*\n"
    )

def post_review_comment(gh, pr_number, body, state):
    pr_key = str(pr_number)
    existing_comment_id = state.get(pr_key, {}).get("comment_id")

    if existing_comment_id:
        try:
            gh.minimize_comment(existing_comment_id)
            logging.info("Minimized old comment %d on PR #%d", existing_comment_id, pr_number)
        except Exception:
            logging.warning("Failed to minimize comment %d on PR #%d", existing_comment_id, pr_number)

    comment_id = gh.post_comment(pr_number, body)
    logging.info("Posted new comment %d on PR #%d", comment_id, pr_number)
    return comment_id

def update_state(state, pr_number, head_sha, comment_id):
    pr_key = str(pr_number)
    now = datetime.now(timezone.utc).isoformat()
    existing = state.get(pr_key, {})
    state[pr_key] = {
        "last_sha": head_sha,
        "comment_id": comment_id,
        "last_reviewed": now,
        "last_comment_check": existing.get("last_comment_check", now),
    }

def prune_closed_prs(state, open_prs):
    open_numbers = {str(pr["number"]) for pr in open_prs}
    closed = [k for k in state if k not in open_numbers]
    for k in closed:
        logging.info("Pruning state for closed PR #%s", k)
        del state[k]

TRIGGER_COMMAND = "/review-action"

def check_trigger(gh, pr, state):
    """Check if a review should be triggered for this PR.

    A review is triggered when:
    1. A /review-action comment is found that we haven't processed yet, OR
    2. New commits were pushed after a previous review (re-review).

    Returns the trigger comment ID (for reaction) or None.
    """
    pr_number = pr["number"]
    pr_key = str(pr_number)
    head_sha = pr["head"]["sha"]
    pr_state = state.get(pr_key, {})

    # If we've already reviewed this exact SHA, nothing to do
    if pr_state.get("last_sha") == head_sha and not pr_state.get("pending_rereview"):
        # Still check for new /review-action comments
        since = pr_state.get("last_comment_check")
        comments = gh.get_pr_comments(pr_number, since=since)

        # Update the comment check timestamp regardless
        state.setdefault(pr_key, {})["last_comment_check"] = datetime.now(timezone.utc).isoformat()

        for comment in comments:
            body = comment.get("body", "").strip()
            if body.startswith(TRIGGER_COMMAND):
                logging.info("PR #%d: /review-action comment found (same SHA, forcing re-review)", pr_number)
                return comment["id"]

        return None

    # SHA changed since last review — only re-review if we've reviewed before
    if pr_state.get("last_sha") and pr_state["last_sha"] != head_sha:
        logging.info("PR #%d: new commits since last review (%s -> %s)", pr_number, pr_state["last_sha"][:7], head_sha[:7])
        return -1  # sentinel: triggered by new commits, no comment to react to

    # Never reviewed — look for a /review-action comment to start.
    # Don't use 'since' filter here: we need to find trigger comments
    # that were posted before the daemon started watching this PR.
    comments = gh.get_pr_comments(pr_number)
    logging.info("PR #%d: checking for trigger (never reviewed, %d comments)",
                 pr_number, len(comments))

    for comment in comments:
        body = comment.get("body", "").strip()
        logging.info("PR #%d: comment by %s: %s", pr_number, comment["user"]["login"], body[:80])
        if body.startswith(TRIGGER_COMMAND):
            logging.info("PR #%d: /review-action comment found, triggering first review", pr_number)
            return comment["id"]

    return None

def review_pr(gh, pr, state, config, dirs, dry_run=False, force=False):
    pr_number = pr["number"]
    head_sha = pr["head"]["sha"]
    pr_key = str(pr_number)

    # TEMPORARY: Only process PRs from mtwebster while testing (skip in --review mode)
    if not force:
        pr_author = pr["user"]["login"]
        if pr_author != "mtwebster":
            logging.debug("PR #%d by %s, skipping (testing filter)", pr_number, pr_author)
            return False
        trigger_comment_id = check_trigger(gh, pr, state)
        if trigger_comment_id is None:
            return False

        if trigger_comment_id > 0:
            try:
                gh.add_reaction(trigger_comment_id, "eyes")
            except Exception:
                logging.warning("Failed to add reaction to comment %d", trigger_comment_id)

    logging.info("Reviewing PR #%d (%s): %s", pr_number, head_sha[:7], pr["title"])

    changed_files = gh.get_pr_files(pr_number)
    uuids = extract_action_uuids(changed_files)
    if not uuids:
        logging.info("PR #%d has no action directory changes, skipping", pr_number)
        return False

    logging.info("PR #%d touches actions: %s", pr_number, ", ".join(sorted(uuids)))

    base_branch = pr["base"]["ref"]
    checkout_dir = sparse_checkout(config["repo"], pr_number, base_branch, uuids)
    if not checkout_dir:
        return False

    try:
        review_text = run_claude_review(pr, checkout_dir, config, dirs["data"])
    finally:
        shutil.rmtree(checkout_dir, ignore_errors=True)

    if not review_text:
        logging.warning("No review output for PR #%d", pr_number)
        return False

    if dry_run:
        print(f"\n{'='*60}")
        print(f"PR #{pr_number}: {pr['title']}")
        print(f"{'='*60}")
        print(review_text)
        return True

    comment_id = post_review_comment(gh, pr_number, review_text, state)
    update_state(state, pr_number, head_sha, comment_id)
    save_state(dirs["state"], state)
    return True

def poll_cycle(gh, state, config, dirs, dry_run=False):
    open_prs = gh.list_open_prs()
    logging.info("Found %d open PRs", len(open_prs))

    reviewed = 0
    for pr in open_prs:
        try:
            if review_pr(gh, pr, state, config, dirs, dry_run):
                reviewed += 1
        except Exception:
            logging.exception("Error reviewing PR #%d", pr["number"])

    if not dry_run:
        prune_closed_prs(state, open_prs)
        save_state(dirs["state"], state)

    logging.info("Reviewed %d PRs this cycle", reviewed)

def show_status(dirs):
    state = load_state(dirs["state"])
    if not state:
        print("No tracked PRs.")
        return

    print(f"{'PR':>6}  {'SHA':>9}  {'Comment':>12}  Last Reviewed")
    print(f"{'─'*6}  {'─'*9}  {'─'*12}  {'─'*24}")
    for pr_key, info in sorted(state.items(), key=lambda x: int(x[0])):
        sha = info.get("last_sha", "?")[:7]
        cid = info.get("comment_id", "?")
        reviewed = info.get("last_reviewed", "?")
        print(f"#{pr_key:>5}  {sha:>9}  {cid:>12}  {reviewed}")

def seed_state(gh, dirs):
    state = load_state(dirs["state"])
    open_prs = gh.list_open_prs()
    now = datetime.now(timezone.utc).isoformat()
    seeded = 0

    for pr in open_prs:
        pr_key = str(pr["number"])
        if pr_key in state:
            continue
        state[pr_key] = {
            "last_sha": pr["head"]["sha"],
            "last_comment_check": now,
        }
        seeded += 1
        logging.info("Seeded PR #%s (%s)", pr_key, pr["head"]["sha"][:7])

    save_state(dirs["state"], state)
    logging.info("Seeded %d PRs (%d already tracked)", seeded, len(open_prs) - seeded)

def main():
    parser = argparse.ArgumentParser(description="Nemo Actions PR Review Daemon")
    parser.add_argument("--once", action="store_true", help="Single poll cycle, then exit")
    parser.add_argument("--review", type=int, metavar="PR", help="Review a specific PR number")
    parser.add_argument("--dry-run", action="store_true", help="Print review to stdout instead of posting")
    parser.add_argument("--status", action="store_true", help="Show tracked PR state")
    parser.add_argument("--seed", action="store_true", help="Seed state with all open PRs (so only future changes trigger reviews)")
    args = parser.parse_args()

    dirs = get_dirs()
    setup_logging(dirs["state"])

    if args.status:
        show_status(dirs)
        return

    config = load_config(dirs)
    gh = GitHubAPI(config["github_token"], config["repo"])
    state = load_state(dirs["state"])

    if args.seed:
        seed_state(gh, dirs)
        return

    if args.review:
        pr_data = gh._request("GET", f"/pulls/{args.review}")
        review_pr(gh, pr_data, state, config, dirs, dry_run=args.dry_run, force=True)
        return

    if args.once:
        poll_cycle(gh, state, config, dirs, dry_run=args.dry_run)
        return

    # Daemon mode
    logging.info("Starting %s daemon (poll interval: %ds)", APP_NAME, config["poll_interval"])
    while True:
        try:
            poll_cycle(gh, state, config, dirs, dry_run=args.dry_run)
        except Exception:
            logging.exception("Poll cycle failed")
        time.sleep(config["poll_interval"])

if __name__ == "__main__":
    main()
