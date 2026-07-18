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
- If **Serato or Engine** libraries are present, their crates reference files *anywhere*
  on the drive — so in-place moves are disabled entirely. Use `--dest` to copy-organize
  (breaks nothing), or `--force-dj-db` if you truly want to orphan the crates.

## Safety model

- Dry run is the **default** — nothing moves without `--apply`.
- Nothing is ever deleted, period. Undo removes a *copy* it made only if the file
  is byte-for-byte unchanged since.
- Every move is journaled to `djsort_log.json` on the drive itself using
  **drive-relative paths** (survives the stick being remounted under a new name)
  with size checks on every reversal; `djsort undo` reverses the last session,
  and a partial undo keeps the journal so you can fix the problem and retry.
- A lock file stops two djsorts from fighting over one drive, targets are
  re-checked at move time so nothing is ever overwritten, and the journal is
  flushed incrementally during long runs.

## Tests

`python3 test_djsort.py` — 34 regression tests born from an adversarial
review pass (mount renames, hostile journals, Serato sticks, partial undos,
clobber races, corrupt logs, `50 Cent` filenames, Traktor Open Key tags…).

## Install

```bash
pip3 install mutagen                # only dependency
ln -s ~/Projects/djsort/djsort.py /usr/local/bin/djsort   # or add an alias
```

Requires macOS + Python 3.9+. BPM/key sorting uses existing tags (no audio
analysis — run your tracks through Rekordbox/Mixed In Key first if you need them).
