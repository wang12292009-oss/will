"""Shared off-Mac delivery experiment. Python 3.9+, public test information only."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree


FED = "https://www.federalreserve.gov/feeds/press_all.xml"
MAX_FINISHED = 2048


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def instant(stamp):
    value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("UTC offset required")
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(request, limit):
    with build_opener(NoRedirect).open(request, timeout=10) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized response")
    return data


def fed_candidates(raw, keywords):
    channel = ElementTree.fromstring(raw).find("channel")
    if channel is None or not channel.findall("item"):
        raise ValueError("invalid feed")
    results = []
    for item in channel.findall("item"):
        title = " ".join((item.findtext("title") or "").split())
        if not any(term.casefold() in title.casefold() for term in keywords):
            continue
        link = (item.findtext("link") or "").strip()
        url = urlsplit(link)
        if url.scheme != "https" or url.netloc != "www.federalreserve.gov":
            continue
        if not re.fullmatch(r"/newsevents/pressreleases/[a-zA-Z0-9_-]+\.htm", url.path):
            continue
        link = "https://www.federalreserve.gov" + url.path
        try:
            reported = parsedate_to_datetime(item.findtext("pubDate") or "")
            reported = reported.astimezone(timezone.utc).isoformat() if reported.tzinfo else None
        except (ValueError, TypeError, OverflowError):
            reported = None
        results.append(dict(kind="official_candidate", event_id=link, source_url=link, title=title[:350],
                            source_reported_at=reported, first_public_at=None))
    return results


def canary_candidates(repo, trial_id, since):
    from canary import fetch_canaries
    return [dict(row, kind="canary", source_reported_at=row["first_public_at"])
            for row in fetch_canaries(repo, trial_id, since)]


def code(event):
    return hashlib.sha256(event["event_id"].encode()).hexdigest()[:12]


def submit(event, topic, lane):
    label = "TEST ONLY" if event["kind"] == "canary" else "Fed release / materiality unreviewed"
    message = dict(topic=topic, title=f"{label} | {lane} | {code(event)}",
                   message=event["title"] + "\n" + event["source_url"], click=event["source_url"],
                   priority=3)
    request = Request("https://ntfy.sh/", data=json.dumps(message).encode(),
                      headers={"Content-Type": "application/json", "User-Agent": "OffMacDeliveryTrial/1"})
    ack = json.loads(fetch(request, 32768))
    if ack.get("event") != "message" or ack.get("topic") != topic or not ack.get("id"):
        raise ValueError("unconfirmed submission")
    # The response includes the subscription topic. Never persist or log the raw response.


def safe_error(exc):
    return "HTTP_" + str(exc.code) if isinstance(exc, HTTPError) else type(exc).__name__


class Trial:
    def __init__(self, folder, lane, start, clock=now):
        self.folder = Path(folder)
        self.lane = lane
        self.clock = clock
        self.path = self.folder / "state.json"
        self.log = self.folder / "events.jsonl"
        self.folder.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
            if self.state["lane"] != lane or (start and instant(start) != instant(self.state["start"])):
                raise ValueError("state belongs to another trial")
            # Recover a server acknowledgement already journalled before a checkpoint interruption.
            if self.state["pending"] and self.log.exists():
                with self.log.open(encoding="utf-8") as handle:
                    for line in handle:
                        row = json.loads(line)
                        key = row.get("event_id")
                        if row["phase"] == "submitted" and key in self.state["pending"]:
                            del self.state["pending"][key]
                            self.state["finished"].append(key)
                self.state["finished"] = self.state["finished"][-MAX_FINISHED:]
                self.save()
        else:
            self.state = dict(lane=lane, start=start or clock(), explicit_start=bool(start),
                              initialized=[], finished=[], pending={})
            self.save()

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(self.state, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(self.path)

    def record(self, phase, **details):
        record = dict(at=self.clock(), lane=self.lane, phase=phase, **details)
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def discover(self, source, rows):
        initial = source not in self.state["initialized"]
        pending = self.state["pending"]
        finished = set(self.state["finished"])
        baseline = 0
        for event in rows:
            key = event["event_id"]
            if key in finished or key in pending:
                continue
            stamp = event["source_reported_at"]
            # On the first poll only send positively dated items from the agreed window.
            before_start = stamp and instant(stamp) < instant(self.state["start"])
            first_poll_baseline = initial and (not self.state["explicit_start"] or not stamp)
            if before_start or first_poll_baseline:
                finished.add(key)
                self.state["finished"].append(key)
                baseline += 1
                continue
            event = dict(event, detected_at=self.clock(), code=code(event))
            pending[key] = event
            self.record("detected", **event)
        if initial:
            self.state["initialized"].append(source)
            self.record("baseline", source=source, skipped=baseline)
        self.state["finished"] = self.state["finished"][-MAX_FINISHED:]
        self.save()

    def deliver(self, sender):
        failures = 0
        for key, event in list(self.state["pending"].items()):
            try:
                sender(event)
            except (OSError, ValueError, RuntimeError) as exc:
                # A response lost after submission can produce a duplicate. Both notifications carry the same code.
                self.record("submission_unconfirmed", error=safe_error(exc), **event)
                failures += 1
                continue
            self.record("submitted", submitted_at=self.clock(), **event)
            self.state["finished"].append(key)
            self.state["finished"] = self.state["finished"][-MAX_FINISHED:]
            del self.state["pending"][key]
            self.save()
        return failures

    def poll(self, sources, sender):
        errors = 0
        for name, poll_source in sources.items():
            try:
                rows = poll_source()
            except (OSError, ValueError, RuntimeError, ElementTree.ParseError) as exc:
                self.record("source_error", source=name, error=safe_error(exc))
                errors += 1
                continue
            self.discover(name, rows)
            self.record("polled", source=name, candidates=len(rows))
        errors += self.deliver(sender)
        return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", required=True, choices=("github", "muse"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--interval", type=int, help="continuous poll interval, seconds (20 or more)")
    parser.add_argument("--duration", type=int, help="end continuous polling after this many seconds")
    args = parser.parse_args()
    if args.interval is not None and args.interval < 20:
        parser.error("--interval must be at least 20 seconds for this shared-source trial")
    if args.duration is not None and (not args.interval or args.duration < 1):
        parser.error("--duration requires --interval and positive seconds")
    topic = os.environ.get("NTFY_TOPIC", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
        parser.error("set NTFY_TOPIC privately to a random unguessable topic")
    keywords = json.loads(Path(args.config).read_text(encoding="utf-8"))["fed_title_contains"]
    if not isinstance(keywords, list) or not all(isinstance(k, str) and k.strip() for k in keywords):
        parser.error("fed_title_contains must list nonempty title fragments; [] disables Fed")
    repo, trial_id = os.environ.get("CANARY_REPO"), os.environ.get("TRIAL_ID")
    if bool(repo) != bool(trial_id):
        parser.error("set both CANARY_REPO and TRIAL_ID to enable common canaries")
    if not keywords and not repo:
        parser.error("enable at least one test source")
    folder = Path(args.state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    start = os.environ.get("TRIAL_START_UTC")
    if start:
        instant(start)
    with (folder / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        trial = Trial(folder, args.lane, start)
        sources = {}
        if repo:
            sources["canary"] = lambda: canary_candidates(repo, trial_id, trial.state["start"])
        if keywords:
            request = Request(FED, headers={"User-Agent": "OffMacDeliveryTrial/1"})
            sources["fed"] = lambda: fed_candidates(fetch(request, 2_000_000), keywords)
        sender = lambda event: submit(event, topic, args.lane)
        deadline = time.monotonic() + args.duration if args.duration else None
        while True:
            poll_started = time.monotonic()
            errors = trial.poll(sources, sender)
            print(f"{now()} {args.lane} poll finished; errors={errors}", flush=True)
            if not args.interval or (deadline is not None and time.monotonic() >= deadline):
                return int(bool(errors))
            next_poll = poll_started + args.interval
            if deadline is not None:
                next_poll = min(next_poll, deadline)
            time.sleep(max(0, next_poll - time.monotonic()))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, KeyError, ImportError) as exc:
        # Exception messages from networking may contain URLs. Print only a harmless category.
        print("Trial could not continue:", safe_error(exc), file=sys.stderr)
        sys.exit(2)
