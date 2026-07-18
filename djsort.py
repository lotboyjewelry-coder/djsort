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
  * every move is journaled (drive-relative paths) to djsort_log.json on the
    drive; `undo` replays it in reverse, verifying sizes, and a partial undo
    keeps the journal so it can be retried
  * a lock file prevents two djsorts from fighting over one drive
  * DJ databases are respected: Rekordbox Contents/ tracks are never moved,
    and if Serato / Engine libraries are present (their crates reference files
    ANYWHERE on the drive by path) in-place moves require --force-dj-db —
    use --dest to copy-organize instead, which breaks nothing
  * --fix-tags rewrites tags inside files; tag edits are NOT journaled/undoable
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

# Folders that belong to DJ software or the OS. Never enter, never move.
# (djsort's own Sorted/ output is deliberately NOT here, so re-sorting works.)
PROTECTED_DIRS = {
    "pioneer", ".pioneer", "_serato_", ".serato_", "serato_", ".rekordbox",
    "engine library", "enginelibrary", ".stfolder", ".spotlight-v100",
    ".fseventsd", ".trashes", "system volume information", "_duplicates",
}

LOG_NAME = "djsort_log.json"
LOCK_NAME = ".djsort.lock"
JOURNAL_FLUSH_EVERY = 25
FULL_HASH_LIMIT = 64 * 1024 * 1024  # full-content hash below this size

CAMELOT = {
    "abm": "1A", "g#m": "1A", "b": "1B",  "ebm": "2A", "d#m": "2A", "f#": "2B", "gb": "2B",
    "bbm": "3A", "a#m": "3A", "db": "3B", "c#": "3B",  "fm": "4A",  "ab": "4B", "g#": "4B",
    "cm": "5A",  "eb": "5B",  "d#": "5B", "gm": "6A",  "bb": "6B",  "a#": "6B",
    "dm": "7A",  "f": "7B",   "am": "8A", "c": "8B",   "em": "9A",  "g": "9B",
    "bm": "10A", "d": "10B",  "f#m": "11A", "gbm": "11A", "a": "11B",
    "c#m": "12A", "dbm": "12A", "e": "12B",
}

TRANSLIT = str.maketrans({"Ø": "O", "ø": "o", "Æ": "A", "æ": "a", "Ł": "L", "ł": "l",
                          "Đ": "D", "đ": "d", "Þ": "T", "þ": "t", "ß": "s"})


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


# "Artist - Title" split: separator must be space-hyphen-space, so hyphenated
# artists (Run-DMC, A-Trak) and digit artists (50 Cent) survive.
SPLIT_PAT = re.compile(r"^(?P<artist>.+?)\s+-\s+(?P<title>.+)$")
# leading track numbers we strip: "01.", "03_", "05-", "01 - ", or zero-padded "07 "
TRACKNO_PAT = re.compile(r"^(?:\d{1,2}[._]\s*|\d{1,2}\s+-\s+|0\d\s+)")
JUNK_PAT = re.compile(r"\s*(\[|\()(official|hd|hq|free|download|premiere|out now)[^)\]]*(\)|\])",
                      re.I)


def guess_from_filename(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = JUNK_PAT.sub("", stem)
    stem = TRACKNO_PAT.sub("", stem).strip()
    m = SPLIT_PAT.match(stem)
    if m:
        return m.group("artist").strip(), m.group("title").strip()
    return "", stem.strip()


def camelot(key):
    """Normalize a key tag to Camelot: accepts 8A/08A, Open Key (8m/8d), F#m, 'A Minor'."""
    if not key:
        return ""
    k = key.strip()
    m = re.fullmatch(r"0?(\d{1,2})\s*([ABab])", k)          # Camelot, maybe zero-padded
    if m:
        n = int(m.group(1))
        return f"{n}{m.group(2).upper()}" if 1 <= n <= 12 else ""
    m = re.fullmatch(r"0?(\d{1,2})\s*([dmDM])", k)          # Traktor Open Key
    if m:
        n = int(m.group(1))
        if 1 <= n <= 12:
            return f"{((n + 6) % 12) + 1}{'B' if m.group(2).lower() == 'd' else 'A'}"
        return ""
    k = k.replace("♯", "#").replace("♭", "b").strip()
    m = re.fullmatch(r"([A-Ga-g][#b]?)\s*(maj(?:or)?|min(?:or)?|m)?", k, re.I)
    if not m:
        return ""
    qual = (m.group(2) or "").lower()
    minor = qual in ("m", "min", "minor")
    return CAMELOT.get(m.group(1).lower() + ("m" if minor else ""), "")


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
    """Full md5 below FULL_HASH_LIMIT (covers essentially all audio files);
    sampled ends+middle above that."""
    h = hashlib.md5()
    h.update(str(size).encode())
    with open(path, "rb") as f:
        if size <= FULL_HASH_LIMIT:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        else:
            h.update(f.read(4 * 1024 * 1024))
            f.seek(size // 2)
            h.update(f.read(2 * 1024 * 1024))
            f.seek(-4 * 1024 * 1024, os.SEEK_END)
            h.update(f.read())
    return h.hexdigest()


def norm_pair(artist, title):
    def n(s):
        s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
        s = re.sub(r"\(.*?\)|\[.*?\]", "", s.lower())
        s = re.sub(r"[^a-z0-9]+", "", s)
        return s
    return n(artist), n(title)


def rel(root, path):
    return os.path.relpath(path, root).replace(os.sep, "/")


def resolve_in(root, relpath):
    """Resolve a journal relpath against root; refuse anything that escapes it."""
    if os.path.isabs(relpath):
        raise ValueError(f"journal contains absolute path: {relpath}")
    p = os.path.normpath(os.path.join(root, relpath))
    root_norm = os.path.normpath(root)
    if p != root_norm and not p.startswith(root_norm + os.sep):
        raise ValueError(f"journal path escapes the drive: {relpath}")
    return p


class DriveLock:
    def __init__(self, root):
        self.path = os.path.join(root, LOCK_NAME)
        self.fd = None

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(self.fd, f"pid {os.getpid()} {time.strftime('%F %T')}\n".encode())
        except FileExistsError:
            sys.exit(f"another djsort seems to be working on this drive "
                     f"({self.path} exists). If that's wrong, delete the lock file.")
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
        try:
            os.remove(self.path)
        except OSError:
            pass


def makedirs_tracked(d, made):
    """mkdir -p that records every level it actually creates (for exact undo)."""
    missing = []
    cur = d
    while cur and not os.path.isdir(cur):
        missing.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    os.makedirs(d, exist_ok=True)
    made.extend(reversed(missing))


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
    """Return (list of db descriptions, whole_drive_referenced)."""
    found, whole = [], False
    try:
        names = {n.casefold() for n in os.listdir(root)}
    except OSError:
        names = set()
    if "pioneer" in names:
        found.append("Rekordbox export (PIONEER/)")
    if "_serato_" in names:
        found.append("Serato crates (_Serato_/)")
        whole = True
    if "engine library" in names:
        found.append("Denon Engine Library")
        whole = True
    return found, whole


def scan_drive(root, force_dj_db=False, quiet=False):
    """Walk the drive. Returns (tracks, protected_count, other, dbs, whole_db)."""
    tracks, other, protected_count = [], 0, 0
    dbs, whole_db = detect_dj_dbs(root)
    rekordbox = any("Rekordbox" in d for d in dbs)
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.casefold() not in PROTECTED_DIRS]
        rel_dir = os.path.relpath(dirpath, root)
        top = rel_dir.split(os.sep)[0].casefold() if rel_dir != "." else ""
        in_contents = rekordbox and top == "contents"
        for fn in filenames:
            if fn.startswith("._") or fn in (".DS_Store", LOG_NAME, LOCK_NAME):
                continue
            p = os.path.join(dirpath, fn)
            if os.path.islink(p):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext not in AUDIO_EXTS:
                other += 1
                continue
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            # Rekordbox Contents/ files are referenced by export.pdb; when a
            # Serato/Engine library exists its crates can reference ANY path
            # on the drive, so everything is hands-off for in-place moves.
            is_protected = (in_contents or whole_db) and not force_dj_db
            if is_protected:
                protected_count += 1
            tracks.append(Track(p, size, read_tags(p), is_protected))
            n += 1
            if not quiet and n % 200 == 0:
                print(f"  … scanned {n} tracks", file=sys.stderr)
    return tracks, protected_count, other, dbs, whole_db


def find_duplicates(tracks):
    """Exact dupes by content digest (within same-size groups). Returns
    (keepers, dupes, fuzzy_pairs). Keeper = highest bitrate, then first path
    in sort order."""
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


def az_letter(artist):
    a = unicodedata.normalize("NFKD", artist.translate(TRANSLIT))
    for ch in a:
        if ch.isspace() or unicodedata.combining(ch):
            continue
        if ch.isascii() and ch.isalpha():
            return ch.upper()
        return "#"          # first real character is a digit/symbol
    return "#"


class Planner:
    """Builds a collision-safe plan; canonicalizes artist-folder casing."""

    def __init__(self, base):
        self.base = base
        self.taken = set()        # casefolded target paths
        self.folder_case = {}     # casefolded folder name -> chosen display case

    def canon(self, folder):
        return self.folder_case.setdefault(folder.casefold(), folder)

    def claim(self, dst):
        key = dst.casefold()
        if key not in self.taken and not os.path.exists(dst):
            self.taken.add(key)
            return dst
        stem, ext = os.path.splitext(dst)
        i = 2
        while True:
            cand = f"{stem} ({i}){ext}"
            if cand.casefold() not in self.taken and not os.path.exists(cand):
                self.taken.add(cand.casefold())
                return cand
            i += 1


def target_for(track, scheme, planner):
    artist = fat32_safe(track.artist or "Unknown Artist")
    title = fat32_safe(track.title or os.path.splitext(os.path.basename(track.path))[0])
    ext = os.path.splitext(track.path)[1].lower()
    fname = fat32_safe(f"{artist} - {title}") + ext
    if scheme == "artist":
        sub = planner.canon(artist)
    elif scheme == "az":
        sub = az_letter(artist)
    elif scheme == "genre":
        sub = planner.canon(fat32_safe(track.tags["genre"] or "Unknown Genre"))
    elif scheme == "bpm":
        sub = bpm_bucket(track.tags["bpm"])
    elif scheme == "key":
        c = camelot(track.tags["key"])
        sub = c if c else "Unknown Key"
    elif scheme == "flat":
        return os.path.join(planner.base, fname)
    else:
        raise ValueError(scheme)
    return os.path.join(planner.base, sub, fname)


def build_plan(keepers, dupes, root, scheme, dest=None):
    """Return (plan, skipped_existing). plan = list of (op, src, dst).
    In --dest mode, files already present at the target with identical content
    are skipped, so re-ingesting the same stick is a no-op."""
    base = dest if dest else os.path.join(root, "Sorted")
    planner = Planner(base)
    plan, skipped = [], 0
    op = "copy" if dest else "move"
    for t in keepers:
        if t.protected and not dest:
            continue
        want = target_for(t, scheme, planner)
        if dest and os.path.exists(want):
            try:
                if os.path.getsize(want) == t.size and \
                   file_digest(want, t.size) == (t.digest or file_digest(t.path, t.size)):
                    skipped += 1
                    continue
            except OSError:
                pass
        dst = planner.claim(want)
        if os.path.abspath(t.path) != os.path.abspath(dst):
            plan.append((op, t.path, dst))
    if not dest:
        dup_base = os.path.join(root, "_Duplicates")
        dup_planner = Planner(dup_base)
        for t in dupes:
            if t.protected:
                continue
            dst = dup_planner.claim(os.path.join(dup_base, fat32_safe(os.path.basename(t.path))))
            plan.append(("move", t.path, dst))
    return plan, skipped


# ---------------------------------------------------------------- journal

def load_journal(root):
    log_path = os.path.join(root, LOG_NAME)
    if not os.path.exists(log_path):
        return []
    try:
        with open(log_path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data.get("sessions", [])
        # v1 logs stored absolute paths — unsafe to replay; keep but mark
        print("warning: old-format journal found; its sessions cannot be undone "
              "safely and will be ignored", file=sys.stderr)
        return []
    except (json.JSONDecodeError, OSError):
        bak = log_path + ".corrupt"
        try:
            shutil.copy2(log_path, bak)
            note = f" — saved a copy to {os.path.basename(bak)}"
        except OSError:
            note = ""
        print(f"warning: {LOG_NAME} is unreadable{note}; starting a fresh log",
              file=sys.stderr)
        return []


def save_journal(root, sessions):
    log_path = os.path.join(root, LOG_NAME)
    tmp = log_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"version": 2, "sessions": sessions}, f, indent=1)
    os.replace(tmp, log_path)


# ---------------------------------------------------------------- apply / undo

def apply_plan(plan, root, fix_tags=False, keepers=None):
    sessions = load_journal(root)
    session = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "dirs": [], "actions": []}
    sessions.append(session)
    made_dirs = []
    moved_to = {}
    errors = 0

    def flush():
        session["dirs"] = [rel(root, d) for d in made_dirs]
        save_journal(root, sessions)

    try:
        for i, (op, src, dst) in enumerate(plan):
            try:
                makedirs_tracked(os.path.dirname(dst), made_dirs)
                # the world may have changed since planning — never clobber
                if os.path.exists(dst):
                    stem, ext = os.path.splitext(dst)
                    j = 2
                    while os.path.exists(f"{stem} ({j}){ext}"):
                        j += 1
                    dst = f"{stem} ({j}){ext}"
                if op == "move":
                    try:
                        os.rename(src, dst)
                    except OSError:
                        shutil.move(src, dst)
                else:
                    shutil.copy2(src, dst)
                session["actions"].append(
                    {"op": op, "from": rel(root, src), "to": rel(root, dst),
                     "size": os.path.getsize(dst)})
                moved_to[src] = dst
            except OSError as e:
                errors += 1
                print(f"  skipped ({e}): {os.path.basename(src)}", file=sys.stderr)
            if (i + 1) % JOURNAL_FLUSH_EVERY == 0:
                flush()
    finally:
        if session["actions"]:
            flush()
        else:
            sessions.pop()
            save_journal(root, sessions)

    if fix_tags and keepers:
        fixed = 0
        for t in keepers:
            if t.protected or (t.tags["artist"] and t.tags["title"]):
                continue
            artist, title = guess_from_filename(t.path)
            cur = moved_to.get(t.path, t.path)
            try:
                f = mutagen.File(cur, easy=True)
                if f is None:
                    continue
                wrote = False
                if not t.tags["artist"] and artist:
                    f["artist"] = artist
                    wrote = True
                if not t.tags["title"] and title:
                    f["title"] = title
                    wrote = True
                if wrote:
                    f.save()
                    fixed += 1
            except Exception:
                pass
        print(f"tags repaired on {fixed} files (tag edits are not journaled — "
              "undo will not revert them)")
    if errors:
        print(f"warning: {errors} files could not be processed (see above)", file=sys.stderr)
    return len(session["actions"])


def undo_cmd(root):
    sessions = load_journal(root)
    if not sessions or not sessions[-1].get("actions"):
        sys.exit("nothing to undo: no journaled session on this drive")
    sess = sessions[-1]
    remaining, undone = [], 0
    for a in reversed(sess["actions"]):
        try:
            frm = resolve_in(root, a["from"])
            to = resolve_in(root, a["to"])
        except ValueError as e:
            print(f"  refusing: {e}", file=sys.stderr)
            remaining.append(a)
            continue
        try:
            if a["op"] == "move":
                if not os.path.exists(to):
                    raise OSError("file is no longer where djsort put it")
                if os.path.exists(frm):
                    raise OSError("original path is occupied again")
                if "size" in a and os.path.getsize(to) != a["size"]:
                    raise OSError("file changed size since the sort — not touching it")
                os.makedirs(os.path.dirname(frm), exist_ok=True)
                os.rename(to, frm)
            else:  # copy — undo removes the copy djsort made, only if unchanged
                if os.path.exists(to):
                    if "size" in a and os.path.getsize(to) != a["size"]:
                        raise OSError("copy was modified since — not deleting it")
                    os.remove(to)
            undone += 1
        except OSError as e:
            print(f"  could not undo {a['to']}: {e}", file=sys.stderr)
            remaining.append(a)
    if not remaining:
        # remove only the exact directories this session created, deepest first
        for d in sorted(sess.get("dirs", []), key=len, reverse=True):
            try:
                os.rmdir(resolve_in(root, d))
            except (OSError, ValueError):
                pass
        sessions.pop()
    else:
        sess["actions"] = list(reversed(remaining))
        print(f"{len(remaining)} operations could not be undone — they remain "
              "journaled; fix the issue and run undo again", file=sys.stderr)
    save_journal(root, sessions)
    print(f"undid {undone} operations from session {sess['ts']}")


# ---------------------------------------------------------------- commands

def cmd_drives(_):
    vols = []
    for v in sorted(os.listdir("/Volumes")):
        p = os.path.join("/Volumes", v)
        if not os.path.isdir(p) or v == "Macintosh HD" or v.startswith(("com.apple", ".")):
            continue
        if os.path.realpath(p) == "/":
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
    real = os.path.realpath(root)
    home = os.path.expanduser("~")
    if real in ("/", home, "/System", "/Users", "/Applications"):
        sys.exit("refusing to operate on a system folder, / or your home folder")
    if not allow_any and not root.startswith("/Volumes/"):
        sys.exit(f"{root} is not under /Volumes — pass --allow-any-path if you "
                 "really mean a local folder (e.g. a test fixture)")
    return root


def print_report(root, tracks, protected_count, other, dupes, fuzzy, dbs, whole_db,
                 forced=False):
    total = len(tracks)
    tagged = sum(1 for t in tracks if t.tags["artist"] and t.tags["title"])
    with_bpm = sum(1 for t in tracks if t.tags["bpm"])
    with_key = sum(1 for t in tracks if camelot(t.tags["key"]))
    fmts = {}
    for t in tracks:
        e = os.path.splitext(t.path)[1].lower()
        fmts[e] = fmts.get(e, 0) + 1
    size_gb = sum(t.size for t in tracks) / 1e9
    print(f"\n{root}")
    print(f"  {total} tracks ({size_gb:.2f} GB), {other} non-audio files left alone")
    if fmts:
        print("  formats: " + ", ".join(f"{k[1:]}×{v}" for k, v in sorted(fmts.items(), key=lambda x: -x[1])))
    print(f"  tags: {tagged}/{total} have artist+title · {with_bpm} have BPM · {with_key} have a readable key")
    if dupes:
        wasted = sum(t.size for t in dupes) / 1e6
        print(f"  duplicates: {len(dupes)} exact copies wasting {wasted:.0f} MB")
    if fuzzy:
        print(f"  possible dupes (same artist+title, different file): {len(fuzzy)} — listed below, not auto-moved")
        for a, b in fuzzy[:10]:
            print(f"     ~ {rel(root, a.path)}  <->  {rel(root, b.path)}")
        if len(fuzzy) > 10:
            print(f"     … and {len(fuzzy) - 10} more")
    for db in dbs:
        print(f"  ⚠ DJ database found: {db}")
    if whole_db and not forced:
        print("  ⚠ Serato/Engine crates reference files anywhere on this drive — "
              "in-place moves are disabled. Copy-organize with --dest instead, "
              "or override with --force-dj-db (breaks the crates).")
    elif protected_count and not forced:
        print(f"  ⚠ {protected_count} tracks live inside the Rekordbox Contents/ folder — "
              "they are referenced by the CDJ database and will NOT be moved "
              "(override with --force-dj-db)")


def cmd_scan(args):
    root = check_root(args.path, args.allow_any_path)
    tracks, protected_count, other, dbs, whole_db = scan_drive(root, args.force_dj_db)
    _, dupes, fuzzy = find_duplicates(tracks)
    print_report(root, tracks, protected_count, other, dupes, fuzzy, dbs, whole_db,
                 forced=args.force_dj_db)


def cmd_sort(args):
    root = check_root(args.path, args.allow_any_path)
    dest = os.path.abspath(args.dest) if args.dest else None
    if dest:
        os.makedirs(dest, exist_ok=True)
    tracks, protected_count, other, dbs, whole_db = scan_drive(root, args.force_dj_db)
    if args.no_dedupe:
        keepers, dupes, fuzzy = tracks, [], []
    else:
        keepers, dupes, fuzzy = find_duplicates(tracks)
    print_report(root, tracks, protected_count, other, dupes, fuzzy, dbs, whole_db,
                 forced=args.force_dj_db)
    plan, skipped = build_plan(keepers, dupes, root, args.by, dest)
    if skipped:
        print(f"\n{skipped} tracks already in {dest} — skipped")
    if not plan:
        print("\nnothing to do — already sorted?")
        return
    verb = "copy" if dest else "move"
    print(f"\nplan: {verb} {len(plan)} files  (scheme: {args.by}"
          + (f", into {dest})" if dest else ", in place under Sorted/)"))
    show = plan if args.verbose else plan[:15]
    for op, src, dst in show:
        print(f"  {op}  {rel(root, src)}  ->  "
              + (os.path.relpath(dst, dest) if dest else rel(root, dst)))
    if len(plan) > len(show):
        print(f"  … and {len(plan) - len(show)} more (use -v to see all)")
    if not args.apply:
        print("\ndry run — nothing was touched. Re-run with --apply to do it.")
        return
    with DriveLock(root):
        n = apply_plan(plan, root, fix_tags=args.fix_tags, keepers=keepers)
    print(f"\ndone: {n} files {'copied' if verb == 'copy' else 'moved'}."
          + ("" if dest else f"  Undo any time with:  djsort undo {root}"))


def cmd_undo(args):
    root = check_root(args.path, args.allow_any_path)
    with DriveLock(root):
        undo_cmd(root)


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
                        help="also move files referenced by Rekordbox/Serato/Engine "
                             "databases (breaks those databases — you have been warned)")

    sub.add_parser("scan", parents=[common], help="report on a drive, change nothing")

    ps = sub.add_parser("sort", parents=[common], help="organize the drive")
    ps.add_argument("--by", choices=["artist", "az", "genre", "bpm", "key", "flat"],
                    default="artist", help="sorting scheme (default: artist)")
    ps.add_argument("--apply", action="store_true", help="actually do it (default is dry run)")
    ps.add_argument("--dest", metavar="DIR",
                    help="copy-organize into this folder instead of moving in place "
                         "(safe with Serato/Engine drives; re-running skips files "
                         "already ingested)")
    ps.add_argument("--fix-tags", action="store_true",
                    help="write artist/title tags parsed from filenames into untagged "
                         "files (tag edits are not undoable)")
    ps.add_argument("--no-dedupe", action="store_true", help="skip duplicate quarantine")
    ps.add_argument("-v", "--verbose", action="store_true", help="show the full plan")

    sub.add_parser("undo", parents=[common], help="reverse the last --apply session")

    args = ap.parse_args()
    {"drives": cmd_drives, "scan": cmd_scan, "sort": cmd_sort, "undo": cmd_undo}[args.cmd](args)


if __name__ == "__main__":
    main()
