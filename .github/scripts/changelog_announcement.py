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
4. Check the fields, read the PostHog flag, change only its payload (every
   other filter is sent back as read) and read it back to confirm. Skips the
   write if this PR is already the published announcement.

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

POSTHOG_KEY = os.environ.get("POSTHOG_KEY", "")
POSTHOG_HOST = "https://us.posthog.com"
POSTHOG_PROJECT = 15870
FLAG_ID = 1187601
FLAG_KEY = "product-announcements-fe"
FLAG_API = f"{POSTHOG_HOST}/api/projects/{POSTHOG_PROJECT}/feature_flags/{FLAG_ID}/"
FLAG_URL = f"{POSTHOG_HOST}/project/{POSTHOG_PROJECT}/feature_flags/{FLAG_ID}"
PAYLOAD_SLOT = "true"
MAX_TITLE, MAX_BODY, MAX_AGE_DAYS = 60, 400, 30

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


def validate(a):
    """Dan's rules for the announcement. Stops before anything is read from PostHog."""
    date = a.get("date")
    try:
        datetime.date.fromisoformat(date)
        ok_date = isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date)
    except (TypeError, ValueError):
        ok_date = False
    if not ok_date:
        raise Stop(f"date must be a real date, YYYY-MM-DD, not {date!r}")
    title = a.get("title")
    if not isinstance(title, str) or not title.strip():
        raise Stop("title is missing or blank")
    if len(title) > MAX_TITLE:
        raise Stop(f"title is {len(title)} characters; keep it to {MAX_TITLE}")
    body = a.get("body")
    if isinstance(body, list) and all(isinstance(line, str) for line in body):
        body = "\n".join(body)
    if not isinstance(body, str) or not body.strip():
        raise Stop("body must be Markdown, as a string or a list of lines, and not blank")
    if len(body) > MAX_BODY:
        raise Stop(f"body is {len(body)} characters; keep it to {MAX_BODY}")
    image = a.get("image")
    if image is not None:
        src = image.get("src") if isinstance(image, dict) else None
        alt = image.get("alt") if isinstance(image, dict) else None
        if not isinstance(src, str) or not re.fullmatch(r"https://[^\s/]+/\S*", src):
            raise Stop("image.src must be an https:// URL")
        if not isinstance(alt, str) or not alt.strip():
            raise Stop("image.alt must say what the picture shows")


def decode(payload):
    """A flag payload is a JSON string; anything that isn't an object counts as empty."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload) if payload.strip() else None
        except json.JSONDecodeError:
            return None
    return payload if isinstance(payload, dict) else None


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


def posthog(method="GET", body=None):
    try:
        _, _, raw = http(
            FLAG_API,
            method=method,
            headers={"Authorization": f"Bearer {POSTHOG_KEY}", "Content-Type": "application/json"},
            body=body,
        )
    except urllib.error.HTTPError as error:
        raise Stop(f"PostHog refused the {method} ({error.code}): {error.read().decode(errors='replace')[:300]}")
    return json.loads(raw)


def publish(announcement):
    """Write the announcement into the flag's payload, changing nothing else. Returns a result for report()."""
    if not POSTHOG_KEY:
        raise Stop("the POSTHOG_KEY_FOR_INAPP_CHANGELOG repo secret isn't set")
    validate(announcement)

    flag = posthog()
    if flag.get("key") != FLAG_KEY or flag.get("deleted"):
        raise Stop(f"flag {FLAG_ID} is not the live {FLAG_KEY} flag")
    filters = flag.get("filters") or {}
    if filters.get("multivariate"):
        variants = ", ".join(v.get("key", "?") for v in filters["multivariate"].get("variants") or [])
        raise Stop(f"the flag is multivariate ({variants}). A person has to agree which variant this writes.")

    payloads = dict(filters.get("payloads") or {})
    current = decode(payloads.get(PAYLOAD_SLOT))
    base = {"title": announcement["title"], "flag_url": FLAG_URL}
    if current and current.get("changelog_pr") == announcement["changelog_pr"]:
        return {**base, "status": "already_published", "date": current.get("date")}

    # The modal shows each announcement once, keyed by date, so a new one has to be dated after the last.
    date, notes = announcement["date"], []
    if current and isinstance(current.get("date"), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", current["date"]) and date <= current["date"]:
        date = (datetime.date.fromisoformat(current["date"]) + datetime.timedelta(days=1)).isoformat()
        notes.append(f"The current announcement is dated {current['date']}, so this one is dated {date} and goes live that day.")
    oldest = (datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=MAX_AGE_DAYS)).isoformat()
    if date < oldest:
        raise Stop(f"date {date} is over {MAX_AGE_DAYS} days old, so nobody would be shown it")

    announcement = {**announcement, "date": date}
    payloads[PAYLOAD_SLOT] = json.dumps(announcement, ensure_ascii=False)
    patch = {"filters": {**filters, "payloads": payloads}}
    base.update(date=date, message=" ".join(notes))
    if DRY_RUN:
        return {**base, "status": "dry_run", "request": patch}

    # One write, never retried: a person checks the flag if anything after it looks wrong.
    posthog("PATCH", patch)
    after = posthog()
    after_filters = after.get("filters") or {}
    if canon(decode((after_filters.get("payloads") or {}).get(PAYLOAD_SLOT))) != canon(announcement):
        raise Stop(f"the payload read back from PostHog doesn't match what was sent; check {FLAG_URL}")
    strip = lambda f: {k: v for k, v in f.items() if k != "payloads"}
    if canon(strip(after_filters)) != canon(strip(filters)):
        raise Stop(f"the payload was written, but another filter on the flag looks different after the write; check {FLAG_URL}")
    if after.get("active") is False:
        raise Stop(f"the flag reads as off after the write; check {FLAG_URL}")
    return {**base, "status": "published"}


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

    return 0, publish(announcement)


def report(result=None, error=None):
    mode = "Dry run" if DRY_RUN else "Publish"
    lines = ["### In-app announcement", ""]
    if error:
        lines += [f"**Not published.** {error}", "", "A person needs to look at this before it runs again."]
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
