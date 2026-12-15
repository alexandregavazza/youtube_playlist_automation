#!/usr/bin/env python3
"""
youtube_digest.py - YouTube podcast digest builder (run it once a day, at logon or on a schedule).

Every run it:
  1. lists your subscriptions (cached for a week),
  2. finds uploads published since the last successful run (channels listed in
     excluded_channels.txt are not scanned at all),
  3. skips Shorts-length videos (3:00 or less, the longest a YouTube Short can be) and
     videos longer than 50:00, then works out each remaining video's language
     (see resolve_language),
  4. puts every video into a private playlist named
         TEMP-YYYY-MM-DD-<length>-<language>      e.g. TEMP-2026-12-12-under30min-PT
     where <length> is
         under30min : shorter than 30:00
         over30min  : 30:00 up to and including 50:00
     and <language> is PT for Portuguese videos and EN for every other language
     (English, Spanish, ... and videos whose language cannot be determined).
     That makes at most four playlists a day. YYYY-MM-DD is today's date (see DIGEST_DATE_OFFSET_HOURS),
     so running the script again later the same day adds only the new videos to the same playlists.
  5. remembers what it already queued in a local SQLite file (the YouTube API
     cannot tell us what you have watched, so this file is the "seen" list),
  6. leaves the playlists from earlier days alone (you delete them by hand; pass --delete-old
     if you want the script to remove the ones it created),
  7. writes what happened to digest.log next to the script.

Quota-aware: adding a video to a playlist costs 50 of the 10,000 daily units, and
so does creating or deleting a playlist. The script tracks its own spend per
Pacific-time quota day (the quota resets at midnight Pacific) and carries over
whatever does not fit to the next run.

Usage:
  python youtube_digest.py --auth       # one-time browser login, writes token.json
  python youtube_digest.py --dry-run    # read-only preview, writes nothing
  python youtube_digest.py              # the real run (what Task Scheduler / cron calls)
"""

import argparse
import difflib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

import google_auth_httplib2
import httplib2
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

log = logging.getLogger("youtube_digest")

# --------------------------------------------------------------------------- config

BASE_DIR = Path(os.environ.get("DIGEST_HOME", Path(__file__).resolve().parent))
CLIENT_SECRET_FILE = BASE_DIR / "client_secret.json"
TOKEN_FILE = BASE_DIR / "token.json"
DB_FILE = BASE_DIR / "digest.db"
EXCLUDE_FILE = Path(os.environ.get("DIGEST_EXCLUDE_FILE", BASE_DIR / "excluded_channels.txt"))
SCOPES = ["https://www.googleapis.com/auth/youtube"]

LOCAL_TZ = ZoneInfo(os.environ.get("DIGEST_TZ", "America/Toronto"))
QUOTA_TZ = ZoneInfo("America/Los_Angeles")  # YouTube quota resets at midnight Pacific

DAILY_QUOTA = 10_000      # default project quota for the Data API
SAFETY_MARGIN = 150       # units we never spend
COST_READ = 1             # *.list
COST_WRITE = 50           # playlistItems.insert, playlists.insert, playlists.delete

MAX_ADDS_PER_RUN = int(os.environ.get("DIGEST_MAX_ADDS", 180))
# Window for a run that has no saved last-run time (the very first run, or after a state reset).
# Every later run looks back to the previous successful run instead, so a late laptop start loses nothing.
FIRST_RUN_LOOKBACK_HOURS = int(os.environ.get("DIGEST_FIRST_RUN_HOURS", 30))
MAX_LOOKBACK_HOURS = 72       # never look further back than this after failures
OVERLAP_MINUTES = 30          # uploads can show up late; the seen-list dedupes
PENDING_MAX_DAYS = 7          # retry deferred videos for a week, then give up
CHANNEL_CACHE_DAYS = 7
MAX_PAGES_PER_CHANNEL = 3
DESCRIPTION_CHARS = 300       # how much of the description feeds language detection
# A YouTube Short is at most 3:00 long, so nothing longer is ever a Short. 0 turns this filter off.
SHORTS_MAX_SECONDS = int(os.environ.get("DIGEST_SHORTS_MAX_SECONDS", 180))
# Videos longer than this (50 minutes) are skipped for good, in every language. 0 turns this filter off.
MAX_VIDEO_SECONDS = int(os.environ.get("DIGEST_MAX_VIDEO_SECONDS", 50 * 60))
# Playlists are dated with today's local date. If you run the script at night to prepare TOMORROW's
# listening (e.g. cron at 11pm), set DIGEST_DATE_OFFSET_HOURS=12 so a run after noon is dated tomorrow.
LISTEN_DATE_OFFSET_HOURS = int(os.environ.get("DIGEST_DATE_OFFSET_HOURS", 0))
# Read requests that fail on a dropped connection, a timeout or a 5xx/429 answer are retried this many times
# with growing pauses (about 15 seconds in total on average, one minute at the very most).
NETWORK_RETRIES = int(os.environ.get("DIGEST_NETWORK_RETRIES", 5))
# If this many channels (or videos being added) in a row still fail after their retries, the connection itself
# is down: stop the run instead of failing hundreds more times.
MAX_CONSECUTIVE_NETWORK_FAILURES = 5
# Writes (create a playlist, add a video) are tried this many times in total after a dropped connection, but only
# after checking that the first try did not already go through (see insert_item / create_playlist).
WRITE_ATTEMPTS = 3
WRITE_RETRY_PAUSE = 3          # seconds, multiplied by the attempt number
# httplib2 keeps one HTTPS connection open and reuses it. Some networks (VPN, antivirus, router, hotspot) cut a
# connection after a few tens of seconds, which shows up as "connection forcibly closed". We therefore close the
# connection and open a new one when it is older than this many seconds (0 = a new connection for every request).
CONNECTION_MAX_AGE_SECONDS = float(os.environ.get("DIGEST_CONNECTION_MAX_AGE", 10))
HTTP_TIMEOUT_SECONDS = 60
# Connection reset, timeout, DNS or TLS failure (OSError), and httplib2's own network errors.
NETWORK_ERRORS = (OSError, httplib2.HttpLib2Error)
LOG_FILE = BASE_DIR / "digest.log"
DETECT_MIN_PROB = 0.80        # below this the detected language is not trusted

# Length buckets. "<" and ">" are avoided in names because YouTube rejects them in titles.
SPLIT_SECONDS = 30 * 60
BUCKET_ORDER = ["short", "long"]
BUCKET_LABELS = {"short": "under30min", "long": "over30min"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen(video_id TEXT PRIMARY KEY, handled_at TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS pending(video_id TEXT PRIMARY KEY, published_at TEXT, first_seen TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS channels(channel_id TEXT PRIMARY KEY, title TEXT, uploads_id TEXT, lang TEXT, refreshed_at TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS daily_playlists(listen_date TEXT, bucket TEXT, lang TEXT, playlist_id TEXT, PRIMARY KEY(listen_date, bucket, lang));
CREATE TABLE IF NOT EXISTS usage(pt_day TEXT PRIMARY KEY, units INTEGER);
"""

# --------------------------------------------------------------------------- helpers

_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def parse_duration(iso):
    """ISO 8601 duration from videos.list ('PT1H2M3S') -> seconds."""
    m = _DURATION.match(iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def parse_ts(value):
    """RFC 3339 timestamp (with 'Z' or offset) -> aware datetime in UTC."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def bucket_for(seconds):
    """short: under 30:00, long: 30:00 or longer. None means 'no usable duration yet'."""
    if seconds <= 0:
        return None
    return "short" if seconds < SPLIT_SECONDS else "long"


def playlist_title(listen_date, bucket, lang):
    return f"TEMP-{listen_date}-{BUCKET_LABELS[bucket]}-{lang}"


def lang_group(lang):
    """Portuguese stays PT; every other language (English, Spanish, unknown, ...) is filed under EN."""
    return "PT" if lang == "pt" else "EN"


def norm_lang(code):
    """'pt-BR' / 'pt_br' / 'PT' -> 'pt'. Empty, junk, 'und' (undetermined), 'zxx' (no speech) -> None."""
    if not code:
        return None
    base = re.split(r"[-_]", str(code).strip().lower())[0]
    if not re.fullmatch(r"[a-z]{2,3}", base) or base in ("und", "zxx", "mul"):
        return None
    return base


def detect_text_language(text):
    """Guess the language of a piece of text with the optional `langdetect` library (no quota used)."""
    text = (text or "").strip()
    if len(text) < 20:
        return None
    try:
        from langdetect import DetectorFactory, detect_langs

        DetectorFactory.seed = 0  # same text -> same answer on every run
        best = detect_langs(text)[0]
    except Exception:  # library missing, or the text has no letters to go on
        return None
    return norm_lang(best.lang) if best.prob >= DETECT_MIN_PROB else None


def resolve_language(info, channel_lang):
    """
    Best guess of the spoken language, trying in order:
      audio      the video's own 'default audio language' tag (set by the uploader)
      video-text the video's 'default language' tag (language of its title/description)
      channel    the channel's default language tag
      detected   statistical guess from the title + start of the description
    Returns (language code, source). Falls back to ('unknown', 'none').
    """
    for code, source in ((info.audio_lang, "audio"), (info.text_lang, "video-text"), (channel_lang, "channel")):
        lang = norm_lang(code)
        if lang:
            return lang, source
    lang = detect_text_language(f"{info.title}. {info.description[:DESCRIPTION_CHARS]}")
    if lang:
        return lang, "detected"
    return "unknown", "none"


_CHANNEL_ID = re.compile(r"^UC[0-9A-Za-z_-]{22}$")


def norm_name(text):
    """Compare channel names loosely: ignore case, accents, spaces and punctuation ('Netão Bom Beef' == 'netao bom beef')."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def load_exclusions(path):
    """Channel names (or UC... channel ids) to skip, one per line; lines starting with '#' are comments."""
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return []
    return [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]


def apply_exclusions(channels, exclusions):
    """
    Split subscriptions into those to scan and those to skip.
    Names must match a subscription's title exactly after norm_name() (no partial matches, so excluding
    'Top Gear' never drops 'Top Gear Brasil'). Returns (channels to scan, excluded channel ids,
    {pattern that matched nothing: [similar subscription titles]}).
    """
    wanted_ids = {x for x in exclusions if _CHANNEL_ID.match(x)}
    wanted_names = {norm_name(x): x for x in exclusions if x not in wanted_ids and norm_name(x)}
    kept, excluded, hits = [], set(), set()
    for ch in channels:
        cid, title = ch[0], ch[1]
        key = norm_name(title)
        if cid in wanted_ids:
            hits.add(cid)
            excluded.add(cid)
        elif key in wanted_names:
            hits.add(key)
            excluded.add(cid)
        else:
            kept.append(ch)
    titles = {norm_name(c[1]): c[1] for c in kept if norm_name(c[1])}
    unmatched = {}
    for key, original in wanted_names.items():
        if key not in hits:
            close = difflib.get_close_matches(key, list(titles), n=3, cutoff=0.6)
            unmatched[original] = [titles[k] for k in close]
    for cid in wanted_ids - hits:
        unmatched[cid] = []
    return kept, excluded, unmatched


def read(request):
    """Run a READ request (list calls), retrying dropped connections, timeouts and 5xx/429 answers.

    Never use this for writes: a lost reply to an insert that actually went through would be sent a second time
    and create a duplicate playlist or entry."""
    return request.execute(num_retries=NETWORK_RETRIES)


def error_reason(exc):
    try:
        return json.loads(exc.content.decode("utf-8"))["error"]["errors"][0]["reason"]
    except Exception:
        return f"http{getattr(exc.resp, 'status', '?')}"


def notify(text):
    """Optional Telegram summary. Silent no-op unless both env vars are set."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15)
    except Exception as exc:  # never let a notification failure fail the run
        log.warning("Telegram notification failed: %s", exc)


# --------------------------------------------------------------------------- state

class Store:
    """SQLite-backed state. With dry=True it works on an in-memory copy."""

    def __init__(self, path, dry=False):
        disk = sqlite3.connect(str(path))
        if dry:
            self.db = sqlite3.connect(":memory:")
            disk.backup(self.db)
            disk.close()
        else:
            self.db = disk
        self._migrate()
        self.db.executescript(SCHEMA)
        self.db.commit()

    def _migrate(self):
        """Bring a database made by an older version of the script up to date."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(daily_playlists)")}
        if cols and "lang" not in cols:
            # Playlists tracked before language existed are kept (as lang 'old') so cleanup can still delete them.
            self.db.executescript(
                """
                ALTER TABLE daily_playlists RENAME TO daily_playlists_old;
                CREATE TABLE daily_playlists(listen_date TEXT, bucket TEXT, lang TEXT, playlist_id TEXT,
                                             PRIMARY KEY(listen_date, bucket, lang));
                INSERT INTO daily_playlists SELECT listen_date, bucket, 'old', playlist_id FROM daily_playlists_old;
                DROP TABLE daily_playlists_old;
                """
            )
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(channels)")}
        if cols and "lang" not in cols:
            self.db.execute("DROP TABLE channels")  # only a cache; it is re-fetched on the next run
        self.db.commit()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def close(self):
        self.db.close()

    # meta
    def get_meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))
        self.db.commit()

    # seen / pending
    def is_seen(self, vid):
        return self.db.execute("SELECT 1 FROM seen WHERE video_id=?", (vid,)).fetchone() is not None

    def mark_seen(self, vid, outcome):
        self.db.execute("INSERT OR REPLACE INTO seen VALUES (?,?,?)", (vid, self._now(), outcome))
        self.db.execute("DELETE FROM pending WHERE video_id=?", (vid,))
        self.db.commit()

    def add_pending(self, vid, published_iso, reason):
        self.db.execute(
            "INSERT OR IGNORE INTO pending VALUES (?,?,?,?)", (vid, published_iso, self._now(), reason)
        )
        self.db.execute("UPDATE pending SET reason=? WHERE video_id=?", (reason, vid))
        self.db.commit()

    def pending(self):
        rows = self.db.execute("SELECT video_id, published_at FROM pending").fetchall()
        return {vid: parse_ts(pub) for vid, pub in rows}

    def expire_pending(self, older_than):
        rows = self.db.execute(
            "SELECT video_id FROM pending WHERE first_seen < ?", (older_than.isoformat(),)
        ).fetchall()
        for (vid,) in rows:
            self.mark_seen(vid, "expired")
        return len(rows)

    # channel cache
    def channels(self):
        return self.db.execute("SELECT channel_id, title, uploads_id FROM channels ORDER BY title").fetchall()

    def channel_langs(self):
        rows = self.db.execute("SELECT channel_id, lang FROM channels WHERE lang IS NOT NULL AND lang != ''")
        return dict(rows.fetchall())

    def channels_age(self):
        row = self.db.execute("SELECT MIN(refreshed_at) FROM channels").fetchone()
        return None if not row or not row[0] else datetime.now(timezone.utc) - parse_ts(row[0])

    def replace_channels(self, rows):
        now = self._now()
        self.db.execute("DELETE FROM channels")
        self.db.executemany(
            "INSERT INTO channels VALUES (?,?,?,?,?)", [(cid, title, up, lang, now) for cid, title, up, lang in rows]
        )
        self.db.commit()

    # daily playlists we created
    def get_playlist(self, listen_date, bucket, lang):
        row = self.db.execute(
            "SELECT playlist_id FROM daily_playlists WHERE listen_date=? AND bucket=? AND lang=?",
            (listen_date, bucket, lang),
        ).fetchone()
        return row[0] if row else None

    def save_playlist(self, listen_date, bucket, lang, playlist_id):
        self.db.execute(
            "INSERT OR REPLACE INTO daily_playlists VALUES (?,?,?,?)", (listen_date, bucket, lang, playlist_id)
        )
        self.db.commit()

    def playlists_before(self, listen_date):
        return self.db.execute(
            "SELECT listen_date, bucket, lang, playlist_id FROM daily_playlists "
            "WHERE listen_date < ? ORDER BY listen_date, bucket, lang",
            (listen_date,),
        ).fetchall()

    def drop_playlist(self, listen_date, bucket, lang):
        self.db.execute(
            "DELETE FROM daily_playlists WHERE listen_date=? AND bucket=? AND lang=?", (listen_date, bucket, lang)
        )
        self.db.commit()

    # quota usage per Pacific day
    def get_usage(self, pt_day):
        row = self.db.execute("SELECT units FROM usage WHERE pt_day=?", (pt_day,)).fetchone()
        return row[0] if row else 0

    def set_usage(self, pt_day, units):
        self.db.execute("INSERT OR REPLACE INTO usage VALUES (?,?)", (pt_day, units))
        self.db.commit()


class Budget:
    """Local bookkeeping of YouTube quota units for the current Pacific-time day."""

    def __init__(self, store, limit=DAILY_QUOTA, margin=SAFETY_MARGIN):
        self.store, self.limit, self.margin = store, limit, margin
        self.pt_day = datetime.now(QUOTA_TZ).date().isoformat()
        self.used = store.get_usage(self.pt_day)
        self.exhausted = False  # set when YouTube itself says the quota is gone

    @property
    def remaining(self):
        return max(0, self.limit - self.margin - self.used)

    def can_spend(self, units):
        return not self.exhausted and units <= self.remaining

    def spend(self, units):
        self.used += units
        self.store.set_usage(self.pt_day, self.used)


@dataclass
class VideoInfo:
    title: str
    seconds: int
    live: str  # "none" | "live" | "upcoming"
    channel_id: str = ""
    audio_lang: str = ""
    text_lang: str = ""
    description: str = ""


@dataclass
class Video:
    id: str
    title: str
    seconds: int
    published: datetime
    bucket: str
    lang: str            # playlist language group: "PT" or "EN"
    lang_source: str
    lang_code: str = ""  # what was actually detected: "pt", "en", "es", "unknown", ...


# --------------------------------------------------------------------------- auth

class ShortLivedConnectionsHttp(httplib2.Http):
    """httplib2.Http that never reuses a connection older than CONNECTION_MAX_AGE_SECONDS."""

    def __init__(self, *args, max_age=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_age = CONNECTION_MAX_AGE_SECONDS if max_age is None else max_age
        self._opened_at = None

    def request(self, *args, **kwargs):
        now = time.monotonic()
        if self._opened_at is not None and now - self._opened_at >= self.max_age:
            for conn in list(self.connections.values()):
                try:
                    conn.close()
                except Exception:  # a connection that is already dead is exactly what we are getting rid of
                    pass
            self.connections.clear()
            self._opened_at = None
        if self._opened_at is None:
            self._opened_at = now
        return super().request(*args, **kwargs)


def build_client(creds):
    http = google_auth_httplib2.AuthorizedHttp(creds, http=ShortLivedConnectionsHttp(timeout=HTTP_TIMEOUT_SECONDS))
    return build("youtube", "v3", http=http, cache_discovery=False)


def write_private(path, text):
    """Write a file that only the current user can read (mode 600 on Linux/macOS).

    token.json holds a refresh token: whoever has it can use your YouTube account. A plain write_text()
    would leave it readable by every user of a shared machine. On Windows the folder's own permissions
    apply (a normal folder inside your user profile is not readable by other non-admin users)."""
    path = Path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(text.encode("utf-8"))
    try:
        os.chmod(path, 0o600)  # also tightens a file an earlier version created with looser permissions
    except OSError:
        pass


def get_credentials(interactive):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds and not creds.valid and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            creds = None
    if not creds or not creds.valid:
        if not interactive:
            raise RuntimeError(
                "No valid token.json. Run `python youtube_digest.py --auth` on a machine with a "
                "browser, then copy token.json next to the script."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
        creds = flow.run_local_server(port=0, prompt="consent")
    write_private(TOKEN_FILE, creds.to_json())
    return creds


# --------------------------------------------------------------------------- YouTube reads

def load_channels(yt, store, budget):
    """(channel_id, title, uploads_playlist_id) for every subscription; cached for a week."""
    age = store.channels_age()
    cached = store.channels()
    if cached and age is not None and age < timedelta(days=CHANNEL_CACHE_DAYS):
        return cached
    try:
        ids, titles, token = [], {}, None
        while True:
            resp = read(yt.subscriptions().list(
                part="snippet", mine=True, maxResults=50, pageToken=token
            ))
            budget.spend(COST_READ)
            for it in resp.get("items", []):
                cid = it["snippet"]["resourceId"]["channelId"]
                ids.append(cid)
                titles[cid] = it["snippet"].get("title", "")
            token = resp.get("nextPageToken")
            if not token:
                break
        rows = []
        for i in range(0, len(ids), 50):
            resp = read(yt.channels().list(
                part="contentDetails,snippet", id=",".join(ids[i:i + 50]), maxResults=50
            ))
            budget.spend(COST_READ)
            for it in resp.get("items", []):
                uploads = it.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
                if uploads:
                    lang = norm_lang(it.get("snippet", {}).get("defaultLanguage")) or ""
                    rows.append((it["id"], titles.get(it["id"], ""), uploads, lang))
        log.info("Subscriptions: %d found, %d with an uploads playlist", len(ids), len(rows))
        if not rows:
            raise RuntimeError("YouTube returned no subscriptions")
        store.replace_channels(rows)
        return store.channels()
    except (HttpError,) + NETWORK_ERRORS as exc:
        if cached:
            why = error_reason(exc) if isinstance(exc, HttpError) else f"{type(exc).__name__}: {exc}"
            log.warning("Could not refresh subscriptions (%s); using the cached list", why)
            return cached
        raise


def discover_new_videos(yt, channels, cutoff, store, budget, stats=None):
    """Uploads published at/after `cutoff` that we have not handled. -> ({id: published}, complete)"""
    stats = stats if stats is not None else Counter()
    found, complete = {}, True
    net_failures_in_a_row = 0
    for _cid, title, uploads in channels:
        token = None
        before = len(found)
        for _page in range(MAX_PAGES_PER_CHANNEL):
            if not budget.can_spend(COST_READ):
                return found, False
            try:
                resp = read(yt.playlistItems().list(
                    part="contentDetails", playlistId=uploads, maxResults=50, pageToken=token
                ))
            except NETWORK_ERRORS as exc:
                # Still failing after the retries. Skip this channel (it is rescanned next run because the
                # window does not advance), but give up if the connection itself seems to be down.
                net_failures_in_a_row += 1
                complete = False
                log.warning("Channel %s: network error after %d retries (%s: %s); will rescan next run",
                            title, NETWORK_RETRIES, type(exc).__name__, exc)
                if net_failures_in_a_row >= MAX_CONSECUTIVE_NETWORK_FAILURES:
                    raise ConnectionError(
                        f"{net_failures_in_a_row} channels in a row failed with network errors; "
                        f"the connection looks down. Nothing was changed; run it again when you are online."
                    ) from exc
                break
            except HttpError as exc:
                net_failures_in_a_row = 0
                budget.spend(COST_READ)
                reason = error_reason(exc)
                if exc.resp.status == 404 or reason == "playlistNotFound":
                    log.info("Skipping %s (no uploads playlist)", title)
                    break
                if reason == "quotaExceeded":
                    budget.exhausted = True
                    return found, False
                log.warning("Channel %s failed (%s); will rescan next run", title, reason)
                complete = False
                break
            net_failures_in_a_row = 0
            budget.spend(COST_READ)
            reached_old = False
            for it in resp.get("items", []):
                cd = it.get("contentDetails", {})
                vid, pub = cd.get("videoId"), cd.get("videoPublishedAt")
                if not vid or not pub:
                    continue
                published = parse_ts(pub)
                if published < cutoff:
                    reached_old = True
                    continue
                if store.is_seen(vid):
                    stats["already_queued"] += 1
                else:
                    found[vid] = published
            token = resp.get("nextPageToken")
            if reached_old or not token:
                break
        log.debug("%-40s %d new", title[:40], len(found) - before)
    return found, complete


def fetch_details(yt, ids, budget):
    """videos.list in batches of 50. -> ({id: VideoInfo}, ids_we_actually_asked_about)"""
    ids = list(ids)
    details, attempted = {}, set()
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        if not budget.can_spend(COST_READ):
            break
        resp = read(yt.videos().list(part="contentDetails,snippet", id=",".join(chunk)))
        budget.spend(COST_READ)
        attempted.update(chunk)
        for it in resp.get("items", []):
            sn = it["snippet"]
            details[it["id"]] = VideoInfo(
                title=sn.get("title", ""),
                seconds=parse_duration(it["contentDetails"].get("duration")),
                live=sn.get("liveBroadcastContent", "none"),
                channel_id=sn.get("channelId", ""),
                audio_lang=sn.get("defaultAudioLanguage", ""),
                text_lang=sn.get("defaultLanguage", ""),
                description=sn.get("description", "")[:DESCRIPTION_CHARS],
            )
    return details, attempted


def classify(candidates, details, attempted, store, stats=None, channel_langs=None, excluded_ids=None):
    stats = stats if stats is not None else Counter()
    channel_langs = channel_langs or {}
    excluded_ids = excluded_ids or set()
    videos = []
    for vid, published in candidates.items():
        if vid not in attempted:
            store.add_pending(vid, published.isoformat(), "not-looked-up")
            stats["not_looked_up"] += 1
            continue
        info = details.get(vid)
        if info is None:
            store.mark_seen(vid, "unavailable")  # deleted or private
            stats["unavailable"] += 1
            log.debug("skip  %s  unavailable (deleted or private)", vid)
        elif info.channel_id in excluded_ids:
            # e.g. a video deferred on an earlier night, from a channel that has since been excluded
            store.mark_seen(vid, "excluded-channel")
            stats["excluded_channel"] += 1
            log.debug("skip  %s  excluded channel - %s", vid, info.title)
        elif info.live in ("live", "upcoming"):
            store.add_pending(vid, published.isoformat(), info.live)  # try again tomorrow
            stats["live_or_upcoming"] += 1
            log.debug("hold  %s  %s - %s", vid, info.live, info.title)
        elif SHORTS_MAX_SECONDS and 0 < info.seconds <= SHORTS_MAX_SECONDS:
            # Shorts-length: skipped for good (the API has no "is a Short" flag, so length is the test)
            store.mark_seen(vid, "short-form")
            stats["short_form"] += 1
            log.debug("skip  %s  Shorts length (%ds) - %s", vid, info.seconds, info.title)
        elif MAX_VIDEO_SECONDS and info.seconds > MAX_VIDEO_SECONDS:
            store.mark_seen(vid, "too-long")
            stats["too_long"] += 1
            log.debug("skip  %s  too long (%ds) - %s", vid, info.seconds, info.title)
        else:
            bucket = bucket_for(info.seconds)
            if bucket is None:
                store.add_pending(vid, published.isoformat(), "no-duration")  # e.g. a premiere that just ended
                stats["no_duration"] += 1
                log.debug("hold  %s  no duration yet - %s", vid, info.title)
            else:
                code, source = resolve_language(info, channel_langs.get(info.channel_id))
                videos.append(Video(vid, info.title, info.seconds, published, bucket, lang_group(code), source, code))
    return videos


# --------------------------------------------------------------------------- YouTube writes

def find_playlist_by_title(yt, budget, title):
    """Id of one of YOUR playlists with exactly this title, or None (1 quota unit per 50 playlists)."""
    token = None
    while True:
        resp = read(yt.playlists().list(part="snippet", mine=True, maxResults=50, pageToken=token))
        budget.spend(COST_READ)
        for it in resp.get("items", []):
            if it.get("snippet", {}).get("title") == title:
                return it["id"]
        token = resp.get("nextPageToken")
        if not token:
            return None


def video_in_playlist(yt, budget, playlist_id, video_id):
    resp = read(yt.playlistItems().list(part="id", playlistId=playlist_id, videoId=video_id, maxResults=1))
    budget.spend(COST_READ)
    return bool(resp.get("items"))


def create_playlist(yt, budget, title):
    """playlists.insert that survives a dropped connection without creating the playlist twice.

    If the reply to an insert is lost we cannot know whether YouTube created the playlist, so before sending it
    again we look for one with that exact title. If even that check fails we stop and raise (a missing playlist is
    better than two)."""
    body = {
        "snippet": {"title": title, "description": "Created by youtube_digest.py"},
        "status": {"privacyStatus": "private"},
    }
    last = None
    for attempt in range(WRITE_ATTEMPTS):
        if attempt:
            time.sleep(WRITE_RETRY_PAUSE * attempt)
            try:
                found = find_playlist_by_title(yt, budget, title)
            except NETWORK_ERRORS:
                raise last
            if found:
                log.info("Playlist '%s' had been created before the connection dropped; using it", title)
                return found
        try:
            return yt.playlists().insert(part="snippet,status", body=body).execute()["id"]
        except NETWORK_ERRORS as exc:
            last = exc
            log.warning("Creating playlist '%s': connection dropped (%s: %s)", title, type(exc).__name__, exc)
    raise last


def insert_item(yt, budget, playlist_id, video_id):
    """playlistItems.insert that survives a dropped connection without adding the video twice.

    Google does not document that the API rejects a video that is already in the playlist, so after a lost reply we
    ask the playlist whether the video is there before sending the insert again."""
    body = {"snippet": {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}
    last = None
    for attempt in range(WRITE_ATTEMPTS):
        if attempt:
            time.sleep(WRITE_RETRY_PAUSE * attempt)
            try:
                if video_in_playlist(yt, budget, playlist_id, video_id):
                    return
            except NETWORK_ERRORS:
                raise last
        try:
            yt.playlistItems().insert(part="snippet", body=body).execute()
            return
        except NETWORK_ERRORS as exc:
            last = exc
            log.warning("Adding %s: connection dropped (%s: %s)", video_id, type(exc).__name__, exc)
    raise last


def ensure_playlist(yt, store, budget, key, lang, title, listen_date, dry):
    existing = store.get_playlist(listen_date, key, lang)
    if existing:
        return existing
    if dry:
        log.info("[dry-run] would create playlist '%s'", title)
        return f"DRY-{title}"
    if not budget.can_spend(COST_WRITE):
        return None
    try:
        playlist_id = create_playlist(yt, budget, title)
    except HttpError as exc:
        budget.spend(COST_WRITE)
        if error_reason(exc) == "quotaExceeded":
            budget.exhausted = True
        log.error("Creating playlist '%s' failed: %s", title, error_reason(exc))
        return None
    except NETWORK_ERRORS as exc:
        budget.spend(COST_WRITE)
        log.error("Creating playlist '%s' failed: network error (%s: %s)", title, type(exc).__name__, exc)
        return None
    budget.spend(COST_WRITE)
    store.save_playlist(listen_date, key, lang, playlist_id)
    return playlist_id


def plan_cost(chosen, store, listen_date, old_count):
    """Quota units needed to add `chosen`: one insert per video, one per new playlist, one per old playlist deleted."""
    new_groups = {(v.bucket, v.lang) for v in chosen if not store.get_playlist(listen_date, v.bucket, v.lang)}
    return COST_WRITE * (len(chosen) + len(new_groups) + old_count)


def drop_empty_playlist(yt, store, budget, listen_date, key, lang, pid, title, problems):
    """A playlist we just created ended up with nothing in it (every add failed): do not leave it behind."""
    if not budget.can_spend(COST_WRITE):
        problems.append(f"{title} stayed empty and could not be deleted (quota); delete it by hand")
        return
    try:
        yt.playlists().delete(id=pid).execute(num_retries=NETWORK_RETRIES)   # safe to repeat: 404 = already gone
    except NETWORK_ERRORS as exc:
        problems.append(f"{title} is empty and could not be deleted (network error: {type(exc).__name__})")
        return
    except HttpError as exc:
        budget.spend(COST_WRITE)
        if exc.resp.status != 404:
            problems.append(f"{title} is empty and could not be deleted ({error_reason(exc)})")
            return
    else:
        budget.spend(COST_WRITE)
    store.drop_playlist(listen_date, key, lang)
    log.info("Deleted %s again because nothing could be added to it", title)


def apply_plan(yt, store, budget, to_add, listen_date, dry):
    added, per_playlist, problems = Counter(), Counter(), []
    net_failed, streak, connection_down = 0, 0, False
    groups = {}
    for v in to_add:
        groups.setdefault((v.bucket, v.lang), []).append(v)
    rank = {key: i for i, key in enumerate(BUCKET_ORDER)}
    for key, lang in sorted(groups, key=lambda g: (rank[g[0]], g[1])):
        items = groups[(key, lang)]
        if connection_down:
            for v in items:
                store.add_pending(v.id, v.published.isoformat(), "retry:network")
            net_failed += len(items)
            continue
        title = playlist_title(listen_date, key, lang)
        existed = store.get_playlist(listen_date, key, lang) is not None
        pid = ensure_playlist(yt, store, budget, key, lang, title, listen_date, dry)
        if pid is None:
            for v in items:
                store.add_pending(v.id, v.published.isoformat(), "no-playlist")
            problems.append(f"could not create {title}; {len(items)} video(s) carried over")
            continue
        for idx, v in enumerate(items):
            if dry:
                log.info("[dry-run] %s  %-6s %5.1f min  %s  %s", v.id, key, v.seconds / 60, v.lang, v.title)
                added[key] += 1
                per_playlist[title] += 1
                continue
            if not budget.can_spend(COST_WRITE):
                for rest in items[idx:]:
                    store.add_pending(rest.id, rest.published.isoformat(), "over-budget")
                problems.append(f"quota budget reached; {len(items) - idx} video(s) for {title} carried over")
                break
            try:
                insert_item(yt, budget, pid, v.id)
                streak = 0
                budget.spend(COST_WRITE)
                store.mark_seen(v.id, f"added:{key}:{lang}")
                added[key] += 1
                per_playlist[title] += 1
                log.debug("add   %s  %-6s %5.1f min  %s (%s, %s)  %s", v.id, key, v.seconds / 60, v.lang, v.lang_code, v.lang_source, v.title)
            except NETWORK_ERRORS:
                # Still failing after the retries and the "did it already go through?" check.
                budget.spend(COST_WRITE)
                streak += 1
                net_failed += 1
                store.add_pending(v.id, v.published.isoformat(), "retry:network")
                if streak >= MAX_CONSECUTIVE_NETWORK_FAILURES:
                    connection_down = True
                    for rest in items[idx + 1:]:
                        store.add_pending(rest.id, rest.published.isoformat(), "retry:network")
                    net_failed += len(items) - idx - 1
                    break
            except HttpError as exc:
                streak = 0
                budget.spend(COST_WRITE)
                reason = error_reason(exc)
                if reason in ("quotaExceeded", "dailyLimitExceeded"):
                    budget.exhausted = True
                    for rest in items[idx:]:
                        store.add_pending(rest.id, rest.published.isoformat(), "over-budget")
                    problems.append("YouTube reports the daily quota is used up; the rest is carried over")
                    break
                if reason in ("videoNotFound", "videoAlreadyInPlaylist"):
                    store.mark_seen(v.id, f"skipped:{reason}")
                else:
                    store.add_pending(v.id, v.published.isoformat(), f"retry:{reason}")
                    problems.append(f"{v.id}: {reason} (will retry)")
        if not dry and not existed and per_playlist[title] == 0:
            drop_empty_playlist(yt, store, budget, listen_date, key, lang, pid, title, problems)
    if net_failed:
        problems.append(f"{net_failed} video(s) not added because the connection to YouTube kept dropping"
                        f"{' (it looks down)' if connection_down else ''}; carried over to the next run")
    return added, per_playlist, problems


def cleanup_old(yt, store, budget, listen_date, dry):
    """Delete playlists this script created on earlier days (never touches any other playlist). Only runs with --delete-old."""
    removed = 0
    for old_date, key, lang, pid in store.playlists_before(listen_date):
        if dry:
            log.info("[dry-run] would delete old %s/%s playlist from %s", key, lang, old_date)
            removed += 1
            continue
        if not budget.can_spend(COST_WRITE):
            break
        try:
            yt.playlists().delete(id=pid).execute(num_retries=NETWORK_RETRIES)   # safe to repeat: 404 = already gone
        except NETWORK_ERRORS as exc:
            log.warning("Could not delete playlist %s: network error (%s: %s)", pid, type(exc).__name__, exc)
            continue
        except HttpError as exc:
            budget.spend(COST_WRITE)
            if exc.resp.status != 404:  # 404 = you already deleted it by hand
                log.warning("Could not delete playlist %s: %s", pid, error_reason(exc))
                continue
        else:
            budget.spend(COST_WRITE)
        store.drop_playlist(old_date, key, lang)
        removed += 1
    return removed


# --------------------------------------------------------------------------- main flow

def compute_cutoff(store, now, lookback_hours=None):
    if lookback_hours:
        return now - timedelta(hours=lookback_hours)
    last = store.get_meta("last_run")
    if last:
        cutoff = parse_ts(last) - timedelta(minutes=OVERLAP_MINUTES)
        return max(cutoff, now - timedelta(hours=MAX_LOOKBACK_HOURS))
    return now - timedelta(hours=FIRST_RUN_LOOKBACK_HOURS)


def run(yt, store, args, exclusions=None):
    dry = args.dry_run
    started = datetime.now(timezone.utc)
    budget = Budget(store)
    cutoff = compute_cutoff(store, started, args.lookback_hours)
    log.info("Looking for uploads since %s UTC (quota used today: %d)", cutoff.strftime("%Y-%m-%d %H:%M"), budget.used)
    try:
        import langdetect  # noqa: F401
    except ImportError:
        log.warning("langdetect is not installed: videos without a language tag will be labelled 'unknown' "
                    "(fix: pip install langdetect)")

    stats = Counter()
    channels = load_channels(yt, store, budget)
    scan, excluded_ids, unmatched = apply_exclusions(channels, exclusions or [])
    found, complete = discover_new_videos(yt, scan, cutoff, store, budget, stats)
    store.expire_pending(started - timedelta(days=PENDING_MAX_DAYS))
    pending_before = store.pending()
    candidates = {**pending_before, **found}
    details, attempted = fetch_details(yt, candidates.keys(), budget)
    videos = classify(candidates, details, attempted, store, stats, store.channel_langs(), excluded_ids)

    # Playlists are named for the day you will listen (today, unless DIGEST_DATE_OFFSET_HOURS shifts it).
    listen_date = (datetime.now(LOCAL_TZ) + timedelta(hours=LISTEN_DATE_OFFSET_HOURS)).date().isoformat()

    # Newest first. Take as many as max-adds and the quota allow (videos + new playlists + old playlists
    # to delete all cost 50 units each); whatever does not fit is carried over to the next run.
    videos.sort(key=lambda v: v.published, reverse=True)
    old_count = len(store.playlists_before(listen_date)) if args.delete_old else 0
    wanted = min(args.max_adds, len(videos))
    cap = wanted
    while cap > 0 and plan_cost(videos[:cap], store, listen_date, old_count) > budget.remaining:
        cap -= 1
    quota_limited = cap < wanted
    to_add, deferred = videos[:cap], videos[cap:]
    for v in deferred:
        store.add_pending(v.id, v.published.isoformat(), "over-budget")
        log.debug("defer %s  %-6s %5.1f min  %s (%s, %s)  %s", v.id, v.bucket, v.seconds / 60, v.lang, v.lang_code, v.lang_source, v.title)

    added, per_playlist, problems = apply_plan(yt, store, budget, to_add, listen_date, dry)
    removed = cleanup_old(yt, store, budget, listen_date, dry) if args.delete_old else 0

    if complete:
        store.set_meta("last_run", started.isoformat())
    else:
        problems.append("some channels could not be scanned; the window was not advanced")

    if stats["not_looked_up"]:
        problems.append(f"{stats['not_looked_up']} video(s) not looked up (quota); carried over")

    total = sum(added.values())
    carried = len(set(pending_before) - set(found))
    group_counts = Counter(v.lang for v in videos)
    src_counts = Counter(v.lang_source for v in videos)
    others = Counter(v.lang_code for v in videos if v.lang == "EN")
    others_text = ", ".join(f"{code} {n}" for code, n in others.most_common()) or "none"
    sources = ", ".join(f"{s} {src_counts[s]}" for s in ("audio", "video-text", "channel", "detected", "none") if src_counts[s]) or "none"
    lines = [
        f"{'[dry-run] ' if dry else ''}YouTube digest for {listen_date}",
        f"  window:   uploads since {cutoff:%Y-%m-%d %H:%M} UTC across {len(scan)} channels",
        f"  excluded: {len(excluded_ids)} channel(s) not scanned; "
        f"{stats['excluded_channel']} earlier-queued video(s) from them dropped",
        f"  found:    {len(found)} new, {carried} carried over from earlier nights, "
        f"{stats['already_queued']} already queued before",
        f"  skipped:  {stats['live_or_upcoming']} live/upcoming and {stats['no_duration']} with no duration yet "
        f"(both retried later), {stats['unavailable']} unavailable, "
        f"{stats['short_form']} Shorts (up to {SHORTS_MAX_SECONDS}s), "
        f"{stats['too_long']} longer than {MAX_VIDEO_SECONDS // 60} min",
        f"  queued:   {total} (under30min {added['short']}, over30min {added['long']})",
        f"  language: of {len(videos)} eligible videos: PT {group_counts['PT']}, EN {group_counts['EN']} "
        f"(EN = every non-Portuguese language: {others_text}); decided by: {sources}",
        f"  deferred: {len(deferred)} (limit this run is {cap}: max-adds {args.max_adds}"
        f"{', cut further by quota' if quota_limited else ''})",
    ]
    for name, similar in unmatched.items():
        hint = f" (similar subscriptions: {', '.join(similar)})" if similar else ""
        lines.append(f'  no match: "{name}" is not one of your subscriptions{hint}')
    for title, n in sorted(per_playlist.items()):
        lines.append(f"  playlist: {title}  ({n})")
    if args.delete_old:
        lines.append(f"  cleanup:  {removed} old playlist(s) removed; quota used today ~{budget.used}/{DAILY_QUOTA}")
    else:
        lines.append(f"  cleanup:  off, playlists from earlier days are kept (delete them by hand); "
                     f"quota used today ~{budget.used}/{DAILY_QUOTA}")
    if problems:
        lines.append("  problems: " + "; ".join(problems))
    return "\n".join(lines)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Sort new uploads from your subscriptions into length/language playlists.")
    p.add_argument("--auth", action="store_true", help="run the one-time browser login and save token.json")
    p.add_argument("--dry-run", action="store_true", help="read from YouTube but change nothing (no writes, no state)")
    p.add_argument("--delete-old", action="store_true",
                   help="delete the playlists this script created on earlier days (off by default: you delete them by hand)")
    p.add_argument("--keep-old", action="store_true", help=argparse.SUPPRESS)  # old name; keeping is now the default
    p.add_argument("--max-adds", type=int, default=MAX_ADDS_PER_RUN, help="videos to add per run (default %(default)s)")
    p.add_argument("--lookback-hours", type=int, help="ignore the saved last-run time and look back this many hours")
    p.add_argument("--explain", action="store_true", help="log one line per video and per channel showing what happened to it")
    return p.parse_args(argv)


def setup_logging():
    """Log to digest.log (rotated) and, when there is a console, to it as well.

    A task started by Windows Task Scheduler through pythonw.exe has no console (sys.stderr is None),
    so the file is the only place to see what happened."""
    handlers = []
    try:
        handlers.append(RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"))
    except OSError:
        pass  # read-only folder etc.: carry on without a log file
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=handlers or [logging.NullHandler()], force=True)


def main(argv=None):
    args = parse_args(argv)
    setup_logging()
    if args.explain:
        log.setLevel(logging.DEBUG)
    if args.auth:
        get_credentials(interactive=True)
        log.info("Saved %s - copy it next to the script on your server.", TOKEN_FILE)
        return 0
    store = None
    try:
        creds = get_credentials(interactive=False)
        yt = build_client(creds)
        store = Store(DB_FILE, dry=args.dry_run)
        summary = run(yt, store, args, load_exclusions(EXCLUDE_FILE))
    except Exception as exc:
        log.exception("Run failed")
        if not args.dry_run:
            notify(f"YouTube digest FAILED: {exc}")
        return 1
    finally:
        if store is not None:
            store.close()
    log.info(summary)
    if not args.dry_run:
        notify(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
