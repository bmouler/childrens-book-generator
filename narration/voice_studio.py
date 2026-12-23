#!/usr/bin/env python3
"""Private family Voice Studio web server for recording lossless WAV voice references.

Zero external dependencies (Python 3 stdlib). Captures uncompressed PCM WAV directly from the
browser (bypassing lossy messaging apps), runs acoustic quality checks (clipping, noise floor,
speech-to-pause gap, lead-in silence), and saves takes locally in a git-ignored directory.

usage:
  python narration/voice_studio.py [--host 127.0.0.1] [--port 8780] [--data-dir narration/voice/studio]
                                   [--default-speaker parent] [--title "Bedtime Voice Studio"]
                                   [--tls-cert CERT.pem --tls-key KEY.pem]
                                   [--https-hint https://host.tailnet.ts.net:8443]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import shutil
import ssl
import struct
import subprocess
import tempfile
import time
import uuid
import wave
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
HTML_PATH = HERE / "voice_studio.html"
READING_DIR = HERE / "reading"
SPEAKER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TAKE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,80}$")
MAX_UPLOAD_BYTES = 250 * 1024 * 1024  # 250 MB (~40 min stereo 48kHz WAV)

FALLBACK_SCRIPTS: dict[str, list[str]] = {
    "ru": [
        "Давным-давно на краю тихого леса стоял маленький дом с красной дверью. Каждый вечер к нему приходил старый фонарщик.",
        "Он носил на плече лёгкую лесенку и тихо напевал. Один за другим он зажигал фонари вдоль дороги.",
        "Когда над крышами появлялись звёзды, ветер затихал, река текла медленно и спокойно, и всё вокруг начинало засыпать.",
        "— Ты ещё не спишь? — тихо спросил фонарщик. — Уже поздно. Пора закрывать глаза и видеть добрые сны.",
        "Мальчик в окне улыбнулся и помахал ему рукой. Фонарщик кивнул, поправил шарф и пошёл дальше по дороге.",
        "А высоко над лесом сияла большая тёплая луна. Она смотрела на спящую деревню и желала всем спокойной ночи.",
        "Спокойной ночи, малыш. Я рядом.",
        "Луна уже взошла, звёзды зажглись, и все понемногу засыпают.",
        "Закрой глазки. Завтра снова придёт солнышко.",
    ],
    "en": [
        "Once, at the edge of a quiet forest, there stood a small house with a red door.",
        "Every evening, when the sun slipped behind the pines, the lamplighter came walking up the hill.",
        "He carried his little ladder on his shoulder, and he hummed as he went.",
        "One by one, he lit the lamps along the lane, and one by one, the stars came out above him.",
        "The wind settled. The river ran slow and soft.",
        "And in the small house with the red door, a kettle began to sing, because bedtime was near.",
        "Goodnight, little one. I'm right here.",
        "The moon is up, the stars are out, and everyone is getting sleepy.",
        "Close your eyes. Tomorrow the sun will come back.",
    ],
}


def load_script_lines(lang: str) -> list[str]:
    """Read numbered lines from reading/<lang>-reference-2.txt, falling back to built-in lines."""
    path = READING_DIR / f"{lang}-reference-2.txt"
    if not path.is_file():
        return list(FALLBACK_SCRIPTS.get(lang, []))
    lines: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*\d+\.\s+(.+?)\s*$", raw)
        if m:
            lines.append(m.group(1))
    return lines or list(FALLBACK_SCRIPTS.get(lang, []))


def sanitize_speaker(raw: str | None, default: str = "parent") -> str:
    value = (raw or default).strip().lower()
    value = re.sub(r"[^a-z0-9_-]+", "-", value).strip("-_")
    if not value or not SPEAKER_RE.match(value):
        raise ValueError("speaker name must use letters, digits, hyphens, or underscores")
    return value


def find_ffmpeg() -> str | None:
    found = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
        if Path(cand).is_file():
            return cand
    return None


def _db(value: float) -> float:
    return 20.0 * math.log10(max(value, 1e-12))


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return -120.0
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, int(math.ceil(pos)))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def read_wav_mono_float(path: Path) -> tuple[list[float], int]:
    """Decode uncompressed 16/24/32-bit PCM WAV into mono floats in [-1.0, 1.0]."""
    with wave.open(str(path), "rb") as w:
        channels = w.getnchannels()
        width = w.getsampwidth()
        sr = w.getframerate()
        nframes = w.getnframes()
        raw = w.readframes(nframes)
    if width == 2:
        total = len(raw) // 2
        ints = struct.unpack(f"<{total}h", raw)
        scale = 32768.0
    elif width == 4:
        total = len(raw) // 4
        ints = struct.unpack(f"<{total}i", raw)
        scale = 2147483648.0
    elif width == 3:
        vals = []
        for i in range(0, len(raw), 3):
            b0, b1, b2 = raw[i], raw[i + 1], raw[i + 2]
            v = b0 | (b1 << 8) | (b2 << 16)
            if v & 0x800000:
                v -= 0x1000000
            vals.append(v)
        ints = vals
        scale = 8388608.0
    else:
        raise ValueError(f"unsupported WAV sample width: {width} bytes")
    if channels == 1:
        samples = [v / scale for v in ints]
    else:
        samples = [
            sum(ints[i + c] for c in range(channels)) / (channels * scale)
            for i in range(0, len(ints) - channels + 1, channels)
        ]
    return samples, sr


def write_wav_mono16(path: Path, samples: list[float], sr: int) -> None:
    """Write mono 16-bit PCM WAV atomically with owner-only permissions."""
    buf = bytearray()
    for s in samples:
        v = max(-32768, min(32767, int(round(s * 32767.0))))
        buf += struct.pack("<h", v)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(buf))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def analyze_wav(path: Path) -> dict[str, Any]:
    """Compute acoustic metrics matching analyze_recording.py, using stdlib only (no numpy required)."""
    samples, sr = read_wav_mono_float(path)
    n = len(samples)
    if n == 0 or sr <= 0:
        return {
            "duration_s": 0.0,
            "sample_rate": sr,
            "peak_dbfs": -120.0,
            "rms_dbfs": -120.0,
            "clipped_samples": 0,
            "noise_floor_dbfs": -120.0,
            "speech_rms_dbfs": -120.0,
            "speech_to_noise_db": 0.0,
            "lead_in_s": 0.0,
            "verdict": "retry",
            "issues": ["Recording is empty."],
        }

    # Simple 1st-order 70 Hz high-pass filter removes AC/fridge rumble just like analyze_recording.py.
    rc = 1.0 / (2.0 * math.pi * 70.0)
    dt = 1.0 / sr
    alpha = rc / (rc + dt)
    hp = [0.0] * n
    prev_y = 0.0
    prev_x = samples[0]
    for i in range(1, n):
        x = samples[i]
        y = alpha * (prev_y + x - prev_x)
        hp[i] = y
        prev_y = y
        prev_x = x

    peak = 0.0
    clipped = 0
    sum_sq = 0.0
    for s in samples:
        a = abs(s)
        if a > peak:
            peak = a
        if a >= 0.995:
            clipped += 1
        sum_sq += s * s

    frame = max(1, round(sr * 0.025))
    hop = max(1, round(sr * 0.010))
    frame_dbs: list[float] = []
    frame_dbs_hp: list[float] = []
    for start in range(0, max(1, n - frame + 1), hop):
        end = min(n, start + frame)
        cnt = max(1, end - start)
        e_raw = sum(samples[j] * samples[j] for j in range(start, end)) / cnt
        e_hp = sum(hp[j] * hp[j] for j in range(start, end)) / cnt
        frame_dbs.append(_db(math.sqrt(e_raw)))
        frame_dbs_hp.append(_db(math.sqrt(e_hp)))

    sorted_raw = sorted(frame_dbs)
    sorted_hp = sorted(frame_dbs_hp)
    p5_hp = _percentile(sorted_hp, 5)
    p90_hp = _percentile(sorted_hp, 90)

    # Quiet frames vs speech frames (within 10 dB of p90, matching analyze_recording.py).
    quiet_hp = [v for v in frame_dbs_hp if v <= p5_hp + 8.0]
    speech_hp = [v for v in frame_dbs_hp if v >= p90_hp - 10.0]
    noise_db = _percentile(sorted(quiet_hp), 50) if quiet_hp else p5_hp
    speech_db = _percentile(sorted(speech_hp), 50) if speech_hp else p90_hp
    gap_db = max(0.0, speech_db - noise_db)

    # Lead-in quiet duration at start of recording.
    lead_frames = 0
    threshold = p5_hp + 10.0
    for v in frame_dbs_hp:
        if v <= threshold:
            lead_frames += 1
        else:
            break
    lead_in_s = round(lead_frames * (hop / sr), 2)

    duration_s = round(n / sr, 2)
    peak_dbfs = round(_db(peak), 1)
    rms_dbfs = round(_db(math.sqrt(sum_sq / n)), 1)
    noise_floor = round(noise_db, 1)
    speech_level = round(speech_db, 1)
    gap_rounded = round(gap_db, 1)

    issues: list[str] = []
    if duration_s < 1.5:
        issues.append("Very short recording (under 1.5 s).")
    if sr < 24000:
        issues.append(f"Low sample rate ({sr} Hz); 48 kHz is best.")
    if clipped > 0:
        issues.append(f"{clipped} clipped samples — try holding the mic a little further away.")
    if speech_level < -34.0:
        issues.append("Voice is quite soft — speak at normal bedtime-story volume.")
    if gap_rounded < 18.0:
        issues.append(f"Background noise is noticeable ({gap_rounded} dB gap; 25+ dB is ideal).")
    elif gap_rounded < 24.0:
        issues.append(f"Usable, though a quieter room gives an even cleaner clone ({gap_rounded} dB gap).")

    if clipped > 20 or gap_rounded < 16.0 or duration_s < 1.5 or speech_level < -40.0:
        verdict = "retry"
    elif clipped > 0 or gap_rounded < 24.0 or speech_level < -34.0:
        verdict = "fair"
    else:
        verdict = "great"

    return {
        "duration_s": duration_s,
        "sample_rate": sr,
        "peak_dbfs": peak_dbfs,
        "rms_dbfs": rms_dbfs,
        "clipped_samples": clipped,
        "noise_floor_dbfs": noise_floor,
        "speech_rms_dbfs": speech_level,
        "speech_to_noise_db": gap_rounded,
        "lead_in_s": lead_in_s,
        "verdict": verdict,
        "issues": issues,
    }


def convert_to_wav_if_needed(raw_bytes: bytes, content_type: str, filename: str) -> bytes:
    """Return uncompressed WAV bytes; transcode non-WAV uploads via ffmpeg when available."""
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        # Validate it parses as standard PCM WAV
        with wave.open(io.BytesIO(raw_bytes), "rb") as w:
            if w.getcomptype() == "NONE":
                return raw_bytes
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ValueError("Please upload a WAV file or record directly in the browser (ffmpeg is not installed on this server).")
    suffix = Path(filename or "upload.audio").suffix or ".bin"
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"in{suffix}"
        dst = Path(tmp) / "out.wav"
        src.write_bytes(raw_bytes)
        proc = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(src), "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(dst)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not dst.is_file():
            raise ValueError(f"Could not decode audio file: {proc.stderr.strip() or 'unsupported format'}")
        return dst.read_bytes()


class VoiceStore:
    """Filesystem-backed private store for recordings and metadata."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass

    def speaker_dir(self, speaker: str, create: bool = False) -> Path:
        safe = sanitize_speaker(speaker)
        folder = (self.root / safe).resolve()
        if folder.parent != self.root:
            raise ValueError("invalid speaker path")
        if create:
            folder.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(folder, 0o700)
            except OSError:
                pass
        return folder

    def take_paths(self, speaker: str, take_id: str) -> tuple[Path, Path]:
        if not TAKE_RE.match(take_id):
            raise ValueError("invalid take id")
        folder = self.speaker_dir(speaker, create=False)
        wav = (folder / f"{take_id}.wav").resolve()
        meta = (folder / f"{take_id}.json").resolve()
        if wav.parent != folder or meta.parent != folder:
            raise ValueError("invalid take path")
        return wav, meta

    def list_takes(self, speaker: str) -> list[dict[str, Any]]:
        folder = self.speaker_dir(speaker, create=False)
        if not folder.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for meta_path in sorted(folder.glob("*.json"), reverse=True):
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                wav_path = meta_path.with_suffix(".wav")
                if wav_path.is_file():
                    data["bytes"] = wav_path.stat().st_size
                    data["audio_url"] = f"/api/takes/{data['speaker']}/{data['id']}/audio"
                    items.append(data)
            except Exception:
                continue
        items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
        return items

    def save_take(
        self,
        speaker: str,
        wav_bytes: bytes,
        lang: str,
        mode: str,
        line_index: int | None,
        line_text: str,
        original_filename: str = "",
    ) -> dict[str, Any]:
        safe_speaker = sanitize_speaker(speaker)
        folder = self.speaker_dir(safe_speaker, create=True)
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d-%H%M%S")
        suffix = f"line{line_index:02d}" if line_index is not None else mode
        take_id = f"{stamp}-{lang}-{suffix}-{uuid.uuid4().hex[:6]}"
        wav_path = folder / f"{take_id}.wav"
        meta_path = folder / f"{take_id}.json"

        tmp = wav_path.with_suffix(".wav.tmp")
        tmp.write_bytes(wav_bytes)
        os.chmod(tmp, 0o600)
        tmp.replace(wav_path)

        analysis = analyze_wav(wav_path)
        sha = hashlib.sha256(wav_bytes).hexdigest()
        record = {
            "id": take_id,
            "speaker": safe_speaker,
            "lang": lang,
            "mode": mode,
            "line_index": line_index,
            "line_text": line_text,
            "original_filename": original_filename,
            "created_at": now.isoformat(),
            "sha256": sha,
            "bytes": len(wav_bytes),
            "audio_url": f"/api/takes/{safe_speaker}/{take_id}/audio",
            "analysis": analysis,
        }
        meta_tmp = meta_path.with_suffix(".json.tmp")
        meta_tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(meta_tmp, 0o600)
        meta_tmp.replace(meta_path)
        return record

    def stitch_guided(self, speaker: str, lang: str, take_ids: list[str] | None = None) -> dict[str, Any]:
        """Combine latest (or chosen) guided line takes into one clean master WAV with pauses."""
        takes = self.list_takes(speaker)
        if take_ids:
            by_id = {t["id"]: t for t in takes}
            chosen = [by_id[tid] for tid in take_ids if tid in by_id]
        else:
            latest_by_line: dict[int, dict[str, Any]] = {}
            for t in takes:
                if t.get("lang") == lang and t.get("mode") == "guided" and t.get("line_index") is not None:
                    idx = int(t["line_index"])
                    if idx not in latest_by_line:
                        latest_by_line[idx] = t
            chosen = [latest_by_line[i] for i in sorted(latest_by_line)]
        if not chosen:
            raise ValueError("no guided line takes found to combine")

        decoded: list[tuple[list[float], int]] = []
        for t in chosen:
            wav_path, _ = self.take_paths(speaker, t["id"])
            decoded.append(read_wav_mono_float(wav_path))
        target_sr = max(sr for _, sr in decoded)

        def resample_linear(samples: list[float], sr_in: int, sr_out: int) -> list[float]:
            if sr_in == sr_out or not samples:
                return samples
            out_n = max(1, int(round(len(samples) * sr_out / sr_in)))
            ratio = (len(samples) - 1) / max(1, out_n - 1)
            out = [0.0] * out_n
            for i in range(out_n):
                pos = i * ratio
                lo = int(pos)
                hi = min(len(samples) - 1, lo + 1)
                frac = pos - lo
                out[i] = samples[lo] * (1.0 - frac) + samples[hi] * frac
            return out

        # 3 s clean lead-in + 1.5 s pauses between lines + 2 s tail
        combined: list[float] = [0.0] * (target_sr * 3)
        pause = [0.0] * int(round(target_sr * 1.5))
        for samples, sr in decoded:
            seg = resample_linear(samples, sr, target_sr)
            # Gentle 10 ms fade on ends to prevent clicks
            fade = min(len(seg) // 2, int(target_sr * 0.01))
            for k in range(fade):
                g = k / max(1, fade)
                seg[k] *= g
                seg[len(seg) - 1 - k] *= g
            combined.extend(seg)
            combined.extend(pause)
        combined.extend([0.0] * (target_sr * 2))

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "master.wav"
            write_wav_mono16(out_path, combined, target_sr)
            wav_bytes = out_path.read_bytes()

        record = self.save_take(
            speaker=speaker,
            wav_bytes=wav_bytes,
            lang=lang,
            mode="master",
            line_index=None,
            line_text=f"Combined {len(chosen)} guided lines ({lang.upper()})",
            original_filename="stitched-master.wav",
        )
        record["source_take_ids"] = [t["id"] for t in chosen]
        _, meta_path = self.take_paths(speaker, record["id"])
        meta_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return record

    def delete_take(self, speaker: str, take_id: str) -> bool:
        wav, meta = self.take_paths(speaker, take_id)
        removed = False
        for p in (wav, meta):
            if p.is_file():
                p.unlink()
                removed = True
        return removed

    def delete_speaker(self, speaker: str) -> int:
        folder = self.speaker_dir(speaker, create=False)
        if not folder.is_dir():
            return 0
        count = len(list(folder.glob("*.wav")))
        shutil.rmtree(folder)
        return count


def make_handler(store: VoiceStore, app_cfg: dict[str, Any]):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            sys_ts = time.strftime("%H:%M:%S")
            print(f"[{sys_ts}] {self.address_string()} {fmt % args}", flush=True)

        def _send_bytes(self, status: int, data: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.close_connection = True
            self.wfile.write(data)

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length < 0 or length > MAX_UPLOAD_BYTES:
                raise ValueError(f"upload size out of bounds ({length} bytes)")
            return self.rfile.read(length) if length > 0 else b""

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html", "/voice", "/voice/"):
                if not HTML_PATH.is_file():
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "voice_studio.html missing"})
                    return
                self._send_bytes(HTTPStatus.OK, HTML_PATH.read_bytes(), "text/html; charset=utf-8")
                return

            if path == "/manifest.webmanifest":
                manifest = {
                    "name": app_cfg["title"],
                    "short_name": "Voice Studio",
                    "start_url": "/",
                    "display": "standalone",
                    "background_color": "#0a0f1c",
                    "theme_color": "#0a0f1c",
                }
                self._send_bytes(HTTPStatus.OK, json.dumps(manifest).encode("utf-8"), "application/manifest+json")
                return

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "service": "voice-studio"})
                return

            if path == "/api/config":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "title": app_cfg["title"],
                        "default_speaker": app_cfg["default_speaker"],
                        "nursery_url": app_cfg.get("nursery_url", ""),
                        "https_hint": app_cfg.get("https_hint", ""),
                        "has_ffmpeg": bool(find_ffmpeg()),
                        "scripts": {
                            "ru": load_script_lines("ru"),
                            "en": load_script_lines("en"),
                        },
                    },
                )
                return

            if path == "/api/takes":
                try:
                    speaker = sanitize_speaker(qs.get("speaker", [app_cfg["default_speaker"]])[0], app_cfg["default_speaker"])
                    self._send_json(HTTPStatus.OK, {"ok": True, "speaker": speaker, "takes": store.list_takes(speaker)})
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(err)})
                return

            m = re.match(r"^/api/takes/([^/]+)/([^/]+)/audio$", path)
            if m:
                try:
                    speaker = unquote(m.group(1))
                    take_id = unquote(m.group(2))
                    wav_path, _ = store.take_paths(speaker, take_id)
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(err)})
                    return
                if not wav_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "recording not found"})
                    return
                data = wav_path.read_bytes()
                total = len(data)
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    spec = rng[6:].split(",")[0].strip()
                    a_s, _, b_s = spec.partition("-")
                    start = int(a_s) if a_s else 0
                    end = int(b_s) if b_s else total - 1
                    start = max(0, min(start, total - 1))
                    end = max(start, min(end, total - 1))
                    chunk = data[start : end + 1]
                    self._send_bytes(
                        HTTPStatus.PARTIAL_CONTENT,
                        chunk,
                        "audio/wav",
                        {
                            "Accept-Ranges": "bytes",
                            "Content-Range": f"bytes {start}-{end}/{total}",
                        },
                    )
                    return
                self._send_bytes(HTTPStatus.OK, data, "audio/wav", {"Accept-Ranges": "bytes"})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/api/takes":
                try:
                    body = self._read_body()
                    consent = (qs.get("consent", ["false"])[0]).lower()
                    if consent not in ("1", "true", "yes"):
                        raise ValueError("Please confirm consent before saving a recording.")
                    speaker = sanitize_speaker(qs.get("speaker", [app_cfg["default_speaker"]])[0], app_cfg["default_speaker"])
                    lang = qs.get("lang", ["ru"])[0].lower()
                    if lang not in ("ru", "en"):
                        lang = "ru"
                    mode = qs.get("mode", ["guided"])[0].lower()
                    if mode not in ("guided", "full", "upload"):
                        mode = "guided"
                    line_raw = qs.get("line_index", [""])[0].strip()
                    line_index = int(line_raw) if line_raw.isdigit() else None
                    line_text = unquote(qs.get("line_text", [""])[0])[:500]
                    filename = unquote(self.headers.get("X-Filename", qs.get("filename", [""])[0]))[:200]
                    if not body:
                        raise ValueError("empty audio upload")
                    wav_bytes = convert_to_wav_if_needed(body, self.headers.get("Content-Type", ""), filename)
                    record = store.save_take(speaker, wav_bytes, lang, mode, line_index, line_text, filename)
                    self._send_json(HTTPStatus.CREATED, {"ok": True, "take": record})
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(err)})
                except Exception as err:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(err)})
                return

            if path == "/api/takes/stitch":
                try:
                    body = self._read_body()
                    payload = json.loads(body.decode("utf-8")) if body else {}
                    speaker = sanitize_speaker(payload.get("speaker"), app_cfg["default_speaker"])
                    lang = str(payload.get("lang", "ru")).lower()
                    if lang not in ("ru", "en"):
                        lang = "ru"
                    take_ids = payload.get("take_ids")
                    record = store.stitch_guided(speaker, lang, take_ids)
                    self._send_json(HTTPStatus.CREATED, {"ok": True, "take": record})
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(err)})
                except Exception as err:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(err)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            m = re.match(r"^/api/takes/([^/]+)/([^/]+)$", path)
            if m:
                try:
                    removed = store.delete_take(unquote(m.group(1)), unquote(m.group(2)))
                    if not removed:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "recording not found"})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "deleted": True})
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(err)})
                return

            m2 = re.match(r"^/api/speakers/([^/]+)$", path)
            if m2:
                try:
                    count = store.delete_speaker(unquote(m2.group(1)))
                    self._send_json(HTTPStatus.OK, {"ok": True, "deleted_count": count})
                except ValueError as err:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(err)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    return Handler


class VoiceStudioServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler_cls, ssl_ctx: ssl.SSLContext | None = None):
        self.ssl_ctx = ssl_ctx
        super().__init__(addr, handler_cls)

    def finish_request(self, request, client_address) -> None:
        request.settimeout(30.0)
        if self.ssl_ctx is not None:
            try:
                request = self.ssl_ctx.wrap_socket(request, server_side=True)
            except (ssl.SSLError, OSError):
                try:
                    request.close()
                except OSError:
                    pass
                return
        super().finish_request(request, client_address)


def main() -> None:
    ap = argparse.ArgumentParser(description="Private web UI for recording bedtime-story voice references.")
    ap.add_argument("--host", default=os.environ.get("VOICE_STUDIO_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("VOICE_STUDIO_PORT", "8780")))
    ap.add_argument("--data-dir", default=os.environ.get("VOICE_STUDIO_DATA_DIR", str(HERE / "voice/studio")))
    ap.add_argument("--default-speaker", default=os.environ.get("VOICE_STUDIO_SPEAKER", "parent"))
    ap.add_argument("--title", default=os.environ.get("VOICE_STUDIO_TITLE", "Bedtime Voice Studio"))
    ap.add_argument("--nursery-url", default=os.environ.get("VOICE_STUDIO_NURSERY_URL", ""))
    ap.add_argument("--https-hint", default=os.environ.get("VOICE_STUDIO_HTTPS_HINT", ""))
    ap.add_argument("--tls-cert", default=os.environ.get("VOICE_STUDIO_TLS_CERT", ""))
    ap.add_argument("--tls-key", default=os.environ.get("VOICE_STUDIO_TLS_KEY", ""))
    args = ap.parse_args()

    store = VoiceStore(Path(args.data_dir))
    app_cfg = {
        "title": args.title,
        "default_speaker": sanitize_speaker(args.default_speaker),
        "nursery_url": args.nursery_url,
        "https_hint": args.https_hint,
    }
    ssl_ctx = None
    scheme = "http"
    if args.tls_cert and args.tls_key:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(certfile=args.tls_cert, keyfile=args.tls_key)
        scheme = "https"
    server = VoiceStudioServer((args.host, args.port), make_handler(store, app_cfg), ssl_ctx=ssl_ctx)
    print(f"Voice Studio listening on {scheme}://{args.host}:{args.port} (data: {store.root})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
