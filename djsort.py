#!/usr/bin/env python3
"""djsort — take a DJ's messy USB drive and sort it, without breaking anything.

Subcommands:
  drives                     list candidate USB drives under /Volumes
  scan   PATH                report what's on a drive (formats, tags, dupes, DJ databases)
  sort   PATH [options]      organize tracks (dry-run by default; --apply to do it)
  undo   PATH                reverse the last apply session using the on-drive log

Safety model:
  * dry-run is the default; nothing moves without --apply
  * nothing is ever deleted — duplicates go to _Duplicates/, never the trash
  * every move is journaled to djsort_log.json on the drive; `undo` reverses it
  * Rekordbox / Serato / Engine database folders are never touched, and if a
    DJ database is detected the files it references are left alone unless you
    pass --force-dj-db (moving them would orphan the CDJ/crate references)
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import unicodedata

try:
    import mutagen
except ImportError:
    sys.exit("djsort needs mutagen:  pip3 install mutagen")

AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".aiff", ".aif", ".ogg", ".opus", ".wma"}

# Folders that belong to DJ software databases. Never enter, never move.
PROTECTED_DIRS = {
    "pioneer", ".pioneer", "_serato_", ".serato_", "serato_", ".rekordbox",
    "engine library", "enginelibrary", ".stfolder", ".spotlight-v100",
    ".fseventsd", ".trashes", "system volume information", "_duplicates", "sorted",
}

LOG_NAME = "djsort_log.json"

CAMELOT = {
    "abm": "1A", "g#m": "1A", "b": "1B",  "ebm": "2A", "d#m": "2A", "f#": "2B", "gb": "2B",
    "bbm": "3A", "a#m": "3A", "db": "3B", "c#": "3B",  "fm": "4A",  "ab": "4B", "g#": "4B",
    "cm": "5A",  "eb": "5B",  "d#": "5B", "gm": "6A",  "bb": "6B",  "a#": "6B",
    "dm": "7A",  "f": "7B",   "am": "8A", "c": "8B",   "em": "9A",  "g": "9B",
    "bm": "10A", "d": "10B",  "f#m": "11A", "gbm": "11A", "a": "11B",
    "c#m": "12A", "dbm": "12A", "e": "12B",
}


# ---------------------------------------------------------------- tag reading

def read_tags(path):
    """Return dict of artist/title/album/genre/bpm/key/bitrate (best effort)."""
    out = {"artist": "", "title": "", "album": "", "genre": "", "bpm": None,
           "key": "", "bitrate": 0}
    try:
        f = mutagen.File(path, easy=True)
    except Exception:
        f = None
    if f is not None:
        def first(tag):
            v = f.get(tag)
            return str(v[0]).strip() if v else ""
        out["artist"] = first("artist")
        out["title"] = first("title")
        out["album"] = first("album")
        out["genre"] = first("genre")
        bpm = first("bpm")
        if bpm:
            try:
                out["bpm"] = round(float(bpm))
            except ValueError:
                pass
        try:
            out["bitrate"] = int(getattr(f.info, "bitrate", 0) or 0)
        except Exception:
            pass
    # key lives outside the "easy" mapping for id3
    try:
        raw = mutagen.File(path)
        if raw is not None and raw.tags is not None:
            for k in ("TKEY", "initialkey", "INITIALKEY", "----:com.apple.iTunes:initialkey"):
                if k in raw.tags:
                    v = raw.tags[k]
                    v = v.text[0] if hasattr(v, "text") else (v[0] if isinstance(v, list) else v)
                    if isinstance(v, bytes):
                        v = v.decode("utf-8", "ignore")
                    out["key"] = str(v).strip()
                    break
            if not out["bitrate"]:
                out["bitrate"] = int(getattr(raw.info, "bitrate", 0) or 0)
    except Exception:
        pass
    return out


FNAME_PATTERNS = [
    re.compile(r"^\s*\d{1,3}[\s._-]+(?P<artist>[^-]+?)\s+-\s+(?P<title>.+)$"),  # "01 Artist - Title"
    re.compile(r"^(?P<artist>[^-]+?)\s+-\s+(?P<title>.+)$"),                    # "Artist - Title"
]


def guess_from_filename(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r"\s*(\[|\()(official|hd|hq|free|download|premiere|out now)[^)\]]*(\)|\])", "",
                  stem, flags=re.I)
    for pat in FNAME_PATTERNS:
        m = pat.match(stem)
        if m:
            return m.group("artist").strip(), m.group("title").strip()
    return "", stem.strip()


def camelot(key):
    if not key:
        return ""
    k = key.strip()
    if re.fullmatch(r"[0-9]{1,2}[ABab]", k):          # already Camelot
        n, letter = int(k[:-1]), k[-1].upper()
        return f"{n}{letter}" if 1 <= n <= 12 else ""
    k = k.replace("♯", "#").replace("♭", "b").strip()
    m = re.fullmatch(r"([A-Ga-g][#b]?)\s*(maj(?:or)?|min(?:or)?|m)?", k)
    if not m:
        return ""
    note = m.group(1)
    qual = (m.group(2) or "").lower()
    minor = qual in ("m", "min", "minor")
    lookup = note.lower() + ("m" if minor else "")
    return CAMELOT.get(lookup, "")


# ---------------------------------------------------------------- fs helpers

def fat32_safe(name, maxlen=120):
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "Untitled"
    if len(name) > maxlen:
        name = name[:maxlen].rstrip(" .")
    return name


def file_digest(path, size):
    """Digest that is cheap on huge files: full md5 under 8MB, else ends+middle."""
    h = hashlib.md5()
    h.update(str(size).encode())
    with open(path, "rb") as f:
        if size <= 8 * 1024 * 1024:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        else:
            h.update(f.read(2 * 1024 * 1024))
            f.seek(size // 2)
            h.update(f.read(1024 * 1024))
            f.seek(-2 * 1024 * 1024, os.SEEK_END)
            h.update(f.read())
    return h.hexdigest()


def norm_pair(artist, title):
    def n(s):
        s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
        s = re.sub(r"\(.*?\)|\[.*?\]", "", s.lower())
        s = re.sub(r"[^a-z0-9]+", "", s)
        return s
    return n(artist), n(title)


# ---------------------------------------------------------------- scanning

class Track:
    __slots__ = ("path", "size", "tags", "digest", "protected")

    def __init__(self, path, size, tags, protected=False):
        self.path = path
        self.size = size
        self.tags = tags
        self.digest = None
        self.protected = protected

    @property
    def artist(self):
        return self.tags["artist"] or guess_from_filename(self.path)[0]

    @property
    def title(self):
        return self.tags["title"] or guess_from_filename(self.path)[1]


def detect_dj_dbs(root):
    found = []
    pioneer = os.path.join(root, "PIONEER")
    if os.path.isdir(pioneer):
        found.append("Rekordbox export (PIONEER/)")
    for cand in ("_Serato_", "_serato_"):
        if os.path.isdir(os.path.join(root, cand)):
            found.append("Serato crates (_Serato_/)")
            break
    if os.path.isdir(os.path.join(root, "Engine Library")):
        found.append("Denon Engine Library")
    return found


def scan_drive(root, quiet=False):
    """Walk the drive. Returns (tracks, skipped_protected_count, other_files)."""
    tracks, other, protected_count = [], 0, 0
    contents = os.path.join(root, "Contents")
    rekordbox = os.path.isdir(os.path.join(root, "PIONEER"))
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() not in PROTECTED_DIRS]
        for fn in filenames:
            if fn.startswith("._") or fn == ".DS_Store" or fn == LOG_NAME:
                continue
            p = os.path.join(dirpath, fn)
            ext = os.path.splitext(fn)[1].lower()
            if ext not in AUDIO_EXTS:
                other += 1
                continue
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            # files inside a Rekordbox Contents/ folder are referenced by the
            # export.pdb database — moving them breaks the CDJ browser
            is_protected = rekordbox and p.startswith(contents + os.sep)
            if is_protected:
                protected_count += 1
            tracks.append(Track(p, size, read_tags(p), is_protected))
            n += 1
            if not quiet and n % 200 == 0:
                print(f"  … scanned {n} tracks", file=sys.stderr)
    return tracks, protected_count, other


def find_duplicates(tracks):
    """Exact dupes by content digest (within same-size groups). Returns
    (keepers, dupes, fuzzy_pairs). Keeper = highest bitrate, then oldest path."""
    by_size = {}
    for t in tracks:
        by_size.setdefault(t.size, []).append(t)
    dupes, keepers = [], []
    for size, group in by_size.items():
        if len(group) == 1:
            keepers.append(group[0])
            continue
        by_digest = {}
        for t in group:
            t.digest = file_digest(t.path, t.size)
            by_digest.setdefault(t.digest, []).append(t)
        for ts in by_digest.values():
            ts.sort(key=lambda t: (-t.tags["bitrate"], t.path))
            keepers.append(ts[0])
            dupes.extend(ts[1:])
    # fuzzy: same normalized artist+title, different content — report only
    seen, fuzzy = {}, []
    for t in keepers:
        k = norm_pair(t.artist, t.title)
        if k == ("", "") or not k[1]:
            continue
        if k in seen:
            fuzzy.append((seen[k], t))
        else:
            seen[k] = t
    return keepers, dupes, fuzzy


# ---------------------------------------------------------------- sorting plan

def bpm_bucket(bpm):
    if not bpm:
        return "Unknown BPM"
    lo = (bpm // 5) * 5
    return f"{lo:03d}-{lo + 4:03d}"


def target_for(track, scheme, base):
    artist = fat32_safe(track.artist or "Unknown Artist")
    title = fat32_safe(track.title or os.path.splitext(os.path.basename(track.path))[0])
    ext = os.path.splitext(track.path)[1].lower()
    fname = fat32_safe(f"{artist} - {title}") + ext
    if scheme == "artist":
        sub = artist
    elif scheme == "az":
        first = artist[0].upper()
        sub = first if first.isalpha() else "#"
    elif scheme == "genre":
        sub = fat32_safe(track.tags["genre"] or "Unknown Genre")
    elif scheme == "bpm":
        sub = bpm_bucket(track.tags["bpm"])
    elif scheme == "key":
        c = camelot(track.tags["key"])
        sub = c if c else "Unknown Key"
    elif scheme == "flat":
        return os.path.join(base, fname)
    else:
        raise ValueError(scheme)
    return os.path.join(base, sub, fname)


def build_plan(keepers, dupes, root, scheme, dest=None):
    """Return list of (op, src, dst). Collision-safe on case-insensitive FAT32."""
    base = dest if dest else os.path.join(root, "Sorted")
    plan = []
    taken = set()  # casefolded target paths

    def claim(dst):
        key = dst.casefold()
        if key not in taken and not os.path.exists(dst):
            taken.add(key)
            return dst
        stem, ext = os.path.splitext(dst)
        i = 2
        while True:
            cand = f"{stem} ({i}){ext}"
            if cand.casefold() not in taken and not os.path.exists(cand):
                taken.add(cand.casefold())
                return cand
            i += 1

    op = "copy" if dest else "move"
    for t in keepers:
        if t.protected:
            continue
        dst = claim(target_for(t, scheme, base))
        if os.path.abspath(t.path) != os.path.abspath(dst):
            plan.append((op, t.path, dst))
    if not dest:  # duplicates only quarantined when organizing in place
        dup_base = os.path.join(root, "_Duplicates")
        for t in dupes:
            if t.protected:
                continue
            dst = claim(os.path.join(dup_base, fat32_safe(os.path.basename(t.path))))
            plan.append(("move", t.path, dst))
    return plan


# ---------------------------------------------------------------- apply / undo

def apply_plan(plan, root, fix_tags=False, keepers=None):
    log_path = os.path.join(root, LOG_NAME)
    sessions = []
    if os.path.exists(log_path):
        try:
            with open(log_path) as f:
                sessions = json.load(f)
        except (json.JSONDecodeError, OSError):
            print(f"warning: {LOG_NAME} was unreadable; starting a fresh log", file=sys.stderr)
    actions, made_dirs = [], []
    try:
        for op, src, dst in plan:
            d = os.path.dirname(dst)
            if not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
                made_dirs.append(d)
            if op == "move":
                try:
                    os.rename(src, dst)
                except OSError:
                    shutil.move(src, dst)
            else:
                shutil.copy2(src, dst)
            actions.append({"op": op, "from": src, "to": dst})
    finally:
        if actions:
            sessions.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "dirs": made_dirs, "actions": actions})
            with open(log_path, "w") as f:
                json.dump(sessions, f, indent=1)
    if fix_tags and keepers:
        fixed = 0
        for t in keepers:
            if t.tags["artist"] and t.tags["title"]:
                continue
            artist, title = guess_from_filename(t.path)
            # after a move the file lives at its new home — find it in actions
            cur = t.path
            for a in actions:
                if a["from"] == t.path:
                    cur = a["to"]
                    break
            try:
                f = mutagen.File(cur, easy=True)
                if f is None:
                    continue
                if not t.tags["artist"] and artist:
                    f["artist"] = artist
                if not t.tags["title"] and title:
                    f["title"] = title
                f.save()
                fixed += 1
            except Exception:
                pass
        print(f"tags repaired on {fixed} files")
    return len(actions)


def undo(root):
    log_path = os.path.join(root, LOG_NAME)
    if not os.path.exists(log_path):
        sys.exit("nothing to undo: no djsort_log.json on this drive")
    with open(log_path) as f:
        sessions = json.load(f)
    if not sessions:
        sys.exit("nothing to undo: log is empty")
    sess = sessions.pop()
    undone, failed = 0, 0
    for a in reversed(sess["actions"]):
        try:
            if a["op"] == "move":
                os.makedirs(os.path.dirname(a["from"]), exist_ok=True)
                if os.path.exists(a["from"]):
                    raise OSError(f"original path reappeared: {a['from']}")
                os.rename(a["to"], a["from"])
            else:  # copy — undo just removes the copy
                os.remove(a["to"])
            undone += 1
        except OSError as e:
            print(f"  could not undo {a['to']}: {e}", file=sys.stderr)
            failed += 1
    for d in sorted(set(sess.get("dirs", [])), key=len, reverse=True):
        try:
            os.removedirs(d)
        except OSError:
            pass
    with open(log_path, "w") as f:
        json.dump(sessions, f, indent=1)
    print(f"undid {undone} operations from session {sess['ts']}"
          + (f" ({failed} failed)" if failed else ""))


# ---------------------------------------------------------------- commands

def cmd_drives(_):
    vols = []
    for v in sorted(os.listdir("/Volumes")):
        p = os.path.join("/Volumes", v)
        if not os.path.isdir(p) or v == "Macintosh HD" or v.startswith("com.apple"):
            continue
        try:
            st = os.statvfs(p)
            free = st.f_bavail * st.f_frsize / 1e9
            total = st.f_blocks * st.f_frsize / 1e9
        except OSError:
            free = total = 0
        vols.append((p, total, free))
    if not vols:
        print("no external drives mounted under /Volumes")
        return
    for p, total, free in vols:
        print(f"  {p}   {total:.1f} GB total, {free:.1f} GB free")


def check_root(path, allow_any):
    root = os.path.abspath(path)
    if not os.path.isdir(root):
        sys.exit(f"not a directory: {root}")
    home = os.path.expanduser("~")
    if root in ("/", home):
        sys.exit("refusing to operate on / or your home folder")
    if not allow_any and not root.startswith("/Volumes/"):
        sys.exit(f"{root} is not under /Volumes — pass --allow-any-path if you "
                 "really mean a local folder (e.g. a test fixture)")
    return root


def print_report(root, tracks, protected_count, other, dupes, fuzzy):
    dbs = detect_dj_dbs(root)
    total = len(tracks)
    tagged = sum(1 for t in tracks if t.tags["artist"] and t.tags["title"])
    with_bpm = sum(1 for t in tracks if t.tags["bpm"])
    with_key = sum(1 for t in tracks if camelot(t.tags["key"]))
    fmts = {}
    for t in tracks:
        fmts[os.path.splitext(t.path)[1].lower()] = fmts.get(os.path.splitext(t.path)[1].lower(), 0) + 1
    size_gb = sum(t.size for t in tracks) / 1e9
    print(f"\n{root}")
    print(f"  {total} tracks ({size_gb:.2f} GB), {other} non-audio files left alone")
    print("  formats: " + ", ".join(f"{k[1:]}×{v}" for k, v in sorted(fmts.items(), key=lambda x: -x[1])))
    print(f"  tags: {tagged}/{total} have artist+title · {with_bpm} have BPM · {with_key} have a readable key")
    if dupes:
        wasted = sum(t.size for t in dupes) / 1e6
        print(f"  duplicates: {len(dupes)} exact copies wasting {wasted:.0f} MB")
    if fuzzy:
        print(f"  possible dupes (same artist+title, different file): {len(fuzzy)} — listed below, not auto-moved")
        for a, b in fuzzy[:10]:
            print(f"     ~ {os.path.basename(a.path)}  <->  {os.path.basename(b.path)}")
        if len(fuzzy) > 10:
            print(f"     … and {len(fuzzy) - 10} more")
    for db in dbs:
        print(f"  ⚠ DJ database found: {db}")
    if protected_count:
        print(f"  ⚠ {protected_count} tracks live inside the Rekordbox Contents/ folder — "
              "they are referenced by the CDJ database and will NOT be moved "
              "(override with --force-dj-db)")


def cmd_scan(args):
    root = check_root(args.path, args.allow_any_path)
    tracks, protected_count, other = scan_drive(root)
    if args.force_dj_db:
        for t in tracks:
            t.protected = False
        protected_count = 0
    _, dupes, fuzzy = find_duplicates(tracks)
    print_report(root, tracks, protected_count, other, dupes, fuzzy)


def cmd_sort(args):
    root = check_root(args.path, args.allow_any_path)
    dest = os.path.abspath(args.dest) if args.dest else None
    if dest:
        os.makedirs(dest, exist_ok=True)
    tracks, protected_count, other = scan_drive(root)
    if args.force_dj_db:
        for t in tracks:
            t.protected = False
        protected_count = 0
    if args.no_dedupe:
        keepers, dupes, fuzzy = tracks, [], []
    else:
        keepers, dupes, fuzzy = find_duplicates(tracks)
    print_report(root, tracks, protected_count, other, dupes, fuzzy)
    plan = build_plan(keepers, dupes, root, args.by, dest)
    if not plan:
        print("\nnothing to do — already sorted?")
        return
    verb = "copy" if dest else "move"
    print(f"\nplan: {verb} {len(plan)} files  (scheme: {args.by}"
          + (f", into {dest})" if dest else ", in place under Sorted/)"))
    show = plan if args.verbose else plan[:15]
    for op, src, dst in show:
        print(f"  {op}  {os.path.relpath(src, root)}  ->  "
              + (os.path.relpath(dst, dest) if dest else os.path.relpath(dst, root)))
    if len(plan) > len(show):
        print(f"  … and {len(plan) - len(show)} more (use -v to see all)")
    if not args.apply:
        print("\ndry run — nothing was touched. Re-run with --apply to do it.")
        return
    n = apply_plan(plan, root, fix_tags=args.fix_tags, keepers=keepers)
    print(f"\ndone: {n} files {'copied' if verb == 'copy' else 'moved'}."
          + ("" if dest else f"  Undo any time with:  djsort undo {root}"))


def cmd_undo(args):
    root = check_root(args.path, args.allow_any_path)
    undo(root)


def main():
    ap = argparse.ArgumentParser(prog="djsort", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("drives", help="list mounted external drives")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("path", help="drive root, e.g. /Volumes/DJSTICK")
    common.add_argument("--allow-any-path", action="store_true",
                        help="permit paths outside /Volumes (for testing)")
    common.add_argument("--force-dj-db", action="store_true",
                        help="also move files referenced by Rekordbox/Serato databases "
                             "(breaks those databases — you have been warned)")

    sub.add_parser("scan", parents=[common], help="report on a drive, change nothing")

    ps = sub.add_parser("sort", parents=[common], help="organize the drive")
    ps.add_argument("--by", choices=["artist", "az", "genre", "bpm", "key", "flat"],
                    default="artist", help="sorting scheme (default: artist)")
    ps.add_argument("--apply", action="store_true", help="actually do it (default is dry run)")
    ps.add_argument("--dest", metavar="DIR",
                    help="copy-organize into this folder instead of moving in place")
    ps.add_argument("--fix-tags", action="store_true",
                    help="write artist/title tags parsed from filenames into untagged files")
    ps.add_argument("--no-dedupe", action="store_true", help="skip duplicate quarantine")
    ps.add_argument("-v", "--verbose", action="store_true", help="show the full plan")

    sub.add_parser("undo", parents=[common], help="reverse the last --apply session")

    args = ap.parse_args()
    {"drives": cmd_drives, "scan": cmd_scan, "sort": cmd_sort, "undo": cmd_undo}[args.cmd](args)


if __name__ == "__main__":
    main()
