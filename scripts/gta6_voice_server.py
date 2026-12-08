#!/usr/bin/env python3
"""GTA6 voice server: original game line audio -> man/woman -> Turkish edge-tts clip.

GET  /ses/<8hex>  200 mp3 (known line) | 204 not a spoken line | 404 send me the audio
POST /ses/<8hex>  body: 16 kHz mono s16le PCM of the original line
                  200 mp3 | 204 skipped (X-Neden: konusma_degil|sessiz|radyo|emin_degil)

A line is classified once; the decision is stored in cinsiyet.sqlite. Skips are not stored.
On the first GET both voices start synthesizing, so the clip is usually ready when the
audio arrives (about one second later).
"""
import argparse
import asyncio
import importlib.util
import logging
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

RATE = 16000
MAX_BODY = RATE * 2 * 4  # 4 seconds
VOICES = {'male': 'en-US-BrianMultilingualNeural', 'female': 'en-US-AvaMultilingualNeural'}
PATH_RE = re.compile(r'^/ses/([0-9a-f]{8})$')
logger = logging.getLogger('gta6-voice')


def is_radio(audio):
    """Telephone/radio effect: next to no energy below 250 Hz and above 4 kHz.

    Heuristic. Music or effects mixed over a radio line hide it.
    """
    n = 1024
    if len(audio) < n:
        return False
    frames = audio[: len(audio) // n * n].reshape(-1, n)
    energy = (frames ** 2).sum(axis=1)
    frames = frames[energy > energy.max() * 0.1]
    power = (np.abs(np.fft.rfft(frames * np.hanning(n), axis=1)) ** 2).sum(axis=0)
    hz = np.fft.rfftfreq(n, 1 / RATE)

    def band(lo, hi):
        return float(power[(hz >= lo) & (hz < hi)].sum())

    mid = band(300, 3400)
    return mid > 0 and band(4000, 7600) / mid < 0.004 and band(50, 220) / mid < 0.04


def edge_tts_synthesize(text, voice, dest):
    import edge_tts

    async def run():
        await asyncio.wait_for(edge_tts.Communicate(text, voice).save(str(dest)), timeout=12)

    asyncio.run(run())


class VoiceStore:
    def __init__(self, root, classify, synthesize=edge_tts_synthesize):
        self.root = Path(root)
        self.clips = self.root / 'ses-cinsiyet'
        self.clips.mkdir(parents=True, exist_ok=True)
        self.classify = classify          # audio -> ('male'|'female'|None, confidence)
        self.synthesize = synthesize
        self._locks = {}
        self._guard = threading.Lock()
        self._tts_slots = threading.Semaphore(4)
        with self._db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS cinsiyet(hash TEXT PRIMARY KEY, cinsiyet TEXT, guven REAL, zaman REAL)')

    def _db(self):
        return sqlite3.connect(self.root / 'cinsiyet.sqlite', timeout=10)

    def _query(self, file, sql, args):
        db = sqlite3.connect(f'file:{self.root / file}?mode=ro', uri=True, timeout=10)
        try:
            return db.execute(sql, args).fetchone()
        finally:
            db.close()

    def spoken_text(self, hash_hex):
        """Text to read, or None when the line is not a character's spoken line."""
        key = int(hash_hex, 16)
        cls = self._query('sinif.sqlite', 'SELECT sinif FROM sinif WHERE hash=?', (key,))
        if not cls or cls[0] != 'konusma':
            return None
        row = self._query('replikler.sqlite', 'SELECT seslendirme_metni FROM replik WHERE hash=?', (key,))
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>|~[^~]*~', ' ', row[0] if row else '')).strip()
        return text if re.search(r'\w', text) else None

    def known_gender(self, hash_hex):
        db = self._db()
        try:
            row = db.execute('SELECT cinsiyet FROM cinsiyet WHERE hash=?', (hash_hex,)).fetchone()
            return row[0] if row else None
        finally:
            db.close()

    def remember(self, hash_hex, gender, confidence):
        db = self._db()
        try:
            with db:
                db.execute('INSERT OR REPLACE INTO cinsiyet VALUES(?,?,?,?)', (hash_hex, gender, confidence, time.time()))
        finally:
            db.close()

    def clip(self, hash_hex, gender, text):
        dest = self.clips / f'{hash_hex}_{gender}.mp3'
        with self._guard:
            lock = self._locks.setdefault(dest.name, threading.Lock())
        with lock:
            if not dest.is_file() or dest.stat().st_size == 0:
                tmp = self.clips / f'.{dest.name}.tmp'
                with self._tts_slots:
                    self.synthesize(text, VOICES[gender], tmp)
                os.replace(tmp, dest)
        return dest.read_bytes()

    def _prepare(self, hash_hex, gender, text):
        try:
            self.clip(hash_hex, gender, text)
        except Exception as exc:
            logger.warning('%s %s prepare failed: %s', hash_hex, gender, exc)

    def handle(self, hash_hex, pcm):
        """Return (status, body, headers). pcm is None for GET."""
        text = self.spoken_text(hash_hex)
        if text is None:
            return 204, b'', {'X-Neden': 'konusma_degil'}
        gender = self.known_gender(hash_hex)
        if gender is None:
            if pcm is None:
                for voice_gender in VOICES:
                    threading.Thread(target=self._prepare, args=(hash_hex, voice_gender, text), daemon=True).start()
                return 404, b'', {}
            audio = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32) / 32768
            if len(audio) < RATE * 0.6 or float(np.sqrt(np.mean(audio ** 2))) < 1e-3:
                return 204, b'', {'X-Neden': 'sessiz'}
            if is_radio(audio):
                return 204, b'', {'X-Neden': 'radyo'}
            gender, confidence = self.classify(audio)
            if gender is None:
                return 204, b'', {'X-Neden': 'emin_degil'}
            self.remember(hash_hex, gender, confidence)
        return 200, self.clip(hash_hex, gender, text), {'X-Cinsiyet': gender, 'Content-Type': 'audio/mpeg'}


def make_handler(store, allowed):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        timeout = 30

        def log_message(self, *args):
            pass

        def _reply(self, status, body=b'', headers=None):
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve(self, with_body):
            if allowed and self.client_address[0] not in allowed:
                self.close_connection = True
                return self._reply(403)
            match = PATH_RE.match(self.path)
            pcm = None
            if with_body:
                size = int(self.headers.get('Content-Length') or 0)
                if not 0 <= size <= MAX_BODY:
                    self.close_connection = True
                    return self._reply(413)
                pcm = self.rfile.read(size)
            if not match:
                return self._reply(400)
            started = time.perf_counter()
            try:
                status, body, headers = store.handle(match.group(1), pcm)
            except Exception as exc:
                logger.warning('%s failed: %s', match.group(1), exc)
                return self._reply(502)
            logger.info('%s %s %s %s %.0f ms', self.command, match.group(1), status,
                        headers.get('X-Neden') or headers.get('X-Cinsiyet') or '-',
                        (time.perf_counter() - started) * 1000)
            self._reply(status, body, headers)

        def do_GET(self):
            self._serve(False)

        def do_POST(self):
            self._serve(True)

    return Handler


def load_classifier(speaker_gender_py, model):
    spec = importlib.util.spec_from_file_location('speaker_gender', speaker_gender_py)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SpeakerGenderDetector(model, threshold=0.9, threads=4).classify


def main():
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, help='folder with replikler.sqlite and sinif.sqlite')
    parser.add_argument('--model', required=True, help='gender_ecapa.onnx')
    parser.add_argument('--features', default=str(here.parent / 'src/afudublaj/tts/speaker_gender.py'))
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=47711)
    parser.add_argument('--allow', action='append', default=[], help='client IP allowed (repeatable)')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    store = VoiceStore(args.root, load_classifier(args.features, args.model))
    server = ThreadingHTTPServer((args.host, args.port), make_handler(store, set(args.allow)))
    server.daemon_threads = True
    logger.info('listening on %s:%d', args.host, args.port)
    server.serve_forever()


if __name__ == '__main__':
    main()
