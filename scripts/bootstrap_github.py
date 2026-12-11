"""Seed GitHub labels, milestones and issues from specs/02-roadmap/backlog.yaml.

Usage (from the repo root, with the GitHub CLI logged in):

    uv run python scripts/bootstrap_github.py --dry-run
    uv run python scripts/bootstrap_github.py

Idempotent: existing labels are updated, existing milestones and issues (matched by
title) are skipped. Also replaces REPO_OWNER in .github/CODEOWNERS with your login.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
BACKLOG = ROOT / "specs" / "02-roadmap" / "backlog.yaml"
CODEOWNERS = ROOT / ".github" / "CODEOWNERS"


def gh(*args: str, dry_run: bool = False) -> str:
    if dry_run:
        print("DRY RUN: gh", " ".join(args))
        return ""
    result = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        print(result.stderr, file=sys.stderr)
        raise SystemExit(f"gh {' '.join(args[:2])} failed")
    return result.stdout


def repo_slug() -> str:
    out = gh("repo", "view", "--json", "nameWithOwner")
    return str(json.loads(out)["nameWithOwner"])


def fix_codeowners(dry_run: bool) -> None:
    login = json.loads(gh("api", "user"))["login"]
    text = CODEOWNERS.read_text()
    if "REPO_OWNER" in text:
        print(f"CODEOWNERS: REPO_OWNER -> {login}")
        if not dry_run:
            CODEOWNERS.write_text(text.replace("REPO_OWNER", login))
            print("  Commit .github/CODEOWNERS after this script finishes.")


def ensure_labels(labels: list[dict[str, str]], dry_run: bool) -> None:
    for label in labels:
        gh(
            "label",
            "create",
            label["name"],
            "--color",
            label["color"],
            "--description",
            label.get("description", ""),
            "--force",
            dry_run=dry_run,
        )


def ensure_milestones(slug: str, milestones: list[dict[str, str]], dry_run: bool) -> None:
    existing = (
        set()
        if dry_run
        else {
            m["title"]
            for m in json.loads(gh("api", f"repos/{slug}/milestones?state=all&per_page=100"))
        }
    )
    for m in milestones:
        if m["title"] in existing:
            continue
        gh(
            "api",
            f"repos/{slug}/milestones",
            "-f",
            f"title={m['title']}",
            "-f",
            f"description={m['description']}",
            dry_run=dry_run,
        )


def ensure_issues(issues: list[dict[str, Any]], dry_run: bool) -> None:
    existing: dict[str, int] = {}
    if not dry_run:
        for item in json.loads(
            gh("issue", "list", "--state", "all", "--limit", "500", "--json", "title,number")
        ):
            existing[item["title"]] = item["number"]

    numbers: dict[str, int] = {}
    for issue in issues:
        if issue["title"] in existing:
            numbers[issue["key"]] = existing[issue["title"]]
            print(f"skip (exists): {issue['title']}")
            continue
        deps = [f"#{numbers[d]}" if d in numbers else d for d in issue.get("depends_on", [])]
        body = issue["body"].rstrip() + "\n\n**Depends on:** " + (", ".join(deps) or "none")
        body += f"\n\n<sub>Backlog key: {issue['key']}</sub>\n"
        args = ["issue", "create", "--title", issue["title"], "--body", body]
        args += ["--milestone", issue["milestone"]]
        for label in issue.get("labels", []):
            args += ["--label", label]
        out = gh(*args, dry_run=dry_run)
        if out:
            numbers[issue["key"]] = int(out.strip().rsplit("/", 1)[-1])
            print(f"created #{numbers[issue['key']]}: {issue['title']}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    backlog = yaml.safe_load(BACKLOG.read_text())
    slug = "OWNER/REPO" if args.dry_run else repo_slug()
    print(f"Repository: {slug}")
    if not args.dry_run:
        fix_codeowners(args.dry_run)
    ensure_labels(backlog["labels"], args.dry_run)
    ensure_milestones(slug, backlog["milestones"], args.dry_run)
    ensure_issues(backlog["issues"], args.dry_run)
    print("Done.")


if __name__ == "__main__":
    main()
