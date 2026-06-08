import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = ROOT / "VideoRecordings"
DEFAULT_OUT_DIR.mkdir(exist_ok=True)

HOST = "127.0.0.1"
PORT = 8091

RECORDINGS = {}
AUDIO_MONITOR = None

QUALITY = {
    "proxy": {"crf": "30", "preset": "veryfast", "vf": "scale=1280:-2"},
    "standard": {"crf": "24", "preset": "veryfast", "vf": None},
    "broadcast": {"crf": "16", "preset": "medium", "vf": None},
    "high": {"crf": "18", "preset": "fast", "vf": None},
    "archive": {"crf": "14", "preset": "medium", "vf": None},
}

FORMATS = {
    "mp4": {"ext": "mp4", "args": ["-movflags", "+faststart"]},
    "mov": {"ext": "mov", "args": []},
    "mkv": {"ext": "mkv", "args": []},
    "ts": {"ext": "ts", "args": ["-f", "mpegts"]},
}


def run_cmd(cmd, timeout=15):
    p = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return p.stdout + p.stderr


def list_dshow_devices():
    out = run_cmd(["ffmpeg", "-hide_banner", "-f", "dshow", "-list_devices", "true", "-i", "dummy"], timeout=20)

    videos = []
    audios = []

    for line in out.splitlines():
        m = re.search(r'"([^"]+)"\s*\((video|audio)\)', line)
        if not m:
            continue

        name = m.group(1).strip()
        kind = m.group(2).strip().lower()

        if kind == "video" and name not in videos:
            videos.append(name)

        if kind == "audio" and name not in audios:
            audios.append(name)

    return {
        "video": videos,
        "audio": audios,
        "raw": out,
    }


def probe_source(video_name):
    if not video_name:
        raise ValueError("Sorgente video mancante")

    options_text = run_cmd(
        ["ffmpeg", "-hide_banner", "-f", "dshow", "-list_options", "true", "-i", f"video={video_name}"],
        timeout=15,
    )

    stream = None
    try:
        p = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-f", "dshow",
                "-show_entries",
                "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,pix_fmt,field_order",
                "-of",
                "json",
                "-i",
                f"video={video_name}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        data = json.loads(p.stdout or "{}")
        streams = data.get("streams") or []
        if streams:
            stream = streams[0]
    except Exception:
        stream = None

    summary = []
    if stream:
        if stream.get("width") and stream.get("height"):
            summary.append(f"Risoluzione rilevata: {stream.get('width')}x{stream.get('height')}")
        if stream.get("avg_frame_rate") or stream.get("r_frame_rate"):
            summary.append(f"Frame rate rilevato: {stream.get('avg_frame_rate') or stream.get('r_frame_rate')}")
        summary.append(f"Field order: {stream.get('field_order') or 'unknown'}")

    return {
        "stream": stream,
        "summary": summary,
        "options_text": options_text,
    }


def safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(value or "source"))
    value = re.sub(r"\s+", "_", value).strip("_")
    return value[:80] or "source"


def dshow_video_input_args(video_name, cfg):
    args = ["-f", "dshow", "-rtbufsize", "2048M"]

    input_size = str(cfg.get("input_size") or "auto").strip()
    input_fps = str(cfg.get("input_fps") or "auto").strip()
    input_format = str(cfg.get("input_format") or "auto").strip().lower()

    if input_size and input_size != "auto":
        args += ["-video_size", input_size]

    if input_fps and input_fps != "auto":
        args += ["-framerate", input_fps]

    if input_format and input_format != "auto":
        if input_format in ("mjpeg", "mjpg"):
            args += ["-vcodec", "mjpeg"]
        else:
            args += ["-pixel_format", input_format]

    args += ["-i", f"video={video_name}"]
    return args


def dshow_record_input_args(video_name, audio_mode, audio_name, cfg):
    args = ["-f", "dshow", "-rtbufsize", "2048M"]

    input_size = str(cfg.get("input_size") or "auto").strip()
    input_fps = str(cfg.get("input_fps") or "auto").strip()
    input_format = str(cfg.get("input_format") or "auto").strip().lower()

    if input_size and input_size != "auto":
        args += ["-video_size", input_size]

    if input_fps and input_fps != "auto":
        args += ["-framerate", input_fps]

    if input_format and input_format != "auto":
        if input_format in ("mjpeg", "mjpg"):
            args += ["-vcodec", "mjpeg"]
        else:
            args += ["-pixel_format", input_format]

    if audio_mode == "external" and audio_name:
        args += ["-i", f"video={video_name}:audio={audio_name}"]
    else:
        args += ["-i", f"video={video_name}"]

    return args


def build_record_cmd(cfg, output_file):
    video = cfg.get("video")
    if not video:
        raise ValueError("Sorgente video mancante")

    quality_key = cfg.get("quality") or "broadcast"
    q = QUALITY.get(quality_key, QUALITY["broadcast"])

    fmt_key = cfg.get("format") or "mp4"
    fmt = FORMATS.get(fmt_key, FORMATS["mp4"])

    audio_mode = cfg.get("audio_mode") or "none"
    audio = cfg.get("audio") or ""

    audio_delay_ms = int(float(cfg.get("audio_delay_ms") or 0))
    audio_delay_ms = max(-10000, min(audio_delay_ms, 10000))

    video_delay_ms = int(float(cfg.get("video_delay_ms") or 0))
    video_delay_ms = max(0, min(video_delay_ms, 10000))

    cmd = ["ffmpeg", "-hide_banner", "-y"]
    cmd += dshow_record_input_args(video, audio_mode, audio, cfg)

    vf_chain = []

    total_video_delay_ms = video_delay_ms
    if audio_delay_ms < 0:
        total_video_delay_ms += abs(audio_delay_ms)

    if total_video_delay_ms > 0:
        vf_chain.append(f"setpts=PTS+{total_video_delay_ms / 1000}/TB")

    if str(cfg.get("deinterlace_record") or "0") == "1":
        vf_chain.append("yadif=1:-1:0")

    if q.get("vf"):
        vf_chain.append(q["vf"])

    if vf_chain:
        cmd += ["-vf", ",".join(vf_chain)]

    cmd += [
        "-c:v",
        "libx264",
        "-preset",
        q["preset"],
        "-crf",
        q["crf"],
        "-pix_fmt",
        "yuv420p",
    ]

    if audio_mode == "external" and audio:
        audio_bitrate = str(cfg.get("audio_bitrate") or "320k")
        audio_rate = str(cfg.get("audio_rate") or "48000")

        af_chain = []
        if audio_delay_ms > 0:
            af_chain.append(f"adelay={audio_delay_ms}|{audio_delay_ms}")
        af_chain.append("aresample=async=1:first_pts=0")

        cmd += ["-af", ",".join(af_chain)]
        cmd += ["-c:a", "aac", "-b:a", audio_bitrate, "-ar", audio_rate]
    else:
        cmd += ["-an"]

    cmd += fmt["args"]
    cmd += [str(output_file)]
    return cmd


def start_recording(cfg):
    fmt_key = cfg.get("format") or "mp4"
    fmt = FORMATS.get(fmt_key, FORMATS["mp4"])
    ext = fmt["ext"]

    out_dir = Path(cfg.get("output_dir") or str(DEFAULT_OUT_DIR)).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    rec_id = uuid.uuid4().hex[:10]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    source = safe_name(cfg.get("video"))
    output_file = out_dir / f"{stamp}_{source}.{ext}"
    log_file = out_dir / f"{stamp}_{source}.ffmpeg.log"

    attempts = []

    original = dict(cfg)
    attempts.append(("ORIGINALE", original))

    fallback1 = dict(cfg)
    fallback1["input_format"] = "auto"
    if fallback1 != original:
        attempts.append(("FALLBACK 1: formato ingresso Auto", fallback1))

    fallback2 = dict(cfg)
    fallback2["input_format"] = "auto"
    fallback2["input_fps"] = "auto"
    if fallback2 != fallback1:
        attempts.append(("FALLBACK 2: formato e fps Auto", fallback2))

    fallback3 = dict(cfg)
    fallback3["input_format"] = "auto"
    fallback3["input_fps"] = "auto"
    fallback3["input_size"] = "auto"
    if fallback3 != fallback2:
        attempts.append(("FALLBACK 3: ingresso tutto Auto", fallback3))

    last_tail = ""
    last_cmd = None

    for attempt_name, attempt_cfg in attempts:
        cmd = build_record_cmd(attempt_cfg, output_file)
        last_cmd = cmd

        log_handle = open(log_file, "a", encoding="utf-8", errors="replace")
        log_handle.write("\n\n==============================\n")
        log_handle.write(attempt_name + "\n")
        log_handle.write("CONFIG:\n")
        log_handle.write(json.dumps(attempt_cfg, ensure_ascii=False, indent=2) + "\n")
        log_handle.write("COMMAND:\n")
        log_handle.write(" ".join(cmd) + "\n\n")
        log_handle.flush()

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=log_handle,
            stderr=log_handle,
            text=True,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )

        time.sleep(0.9)

        if proc.poll() is None:
            RECORDINGS[rec_id] = {
                "process": proc,
                "log_handle": log_handle,
                "file": str(output_file),
                "log": str(log_file),
                "started": time.time(),
                "cfg": attempt_cfg,
                "cmd": " ".join(cmd),
                "attempt": attempt_name,
            }

            return {
                "id": rec_id,
                "file": str(output_file),
                "log": str(log_file),
                "started": RECORDINGS[rec_id]["started"],
                "cmd": " ".join(cmd),
                "cfg": attempt_cfg,
                "attempt": attempt_name,
            }

        try:
            log_handle.flush()
            log_handle.close()
        except Exception:
            pass

        try:
            last_tail = Path(log_file).read_text(encoding="utf-8", errors="replace")[-5000:]
        except Exception:
            last_tail = ""

    raise RuntimeError(
        "FFmpeg si e' chiuso subito con tutte le modalita provate.\n"
        "Ultimo comando:\n"
        + (" ".join(last_cmd) if last_cmd else "N/D")
        + "\n\nDettagli log:\n"
        + last_tail
    )


def stop_recording(rec_id):
    rec = RECORDINGS.pop(rec_id, None)
    if not rec:
        return {"ok": False, "error": "Registrazione non trovata o gia' chiusa"}

    proc = rec["process"]

    try:
        if proc.poll() is None and proc.stdin:
            proc.stdin.write("q\n")
            proc.stdin.flush()
    except Exception:
        pass

    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    try:
        rec["log_handle"].flush()
        rec["log_handle"].close()
    except Exception:
        pass

    return {
        "ok": True,
        "file": rec["file"],
        "log": rec["log"],
        "duration": round(max(0, time.time() - rec["started"]), 1),
        "returncode": proc.returncode,
    }


def stop_audio_monitor():
    global AUDIO_MONITOR
    proc = AUDIO_MONITOR
    AUDIO_MONITOR = None

    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    return {"ok": True}


def start_audio_monitor(cfg):
    global AUDIO_MONITOR

    audio = cfg.get("audio") or ""
    if not audio:
        raise ValueError("Sorgente audio FFmpeg mancante")

    stop_audio_monitor()

    delay_ms = int(float(cfg.get("delay_ms") or 0))
    delay_ms = max(0, min(delay_ms, 10000))

    cmd = [
        "ffplay",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nodisp",
        "-fflags",
        "nobuffer",
        "-flags",
        "low_delay",
        "-f",
        "dshow",
        "-i",
        f"audio={audio}",
    ]

    if delay_ms > 0:
        cmd += ["-af", f"adelay={delay_ms}|{delay_ms},aresample=async=1"]

    try:
        AUDIO_MONITOR = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
    except FileNotFoundError:
        raise RuntimeError("ffplay non trovato. Verifica che ffplay.exe sia nel PATH.")

    time.sleep(0.5)

    if AUDIO_MONITOR.poll() is not None:
        AUDIO_MONITOR = None
        raise RuntimeError("ffplay si e' chiuso subito. Sorgente audio occupata o non valida.")

    return {"ok": True, "audio": audio, "delay_ms": delay_ms}


def json_response(handler, payload, status=200):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type")
    handler.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
    handler.end_headers()
    handler.wfile.write(data)


class Handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/api/sources":
            try:
                data = list_dshow_devices()
                data["default_output_dir"] = str(DEFAULT_OUT_DIR)
                data["formats"] = list(FORMATS.keys())
                data["quality"] = QUALITY
                json_response(self, {"ok": True, **data})
            except Exception as e:
                json_response(self, {"ok": False, "error": str(e)}, 500)
            return

        if parsed.path == "/api/probe":
            try:
                qs = parse_qs(parsed.query)
                video = unquote((qs.get("video") or [""])[0])
                json_response(self, {"ok": True, **probe_source(video)})
            except Exception as e:
                json_response(self, {"ok": False, "error": str(e)}, 500)
            return

        if parsed.path == "/preview.mjpg":
            qs = parse_qs(parsed.query)
            video = unquote((qs.get("video") or [""])[0])
            if not video:
                self.send_error(400, "Missing video")
                return

            fps = (qs.get("fps") or ["25"])[0]
            if fps not in ("8", "10", "15", "25", "30", "50"):
                fps = "25"

            size = (qs.get("size") or ["960"])[0]
            if size not in ("320", "640", "960", "1280", "native"):
                size = "960"

            deint = (qs.get("deint") or ["0"])[0] == "1"

            try:
                q = int((qs.get("q") or ["4"])[0])
            except Exception:
                q = 4
            q = max(2, min(q, 18))

            cfg = {
                "input_size": (qs.get("input_size") or ["auto"])[0],
                "input_fps": (qs.get("input_fps") or ["auto"])[0],
                "input_format": (qs.get("input_format") or ["auto"])[0],
            }

            vf = []
            if deint:
                vf.append("yadif=0:-1:0")
            vf.append("fps=" + fps)
            if size != "native":
                vf.append("scale=" + size + ":-2")

            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
            ] + dshow_video_input_args(video, cfg) + [
                "-an",
                "-vf",
                ",".join(vf),
                "-q:v",
                str(q),
                "-f",
                "mpjpeg",
                "-boundary_tag",
                "ffmpeg",
                "pipe:1",
            ]

            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=ffmpeg")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                while True:
                    chunk = proc.stdout.read(16384)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                try:
                    proc.kill()
                except Exception:
                    pass
            return

        json_response(self, {"ok": False, "error": "Endpoint non trovato"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length).decode("utf-8", errors="replace") if length else "{}"

        try:
            payload = json.loads(body or "{}")
        except Exception:
            payload = {}

        if parsed.path == "/api/start":
            try:
                rec = start_recording(payload)
                json_response(self, {"ok": True, **rec})
            except Exception as e:
                json_response(self, {"ok": False, "error": str(e)}, 500)
            return

        if parsed.path == "/api/stop":
            result = stop_recording(payload.get("id"))
            json_response(self, result, 200 if result.get("ok") else 404)
            return

        if parsed.path == "/api/audio_monitor/start":
            try:
                result = start_audio_monitor(payload)
                json_response(self, result)
            except Exception as e:
                json_response(self, {"ok": False, "error": str(e)}, 500)
            return

        if parsed.path == "/api/audio_monitor/stop":
            try:
                result = stop_audio_monitor()
                json_response(self, result)
            except Exception as e:
                json_response(self, {"ok": False, "error": str(e)}, 500)
            return

        json_response(self, {"ok": False, "error": "Endpoint non trovato"}, 404)

    def log_message(self, fmt, *args):
        print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), fmt % args))


if __name__ == "__main__":
    print(f"MultiRec Video Server attivo: http://{HOST}:{PORT}")
    print(f"Cartella default registrazioni: {DEFAULT_OUT_DIR}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
