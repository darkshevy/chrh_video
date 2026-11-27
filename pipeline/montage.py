# Dynamic montage: one project's footage cut every 2-3 seconds, from the damage to the finished part.
# No voice-over, no captions, no sound at all — those are added later, by hand. On screen: the title at the
# start, the phone bar on top, and the end card with the address.
#
#   python pipeline\montage.py springlock                 ~30 s, title invented from the footage
#   python pipeline\montage.py springlock --seconds 40
#   python pipeline\montage.py springlock --dry           show the plan, render nothing
#   --claude     the older path (Claude plans from text descriptions) even when GEMINI_API_KEY is set
#
# With GEMINI_API_KEY set the montage is edited by Gemini, which watches the clips (gemini_edit.py).
#   --ordered / --unordered   the clips are / are not numbered in work order (overrides the note from step 1)
#
# Photos: put them in footage\ named like the clips, springlock5.jpg (JPG or PNG; an iPhone HEIC has to be
# saved as JPG first). They are described once, planned like the video stretches and shown ~2 s with a slow
# zoom; with the clips in work order their number places them in the job like a clip's.
#
# Claude (Sonnet) chooses which described stretch goes where: the order of the work, the most watchable
# moments, no clip twice in a row. Code then checks what a prompt alone kept getting wrong — stage order and
# repeats — and fixes what is left, picks the exact seconds inside each stretch (the sharpest, not the smeared
# ones) and renders with the same look as the voiced videos (grade, stabilisation, phone bar, end card).
#
# The clips must be described first (menu step 1, or describe.py <prefix>): the plan is made from the
# descriptions, and it is only as good as they are. "The clips are numbered in the order the work was done"
# in the note makes the clip number decide the order.
import os, sys, json, time, random, shutil, subprocess, collections, re, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)
if not shutil.which("ffmpeg"):
    os.environ["PATH"] += os.pathsep + os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links")

import autoplan, build, picker, describe, motion

MODEL = "claude-sonnet-5-5"
URL = "https://api.anthropic.com/v1/messages"
FPS = build.FPS
END = 2.0                         # end card on black AFTER the last shot: it used to dim the last 4 s of work
SHOT_MIN, SHOT_MAX = 2.0, 3.0     # boss: something new on screen every 2-3 seconds
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp")
PHOTO_DUR = 2.0                   # a still is on screen 1.5-2 s; longer and it reads as a frozen video
MAX_PER_CLIP = 3                  # shots from one clip in a video; past that it is the same picture again
LENGTH_SLACK = 2.0                # the video may run this much under the length asked for (30 -> 28-32 is fine)
ORDER = {"damage": 0, "strip": 1, "fit": 2, "weld": 3, "finish": 4, "done": 5}
CURRENT = os.path.join(os.path.dirname(HERE), "work", "current.json")

SYSTEM = """You edit short vertical videos for a car hauler (car carrier trailer) repair shop. There is no
voice-over and no captions: the pictures alone have to tell the job, from the broken part to the finished
repair, and keep a viewer watching.

You get the footage of ONE job as described stretches ("segments"), each tagged with its stage, and the
number of shots to fill. Choose a segment for every shot.

Rules, in order of importance:
1. Work order. The stages go damage -> strip (cutting, grinding, removal) -> fit -> weld -> finish -> done.
   Never show a later stage before an earlier one. "other" segments (walkarounds, wide views) may sit
   anywhere, but not between two shots of the same later stage after the job has moved on.
2. Start strong: the first shot is the clearest view of the damage — the viewer must see the problem at once.
   End on the finished result: the last three shots are [done] (or the latest stage there is), the best
   looking ones; the end card with the address follows on black after them.
3. Prefer action and detail: sparks, welding, cutting, grinding, a hand fitting a part, a close-up of the
   damage or of the new weld. Skip empty, dull or repetitive stretches when there is better material.
4. Variety: never the same clip in two shots in a row; a segment at most twice in the whole video, and only
   when there is nothing else for that stage; at most three shots from one clip in the whole video.
5. A segment can only carry a shot if its "longest run" is at least the shot's length.
6. Give the stages room in proportion to how much good footage each has — do not spend half the video on the
   damage if most of the footage is the work.

Segments marked PHOTO are still pictures, shown about two seconds. Use a photo where it shows
something the video does not — a sharp close-up of the damage, the finished part. Never two photos in a row,
and at most one photo in every three shots.

Also write the title shown at the start: "title" 2-4 words, max 22 characters, capitals, naming the repair
(e.g. "SPRING LOCK REPAIR"); "sub" max 30 characters, capitals, the gist (e.g. "BROKEN LOCK OUT, NEW ONE IN").
Only what the footage and the shop's note show — no invented parts or materials.

Reply with the JSON object only — no reasoning written out before it:
{"shots": [{"shot": 0, "seg": "s3"}, ...], "title": "...", "sub": "...", "why": "one sentence"}"""


# ------------------------------------------------------------------ footage
# A montage drops the badly shaken seconds outright. The voiced videos keep them as a last resort (a cut has
# to carry its words); a montage has no words to carry, and a shot that shakes hard is worse than a shorter
# video. Shaken = motion past SHAKE x the handheld/drone limit (the old quality gate's 35/20), or far softer
# than the rest of its clip (smeared by the shake).
SHAKE = 1.5


def shaky(f):
    """[(t0, t1)] of the clip's 1-second windows that shake too hard or are smeared."""
    if motion.ANY: return []
    d, w = picker.windows(f)
    if not w: return []
    mlim = picker.motion_ceiling(f, 20 if picker.is_drone(f) else 35)
    sh = sorted(s for (_, _, s) in w); med = sh[len(sh) // 2]
    mo = sorted(m for (_, m, _) in w); mmed = mo[len(mo) // 2]
    # also relative to the clip: 2 s that shake far more than the other 8 are the shake, even under the limit
    local = lambda m: motion.STRICT and m > 0.6 * mlim and m > 2.5 * max(mmed, 1.0)
    # blur stays out always (nothing to see); motion only when it is extreme — see motion.too_much
    lim = SHAKE * mlim if motion.STRICT else 2.5 * mlim
    out = [(t, t + 1.0) for (t, m, s) in w if m > lim or local(m) or s < picker.JUNK_SHARP * med]
    # what the camera itself does (motion.py): swinging back and forth, shaking, whipping — the boss's
    # "движение в одну сторону, а не в разные"
    try: out += motion.bad_ranges(f, build.src(f))
    except Exception as e: print(f"   (no camera-motion check for {f}: {e})")
    return out


def usable(f, rec, a, b):
    """(good seconds, longest unbroken stretch) inside a..b — dull and shaken seconds left out."""
    d, w = picker.windows(f)
    th = picker.sharp_floor(f, 700)
    mlim = picker.motion_ceiling(f, 20 if picker.is_drone(f) else 35)
    bad = [tuple(r) for r in rec.get("dull", [])] + shaky(f)
    runs, cur = [], None
    for (t, m, sh) in w:
        ok = t >= a - 0.01 and t + 1.0 <= b + 0.01 and (motion.ANY or picker.ok_window(m, sh, th, mlim)) \
             and not picker.overlap(t, t + 1.0, bad)
        if ok:
            cur = [t, t + 1.0] if cur is None else [cur[0], t + 1.0]
        elif cur:
            runs.append(tuple(cur)); cur = None
    if cur: runs.append(tuple(cur))
    return sum(y - x for x, y in runs), max((y - x for x, y in runs), default=0.0)


def segments(C, names):
    """Every described stretch of the project's clips, numbered in work order."""
    num = lambda n: int(m.group(1)) if (m := re.search(r"(\d+)\.\w+$", n)) else 0
    ordered = all("numbered in the order" in C[n].get("desc_note", "").lower() for n in names)
    out = []
    for n in sorted(names, key=lambda n: (num(n), n)):
        for s in C[n].get("segments", []):
            a, b = float(s["from"]), float(s["to"])
            try:
                tot, longest = usable(n, C[n], a, b)
                dur = picker.windows(n)[0]
            except Exception: continue
            short = None
            if longest < SHOT_MIN:
                # a clip under 2 s is still a shot, at its own length (from 1 s): the shop wants those moments.
                # picker needs the shot + 0.3 s inside the file, hence the cap.
                cap = int(min(longest, dur - 0.35) * FPS) / FPS
                if cap < 1.0: continue
                short = longest = cap
            out.append({"id": f"s{len(out) + 1}", "clip": n, "num": num(n), "a": a, "b": b,
                        "stage": s.get("stage", "other"), "shows": s["shows"], "short": short,
                        "usable": round(tot, 1), "longest": round(longest, 2) if short else round(longest, 1)})
    return out, ordered


def add_photos(cands, photos, L):
    """Described photos as one-shot 'segments', placed among the clips by their number."""
    num = lambda n: int(m.group(1)) if (m := re.search(r"(\d+)\.\w+$", n)) else 0
    rec = L.get("photos", {})
    k = 0
    for n, path in photos.items():
        d = rec.get(n)
        if not d or not d.get("shows"): continue
        k += 1
        cands.append({"id": f"p{k}", "clip": n, "num": num(n), "a": 0.0, "b": PHOTO_DUR, "photo": True,
                      "path": path, "stage": d.get("stage", "other"), "shows": d["shows"],
                      "usable": PHOTO_DUR, "longest": PHOTO_DUR})
    cands.sort(key=lambda c: (c["num"], c["clip"], c["a"]))
    return cands


def in_project(name, prefix):
    """Is this file part of the project? Exactly the project name + number: "ramp" must not take
    rampextensionfabrication3.mp4 (a prefix match mixed another job's clips into the video)."""
    stem = os.path.splitext(name)[0].lower()
    return (stem.rstrip("0123456789") or stem).rstrip(" _-") == prefix.lower().rstrip(" _-")


def find_photos(prefix):
    """name -> path of the project's photos anywhere under footage\\ (same naming as the clips)."""
    from paths import FOOTAGE
    out, heic = {}, []
    for dp, _, fs in os.walk(FOOTAGE):
        if "_contact" in dp: continue
        for f in sorted(fs):
            low = f.lower()
            if not in_project(f, prefix): continue
            if low.endswith(PHOTO_EXT): out.setdefault(f, os.path.join(dp, f))
            elif low.endswith((".heic", ".heif")): heic.append(f)
    if heic:
        print(f"skipping {len(heic)} HEIC photo(s) ({', '.join(heic[:3])}…): save them as JPG to use them")
    return out


def _photo_b64(path, maxpx=768):
    import cv2, base64
    img = cv2.imread(path)           # applies the EXIF rotation a phone stores instead of turning the pixels
    if img is None: return None
    h, w = img.shape[:2]
    s = maxpx / max(h, w)
    if s < 1: img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
    return base64.b64encode(buf.tobytes()).decode() if ok else None


def describe_photos(photos, L, key, note):
    """One request for the project's new or changed photos: what is in each and which stage of the job.
    Kept in library.json under "photos", keyed by file name, redone when the file or the note changes."""
    rec = L.setdefault("photos", {})
    sig = lambda p: f"{os.path.getsize(p)}|{int(os.path.getmtime(p))}"
    todo = {n: p for n, p in photos.items()
            if rec.get(n, {}).get("sig") != sig(p) or rec.get(n, {}).get("note", "") != note}
    if not todo: return 0
    content = []
    for n, p in todo.items():
        b = _photo_b64(p)
        if not b: print(f"  {n}: cannot read, skipped"); continue
        content += [{"type": "text", "text": f"PHOTO {n}"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b}}]
    if not content: return 0
    content.append({"type": "text", "text":
        (f"WHAT THE SHOP SAYS THIS JOB IS: {note}\n\n" if note else "") +
        "These photos are from ONE repair job on a car hauler trailer. For each, say in one short concrete "
        "phrase what is visible (name the part, close-up or wide, damage or finished) and the stage: damage, "
        "strip (cutting/grinding/removal), fit, weld, finish (paint/coating), done (the finished result) or "
        "other. Describe what is visible, not its cause: orange on steel is rust unless you see heat.\n"
        'Reply with JSON only: {"photos": {"<file name>": {"shows": "...", "stage": "..."}}}'})
    print(f"describing {len(todo)} photo(s) with {MODEL}…")
    body = json.dumps({"model": MODEL, "max_tokens": 4000,
                       "messages": [{"role": "user", "content": content}]}).encode()
    req = urllib.request.Request(URL, data=body, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.load(resp)
    txt = "".join(p.get("text", "") for p in data.get("content", []))
    a, b = txt.find("{"), txt.rfind("}")
    got = (json.loads(txt[a:b + 1]) if a >= 0 else {}).get("photos", {})
    n_ok = 0
    for n, p in todo.items():
        d = got.get(n) or next((v for k, v in got.items() if k.lower() == n.lower()), None)
        if not isinstance(d, dict): continue
        stage = str(d.get("stage", "other")).lower()
        rec[n] = {"shows": str(d.get("shows", ""))[:200], "stage": stage if stage in ORDER else "other",
                  "sig": sig(p), "note": note}
        print(f"  {n}: [{rec[n]['stage']}] {rec[n]['shows']}")
        n_ok += 1
    autoplan.save_lib(L)
    return n_ok


def durations(total, seed):
    """Shot lengths of 2-3 s that add up to `total`, in whole frames. Seeded by the project, so a re-run of the
    same project cuts at the same moments."""
    rnd = random.Random(seed)
    out, left = [], total
    while left > SHOT_MAX + SHOT_MIN:
        d = round(rnd.uniform(SHOT_MIN, SHOT_MAX) * FPS) / FPS
        out.append(d); left -= d
    if left > SHOT_MAX: out += [round(left / 2 * FPS) / FPS] * 2      # two even shots instead of one too long
    else: out.append(round(left * FPS) / FPS)
    return out


# ------------------------------------------------------------------ the plan
def ask(payload, key):
    """One planning call. A reply cut off at the token cap (the model thinking aloud before the JSON — it hit
    8000 on a 12-shot plan) is asked again once, told to answer with the JSON alone."""
    tail = ""
    for attempt in range(5):
        body = json.dumps({"model": MODEL, "max_tokens": 16000, "system": SYSTEM,
                           "messages": [{"role": "user", "content": payload + tail}]}).encode()
        req = urllib.request.Request(URL, data=body, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                data = json.load(r)
            u = data.get("usage", {})
            if data.get("stop_reason") == "max_tokens":
                if tail: raise RuntimeError(f"the reply was cut off twice ({u.get('output_tokens')} tokens)")
                print(f"(the reply ran past {u.get('output_tokens')} tokens; asking again for the JSON alone)")
                tail = ("\n\nAnswer with the JSON object ONLY: no reasoning, no text before or after it, "
                        "\"why\" in one short sentence.")
                continue
            txt = "".join(p.get("text", "") for p in data.get("content", []))
            a, b = txt.find("{"), txt.rfind("}")
            if a < 0: raise ValueError(f"no JSON in the reply: {txt[:300]!r}")
            print(f"(planned by {data.get('model')}, {u.get('input_tokens')} in / {u.get('output_tokens')} out)")
            return json.loads(txt[a:b + 1])
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:300]
            if e.code in (429, 500, 502, 503, 529) and attempt < 4: time.sleep(3 * (attempt + 1)); continue
            raise RuntimeError(f"HTTP {e.code}: {msg}")
        except RuntimeError:
            raise
        except Exception:
            if attempt < 4: time.sleep(2 * (attempt + 1)); continue
            raise
    raise RuntimeError("gave up after retries")


def rank(c):
    """Place of a segment in the job. 'other' takes the clip's place among its neighbours."""
    return ORDER.get(c["stage"], None)


def okey(c):
    """Place in the job when the clips are numbered in work order: clip number, then time inside the clip."""
    return (c["num"], c["clip"], c["a"])


def fit_durations(order, durs):
    """Same shot lengths, handed out so the longest go to the stretches with the longest runs. The total is
    unchanged; in clip order the shot positions are fixed, so the lengths move instead."""
    idx = sorted(range(len(order)), key=lambda i: -(order[i]["longest"] if order[i] else 0))
    out = list(durs)
    for i, d in zip(idx, sorted(durs, reverse=True)): out[i] = d
    # a stretch still shorter than its shot: shorten the shot. The video may end up a second or two under the
    # length asked for — 28-32 s for a 30 s request is fine, a frozen or repeated frame is not.
    total, floor = sum(durs), sum(durs) - LENGTH_SLACK
    for i, c in enumerate(order):
        if c and c["longest"] < out[i]:
            cut = min(out[i] - max(SHOT_MIN, round(c["longest"] * FPS) / FPS), total - floor)
            if cut > 0: out[i] -= cut; total -= cut
    for i, c in enumerate(order):     # a short clip runs its own length, whatever the slack
        if c and c.get("short"): out[i] = min(out[i], c["short"])
    return out


def check(order, durs, ordered=False):
    """[(shot, reason)] for what breaks the rules: work order, repeats, too short a stretch.

    With the clips in work order the clip numbers decide, not the stage tags: the tags are one model's reading
    of each stretch and disagree with the real order often enough (the welding clip tagged 'fit', the late
    frame shots tagged 'fit') to scramble a montage that follows them."""
    out, reached, seen = [], -1, collections.Counter()
    for i, c in enumerate(order):
        if c is None:
            out.append((i, "no segment")); continue
        prev = order[i - 1] if i else None
        if ordered:
            if prev and okey(c) < okey(prev): out.append((i, f"goes back to {c['clip']} after {prev['clip']}"))
            if prev and prev["id"] == c["id"] and per_stretch(c) < 2:
                out.append((i, f"same stretch twice in a row ({c['id']})"))
        else:
            r = rank(c)
            if r is not None:
                if r < reached: out.append((i, f"goes back to [{c['stage']}] after the job reached a later stage"))
                reached = max(reached, r)
            if prev and prev["clip"] == c["clip"]: out.append((i, f"same clip as the shot before ({c['clip']})"))
        if sum(1 for x in order[:i + 1] if x and x["clip"] == c["clip"]) > MAX_PER_CLIP:
            out.append((i, f"more than {MAX_PER_CLIP} shots from {c['clip']}"))
        seen[c["id"]] += 1
        if seen[c["id"]] > 2: out.append((i, f"{c['id']} used a third time"))
        if c.get("photo") and not ordered:      # in work order the photo numbers decide where they go
            if prev and prev.get("photo"): out.append((i, "two photos in a row"))
            if sum(1 for x in order[:i + 1] if x and x.get("photo")) > max(1, (i + 1) // 3):
                out.append((i, "too many photos so far — at most one in three shots"))
        # the lengths are handed out afterwards (fit_durations), so only a stretch too short for any shot counts
        need = c["short"] if c.get("short") else min(durs)
        # 0.1 s of slack: the stretches are measured in half-second steps, the shots in frames; place() can
        # borrow a second next to the stretch anyway
        if c["longest"] + 0.1 < need: out.append((i, f"{c['id']} longest run {c['longest']}s < shot {need:.1f}s"))
    return out


def per_stretch(c):
    """Shots one stretch can give: two only when it is long enough (6 s) to hold two different moments."""
    return 1 if c.get("photo") or c.get("short") or c["longest"] < 6.0 else 2


def quota(cands):
    """How many shots each clip may give: what its stretches hold, at most MAX_PER_CLIP."""
    n = collections.Counter()
    for c in cands: n[c["clip"]] += per_stretch(c)
    return {k: min(MAX_PER_CLIP, v) for k, v in n.items()}


def pick_ordered(picks, durs, cands):
    """Clips in work order: keep the model's picks within each clip's quota, fill the rest from stretches not
    yet shown — always from the clip with the fewest shots so far — and sort by clip number and time.

    Swapping one shot at a time could not get out of a plan that spent half the video on one clip: every
    neighbour on the timeline was that same clip."""
    q, need = quota(cands), len(durs)
    fits = lambda c: c.get("photo") or c.get("short") or c["longest"] + 0.1 >= min(durs)
    chosen, per, seg = [], collections.Counter(), collections.Counter()

    def take(c, per_seg):
        if c and fits(c) and per[c["clip"]] < q[c["clip"]] and seg[c["id"]] < per_seg and len(chosen) < need:
            chosen.append(c); per[c["clip"]] += 1; seg[c["id"]] += 1
            return True
        return False

    for c in picks: take(c, 1)
    for per_seg in (1, 2):           # first every stretch once, then a second moment of a long stretch
        while len(chosen) < need:
            left = [c for c in cands if fits(c) and per[c["clip"]] < q[c["clip"]]
                    and seg[c["id"]] < min(per_seg, per_stretch(c))]
            if not left: break
            left.sort(key=lambda c: (per[c["clip"]], seg[c["id"]], okey(c)))
            take(left[0], per_seg)
    dropped = len([c for c in picks if c]) - sum(1 for c in picks if c and c in chosen)
    if dropped: print(f"   {dropped} pick(s) over a clip's quota replaced from the rest of the footage")
    return sorted(chosen, key=okey)


def repair(order, durs, cands, ordered=False):
    """Fix what is still wrong, shot by shot, without asking: the least used segment that keeps the work order
    (between the neighbouring shots), is long enough and is not used up."""
    if ordered:      # the order is the clip numbers'; the model's part is which stretches
        return pick_ordered(order, durs, cands)
    for _ in range(len(order) * 2):
        bad = check(order, durs, ordered)
        if not bad: break
        i, why = bad[0]
        used = collections.Counter(c["id"] for c in order if c)
        if ordered:
            lo = okey(order[i - 1]) if i and order[i - 1] else (-1, "", 0)
            hi = next((okey(c) for c in order[i + 1:] if c), (10 ** 6, "", 0))
            per = collections.Counter(c["clip"] for j, c in enumerate(order) if c and j != i)
            pool = [x for x in cands if lo <= okey(x) <= hi and x["longest"] + 0.1 >= min(durs) and used[x["id"]] < 2
                    and per[x["clip"]] < MAX_PER_CLIP
                    and not (i and order[i - 1] and order[i - 1]["id"] == x["id"])]
            pool.sort(key=lambda x: (used[x["id"]], -x["longest"]))
            if not pool:     # nothing fits between the neighbours: keep the order, accept a shorter stretch
                pool = sorted((x for x in cands if lo <= okey(x) <= hi and x is not order[i]),
                              key=lambda x: (used[x["id"]], -x["longest"]))
        else:
            prev_r = max([rank(c) for c in order[:i] if c and rank(c) is not None], default=-1)
            next_r = min([rank(c) for c in order[i + 1:] if c and rank(c) is not None], default=99)
            lo, hi = prev_r, max(prev_r, next_r)
            nb = {order[j]["clip"] for j in (i - 1, i + 1) if 0 <= j < len(order) and order[j]}
            per = collections.Counter(c["clip"] for j, c in enumerate(order) if c and j != i)
            pool = [x for x in cands if (rank(x) is None or lo <= rank(x) <= hi) and x["clip"] not in nb
                    and x["longest"] + 0.1 >= min(durs) and used[x["id"]] < 2 and per[x["clip"]] < MAX_PER_CLIP]
            if not pool:
                pool = [x for x in cands if x["clip"] not in nb and x["longest"] >= durs[i]] or cands
            dist = lambda x: abs((lo if rank(x) is None else rank(x)) - max(lo, 0))
            pool.sort(key=lambda x: (used[x["id"]], rank(x) is None, dist(x), -x["longest"]))
        if not pool or order[i] is pool[0]: break
        new = pool[0]
        print(f"   shot {i}: {why} -> {new['id']} {new['clip']} [{new['stage']}]")
        order[i] = new
    return order


def plan(prefix, cands, ordered, durs, note, key):
    sec = sum(durs)
    payload = (f"{len(durs)} shots, {sec:.0f} seconds in all. Shot lengths: " +
               ", ".join(f"{i}: {d:.1f}s" for i, d in enumerate(durs)) +
               f"\nAfter the last shot comes a {END:.0f} s black end card with the address." +
               (f"\n\nWhat the shop says this job is: {note}" if note else "") +
               ("\n\nTHE CLIPS ARE NUMBERED IN THE ORDER THE WORK WAS DONE. Here the clip number decides the "
                "order, not the stage tags: list the shots in clip-number order (and by time inside a clip). Your "
                "job is to choose WHICH stretches — the best moments, spread over the whole job from the first "
                "clip to the last. Two shots in a row from one clip are fine when they show different moments."
                if ordered else "") +
               "\n\nFOOTAGE SEGMENTS (in clip order):\n" +
               "\n".join((f'  {c["id"]}  {c["clip"]} PHOTO ' if c.get("photo") else
                          f'  {c["id"]}  {c["clip"]} {c["a"]:.1f}-{c["b"]:.1f}s (longest run {c["longest"]}s) ') +
                         f'[{c["stage"]}]: {c["shows"]}' for c in cands))
    byid = {c["id"]: c for c in cands}

    def read(res):
        got = {}
        for row in res.get("shots", []):
            try: got[int(row["shot"])] = byid.get(str(row.get("seg", "")))
            except Exception: continue
        return [got.get(i) for i in range(len(durs))]

    res = ask(payload, key)
    order = read(res)
    print(res.get("why", ""))
    if ordered: order = sorted(order, key=lambda c: okey(c) if c else (10 ** 6, "", 0))
    bad = check(order, durs, ordered)
    if bad:
        print(f"{len(bad)} shot(s) break the rules; asking for a correction…")
        for i, why in bad: print(f"   shot {i}: {why}")
        try:
            res2 = ask(payload + "\n\nYOUR PREVIOUS PLAN:\n" +
                       ", ".join(f"{i}:{c['id'] if c else '-'}" for i, c in enumerate(order)) +
                       "\nIT BREAKS THESE RULES:\n" + "\n".join(f"  shot {i}: {w}" for i, w in bad) +
                       "\n\nGive the whole plan again, fixing exactly these. JSON only.", key)
            order2 = read(res2)
            if ordered: order2 = sorted(order2, key=lambda c: okey(c) if c else (10 ** 6, "", 0))
            if len(check(order2, durs, ordered)) < len(bad):
                order, res = order2, {**res, **{k: v for k, v in res2.items() if v}}
                print("corrected")
        except Exception as e:
            print(f"no correction ({e}); fixing in code")
    order = repair(order, durs, cands, ordered)
    durs = durs[:len(order)]             # pick_ordered may find fewer usable shots than asked for
    durs = fit_durations(order, durs)     # longest shots to the longest stretches, a photo gets ~2 s
    title = re.sub(r"\s+", " ", str(res.get("title") or prefix).upper()).strip()[:22]
    sub = re.sub(r"\s+", " ", str(res.get("sub") or "")).upper().strip()[:30]
    return order, title, sub, durs


# ------------------------------------------------------------------ exact seconds
def steady(f, t, d):
    """Does the camera keep one way through the whole shot? Each 1-s window can pass on its own while the shot
    pans right and then left; this checks the shot as one stretch."""
    try: lab, m = motion.span(f, build.src(f), t, t + d)
    except Exception: return True
    return not motion.too_much(lab, m)


def window(c, d, own):
    """Best unused window of length d inside segment c, widened by up to 2 s if it must be — and steady as a
    whole: a window whose shot would turn the camera around is ruled out and the next best is tried."""
    for grow in (0.0, 1.0, 2.0):
        forbid = collections.defaultdict(list)
        for f, r in own.items(): forbid[f] += r
        forbid[c["clip"]] += [(0.0, max(0.0, c["a"] - grow)), (c["b"] + grow, 1e9)] + shaky(c["clip"])
        for _ in range(6):
            got = picker.best([c["clip"]], d, forbid, collections.defaultdict(list), 700, allow_slow=False)
            if not got: break
            if steady(got[0], got[1], d): return got
            forbid[c["clip"]].append((got[1], got[1] + d))
    return None


def place(order, durs, cands):
    """The exact window for every shot: inside its segment, never seconds already used in this video,
    sharpest available. When the segment's free seconds are used up: another segment of the same stage (not
    the neighbours' clip); only then a repeat — a repeat used to pull 'before' seconds into the finale."""
    own = collections.defaultdict(list)
    shots = []
    for i, (c, d) in enumerate(zip(order, durs)):
        if c.get("photo"):
            shots.append(dict(file=c["clip"], path=c["path"], tin=0.0, dur=d, seg=c, photo=True)); continue
        got, seg = window(c, d, own), c
        if got is None:
            nb = {order[j]["clip"] for j in (i - 1, i + 1) if 0 <= j < len(order)}
            for x in sorted((x for x in cands if x["stage"] == c["stage"] and x is not c),
                            key=lambda x: (x["clip"] in nb, -x["longest"])):
                got = window(x, d, own)
                if got: seg = x; break
        if got is None:      # last resort: seconds already shown in this video — but never shaken ones
            got = picker.best([c["clip"]], d, collections.defaultdict(list, {c["clip"]: shaky(c["clip"])}),
                              collections.defaultdict(list), 700, allow_slow=False)
        if got is None:
            print(f"   shot {i}: nothing steady left in {c['clip']} — dropped, the video is {d:.1f} s shorter")
            continue
        f, t, sp, ms, _ = got
        own[f].append((t, t + d + 0.3))
        shots.append(dict(file=f, tin=t, dur=d, seg=seg))
    return shots


# ------------------------------------------------------------------ render
ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TBrand,Arial,38,&H0023A6F5,&H0023A6F5,&H00000000,&H80000000,-1,0,0,0,100,100,6,0,1,3,1.5,8,60,60,560,1
Style: TPart,Arial,104,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,3,0,1,5,2.5,8,60,60,610,1
Style: TName,Arial,62,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,2,0,1,4,2,8,60,60,740,1
Style: TPartS,Arial,74,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,2,0,1,4,2,8,60,60,620,1
Style: TNameS,Arial,48,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,1.5,0,1,3,1.5,8,60,60,750,1
Style: Box,Arial,10,&H00000000,&H00000000,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
Style: EndBig,Arial,92,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,2,0,1,4,2,5,60,60,0,1
Style: EndSub,Arial,46,&H0023A6F5,&H0023A6F5,&H00000000,&H80000000,-1,0,0,0,100,100,2,0,1,3,1.5,5,60,60,0,1
Style: EndAddr,Arial,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,1,0,1,3,1.5,5,60,60,0,1
Style: Phone,Arial,46,&H0023A6F5,&H0023A6F5,&H00000000,&H64000000,-1,0,0,0,100,100,2,0,3,10,0,8,60,60,436,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


# Horizontal montage (--landscape): 1920x1080 for YouTube / the website when the footage is horizontal. The
# same styles moved for the wide frame — title top centre under the phone bar, end card centred.
LAND = False       # set by --landscape
NOSTAB = False     # set by --nostab, and by --any: no stabilisation at all (it shook clips it could not lock)


def frame():
    return (1920, 1080) if LAND else (1080, 1920)


def _land_head():
    import re as _re
    h = ASS_HEAD.replace("PlayResX: 1080\nPlayResY: 1920", "PlayResX: 1920\nPlayResY: 1080")
    # style -> (font size, MarginV)
    for name, size, mv in [("TBrand", 34, 110), ("TPart", 88, 150), ("TName", 52, 255), ("TPartS", 66, 160),
                           ("TNameS", 42, 245), ("EndBig", 84, 0), ("EndSub", 44, 0), ("EndAddr", 38, 0),
                           ("Phone", 40, 28)]:
        m = _re.search(rf"^Style: {name},Arial,(\d+),(.*),(\d+),1$", h, _re.M)
        h = h.replace(m.group(0), f"Style: {name},Arial,{size},{m.group(2)},{mv},1")
    return h


def make_ass(path, total, title, sub):
    """Title, phone bar and end card — the same styles and positions as the voiced videos (build.make_ass),
    all inside the Facebook 1:1 safe zone, without the captions and the music credit."""
    ts, e0 = build.ts, total - END
    big_style = "TPart" if len(title) <= 13 else "TPartS"
    sub_style = "TName" if len(sub) <= 22 else "TNameS"
    ev = [f"Dialogue: 2,{ts(0.15)},{ts(3.3)},TBrand,,0,0,0,,{{\\fad(300,350)}}CAR HAULER REPAIR HOUSTON",
          f"Dialogue: 2,{ts(0.25)},{ts(3.3)},{big_style},,0,0,0,,{{\\fad(300,350)}}{title}"]
    if sub: ev.append(f"Dialogue: 2,{ts(0.40)},{ts(3.3)},{sub_style},,0,0,0,,{{\\fad(300,350)}}{sub}")
    (bx, by), (sx, sy), (ax, ay) = (((960, 420), (960, 610), (960, 690)) if LAND else
                                    ((540, 860), (540, 1075), (540, 1160)))
    ev += [f"Dialogue: 2,{ts(e0 + 0.1)},{ts(total + 0.1)},EndBig,,0,0,0,,{{\\fad(350,0)\\pos({bx},{by})}}CAR HAULER\\NREPAIR HOUSTON",
           f"Dialogue: 2,{ts(e0 + 0.3)},{ts(total + 0.1)},EndSub,,0,0,0,,{{\\fad(350,0)\\pos({sx},{sy})}}CALL {build.PHONE}",
           f"Dialogue: 2,{ts(e0 + 0.5)},{ts(total + 0.1)},EndAddr,,0,0,0,,{{\\fad(350,0)\\pos({ax},{ay})}}{build.ADDRESS}",
           f"Dialogue: 3,{ts(0.0)},{ts(e0 + 0.2)},Phone,,0,0,0,,{{\\fad(400,300)}}CALL {build.PHONE}"]
    open(path, "w", encoding="utf-8").write((_land_head() if LAND else ASS_HEAD) + "\n".join(ev) + "\n")


PUSH = 0.07        # a slow push-in on key shots: 7 % closer over the shot


def push_in(n):
    """Filters for a smooth push-in over n frames on a 1080x1920 picture. zoompan crops whole pixels (a visible
    stutter — the earlier photo zoom shook); perspective resamples with sub-pixel precision, so the picture
    grows evenly frame by frame."""
    a = f"(1-1/(1+{PUSH}*on/{max(1, n - 1)}))/2"          # the share of the frame trimmed on each side
    return [f"perspective=x0='W*{a}':y0='H*{a}':x1='W*(1-{a})':y1='H*{a}':x2='W*{a}':y2='H*(1-{a})'"
            f":x3='W*(1-{a})':y3='H*(1-{a})':interpolation=cubic:eval=frame"]


def render_photo(s, out):
    """A still, held: cover-cropped if portrait, whole over a blurred copy if landscape, graded like the
    video. No zoom — ffmpeg's zoompan steps whole pixels per frame and the picture visibly shook. The photo
    goes through OpenCV first so the phone's EXIF rotation is applied (ffmpeg would show it on its side)."""
    import cv2
    n = round(s["dur"] * FPS)
    img = cv2.imread(s["path"])
    if img is None: raise RuntimeError(f"cannot read {s['file']}")
    tmp = out[:-4] + "_src.jpg"
    cv2.imwrite(os.path.join(build.WORK, tmp), img, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    h, w = img.shape[:2]
    vf = layout(w, h, small=False)
    if s.get("push"): vf += push_in(n)
    vf += [build.GRADE, "fps=30", "setpts=PTS-STARTPTS", "format=yuv420p"]
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", str(FPS), "-t", f"{s['dur'] + 0.2:.3f}",
                    "-i", tmp, "-an", "-vf", ",".join(vf), "-frames:v", str(n),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-g", "30", out],
                   check=True, cwd=build.WORK)


def layout(w, h, small=False):
    """Source picture -> the output frame. Same orientation: fill and centre-crop. Across orientations (a
    landscape clip in a vertical video, or the other way round): the whole picture over a blurred, darkened
    copy of itself — a 9:16 slice of a landscape clip keeps a third of it and looked "zoomed far in"."""
    W, H = frame()
    if (w > h) == (W > H) and not (small and not LAND):
        return [f"scale={W}:{H}:flags=lanczos:force_original_aspect_ratio=increase,crop={W}:{H}"]
    if not LAND: return build.fit_filters()
    return [f"split=2[fitbg][fitfg];[fitbg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
            f"boxblur=28:2,eq=brightness=-0.10:saturation=0.9[fitb];[fitfg]scale=-2:{H}:flags=lanczos[fitf];"
            "[fitb][fitf]overlay=(W-w)/2:(H-h)/2"]


def render_shot(s, out, trf):
    """One shot, 1080x1920, graded and stabilised like build.render, no audio."""
    if s.get("photo"): return render_photo(s, out)
    f = s["file"]
    n = round(s["dur"] * FPS)
    vf = []
    stab = not (f.startswith("DJI") or "DroneDirections" in build.src(f)) and not NOSTAB   # rule 3: drones as is
    if stab:
        # a shot the camera holds still is locked like a tripod shot (no drift at all); a pan is smoothed and
        # keeps going
        try: still = motion.span(f, build.src(f), s["tin"], s["tin"] + s["dur"])[0] == "static"
        except Exception: still = False
        # a handheld shot kept for what it shows: harder detection, a longer smoothing window and more room to
        # move the picture (optzoom crops the edges that come in)
        hand = not still and motion.handheld(f, build.src(f), s["tin"], s["tin"] + s["dur"])
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(s["tin"]), "-t", f"{s['dur'] + 0.3:.3f}",
                        "-i", build.src(f), "-vf", f"vidstabdetect=shakiness={10 if hand else 6}:accuracy=15:stepsize=6"
                        f"{':tripod=1' if still else ''}:result={trf}",
                        "-f", "null", "-"], check=True, cwd=build.WORK)
        shift = 0.08 if hand else 0.04
        vf.append(f"vidstabtransform=input={trf}:{'tripod=1' if still else 'smoothing=30' if hand else 'smoothing=14'}"
                  f":optzoom=1:zoomspeed=0.2:interpol=bicubic:maxshift={max(8, int(shift * min(build.dims(f))))}"
                  f":maxangle={0.08 if hand else 0.05}")
    w, h = build.dims(f)
    vf += layout(w, h, small=build.fit_mode(f))
    if s.get("push"):
        # only where the camera holds still: a push on a pan stacks two movements and looks restless
        try: hold = motion.span(f, build.src(f), s["tin"], s["tin"] + s["dur"])[0] == "static"
        except Exception: hold = False
        if hold: vf += push_in(n)
    vf += [build.GRADE, "unsharp=5:5:0.5:5:5:0.2" if min(build.dims(f)) < 720 else "null",
           "fps=30", "setpts=PTS-STARTPTS", "format=yuv420p"]
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(s["tin"]), "-t", f"{s['dur'] + 0.3:.3f}",
                    "-i", build.src(f), "-an", "-vf", ",".join(vf), "-frames:v", str(n),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-g", "30", out],
                   check=True, cwd=build.WORK)


def beat_grid(prefix):
    """(track name, offset, [beat times in the video]) — the boss's track the voice-over will carry
    (dub.find_track, same choice for the same project) and its beats as seconds from the video's start."""
    try:
        import dub
        f, name, off = dub.find_track(prefix)
        if not name: return None, 0.0, []
        bt = json.load(open(os.path.join(HERE, "beats", name + ".json")))
        return name, off, [round(b - off, 3) for b in bt if b - off > 0.5]
    except Exception:
        return None, 0.0, []


def on_beats(shots, beats):
    """Move every cut to the nearest beat (at most a quarter second away) so the cuts land on the music the
    voice-over will lay under them. A shot is never made shorter than 1 s."""
    t = 0.0
    for s in shots:
        end = t + s["dur"]
        if beats:
            b = min(beats, key=lambda x: abs(x - end))
            if abs(b - end) <= 0.26 and b - t >= 1.0: end = b
        s["dur"] = round((round(end * FPS) - round(t * FPS)) / FPS, 4)
        t = round(end * FPS) / FPS
    return shots


def render(prefix, shots, title, sub):
    track, toff, beats = beat_grid(prefix)
    on_beats(shots, beats)
    tag = 1
    while os.path.exists(os.path.join(build.OUT, f"CHRH_{prefix.capitalize()}_montage_v{tag}.mp4")): tag += 1
    out = os.path.join(build.OUT, f"CHRH_{prefix.capitalize()}_montage_v{tag}.mp4")
    d = f"m_{prefix}"
    full = os.path.join(build.WORK, d)
    shutil.rmtree(full, ignore_errors=True); os.makedirs(full)
    names = []
    for i, s in enumerate(shots):
        print(f"  shot {i + 1}/{len(shots)}  {s['file']} @{s['tin']:.2f} {s['dur']:.1f}s")
        render_shot(s, f"{d}/{i:02d}.mp4", f"{d}/{i:02d}.trf")
        names.append(f"{d}/{i:02d}.mp4")
    # the end card's black: its own piece, encoded like the shots so the concat stays a straight copy
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s={frame()[0]}x{frame()[1]}:r={FPS}",
                    "-frames:v", str(round(END * FPS)), "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-pix_fmt", "yuv420p", "-g", "30", f"{d}/end.mp4"], check=True, cwd=build.WORK)
    names.append(f"{d}/end.mp4")
    open(os.path.join(full, "list.txt"), "w", encoding="utf-8").write("".join(f"file '{n.split('/')[-1]}'\n" for n in names))
    total = (sum(round(s["dur"] * FPS) for s in shots) + round(END * FPS)) / FPS
    make_ass(os.path.join(full, "over.ass"), total, title, sub)
    # one pass over the joined shots: overlays + fades; relative paths, ffmpeg runs in work\ (a drive colon
    # breaks filter arguments on Windows)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", f"{d}/list.txt",
                    "-vf", f"ass={d}/over.ass,fade=t=in:st=0:d=0.4,fade=t=out:st={total - 0.6:.3f}:d=0.6",
                    "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart", out], check=True, cwd=build.WORK)
    shutil.rmtree(full, ignore_errors=True)       # several hundred MB of pieces; the video is what counts
    if track:     # for [A]: the same track from the same second, so the cuts fall on its beats
        json.dump({"track": track, "offset": toff}, open(os.path.splitext(out)[0] + ".music.json", "w"))
    try:
        import contact
        contact.sheet(out, build.OUT, 6, 4)
    except Exception as e:
        print(f"(no contact sheet: {e})")
    return out, total


# ------------------------------------------------------------------ run
def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args: sys.exit("usage: python pipeline\\montage.py PREFIX [--seconds 30] [--dry]")
    prefix = args[0].lower()
    seconds = 30.0
    if "--seconds" in sys.argv:
        try: seconds = float(sys.argv[sys.argv.index("--seconds") + 1])
        except Exception: sys.exit("--seconds wants a number")
    dry = "--dry" in sys.argv
    global LAND, NOSTAB
    if "--any" in sys.argv:
        motion.ANY = NOSTAB = True
        print("all footage allowed: no shake / blur / dull filtering, no stabilisation (--any)")
    if "--nostab" in sys.argv: NOSTAB = True
    if "--landscape" in sys.argv:
        LAND = True; print("horizontal video 1920x1080 (--landscape)")
    # run as a script this file is __main__, while gemini_edit renders through the imported module "montage"
    # — a second copy with its own globals; the switches must reach that one too
    import montage as _m
    _m.LAND, _m.NOSTAB = LAND, NOSTAB
    import gemini
    use_gemini = bool(gemini.key()) and "--claude" not in sys.argv     # the model that watches the video
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key and not use_gemini:
        sys.exit('no API key. In PowerShell:  setx GEMINI_API_KEY "..."  (or ANTHROPIC_API_KEY for the older path)')

    L = autoplan.apply_lib(); autoplan.refresh_footage()
    C = L["clips"]
    # Every clip of the project is used. The auto-tagger switches clips off on a guess ("outdoor painting",
    # "someone else's edit") and those guesses kept throwing out good footage; for a montage of one job the
    # shop's own clips are the material. Kept off: a clip switched off by hand, and a file that cannot be read.
    back = [n for n in sorted(C) if in_project(n, prefix) and n in build.FILES and not C[n].get("enabled")
            and not C[n].get("manual") and not str(C[n].get("reason", "")).startswith(("could not", "error"))]
    if back:
        for n in back:
            C[n]["auto_reason"] = C[n].get("reason", ""); C[n].update(enabled=True, reason="")
            print(f"switched back on: {n} (the auto-tagger had it off: {C[n]['auto_reason'] or 'no reason'})")
        autoplan.save_lib(L); L = autoplan.apply_lib(); C = L["clips"]
    names = [n for n in sorted(C) if in_project(n, prefix) and C[n].get("enabled") and n in build.FILES]
    if not names: sys.exit(f"no enabled clips starting with '{prefix}' — scan and describe them first (menu step 1)")
    note, pins = "", []
    try:
        cur = json.load(open(CURRENT, encoding="utf-8"))
        note = cur.get("notes", {}).get(prefix, ""); pins = cur.get("pins", {}).get(prefix, [])
    except Exception: pass
    if use_gemini:
        # Gemini watches the clips themselves: no text descriptions, no Claude
        ordered = "numbered in the order" in note.lower()
        if "--ordered" in sys.argv: ordered = True
        if "--unordered" in sys.argv: ordered = False
        import gemini_edit
        r = gemini_edit.run(prefix, names, find_photos(prefix), seconds, ordered, note, dry=dry,
                            fresh="--fresh" in sys.argv, pins=pins)
        if r: print(f"\ndone: output\\{os.path.basename(r[0])}  ({r[1]:.1f} s, no sound)")
        return
    missing = [n for n in names if not C[n].get("segments")]
    if missing:
        print(f"{len(missing)} clip(s) not described yet, describing the project…")
        if describe.describe_project(names, L, key, note=note, prefix=prefix) is None:
            describe.describe(missing, L, key, note=note)
        L = autoplan.apply_lib(); C = L["clips"]

    photos = find_photos(prefix)
    if photos:
        try: describe_photos(photos, L, key, note)
        except Exception as e: print(f"photos not described ({e}); building without them")
    cands, ordered = segments(C, names)
    cands = add_photos(cands, photos, L)
    # asked again at montage time: the note from step 1 may say nothing, or the wrong thing
    if "--ordered" in sys.argv: ordered = True
    if "--unordered" in sys.argv: ordered = False
    if not cands: sys.exit("no usable stretches in these clips")
    durs = durations(seconds - END, prefix)      # the black end card takes the last END seconds
    # Do not ask for more shots than the footage holds without showing the same picture again: a clip gives
    # at most MAX_PER_CLIP shots (fewer if it has fewer stretches, a short one gives one), a photo one. Three
    # clips cannot fill 30 s — padding them out was half a video of one scene. Shorter beats repeated.
    cap = sum(quota(cands).values())
    if cap < len(durs):
        durs = durs[:cap]
        print(f"! the footage holds about {sum(durs):.0f} s without repeats — making a {sum(durs):.0f} s video "
              f"instead of {seconds:.0f} s (more clips or photos give a longer one)")
    print(f"{prefix}: {len(names)} clip(s), {sum(1 for c in cands if c.get('photo'))} photo(s), "
          f"{len(cands)} usable stretch(es), {len(durs)} shots for {seconds:.0f} s"
          + (" — clip numbers give the order" if ordered else ""))

    order, title, sub, durs = plan(prefix, cands, ordered, durs, note, key)
    print(f"\ntitle: {title}" + (f" / {sub}" if sub else ""))
    t = 0.0
    for i, (c, d) in enumerate(zip(order, durs)):
        print(f"  {i:2d} {t:5.1f}s {d:.1f}s  [{c['stage']:6s}] {c['clip'][:26]:26s} {c['a']:.0f}-{c['b']:.0f}s  "
              f"{c['shows'][:60]}")
        t += d
    if dry: return

    shots = place(order, durs, cands)
    if shots: shots[0]["push"] = shots[-1]["push"] = True      # the damage and the result, slowly closer
    out, total = render(prefix, shots, title, sub)
    rp = os.path.splitext(out)[0] + "_plan.txt"
    with open(rp, "w", encoding="utf-8") as fh:
        fh.write(f"{prefix}  {title} / {sub}\n\n")
        t = 0.0
        for i, s in enumerate(shots):
            c = s["seg"]
            fh.write(f"{i:2d} {t:5.1f}s {s['dur']:.1f}s [{c['stage']}] {s['file']} @{s['tin']:.2f}  {c['shows']}\n")
            t += s["dur"]
    print(f"\ndone: output\\{os.path.basename(out)}  ({total:.1f} s, no sound)")


if __name__ == "__main__":
    main()
