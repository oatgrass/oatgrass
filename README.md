![Icon](oatgrass-icon-180.png)

# OATGRASS — Feed the Gazelles

**Find cross-upload candidates between Gazelle trackers — with less repetitive searching.**

Sound familiar?

- You're looking for things to upload. You burn time opening tons of pages, to find "already there".
- You try not to get burned when the same artist has slightly different names across trackers.
- You know the same album can have slightly different titles/subtitles.
- Multiple editions make it unclear what already exists.

Point Oatgrass at a collage, an artist, a single album, or even your own profile, and it:

- Searches your target tracker for those albums, using flexible matching
- Identifies the correct group even with inexact matches
- Compares edition, media and encoding details
- Outputs candidates ranked by practical upload priority

You spend your time verifying likely wins, not brute-force searching from scratch.

It also looks up whole lists of albums (a "best of the year" list, say) on all your trackers at once: see [Forage](#forage-look-up-a-list).

## Supported Trackers

Oatgrass works with RED and OPS. A scan compares one with the other, so it needs an API key for each; forage also works with one. Oatgrass is not affiliated with either.

## Quick Start

You need API keys for the trackers you use. When you create a key on RED, give it the Torrent scope, and also the User scope if you want to search your own torrent lists. You also need [uv](https://docs.astral.sh/uv/getting-started/installation/), which is much easier than pip and venv: it even installs Python if you need it. (Don't want to use uv? See [Using pip instead](#using-pip-instead).)

```bash
git clone https://github.com/oatgrass/oatgrass
cd oatgrass
uv sync

# Copy the config template (in Windows CMD, use copy instead of cp)
cp config.toml.default config.toml

# Now EDIT config.toml: add your trackers' URLs and API keys

# Check your keys
uv run oatgrass verify

# Open the menu
uv run oatgrass
```

Run Oatgrass from the folder that holds your `config.toml`, or give the file's location with `-c PATH`.

A [Discogs](https://www.discogs.com/settings/developers) key is optional. With one, Oatgrass also tries Discogs' artist name variations when a tracker search comes up empty.

### Using pip instead

You need Python 3.10 or newer.

```bash
git clone https://github.com/oatgrass/oatgrass
cd oatgrass

# Create a virtual environment (on Windows: py -m venv .venv)
python3 -m venv .venv

# Activate it (on Windows: .venv\Scripts\activate)
source .venv/bin/activate

pip install -r requirements.txt .

# Copy the config template (in Windows CMD, use copy instead of cp)
cp config.toml.default config.toml

# Now EDIT config.toml: add your trackers' URLs and API keys

# Check your keys
oatgrass verify

# Open the menu
oatgrass
```

### Upgrading

To upgrade, `cd` into the `oatgrass` folder, then run `git pull` and `uv sync`. With pip, run `pip install -r requirements.txt .` instead of `uv sync`.

## Commands

With uv, put `uv run` in front of each command, as in `uv run oatgrass verify`.

| Command | What it does |
| --- | --- |
| `oatgrass` | Launches the program interactively |
| `oatgrass scan URL_OR_ID` | Finds candidates in a collage, artist or album |
| `oatgrass scan --artist NAME` | Finds candidates among an artist's albums |
| `oatgrass forage FILE` | Looks up a list of albums on your trackers |
| `oatgrass verify` | Checks your API keys |
| `oatgrass pacing` | Shows, pauses, resumes or resets shared rate limiting |

Each command has its own help: `oatgrass scan --help`, for example.

An artist link (`artist.php?id=N`) scans the albums where that artist is a main artist; guest spots, remixes and compilations are left out. You can also give the name: `oatgrass scan --artist "Rush"` reads it from RED, and `--from ops` from OPS.

Spell the artist's name as the tracker does. On OPS, include any number in parentheses, as in `Xyzzy (2)`. RED may list several artists with the same name on one page; Oatgrass then searches the albums of all of them.

The most useful `scan` options:

- `--to TRACKER`: which tracker to compare with. Candidates are what this tracker lacks. RED and OPS are compared with each other, so you need it only with a [test server](ADVANCED.md).
- `--depth`: how deep to look. `groups` (missing albums only), `media`, `editions` (the default) or `all` (adds encoding-only gaps).
- `--effort`: how hard to search. `quick`, `standard` or `thorough` (the default, which adds Discogs name variations).
- `--perfect` lists only FLAC candidates (no MP3 or AAC), better rips first. `--perfecter` lists only FLAC from CD or vinyl, so no WEB either; some users in higher user classes may prefer this. Without either, you get every valid candidate, which is recommended for new users. In the menu, **Tools > Preferences** sets which of these Enter picks.
- `--max-minutes N` stops starting new albums after N minutes. Run the same scan again to continue: what was already fetched is reused.
- `--priority` lets this run's calls go ahead of your other runs' calls, except those that have already waited over a minute. It also works with `forage` and `verify`.
- `-q` shows a shorter selection of results and `-d` shows every API call.

## What You Get

Direct links to candidates, most valuable first:

```text
[End of Run]
   Explore the following candidates for possible upload:
   Priority 100 (missing group):
      https://rxxxxxxx.xx/torrents.php?id=12345
   Priority 50 (new edition):
      https://rxxxxxxx.xx/torrents.php?torrentid=67890
```

Priority: 100 = missing group, 50 = new edition (its medium can be new too), 20 = new media, 10 = new encoding. With `--perfect` or `--perfecter`, quality moves a candidate up or down.

Along the way, each album says what was found and why torrents weren't suggested: already on the other tracker, filtered out by your `--depth`, `--perfect` or `--perfecter` setting, and so on. An album that `--perfect` or `--perfecter` leaves out as a whole gets one reason, and `-q` leaves the reasons out. The run ends with a summary of what it cost: API calls, time spent waiting, albums found.

Each scan saves a text log such as `output/run12.txt` and a [JSONL record](ADVANCED.md#jsonl-records) with the search results and the evidence behind them.

## Is This Automated Dupe Checking?

**No.** Oatgrass finds candidates for cross-uploading, but you must verify them yourself. Think of it as a smarter search tool that identifies promising candidates. The final verification is always your responsibility.

In particular, a "missing group" (priority 100) can be a near miss: the album may be on the other tracker under a title Oatgrass couldn't match. A quick search there settles it.

## How Matching Works

Trackers often spell the same album differently, so Oatgrass tries several searches, from strict to loose, and stops at the first convincing match:

1. **Cleaned name:** case, HTML entities and "(4)"-style artist tags (OPS) don't matter; then the same without a leading "The" or "A".
2. **Loose:** punctuation, common short words and volume markers removed.
3. **Colon cutoff:** the title before and after a colon ("Title: Subtitle" finds "Title").
4. **Discogs name variations** (with a Discogs key): "DJ Shadowstep" on one tracker, "Shadowstep" on the other.

A hit only counts if the artist and album both agree. So "Greatest Hits Vol. 1" is no match for "Vol. 2", and a looser search can't replace a better match with a worse one. Trackers show "Various Artists" for an album with three or more main artists, so Oatgrass compares the credited names, not that label. If only one of several names is shared, the year must agree too.

**Editions** are matched too. Oatgrass scores each pair of editions on year, title, label and catalogue number, and on matching torrent sizes, then pairs up the best matches. Say the source tracker has three editions and the target has fewer: you have candidates. Edition matching works best with a small number (1 to 5) of editions.

## Random Collage

Don't have a collage in mind? Choose **Random collage** (`R`) from the main menu, pick the source tracker, and Oatgrass draws an existing collage, shows you its title, URL, category and size, and lets you **Scan**, **Skip** or **Cancel**. Scan runs the normal collage search; Skip and finished scans are remembered, so a collage is never offered twice (a failed or cancelled scan stays eligible).

- **Draw mode** is one 1-7 scale, newest to oldest: `1` try newer collages (first the IDs above the highest one Oatgrass knows, then down from there), `2`/`3` favor newer (heavy/light), `4` random (Enter), `5`/`6` favor older (light/heavy), `7` oldest first.
- **Filters** (optional, per session): category, and "more than N albums". A rare category can take several lookups to find, so a draw stops after 10 and asks whether to keep looking, clear your history of skipped and finished collages, or cancel. Answers that Oatgrass has saved don't count.
- **The highest collage ID.** The trackers have no "list collages" call, so Oatgrass asks you once for the highest collage ID (open the tracker's collages page in your browser and note the newest collage's ID). It raises the ID by itself whenever it finds a newer collage, asks whether the ID is still correct if it was last confirmed or raised 21 or more days ago, and you can change it any time under **Tools > Preferences**.

## Your Profile

From the menu, Oatgrass can fetch your own torrent lists from a tracker (`1`): snatched, uploaded, seeding and so on. Then it searches another tracker for them (`2`), so you can see which of your own torrents are worth cross-uploading. The lists are kept for the session and also saved in `output/` (as `runNN.profile-lists.json`), so you can load them again later instead of fetching them.

## Forage: Look Up a List

Forage takes a list of albums, such as a "Top 50 Albums of the Year", and tells you which of your trackers have each one. It doesn't look for upload candidates.

### 1. Make a list

Create a text file with one `Artist - Album` per line. Put a space on each side of the dash. Numbering is optional.  Maybe you found this in an online list:

```text
1. Johnny Roe - Best Of
2. The Examples - Second Album (Deluxe Edition)
3) Jane Doe & The Does - Live at Nowhere
```

### 2. Run forage

Choose **Forage** (`F`) from the menu, or use the command line:

```bash
# Search every tracker that has an API key
uv run oatgrass forage top-albums.txt

# Search one tracker
uv run oatgrass forage top-albums.txt --tracker ops
```

### 3. Read the results

Each run saves a new file, `output/search-NNNN.txt`, with links to the matches:

```text
For: Johnny Roe - Best Of
  RED  confidence 100:
    https://rxxxxxxx.xx/torrents.php?id=123
  OPS  not found

For: The Examples - Second Album (Deluxe Edition)
  RED  confidence 100:
    https://rxxxxxxx.xx/torrents.php?id=456
  OPS  confidence 100:
    https://oxxxxxxx.xx/torrents.php?id=789

For: Jane Doe & The Does - Live at Nowhere
  RED  not found
  OPS  not found

Summary: Found on both 1 · RED only 1 · OPS only 0 · neither 1 · 0 warnings
```

**Confidence** (0–100) shows how closely the artist and title match your list. Matches below 60 are left out; use `--min-confidence` to change that. Check the link when titles are similar: "Foo A Mnesia" can match "Foo A".

For scripts, forage saves the same results as [JSONL](ADVANCED.md#forage-files). For all options, run `uv run oatgrass forage --help`.

### How forage reads your list

Forage ignores blank lines, lines that start with `#`, and footnote marks such as `*` at the end of a line.

In the following cases, forage adds a `[warn]` line to the results:

| In your list | What forage does |
| --- | --- |
| The same album more than once | Searches for it once |
| A placeholder, such as "2026 release (title unspecified)" | Searches for the artist only |
| A one-character title, such as "U" | Searches for the artist, then looks for the title in the results, because Gazelle search usually needs at least two characters |
| A symbol inside a word, such as `JOHN$ON` | Searches for "john on" |

## Rate Limiting

Trackers limit how fast you may call their API, and going over is prohibited. Oatgrass keeps your calls inside the limits with Sagegrass, a small library that keeps one shared count of calls per tracker. Other scripts on your computer can share that count too, but only if their authors have added Sagegrass to them. We call those Sagegrass scripts.

- **Runs coordinate by themselves.** Scans and forage runs on this computer, under the same user, take turns. If a tracker refuses a call anyway, all of them pause. For RED they then go slower, until a while has passed without another refusal.
- **Most other tools don't take part.** A script that isn't a Sagegrass script isn't counted, and neither is anything on another computer. Its calls still count against your account.
- **Use `--slow T` to leave room for those tools.** T is how many tools use the account in all, including Oatgrass. With `--slow 2`, Oatgrass takes half of the allowance and leaves half for one other tool. If you run several Oatgrass sessions, T counts each of them, and `--unseen N` says how many of the T are neither Oatgrass nor another Sagegrass script. For example, five Oatgrass sessions and three such tools are `--slow 8 --unseen 3`, which leaves 3/8 for those three. A run without these flags follows the setting that is already active.
- **Don't run Oatgrass 0.6 at the same time as 0.8.** They don't share rate limiting, so together they can go over a tracker's limit.

| Command | What it does |
| --- | --- |
| `oatgrass pacing` | Shows the sessions running, any pause or slowdown, and the `--slow` setting |
| `oatgrass pacing pause` | Stops all calls from Oatgrass (and all Sagegrass scripts) until you resume. Other scripts are not paused. Running scans wait and then carry on. Restarting the computer may also end the pause |
| `oatgrass pacing resume` | Allows calls again |
| `oatgrass pacing reset` | Clears the `--slow` setting and goes back to the usual pace after a slowdown |

Add `--tracker red` (or another tracker) to change only that one. None of these commands calls a tracker.

### For script authors

Sagegrass is offered to the whole Gazelle community. If your script calls RED, OPS or Discogs, you can add it, and your script will take turns with Oatgrass (and all Sagegrass scripts). It also handles the newer style of rate limit, where each call has a cost from the tracker's own list and you spend from a budget, as on OPS.

It's your choice, and it does mean changing your script: it asks Sagegrass before each call and reports the answer afterwards. The [how-to guide](packages/sagegrass/src/sagegrass/docs/sagegrass-library-v1-how-to-call.md) has step-by-step instructions and examples to copy. Sagegrass is a separate Python package with a 0BSD licence, and it doesn't need Oatgrass. For other languages, see the [Sagegrass README](packages/sagegrass/README.md).

## Saved Answers

Tracker answers are saved for 8 hours, so rerunning a scan, continuing after `--max-minutes` or trying another `--depth` costs little or nothing. Change how long they're kept under **Tools > Preferences**; sessions already running pick up the change within a minute. Add `--fresh` to ask the trackers again.

## Will It Be Slow?

Oatgrass waits between calls to stay inside each tracker's limits, so a large collage takes a while, but far less time than searching by hand. Most albums are found by the first search; only awkward names need the later ones. Use `--effort quick` to skip the slower searches, `--depth groups` to look only for missing albums, or `--max-minutes N` to stop after a set time and continue later.

## Privacy & Network

- API keys stay local in your `config.toml`.
- If a tracker refuses your API key, Oatgrass saves a preference to stop calling that server until the issue is fixed (your key isn't saved). Fix the key in `config.toml`, run `oatgrass verify`, and you'll get a prompt to confirm it's ok to call again.
- Saved answers (`cache.sqlite3`) and your Random collage history (`preferences.json`) are kept beside `config.toml`. Keep both private like `config.toml`.
- Logs and results leave out keys and account details as far as Oatgrass can recognise them. Read a debug log (`-d`) before you share it: it shows what the tracker answered.
- **Don't share a profile list** (`*.profile-lists.json`): even without your name, it does identify your account.
- Rate limiting shared between sessions uses a local SQLite file only. No data leaves your machine for this.
- Oatgrass only reads from the trackers: it never uploads, downloads or changes anything on your account.
- It makes outbound requests to your configured trackers and, if you add a key, Discogs. Nothing else.

## License

[0BSD](https://opensource.org/license/0bsd): Free software, no warranty.

Oatgrass was developed with AI coding tools, under human direction.

## Advanced

[ADVANCED.md](ADVANCED.md) covers more topics: [JSONL records](ADVANCED.md#jsonl-records) for your own scripts, and how to use Oatgrass with a test-instance of Gazelle running on your own machine.
