#!/usr/bin/env python3
"""Publish a merged changelog PR's in-app announcement.

Runs from .github/workflows/changelog-announcement.yml. It follows the steps in
"Changelog agent: publishing in-app announcements" (Dan Palmer, 9 Dec 2026):

1. Read the merged PR again, since reviewers may have edited its description,
   and take the first json block under "## In-app announcement".
2. Wait for the entry to go live: every 2 minutes, for up to 60 minutes, fetch
   the changelog page until it shows every "## " heading the PR added, and the
   announcement's picture (if any) returns 200 with an image/ content type.
3. Add date (the UTC day of merged_at) and changelog_pr (the PR's URL).
4. Run the Relevance tool "Changelog: Publish in-app announcement", which holds
   the PostHog key, reads the flag, changes only its payload and reads it back.

The result goes to $RESULT_FILE as Markdown for the workflow to comment on the
PR. Exit status: 0 published, dry run, already published or not a changelog
PR; 1 anything else, so the job fails and the PR comment says why.

Standard library only. Untrusted text (the PR description) is only ever read
from the GitHub API, never interpolated into a shell.
"""

import datetime
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

REPO = os.environ["GITHUB_REPOSITORY"]
PR_NUMBER = os.environ["PR_NUMBER"]
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() != "false"
RESULT_FILE = os.environ.get("RESULT_FILE", "announcement-result.md")

RELEVANCE_REGION = os.environ.get("RELEVANCE_REGION", "f1db6c")
RELEVANCE_PROJECT = os.environ.get("RELEVANCE_PROJECT", "43f86bee51aa-41f2-b7c8-71f3bcde563e")
RELEVANCE_TOOL_ID = os.environ.get("RELEVANCE_TOOL_ID", "a3dd3428-5d02-4311-b425-4126cd0d0e33")
RELEVANCE_API_KEY = os.environ.get("RELEVANCE_API_KEY", "")

CHANGELOG_DIR = "site/content/docs/changelog/"
CHANGELOG_URL = os.environ.get("CHANGELOG_URL", "https://relevanceai.com/docs/changelog")
POLL_SECONDS = int(os.environ.get("LIVE_POLL_SECONDS", "120"))
WAIT_MINUTES = int(os.environ.get("LIVE_WAIT_MINUTES", "60"))

USER_AGENT = "relevance-docs-changelog-announcement"


class Stop(Exception):
    """Stop, write nothing, and tell a person."""


def http(url, method="GET", headers=None, body=None, timeout=60):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, method=method, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.headers, response.read()


def github(path):
    _, _, raw = http(
        f"https://api.github.com{path}",
        headers={"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"},
    )
    return json.loads(raw)


def changed_files():
    files, page = [], 1
    while True:
        batch = github(f"/repos/{REPO}/pulls/{PR_NUMBER}/files?per_page=100&page={page}")
        files.extend(batch)
        if len(batch) < 100:
            return files
        page += 1


def announcement_block(body):
    """The first ```json block under a '## In-app announcement' heading, or None if there's no section."""
    match = re.search(r"^##\s+In-app announcement\s*$", body or "", re.IGNORECASE | re.MULTILINE)
    if not match:
        return None
    section = body[match.end():]
    next_heading = re.search(r"^##\s", section, re.MULTILINE)
    if next_heading:
        section = section[: next_heading.start()]
    block = re.search(r"```json\s*\n(.*?)\n\s*```", section, re.DOTALL | re.IGNORECASE)
    if not block:
        raise Stop("the In-app announcement section has no json code block")
    try:
        data = json.loads(block.group(1))
    except json.JSONDecodeError as error:
        raise Stop(f"the In-app announcement json doesn't parse: {error}")
    if not isinstance(data, dict):
        raise Stop("the In-app announcement json must be one object")
    return data


def added_headings(files):
    headings = []
    for f in files:
        if not f["filename"].startswith(CHANGELOG_DIR):
            continue
        for line in (f.get("patch") or "").splitlines():
            m = re.match(r"^\+##\s+(.+?)\s*$", line)
            if m and not line.startswith("+###"):
                headings.append(m.group(1))
    return headings


def page_text(raw):
    text = re.sub(r"<[^>]+>", "", raw.decode("utf-8", errors="replace"))
    return re.sub(r"\s+", " ", html.unescape(text))


def plain(heading):
    # Headings are Markdown; the page shows them without the markup.
    heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    heading = re.sub(r"[*_`]", "", heading)
    return re.sub(r"\s+", " ", heading).strip()


def image_ok(src):
    try:
        status, headers, _ = http(src, method="GET", timeout=30)
    except (urllib.error.URLError, TimeoutError):
        return False
    return status == 200 and (headers.get("Content-Type") or "").startswith("image/")


def wait_until_live(headings, image_src):
    deadline = time.monotonic() + WAIT_MINUTES * 60
    wanted = [plain(h) for h in headings]
    while True:
        missing = wanted
        try:
            _, _, raw = http(CHANGELOG_URL, timeout=60)
            text = page_text(raw)
            missing = [h for h in wanted if h not in text]
        except (urllib.error.URLError, TimeoutError) as error:
            print(f"Couldn't read {CHANGELOG_URL}: {error}")
        picture = image_ok(image_src) if image_src else True
        if not missing and picture:
            return
        if time.monotonic() >= deadline:
            what = []
            if missing:
                what.append("the changelog page doesn't show " + ", ".join(f'"{h}"' for h in missing))
            if not picture:
                what.append(f"the picture {image_src} doesn't return 200 with an image content type")
            raise Stop(f"after {WAIT_MINUTES} minutes " + " and ".join(what))
        print(f"Not live yet ({', '.join(missing) or 'picture'}); checking again in {POLL_SECONDS}s")
        time.sleep(POLL_SECONDS)


def run_relevance_tool(announcement):
    if not RELEVANCE_API_KEY:
        raise Stop("the RELEVANCE_AI_CHANGELOG_INAPP repo secret isn't set")
    base = f"https://api-{RELEVANCE_REGION}.stack.tryrelevance.com/latest"
    headers = {"Authorization": f"{RELEVANCE_PROJECT}:{RELEVANCE_API_KEY}", "Content-Type": "application/json"}
    try:
        _, _, raw = http(
            f"{base}/studios/{RELEVANCE_TOOL_ID}/trigger_async",
            method="POST",
            headers=headers,
            body={"params": {"announcement": announcement, "dry_run": DRY_RUN}, "project": RELEVANCE_PROJECT},
        )
    except urllib.error.HTTPError as error:
        raise Stop(f"Relevance refused the run ({error.code}): {error.read().decode(errors='replace')[:300]}")
    job_id = json.loads(raw)["job_id"]
    # One run, polled to the end. A failed run is never retried.
    for _ in range(100):
        time.sleep(3)
        _, _, raw = http(f"{base}/studios/{RELEVANCE_TOOL_ID}/async_poll/{job_id}?ending_update_only=true", headers=headers)
        poll = json.loads(raw)
        if poll.get("type") in ("complete", "failed"):
            break
    else:
        raise Stop(f"the Relevance run {job_id} didn't finish within 5 minutes; check the flag before running it again")
    updates = poll.get("updates") or []
    final = (updates[-1] if updates else {}).get("output") or {}
    errors = final.get("errors") or []
    output = final.get("output") or {}
    if poll.get("type") == "failed" or errors or not output.get("status"):
        detail = "; ".join(str(e.get("body") or e.get("message") or e) if isinstance(e, dict) else str(e) for e in errors)
        raise Stop(f"the Relevance run {job_id} failed: {detail or 'no result'}")
    return output


def main():
    pr = github(f"/repos/{REPO}/pulls/{PR_NUMBER}")
    if not pr.get("merged"):
        print("PR isn't merged; nothing to publish.")
        return 0, None

    files = changed_files()
    touches_changelog = any(f["filename"].startswith(CHANGELOG_DIR) for f in files)
    block = announcement_block(pr.get("body") or "")
    if block is None:
        if touches_changelog:
            raise Stop("this changelog PR has no '## In-app announcement' section")
        print("Not a changelog PR; nothing to publish.")
        return 0, None

    headings = added_headings(files)
    if not headings:
        raise Stop("couldn't find a new '## ' heading in the PR's changelog files, so there's no way to tell when the entry is live")

    merged_at = datetime.datetime.fromisoformat(pr["merged_at"].replace("Z", "+00:00"))
    announcement = {k: v for k, v in block.items() if k not in ("date", "changelog_pr")}
    announcement["date"] = merged_at.astimezone(datetime.timezone.utc).date().isoformat()
    announcement["changelog_pr"] = pr["html_url"]

    image = announcement.get("image") if isinstance(announcement.get("image"), dict) else None
    wait_until_live(headings, image.get("src") if image else None)

    return 0, run_relevance_tool(announcement)


def report(result=None, error=None):
    mode = "Dry run" if DRY_RUN else "Publish"
    lines = ["### In-app announcement", ""]
    if error:
        lines += [f"**Not published.** {error}", "", "Nothing was written to the flag. A person needs to look at this before it runs again."]
    elif result is None:
        return  # not a changelog PR: no comment
    else:
        status = result.get("status")
        title, date, flag_url = result.get("title"), result.get("date"), result.get("flag_url")
        if status == "published":
            lines += [f"**Published** \"{title}\", dated {date}. [Open the flag]({flag_url})"]
        elif status == "already_published":
            lines += [f"Already published from this PR; nothing to do. [Open the flag]({flag_url})"]
        else:
            lines += [f"**{mode}:** nothing was written. This is the request a real publish would send for \"{title}\", dated {date}. Only the payload should differ from what PostHog shows.", "", "```json", json.dumps(result.get("request"), indent=2, ensure_ascii=False), "```"]
        if result.get("message") and status != "published":
            lines += ["", result["message"]]
    with open(RESULT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    try:
        code, result = main()
        report(result=result)
        sys.exit(code)
    except Stop as error:
        print(f"Not published: {error}", file=sys.stderr)
        report(error=str(error))
        sys.exit(1)
