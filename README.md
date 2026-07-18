# djsort

Take a DJ's messy USB drive and sort it — without breaking anything.

```
djsort drives                          # list plugged-in USB drives
djsort scan  /Volumes/DJSTICK          # report: formats, tags, dupes, DJ databases
djsort sort  /Volumes/DJSTICK          # dry run — shows the plan, touches nothing
djsort sort  /Volumes/DJSTICK --apply  # actually do it
djsort undo  /Volumes/DJSTICK          # reverse the last apply, any time
```

## What it does

- **Sorts every track** into a clean `Sorted/` tree on the stick — pick the scheme:
  - `--by artist` (default) — `Sorted/Chris Lake/Chris Lake - Turn Off The Lights.mp3`
  - `--by az` — A–Z letter folders
  - `--by genre` — from the genre tag
  - `--by bpm` — 5-BPM buckets (`125-129/`), from the BPM tag
  - `--by key` — Camelot wheel folders (`8A/`), converts musical keys (F#m → 11A)
  - `--by flat` — one folder, clean `Artist - Title.ext` names
- **Dedupes**: exact copies (content hash) are quarantined to `_Duplicates/` — never
  deleted. Near-dupes (same artist+title, different file) are only *reported*.
- **Repairs tags**: `--fix-tags` writes artist/title parsed from `Artist - Title`
  filenames into untagged files.
- **Ingest mode**: `--dest ~/DJ_Library` *copies* into a master library instead of
  moving anything on the stick.
- **Cleans names**: FAT32-safe, slash-proof (`AC/DC` → `AC-DC`), length-capped,
  case-collision-aware.

## What it refuses to break (the DJ part)

- Never enters `PIONEER/`, `_Serato_/`, `Engine Library/`, or other database folders.
- If the stick is a **Rekordbox export**, tracks inside `Contents/` are referenced by
  the CDJ database — djsort leaves them alone (override: `--force-dj-db`).
- Detects Serato / Engine libraries and warns before you orphan crate references.

## Safety model

- Dry run is the **default** — nothing moves without `--apply`.
- Nothing is ever deleted, period.
- Every move is journaled to `djsort_log.json` on the drive itself;
  `djsort undo` reverses the last session (repeat to walk further back).

## Install

```bash
pip3 install mutagen                # only dependency
ln -s ~/Projects/djsort/djsort.py /usr/local/bin/djsort   # or add an alias
```

Requires macOS + Python 3.9+. BPM/key sorting uses existing tags (no audio
analysis — run your tracks through Rekordbox/Mixed In Key first if you need them).
