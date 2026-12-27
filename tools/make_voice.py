"""Record every comedic line from web/index.html as a small MP3, so voice works
on devices with no TTS engine. Free Microsoft Edge voices, run once per line
change:  python tools/make_voice.py [--force]
Output: web/voice/*.mp3 (served by the bridge at /voice/)."""
import ast
import asyncio
import json
import os
import random
import re
import sys
import zlib

import edge_tts

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "web", "voice")
PAGE = os.path.join(ROOT, "web", "index.html")
CHAMPS = os.path.join(ROOT, "cache", "champions.json")
ITEMS = os.path.join(ROOT, "cache", "itemdata.json")
VOICE = {"en": "en-US-BrianNeural", "ar": "ar-EG-ShakirNeural"}
# natural pace with a little per-clip variation so lines do not sound like one
# monotone robot reading the same take (crc32 of the filename keeps it repeatable)
TUNE = {"en": {"rate": 3, "jitter": 4, "pitch": 0, "pjitter": 3},
        "ar": {"rate": 2, "jitter": 4, "pitch": -3, "pjitter": 3}}


def delivery(fname, lang):
    """(rate, pitch) strings for edge-tts, varied per clip but always the same."""
    t = TUNE[lang]
    rng = random.Random(zlib.crc32(fname.encode("utf-8")))
    rate = int(round(t["rate"] + rng.uniform(-t["jitter"], t["jitter"])))
    pitch = int(round(t["pitch"] + rng.uniform(-t["pjitter"], t["pjitter"])))
    return "%+d%%" % rate, "%+dHz" % pitch
ITEM_MIN_COST = 1000
COUNTS = {2: {"en": "Two", "ar": "اتنين"}, 3: {"en": "Three", "ar": "تلاتة"},
          4: {"en": "Four", "ar": "أربعة"}, 5: {"en": "Five", "ar": "خمسة"},
          # gold amounts spoken by the "you have {n} gold" line (5% buckets)
          1000: {"en": "One thousand", "ar": "ألف"},
          1500: {"en": "One thousand five hundred", "ar": "ألف وخمسمية"},
          2000: {"en": "Two thousand", "ar": "ألفين"},
          2500: {"en": "Two thousand five hundred", "ar": "ألفين وخمسمية"},
          3000: {"en": "Three thousand", "ar": "تلات آلاف"},
          3500: {"en": "Three thousand five hundred", "ar": "تلات آلاف وخمسمية"},
          4000: {"en": "Four thousand", "ar": "أربع آلاف"},
          4500: {"en": "Four thousand five hundred", "ar": "أربع آلاف وخمسمية"},
          5000: {"en": "Five thousand", "ar": "خمس آلاف"},
          6000: {"en": "Six thousand", "ar": "ست آلاف"},
          7000: {"en": "Seven thousand", "ar": "سبع آلاف"},
          8000: {"en": "Eight thousand", "ar": "تمن آلاف"},
          9000: {"en": "Nine thousand", "ar": "تسع آلاف"},
          10000: {"en": "Ten thousand", "ar": "عشر آلاف"},
          12000: {"en": "Twelve thousand", "ar": "اتناشر ألف"}}
PLACEHOLDER = re.compile(r"\{[a-z]+\}")
FORCE = "--force" in sys.argv


def pools_from_page():
    src = open(PAGE, encoding="utf-8").read()
    start = src.index("const SAY = {")
    end = src.index("\n};", start)
    body = src[start:end]
    pools = {}
    cur = None
    for raw in body.splitlines()[1:]:
        m = re.match(r"^\s{2}(\w+):\s*\[\s*$", raw)
        if m:
            cur = m.group(1)
            pools[cur] = []
            continue
        m = re.match(r"^\s{2}\],?\s*$", raw)
        if m:
            cur = None
            continue
        if cur is None:
            continue
        line = raw.strip().rstrip(",")
        if line.startswith("["):
            pair = ast.literal_eval(line)
            if not (isinstance(pair, list) and len(pair) == 2):
                raise ValueError("bad line in %s: %r" % (cur, raw))
            pools[cur].append(pair)
    return pools


def clean_seg(text):
    text = text.strip()
    text = re.sub(r"^[\s\.،,;؛:?!]+", "", text).strip()
    return text


def sayable(name):
    return name.replace(" & ", " and ")


def jobs(pools):
    out = []
    for pool, lines in pools.items():
        for i, pair in enumerate(lines):
            for li, lang in enumerate(("en", "ar")):
                tmpl = pair[li]
                parts = PLACEHOLDER.split(tmpl)
                for k, seg in enumerate(parts):
                    text = clean_seg(seg)
                    if not text:
                        continue
                    out.append(("p_%s_%d_%s_%d.mp3" % (pool.lower(), i, lang, k), text, VOICE[lang], lang))
    names = set()
    if os.path.exists(CHAMPS):
        dd = json.load(open(CHAMPS, encoding="utf-8"))
        for v in dd.values():
            if isinstance(v, dict) and v.get("name") and v.get("icon"):
                names.add(v["name"])
        names.update((dd.get("__by_key__") or {}).values())
        if "Wukong" not in names and "MonkeyKing" in dd:
            names.add("Wukong")
    else:
        print("WARNING: no champions cache, skipping champion names")
    slugs = {}
    for name in sorted(names):
        slug = re.sub(r"[^a-z0-9]+", "", name.lower())
        if not slug:
            continue
        if slug in slugs and slugs[slug] != name:
            print("WARNING: champion slug clash", slug, slugs[slug], name)
        slugs[slug] = name
    for slug, name in sorted(slugs.items()):
        for lang in ("en", "ar"):
            out.append(("n_%s_%s.mp3" % (lang, slug), sayable(name), VOICE[lang], lang))
    for n, words in COUNTS.items():
        for lang in ("en", "ar"):
            out.append(("c_%s_%d.mp3" % (lang, n), words[lang], VOICE[lang], lang))
    if os.path.exists(ITEMS):
        items = json.load(open(ITEMS, encoding="utf-8")).get("items") or {}
        for iid, it in items.items():
            if (it.get("name") and it.get("finished") and it.get("buyable")
                    and it.get("rift") and it.get("total", 0) >= ITEM_MIN_COST):
                out.append(("i_en_%s.mp3" % iid, sayable(it["name"]), VOICE["en"], "en"))
    else:
        print("WARNING: no item cache, skipping item names")
    return out


async def synth(job, sem, failures):
    fname, text, voice, lang = job
    rate, pitch = delivery(fname, lang)
    path = os.path.join(OUT, fname)
    if not FORCE and os.path.exists(path) and os.path.getsize(path) > 500:
        return
    async with sem:
        for attempt in range(4):
            try:
                c = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
                await c.save(path)
                if os.path.getsize(path) > 500:
                    return
                raise RuntimeError("tiny file")
            except Exception as e:
                if attempt == 3:
                    failures.append((fname, text, repr(e)))
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                else:
                    await asyncio.sleep(1.5 * (attempt + 1))


async def main():
    os.makedirs(OUT, exist_ok=True)
    pools = pools_from_page()
    all_jobs = jobs(pools)
    print("pools:", len(pools), "lines:", sum(len(v) for v in pools.values()), "clips:", len(all_jobs))
    sem = asyncio.Semaphore(4)
    failures = []
    done = 0
    for chunk_start in range(0, len(all_jobs), 40):
        chunk = all_jobs[chunk_start:chunk_start + 40]
        await asyncio.gather(*(synth(j, sem, failures) for j in chunk))
        done += len(chunk)
        print("  %d / %d" % (done, len(all_jobs)), flush=True)
    files = [f for f in os.listdir(OUT) if f.endswith(".mp3")]
    total = sum(os.path.getsize(os.path.join(OUT, f)) for f in files)
    print("files in web/voice: %d, %.1f MB" % (len(files), total / 1048576.0))
    if failures:
        print("FAILED %d:" % len(failures))
        for f in failures[:20]:
            print(" ", f)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
