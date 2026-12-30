# Oatgrass: advanced setup

## Test servers

A test server that behaves like OPS can have its own section in `config.toml`:

```toml
[trackers.test]
like = "OPS"
url = "http://test.example:7001"
api_key = ""
```

Give the section a name of its own, not `red` or `ops`. Oatgrass uses it only when you name it (`--from test`, `--to test`, `--tracker test`, or in the menu), so everyday scans never touch it.

Apart from RED, OPS and such test servers, Oatgrass ignores every tracker section in `config.toml`.

## JSONL records

Oatgrass writes UTF-8 JSON Lines beside the text results. Each line is one object. You can read complete lines while a search runs. If recording fails, Oatgrass warns you and continues searching.

Read the first line before processing a file. **Schema 2** covers both commands. Older schema 1 files are scans only. They lack the comparison evidence below and could call a largest-size match a duplicate. Allow new fields within a schema. Use the codes and numbers below for decisions, since the wording of notes and warnings can change.

| `type` | What the line records |
| --- | --- |
| `run` | `schema`, `command` (`scan` or `forage`), Oatgrass `version`, `started`, `text_file`, planned `entries`, and `options`. Tracker descriptions contain `name` and `url`. |
| `entry` | One album reached by scan or one distinct input item in forage. `task` counts from 1, `total` gives the planned count, and `artist` and `album` identify the search. |
| `summary` | `ended` and `outcome` (`completed`, `stopped` or `failed`). Check this line before treating a run as complete. A missing summary or broken line means the record is incomplete. |

Times include a UTC offset. A null or absent value means unknown or inapplicable. IDs are local to a tracker. A completed search can include skips, uncertain matches and limits you chose.

### Scan files

`output/run12.jsonl` starts with `source_input`, `source_tracker`, `target_tracker`, `cache_hours` and the options `output`, `policy`, `depth`, `effort` and `time_limit_min`. An input failure can leave the source, trackers and planned count unknown. An empty input has zero entries.

Each entry includes `year`, `source` and `target` (each has `tracker` and `group_id`), `found_by_tier` (1–5 when known), `notes`, `reason_code` and `result`. A null target means there was no search answer. A target with a null group ID means the search found no matching group.

| `result` | What Oatgrass concluded |
| --- | --- |
| `candidate` | At least one candidate remains. Use `candidates[]` for `url`, `priority` and `torrent_id`. A group link has a null torrent ID. |
| `possible candidate` | A title or size needs a manual check. This alone adds no candidate link. |
| `size match` | Only the largest sizes were compared and they agree. |
| `duplicate` | The compared source torrents matched within the size tolerance. This cannot establish that two files are identical. |
| `filtered` | Depth, policy or an available lossless copy excluded the remaining differences. |
| `not found` | No target match and no eligible candidate link. |
| `skipped` | The target was never searched. |
| `error` | The album could not be fully processed. |

Entry reason codes include `policy`, `placeholder`, `missing_group`, `missing_source_id`, `no_eligible_torrents`, `uncertain_title`, `uncertain_size`, `entry_failed`, `run_ended` and `unfinished`.

- `comparison.scope` is `none`, `search` (no match), `group` or `editions`. `fallback` flags a failed edition comparison. A hit records `largest_size` (`equal`, `different`, `unknown`), `source_max_bytes` and `target_max_bytes` as used by the search, `title_check` (`accepted`, `uncertain`, `resolved_by_size`), `other_credit` for a match under a different artist credit, and any Discogs `artist_variant`.
- `torrents[]` lists source torrents. `target_details` holds the returned `artist`, `album`, `year` and `torrents[]`, including unpaired editions. A group check may have only a partial list. Both lists use `torrent_id`, `edition_id` when available, `edition` (`year`, `title`, `label`, `catalogue`), `media`, `format`, `encoding` and `size_bytes`.
- For edition comparisons, `comparison.matches[]` pairs lists of torrent IDs (`source_ids` and `target_ids`) even when edition IDs are missing. An empty target list means no paired edition. `confidence` is a score, up to 150 with size bonuses. `contributions` gives the points for year, title, catalog, label and size bonus. `media_warning` flags conflicting media.
- A source torrent's `status` can be `candidate`, `on target`, `uncertain`, `not needed`, `beyond depth`, `suppressed by policy` or null if unevaluated. Read `target_id` and `size_match` (`exact`, `close` within 0.1%, `different`, `unknown`) for each comparison. The `reason_code` identifies a `paired` or `other_edition` match, `lossless_available` or a policy exclusion (`excluded_non_flac`, `excluded_media`, `excluded_vinyl_not_24bit`, `duplicate_vinyl_24bit` or `suppressed`). `reason` gives the explanation. Where applicable, `level` is `group`, `media`, `edition` or `encoding`. The `found` and `policy` values in `priority_parts` add up to `priority`.

The summary has nonzero album counts by `results`, the final `candidates` (URL and priority), `entries_failed`, `comparisons_failed` and any `policy` totals (`promoted`, `demoted`, `excluded_by_policy`, `duplicate_24bit_vinyl` and `suppressed_total`). Count albums and candidate links separately.

### Forage files

`output/search-0001.jsonl` starts with `trackers[]` and the options `min_confidence` and `max_tiers`. Each entry gives the first input `line` (starting at 1), cleaned `label`, any `warnings` and one object per tracker in `trackers[]`.

- Each object has `tracker`, `found` (true for any reported hit, false for a search with no reported hits, null if unsearched), any `not_searched` explanation and `findings[]`. A tracker that stopped can have no findings.
- Each finding describes the requested `album` or one volume (`is_volume`). Its `result` is `found`, `not found` or `not searched`. Inspect `tiers_tried`, `tier_limit_reached` and `unsearched` (volumes left out by the limit) before interpreting a miss.
- `best` gives the highest reported confidence. Each reported match in `hits[]` has `group_id`, `url`, `artist`, `album`, `year`, `confidence` (0–100) and the search `tier`.

The summary counts written `entries` and `warnings`. Each item in `trackers[]` gives its `name`, how many items it `answered` and why it `stopped`, if applicable. A tracker failure makes the run `failed` even if the others finished.

For example, these commands list scan candidates and forage hits with their scores.

```sh
jq -r 'select(.type=="entry") | .artist as $a | .album as $b | .candidates[] | [$a,$b,.priority,.url] | @tsv' output/run12.jsonl
jq -r 'select(.type=="entry") | .line as $n | .trackers[] | .tracker as $t | .findings[].hits[] | [$n,$t,.confidence,.url] | @tsv' output/search-0001.jsonl
```
