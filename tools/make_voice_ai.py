"""Regenerate every bundled voice clip with local VoxCPM2 (free, Apache-2.0,
runs on the RTX 3070 Ti). The clip names and texts come from
tools/make_voice.py so the page needs no changes except the cache-busting
version tag.

Run with the voice venv:
    cache/voxenv/Scripts/python.exe tools/make_voice_ai.py --refs-only
    cache/voxenv/Scripts/python.exe tools/make_voice_ai.py --limit 10
    cache/voxenv/Scripts/python.exe tools/make_voice_ai.py --publish

Outputs go to cache/voice_ai_out/ first; --publish copies them over web/voice
after backing the old clips up to cache/voice_edge_backup. Clips that fail
generation keep their old file (fallback), and reruns resume where they left
off unless --force is passed.
"""
import argparse
import os
import random
import sys
import time
import zlib

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOICE_DIR = os.path.join(ROOT, "web", "voice")
OUT_DIR = os.path.join(ROOT, "cache", "voice_ai_out")
REF_DIR = os.path.join(ROOT, "cache", "voice_ref")
BACKUP_DIR = os.path.join(ROOT, "cache", "voice_edge_backup")
MODEL_DIR = os.path.join(ROOT, "cache", "voxmodel")
LOG_PATH = os.path.join(ROOT, "cache", "voice_ai_failed.txt")

HF_REPO = "openbmb/VoxCPM2"
SR = 48000

REF_SPECS = {
    "en": {
        "desc": ("A funny, lively American man in his late twenties, warm, casual, "
                 "energetic voice, clear and natural"),
        "text": ("Hey buddy, where are you going? Hold up a second, I am still tying "
                 "my shoes! And if the dragon spawns, do not let them take it for free!"),
        "seeds": [1801, 1802, 1803, 1804],
    },
    "ar": {
        "desc": ("A funny, lively Egyptian man from Cairo in his late twenties, warm, "
                 "casual, energetic voice, speaking Egyptian Arabic dialect"),
        "text": ("يا صاحبي إنت رايح فين؟ استنى عليّا شوية، أنا لسه بربط الجزم! "
                 "ولو الدراجون نزل، متسيبهوش ياخده ببلاش!"),
        "seeds": [1801, 1802, 1803, 1804],
    },
    "en_b": {
        "desc": ("A deep, booming American sports commentator and wrestling announcer, "
                 "theatrical, hyped and fast-talking"),
        "text": ("Ladies and gentlemen! What a play! He came out of nowhere and took him "
                 "down! Somebody stop this man before he ends the whole game!"),
        "seeds": [2101, 2102, 2103, 2104],
    },
    "en_c": {
        "desc": ("A sassy, confident American woman in her late twenties, sharp, "
                 "playful, teasing and dramatic"),
        "text": ("Oh honey, please! You call that a fight? I have seen better plays in "
                 "a tutorial video! Sit down and try again, sweetheart!"),
        "seeds": [2201, 2202, 2203, 2204],
    },
    "en_d": {
        "desc": ("A grumpy old American football coach, gravelly deep voice, tired, "
                 "sarcastic and annoyed"),
        "text": ("Listen to me, son! You are making the same mistake again! Farm first, "
                 "fight later, and stop dying for nothing out there!"),
        "seeds": [2301, 2302, 2303, 2304],
    },
    "ar_b": {
        "desc": ("A deep, booming Egyptian football commentator, theatrical, hyped and "
                 "fast-talking, speaking Egyptian Arabic dialect"),
        "text": ("يا جماعة الخير! إيه الهجمة الجامدة دي! جه من وراه وخده على غفلة! "
                 "حد يوقفه بقى قبل ما يخلص الماتش كله!"),
        "seeds": [2101, 2102, 2103, 2104],
    },
    "ar_c": {
        "desc": ("A sassy, confident Egyptian woman from Cairo, sharp, playful, "
                 "teasing and dramatic, speaking Egyptian Arabic dialect"),
        "text": ("يا حبيبي بلاش كده! هو ده كلام؟ أنا شفت أحسن من كده في فيديوهات "
                 "التعليم! اقعد مكانك بقى وجرب تاني يا حبيبي!"),
        "seeds": [2201, 2202, 2203, 2204],
    },
    "ar_d": {
        "desc": ("A grumpy old Egyptian uncle, gravelly deep voice, tired, sarcastic "
                 "and annoyed, speaking Egyptian Arabic dialect"),
        "text": ("اسمع كلامي يا بني! إنت بتغلط نفس الغلطة كل مرة! فارم الأول، وخلي "
                 "الفايت بعدين، وبطّل تموت على الفاضي كده!"),
        "seeds": [2301, 2302, 2303, 2304],
    },
}


def alt_from_page():
    """Parse VOICE_ALT from the page: pool -> string of letters per line."""
    import re
    src = open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
    start = src.index("const VOICE_ALT = {")
    end = src.index("\n};", start)
    out = {}
    for m in re.finditer(r"(\w+):\s*'([a-z.]+)'", src[start:end]):
        out[m.group(1)] = m.group(2)
    return out


def clip_jobs():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import edge_tts  # noqa: F401
    except Exception:
        # make_voice only needs edge_tts when it synthesizes; we reuse its parser
        import types
        sys.modules["edge_tts"] = types.ModuleType("edge_tts")
    import make_voice
    pools = make_voice.pools_from_page()
    jobs = make_voice.jobs(pools)
    out = [(fname, text, lang, lang) for fname, text, _voice, lang in jobs
           if fname.startswith("p_")]
    alt = alt_from_page()
    for pool, lines in pools.items():
        letters = alt.get(pool) or ""
        for i, pair in enumerate(lines):
            v = letters[i] if i < len(letters) else "."
            if v not in ("b", "c", "d"):
                continue
            for li, lang in enumerate(("en", "ar")):
                parts = make_voice.PLACEHOLDER.split(pair[li])
                for k, seg in enumerate(parts):
                    text = make_voice.clean_seg(seg)
                    if not text:
                        continue
                    fname = "p_%s_%d_%s_%s_%d.mp3" % (pool.lower(), i, lang, v, k)
                    out.append((fname, text, lang, lang + "_" + v))
    return out


def trim_fade(wav, sr=SR):
    import librosa
    y = np.asarray(wav, dtype=np.float32).reshape(-1)
    if not len(y):
        return y, 0.0
    y, idx = librosa.effects.trim(y, top_db=38, frame_length=1024, hop_length=256)
    if len(y) > int(sr * 0.05):
        fringe = int(sr * 0.012)
        ramp = np.linspace(0.0, 1.0, fringe, dtype=np.float32)
        y[:fringe] *= ramp
        y[-fringe:] *= ramp[::-1]
    peak = float(np.max(np.abs(y))) if len(y) else 0.0
    if peak > 0.0:
        y = y * (0.92 / peak)
    return y.astype(np.float32), len(y) / float(sr)


def encode_mp3(wav, sr, path, bitrate=64):
    import lameenc
    pcm = np.clip(wav, -1.0, 1.0)
    pcm = (pcm * 32767.0).astype("<i2")
    enc = lameenc.Encoder()
    enc.set_bit_rate(bitrate)
    enc.set_in_sample_rate(sr)
    enc.set_channels(1)
    enc.set_quality(2)
    data = enc.encode(pcm.tobytes()) + enc.flush()
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return len(data)


def load_model(device):
    import torch
    from voxcpm import VoxCPM
    if device.startswith("cuda") and not torch.cuda.is_available():
        raise SystemExit("CUDA is not available in this venv")
    # Clips are short; a 1024-token KV cache is plenty and saves ~260 MB of
    # the 8 GB card (the default 8192-token static cache is sized for long form).
    from voxcpm.modules.minicpm4.model import MiniCPMModel
    orig_setup = MiniCPMModel.setup_cache

    def small_setup(self, batch_size, max_length, dev, dtype):
        return orig_setup(self, batch_size, min(int(max_length), 1024), dev, dtype)

    MiniCPMModel.setup_cache = small_setup
    print("loading VoxCPM2 from", MODEL_DIR, "on", device, flush=True)
    t0 = time.time()
    model = VoxCPM.from_pretrained(
        MODEL_DIR,
        load_denoiser=False,
        optimize=False,
        device=device,
    )
    print("model ready in %.1fs" % (time.time() - t0), flush=True)
    return model


def generate_refs(model, force=False):
    import soundfile as sf
    os.makedirs(REF_DIR, exist_ok=True)
    import torch
    for lang in REF_SPECS:
        spec = REF_SPECS[lang]
        out_wav = os.path.join(REF_DIR, "%s.wav" % lang)
        if os.path.exists(out_wav) and not force:
            print("ref exists:", out_wav, flush=True)
            continue
        prompt = "(%s)%s" % (spec["desc"], spec["text"])
        best = None
        for seed in spec["seeds"]:
            torch.manual_seed(seed)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(seed)
            t0 = time.time()
            wav = model.generate(
                text=prompt,
                cfg_value=2.0,
                inference_timesteps=10,
                retry_badcase=True,
                retry_badcase_max_times=2,
            )
            y, dur = trim_fade(wav)
            rms = float(np.sqrt(np.mean(np.square(y)))) if len(y) else 0.0
            cand = os.path.join(REF_DIR, "%s_seed%d.wav" % (lang, seed))
            sf.write(cand, y, SR, subtype="PCM_16")
            print("  ref %s seed %d: %.2fs rms %.3f (%.1fs gen)" % (
                lang, seed, dur, rms, time.time() - t0), flush=True)
            if 6.0 <= dur <= 14.0 and rms > 0.03:
                best = (cand, dur)
                break
        if best is None:
            raise SystemExit("no usable %s reference voice was generated" % lang)
        os.replace(best[0], out_wav)
        with open(os.path.join(REF_DIR, "%s.txt" % lang), "w", encoding="utf-8") as f:
            f.write(prompt)
        print("chosen %s ref: %.2fs" % (lang, best[1]), flush=True)


def sane(text, dur):
    chars = max(1, len(text.replace(" ", "")))
    expected = max(0.35, chars * 0.072)
    return (0.25 * expected - 0.15) <= dur <= (2.8 * expected + 0.7)


def game_in_progress():
    try:
        import json
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:8080/state", timeout=2) as r:
            return json.load(r).get("status") in ("in_game", "champ_select")
    except Exception:
        return False


def generate_clips(model, jobs, refs, force=False, only_lang=None, bitrate=64):
    import torch
    os.makedirs(OUT_DIR, exist_ok=True)
    failed = []
    done = 0
    todo = [(f, t, lg, rk) for f, t, lg, rk in jobs if (not only_lang or lg == only_lang)]
    total = len(todo)
    t_start = time.time()
    audio_total = 0.0
    for fname, text, lang, refkey in todo:
        out_path = os.path.join(OUT_DIR, fname)
        if os.path.exists(out_path) and os.path.getsize(out_path) > 800 and not force:
            done += 1
            continue
        if game_in_progress():
            print("GAME_STARTED: stopping voice generation to keep the game smooth; "
                  "rerun the same command to resume (%d/%d in this run)" % (done, total),
                  flush=True)
            break
        seed = zlib.crc32(fname.encode("utf-8")) & 0x7FFFFFFF
        ok = False
        last_err = ""
        for attempt in range(3):
            try:
                torch.manual_seed(seed + attempt * 7919)
                if torch.cuda.is_available():
                    torch.cuda.manual_seed_all(seed + attempt * 7919)
                wav = model.generate(
                    text=text,
                    reference_wav_path=refs[refkey],
                    cfg_value=2.0,
                    inference_timesteps=10,
                    retry_badcase=True,
                    retry_badcase_max_times=2,
                )
                y, dur = trim_fade(wav)
                rms = float(np.sqrt(np.mean(np.square(y)))) if len(y) else 0.0
                if dur < 0.15 or rms < 0.015:
                    last_err = "tiny/silent dur=%.2f rms=%.3f" % (dur, rms)
                    continue
                if not sane(text, dur):
                    last_err = "odd dur=%.2f for %d chars" % (dur, len(text))
                    continue
                encode_mp3(y, SR, out_path, bitrate)
                audio_total += dur
                ok = True
                break
            except Exception as e:
                last_err = "%s: %s" % (type(e).__name__, e)
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
        done += 1
        if not ok:
            failed.append((fname, text, last_err))
            print("FAIL %s (%s) %s" % (fname, text[:50], last_err), flush=True)
        if done % 10 == 0 or not ok:
            el = time.time() - t_start
            print("%d / %d  (%.0fs elapsed, %.1fs audio, %.2fx realtime)" % (
                done, total, el, audio_total, el / max(audio_total, 0.01)), flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        for fname, text, err in failed:
            f.write("%s\t%s\t%s\n" % (fname, err, text))
    print("DONE %d/%d, failed %d, %.1fs audio" % (done - len(failed), total,
                                                  len(failed), audio_total), flush=True)
    return failed


def publish():
    import shutil
    new = sorted(f for f in os.listdir(OUT_DIR) if f.endswith(".mp3"))
    if not new:
        raise SystemExit("no generated clips in " + OUT_DIR)
    if not os.path.isdir(BACKUP_DIR):
        os.makedirs(BACKUP_DIR, exist_ok=True)
        for f in os.listdir(VOICE_DIR):
            if f.endswith(".mp3"):
                shutil.copy2(os.path.join(VOICE_DIR, f), os.path.join(BACKUP_DIR, f))
        print("backed up old clips to", BACKUP_DIR)
    for f in new:
        shutil.copy2(os.path.join(OUT_DIR, f), os.path.join(VOICE_DIR, f))
    total = sum(os.path.getsize(os.path.join(VOICE_DIR, f))
                for f in os.listdir(VOICE_DIR) if f.endswith(".mp3"))
    count = len([f for f in os.listdir(VOICE_DIR) if f.endswith(".mp3")])
    print("published %d new clips; web/voice now %d mp3, %.1f MB" % (
        len(new), count, total / 1048576.0))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refs-only", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--lang", choices=["en", "ar"])
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--bitrate", type=int, default=64)
    args = ap.parse_args()
    if args.publish:
        publish()
        return
    os.makedirs(MODEL_DIR, exist_ok=True)
    from huggingface_hub import snapshot_download
    if not os.path.exists(os.path.join(MODEL_DIR, "config.json")):
        print("downloading", HF_REPO, "to", MODEL_DIR, flush=True)
        snapshot_download(repo_id=HF_REPO, local_dir=MODEL_DIR)
    model = load_model(args.device)
    generate_refs(model, force=args.force)
    if args.refs_only:
        return
    jobs = clip_jobs()
    if args.limit:
        jobs = jobs[:args.limit]
    refs = {k: os.path.join(REF_DIR, k + ".wav") for k in REF_SPECS}
    generate_clips(model, jobs, refs, force=args.force, only_lang=args.lang,
                   bitrate=args.bitrate)


if __name__ == "__main__":
    main()
