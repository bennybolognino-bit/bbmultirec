#!/usr/bin/env python3
"""
MultiRec Broadcast - Backend Server
Dipendenze: pip install websockets sounddevice numpy scipy
Avvio:      python multirec_server.py
"""

import asyncio
import json
import threading
import time
import wave
import os
import math
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib import parse, request

try:
    import websockets
except ImportError:
    print("Installa le dipendenze: pip install websockets sounddevice numpy scipy")
    exit(1)

try:
    import sounddevice as sd
    import numpy as np
    AUDIO_AVAILABLE = True
except ImportError:
    AUDIO_AVAILABLE = False
    print("WARN: sounddevice/numpy non trovati. Solo modalita demo.")

HOST = "localhost"
PORT = 8765
DEFAULT_OUTPUT_DIR = Path(os.path.expanduser("~")) / "MultiRec" / "Recordings"
DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# ── Stato globale ──────────────────────────────────────
active_recordings = {}   # rec_id -> RecordingSession
connected_clients = set()

class RecordingSession:
    def __init__(self, rec_id, name, device_index, samplerate, channels, quality, output_dir, filename_format=None, source_name="source"):
        self.rec_id       = rec_id
        self.name         = name
        self.device_index = device_index
        self.samplerate   = samplerate
        self.channels     = channels
        self.quality      = quality
        self.output_dir   = Path(output_dir).expanduser()
        self.filename_format = filename_format or "{recorder}_{date}_{time}_{quality}"
        self.source_name  = source_name or "source"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.started_at   = datetime.now()
        self.frames       = []
        self.stream       = None
        self.running      = False
        self.peak_db      = -100.0
        self.rms_db       = -100.0
        self.silence_start= None
        self.filename     = self._make_filename()

    def _sanitize_filename(self, value):
        safe = "".join(c if str(c).isalnum() or c in "-_ ." else "_" for c in str(value))
        return safe.strip(" ._") or "recording"

    def _make_filename(self):
        tokens = {
            "recorder": self.name,
            "date": self.started_at.strftime("%Y%m%d"),
            "time": self.started_at.strftime("%H%M%S"),
            "quality": self.quality,
            "source": self.source_name,
        }
        filename = self.filename_format
        for key, value in tokens.items():
            filename = filename.replace("{" + key + "}", self._sanitize_filename(value))
        filename = self._sanitize_filename(filename)
        return self.output_dir / f"{filename}.wav"

    def start(self):
        if not AUDIO_AVAILABLE:
            self.running = True
            self._start_demo()
            return True
        try:
            def callback(indata, frames, time_info, status):
                if not self.running:
                    return
                data = indata.copy()
                self.frames.append(data)
                # Calcola livelli
                rms = float(np.sqrt(np.mean(data**2))) if len(data) > 0 else 0
                peak = float(np.max(np.abs(data))) if len(data) > 0 else 0
                self.rms_db  = 20*math.log10(rms+1e-10)
                self.peak_db = 20*math.log10(peak+1e-10)

            self.stream = sd.InputStream(
                device=self.device_index,
                samplerate=self.samplerate,
                channels=self.channels,
                callback=callback,
                blocksize=4096,
                dtype='float32'
            )
            self.stream.start()
            self.running = True
            return True
        except Exception as e:
            print(f"Errore avvio stream {self.name}: {e}")
            return False

    def _start_demo(self):
        """Simula livelli audio in assenza di sounddevice"""
        def sim():
            lv = 0.4
            while self.running:
                lv += (0.5 - __import__('random').random()) * 0.1
                lv = max(0.05, min(0.95, lv))
                self.rms_db  = 20*math.log10(lv + 1e-10)
                self.peak_db = self.rms_db + 3
                time.sleep(0.05)
        threading.Thread(target=sim, daemon=True).start()

    def stop(self):
        self.running = False
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except:
                pass
            self.stream = None
        if self.frames and AUDIO_AVAILABLE:
            self._save_wav()
        return str(self.filename) if self.frames else None

    def _save_wav(self):
        try:
            import numpy as np
            data = np.concatenate(self.frames, axis=0)
            data_int16 = (data * 32767).astype(np.int16)
            with wave.open(str(self.filename), 'wb') as wf:
                wf.setnchannels(self.channels)
                wf.setsampwidth(2)
                wf.setframerate(self.samplerate)
                wf.writeframes(data_int16.tobytes())
            print(f"Salvato: {self.filename}")
        except Exception as e:
            print(f"Errore salvataggio WAV: {e}")

    def get_levels(self):
        return {"rms_db": round(self.rms_db, 1), "peak_db": round(self.peak_db, 1)}


# ── Enumera dispositivi ────────────────────────────────
def get_devices():
    if not AUDIO_AVAILABLE:
        return [
            {"index": 0, "name": "Demo Input 1", "channels": 2, "samplerate": 44100, "hostapi": "Demo"},
            {"index": 1, "name": "Demo Input 2", "channels": 2, "samplerate": 48000, "hostapi": "Demo"},
        ]
    devices = []
    try:
        all_devs = sd.query_devices()
        hostapis = sd.query_hostapis()
        for i, d in enumerate(all_devs):
            if d['max_input_channels'] > 0:
                ha_name = hostapis[d['hostapi']]['name'] if d['hostapi'] < len(hostapis) else "Unknown"
                devices.append({
                    "index":      i,
                    "name":       d['name'],
                    "channels":   int(d['max_input_channels']),
                    "samplerate": int(d['default_samplerate']),
                    "hostapi":    ha_name,
                    "is_default": i == sd.default.device[0]
                })
    except Exception as e:
        print(f"Errore enumerazione dispositivi: {e}")
    return devices


# ── Broadcast ai client ────────────────────────────────
async def broadcast(msg):
    if connected_clients:
        data = json.dumps(msg)
        await asyncio.gather(*[ws.send(data) for ws in list(connected_clients)], return_exceptions=True)


# ── Level broadcast loop ───────────────────────────────
async def level_broadcast_loop():
    while True:
        if active_recordings and connected_clients:
            levels = {}
            for rec_id, sess in list(active_recordings.items()):
                levels[rec_id] = sess.get_levels()
            await broadcast({"type": "levels", "data": levels})
        await asyncio.sleep(0.05)  # 20fps


# ── WebSocket handler ──────────────────────────────────
async def handler(websocket):
    connected_clients.add(websocket)
    print(f"Client connesso. Totale: {len(connected_clients)}")
    try:
        # Invia subito lista dispositivi
        await websocket.send(json.dumps({
            "type": "devices",
            "data": get_devices()
        }))
        # Invia stato registrazioni attive
        active = {k: {"name": v.name, "started": v.started_at.isoformat()} for k, v in active_recordings.items()}
        await websocket.send(json.dumps({"type": "active_recordings", "data": active}))

        async for message in websocket:
            try:
                msg = json.loads(message)
                await handle_message(websocket, msg)
            except json.JSONDecodeError:
                await websocket.send(json.dumps({"type":"error","msg":"JSON non valido"}))

    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        connected_clients.discard(websocket)
        print(f"Client disconnesso. Totale: {len(connected_clients)}")


async def handle_message(ws, msg):
    action = msg.get("action")

    if action == "get_devices":
        await ws.send(json.dumps({"type": "devices", "data": get_devices()}))

    elif action == "start":
        rec_id       = msg["rec_id"]
        name         = msg["name"]
        device_index = msg.get("device_index", None)
        samplerate   = int(msg.get("samplerate", 44100))
        channels     = int(msg.get("channels", 2))
        quality      = msg.get("quality", "128kbps")
        output_dir   = msg.get("output_dir") or str(DEFAULT_OUTPUT_DIR)
        filename_format = msg.get("filename_format") or "{recorder}_{date}_{time}_{quality}"
        source_name  = msg.get("source_name") or "source"

        if rec_id in active_recordings:
            await ws.send(json.dumps({"type":"error","action":"start","rec_id":rec_id,"msg":f"{rec_id} già in registrazione"}))
            return

        sess = RecordingSession(
            rec_id,
            name,
            device_index,
            samplerate,
            channels,
            quality,
            output_dir,
            filename_format=filename_format,
            source_name=source_name,
        )
        ok = sess.start()
        if ok:
            active_recordings[rec_id] = sess
            await broadcast({"type":"started","rec_id":rec_id,"filename":str(sess.filename),"ts":sess.started_at.isoformat()})
            print(f"[START] {name} -> {sess.filename}")
        else:
            await ws.send(json.dumps({"type":"error","action":"start","rec_id":rec_id,"msg":f"Impossibile aprire dispositivo per {name}"}))

    elif action == "stop":
        rec_id = msg["rec_id"]
        sess = active_recordings.pop(rec_id, None)
        if sess:
            path = sess.stop()
            await broadcast({"type":"stopped","rec_id":rec_id,"filename":path,"duration":int((datetime.now()-sess.started_at).total_seconds())})
            print(f"[STOP] {sess.name} -> {path}")
        else:
            await ws.send(json.dumps({"type":"error","msg":f"{rec_id} non trovato"}))

    elif action == "pause":
        rec_id = msg["rec_id"]
        sess = active_recordings.get(rec_id)
        if sess:
            sess.running = False
            if sess.stream: sess.stream.stop()
            await broadcast({"type":"paused","rec_id":rec_id})

    elif action == "resume":
        rec_id = msg["rec_id"]
        sess = active_recordings.get(rec_id)
        if sess:
            sess.running = True
            if sess.stream: sess.stream.start()
            await broadcast({"type":"resumed","rec_id":rec_id})

    elif action == "silence_alert":
        config = msg.get("alert_config") or {}
        rec_name = msg.get("name") or msg.get("rec_id") or "Recorder"
        duration = float(msg.get("duration", 0))
        dbfs = float(msg.get("dbfs", -100))

        sent, errors = await asyncio.to_thread(send_silence_alert, config, rec_name, duration, dbfs)
        await ws.send(json.dumps({
            "type": "alert_sent",
            "rec_id": msg.get("rec_id"),
            "channels": sent,
            "errors": errors,
        }))

    elif action == "ping":
        await ws.send(json.dumps({"type":"pong"}))


def _bool(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)

def send_telegram_message(cfg, text):
    token = str(cfg.get("telegramBotToken", "")).strip()
    chat_id = str(cfg.get("telegramChatId", "")).strip()
    if not token or not chat_id:
        raise ValueError("Configurazione Telegram incompleta")
    payload = parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload, method="POST")
    with request.urlopen(req, timeout=10) as response:
        if response.status >= 300:
            raise RuntimeError(f"Telegram HTTP {response.status}")

def send_email_message(cfg, subject, body):
    required = ["smtpHost", "smtpPort", "emailFrom", "emailTo"]
    missing = [key for key in required if not str(cfg.get(key, "")).strip()]
    if missing:
        raise ValueError("Configurazione email incompleta: " + ", ".join(missing))

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["emailFrom"]
    msg["To"] = cfg["emailTo"]
    msg.set_content(body)

    host = str(cfg.get("smtpHost", "")).strip()
    port = int(cfg.get("smtpPort", 587))
    user = str(cfg.get("smtpUser", "")).strip()
    password = str(cfg.get("smtpPass", ""))
    use_tls = _bool(cfg.get("smtpTls", True), True)

    if use_tls:
        context = ssl.create_default_context()
        with smtplib.SMTP(host, port, timeout=10) as server:
            server.starttls(context=context)
            if user:
                server.login(user, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=10) as server:
            if user:
                server.login(user, password)
            server.send_message(msg)

def send_silence_alert(config, recorder_name, duration, dbfs):
    if not _bool(config.get("silenceEnabled"), False):
        return [], []

    text = (
        f"[MultiRec] Silenzio rilevato\n"
        f"Recorder: {recorder_name}\n"
        f"Durata: {duration:.1f}s\n"
        f"Livello: {dbfs:.1f} dBFS\n"
        f"Ora UTC: {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')}"
    )
    sent = []
    errors = []

    if _bool(config.get("telegramEnabled"), False):
        try:
            send_telegram_message(config, text)
            sent.append("telegram")
        except Exception as exc:
            errors.append(f"telegram: {exc}")

    if _bool(config.get("emailEnabled"), False):
        try:
            send_email_message(config, f"Silenzio rilevato - {recorder_name}", text)
            sent.append("email")
        except Exception as exc:
            errors.append(f"email: {exc}")

    return sent, errors



# ── Main ───────────────────────────────────────────────
async def main():
    print(f"""
╔══════════════════════════════════════════════╗
║     MultiRec Broadcast — Backend Server      ║
╠══════════════════════════════════════════════╣
║  WebSocket: ws://{HOST}:{PORT:<27} ║
║  Output:    {str(DEFAULT_OUTPUT_DIR)[:42]:<42} ║
║  Audio:     {"sounddevice OK" if AUDIO_AVAILABLE else "DEMO MODE (installa sounddevice)"}{"            " if AUDIO_AVAILABLE else "   "} ║
╚══════════════════════════════════════════════╝

Premi Ctrl+C per fermare.
""")
    if AUDIO_AVAILABLE:
        print("Dispositivi audio rilevati:")
        for d in get_devices():
            marker = " ◄ DEFAULT" if d.get('is_default') else ""
            print(f"  [{d['index']:2}] {d['name'][:45]:<45} {d['channels']}ch  {d['samplerate']}Hz  [{d['hostapi']}]{marker}")
        print()

    async with websockets.serve(handler, HOST, PORT):
        await asyncio.gather(
            asyncio.Future(),   # run forever
            level_broadcast_loop()
        )

if __name__ == "__main__":
    asyncio.run(main())
