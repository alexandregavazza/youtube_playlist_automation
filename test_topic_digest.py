"""Offline tests for topic_digest.py. Run with:  python -m unittest test_topic_digest"""

import argparse
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import topic_digest as td
import youtube_digest as yd
from test_digest import FakeYT, iso, vd

TOPIC_FILE = """\
# Channels the digest never scans. One per line; lines starting with # are comments.
# This explanation block has no channels, so it is not a topic.

# Documentaries
# (a second comment line right under a heading is just a comment)
Doc One
Doc Two
Missing Channel
# Music
Music One
"""


def days(n):
    return iso(24 * n)


def build_world():
    yt = FakeYT()
    yt.subs = [("A", "Doc One"), ("B", "Doc Two"), ("C", "Music One"), ("D", "Other Chan")]
    yt.uploads = {
        "A": [("a_new", iso(2)), ("a_short", days(1)), ("a_60d", days(60)), ("a_100d", days(100))],
        "B": [("b_live", iso(1)), ("b_20d", days(20))],
        "C": [("c_music", days(1))],
        "D": [("d_other", days(1))],
    }
    yt.video_data = {
        "a_new": vd("PT40M", "new doc"),
        "a_short": vd("PT2M", "a Short"),
        "a_60d": vd("PT2H10M", "very long doc"),
        "a_100d": vd("PT30M", "too old for the first run"),
        "b_live": vd("PT0S", "live now", live="live"),
        "b_20d": vd("PT25M", "twenty days old"),
        "c_music": vd("PT1H30M", "a set"),
        "d_other": vd("PT20M", "not in any topic"),
    }
    return yt


def args(**kw):
    base = dict(dry_run=False, max_adds=180, lookback_days=None, max_minutes=0, explain=False)
    base.update(kw)
    return argparse.Namespace(**base)


def this_month():
    return datetime.now(yd.LOCAL_TZ).strftime("%Y-%m")


def local_clock(*ymd_hm):
    """datetime stand-in whose local (Toronto) 'now' is fixed; UTC 'now' stays real."""
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(*ymd_hm, tzinfo=yd.LOCAL_TZ) if tz is yd.LOCAL_TZ else datetime.now(tz)
    return Fixed


class TopicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = yd.Store(self.dir / "digest.db")
        self.file = self.dir / "excluded_channels.txt"
        self.file.write_text(TOPIC_FILE, encoding="utf-8")
        self.topics = td.load_topics(self.file)
        p = mock.patch.object(yd, "WRITE_RETRY_PAUSE", 0)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def run_topic(self, yt, name="Documentaries", **kw):
        return td.run(yt, self.store, args(**kw), name, self.topics[name])

    def placed(self, yt):
        return [v for _p, v in yt.inserted]

    # ---- reading topics from the exclusion file
    def test_topics_are_the_sections_of_the_file(self):
        self.assertEqual(self.topics, {"Documentaries": ["Doc One", "Doc Two", "Missing Channel"],
                                       "Music": ["Music One"]})

    def test_heading_with_or_without_blank_line_and_repeated_heading(self):
        f = self.dir / "t.txt"
        f.write_text("# Cars\nTop Gear\n# Music\nCercle\n\n# Cars\nDonut\nName Before Nothing\n", encoding="utf-8")
        self.assertEqual(td.load_topics(f), {"Cars": ["Top Gear", "Donut", "Name Before Nothing"], "Music": ["Cercle"]})

    def test_names_above_every_heading_belong_to_no_topic(self):
        f = self.dir / "t.txt"
        f.write_text("Loose Name\n\n# Music\nCercle\n", encoding="utf-8")
        self.assertEqual(td.load_topics(f), {"Music": ["Cercle"]})

    def test_users_real_file_layout_is_read_as_six_topics(self):
        real = Path(__file__).resolve().parent / "excluded_channels.txt"
        if not real.exists():
            self.skipTest("no private excluded_channels.txt next to the tests")
        topics = td.load_topics(real)
        self.assertEqual(sum(len(v) for v in topics.values()), len(yd.load_exclusions(real)))  # no name lost

    def test_topic_lookup_ignores_case_accents_and_spaces(self):
        self.assertEqual(td.find_topic(self.topics, "documentaries"), "Documentaries")
        self.assertEqual(td.find_topic(self.topics, " MÚSIC "), "Music")
        self.assertIsNone(td.find_topic(self.topics, "Docs"))

    def test_playlist_name(self):
        self.assertEqual(td.playlist_title("2026-12", "Documentaries"), "TEMP-2026-12-Documentaries")
        self.assertEqual(td.playlist_month(datetime(2026, 12, 31, 23, 59, tzinfo=yd.LOCAL_TZ)), "2026-12")
        self.assertEqual(td.playlist_month(datetime(2027, 1, 1, 0, 1, tzinfo=yd.LOCAL_TZ)), "2027-01")

    # ---- first run
    def test_first_run_looks_back_90_days_into_one_playlist_without_language_or_length_split(self):
        yt = build_world()
        summary = self.run_topic(yt)
        self.assertEqual(yt.created, [("PL1", f"TEMP-{this_month()}-Documentaries")])
        self.assertEqual(self.placed(yt), ["a_new", "b_20d", "a_60d"])        # newest first, one playlist
        self.assertTrue(all(p == "PL1" for p, _v in yt.inserted))
        self.assertNotIn("a_100d", self.placed(yt))                           # older than 90 days
        self.assertNotIn("a_short", self.placed(yt))                          # Shorts are skipped
        self.assertNotIn("c_music", self.placed(yt))                          # other topic
        self.assertNotIn("d_other", self.placed(yt))                          # not in any topic
        self.assertEqual(yt.calls.count("playlistItems.list"), 2)             # only the topic's channels scanned
        self.assertIn("b_live", td.TopicState(self.store.db, "Documentaries").pending())
        self.assertIn("first run of this topic: last 90 days", summary)
        self.assertIn("no match: 'Missing Channel'", summary)
        self.assertIn("added:    3 video(s)", summary)

    def test_max_minutes_option_skips_long_videos(self):
        yt = build_world()
        summary = self.run_topic(yt, max_minutes=50)
        self.assertNotIn("a_60d", self.placed(yt))
        self.assertIn("1 longer than 50 min", summary)

    # ---- later runs
    def test_second_run_starts_at_the_last_run_and_adds_only_new_videos_to_the_same_playlist(self):
        yt = build_world()
        self.run_topic(yt)
        yt.uploads["A"].insert(0, ("a_newer", iso(0.1)))
        yt.video_data["a_newer"] = vd("PT10M", "newer")
        yt.video_data["b_live"] = vd("PT1H", "live is over")                  # the live stream ended
        summary = self.run_topic(yt)
        self.assertEqual(len(yt.created), 1)                                  # same month: same playlist
        placed = self.placed(yt)
        self.assertEqual(len(placed), len(set(placed)))                       # nothing twice
        self.assertEqual(placed[3:], ["a_newer", "b_live"])
        self.assertIn("since the previous run of this topic", summary)

    def test_runs_on_other_days_of_the_same_month_share_the_months_playlist(self):
        yt = build_world()
        with mock.patch.object(td, "datetime", local_clock(2026, 12, 1, 8, 0)):
            self.run_topic(yt)
        yt.uploads["B"].insert(0, ("b_later", iso(0.1)))
        yt.video_data["b_later"] = vd("PT15M", "later that month")
        with mock.patch.object(td, "datetime", local_clock(2026, 12, 31, 23, 50)):
            self.run_topic(yt)
        self.assertEqual(yt.created, [("PL1", "TEMP-2026-12-Documentaries")])
        self.assertEqual(yt.inserted[-1], ("PL1", "b_later"))

    def test_first_run_of_a_new_month_starts_that_months_playlist_and_deletes_nothing(self):
        yt = build_world()
        with mock.patch.object(td, "datetime", local_clock(2026, 12, 31, 23, 50)):
            self.run_topic(yt)
        yt.uploads["B"].insert(0, ("b_january", iso(0.1)))
        yt.video_data["b_january"] = vd("PT15M", "new month")
        with mock.patch.object(td, "datetime", local_clock(2027, 1, 1, 0, 10)):
            self.run_topic(yt)
        self.assertEqual([t for _p, t in yt.created],
                         ["TEMP-2026-12-Documentaries", "TEMP-2027-01-Documentaries"])
        self.assertEqual(yt.deleted, [])
        self.assertEqual(yt.inserted[-1], ("PL2", "b_january"))

    def test_playlist_tracked_by_an_older_daily_version_is_left_alone(self):
        yt = build_world()
        state = td.TopicState(self.store.db, "Documentaries")
        state.save_playlist(datetime.now(yd.LOCAL_TZ).date().isoformat(), "OLD-DAILY")   # e.g. TEMP-2026-12-16-...
        self.run_topic(yt)
        self.assertEqual(yt.created, [("PL1", f"TEMP-{this_month()}-Documentaries")])
        self.assertTrue(all(p == "PL1" for p, _v in yt.inserted))
        self.assertEqual(yt.deleted, [])

    def test_topics_have_separate_windows_state_and_playlists(self):
        yt = build_world()
        self.run_topic(yt)
        summary = self.run_topic(yt, "Music")
        self.assertIn("first run of this topic", summary)
        self.assertEqual(yt.created[-1][1], f"TEMP-{this_month()}-Music")
        self.assertEqual(self.placed(yt)[-1], "c_music")                      # 1h30 set kept: no length limit

    def test_lookback_days_overrides_the_window_without_duplicates(self):
        yt = build_world()
        self.run_topic(yt)
        summary = self.run_topic(yt, lookback_days=120)
        self.assertIn("a_100d", self.placed(yt))
        self.assertEqual(len(self.placed(yt)), len(set(self.placed(yt))))
        self.assertIn("last 120 days (--lookback-days)", summary)

    def test_nothing_new_means_no_playlist(self):
        yt = build_world()
        yt.uploads = {"A": [], "B": []}
        summary = self.run_topic(yt)
        self.assertEqual(yt.created, [])
        self.assertIn("nothing new", summary)

    # ---- quota
    def test_what_does_not_fit_the_quota_waits_and_the_next_run_adds_it(self):
        yt = build_world()
        budget = yd.Budget(self.store)
        # leave room for the reads, the playlist and exactly one video
        self.store.set_usage(budget.pt_day, yd.DAILY_QUOTA - yd.SAFETY_MARGIN - 2 * yd.COST_WRITE - 20)
        summary = self.run_topic(yt)
        self.assertEqual(self.placed(yt), ["a_new"])
        self.assertIn("did not fit: quota", summary)
        self.store.set_usage(budget.pt_day, 0)                                # the next quota day
        self.run_topic(yt)
        self.assertEqual(self.placed(yt), ["a_new", "b_20d", "a_60d"])

    def test_quota_is_shared_with_the_daily_digest(self):
        yt = build_world()
        before = yd.Budget(self.store).used
        self.run_topic(yt)
        used = yd.Budget(self.store).used - before                            # what the daily digest will see
        self.assertGreaterEqual(used, yd.COST_WRITE * 4)                      # 1 playlist + 3 videos (+ reads)

    def test_max_adds_limits_a_run(self):
        yt = build_world()
        summary = self.run_topic(yt, max_adds=1)
        self.assertEqual(self.placed(yt), ["a_new"])
        self.assertIn("did not fit: --max-adds", summary)

    # ---- safety
    def test_dry_run_changes_nothing(self):
        yt = build_world()
        dry_store = yd.Store(self.dir / "digest.db", dry=True)
        try:
            summary = td.run(yt, dry_store, args(dry_run=True), "Documentaries", self.topics["Documentaries"])
        finally:
            dry_store.close()
        self.assertEqual((yt.created, yt.inserted), ([], []))
        self.assertIn("[DRY RUN]", summary)
        self.assertIn("would add", summary)
        self.assertIsNone(td.TopicState(self.store.db, "Documentaries").get_meta("last_run"))

    def test_topic_whose_channels_match_no_subscription_stops_with_a_clear_error(self):
        yt = build_world()
        with self.assertRaises(RuntimeError) as ctx:
            td.run(yt, self.store, args(), "Ghosts", ["Nobody Here"])
        self.assertIn("none of the 1 channel(s)", str(ctx.exception))

    def test_channel_removed_from_topic_drops_its_waiting_videos(self):
        yt = build_world()
        self.run_topic(yt, max_adds=1)                                         # b_20d and a_60d wait
        td.run(yt, self.store, args(), "Documentaries", ["Doc One"])           # Doc Two removed from the topic
        self.assertNotIn("b_20d", self.placed(yt))
        state = td.TopicState(self.store.db, "Documentaries")
        self.assertTrue(state.is_seen("b_20d"))
        self.assertNotIn("b_20d", state.pending())

    def test_dropped_connection_while_adding_does_not_add_twice(self):
        yt = build_world()
        yt.item_drops["a_new"] = ["after"]                                     # stored, but the reply was lost
        self.run_topic(yt)
        self.assertEqual(self.placed(yt).count("a_new"), 1)

    def test_list_works_without_logging_in(self):
        out = io.StringIO()
        with mock.patch.object(yd, "EXCLUDE_FILE", self.file), redirect_stdout(out), \
             mock.patch.object(yd, "get_credentials", side_effect=AssertionError("must not log in")):
            self.assertEqual(td.main(["--list"]), 0)
            self.assertEqual(td.main(["Musc"]), 2)                             # typo: suggestion, no login
        self.assertIn("Documentaries", out.getvalue())
        self.assertIn("Did you mean: Music?", out.getvalue())


if __name__ == "__main__":
    unittest.main()
