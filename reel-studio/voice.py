"""Speak each shot's narration: one WAV per shot plus its length.

    python voice.py jobs/<name> [--force] [--engine kokoro|chatterbox|say]

Writes audio/01.wav, 02.wav ... (24 kHz mono, 16-bit) and audio/durations.json.
Each WAV is the speech plus 0.25 s of breathing room, rounded up to a whole
1/12 s so shots line up exactly with video frames at 12 and 24 fps.

Engines:
  kokoro      default. pip install kokoro soundfile ; brew install espeak-ng
  chatterbox  optional, via mlx-audio (pip install mlx-audio). "voice" is a
              reference WAV of your own voice, or "default". Model id from
              $CHATTERBOX_MODEL.
  say         macOS built-in voice. Zero install; for testing the pipeline.
"""

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import wave

import spec

SR = 24000
GRID = 1 / 12          # shot lengths snap to this grid (works for 12 and 24 fps)

_kokoro_pipes = {}


def shot_hash(voice, narration):
    key = f"{voice.get('engine')}|{voice.get('voice')}|{voice.get('speed')}|{narration}"
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def write_wav(path, samples_int16):
    """samples_int16: bytes of little-endian int16 mono at SR."""
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(samples_int16)


def read_wav_frames(path):
    with wave.open(path, "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2, path
        return w.readframes(w.getnframes())


def to_standard_wav(src, dst):
    """Any audio file -> 24 kHz mono s16 WAV via ffmpeg."""
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-ac", "1", "-ar", str(SR),
                    "-sample_fmt", "s16", dst], check=True)


# --- engines: each returns (raw int16 bytes at SR, word timings or None) ---------

def speak_kokoro(text, voice, speed):
    import numpy as np
    from kokoro import KPipeline
    lang = voice[0] if voice and voice[0] in "abefhijpz" else "a"
    if lang not in _kokoro_pipes:
        _kokoro_pipes[lang] = KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M")
    pipe = _kokoro_pipes[lang]
    pieces, words, offset = [], [], 0.0
    for result in pipe(text, voice=voice, speed=speed):
        audio = getattr(result, "audio", None)
        if audio is None:
            continue
        a = audio.detach().cpu().numpy() if hasattr(audio, "detach") else np.asarray(audio)
        for tok in getattr(result, "tokens", None) or []:
            st, en = getattr(tok, "start_ts", None), getattr(tok, "end_ts", None)
            if st is not None and en is not None and tok.text.strip() and any(ch.isalnum() for ch in tok.text):
                words.append([tok.text, round(offset + st, 3), round(offset + en, 3)])
        pieces.append(a)
        offset += len(a) / SR
    if not pieces:
        raise RuntimeError("Kokoro returned no audio")
    a = np.concatenate(pieces)
    if float(np.abs(a).max()) < 1e-4:
        raise RuntimeError("Kokoro produced silence (see the plan's note on MLX builds)")
    pcm = (np.clip(a, -1, 1) * 32767).astype("<i2").tobytes()
    return pcm, (words or None)


def speak_say(text, voice, speed):
    tmp = tempfile.mkdtemp()
    try:
        aiff, out = os.path.join(tmp, "s.aiff"), os.path.join(tmp, "s.wav")
        cmd = ["say", "-r", str(int(180 * speed)), "-o", aiff, text]
        if voice and "_" not in voice and voice != "default":   # skip Kokoro-style ids
            cmd[1:1] = ["-v", voice]
        subprocess.run(cmd, check=True)
        to_standard_wav(aiff, out)
        return read_wav_frames(out), None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def speak_chatterbox(text, voice, speed):
    try:
        from mlx_audio.tts.generate import generate_audio
    except ImportError as e:
        raise RuntimeError("chatterbox needs mlx-audio: pip install mlx-audio") from e
    model = os.environ.get("CHATTERBOX_MODEL", "mlx-community/chatterbox-fp16")
    tmp = tempfile.mkdtemp()
    try:
        prefix = os.path.join(tmp, "cb")
        kwargs = dict(text=text, model_path=model, file_prefix=prefix, audio_format="wav",
                      join_audio=True, verbose=False, speed=speed)
        if voice and voice != "default":
            ref = voice if os.path.isabs(voice) else os.path.join(spec.ROOT, voice)
            if not os.path.exists(ref):
                raise RuntimeError(f"chatterbox reference voice not found: {ref}")
            kwargs["ref_audio"] = ref
        generate_audio(**kwargs)
        produced = [f for f in os.listdir(tmp) if f.endswith(".wav")]
        if not produced:
            raise RuntimeError("mlx-audio wrote no WAV file")
        out = os.path.join(tmp, "std.wav")
        to_standard_wav(os.path.join(tmp, sorted(produced)[0]), out)
        return read_wav_frames(out), None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


ENGINES = {"kokoro": speak_kokoro, "say": speak_say, "chatterbox": speak_chatterbox}


def trim_silence(pcm, threshold=300):
    """Drop leading/trailing near-silence (keeps 40 ms of each)."""
    import array
    a = array.array("h", pcm)
    keep = int(0.04 * SR)
    start = next((i for i, v in enumerate(a) if abs(v) > threshold), 0)
    end = next((i for i in range(len(a) - 1, -1, -1) if abs(a[i]) > threshold), len(a) - 1)
    s, e = max(0, start - keep), min(len(a), end + keep)
    return a[s:e].tobytes(), s / SR


def synthesize(reel, job_dir, force=False, engine=None):
    voice = dict(reel["voice"])
    if engine:
        voice["engine"] = engine
    audio_dir = os.path.join(job_dir, "audio")
    os.makedirs(audio_dir, exist_ok=True)
    meta_path = os.path.join(audio_dir, "durations.json")
    meta = {}
    if os.path.exists(meta_path) and not force:
        with open(meta_path) as f:
            meta = json.load(f)
    speak = ENGINES[voice["engine"]]
    out = {}
    for shot in reel["shots"]:
        sid = str(shot["id"])
        wav = os.path.join(audio_dir, f"{int(sid):02d}.wav")
        h = shot_hash(voice, shot["narration"])
        old = meta.get(sid)
        if old and old.get("hash") == h and os.path.exists(wav):
            out[sid] = old
            continue
        try:
            pcm, words = speak(shot["narration"], voice["voice"], float(voice["speed"]))
        except Exception as e:
            if voice["engine"] == "kokoro" and isinstance(e, ImportError):
                print("  kokoro not installed; falling back to macOS 'say' (pip install kokoro soundfile)")
                voice["engine"] = "say"
                speak = ENGINES["say"]
                h = shot_hash(voice, shot["narration"])
                pcm, words = speak(shot["narration"], voice["voice"], float(voice["speed"]))
            else:
                raise
        pcm, cut = trim_silence(pcm)
        if words:
            words = [[w, round(max(0.0, s - cut), 3), round(max(0.0, e - cut), 3)] for w, s, e in words]
        speech = len(pcm) / 2 / SR
        dur = max(spec.MIN_SHOT, speech + spec.BREATH)
        dur = math.ceil(dur / GRID - 1e-6) * GRID
        n = round(dur * SR)
        pcm = pcm + b"\x00\x00" * (n - len(pcm) // 2)
        write_wav(wav, pcm)
        out[sid] = {"duration": round(dur, 4), "speech": round(speech, 3), "hash": h, "words": words,
                    "engine": voice["engine"]}
        print(f"  voice shot {sid}: {speech:.2f}s speech -> {dur:.2f}s shot")
    with open(meta_path, "w") as f:
        json.dump(out, f, indent=1)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--engine", choices=list(ENGINES))
    args = ap.parse_args()
    with open(os.path.join(args.job, "reel.json")) as f:
        r = json.load(f)
    d = synthesize(r, args.job, args.force, args.engine)
    print(f"  total {sum(v['duration'] for v in d.values()):.2f}s")
    sys.exit(0)
