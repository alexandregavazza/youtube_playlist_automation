"""Offline tests for youtube_digest.py using a fake YouTube client (no network, no credentials)."""

import argparse
import os
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

from googleapiclient.errors import HttpError

import youtube_digest as yd

try:
    import langdetect  # noqa: F401
    HAVE_LANGDETECT = True
except ImportError:
    HAVE_LANGDETECT = False


class Req:
    retries_seen = []          # the num_retries each execute() call was given

    def __init__(self, value=None, error=None):
        self.value, self.error = value, error

    def execute(self, num_retries=0):
        Req.retries_seen.append(num_retries)
        if self.error:
            raise self.error
        return self.value


class _Resp:
    def __init__(self, status):
        self.status, self.reason = status, "x"


def http_error(status, reason):
    body = ('{"error": {"errors": [{"reason": "%s"}]}}' % reason).encode()
    return HttpError(_Resp(status), body)


class FakeYT:
    """Just enough of the YouTube Data API surface that youtube_digest.py touches."""

    def __init__(self):
        self.subs = []           # [(channel_id, title)]
        self.channel_lang = {}   # channel_id -> defaultLanguage tag
        self.uploads = {}        # channel_id -> [(video_id, published_iso)]
        self.video_data = {}     # video_id -> dict made by vd()
        self.created, self.inserted, self.deleted = [], [], []
        self.calls = []
        self.insert_errors = {}  # video_id -> error reason
        self.net_fail = set()    # channel ids whose uploads listing dies with a connection reset
        self.subs_net_fail = False
        self.item_drops = {}     # video_id -> ["before" | "after", ...]: per attempt, the connection drops before the
                                 #   insert reaches YouTube, or after YouTube stored it (the reply is lost)
        self.playlist_drops = []  # same idea for playlists.insert
        self.verify_fails = False  # the "is it already there?" lookups fail too

    def subscriptions(self):
        yt = self

        class R:
            def list(_, **kw):
                yt.calls.append("subscriptions.list")
                if yt.subs_net_fail:
                    return Req(error=ConnectionResetError(10054, "An existing connection was forcibly closed"))
                return Req({"items": [
                    {"snippet": {"title": t, "resourceId": {"channelId": c}}} for c, t in yt.subs
                ]})
        return R()

    def channels(self):
        yt = self

        class R:
            def list(_, **kw):
                yt.calls.append("channels.list")
                items = []
                for c in kw["id"].split(","):
                    item = {"id": c, "contentDetails": {"relatedPlaylists": {"uploads": "UU" + c}}, "snippet": {}}
                    if c in yt.channel_lang:
                        item["snippet"]["defaultLanguage"] = yt.channel_lang[c]
                    items.append(item)
                return Req({"items": items})
        return R()

    def playlistItems(self):
        yt = self

        class R:
            def list(_, **kw):
                yt.calls.append("playlistItems.list")
                if kw.get("videoId"):            # the "is this video already in the playlist?" check
                    if yt.verify_fails:
                        return Req(error=ConnectionResetError(10054, "reset"))
                    hit = [{"id": "item-" + v} for p, v in yt.inserted
                           if p == kw["playlistId"] and v == kw["videoId"]]
                    return Req({"items": hit})
                cid = kw["playlistId"][2:]
                if cid in yt.net_fail:
                    return Req(error=ConnectionResetError(10054, "An existing connection was forcibly closed"))
                return Req({"items": [
                    {"contentDetails": {"videoId": v, "videoPublishedAt": p}}
                    for v, p in yt.uploads.get(cid, [])
                ]})

            def insert(_, part, body):
                yt.calls.append("playlistItems.insert")
                vid = body["snippet"]["resourceId"]["videoId"]
                modes = yt.item_drops.get(vid)
                if modes:
                    mode = modes.pop(0)
                    if mode == "after":
                        yt.inserted.append((body["snippet"]["playlistId"], vid))
                    return Req(error=ConnectionResetError(10054, "forcibly closed"))
                if vid in yt.insert_errors:
                    return Req(error=http_error(403, yt.insert_errors[vid]))
                yt.inserted.append((body["snippet"]["playlistId"], vid))
                return Req({"id": "item-" + vid})
        return R()

    def playlists(self):
        yt = self

        class R:
            def insert(_, part, body):
                yt.calls.append("playlists.insert")
                mode = yt.playlist_drops.pop(0) if yt.playlist_drops else None
                if mode == "before":
                    return Req(error=ConnectionResetError(10054, "forcibly closed"))
                pid = f"PL{len(yt.created) + 1}"
                yt.created.append((pid, body["snippet"]["title"]))
                if mode == "after":
                    return Req(error=ConnectionResetError(10054, "forcibly closed"))
                return Req({"id": pid})

            def list(_, **kw):
                yt.calls.append("playlists.list")
                if yt.verify_fails:
                    return Req(error=ConnectionResetError(10054, "reset"))
                return Req({"items": [{"id": pid, "snippet": {"title": t}} for pid, t in yt.created]})

            def delete(_, id):
                yt.calls.append("playlists.delete")
                yt.deleted.append(id)
                return Req({})
        return R()

    def videos(self):
        yt = self

        class R:
            def list(_, **kw):
                yt.calls.append("videos.list")
                chan_of = {v: c for c, items in yt.uploads.items() for v, _p in items}
                items = []
                for vid in kw["id"].split(","):
                    d = yt.video_data.get(vid)
                    if d is None:
                        continue
                    snippet = {
                        "title": d["title"],
                        "liveBroadcastContent": d["live"],
                        "channelId": chan_of.get(vid, ""),
                        "description": d["desc"],
                    }
                    if d["audio"]:
                        snippet["defaultAudioLanguage"] = d["audio"]
                    if d["text"]:
                        snippet["defaultLanguage"] = d["text"]
                    items.append({"id": vid, "contentDetails": {"duration": d["duration"]}, "snippet": snippet})
                return Req({"items": items})
        return R()


def vd(duration, title, live="none", audio="", text="", desc=""):
    return {"duration": duration, "live": live, "title": title, "audio": audio, "text": text, "desc": desc}


def iso(hours_ago):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_world():
    yt = FakeYT()
    yt.subs = [("A", "Chan A"), ("B", "Chan B"), ("C", "Chan C")]
    yt.channel_lang = {"C": "es"}
    yt.uploads = {
        "A": [("a_short", iso(2)), ("a_clip", iso(3)), ("a_old", iso(24 * 3))],
        "B": [("b_med", iso(4)), ("b_long", iso(5)), ("b_live", iso(1)), ("b_unk", iso(4.5)), ("b_ptlong", iso(6))],
        "C": [("c_up", iso(1)), ("c_chan", iso(3.5))],
    }
    yt.video_data = {
        "a_short": vd("PT5M30S", "short one", audio="en"),
        "a_clip": vd("PT2M", "tiny clip", audio="en"),                # Shorts-length (3:00 or less): skipped
        "a_old": vd("PT20M", "too old", audio="en"),
        "b_med": vd("PT15M", "medium one", audio="pt-BR"),
        "b_long": vd("PT48M", "long one", text="en"),                 # language from the video-text tag
        "b_live": vd("P0D", "live now", live="live"),
        "c_up": vd("P0D", "premiere", live="upcoming"),
        "c_chan": vd("PT12M", "x", ),                                 # language from the channel tag (es)
        "b_unk": vd("PT8M", "x"),                                     # nothing to go on (channel B has no tag) -> unknown
        "b_ptlong": vd("PT45M", "episodio longo", audio="pt"),        # Portuguese, over 30 minutes
    }
    return yt


def args(**kw):
    base = dict(dry_run=False, delete_old=False, max_adds=180, lookback_hours=None)
    base.update(kw)
    return argparse.Namespace(**base)


def listen_date():
    return (datetime.now(yd.LOCAL_TZ) + timedelta(hours=yd.LISTEN_DATE_OFFSET_HOURS)).date().isoformat()


class Info:
    def __init__(self, audio="", text="", title="x", description=""):
        self.audio_lang, self.text_lang, self.title, self.description = audio, text, title, description


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "digest.db"
        self.store = yd.Store(self.db_path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    # ---- pure helpers
    def test_duration_parsing(self):
        self.assertEqual(yd.parse_duration("PT5M30S"), 330)
        self.assertEqual(yd.parse_duration("PT1H"), 3600)
        self.assertEqual(yd.parse_duration("PT1H2M3S"), 3723)
        self.assertEqual(yd.parse_duration("P1DT1H"), 90000)
        self.assertEqual(yd.parse_duration("P0D"), 0)
        self.assertEqual(yd.parse_duration(None), 0)

    def test_bucket_edges(self):
        self.assertIsNone(yd.bucket_for(0))            # no duration yet
        self.assertEqual(yd.bucket_for(1), "short")    # no minimum length
        self.assertEqual(yd.bucket_for(1799), "short")
        self.assertEqual(yd.bucket_for(1800), "long")   # exactly 30:00 goes to over30min
        self.assertEqual(yd.bucket_for(99999), "long")

    def test_playlist_title(self):
        self.assertEqual(yd.playlist_title("2026-12-12", "short", "EN"), "TEMP-2026-12-12-under30min-EN")
        self.assertEqual(yd.playlist_title("2026-12-12", "long", "PT"), "TEMP-2026-12-12-over30min-PT")

    def test_lang_group_is_pt_or_en(self):
        self.assertEqual(yd.lang_group("pt"), "PT")
        for other in ("en", "es", "fr", "zh", "unknown"):
            self.assertEqual(yd.lang_group(other), "EN")

    def test_parse_ts_handles_z(self):
        self.assertEqual(yd.parse_ts("2026-12-11T12:00:00Z").hour, 12)

    def test_norm_lang(self):
        self.assertEqual(yd.norm_lang("pt-BR"), "pt")
        self.assertEqual(yd.norm_lang("EN"), "en")
        self.assertEqual(yd.norm_lang("zh_TW"), "zh")
        for junk in ("", None, "und", "zxx", "mul", "123", "e"):
            self.assertIsNone(yd.norm_lang(junk))

    def test_language_resolution_order(self):
        self.assertEqual(yd.resolve_language(Info(audio="pt-BR", text="en"), "es"), ("pt", "audio"))
        self.assertEqual(yd.resolve_language(Info(text="en"), "es"), ("en", "video-text"))
        self.assertEqual(yd.resolve_language(Info(), "es"), ("es", "channel"))
        self.assertEqual(yd.resolve_language(Info(audio="und", text="zxx"), "fr"), ("fr", "channel"))
        self.assertEqual(yd.resolve_language(Info(), None), ("unknown", "none"))

    @unittest.skipUnless(HAVE_LANGDETECT, "langdetect not installed")
    def test_language_detected_from_text(self):
        en = Info(title="How startups raise money",
                  description="In this episode we talk about how startups raise money and why founders "
                              "should care about cash flow before they start hiring.")
        pt = Info(title="Como as empresas levantam dinheiro",
                  description="Neste episódio conversamos sobre como as empresas levantam dinheiro e por que "
                              "os fundadores devem se preocupar com o fluxo de caixa antes de contratar.")
        self.assertEqual(yd.resolve_language(en, None), ("en", "detected"))
        self.assertEqual(yd.resolve_language(pt, None), ("pt", "detected"))

    # ---- full runs
    def test_full_run_names_buckets_languages_and_quota(self):
        yt = build_world()
        summary = yd.run(yt, self.store, args())
        d = listen_date()
        expected = {
            f"TEMP-{d}-under30min-EN", f"TEMP-{d}-under30min-PT",
            f"TEMP-{d}-over30min-EN", f"TEMP-{d}-over30min-PT",
        }
        self.assertEqual({t for _pid, t in yt.created}, expected)
        pid_title = dict(yt.created)
        placed = {vid: pid_title[pid] for pid, vid in yt.inserted}
        self.assertEqual(placed["a_short"], f"TEMP-{d}-under30min-EN")
        self.assertNotIn("a_clip", placed)      # the 2-minute clip is Shorts-length: never queued
        self.assertEqual(placed["b_med"], f"TEMP-{d}-under30min-PT")        # pt-BR -> PT
        self.assertEqual(placed["b_long"], f"TEMP-{d}-over30min-EN")
        self.assertEqual(placed["b_ptlong"], f"TEMP-{d}-over30min-PT")
        self.assertEqual(placed["c_chan"], f"TEMP-{d}-under30min-EN")       # Spanish -> EN (any non-Portuguese)
        self.assertEqual(placed["b_unk"], f"TEMP-{d}-under30min-EN")        # unknown -> EN
        self.assertEqual(len(placed), 6)
        self.assertTrue(self.store.is_seen("a_clip"))                       # skipped for good
        self.assertFalse(self.store.is_seen("a_old"))                       # outside the 30h first-run window
        self.assertEqual(set(self.store.pending()), {"b_live", "c_up"})
        # 1 subs + 1 channels + 3 uploads lists + 1 videos.list = 6 reads; 4 playlists*50 + 6 inserts*50
        self.assertEqual(yd.Budget(self.store).used, 6 + 200 + 300)
        self.assertIn("queued:   6 (under30min 4, over30min 2)", summary)

    def test_second_run_is_idempotent_and_ended_livestream_is_picked_up(self):
        yt = build_world()
        yd.run(yt, self.store, args())
        inserted_before = len(yt.inserted)
        yd.run(yt, self.store, args())
        self.assertEqual(len(yt.inserted), inserted_before)     # nothing duplicated
        self.assertEqual(len(yt.created), 4)
        # the livestream ends and becomes a replay of exactly 30:00, which belongs in over30min
        yt.video_data["b_live"] = vd("PT30M", "replay", audio="en")
        yd.run(yt, self.store, args())
        self.assertIn("b_live", [v for _p, v in yt.inserted])
        self.assertEqual(len(yt.created), 4)                    # reused today's over30min-EN playlist
        over30_en = [pid for pid, t in yt.created if t.endswith("over30min-EN")][0]
        self.assertIn((over30_en, "b_live"), yt.inserted)
        self.assertNotIn("b_live", self.store.pending())

    def test_cap_defers_oldest_and_next_run_catches_up(self):
        yt = build_world()
        yd.run(yt, self.store, args(max_adds=1))
        self.assertEqual([v for _p, v in yt.inserted], ["a_short"])   # newest eligible (2h ago)
        self.assertTrue({"b_med", "b_long", "c_chan", "b_unk", "b_ptlong"} <= set(self.store.pending()))
        yd.run(yt, self.store, args(max_adds=180))
        self.assertEqual({v for _p, v in yt.inserted},
                         {"a_short", "b_med", "b_long", "c_chan", "b_unk", "b_ptlong"})

    def test_summary_explains_where_every_video_went(self):
        yt = build_world()
        summary = yd.run(yt, self.store, args(max_adds=2))
        self.assertIn("found:    9 new, 0 carried over", summary)          # a_old is outside the window
        self.assertIn("1 Shorts (up to 180s)", summary)                     # a_clip
        self.assertIn("2 live/upcoming", summary)                           # b_live, c_up
        self.assertIn("queued:   2 (under30min 2, over30min 0)", summary)
        self.assertIn("of 6 eligible videos: PT 2, EN 4", summary)
        self.assertIn("en 2", summary)                                      # what EN is made of
        self.assertIn("es 1", summary)
        self.assertIn("unknown 1", summary)
        self.assertIn("audio 3", summary)
        self.assertIn("channel 1", summary)
        self.assertIn("deferred: 4 (limit this run is 2", summary)
        self.assertIn(f"playlist: TEMP-{listen_date()}-under30min-EN  (2)", summary)
        second = yd.run(yt, self.store, args(max_adds=180))
        self.assertIn("6 carried over", second)                             # 4 deferred + 2 held
        self.assertIn("queued:   4 (under30min 2, over30min 2)", second)
        self.assertIn("deferred: 0", second)

    def test_shorts_length_videos_are_skipped_for_good(self):
        yt = build_world()
        yt.video_data["a_clip"] = vd("PT3M", "exactly three minutes", audio="en")        # 180s: Shorts-length
        yt.video_data["a_short"] = vd("PT3M1S", "just over three minutes", audio="en")   # 181s: cannot be a Short
        summary = yd.run(yt, self.store, args())
        placed = {v for _p, v in yt.inserted}
        self.assertNotIn("a_clip", placed)
        self.assertIn("a_short", placed)
        self.assertTrue(self.store.is_seen("a_clip"))
        self.assertNotIn("a_clip", self.store.pending())
        self.assertIn("1 Shorts (up to 180s)", summary)

    def test_a_queued_leftover_that_is_shorts_length_is_dropped_too(self):
        yt = build_world()
        yd.run(yt, self.store, args(max_adds=1))
        self.store.add_pending("a_clip", iso(3), "over-budget")   # as if an older version had deferred it
        yd.run(yt, self.store, args())
        self.assertNotIn("a_clip", {v for _p, v in yt.inserted})
        self.assertNotIn("a_clip", self.store.pending())

    def test_shorts_filter_can_be_switched_off(self):
        yt = build_world()
        with mock.patch.object(yd, "SHORTS_MAX_SECONDS", 0):
            yd.run(yt, self.store, args())
        self.assertIn("a_clip", {v for _p, v in yt.inserted})

    def test_videos_over_fifty_minutes_are_skipped_for_good(self):
        self.assertEqual(yd.MAX_VIDEO_SECONDS, 50 * 60)
        yt = build_world()
        yt.video_data["b_long"] = vd("PT50M1S", "just too long", text="en")            # 3001s: skipped
        yt.video_data["b_ptlong"] = vd("PT50M", "exactly fifty minutes", audio="pt")   # 3000s: kept
        yt.video_data["b_med"] = vd("PT1H5M", "an hour and five", audio="pt")          # 3900s: skipped
        summary = yd.run(yt, self.store, args())
        placed = {v for _p, v in yt.inserted}
        self.assertNotIn("b_long", placed)
        self.assertNotIn("b_med", placed)
        self.assertIn("b_ptlong", placed)
        self.assertTrue(self.store.is_seen("b_long"))
        self.assertNotIn("b_long", self.store.pending())
        self.assertIn("2 longer than 50 min", summary)

    def test_length_limit_applies_to_every_language(self):
        yt = build_world()
        yt.video_data["b_med"] = vd("PT2H", "muito longo", audio="pt")                  # Portuguese, 2h
        yt.video_data["c_chan"] = vd("PT2H", "demasiado largo", audio="es")             # Spanish, 2h
        yd.run(yt, self.store, args())
        placed = {v for _p, v in yt.inserted}
        self.assertFalse(placed & {"b_med", "c_chan"})

    def test_length_limit_can_be_switched_off(self):
        yt = build_world()
        yt.video_data["b_long"] = vd("PT3H", "three hours", text="en")
        with mock.patch.object(yd, "MAX_VIDEO_SECONDS", 0):
            yd.run(yt, self.store, args())
        self.assertIn("b_long", {v for _p, v in yt.inserted})

    def test_only_playlists_that_have_videos_are_created(self):
        yt = build_world()
        del yt.video_data["b_med"], yt.video_data["b_ptlong"]               # no Portuguese videos tonight
        yd.run(yt, self.store, args())
        d = listen_date()
        self.assertEqual({t for _pid, t in yt.created}, {f"TEMP-{d}-under30min-EN", f"TEMP-{d}-over30min-EN"})

    def test_quota_budget_counts_new_playlists(self):
        pt_day = yd.Budget(self.store).pt_day
        self.store.set_usage(pt_day, yd.DAILY_QUOTA - yd.SAFETY_MARGIN - 400)   # only 400 units left today
        yt = build_world()
        summary = yd.run(yt, self.store, args())
        self.assertLessEqual(yd.Budget(self.store).used, yd.DAILY_QUOTA - yd.SAFETY_MARGIN)
        self.assertGreaterEqual(len(yt.inserted), 1)
        self.assertGreaterEqual(len(self.store.pending() .keys() - {"b_live", "c_up"}), 1)  # some carried over
        self.assertIn("cut further by quota", summary)
        for _pid, vid in yt.inserted:
            self.assertNotIn(vid, self.store.pending())

    def test_zero_length_video_is_retried_not_queued(self):
        yt = build_world()
        yt.video_data["a_short"] = vd("PT0S", "processing", audio="en")
        summary = yd.run(yt, self.store, args())
        self.assertNotIn("a_short", [v for _p, v in yt.inserted])
        self.assertIn("a_short", self.store.pending())
        self.assertIn("1 with no duration yet", summary)

    @unittest.skipIf(os.name == "nt", "POSIX file modes do not exist on Windows")
    def test_token_file_is_private_even_if_it_already_existed_with_open_permissions(self):
        path = Path(self.tmp.name) / "token.json"
        path.write_text("old")
        os.chmod(path, 0o644)
        yd.write_private(path, '{"refresh_token": "x"}')
        self.assertEqual(path.read_text(), '{"refresh_token": "x"}')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        fresh = Path(self.tmp.name) / "fresh.json"
        yd.write_private(fresh, "{}")
        self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o600)

    def test_first_run_window_is_30_hours_and_later_runs_start_at_the_last_run(self):
        now = datetime(2026, 12, 12, 11, 0, tzinfo=timezone.utc)
        self.assertEqual(yd.FIRST_RUN_LOOKBACK_HOURS, 30)
        self.assertEqual(yd.compute_cutoff(self.store, now), now - timedelta(hours=30))
        last = now - timedelta(hours=27)       # laptop was off yesterday morning; last good run 27 h ago
        self.store.set_meta("last_run", last.isoformat())
        self.assertEqual(yd.compute_cutoff(self.store, now), last - timedelta(minutes=yd.OVERLAP_MINUTES))
        self.assertEqual(yd.compute_cutoff(self.store, now, 48), now - timedelta(hours=48))   # manual override wins

    # ---- dropped connections (the "WinError 10054" crash)
    def test_reads_are_retried_and_writes_are_not(self):
        Req.retries_seen = []
        yt = build_world()
        yd.run(yt, self.store, args())
        self.assertTrue(yt.created and yt.inserted)
        self.assertIn(yd.NETWORK_RETRIES, Req.retries_seen)
        self.assertGreater(yd.NETWORK_RETRIES, 0)
        # every call that created or inserted something was sent with num_retries=0 (a lost reply must not
        # be re-sent: it could create a duplicate playlist or entry)
        n_reads = len([c for c in yt.calls if c.endswith(".list")])
        self.assertEqual(Req.retries_seen.count(yd.NETWORK_RETRIES), n_reads)
        self.assertEqual(Req.retries_seen.count(0), len(yt.created) + len(yt.inserted))

    def test_one_channel_with_a_dropped_connection_does_not_crash_the_run(self):
        yt = build_world()
        yt.net_fail = {"B"}                                   # B's listing dies even after the retries
        summary = yd.run(yt, self.store, args())
        placed = {v for _p, v in yt.inserted}
        self.assertIn("a_short", placed)                      # channel A was still handled
        self.assertFalse(placed & {"b_med", "b_long", "b_ptlong"})
        self.assertIn("could not be scanned", summary)
        self.assertIsNone(self.store.get_meta("last_run"))    # window not advanced: B is rescanned next run
        # next run, the connection is fine again: B's videos arrive, nothing is queued twice
        yt.net_fail = set()
        yd.run(yt, self.store, args())
        placed_after = [v for _p, v in yt.inserted]
        self.assertTrue({"b_med", "b_long", "b_ptlong"} <= set(placed_after))
        self.assertEqual(len(placed_after), len(set(placed_after)))
        self.assertIsNotNone(self.store.get_meta("last_run"))

    def test_connection_down_stops_the_run_cleanly_and_changes_nothing(self):
        yt = build_world()
        yt.net_fail = {"A", "B", "C"}
        with mock.patch.object(yd, "MAX_CONSECUTIVE_NETWORK_FAILURES", 3):
            with self.assertRaises(ConnectionError) as ctx:
                yd.run(yt, self.store, args())
        self.assertIn("connection looks down", str(ctx.exception))
        self.assertEqual((yt.created, yt.inserted, yt.deleted), ([], [], []))
        self.assertIsNone(self.store.get_meta("last_run"))
        self.assertFalse(self.store.is_seen("a_short"))

    def test_a_successful_channel_resets_the_failure_streak(self):
        yt = build_world()
        yt.net_fail = {"A", "C"}                              # B (between them) works
        with mock.patch.object(yd, "MAX_CONSECUTIVE_NETWORK_FAILURES", 2):
            summary = yd.run(yt, self.store, args())          # must not raise: never 2 failures in a row
        self.assertIn("b_med", {v for _p, v in yt.inserted})
        self.assertIn("could not be scanned", summary)

    def test_subscription_refresh_failure_falls_back_to_the_cached_list(self):
        yt = build_world()
        yd.run(yt, self.store, args())
        self.store.db.execute("UPDATE channels SET refreshed_at=?", ("2000-01-01T00:00:00+00:00",))  # cache is stale
        self.store.db.commit()
        yt.subs_net_fail = True
        summary = yd.run(yt, self.store, args())              # uses the cached channels instead of crashing
        self.assertIn("window", summary)

    # ---- dropped connections while WRITING (the second crash: apply_plan)
    def setUp_fast_retries(self):
        p = mock.patch.object(yd, "WRITE_RETRY_PAUSE", 0)
        p.start()
        self.addCleanup(p.stop)

    def test_add_lost_before_reaching_youtube_is_sent_again_exactly_once(self):
        self.setUp_fast_retries()
        yt = build_world()
        yt.item_drops["a_short"] = ["before"]
        yd.run(yt, self.store, args())
        self.assertEqual([v for _p, v in yt.inserted].count("a_short"), 1)
        self.assertTrue(self.store.is_seen("a_short"))

    def test_add_whose_reply_was_lost_is_not_added_a_second_time(self):
        self.setUp_fast_retries()
        yt = build_world()
        yt.item_drops["a_short"] = ["after"]          # YouTube stored it, the reply never arrived
        summary = yd.run(yt, self.store, args())
        self.assertEqual([v for _p, v in yt.inserted].count("a_short"), 1)   # NOT twice
        self.assertTrue(self.store.is_seen("a_short"))
        self.assertNotIn("kept dropping", summary)

    def test_if_the_check_itself_fails_the_video_is_not_resent_and_waits_for_next_run(self):
        self.setUp_fast_retries()
        yt = build_world()
        yt.item_drops["a_short"] = ["after"]
        yt.verify_fails = True
        summary = yd.run(yt, self.store, args())
        self.assertEqual([v for _p, v in yt.inserted].count("a_short"), 1)   # never a second copy
        self.assertIn("a_short", self.store.pending())
        self.assertIn("kept dropping", summary)

    def test_connection_down_during_adds_stops_gracefully_and_carries_everything_over(self):
        self.setUp_fast_retries()
        yt = build_world()
        every = [v for _c, items in yt.uploads.items() for v, _p in items]
        for vid in every:
            yt.item_drops[vid] = ["before"] * 10          # every add fails, every time
        with mock.patch.object(yd, "MAX_CONSECUTIVE_NETWORK_FAILURES", 2):
            summary = yd.run(yt, self.store, args())      # no crash
        self.assertEqual(yt.inserted, [])
        self.assertTrue(self.store.pending())             # all of them wait for the next run
        self.assertIn("it looks down", summary)
        self.assertIsNotNone(self.store.get_meta("last_run"))   # pending is kept, so the window may advance
        for vid in every:                                 # connection is back: everything lands once
            yt.item_drops.pop(vid)
        yd.run(yt, self.store, args())
        placed = [v for _p, v in yt.inserted]
        self.assertEqual(len(placed), len(set(placed)))
        self.assertIn("a_short", placed)

    def test_playlist_creation_dropped_before_reaching_youtube_is_retried(self):
        self.setUp_fast_retries()
        yt = build_world()
        yt.playlist_drops = ["before"]
        yd.run(yt, self.store, args())
        titles = [t for _p, t in yt.created]
        self.assertEqual(len(titles), len(set(titles)))
        self.assertTrue(yt.inserted)

    def test_playlist_whose_creation_reply_was_lost_is_found_not_created_twice(self):
        self.setUp_fast_retries()
        yt = build_world()
        yt.playlist_drops = ["after"]
        yd.run(yt, self.store, args())
        titles = [t for _p, t in yt.created]
        self.assertEqual(len(titles), len(set(titles)), titles)      # no duplicate playlist titles
        self.assertTrue(yt.inserted)

    def test_playlist_check_failing_means_no_second_playlist_and_videos_wait(self):
        self.setUp_fast_retries()
        yt = build_world()
        yt.playlist_drops = ["after"]
        yt.verify_fails = True
        summary = yd.run(yt, self.store, args())
        titles = [t for _p, t in yt.created]
        self.assertEqual(len(titles), len(set(titles)), titles)
        self.assertIn("could not create", summary)

    def test_deletes_are_retried(self):
        Req.retries_seen = []
        self.store.save_playlist("2000-01-01", "short", "en", "OLD1")
        yt = build_world()
        yd.run(yt, self.store, args(delete_old=True))
        self.assertEqual(yt.deleted, ["OLD1"])
        n_lists = len([c for c in yt.calls if c.endswith(".list")])
        self.assertEqual(Req.retries_seen.count(yd.NETWORK_RETRIES), n_lists + 1)   # the reads and the delete

    # ---- connection recycling
    def test_connections_older_than_the_limit_are_closed_before_the_next_request(self):
        closed = []

        class FakeConn:
            def __init__(self, name): self.name = name
            def close(self): closed.append(self.name)

        http = yd.ShortLivedConnectionsHttp(max_age=10)
        http.connections = {"https:www.googleapis.com": FakeConn("old")}
        clock = [100.0]
        with mock.patch.object(yd.time, "monotonic", lambda: clock[0]), \
             mock.patch.object(yd.httplib2.Http, "request", return_value=("resp", b"")):
            http.request("https://x/1")                 # starts the clock; connection is young
            clock[0] = 105.0
            http.request("https://x/2")
            self.assertEqual(closed, [])                # 5 s old: kept
            clock[0] = 111.0
            http.request("https://x/3")                 # 11 s old: dropped and re-opened
            self.assertEqual(closed, ["old"])
            self.assertEqual(http.connections, {})
            clock[0] = 115.0
            http.request("https://x/4")                 # the age clock restarted at 111
            self.assertEqual(closed, ["old"])

    def test_delete_old_flag_deletes_only_tracked_old_playlists(self):
        self.store.save_playlist("2000-01-01", "short", "en", "OLD1")
        self.store.save_playlist("2000-01-01", "long", "pt", "OLD2")
        yt = build_world()
        summary = yd.run(yt, self.store, args(delete_old=True))
        self.assertEqual(sorted(yt.deleted), ["OLD1", "OLD2"])
        self.assertEqual([r for r in self.store.playlists_before("2000-01-02")], [])
        self.assertIn("2 old playlist(s) removed", summary)

    def test_old_playlists_are_kept_by_default(self):
        self.store.save_playlist("2000-01-01", "short", "en", "OLD1")
        yt = build_world()
        summary = yd.run(yt, self.store, args())
        self.assertEqual(yt.deleted, [])
        self.assertNotIn("playlists.delete", yt.calls)
        self.assertEqual(len(self.store.playlists_before("2999-01-01")), 1 + len(yt.created))  # still tracked
        self.assertIn("cleanup:  off", summary)

    def test_default_run_does_not_spend_quota_on_deleting(self):
        self.store.save_playlist("2000-01-01", "short", "en", "OLD1")
        self.store.save_playlist("2000-01-01", "long", "pt", "OLD2")
        yt = build_world()
        yd.run(yt, self.store, args())
        n_writes = len(yt.created) + len(yt.inserted)
        spent_on_writes = yd.COST_WRITE * n_writes
        reads = yd.Budget(self.store).used - spent_on_writes
        self.assertGreaterEqual(reads, 0)
        self.assertLess(reads, yd.COST_WRITE)      # only a handful of 1-unit reads; not even one 50-unit delete

    def test_old_keep_old_flag_is_still_accepted(self):
        ns = yd.parse_args(["--keep-old"])
        self.assertFalse(ns.delete_old)
        self.assertTrue(yd.parse_args(["--delete-old"]).delete_old)
        self.assertFalse(yd.parse_args([]).delete_old)

    # ---- playlist dating and repeated runs (script may start at any time of day)
    @staticmethod
    def fixed_local_clock(hour, minute=0):
        """datetime stand-in: local 'now' is 12 Dec 2026 at hour:minute; UTC 'now' stays real (the world is built on it)."""
        class FixedLocalNow(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is yd.LOCAL_TZ:
                    return datetime(2026, 12, 12, hour, minute, tzinfo=yd.LOCAL_TZ)
                return datetime.now(tz)
        return FixedLocalNow

    def test_playlists_are_dated_today_by_default_even_after_noon(self):
        yt = build_world()
        with mock.patch.object(yd, "LISTEN_DATE_OFFSET_HOURS", 0), \
             mock.patch.object(yd, "datetime", self.fixed_local_clock(15, 30)):
            yd.run(yt, self.store, args())
        self.assertTrue(yt.created)
        for _pid, title in yt.created:
            self.assertTrue(title.startswith("TEMP-2026-12-12-"), title)

    def test_date_offset_moves_an_evening_run_to_tomorrow(self):
        yt = build_world()
        with mock.patch.object(yd, "LISTEN_DATE_OFFSET_HOURS", 12), \
             mock.patch.object(yd, "datetime", self.fixed_local_clock(23, 0)):
            yd.run(yt, self.store, args())
        for _pid, title in yt.created:
            self.assertTrue(title.startswith("TEMP-2026-12-13-"), title)

    def test_second_run_same_day_reuses_playlists_and_deletes_nothing(self):
        yt = build_world()
        with mock.patch.object(yd, "LISTEN_DATE_OFFSET_HOURS", 0), \
             mock.patch.object(yd, "datetime", self.fixed_local_clock(6, 35)):
            yd.run(yt, self.store, args())
            created_first, inserted_first = list(yt.created), list(yt.inserted)
            # the laptop is restarted at 9am; a new episode has appeared in the meantime
            yt.uploads["A"].insert(0, ("a_new", iso(0.01)))
            yt.video_data["a_new"] = vd("PT10M", "fresh one", audio="en")
            with mock.patch.object(yd, "datetime", self.fixed_local_clock(9, 0)):
                yd.run(yt, self.store, args())
        self.assertEqual(yt.created, created_first)                      # no duplicate playlists
        self.assertEqual(yt.deleted, [])                                 # today's playlists are untouched
        self.assertEqual(yt.inserted[:len(inserted_first)], inserted_first)
        new_items = yt.inserted[len(inserted_first):]
        self.assertEqual([v for _p, v in new_items], ["a_new"])          # only the new video; nothing twice
        en_short = next(pid for pid, t in yt.created if t.endswith("under30min-EN"))
        self.assertEqual(new_items[0][0], en_short)                      # went into the existing playlist

    def test_next_morning_run_keeps_yesterdays_playlists_and_adds_todays(self):
        yt = build_world()
        self.store.save_playlist("2026-12-11", "short", "EN", "YESTERDAY")
        with mock.patch.object(yd, "LISTEN_DATE_OFFSET_HOURS", 0), \
             mock.patch.object(yd, "datetime", self.fixed_local_clock(6, 35)):
            yd.run(yt, self.store, args())
        self.assertEqual(yt.deleted, [])
        self.assertTrue(all(t.startswith("TEMP-2026-12-12-") for _p, t in yt.created))

    def test_next_morning_run_with_delete_old_replaces_yesterdays_playlists(self):
        yt = build_world()
        self.store.save_playlist("2026-12-11", "short", "EN", "YESTERDAY")
        with mock.patch.object(yd, "LISTEN_DATE_OFFSET_HOURS", 0), \
             mock.patch.object(yd, "datetime", self.fixed_local_clock(6, 35)):
            yd.run(yt, self.store, args(delete_old=True))
        self.assertEqual(yt.deleted, ["YESTERDAY"])

    # ---- log file
    def _reset_root_logging(self):
        import logging
        root = logging.getLogger()
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()

    def test_log_file_is_written_even_without_a_console(self):
        import logging
        log_path = Path(self.tmp.name) / "digest.log"
        self.addCleanup(self._reset_root_logging)
        with mock.patch.object(yd, "LOG_FILE", log_path), mock.patch.object(yd.sys, "stderr", None):
            yd.setup_logging()                      # pythonw.exe has no stderr: must not crash
            logging.getLogger("youtube_digest").info("hello from a hidden run")
            for h in logging.getLogger().handlers:
                h.flush()
        self.assertIn("hello from a hidden run", log_path.read_text(encoding="utf-8"))
        self.assertFalse([h for h in logging.getLogger().handlers if type(h) is logging.StreamHandler])

    def test_dry_run_changes_nothing(self):
        yt = build_world()
        dry_store = yd.Store(self.db_path, dry=True)
        yd.run(yt, dry_store, args(dry_run=True))
        self.assertEqual(yt.created, [])
        self.assertEqual(yt.inserted, [])
        fresh = yd.Store(self.db_path)
        self.assertIsNone(fresh.get_meta("last_run"))
        self.assertFalse(fresh.is_seen("a_short"))
        fresh.close()

    def test_quota_exceeded_on_insert_carries_rest_over(self):
        yt = build_world()
        yt.insert_errors["a_short"] = "quotaExceeded"
        summary = yd.run(yt, self.store, args())
        self.assertIn("quota", summary.lower())
        self.assertIn("a_short", self.store.pending())
        self.assertFalse(self.store.is_seen("a_short"))

    def test_deleted_video_is_marked_unavailable(self):
        yt = build_world()
        del yt.video_data["a_short"]
        yd.run(yt, self.store, args())
        self.assertTrue(self.store.is_seen("a_short"))
        self.assertNotIn("a_short", [v for _p, v in yt.inserted])

    def test_window_advances_from_last_run(self):
        yt = build_world()
        yd.run(yt, self.store, args())
        last = yd.parse_ts(self.store.get_meta("last_run"))
        cutoff = yd.compute_cutoff(self.store, datetime.now(timezone.utc))
        self.assertAlmostEqual((last - cutoff).total_seconds(), yd.OVERLAP_MINUTES * 60, delta=2)

    def test_migration_from_the_old_database_layout(self):
        path = Path(self.tmp.name) / "old.db"
        db = sqlite3.connect(str(path))
        db.executescript(
            """
            CREATE TABLE daily_playlists(listen_date TEXT, bucket TEXT, playlist_id TEXT, PRIMARY KEY(listen_date, bucket));
            CREATE TABLE channels(channel_id TEXT PRIMARY KEY, title TEXT, uploads_id TEXT, refreshed_at TEXT);
            INSERT INTO daily_playlists VALUES ('2026-12-12', 'short', 'OLDPL');
            INSERT INTO channels VALUES ('A', 'Chan A', 'UUA', '2026-12-11T00:00:00+00:00');
            """
        )
        db.commit()
        db.close()
        old = yd.Store(path)
        self.assertEqual(old.get_playlist("2026-12-12", "short", "old"), "OLDPL")   # still tracked, so cleanup can remove it
        self.assertEqual(old.channels(), [])                                          # cache dropped, refetched next run
        self.assertEqual(old.playlists_before("2999-01-01"), [("2026-12-12", "short", "old", "OLDPL")])
        old.close()

    # ---- channel exclusions and empty playlists
    def test_norm_name_ignores_case_accents_spaces_and_punctuation(self):
        self.assertEqual(yd.norm_name("Netão Bom Beef"), yd.norm_name("netao  BOM beef"))
        self.assertEqual(yd.norm_name("PowerfulJRE"), yd.norm_name("Powerful JRE"))
        self.assertEqual(yd.norm_name("Os Sócios Podcast"), yd.norm_name("Os Socios Podcast"))
        self.assertNotEqual(yd.norm_name("Top Gear"), yd.norm_name("Top Gear Brasil"))

    def test_apply_exclusions_matches_names_and_ids_and_suggests_for_misses(self):
        fox_id, other_id = "UC" + "a" * 22, "UC" + "b" * 22
        channels = [
            (fox_id, "Fox News", "UU1"),
            (other_id, "Some Channel", "UU2"),
            ("UC" + "c" * 22, "Pânico Jovem Pan", "UU3"),
            ("UC" + "d" * 22, "Keep Me", "UU4"),
        ]
        kept, excluded, unmatched = yd.apply_exclusions(
            channels, ["fox news", other_id, "Panico Jovem Panico", "Nope Nothing"]
        )
        self.assertEqual([c[1] for c in kept], ["Pânico Jovem Pan", "Keep Me"])
        self.assertEqual(excluded, {fox_id, other_id})
        self.assertIn("Pânico Jovem Pan", unmatched["Panico Jovem Panico"])   # near miss is suggested
        self.assertEqual(unmatched["Nope Nothing"], [])

    def test_no_partial_name_matches(self):
        channels = [("UC" + "a" * 22, "Top Gear Brasil", "UU1")]
        kept, excluded, unmatched = yd.apply_exclusions(channels, ["Top Gear"])
        self.assertEqual(len(kept), 1)
        self.assertEqual(excluded, set())
        self.assertIn("Top Gear Brasil", unmatched["Top Gear"])

    def test_load_exclusions_file(self):
        p = Path(self.tmp.name) / "ex.txt"
        p.write_text("﻿# comment\n\nFox News\n  Netão Bom Beef  \n#another\n", encoding="utf-8")
        self.assertEqual(yd.load_exclusions(p), ["Fox News", "Netão Bom Beef"])
        self.assertEqual(yd.load_exclusions(Path(self.tmp.name) / "missing.txt"), [])

    def test_shipped_example_exclusion_file_is_valid_and_holds_only_placeholders(self):
        # excluded_channels.txt is your private list and is not in git; the example file is what ships
        names = yd.load_exclusions(Path(__file__).resolve().parent / "excluded_channels.example.txt")
        self.assertEqual(names, ["Example Channel One", "Example Channel Two"])
        kept, excluded, unmatched = yd.apply_exclusions([("UC" + "a" * 22, "Some Real Channel", "UU1")], names)
        self.assertEqual(len(kept), 1)                        # placeholders exclude nothing real
        self.assertEqual(excluded, set())

    def test_excluded_channel_is_not_scanned_and_its_leftovers_are_dropped(self):
        yt = build_world()
        yd.run(yt, self.store, args(max_adds=1))          # leaves most videos pending, B's included
        yt.calls.clear()
        summary = yd.run(yt, self.store, args(), exclusions=["chan b"])
        self.assertEqual(yt.calls.count("playlistItems.list"), 2)           # only channels A and C scanned
        self.assertEqual({v for _p, v in yt.inserted}, {"a_short", "c_chan"})
        for vid in ("b_med", "b_long", "b_unk", "b_live", "b_ptlong"):
            self.assertTrue(self.store.is_seen(vid), vid)
            self.assertNotIn(vid, self.store.pending())
        self.assertIn("excluded: 1 channel(s) not scanned; 5 earlier-queued video(s) from them dropped", summary)

    def test_unmatched_exclusion_is_reported(self):
        yt = build_world()
        summary = yd.run(yt, self.store, args(), exclusions=["Chan A", "Chan Z"])
        self.assertIn('no match: "Chan Z"', summary)
        self.assertIn("similar subscriptions", summary)
        self.assertNotIn('no match: "Chan A"', summary)
        self.assertIn("excluded: 1 channel(s)", summary)

    def test_no_playlist_is_created_when_there_is_nothing_to_add(self):
        yt = build_world()
        yt.uploads = {"A": [], "B": [], "C": []}
        summary = yd.run(yt, self.store, args())
        self.assertEqual(yt.created, [])
        self.assertNotIn("playlists.insert", yt.calls)
        self.assertNotIn("playlist: TEMP", summary)

    def test_no_playlist_when_every_channel_is_excluded(self):
        yt = build_world()
        summary = yd.run(yt, self.store, args(), exclusions=["Chan A", "Chan B", "Chan C"])
        self.assertEqual(yt.created, [])
        self.assertEqual(yt.inserted, [])
        self.assertIn("excluded: 3 channel(s)", summary)

    def test_playlist_that_ends_up_empty_is_deleted_again(self):
        yt = FakeYT()
        yt.subs = [("A", "Chan A")]
        yt.uploads = {"A": [("a_gone", iso(2))]}
        yt.video_data = {"a_gone": vd("PT5M", "removed before we got to it", audio="en")}
        yt.insert_errors["a_gone"] = "videoNotFound"
        summary = yd.run(yt, self.store, args())
        self.assertEqual(len(yt.created), 1)
        self.assertEqual(yt.deleted, [yt.created[0][0]])
        self.assertIsNone(self.store.get_playlist(listen_date(), "short", "EN"))
        self.assertNotIn("playlist: TEMP", summary)


if __name__ == "__main__":
    unittest.main()
