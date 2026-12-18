# YouTube daily digest

Runs once a day (on Windows: 5 minutes after you log in; on a server: from cron), finds the videos your
subscribed channels published since the last run, and puts each one into a private playlist named by day,
length and language. There are at most four playlists a day:

```
TEMP-2026-12-12-under30min-PT
TEMP-2026-12-12-over30min-PT
TEMP-2026-12-12-under30min-EN
TEMP-2026-12-12-over30min-EN
```

| Part of the name | Meaning |
|---|---|
| `under30min` | longer than 3:00 and shorter than 30:00 (see "Shorts" below) |
| `over30min` | 30:00 up to and including 50:00 (longer videos are skipped) |
| `PT` | Portuguese (any variant, `pt-BR`, `pt-PT`, ...) |
| `EN` | every other language: English, Spanish, ... and videos whose language could not be determined |

The date is today's date in Toronto time. Running the script again later the same day is harmless: it reuses
the day's playlists and adds only videos it has not queued yet. (If you would rather run it at night to prepare
tomorrow's listening, set `DIGEST_DATE_OFFSET_HOURS=12` and a run after noon is dated tomorrow.)
A playlist is only created when there is at least one video to put in it, and if one ends up empty anyway
(for example every add failed) it is deleted again right away; that is the only thing the script deletes by default.

**Playlists from earlier days are never deleted unless you ask.** You remove them by hand on YouTube when
you have finished listening. If you later want the script to do it, run it with `--delete-old`: it then deletes the
playlists it created on earlier days (only those; it never touches any other playlist of yours). Each deletion
costs 50 quota units. (`--keep-old` from earlier versions still works and does nothing, because keeping is now
the default.)

Every run also appends its summary (or the error) to `digest.log` next to the script, so you can check
what happened even though the scheduled run has no window.

## Shorts

Videos of 3:00 or less are skipped for good, because that is the longest a YouTube Short can be
([YouTube Help](https://support.google.com/youtube/answer/15424877)). The YouTube API has no "is this a Short"
flag, so length is the only official test: anything longer than 3:00 can never be a Short, and everything
from 3:01 up is kept. The trade-off is that an ordinary horizontal video under 3:00 (a trailer or a short
clip) is skipped too, since a Short must also be vertical or square and the API does not show the shape.

Set `DIGEST_SHORTS_MAX_SECONDS` to change the limit, or to `0` to turn the filter off. The run summary shows
how many Shorts-length videos were skipped. Shorts that earlier runs already added to a playlist are not removed.

## Very long videos

Videos longer than 50:00 are skipped for good, in every language. A video of exactly 50:00 is kept.
Set `DIGEST_MAX_VIDEO_SECONDS` to change the limit (in seconds, for example 5400 for 1:30:00), or to `0` to turn
the filter off. The run summary shows how many were skipped (`N longer than 50 min`).

## Excluding channels

`excluded_channels.txt` (next to the script) lists channels that are never scanned. It is your own list and is
not stored in git: copy `excluded_channels.example.txt` to `excluded_channels.txt` and edit it. One name per line,
`#` for comments. Names are matched against your subscription titles ignoring case, accents, spaces and punctuation,
so `Netao Bom Beef` matches `Netão Bom Beef` and `Powerful JRE` matches `PowerfulJRE`. The whole name has to
match, so excluding `Top Gear` does not drop `Top Gear Brasil`. You can also paste a channel ID (starts with `UC`).

Excluded channels are skipped entirely, which also saves quota. Videos from them that an earlier night had
deferred are dropped instead of being queued later. If a name matches none of your subscriptions (a typo, or
the title differs from what you typed), the run summary says so and suggests similar subscription names, so
check the `no match:` lines after the first run. Videos already added to playlists by earlier runs are not removed.

## Topic playlists on demand (`topic_digest.py`)

The channels in `excluded_channels.txt` are grouped into topics, and `topic_digest.py` collects the uploads of one
topic into one playlist when you ask for it. It is not scheduled: you run it by hand. A topic is the first `#` line of
a comment block, and every channel below it belongs to that topic until the next one:

```
# Documentaries
Veritasium
Fall of Civilizations

# Music
Cercle
```

From the script folder in PowerShell (it needs `youtube_digest.py` next to it, because it reuses its login, quota
bookkeeping and network retries):

```powershell
venv\Scripts\python topic_digest.py --list                    # topics and how many channels each has
venv\Scripts\python topic_digest.py Documentaries --dry-run   # what it would add, changing nothing
venv\Scripts\python topic_digest.py Documentaries             # the real run
venv\Scripts\python topic_digest.py "Topic With Spaces"       # quotes when the name has spaces
```

The topic name ignores upper and lower case, accents and spaces, and a typo gets a "Did you mean" suggestion.

- **Window:** the first run of a topic looks back 90 days (`TOPIC_FIRST_RUN_DAYS`). Every later run of that topic
  starts where its previous successful run ended (minus 30 minutes), however long ago that was. Each topic keeps its own
  window. `--lookback-days N` overrides it for one run; videos already added are never added again.
- **Playlist:** one private playlist per topic and month, named `TEMP-YYYY-MM-<Topic>` after the month of the run
  (Toronto time), for example `TEMP-2026-12-Documentaries`. No split by language or length; each run adds its videos
  newest first, after what earlier runs that month added. Every run in the same month adds to the same playlist; the
  first run of a new month starts that month's playlist. Nothing is ever deleted. If there is
  nothing new, no playlist is created.
- **What is skipped:** Shorts (3:00 or less), as in the daily digest. There is no upper length limit, because documentaries
  and music sets often run over an hour; use `--max-minutes 50` to skip long videos. Live streams and upcoming premieres
  wait for a later run of the topic.
- **Quota:** it shares the 10,000 daily units with the daily digest (same Google project, same count in `digest.db`), and
  every video added costs 50. A 90-day first run of a big topic usually does not fit in one day: the summary says how many
  are `waiting`, and the next run of that topic adds them, whenever you run it (it keeps them for 180 days). Running it
  late in the day leaves the morning's digest untouched, because the quota resets at 3am Toronto time. If you run it in the
  morning and then restart the laptop, that second daily run may find no quota left and wait until the next day.
- `--max-adds N` limits one run. `--explain` logs one line per video. The log goes to `topic_digest.log`.
- Removing a channel from a topic also drops its videos that were still waiting.

## How the language is chosen

For each video, the first of these that gives an answer wins:

1. **audio**: the video's own "default audio language" tag (set by the uploader)
2. **video-text**: the video's "default language" tag (language of its title and description)
3. **channel**: the channel's default language tag
4. **detected**: a guess from the title and the start of the description (needs `langdetect`; ignored when it is less than 80% sure)
5. otherwise the language is unknown

Portuguese goes to `PT`. Everything else, including unknown, goes to `EN`. So a Portuguese video that has no
language tag and whose title the detector cannot read ends up in `EN`.

Codes are cut to the base language, so `pt-BR` becomes `pt`. Uploaders fill the tags in themselves, so
coverage varies by channel, and the detection step looks at the *text*, not the audio, so an English
title on a Portuguese show can fool it. Every run prints how many videos each method decided and what the
`EN` group is made of (for example `en 90, es 12, unknown 5`), so you can see how much to trust the labels.

## How "not watched yet" works

The YouTube API cannot read your watch history, so the script keeps its own list in `digest.db`
(SQLite): every video it queues is remembered and never queued twice, and each run only looks at
uploads newer than the previous successful run (minus a 30-minute overlap, and never further back than
72 hours). So starting the laptop later than usual, or skipping a day, loses nothing: the next run simply
covers the longer gap. Only a run with no saved last-run time (the very first one, or after clearing the state)
uses a fixed window, 30 hours by default (`DIGEST_FIRST_RUN_HOURS`). Live streams, upcoming premieres and videos
that have no duration yet are retried on later days for up to 7 days.

## One-time setup

1. In the [Google Cloud console](https://console.cloud.google.com/) create a project and enable
   **YouTube Data API v3**.
2. **Google Auth Platform**: audience External, add your own account as a test user. Before you turn on the
   daily schedule, publish the app (Audience, then Publish app). While it says "Testing", Google expires
   the refresh token after 7 days and the scheduled run will start failing. If you already authorized while
   in Testing, delete `token.json` and re-run `--auth` after publishing.
3. **Clients** -> Create client -> **Desktop app**. Download the JSON when it is shown (Google shows the secret
   only once) and save it as `client_secret.json` next to the script.
4. Install and authorize on a machine that has a browser (on Windows also install `tzdata`):

   ```bash
   python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
   ./venv/bin/python youtube_digest.py --auth
   ```

   Sign in, accept the "unverified app" warning (it is your own app), and approve. That writes `token.json`.
5. If the job will run on a server, copy `youtube_digest.py`, `requirements.txt`, `client_secret.json`
   and `token.json` (plus `excluded_channels.txt`) to a folder there and create the venv there too.
6. Preview without changing anything (costs roughly 150-250 quota units of reads):

   ```bash
   ./venv/bin/python youtube_digest.py --dry-run --lookback-hours 30
   ```

## Schedule it on Windows (5 minutes after you log in)

Windows has no cron; its scheduler is Task Scheduler. `schedule_windows.ps1` sets it up. From the script folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\schedule_windows.ps1
Start-ScheduledTask -TaskName "YouTube Digest"      # try it now instead of waiting for tomorrow
Get-Content .\digest.log -Tail 30
```

It creates a task named `YouTube Digest` that starts `venv\Scripts\pythonw.exe youtube_digest.py` (no console
window) 5 minutes after you log in, also when you are on battery. To remove it:
`Unregister-ScheduledTask -TaskName "YouTube Digest" -Confirm:$false`. To pass flags such as `--delete-old`,
put them in `$ExtraArgs` at the top of the script and run it again (it replaces the task). By default it passes none,
so nothing is deleted.

Things to know:

- The trigger is "at log on". It fires after a restart or a fresh start-up followed by signing in. It does **not**
  fire when the laptop wakes from sleep or hibernate, or when you only open the lid, because you are still logged in.
  If you normally sleep the laptop instead of shutting it down, the digest will not run on those days.
- Without internet at that moment the run fails, changes nothing and leaves the error in `digest.log`. The next run
  looks back to the last successful run (up to 72 hours), so nothing is lost; run
  `Start-ScheduledTask -TaskName "YouTube Digest"` by hand when you are online.
- If the laptop stays off for more than 72 hours, older uploads are not picked up. Use
  `python youtube_digest.py --lookback-hours 120` once to reach further back.
- `pythonw.exe` shows nothing on screen. Look at `digest.log`, or set the Telegram variables to get the summary on your phone.
- A morning run around 6:35 Toronto time is 3:35 Pacific, right after the quota reset, so it has a full day of quota.

## Schedule it on a server with cron

If you run it on a Linux server instead, put it on Toronto time and add a crontab entry (`crontab -e`). The script
writes `digest.log` itself, so no output redirect is needed. For a nightly run that prepares tomorrow's playlists:

```bash
sudo timedatectl set-timezone America/Toronto
```

```cron
0 23 * * * cd /home/ubuntu/youtube-digest && DIGEST_DATE_OFFSET_HOURS=12 ./venv/bin/python youtube_digest.py
```

Some cron versions also accept `CRON_TZ=America/Toronto` as a line above the entry; check
`man 5 crontab` on your box before relying on it.

## When a run fails

Everything the script does is written to `digest.log`; the traceback of a failed run is at the bottom. A failed run
changes nothing on YouTube and does not advance the saved last-run time, so you can simply run it again
(`Start-ScheduledTask -TaskName "YouTube Digest"`) and nothing is lost or queued twice.

- **`ConnectionResetError` / `WinError 10054`, timeouts, DNS errors** are dropped connections (Wi-Fi still
  settling after start-up, a VPN, antivirus, a flaky network). Three layers deal with them:
  1. The script does not keep one connection open for long: it opens a fresh one when the current one is older
     than 10 seconds (`DIGEST_CONNECTION_MAX_AGE`; 0 = a new connection for every request). Some networks cut
     connections after a few tens of seconds, which is what a reset about 25 seconds into a run looks like.
  2. Read requests are retried automatically, up to 5 times with growing pauses (`DIGEST_NETWORK_RETRIES`). A channel
     that still fails is skipped and rescanned on the next run (the summary says `some channels could not be
     scanned`). If 5 channels in a row fail, the connection is considered down and the run stops with a clear message.
  3. Creating a playlist or adding a video is retried up to 3 times, but never blindly: if the reply was lost, YouTube
     may already have done it, so the script first asks YouTube whether the playlist (looked up by its exact title) or
     the video (looked up in that playlist) is already there, and only sends the request again if it is not. If that
     check also fails, the item is not sent again and waits for the next run. After 5 videos in a row fail, the rest
     is carried over and the summary says `the connection looks down`. Google's list of errors for adding a video
     does not include a "video already in the playlist" rejection, so the script cannot count on YouTube refusing
     a duplicate. In the rare case where YouTube stored an item but the check cannot see it yet, you could still
     find one video twice, or one extra playlist with the same name; delete it by hand.
- **`invalid_grant` / token errors:** the login expired or was revoked. Delete `token.json` and run
  `venv\Scripts\python youtube_digest.py --auth` again.
- **`quotaExceeded`:** the day's 10,000 units are used; it recovers by itself after 3am Toronto time.

## Quota (read this once)

The default project quota is 10,000 units per day. Adding a video to a playlist costs 50 units, and
so does creating or deleting a playlist. With at most four playlists a day, 180 videos cost about
(180 + 4 new) x 50 = 9,200 units, which fits (with `--delete-old` add 50 for each old playlist it deletes). The
script works out the real cost of each
run, takes as many of the newest videos as fit under both `--max-adds` and your quota, and carries the rest
to the next run (kept for up to 7 days). It tracks its own spend per **Pacific-time** quota day (quota resets
at midnight Pacific = 3am Toronto). If a run fails or hits the limit, you can safely run it again after 3am
with a fresh budget. Running the script several times a day spends quota only on new videos, but all runs
between two resets share the same 10,000 units.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `DIGEST_MAX_ADDS` | 180 | most videos added per run |
| `DIGEST_NETWORK_RETRIES` | 5 | how often a read request is retried after a dropped connection, timeout or 5xx answer |
| `DIGEST_CONNECTION_MAX_AGE` | 10 | seconds after which the connection to YouTube is closed and a new one opened (0 = new connection for every request) |
| `DIGEST_FIRST_RUN_HOURS` | 30 | how far back the very first run (or the first run after clearing `digest.db`'s state) looks |
| `DIGEST_SHORTS_MAX_SECONDS` | 180 | videos this long or shorter are skipped as Shorts (0 = keep everything) |
| `DIGEST_MAX_VIDEO_SECONDS` | 3000 | videos longer than this are skipped (0 = no limit) |
| `DIGEST_TZ` | America/Toronto | decides the date in playlist names |
| `DIGEST_DATE_OFFSET_HOURS` | 0 | hours added before taking the date; 12 = a run after noon is dated tomorrow (for nightly cron runs) |
| `DIGEST_HOME` | script folder | where token, client secret and database live |
| `DIGEST_EXCLUDE_FILE` | `excluded_channels.txt` in the script folder | list of channels to skip |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | unset | optional summary / failure alert after each run |

Flags: `--dry-run`, `--delete-old`, `--max-adds N`, `--lookback-hours N`, `--auth`, `--explain`.

Every run ends with a breakdown: videos found, channels excluded, videos skipped (and why), queued per length,
the PT/EN split and how the languages were decided, what was deferred, and one line per playlist with its video
count. Add `--explain` to also log one line per channel and per video (added, deferred, held for later), with
the playlist language, the detected language and how it was chosen.

## Upgrading from an earlier version

The script upgrades `digest.db` by itself the first time it runs. Playlists that earlier versions created stay
tracked in the database; they are only deleted if you run with `--delete-old`. The old subscription cache is
dropped and re-fetched (about 3 quota units).

Two behaviours changed in this version. Playlist dates: earlier versions named a run after noon for tomorrow, now
the name is today's date unless you set `DIGEST_DATE_OFFSET_HOURS=12`. Deleting: earlier versions deleted the
previous days' playlists on every run; now nothing is deleted unless you pass `--delete-old`.

## Putting the project on GitHub

The code contains no secrets: the Google login lives in `client_secret.json` and `token.json`, the optional Telegram
details in environment variables. The risk is committing your local files by accident, so:

1. **Start with a private repository.** The files that describe you (your subscription titles in `digest.db`, your
   `excluded_channels.txt`) are personal even though they are not passwords.
2. **Use the included `.gitignore`** and put it in place *before* the first `git add`. It excludes `token.json`,
   `client_secret*.json`, every other `*.json`, `.env`, `digest.db`, every `*.log`, `excluded_channels.txt` and the
   `venv` folder. A `.gitignore` only affects files git is not tracking yet. A file that was already committed has to
   be untracked first with `git rm --cached FILENAME`.
3. **Look before you push.** Run `git status` and `git ls-files` after the first commit. You should see only the
   scripts and their tests (`youtube_digest.py`, `topic_digest.py`, `test_digest.py`, `test_topic_digest.py`,
   `schedule_windows.ps1`), `README.md`, `requirements.txt`, `excluded_channels.example.txt` and `.gitignore`. Prefer `git add` with
   file names over `git add .`.
4. **Never put secrets in code, issues, pull requests or screenshots.** Keep `TELEGRAM_BOT_TOKEN` in environment
   variables. If you want GitHub Actions to run the tests later, they need no secrets: the tests use a fake YouTube client.
5. **Turn on two-factor authentication** for your GitHub account, and enable Dependabot alerts in the repository's
   Security settings so you hear about vulnerable versions of the three libraries in `requirements.txt`.
6. **Do not run this script from GitHub Actions or any shared server** with your real `token.json`. Keep it on your own laptop.

If a secret ever reaches GitHub, treat it as compromised even if you delete it right away, because deleting the
commit does not undo the exposure (forks, caches, clones). Do these first, in this order: revoke the Google access at
[myaccount.google.com/permissions](https://myaccount.google.com/permissions), delete the OAuth client in Google Cloud
and create a new one, and revoke the Telegram bot token with BotFather if it was involved. Then remove it from the
repository and its history, and run `--auth` again with the new client.

The script also writes `token.json` readable by you only (mode 600 on Linux and macOS). On Windows the folder's own
permissions apply, so keep the project in a normal folder inside your user profile and not in a shared or synced one. Careful: on many Windows PCs the Desktop and Documents folders are synced by OneDrive, which would upload `token.json` to the cloud and can also interfere with the `digest.db` database while it is being written. A folder such as `C:\Users\<you>\youtube_digest` is not synced.

## Tests

`python -m unittest test_digest test_topic_digest` runs offline tests against a fake YouTube client (length edges, playlist
names and dates, PT/EN grouping, language order, exclusions, idempotency, repeated runs on the same day,
quota, cleanup, empty playlists, log file, private token file, dropped connections while reading and while adding, connection recycling, dry-run, database upgrade; and for the topic script: reading topics, the 90-day and since-last-run windows, one
playlist per day, separate topics, quota carry-over, dry-run). They do not call the real API, so keep
trying `--dry-run` with your own account before trusting the schedule. `schedule_windows.ps1` could not be
run where these were written (no Windows there): check its final output on your laptop.
