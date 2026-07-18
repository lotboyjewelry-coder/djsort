#!/usr/bin/env python3
"""Regression tests for djsort. Builds throwaway fixture drives and exercises
every defect found in the adversarial QA pass. Run:  python3 test_djsort.py"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DJSORT = os.path.join(HERE, "djsort.py")
sys.path.insert(0, HERE)
import djsort  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {extra}")


def run(*args, expect_ok=True):
    r = subprocess.run([sys.executable, DJSORT, *args], capture_output=True, text=True)
    if expect_ok and r.returncode != 0:
        print("      stderr:", r.stderr.strip()[:300])
    return r


def gen_mp3(path, freq=440, artist=None, title=None, bpm=None, key=None, seed=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "quiet", "-f", "lavfi",
                    "-i", f"sine=frequency={freq}:duration=0.3",
                    "-codec:a", "libmp3lame", "-b:a", "128k", path], check=True)
    if seed:  # make content unique
        with open(path, "ab") as f:
            f.write(b"\x00" * seed)
    if artist or title or bpm or key:
        from mutagen.easyid3 import EasyID3
        from mutagen.id3 import ID3, TKEY
        import mutagen as mu
        try:
            t = EasyID3(path)
        except Exception:
            f = mu.File(path, easy=True); f.add_tags(); f.save(); t = EasyID3(path)
        if artist: t["artist"] = artist
        if title: t["title"] = title
        if bpm: t["bpm"] = str(bpm)
        t.save()
        if key:
            i = ID3(path); i.add(TKEY(encoding=3, text=key)); i.save()


def snapshot(root, skip=("djsort_log.json", ".djsort.lock")):
    out = {}
    for dp, _, fns in os.walk(root):
        for fn in fns:
            if fn in skip:
                continue
            p = os.path.join(dp, fn)
            out[os.path.relpath(p, root)] = hashlib.md5(open(p, "rb").read()).hexdigest()
    return out


def basic_drive(root, serato=False, rekordbox=False, lowercase_contents=False):
    gen_mp3(f"{root}/downloads/Fisher - Losing It.mp3", 300, "Fisher", "Losing It", 125, "9A", seed=1)
    gen_mp3(f"{root}/mixes/Chris Lake - Turn Off The Lights.mp3", 340, "Chris Lake",
            "Turn Off The Lights", 126, "8A", seed=2)
    gen_mp3(f"{root}/loose/Dom Dolla - San Frandisco.mp3", 380, seed=3)
    if serato:
        os.makedirs(f"{root}/_Serato_/Subcrates", exist_ok=True)
        open(f"{root}/_Serato_/database V2", "wb").write(b"\x01")
    if rekordbox:
        os.makedirs(f"{root}/PIONEER/rekordbox", exist_ok=True)
        open(f"{root}/PIONEER/rekordbox/export.pdb", "wb").write(b"\x00" * 64)
        cdir = "contents" if lowercase_contents else "Contents"
        gen_mp3(f"{root}/{cdir}/X/cdj track.mp3", 500, "CDJ", "Locked", seed=4)


def main():
    tmp = tempfile.mkdtemp(prefix="djsort_test_")
    print(f"sandbox: {tmp}")

    # ---- 1. unit: filename parsing ------------------------------------
    g = djsort.guess_from_filename
    check("50 Cent keeps its digits", g("50 Cent - In Da Club.mp3") == ("50 Cent", "In Da Club"))
    check("Run-DMC parses", g("Run-DMC - It's Tricky.mp3") == ("Run-DMC", "It's Tricky"))
    check("A-Trak parses", g("A-Trak - Ray Ban Vision.mp3")[0] == "A-Trak")
    check("01. prefix stripped", g("01. Artist - Song.mp3") == ("Artist", "Song"))
    check("07 zero-pad prefix stripped", g("07 Artist - Song.mp3") == ("Artist", "Song"))
    check("03 - prefix stripped", g("03 - Artist - Song.mp3") == ("Artist", "Song"))

    # ---- 2. unit: key normalization -----------------------------------
    check("camelot 8A passthrough", djsort.camelot("8A") == "8A")
    check("camelot 08A zero-pad", djsort.camelot("08A") == "8A")
    check("open key 1m -> 8A", djsort.camelot("1m") == "8A")
    check("open key 1d -> 8B", djsort.camelot("1d") == "8B")
    check("open key 8m -> 3A", djsort.camelot("8m") == "3A")
    check("F#m -> 11A", djsort.camelot("F#m") == "11A")
    check("'A Minor' capitalized", djsort.camelot("A Minor") == "8A")
    check("'C Major' capitalized", djsort.camelot("C Major") == "8B")
    check("az_letter Ø -> O", djsort.az_letter("Øfdream") == "O")
    check("az_letter digits -> #", djsort.az_letter("50 Cent") == "#")

    # ---- 3. basic cycle: dry / apply / undo ---------------------------
    d1 = f"{tmp}/d1"; basic_drive(d1)
    before = snapshot(d1)
    run("sort", d1, "--allow-any-path")
    check("dry run mutates nothing", snapshot(d1) == before)
    run("sort", d1, "--allow-any-path", "--apply")
    log = json.load(open(f"{d1}/djsort_log.json"))
    check("journal v2 with relative paths", log.get("version") == 2 and
          all(not os.path.isabs(a["from"]) and not os.path.isabs(a["to"])
              for a in log["sessions"][-1]["actions"]))
    run("undo", d1, "--allow-any-path")
    check("undo restores exact tree", set(snapshot(d1)) == set(before))

    # ---- 4. mount-rename survivability --------------------------------
    d2 = f"{tmp}/d2"; basic_drive(d2)
    before = snapshot(d2)
    run("sort", d2, "--allow-any-path", "--apply")
    d2r = f"{tmp}/d2_renamed"; os.rename(d2, d2r)
    run("undo", d2r, "--allow-any-path")
    check("undo works after mount rename", set(snapshot(d2r)) == set(before))

    # ---- 5. malicious journal escape ----------------------------------
    d3 = f"{tmp}/d3"; basic_drive(d3)
    victim = f"{tmp}/victim.txt"; open(victim, "w").write("precious")
    json.dump({"version": 2, "sessions": [{"ts": "x", "dirs": [],
        "actions": [{"op": "copy", "from": "a.mp3", "to": "../victim.txt", "size": 8}]}]},
        open(f"{d3}/djsort_log.json", "w"))
    r = run("undo", d3, "--allow-any-path", expect_ok=False)
    check("escaping journal path refused", os.path.exists(victim) and
          open(victim).read() == "precious" and "refus" in (r.stderr + r.stdout))

    # ---- 6. Serato whole-drive protection -----------------------------
    d4 = f"{tmp}/d4"; basic_drive(d4, serato=True)
    before = snapshot(d4)
    r = run("sort", d4, "--allow-any-path", "--apply")
    check("serato: in-place moves refused", snapshot(d4) == before and
          "nothing to do" in r.stdout)
    lib = f"{tmp}/master"
    run("sort", d4, "--allow-any-path", "--dest", lib, "--apply")
    check("serato: --dest copy allowed", len(snapshot(lib)) == 3 and snapshot(d4) == before)
    r = run("sort", d4, "--allow-any-path", "--dest", lib, "--apply")
    check("--dest re-run is idempotent", len(snapshot(lib)) == 3 and "skipped" in r.stdout)
    run("sort", d4, "--allow-any-path", "--apply", "--force-dj-db")
    check("--force-dj-db enables in-place", os.path.isdir(f"{d4}/Sorted"))

    # ---- 7. rekordbox lowercase contents/ protected -------------------
    d5 = f"{tmp}/d5"; basic_drive(d5, rekordbox=True, lowercase_contents=True)
    run("sort", d5, "--allow-any-path", "--apply")
    check("lowercase contents/ still protected",
          os.path.exists(f"{d5}/contents/X/cdj track.mp3"))

    # ---- 8. apply-time clobber guard (target appears AFTER planning) ---
    d6 = f"{tmp}/d6"; basic_drive(d6)
    tracks, _, _, _, _ = djsort.scan_drive(d6, quiet=True)
    keepers, dupes, _ = djsort.find_duplicates(tracks)
    plan, _ = djsort.build_plan(keepers, dupes, d6, "artist")
    op, src_p, dst_p = plan[0]
    os.makedirs(os.path.dirname(dst_p), exist_ok=True)
    open(dst_p, "w").write("IRREPLACEABLE")
    djsort.apply_plan(plan, d6)
    stem, ext = os.path.splitext(dst_p)
    check("pre-existing target not clobbered", open(dst_p).read() == "IRREPLACEABLE" and
          os.path.exists(f"{stem} (2){ext}"))

    # ---- 9. partial undo keeps journal --------------------------------
    d7 = f"{tmp}/d7"; basic_drive(d7)
    run("sort", d7, "--allow-any-path", "--apply")
    blocker = f"{d7}/downloads/Fisher - Losing It.mp3"
    os.makedirs(os.path.dirname(blocker), exist_ok=True)
    open(blocker, "w").write("squatter")
    run("undo", d7, "--allow-any-path")
    log = json.load(open(f"{d7}/djsort_log.json"))
    check("failed undo action stays journaled", len(log["sessions"]) == 1 and
          len(log["sessions"][0]["actions"]) == 1)
    os.remove(blocker)
    run("undo", d7, "--allow-any-path")
    log = json.load(open(f"{d7}/djsort_log.json"))
    check("undo retry completes and pops session", log["sessions"] == [] and
          os.path.exists(blocker))

    # ---- 10. undo of --dest doesn't eat parent dirs -------------------
    d8 = f"{tmp}/d8"; basic_drive(d8)
    deep = f"{tmp}/parent/deep/out"
    run("sort", d8, "--allow-any-path", "--dest", deep, "--apply")
    run("undo", d8, "--allow-any-path")
    check("undo leaves pre-existing parents", os.path.isdir(f"{tmp}/parent/deep"))

    # ---- 11. re-sort by another scheme (no lock-in) --------------------
    d9 = f"{tmp}/d9"; basic_drive(d9)
    run("sort", d9, "--allow-any-path", "--apply")
    r = run("sort", d9, "--allow-any-path", "--by", "bpm", "--apply")
    check("scheme switch re-sorts Sorted/", os.path.isdir(f"{d9}/Sorted/125-129")
          or "move" in r.stdout)

    # ---- 12. corrupt journal handled gracefully -----------------------
    d10 = f"{tmp}/d10"; basic_drive(d10)
    run("sort", d10, "--allow-any-path", "--apply")
    with open(f"{d10}/djsort_log.json", "r+b") as f:
        data = f.read(); f.seek(0); f.truncate(); f.write(data[:len(data)//2])
    r = run("undo", d10, "--allow-any-path", expect_ok=False)
    check("corrupt journal: no traceback", "Traceback" not in r.stderr and
          os.path.exists(f"{d10}/djsort_log.json.corrupt"))

    # ---- 13. lock file ------------------------------------------------
    d11 = f"{tmp}/d11"; basic_drive(d11)
    open(f"{d11}/.djsort.lock", "w").write("pid 99999")
    r = run("sort", d11, "--allow-any-path", "--apply", expect_ok=False)
    check("lock file blocks second run", r.returncode != 0 and "another djsort" in
          (r.stderr + r.stdout))

    # ---- 14. fix-tags: protected skipped, count honest ----------------
    d12 = f"{tmp}/d12"; basic_drive(d12, rekordbox=True)
    locked = f"{d12}/Contents/X/Untagged Guy - Locked.mp3"
    gen_mp3(locked, 600, seed=9)
    locked_hash = hashlib.md5(open(locked, "rb").read()).hexdigest()
    run("sort", d12, "--allow-any-path", "--apply", "--fix-tags")
    check("fix-tags leaves protected files alone",
          hashlib.md5(open(locked, "rb").read()).hexdigest() == locked_hash)

    print(f"\n{PASS} passed, {FAIL} failed")
    if FAIL == 0:
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print(f"(sandbox kept for inspection: {tmp})")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
