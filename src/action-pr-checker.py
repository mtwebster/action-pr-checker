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

def extract_action_uuids(changed_files):
    uuids = set()
    for f in changed_files:
        filename = f.get("filename", "")
        parts = filename.split("/")
        if parts and "@" in parts[0]:
            uuids.add(parts[0])
    return uuids

def sparse_checkout(repo, pr_number, uuids):
    tmpdir = tempfile.mkdtemp(prefix="nemo-review-")
    try:
        git_url = f"https://github.com/{repo}.git"
        subprocess.run(["git", "init", tmpdir], check=True, capture_output=True)
        subprocess.run(["git", "-C", tmpdir, "remote", "add", "origin", git_url], check=True, capture_output=True)
        subprocess.run(["git", "-C", tmpdir, "sparse-checkout", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", tmpdir, "sparse-checkout", "set"] + list(uuids), check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", tmpdir, "fetch", "origin", f"pull/{pr_number}/head:pr-review", "--depth=1"],
            check=True, capture_output=True,
        )
        subprocess.run(["git", "-C", tmpdir, "checkout", "pr-review"], check=True, capture_output=True)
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
        f"/review-pr\n\n"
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

def post_or_edit_comment(gh, pr_number, body, state):
    pr_key = str(pr_number)
    existing_comment_id = state.get(pr_key, {}).get("comment_id")

    if existing_comment_id:
        try:
            gh.edit_comment(existing_comment_id, body)
            logging.info("Updated comment %d on PR #%d", existing_comment_id, pr_number)
            return existing_comment_id
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                logging.warning("Comment %d not found, creating new one", existing_comment_id)
            else:
                raise

    comment_id = gh.post_comment(pr_number, body)
    logging.info("Posted new comment %d on PR #%d", comment_id, pr_number)
    return comment_id

def update_state(state, pr_number, head_sha, comment_id):
    pr_key = str(pr_number)
    state[pr_key] = {
        "last_sha": head_sha,
        "comment_id": comment_id,
        "last_reviewed": datetime.now(timezone.utc).isoformat(),
    }

def prune_closed_prs(state, open_prs):
    open_numbers = {str(pr["number"]) for pr in open_prs}
    closed = [k for k in state if k not in open_numbers]
    for k in closed:
        logging.info("Pruning state for closed PR #%s", k)
        del state[k]

def review_pr(gh, pr, state, config, dirs, dry_run=False):
    pr_number = pr["number"]
    head_sha = pr["head"]["sha"]
    pr_key = str(pr_number)

    # TEMPORARY: Only process PRs from mtwebster while testing
    pr_author = pr["user"]["login"]
    if pr_author != "mtwebster":
        logging.debug("PR #%d by %s, skipping (testing filter)", pr_number, pr_author)
        return False

    if state.get(pr_key, {}).get("last_sha") == head_sha:
        logging.debug("PR #%d unchanged (%s), skipping", pr_number, head_sha[:7])
        return False

    logging.info("Reviewing PR #%d (%s): %s", pr_number, head_sha[:7], pr["title"])

    changed_files = gh.get_pr_files(pr_number)
    uuids = extract_action_uuids(changed_files)
    if not uuids:
        logging.info("PR #%d has no action directory changes, skipping", pr_number)
        return False

    logging.info("PR #%d touches actions: %s", pr_number, ", ".join(sorted(uuids)))

    checkout_dir = sparse_checkout(config["repo"], pr_number, uuids)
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

    comment_id = post_or_edit_comment(gh, pr_number, review_text, state)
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

def main():
    parser = argparse.ArgumentParser(description="Nemo Actions PR Review Daemon")
    parser.add_argument("--once", action="store_true", help="Single poll cycle, then exit")
    parser.add_argument("--review", type=int, metavar="PR", help="Review a specific PR number")
    parser.add_argument("--dry-run", action="store_true", help="Print review to stdout instead of posting")
    parser.add_argument("--status", action="store_true", help="Show tracked PR state")
    args = parser.parse_args()

    dirs = get_dirs()
    setup_logging(dirs["state"])

    if args.status:
        show_status(dirs)
        return

    config = load_config(dirs)
    gh = GitHubAPI(config["github_token"], config["repo"])
    state = load_state(dirs["state"])

    if args.review:
        pr_data = gh._request("GET", f"/pulls/{args.review}")
        review_pr(gh, pr_data, state, config, dirs, dry_run=args.dry_run)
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
