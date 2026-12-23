#!/usr/bin/env python3
"""Unit and HTTP integration tests for voice_studio.py."""
import io
import json
import math
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path

import voice_studio as VS


def make_test_wav(sr: int = 48000, quiet_s: float = 1.5, speech_s: float = 2.0, amp: float = 0.25, noise: float = 0.002) -> bytes:
    """Synthesize a clean mono 16-bit WAV with quiet lead-in and a speech-like harmonic tone."""
    samples = []
    n_quiet = int(sr * quiet_s)
    n_speech = int(sr * speech_s)
    for i in range(n_quiet):
        samples.append(noise * math.sin(2.0 * math.pi * 180.0 * i / sr))
    for i in range(n_speech):
        t = i / sr
        val = amp * (0.65 * math.sin(2.0 * math.pi * 220.0 * t) + 0.35 * math.sin(2.0 * math.pi * 440.0 * t))
        samples.append(val)
    for i in range(int(sr * 0.5)):
        samples.append(noise * math.sin(2.0 * math.pi * 180.0 * i / sr))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = b"".join(struct.pack("<h", max(-32768, min(32767, int(round(s * 32767.0))))) for s in samples)
        w.writeframes(frames)
    return buf.getvalue()


class VoiceStudioTests(unittest.TestCase):
    def test_sanitize_speaker(self):
        self.assertEqual(VS.sanitize_speaker("Parent-One"), "parent-one")
        self.assertEqual(VS.sanitize_speaker(" parent_2 "), "parent_2")
        with self.assertRaises(ValueError):
            VS.sanitize_speaker("!!!")

    def test_analyze_clean_and_clipped_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp) / "clean.wav"
            clean.write_bytes(make_test_wav(amp=0.25, noise=0.001))
            rep = VS.analyze_wav(clean)
            self.assertEqual(rep["sample_rate"], 48000)
            self.assertEqual(rep["clipped_samples"], 0)
            self.assertGreater(rep["speech_to_noise_db"], 30.0)
            self.assertEqual(rep["verdict"], "great")

            clipped = Path(tmp) / "clipped.wav"
            clipped.write_bytes(make_test_wav(amp=1.5, noise=0.001))
            rep2 = VS.analyze_wav(clipped)
            self.assertGreater(rep2["clipped_samples"], 100)
            self.assertEqual(rep2["verdict"], "retry")

    def test_http_record_stitch_stream_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = VS.VoiceStore(Path(tmp))
            cfg = {"title": "Test Studio", "default_speaker": "parent", "nursery_url": "", "https_hint": ""}
            srv = ThreadingHTTPServer(("127.0.0.1", 0), VS.make_handler(store, cfg))
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # HTML + Config + Health
                html = urllib.request.urlopen(f"{base}/").read().decode("utf-8")
                self.assertIn("Bedtime Voice Studio", html)
                cfg_resp = json.loads(urllib.request.urlopen(f"{base}/api/config").read())
                self.assertTrue(cfg_resp["ok"])
                self.assertEqual(len(cfg_resp["scripts"]["ru"]), 9)
                self.assertEqual(len(cfg_resp["scripts"]["en"]), 9)

                # Consent required
                wav = make_test_wav()
                req_no = urllib.request.Request(f"{base}/api/takes?speaker=alice&lang=ru&mode=guided&line_index=1", data=wav, method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_no)
                self.assertEqual(ctx.exception.code, 400)

                # Save 2 guided takes
                ids = []
                for idx in (1, 2):
                    req = urllib.request.Request(
                        f"{base}/api/takes?speaker=alice&lang=ru&mode=guided&line_index={idx}&consent=true",
                        data=wav,
                        headers={"Content-Type": "audio/wav"},
                        method="POST",
                    )
                    res = json.loads(urllib.request.urlopen(req).read())
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["take"]["analysis"]["verdict"], "great")
                    ids.append(res["take"]["id"])

                # Stitch master WAV
                stitch_req = urllib.request.Request(
                    f"{base}/api/takes/stitch",
                    data=json.dumps({"speaker": "alice", "lang": "ru"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                stitched = json.loads(urllib.request.urlopen(stitch_req).read())
                self.assertTrue(stitched["ok"])
                self.assertEqual(stitched["take"]["mode"], "master")
                self.assertGreater(stitched["take"]["analysis"]["duration_s"], 10.0)

                # Byte-range audio playback (Safari compatibility)
                range_req = urllib.request.Request(f"{base}{stitched['take']['audio_url']}", headers={"Range": "bytes=0-43"})
                with urllib.request.urlopen(range_req) as resp:
                    self.assertEqual(resp.status, 206)
                    header = resp.read()
                    self.assertEqual(header[:4], b"RIFF")

                # Delete one take, then delete all
                del_req = urllib.request.Request(f"{base}/api/takes/alice/{ids[0]}", method="DELETE")
                self.assertTrue(json.loads(urllib.request.urlopen(del_req).read())["ok"])
                del_all = urllib.request.Request(f"{base}/api/speakers/alice", method="DELETE")
                res_all = json.loads(urllib.request.urlopen(del_all).read())
                self.assertTrue(res_all["ok"])
                self.assertEqual(res_all["deleted_count"], 2)
                after = json.loads(urllib.request.urlopen(f"{base}/api/takes?speaker=alice").read())
                self.assertEqual(after["takes"], [])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
