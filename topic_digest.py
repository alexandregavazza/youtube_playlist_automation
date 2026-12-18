#!/usr/bin/env python3
"""
topic_digest.py - put the new uploads of ONE topic of excluded_channels.txt into ONE playlist.

You run it by hand, from the folder that holds youtube_digest.py (it reuses that script's login, quota
bookkeeping and network retries, so both files must sit side by side):

  venv\\Scripts\\python topic_digest.py --list                 # show the topics and how many channels each has
  venv\\Scripts\\python topic_digest.py Documentaries          # the real run
  venv\\Scripts\\python topic_digest.py Documentaries --dry-run
  venv\\Scripts\\python topic_digest.py "Some Topic With Spaces"

Topics
  A topic is a section of excluded_channels.txt: a line starting with # that opens a block of comments
  (the first # line after an empty line, after a channel name, or at the top of the file), followed by
  channel names. Every channel below it belongs to that topic until the next such line:

      # Documentaries
      Veritasium
      Fall of Civilizations

      # Music
      Cercle

  The topic name on the command line ignores upper/lower case, accents, spaces and punctuation.
  Comment blocks with no channel under them (like the explanation at the top of the file) are not topics.

Every run
  1. takes the channels of that topic (names are matched against your subscriptions exactly like the daily
     digest does) and looks for their uploads:
       - the first run of a topic looks back 90 days (TOPIC_FIRST_RUN_DAYS),
       - every later run looks back to that topic's previous successful run (minus 30 minutes),
  2. skips Shorts (3:00 or less), keeps live streams and upcoming premieres for a later run,
     and has NO upper length limit (use --max-minutes 50 if you want one),
  3. adds the videos, newest first, to ONE private playlist per month named  TEMP-YYYY-MM-<Topic>
     (the month of the run, Toronto time: every run in the same month adds to the same playlist, and the first
     run of a new month starts a new one), with no split by language or length,
  4. never deletes any playlist; you delete the old ones by hand,
  5. remembers per topic what it already added, so nothing is added twice.

Quota
  It shares the 10,000 units a day with the daily digest (same Google project, same bookkeeping in digest.db).
  Each added video costs 50 units, so a big first run (90 days of a topic) will not fit in one day: what does
  not fit is kept and added by the next run of that topic, whenever you run it.

State lives in digest.db (tables topic_*), the log in topic_digest.log.
"""

import argparse
import difflib
import logging
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import youtube_digest as yd
from googleapiclient.errors import HttpError

log = logging.getLogger("topic_digest")

FIRST_RUN_DAYS = int(os.environ.get("TOPIC_FIRST_RUN_DAYS", 90))
MAX_PAGES_PER_CHANNEL = 10        # 500 uploads per channel per run: plenty for 90 days
PENDING_MAX_DAYS = 180            # a carried-over video older than this (by publish date) is dropped
LOG_FILE = yd.BASE_DIR / "topic_digest.log"

SCHEMA = """
CREATE TABLE IF NOT EXISTS topic_seen(topic TEXT, video_id TEXT, at TEXT, outcome TEXT,
                                      PRIMARY KEY(topic, video_id));
CREATE TABLE IF NOT EXISTS topic_pending(topic TEXT, video_id TEXT, published_at TEXT, reason TEXT,
                                         PRIMARY KEY(topic, video_id));
CREATE TABLE IF NOT EXISTS topic_meta(topic TEXT, key TEXT, value TEXT, PRIMARY KEY(topic, key));
-- listen_date holds the playlist's month, "YYYY-MM" (older versions stored a day, "YYYY-MM-DD")
CREATE TABLE IF NOT EXISTS topic_playlists(topic TEXT, listen_date TEXT, playlist_id TEXT,
                                           PRIMARY KEY(topic, listen_date));
"""


# --------------------------------------------------------------------------- topics in the exclusion file

def load_topics(path):
    """{topic as written in the file: [channel names or UC... ids]}, in file order. Topics without channels are left out."""
    lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    topics, current, prev = {}, None, "blank"
    for ln in lines:
        s = ln.strip()
        if not s:
            prev = "blank"
            continue
        if s.startswith("#"):
            if prev != "comment":                       # first # line of a comment block opens a topic
                current = s.lstrip("#").strip()
                topics.setdefault(current, [])
            prev = "comment"
            continue
        prev = "name"
        if current:                                     # a name above every heading belongs to no topic
            topics[current].append(s)
    return {t: names for t, names in topics.items() if names}


def find_topic(topics, wanted):
    """The topic whose name matches `wanted` (ignoring case, accents, spaces, punctuation), or None."""
    key = yd.norm_name(wanted)
    for t in topics:
        if yd.norm_name(t) == key:
            return t
    return None


def playlist_month(now=None):
    """'YYYY-MM' of the run, in Toronto time: all runs of a topic in the same month share one playlist."""
    return (now or datetime.now(yd.LOCAL_TZ)).strftime("%Y-%m")


def playlist_title(month, topic):
    clean = topic.replace("<", "").replace(">", "").strip()   # YouTube rejects < and > in titles
    return f"TEMP-{month}-{clean}"


# --------------------------------------------------------------------------- per-topic state

class TopicState:
    """What this script remembers about one topic (tables topic_* inside digest.db)."""

    def __init__(self, db, topic):
        self.db, self.topic = db, yd.norm_name(topic)
        self.db.executescript(SCHEMA)
        self.db.commit()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def is_seen(self, vid):
        return self.db.execute("SELECT 1 FROM topic_seen WHERE topic=? AND video_id=?",
                               (self.topic, vid)).fetchone() is not None

    def mark_seen(self, vid, outcome):
        self.db.execute("INSERT OR REPLACE INTO topic_seen VALUES (?,?,?,?)", (self.topic, vid, self._now(), outcome))
        self.db.execute("DELETE FROM topic_pending WHERE topic=? AND video_id=?", (self.topic, vid))
        self.db.commit()

    def add_pending(self, vid, published_iso, reason):
        self.db.execute("INSERT OR REPLACE INTO topic_pending VALUES (?,?,?,?)", (self.topic, vid, published_iso, reason))
        self.db.commit()

    def pending(self):
        rows = self.db.execute("SELECT video_id, published_at FROM topic_pending WHERE topic=?", (self.topic,))
        return {vid: yd.parse_ts(pub) for vid, pub in rows.fetchall()}

    def expire_pending(self, older_than):
        dropped = [vid for vid, pub in self.pending().items() if pub < older_than]
        for vid in dropped:
            self.mark_seen(vid, "expired")
        return len(dropped)

    def get_meta(self, key):
        row = self.db.execute("SELECT value FROM topic_meta WHERE topic=? AND key=?", (self.topic, key)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO topic_meta VALUES (?,?,?)", (self.topic, key, value))
        self.db.commit()

    def get_playlist(self, month):
        row = self.db.execute("SELECT playlist_id FROM topic_playlists WHERE topic=? AND listen_date=?",
                              (self.topic, month)).fetchone()
        return row[0] if row else None

    def save_playlist(self, month, pid):
        self.db.execute("INSERT OR REPLACE INTO topic_playlists VALUES (?,?,?)", (self.topic, month, pid))
        self.db.commit()

    def drop_playlist(self, month):
        self.db.execute("DELETE FROM topic_playlists WHERE topic=? AND listen_date=?", (self.topic, month))
        self.db.commit()


def compute_cutoff(state, now, lookback_days=None):
    if lookback_days:
        return now - timedelta(days=lookback_days), f"last {lookback_days} days (--lookback-days)"
    last = state.get_meta("last_run")
    if last:
        return yd.parse_ts(last) - timedelta(minutes=yd.OVERLAP_MINUTES), "since the previous run of this topic"
    return now - timedelta(days=FIRST_RUN_DAYS), f"first run of this topic: last {FIRST_RUN_DAYS} days"


# --------------------------------------------------------------------------- one run

def classify(candidates, details, attempted, state, topic_channel_ids, max_seconds, stats):
    """-> list of (video_id, title, seconds, published) to add; everything else is remembered or carried over."""
    keep = []
    for vid, published in candidates.items():
        if vid not in attempted:
            state.add_pending(vid, published.isoformat(), "not-looked-up")
            stats["not_looked_up"] += 1
            continue
        info = details.get(vid)
        if info is None:
            state.mark_seen(vid, "unavailable")              # deleted or made private
            stats["unavailable"] += 1
        elif info.channel_id and info.channel_id not in topic_channel_ids:
            state.mark_seen(vid, "left-topic")               # its channel was removed from the topic
            stats["left_topic"] += 1
        elif info.live in ("live", "upcoming"):
            state.add_pending(vid, published.isoformat(), info.live)
            stats["live"] += 1
        elif yd.SHORTS_MAX_SECONDS and 0 < info.seconds <= yd.SHORTS_MAX_SECONDS:
            state.mark_seen(vid, "short-form")
            stats["shorts"] += 1
        elif max_seconds and info.seconds > max_seconds:
            state.mark_seen(vid, "too-long")
            stats["too_long"] += 1
        elif info.seconds <= 0:
            state.add_pending(vid, published.isoformat(), "no-duration")
            stats["no_duration"] += 1
        else:
            keep.append((vid, info.title, info.seconds, published))
    return keep


def ensure_playlist(yt, state, budget, month, title, dry):
    existing = state.get_playlist(month)
    if existing:
        return existing, True
    if dry:
        log.info("[dry-run] would create playlist '%s'", title)
        return f"DRY-{title}", False
    if not budget.can_spend(yd.COST_WRITE):
        return None, False
    try:
        pid = yd.create_playlist(yt, budget, title, description="Created by topic_digest.py")
    except HttpError as exc:
        budget.spend(yd.COST_WRITE)
        if yd.error_reason(exc) == "quotaExceeded":
            budget.exhausted = True
        log.error("Creating playlist '%s' failed: %s", title, yd.error_reason(exc))
        return None, False
    except yd.NETWORK_ERRORS as exc:
        budget.spend(yd.COST_WRITE)
        log.error("Creating playlist '%s' failed: network error (%s: %s)", title, type(exc).__name__, exc)
        return None, False
    budget.spend(yd.COST_WRITE)
    state.save_playlist(month, pid)
    return pid, False


def add_videos(yt, state, budget, pid, to_add, dry, problems):
    """Insert the videos one by one. -> number added. Whatever cannot be added is carried over."""
    added, streak, net_failed = 0, 0, 0
    for idx, (vid, title, seconds, published) in enumerate(to_add):
        if dry:
            log.info("[dry-run] %s  %6.1f min  %s", vid, seconds / 60, title)
            added += 1
            continue
        if not budget.can_spend(yd.COST_WRITE):
            for rest in to_add[idx:]:
                state.add_pending(rest[0], rest[3].isoformat(), "over-budget")
            problems.append(f"quota budget reached; {len(to_add) - idx} video(s) carried over")
            break
        try:
            yd.insert_item(yt, budget, pid, vid)
            streak = 0
            budget.spend(yd.COST_WRITE)
            state.mark_seen(vid, "added")
            added += 1
            log.debug("add   %s  %6.1f min  %s", vid, seconds / 60, title)
        except yd.NETWORK_ERRORS:
            budget.spend(yd.COST_WRITE)
            streak += 1
            net_failed += 1
            state.add_pending(vid, published.isoformat(), "retry:network")
            if streak >= yd.MAX_CONSECUTIVE_NETWORK_FAILURES:
                for rest in to_add[idx + 1:]:
                    state.add_pending(rest[0], rest[3].isoformat(), "retry:network")
                net_failed += len(to_add) - idx - 1
                problems.append("the connection to YouTube looks down")
                break
        except HttpError as exc:
            streak = 0
            budget.spend(yd.COST_WRITE)
            reason = yd.error_reason(exc)
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                budget.exhausted = True
                for rest in to_add[idx:]:
                    state.add_pending(rest[0], rest[3].isoformat(), "over-budget")
                problems.append("YouTube reports the daily quota is used up; the rest is carried over")
                break
            if reason in ("videoNotFound", "videoAlreadyInPlaylist"):
                state.mark_seen(vid, f"skipped:{reason}")
            else:
                state.add_pending(vid, published.isoformat(), f"retry:{reason}")
                problems.append(f"{vid}: {reason} (will retry)")
    if net_failed:
        problems.append(f"{net_failed} video(s) not added because the connection kept dropping; carried over")
    return added


def run(yt, store, args, topic, names):
    started = datetime.now(timezone.utc)
    dry = args.dry_run
    state = TopicState(store.db, topic)
    budget = yd.Budget(store)
    cutoff, window_reason = compute_cutoff(state, started, args.lookback_days)
    log.info("Topic %s: looking for uploads since %s UTC (%s; quota used today: %d)",
             topic, cutoff.strftime("%Y-%m-%d %H:%M"), window_reason, budget.used)

    channels = yd.load_channels(yt, store, budget)
    _others, topic_ids, unmatched = yd.apply_exclusions(channels, names)
    scan = [c for c in channels if c[0] in topic_ids]
    if not scan:
        raise RuntimeError(f"none of the {len(names)} channel(s) of topic '{topic}' matches one of your "
                           f"subscriptions; check the names in {yd.EXCLUDE_FILE.name}")

    stats = Counter()
    found, complete = yd.discover_new_videos(yt, scan, cutoff, state, budget, stats, max_pages=MAX_PAGES_PER_CHANNEL)
    state.expire_pending(started - timedelta(days=PENDING_MAX_DAYS))
    pending_before = state.pending()
    candidates = {**pending_before, **found}
    details, attempted = yd.fetch_details(yt, candidates.keys(), budget)
    max_seconds = args.max_minutes * 60 if args.max_minutes else 0
    videos = classify(candidates, details, attempted, state, topic_ids, max_seconds, stats)
    videos.sort(key=lambda v: v[3], reverse=True)          # newest first

    month = playlist_month()
    title = playlist_title(month, topic)
    has_playlist = state.get_playlist(month) is not None

    def cost(n):
        return yd.COST_WRITE * (n + (0 if has_playlist or n == 0 else 1))

    wanted = min(args.max_adds, len(videos))
    cap = wanted
    while cap > 0 and cost(cap) > budget.remaining:
        cap -= 1
    to_add, deferred = videos[:cap], videos[cap:]
    for vid, _t, _s, published in deferred:
        state.add_pending(vid, published.isoformat(), "over-budget" if cap < wanted else "max-adds")

    problems, added = [], 0
    if to_add:
        pid, existed = ensure_playlist(yt, state, budget, month, title, dry)
        if pid is None:
            for vid, _t, _s, published in to_add:
                state.add_pending(vid, published.isoformat(), "no-playlist")
            problems.append(f"could not create {title}; {len(to_add)} video(s) carried over")
        else:
            added = add_videos(yt, state, budget, pid, to_add, dry, problems)
            if not dry and not existed and added == 0:       # do not leave an empty playlist behind
                try:
                    yt.playlists().delete(id=pid).execute(num_retries=yd.NETWORK_RETRIES)
                    budget.spend(yd.COST_WRITE)
                    state.drop_playlist(month)
                except (HttpError,) + yd.NETWORK_ERRORS as exc:
                    problems.append(f"{title} stayed empty and could not be deleted ({type(exc).__name__}); "
                                    f"delete it by hand")

    if complete:
        state.set_meta("last_run", started.isoformat())
    else:
        problems.append("some channels could not be scanned; the next run of this topic looks at them again")
    if stats["not_looked_up"]:
        problems.append(f"{stats['not_looked_up']} video(s) not looked up (quota); carried over")

    carried_in = len(set(pending_before) - set(found))
    still_waiting = len(state.pending())
    skipped = [f"{stats['shorts']} Shorts"]
    if args.max_minutes:
        skipped.append(f"{stats['too_long']} longer than {args.max_minutes} min")
    skipped += [f"{stats['unavailable']} unavailable", f"{stats['left_topic']} from channels no longer in the topic"]
    if to_add:
        added_line = f"  {'would add' if dry else 'added'}:    {added} video(s) to {title}"
    else:
        added_line = f"  added:    nothing new, so no playlist {'would be' if dry else 'was'} created"
    waiting_line = f"  waiting:  {still_waiting} video(s) for the next run of this topic"
    if deferred:
        waiting_line += f" ({len(deferred)} did not fit: {'quota' if cap < wanted else '--max-adds'})"
    lines = [
        f"{'[DRY RUN] ' if dry else ''}Topic {topic}: {len(names)} channel(s) listed, {len(scan)} found in your subscriptions",
        f"  window:   since {cutoff.astimezone(yd.LOCAL_TZ):%Y-%m-%d %H:%M} Toronto time ({window_reason})",
        f"  found:    {len(found)} new upload(s), {carried_in} carried over from earlier runs, "
        f"{stats['already_queued']} already added before",
        f"  skipped:  {', '.join(skipped)}; {stats['live']} live/upcoming and {stats['no_duration']} "
        f"without a duration wait for a later run",
        added_line,
        waiting_line,
    ]
    for name, close in unmatched.items():
        hint = f" (similar: {', '.join(close)})" if close else ""
        lines.append(f"  no match: '{name}' is not one of your subscriptions{hint}")
    lines.append(f"  quota:    used today ~{budget.used}/{yd.DAILY_QUOTA} (shared with the daily digest)")
    if problems:
        lines.append("  problems: " + "; ".join(problems))
    return "\n".join(lines)


# --------------------------------------------------------------------------- command line

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Add the new uploads of one topic of excluded_channels.txt to one playlist per month, TEMP-YYYY-MM-<Topic>.")
    p.add_argument("topic", nargs="?", help='topic name as written in excluded_channels.txt, e.g. Documentaries '
                                            '(use quotes if it has spaces)')
    p.add_argument("--list", action="store_true", help="show the topics and their channels, then stop")
    p.add_argument("--dry-run", action="store_true", help="read from YouTube but change nothing")
    p.add_argument("--max-adds", type=int, default=yd.MAX_ADDS_PER_RUN, help="videos to add per run (default %(default)s)")
    p.add_argument("--lookback-days", type=int, help="ignore this topic's last run and look back this many days")
    p.add_argument("--max-minutes", type=int, default=0, help="skip videos longer than this (default: no limit)")
    p.add_argument("--explain", action="store_true", help="log one line per video")
    return p.parse_args(argv)


def print_topics(topics):
    print(f"Topics in {yd.EXCLUDE_FILE.name}:")
    for t, names in topics.items():
        print(f"  {t:<30} {len(names):>3} channel(s)")


def main(argv=None):
    args = parse_args(argv)
    try:
        topics = load_topics(yd.EXCLUDE_FILE)
    except FileNotFoundError:
        print(f"{yd.EXCLUDE_FILE} not found: create it with your topics (see excluded_channels.example.txt).")
        return 2
    if args.list or not args.topic:
        print_topics(topics)
        if not args.list:
            print('\nPass one of them, e.g.:  venv\\Scripts\\python topic_digest.py Documentaries')
        return 0 if args.list else 2
    topic = find_topic(topics, args.topic)
    if topic is None:
        close = difflib.get_close_matches(args.topic, list(topics), n=3, cutoff=0.5)
        print(f"No topic called '{args.topic}'." + (f" Did you mean: {', '.join(close)}?" if close else ""))
        print_topics(topics)
        return 2

    yd.LOG_FILE = LOG_FILE                 # setup_logging() writes to topic_digest.log, not digest.log
    yd.setup_logging()
    if args.explain:
        log.setLevel(logging.DEBUG)
        yd.log.setLevel(logging.DEBUG)
    store = None
    try:
        creds = yd.get_credentials(interactive=False)
        yt = yd.build_client(creds)
        store = yd.Store(yd.DB_FILE, dry=args.dry_run)
        summary = run(yt, store, args, topic, topics[topic])
    except Exception:
        log.exception("Run failed")
        return 1
    finally:
        if store is not None:
            store.close()
    log.info(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
