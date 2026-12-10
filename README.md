# neo-gigabot

<div align="center">

<a href="https://ko-fi.com/bkrbnkr"><img alt="Support me on Ko-fi" src="https://img.shields.io/badge/Ko--fi-buy_me_a_coffee-FF5E5B?style=for-the-badge&logo=kofi&logoColor=white"></a>

</div>

A general-purpose Discord bot: music with shareable playlists, image manipulation and memes,
moderation with escalating warnings, reaction roles, a starboard, per-server activity/mod
logging, and a pile of fun commands — all slash commands, configured through a single
interactive `/settings` dashboard instead of dozens of setting subcommands.

This is the modern rewrite ("neo") of the legacy gigabot, with a one-shot importer for the
old bot's data (see [Migrating from legacy gigabot](#migrating-from-legacy-gigabot)).

---

## Features

### 🎵 Music — `/music …`
- Playback from YouTube / SoundCloud / Bandcamp / Vimeo (URL-allowlisted) or search:
  `play`, `search`, `join`, `skip`, `seek`, `pause`, `resume`, `stop`, `leave`, `volume`, `nowplaying`
- Queue management: `queue`, `remove`, `move`, `shuffle`, `loop` (track / queue / off), `clear`
- An interactive **remote** (`/music remote`) with buttons for pause/skip/volume — every press
  re-checks that the presser is actually in the voice channel
- **Playlists** (`/playlist …`): create, add/remove songs, rename, public/private,
  like/unlike, browse other users' profiles, and `/music savenow` to capture the playing track.
  `/playlist` also works as a personal app and in DMs; `/music` only works in a server
- Optional **autoplay** (`/settings` → Music, or the dashboard): when the queue runs out, similar tracks keep playing
  until `/music stop` or everyone leaves
- Per-server DJ mode (role-gated playback control), DJ-admin override role, default volume,
  and queue/track-length caps — all from `/settings` → Music or the dashboard
- Commands that alter live playback require you to be in the bot's voice channel

### 🖼️ Images — `/image …`, `/filter …`, `/animate …`, `/memegen …`, `/edit …`
- Grouped into `effects`, `transform`, `text`, `template`, and `misc`:
  deepfry, swirl, shake, jpegify, pixelate, blur, rotate/flip/flop/crop/stretch,
  caption/toptext/bottomtext, motivational posters, quote images, format conversion, and more
- **Face detection** (OpenCV DNN): `facebox`, `blurfaces`, `facecrop`, `faceswap`, `googlyeyes`, `joy`, `clown`, `forehead`
- **Content-aware scale** (seam carving), GIF-aware — effects apply to every frame
- **Color filters** (`/filter …`): invert, grayscale, sepia, hue, adjust (brightness, contrast, saturation),
  posterize, edges (pencil sketch or neon outlines), emboss, vaporwave
- **Animations** (`/animate …`): spin, rainbow, wave, zoom, pet, bonk, boom and triggered (on an image or a member's avatar),
  plus GIF tools: speed, reverse, frames (pull one frame out), togif (join images into a GIF)
- **Meme formats** (`/memegen …`): speechbubble, wanted poster, drake, changemymind, jail, wasted, respects,
  whodidthis, beautiful, wheeze, keepitem, achievement, rip, rtx, news, presidential, notification, einstein,
  sonic, watchmojo, watermark, kirby, excuse, perfection, scene.
  Formats built on a well-known picture use the real template, kept in `assets/images/`
- **Layout and utility** (`/edit …`): mirror, tile, collage, border (frames and rounded corners), circle,
  resize, palette (main colors with hex codes), removebg (cuts out the main subject with a small bundled model)
- **Text that survives real input**: every command that writes on an image draws emoji in color (flags,
  skin tones and joined emoji included), custom server emoji, accents, Cyrillic, Greek, Arabic, Hebrew,
  Chinese, Japanese, Korean, Thai and Hindi, turns fancy Unicode letters into the command's own font, and
  shows mentions as names. Fallback fonts live in `assets/fonts/`
- Flexible source resolution: attachment → message link → a "Set Image Source" context menu →
  the most recent image in the channel
- **Edit Image menu**: right-click a message (long-press on mobile), then Apps → Edit Image, and pick an
  effect from a private list to run it on that message's image, with no link to copy. Commands with
  settings show them in a pop-up form first, filled in with their defaults, and datamosh opens its panel. Cooldowns and a server's blocked commands apply as usual
- **Quote Message menu**: Apps → Quote Message makes the `/image text quote` picture from the message
  you clicked
- Videos count as images: an MP4, WebM or MOV, or a GIF from Discord's picker (which is a video), is read
  as an animation of its first few seconds (needs `ffmpeg`)
- **A video going in comes back as a video**: the effect is applied to its frames and the result is an MP4
  with the original sound laid back under it (up to 480 px). Up to 45 seconds are used: fifteen seconds or less at
  30 frames a second, longer ones at fewer frames a second down to 10. Past 45 seconds the end is left off
  and the reply says so. A command takes as long as it takes, which for the slowest effects on a
  full-length video is minutes. The sound is left off
  when the result no longer runs like the original (`/animate speed`). `/image effects convert` turns a
  video into a GIF or a GIF into an MP4 on request, and `/animate togif` always gives a GIF
- **Datamosh** (`/animate datamosh`): breaks a GIF or a video the way a damaged file breaks. The clip is
  encoded to MPEG-4, its stream is edited (keyframes taken out, motion frames repeated, thrown away or
  shuffled) and decoded again, so every smear is the real thing. Settings: `melt`, `every`, `start`,
  `end`, `skip`, `shuffle`, `blockiness`, `block_size`, `motion`, `cuts`, `length`, `reverse`, `seed`,
  and `into`, a second clip whose motion drags the first one's picture around. Right-click a message, then
  Apps → Datamosh, for a private panel with all of those but `into`: set it up, press Mosh, change
  something and go again
- **Bit crush** (`/audio bitcrush`): crushes the sound of a video or an audio file (MP3, WAV, OGG, FLAC,
  M4A) with `bits`, `downsample`, `mix`, `shape` and `drive`. A video keeps its picture untouched, whole
  and at full size; only the sound is made again. `/animate datamosh` has a `bitcrush` option (light,
  heavy, destroyed) that does the same to its video's sound
- A long GIF is not cut short either: past 120 frames, frames are left out evenly along it and the rest
  show for longer, so it lasts as long as it did (up to the same 45 seconds)
- A GIF going in gives a GIF coming out, for every command except the two whose result is a
  still by nature (`/animate frames`, `/edit palette`): the meme formats, collages and cut-outs are built
  frame by frame, a pat or a bonk plays over the moving picture, and the result lasts exactly as long as
  the original
- Hardened: image fetches are restricted to Discord's CDN, downloads capped at 25 MB,
  GIFs capped at 120 processed frames, heavy work runs off the event loop with concurrency caps

### 🛡️ Moderation
- `kick`, `ban`, `tempban <duration>`, `unban`, `mute`/`unmute` (timeouts), `warn`
- **Warnings** with history (`/warnings view|remove|clear`) and optional auto-escalation
  (mute/kick/ban at N warnings, optionally only counting recent ones)
- Role hierarchy enforced everywhere: mods can't act on (or warn) members ranked at/above them
- Mass tools: `/role` (add/remove for everyone), `/prune`. Auto roles for new members are automations (the "Give new members a role" template); `/autorole` only points there now
- Channel tools: `/purge`, `/clean`, `/lockchannel`, `/unlockchannel`, `/say`, `/nick`
- **Automod**: known scam links, known scam messages, invite links, banned words, mass mentions, the same message
  posted in several channels (every copy is removed) and message spam, each
  with its own action (delete, warn or mute); automatic warnings feed the same escalation. Scam
  links come from a shared list of phishing domains that is refreshed every 6 hours
  (`SCAM_FEED_URL`) and that the owner can correct with `/owner scamlinks`
  Known scam messages are fingerprints of what those rules and the honeypot caught, shared by
  the servers that turn the rule on: one becomes active once two servers caught the same text
  or picture (reworded text and re-saved pictures still match) or the owner approves it with
  `/owner scamposts`.
  Scam account alerts tell a server's moderators when one of its members (or someone joining)
  was caught by another server's scam rules in the last 30 days. They are information only:
  the bot never acts on them (`/owner scamflags show|forget`).
  Moderators are left alone unless a server applies a rule to everyone
- **Anti-raid**: a burst of joins starts a lockdown (`/lockdown on|off|status`), plus a minimum
  account age for new members
- **Verification gate** (`/verification …`): a Verify button that grants a role, with an optional
  minimum account age
- **Honeypot channel** (`/honeypot create|set|off`): anyone who posts in it is banned, softbanned
  or kicked. The bot can create the channel itself and keeps a notice in it that counts how many
  accounts it has caught; chosen users and roles can be exempted
- **Case history and notes**: every action is recorded (`/modhistory`), with private moderator
  notes (`/note add|remove`)
- **Ban appeals**: the ban DM links to an appeal form on the website; admins approve or deny there.
  The form is built on the website (written answers, multiple choice, checkboxes, required
  questions), with an intro, a choice of notification channel, a wait time after a denial, and
  test appeals for trying it out
- `/softban` and `/slowmode`
- **Sticky roles**: restores a returning member's roles (never roles with elevated permissions)
- **Mod log**: kick/ban/mute/warn actions posted to a channel, filterable per action type,
  with optional DM notices to the actioned member
- **Troubleshooting**: `/why member|role|bot|command` explains, step by step, why someone, a role or
  the bot can or can't do something in a channel, or use a command, and gives the fix. `/debug` and
  the website's Server health tab check every module that is on for missing permissions and deleted
  channels or roles, list what Discord refused while the bot worked, and can send a daily alert

### ✨ Community
- **Reaction roles** (`/reactionrole …`): map emoji on any message to roles, one at a time,
  in batch, or with a guided builder that creates the message for you
- **Starboard**: messages that collect enough ⭐ (emoji/threshold configurable) get reposted
- **Welcome / leave messages** as plain text, a custom embed or a generated image card, with
  `{mention}` / `{name}` / `{server}` / `{count}` templates, an optional DM to new members, and auto-delete
- **Role menus** (`/rolemenu …`): buttons or a dropdown members use to pick roles, with an
  only-one-of-these mode
- **Suggestions** (`/suggest`, `/suggestion approve|deny`): numbered suggestions with vote buttons
- **Tags** (`/tag`, `/tags set|delete|list`): custom canned replies
- **Sticky messages** (`/sticky add|edit|pause|resume|remove|list`): a message kept at the bottom of a channel
- **Scheduled messages**: now automations with the "When the schedule fires" event (every few minutes, daily, weekly, monthly or once); `/schedule` only points there
- **Automations** (`/automation list|toggle|log|test`, built on the website): when something happens (a message, a join, a role change, a reaction), check some conditions and do a list of steps. Off until a server turns the module on; steps run with the permissions of whoever last saved them
- **Temporary voice channels**: joining a hub channel creates a voice channel of your own
- **Activity log**: message edits/deletes, joins/leaves, role/channel/voice changes to a
  log channel, with per-channel and per-user ignores

### 🎉 Fun
`/meme`, `/reddit`, `/cursed`, `/trivia`, `/joke`, `/fact`, `/catfact`, `/wiki`, `/weather`,
`/gif`, `/cute`, `/beans`, games (`/simon`, `/tictactoe`, `/hotpotato`),
`/poll` (yes/no or up to 5 options), `/snipe`, `/ascii`, `/hug`, `/kiss`, `/kill`, `/slap`, `/punch`, `/wave`, `/stare`, `/lick`, `/squish`, `/trip`, `/marry`, `/divorce` (with GIFs), `/insult`,
`/coinflip`, `/roll`, `/ping`, `/server`, `/userinfo`, `/about`, `/whatsnew` (commands added in the last month, with examples), `/feedback`

### ⚙️ Per-server configuration — `/settings`
One admin-only interactive dashboard (no memorizing subcommands) covering:
bot channels, disabled commands, activity log, moderation (sticky roles,
warning escalation), mod log, welcome/leave, starboard, and music. Settings live in SQLite
and survive the bot being kicked and re-invited.

### 👤 As a personal app
With **User Install** switched on for the application (Developer Portal → Installation), people can add the
bot to their own account and use part of it in servers that never added it, in DMs and in group DMs:
- Every image command (`/image`, `/filter`, `/animate`, `/memegen`, `/edit`) and the right-click menus
  (Edit Image, Quote Message, Datamosh, Set Image Source, Clear Image Source)
- The fun commands that need no server: `/8ball`, `/roll`, `/coinflip`, `/trivia`, `/wiki`, `/weather`,
  `/gif`, `/meme`, `/hug`, `/tictactoe`, `/simon` and the like, plus `/about`, `/feedback`, `/help` and `/whatsnew`
- A person's own playlists (`/playlist …`, apart from `play`)
- **Only for people who share a server with the bot**: anyone else is told to join one first
- Everything else answers "Server Only" there. The list of what is opened lives in `utils/user_app.py`
- Away from the bot's servers it cannot look back through a channel for an image: attach one, or use
  Edit Image

### 🔧 Owner tooling — `/owner …` (DM-only, owner-only)
| Command | What it does |
| --- | --- |
| `system` | Host/process CPU, RAM, disk, uptime, latency |
| `servers list/info/channels/invite/leave` | Multi-server inspection and management |
| `bans server/user/lift/list` | Ban a server or a person from the bot: it leaves their servers (and leaves again if re-added), keeps their data, and ignores them everywhere |
| `safety debug <picture>` | Run the content filter's models on a picture or GIF and show each frame's score, the faces and guessed ages, and what would happen in each kind of channel (nothing is logged or kept) |
| `commandlog [day]` | Download the raw command log for a date |
| `commandstats [day]` | Usage summary: totals, statuses, top commands/users/servers |
| `errors [day]` | Failed commands for a date, with exception types |
| `backup` | Snapshot `settings.db` (SQLite online backup) and upload it; keeps 14 rotated copies |
| `settings <server_id>` | Dump a server's stored settings as JSON |
| `sync` | Force-sync the slash-command tree with Discord |
| `reload <cog>` | Hot-reload an extension |
| `restart` | Graceful shutdown; systemd brings it back |
| `loglevel <level>` | Change log verbosity at runtime |
| `status` / `avatar` | Presence text and bot avatar |
| `migrate` | Import legacy gigabot data (dry-run by default) |

Every command execution (with options, status, and errors) is logged to a daily file under
`storage/logs/`, rotated after 30 days.

---

## Setup

### Prerequisites
- **Python 3.12+**
- **ffmpeg** on the PATH (music playback): `sudo apt install ffmpeg` / `sudo dnf install ffmpeg`
- A Discord application with a bot token, **Message Content** and **Server Members**
  privileged intents enabled (Developer Portal → Bot → Privileged Gateway Intents)

The face-detection model files are bundled in `assets/models/`. The content filter's two larger
models are downloaded once after installing (next section).

### Install

```bash
git clone git@github.com:BeekrBonkr/neo-gigabot.git
cd neo-gigabot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # then edit it
chmod 600 .env
.venv/bin/python scripts/fetch_safety_models.py   # the content filter's models, into storage/models/
```

Without those models the bot still runs, but pictures sent to image commands aren't checked
(an error is logged at start). The content filter refuses sexual pictures outside age-restricted
channels and anything that looks minors-related everywhere; see `utils/content_filter.py`.

### Configure `.env`

| Variable | Required | Purpose |
| --- | --- | --- |
| `DISCORD_TOKEN` | ✅ | Bot token |
| `OWNER_ID` | ✅ | Your Discord user ID — gates `/owner` and `/feedback` delivery |
| `LOG_LEVEL` | | `DEBUG` / `INFO` / `WARNING` / `ERROR` (default `INFO`) |
| `OPENWEATHERMAP_API_KEY` | | Enables `/weather` ([free key](https://openweathermap.org/api)) |
| `GIPHY_API_KEY` | | Enables `/gif`, `/cute`, `/beans` ([free key](https://developers.giphy.com/)) |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` | | Let `/meme`, `/reddit` and `/cursed` read Reddit through its API. Without them the bot uses Reddit's public pages, which Reddit refuses from many servers. Create a "script" app at [reddit.com/prefs/apps](https://www.reddit.com/prefs/apps) |
| `REDDIT_USER_AGENT` | | How the bot names itself to Reddit, such as `discord:my-bot:v1 (by /u/yourname)` |
| `SUPPORT_SERVER_INVITE` | | Shown in `/about` |
| `WEBSITE_URL` | | Address of the bot's website (the public site of neogigabot-panel, if you run it). When set, `/about`, `/help`, `/settings`, the music and playlist embeds and the first-join greeting link to it |
| `LEGACY_DATA_PATH` | | Old gigabot install root, for `/owner migrate` |

### Run

```bash
./start.sh              # or: .venv/bin/python3 main.py
```

On boot the bot loads all cogs and registers slash commands with Discord **only when the
command tree actually changed** (a fingerprint is kept in `storage/`), so restarts don't
burn Discord's daily registration rate limit. Use `/owner sync` to force a re-sync.

### Run as a service (recommended)

A hardened systemd unit ships in the repo — see the comments at the top of
[`neo-gigabot.service`](neo-gigabot.service) for the full cutover checklist:

```bash
sudo cp neo-gigabot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now neo-gigabot
journalctl -u neo-gigabot -f
```

The unit uses `Restart=on-failure` with a crash-loop limit; `/owner restart` exits non-zero
on purpose so systemd restarts it. **Deploys are just `git pull` + restart** (the service
runs from the working tree).

**Keep yt-dlp fresh.** YouTube breaks stale yt-dlp releases every few weeks; the symptom
is ffmpeg logging `HTTP error 403 Forbidden` on every track. A weekly timer upgrades it
and restarts the bot only when the version changed:

```bash
sudo cp neo-gigabot-ytdlp-update.service neo-gigabot-ytdlp-update.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now neo-gigabot-ytdlp-update.timer
sudo systemctl start neo-gigabot-ytdlp-update.service   # run once now
```

The same script works by hand: `scripts/update_ytdlp.sh`.

---

## Storage layout

Everything lives under `storage/` (gitignored except the settings schema):

| Path | Contents |
| --- | --- |
| `settings.db` | SQLite (WAL mode): guild settings, playlists, warnings, tempbans, reaction roles, sticky roles, starboard entries |
| `settings/default.yml` | The default per-guild settings schema; guild rows are synced to it on read |
| `logs/commands-YYYY-MM-DD.log` | Daily command usage logs (30-day retention) |
| `backups/` | Rotated `settings.db` snapshots from `/owner backup` |
| `models/` | The content filter's models, from `scripts/fetch_safety_models.py` |

Treat `settings.db` as live production data. Prefer `/owner backup` and `/owner settings`
over opening it with the sqlite3 CLI while the bot is running.

---

## Migrating from legacy gigabot

`/owner migrate` (or `scripts/migrate_legacy_data.py` offline) imports the old bot's guild
settings, playlists, and reaction-role mappings. It defaults to **dry-run** — re-run with
`dry_run: False` to apply. Point it at the old install with `LEGACY_DATA_PATH`, the
`source_path` option, or keep the old install as a sibling `gigabot/` directory.

---

## Development

```bash
.venv/bin/python -m pytest tests/    # unit tests for the utils layer
```

The `utils/` modules (settings sync, playlists, warnings, tempbans, reaction roles,
durations, link parsing, command-log parsing, migration mapping) are pure functions over a
`storage_path` and carry the test coverage. Cogs hold the Discord-facing glue.

---

## Support

<div align="center">

This bot is free and open source, and I work on it in my spare time.<br>
If it saved you some time, you can buy me a coffee. No pressure - the code stays free either way.

<a href="https://ko-fi.com/bkrbnkr"><img alt="Support me on Ko-fi" src="https://img.shields.io/badge/Ko--fi-bkrbnkr-FF5E5B?style=for-the-badge&logo=kofi&logoColor=white"></a>

</div>

## License

GPL-3.0, see [LICENSE](LICENSE).
