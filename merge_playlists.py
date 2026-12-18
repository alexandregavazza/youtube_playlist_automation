#!/usr/bin/env python3
"""
merge_playlists.py - ONE-TIME script: copy the videos of
    TEMP-2026-12-16-Videography  and  TEMP-2026-12-17-Videography
into
    TEMP-2026-12-Videography
the monthly playlist that topic_digest.py now uses, and record it as December's Videography playlist so the
next  topic_digest.py Videography  run adds to it instead of creating a second playlist with the same name.

Run it from the script folder (it needs youtube_digest.py and topic_digest.py next to it):

  venv\\Scripts\\python merge_playlists.py --dry-run          # shows what it would do, changes nothing
  venv\\Scripts\\python merge_playlists.py                    # the real merge

- The videos keep their order: everything from the 16th first, then the 17th. A video in both is copied once.
- The two old playlists are NOT deleted: check the new one, then delete them by hand on YouTube.
  (Or run it again with --delete-sources: it deletes them only after confirming every copyable video
  is in the new playlist.)
- Each copied video costs 50 quota units, shared with the other scripts. If the day's quota runs out, the summary
  says how many are left: run it again after 3am Toronto time and it continues (videos already copied are skipped).
- Entries YouTube shows as "Deleted video" or "Private video" cannot be added and are skipped.
After the merge you can delete this file; it is not needed again.
"""

import argparse
import logging
import sys
from collections import Counter

from googleapiclient.errors import HttpError

import topic_digest as td
import youtube_digest as yd

TOPIC = "Videography"
MONTH = "2026-12"
TARGET = td.playlist_title(MONTH, TOPIC)                                  # TEMP-2026-12-Videography
SOURCES = ["TEMP-2026-12-16-Videography", "TEMP-2026-12-17-Videography"]  # copied in this order
UNAVAILABLE_TITLES = {"Deleted video", "Private video"}

log = logging.getLogger("merge_playlists")


def my_playlists(yt, budget):
    """[(playlist_id, title)] of every playlist on your channel."""
    out, token = [], None
    while True:
        resp = yd.read(yt.playlists().list(part="snippet", mine=True, maxResults=50, pageToken=token))
        budget.spend(yd.COST_READ)
        out += [(it["id"], it["snippet"]["title"]) for it in resp.get("items", [])]
        token = resp.get("nextPageToken")
        if not token:
            return out


def playlist_videos(yt, budget, playlist_id):
    """[(video_id, title)] in playlist order."""
    out, token = [], None
    while True:
        resp = yd.read(yt.playlistItems().list(part="snippet,contentDetails", playlistId=playlist_id,
                                               maxResults=50, pageToken=token))
        budget.spend(yd.COST_READ)
        for it in resp.get("items", []):
            snippet = it.get("snippet", {})
            vid = it.get("contentDetails", {}).get("videoId") or snippet.get("resourceId", {}).get("videoId")
            if vid:
                out.append((vid, snippet.get("title", "")))
        token = resp.get("nextPageToken")
        if not token:
            return out


def only_one(found, title):
    ids = [pid for pid, t in found if t == title]
    if len(ids) > 1:
        raise RuntimeError(f"{len(ids)} playlists are called '{title}'; delete the extra ones by hand and run again")
    return ids[0] if ids else None


def merge(yt, store, args):
    dry = args.dry_run
    budget = yd.Budget(store)
    state = td.TopicState(store.db, TOPIC)
    found = my_playlists(yt, budget)

    sources, missing = [], []
    for title in SOURCES:
        pid = only_one(found, title)
        (sources.append((title, pid)) if pid else missing.append(title))
    if not sources:
        raise RuntimeError(f"none of {', '.join(SOURCES)} exists on your channel; nothing to merge")

    target = only_one(found, TARGET)
    created = False
    if target is None:
        if dry:
            log.info("[dry-run] would create playlist '%s'", TARGET)
        elif not budget.can_spend(2 * yd.COST_WRITE):
            raise RuntimeError("not enough quota left today to create the playlist; run it again after 3am Toronto time")
        else:
            target = yd.create_playlist(yt, budget, TARGET, description="Created by topic_digest.py")
            budget.spend(yd.COST_WRITE)
            created = True
            log.info("Created %s", TARGET)
    if target and not dry:
        state.save_playlist(MONTH, target)          # topic_digest.py Videography now adds to this one in December

    in_target = set() if (target is None or created) else {v for v, _t in playlist_videos(yt, budget, target)}
    counts, plan, planned, unavailable, already = Counter(), [], set(), [], set()
    for title, pid in sources:
        items = playlist_videos(yt, budget, pid)
        counts[title] = len(items)
        for vid, vtitle in items:
            if vid in in_target:
                already.add(vid)
            elif vid in planned:
                counts["both"] += 1
            elif vtitle in UNAVAILABLE_TITLES:
                unavailable.append(vid)
            else:
                plan.append((vid, vtitle))
                planned.add(vid)

    copied, failed, streak, left = 0, [], 0, 0
    for idx, (vid, vtitle) in enumerate(plan):
        if dry:
            log.info("[dry-run] would copy %s  %s", vid, vtitle)
            copied += 1
            continue
        if not budget.can_spend(yd.COST_WRITE):
            left = len(plan) - idx
            break
        try:
            yd.insert_item(yt, budget, target, vid)
            budget.spend(yd.COST_WRITE)
            copied += 1
            streak = 0
        except yd.NETWORK_ERRORS as exc:
            budget.spend(yd.COST_WRITE)
            failed.append(f"{vid} (network: {type(exc).__name__})")
            streak += 1
            if streak >= yd.MAX_CONSECUTIVE_NETWORK_FAILURES:
                left = len(plan) - idx - 1
                failed.append("stopped: the connection looks down")
                break
        except HttpError as exc:
            budget.spend(yd.COST_WRITE)
            reason = yd.error_reason(exc)
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                left = len(plan) - idx
                break
            if reason == "videoNotFound":
                unavailable.append(vid)
            else:
                failed.append(f"{vid} ({reason})")
            streak = 0

    deleted = []
    if args.delete_sources:
        if left or failed:
            log.warning("--delete-sources ignored: not every video was copied yet")
        elif dry:
            deleted = [f"{t} (dry run: would delete)" for t, _p in sources]
        else:
            now_in = {v for v, _t in playlist_videos(yt, budget, target)}
            not_copied = planned - now_in
            if not_copied:
                log.warning("--delete-sources ignored: %d video(s) are not in %s yet", len(not_copied), TARGET)
            else:
                for title, pid in sources:
                    if not budget.can_spend(yd.COST_WRITE):
                        break
                    try:
                        yt.playlists().delete(id=pid).execute(num_retries=yd.NETWORK_RETRIES)
                        budget.spend(yd.COST_WRITE)
                        state.db.execute("DELETE FROM topic_playlists WHERE playlist_id=?", (pid,))
                        state.db.commit()
                        deleted.append(title)
                    except (HttpError,) + yd.NETWORK_ERRORS as exc:
                        log.warning("Could not delete %s: %s", title, type(exc).__name__)

    lines = [
        f"{'[DRY RUN] ' if dry else ''}Merge into {TARGET}{' (new playlist)' if created or target is None else ''}",
        "  sources:     " + ", ".join(f"{t} ({counts[t]} entries)" for t, _p in sources),
        f"  {'would copy:' if dry else 'copied:':<13}{copied}",
        f"  already in:  {len(already)} (copied by an earlier run, or added by topic_digest.py)",
        f"  skipped:     {len(unavailable)} deleted or private video(s)",
    ]
    if counts["both"]:
        lines.append(f"  duplicates:  {counts['both']} video(s) were in both old playlists; copied once")
    if missing:
        lines.append(f"  not found:   {', '.join(missing)}")
    if left:
        lines.append(f"  remaining:   {left} video(s): the quota ran out. Run it again after 3am Toronto time; "
                     f"what is already copied is skipped")
    if failed:
        lines.append(f"  failed:      {len(failed)}: {'; '.join(failed[:10])}. Run it again to retry them")
    if deleted:
        lines.append(f"  deleted:     {', '.join(deleted)}")
    elif not left and not failed:
        lines.append("  old playlists kept: check the new one, then delete them by hand")
    lines.append(f"  quota:       used today ~{budget.used}/{yd.DAILY_QUOTA}")
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description=f"One-time merge of {' + '.join(SOURCES)} into {TARGET}.")
    p.add_argument("--dry-run", action="store_true", help="show what would happen, change nothing")
    p.add_argument("--delete-sources", action="store_true",
                   help="after a complete merge, delete the two old playlists (default: keep them)")
    args = p.parse_args(argv)
    yd.LOG_FILE = yd.BASE_DIR / "merge_playlists.log"
    yd.setup_logging()
    store = None
    try:
        yt = yd.build_client(yd.get_credentials(interactive=False))
        store = yd.Store(yd.DB_FILE, dry=args.dry_run)
        summary = merge(yt, store, args)
    except Exception:
        log.exception("Merge failed")
        return 1
    finally:
        if store is not None:
            store.close()
    log.info(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
