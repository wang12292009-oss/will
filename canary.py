"""Read explicitly labelled, public test issues with GitHub-assigned creation times."""

from datetime import datetime, timezone
import json
import os
import re
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, Request


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Test time requires a timezone")
    return parsed.astimezone(timezone.utc)


def fetch_canaries(repository, trial_id, since):
    """Return only trial issues created by repository collaborators since the trial start."""
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Expected an owner/repository name")
    if repository.split("/")[1] in (".", ".."):
        raise ValueError("Invalid repository name")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", trial_id):
        raise ValueError("Invalid trial identifier")
    started = _timestamp(since)
    title = "[OFFMAC-CANARY] " + trial_id
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "offmac-alert-integration-trial"}
    token = os.environ.get("CANARY_GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    result = []
    opener = build_opener(_NoRedirect)
    for page in range(1, 5):
        query = urlencode(dict(state="all", sort="created", direction="desc", per_page=25,
                               since=started.isoformat(), page=page))
        request = Request(f"https://api.github.com/repos/{repository}/issues?{query}", headers=headers)
        with opener.open(request, timeout=12) as response:
            data = response.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise ValueError("Test issue page is too large")
        issues = json.loads(data)
        if not isinstance(issues, list):
            raise ValueError("Invalid test issue response")
        for issue in issues:
            created = _timestamp(issue["created_at"])
            if created < started:
                return result
            if issue.get("title") != title or "pull_request" in issue:
                continue
            if issue.get("author_association") not in ("OWNER", "MEMBER", "COLLABORATOR"):
                continue
            number = int(issue["number"])
            result.append({"event_id": f"gh:{repository.lower()}:{number}",
                           "source_url": f"https://github.com/{repository}/issues/{number}",
                           "title": title, "first_public_at": created.isoformat().replace("+00:00", "Z")})
        if len(issues) < 25:
            return result
    raise ValueError("Test repository too busy; full issue coverage cannot be verified")
