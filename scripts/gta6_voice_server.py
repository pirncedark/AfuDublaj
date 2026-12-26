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
import json
import logging
import os
import re
import sqlite3
import subprocess
import wave
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

RATE = 16000
MAX_BODY = RATE * 2 * 4  # 4 seconds
DEFAULT_VOICES = {'male': 'en-US-BrianMultilingualNeural', 'female': 'en-US-AvaMultilingualNeural'}
DEFAULT_MALE_EXTRA = ['en-US-AndrewMultilingualNeural', 'en-AU-WilliamMultilingualNeural',
                      'it-IT-GiuseppeMultilingualNeural', 'ko-KR-HyunsuMultilingualNeural']
DEFAULT_FEMALE_EXTRA = ['en-US-EmmaMultilingualNeural', 'pt-BR-ThalitaMultilingualNeural']
DEFAULT_NAMED = {'jason': DEFAULT_VOICES['male'], 'lucia': DEFAULT_VOICES['female']}
SAME_SPEAKER = 0.4      # cosine; measured on one-second clips, see s5/esik.py
STABLE_LINES = 5        # a speaker gets a voice of their own after this many lines
SWEARS = re.compile(r'siktir|amına|\bpiç|\bsikik|göt|orospu|kaltak', re.I)
WHISPER = re.compile(r'fısıl|\bşşt|\bşş+\b|sessiz ol', re.I)
PATH_RE = re.compile(r'^/ses/([0-9a-f]{8})(\?sansur=1)?$')
# Küfür sansürü: küfür sözcüğü (ya da kalıbı) yerine o sesin tek 'Lanet olsun!' klibi.
SWEAR_SPAN = re.compile(
    r"(has+iktir|siktir(\s+git|\s+ol)?|sikey[ia]m|sikerim|sikim|sikik\w*|sikti\w*|sikiş\w*|\bsik\w*"
    r"|amına\s+(koy\w*|soku\w*)|amına|amk|\bamcık\w*|orospu(\s+çocuğu)?\w*|piç\w*|göt\w*|kaltak\w*"
    r"|yavşak\w*|pezevenk\w*|ibne\w*|kahpe\w*|sürtük\w*|şerefsiz\w*|puşt\w*|gavat\w*"
    # cinsel ve ağır argo (12 Ara kullanıcı kararı)
    r"|\bseviş\w*|\bdalyar+ak\w*|\bfahişe\w*|\bkevaşe\w*|\bkaşar\w*"
    r"|\banan(ı|ın|ıza|ızı)(\s+\w+)?|\bavra[dt]\w*|\bbok\b|\boç\b)", re.I)
# Önce yumuşatılan argo ve cinsel isimler; cümle bozulmasın diye 'lanet olsun' yerine.
MILD = [
    (re.compile(r'\btaş+ak(\s+m[ıi])?\s+geç', re.I), lambda m: 'dalga' + (' mı' if m.group(1) else '') + ' geç'),
    (re.compile(r'\b(seks|porno|yar+ak|taş+ak|çük)\w*', re.I), 'şey'),
    (re.compile(r'\s*\blan\b', re.I), ''),
    (re.compile(r'\bboktan\b', re.I), 'berbat'),
]


def censor_text(text):
    """Sansürlü metin: küfürler 'lanet olsun', cinsel isimler 'şey', hafif argo yumuşatılmış."""
    out = text
    for pattern, repl in MILD:
        out = pattern.sub(repl, out)
    out = SWEAR_SPAN.sub('lanet olsun', out)
    out = re.sub(r'\s+([,!?.])', r'\1', re.sub(r'\s{2,}', ' ', out)).strip(' ,')
    return out[:1].upper() + out[1:] if out else out
CURSE_TEXT = 'Lanet olsun!'
logger = logging.getLogger('gta6-voice')


def _character_aliases(key, info):
    """Return normalized lowercase lookup keys for a character entry."""
    raw = [key, key.replace('_', '-'), info.get('gorunen_ad', '')] + list(info.get('takma_adlar', []))
    out = set()
    for item in raw:
        norm = (item or '').strip().lower()
        if norm:
            out.add(norm)
            out.add(norm.replace("'", ''))
    return out


def load_character_profile(root=None):
    """Load character voices, pool order and aliases from karakter_ses_yapisi.json."""
    candidates = []
    if root is not None:
        candidates.append(Path(root) / 'karakter_ses_yapisi.json')
    candidates.append(Path(__file__).with_name('karakter_ses_yapisi.json'))
    data = None
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                break
            except (OSError, ValueError) as exc:
                logger.warning('karakter_ses_yapisi.json okunamadi (%s): %s', path, exc)
    if not isinstance(data, dict):
        return {
            'voices': dict(DEFAULT_VOICES),
            'male_extra': list(DEFAULT_MALE_EXTRA),
            'female_extra': list(DEFAULT_FEMALE_EXTRA),
            'named': dict(DEFAULT_NAMED),
            'genders': {'jason': 'male', 'lucia': 'female'},
            'default_voice': DEFAULT_MALE_EXTRA[0],
        }
    gdefaults = data.get('cinsiyet_varsayilanlari', {})
    voices = {
        'male': gdefaults.get('erkek') or DEFAULT_VOICES['male'],
        'female': gdefaults.get('kadin') or DEFAULT_VOICES['female'],
    }
    pool = data.get('ses_havuzu', {})
    male_extra = [v for v in pool.get('erkek', DEFAULT_MALE_EXTRA) if v != voices['male']] or list(DEFAULT_MALE_EXTRA)
    female_extra = [v for v in pool.get('kadin', DEFAULT_FEMALE_EXTRA) if v != voices['female']] or list(DEFAULT_FEMALE_EXTRA)
    named, genders = {}, {}
    for key, info in data.get('ana_karakterler', {}).items():
        voice = (info or {}).get('ses')
        if not voice:
            continue
        gender = 'female' if info.get('cinsiyet') == 'kadin' else 'male'
        for alias in _character_aliases(key, info):
            named[alias] = voice
            genders[alias] = gender
    return {
        'voices': voices,
        'male_extra': male_extra,
        'female_extra': female_extra,
        'named': named or dict(DEFAULT_NAMED),
        'genders': genders,
        'default_voice': data.get('varsayilan_ses') or male_extra[0],
    }


def resolve_character_voice(name, profile):
    """Map a character name or alias to its configured TTS voice (or keep explicit voice ID)."""
    clean = (name or '').strip()
    if not clean:
        return None
    low = clean.lower()
    named = profile['named']
    return named.get(low) or named.get(low.replace("'", '')) or clean


_DEFAULT_PROFILE = load_character_profile()
VOICES = _DEFAULT_PROFILE['voices']
MALE_EXTRA = _DEFAULT_PROFILE['male_extra']
FEMALE_EXTRA = _DEFAULT_PROFILE['female_extra']
NAMED = _DEFAULT_PROFILE['named']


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


def prosody(text):
    """Tone from the line itself. edge-tts has no emotion styles: only rate, pitch and volume."""
    rate = pitch = volume = 0
    if WHISPER.search(text):
        rate, pitch, volume = -8, -4, -35
    else:
        if '!' in text:
            rate, pitch, volume = 8, 5, 12
        if SWEARS.search(text):
            rate, volume = rate + 4, volume + 8
        if text.rstrip(' "\'”').endswith(('...', '…')):
            rate, pitch = rate - 10, pitch - 3
        elif text.rstrip(' "\'”').endswith('?') and '!' not in text:
            pitch = 3
    return {'rate': f'{rate:+d}%', 'pitch': f'{pitch:+d}Hz', 'volume': f'{volume:+d}%'}


def compact(source, dest):
    """Trim silence at both ends and store as 32 kbps mono MP3 (about 40% smaller)."""
    trim = ('silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05,areverse,'
            'silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.12,areverse')
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(source), '-af', trim,
                    '-ac', '1', '-ar', '24000', '-c:a', 'libmp3lame', '-b:a', '32k', '-f', 'mp3', str(dest)],
                   check=True, timeout=30)


async def edge_save(text, voice, dest):
    import edge_tts
    raw = Path(f'{dest}.raw')
    try:
        await edge_tts.Communicate(text, voice, **prosody(text)).save(str(raw))
        await asyncio.to_thread(compact, raw, dest)
    finally:
        raw.unlink(missing_ok=True)


def edge_tts_synthesize(text, voice, dest):
    async def run():
        await asyncio.wait_for(edge_save(text, voice, dest), timeout=20)

    asyncio.run(run())


class SpeakerBook:
    """Group lines by voice fingerprint so that each character keeps one Turkish voice.

    The fingerprint only tells speakers apart; no voice is cloned. kumeler.json
    ({"3": "jason", "7": "en-US-EmmaMultilingualNeural"}) names a group by hand.
    """

    def __init__(self, root, embed):
        self.root = Path(root)
        self.embed = embed
        self.profile = load_character_profile(self.root)
        self.samples = self.root / 'kume-ornek'
        self.samples.mkdir(exist_ok=True)
        self._lock = threading.Lock()
        with self._db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS kume(id INTEGER PRIMARY KEY, cinsiyet TEXT, merkez BLOB, sayi INTEGER, ses TEXT)')

    def _db(self):
        return sqlite3.connect(self.root / 'cinsiyet.sqlite', timeout=10)

    def assign(self, audio, gender):
        vector = self.embed(audio)
        with self._lock:
            db = self._db()
            try:
                with db:
                    best, score = None, SAME_SPEAKER
                    for key, blob, count in db.execute('SELECT id, merkez, sayi FROM kume WHERE cinsiyet=?', (gender,)):
                        centre = np.frombuffer(blob, np.float32)
                        similarity = float(vector @ centre / (np.linalg.norm(centre) or 1))
                        if similarity >= score:
                            best, score, best_centre, best_count = key, similarity, centre, count
                    if best is None:
                        best = db.execute('INSERT INTO kume(cinsiyet, merkez, sayi) VALUES(?,?,1)',
                                          (gender, vector.astype(np.float32).tobytes())).lastrowid
                        count = 1
                    else:
                        count = best_count + 1
                        centre = (best_centre * best_count + vector) / count
                        db.execute('UPDATE kume SET merkez=?, sayi=? WHERE id=?',
                                   (centre.astype(np.float32).tobytes(), count, best))
                    if count == STABLE_LINES:
                        taken = [r[0] for r in db.execute('SELECT ses FROM kume WHERE cinsiyet=? AND ses IS NOT NULL', (gender,))]
                        # the first frequent man/woman are most likely the two leads
                        extra = self.profile['male_extra'] if gender == 'male' else self.profile['female_extra']
                        order = [self.profile['voices'][gender]] + extra
                        voice = next((x for x in order if x not in taken), order[1 + len(taken) % (len(order) - 1)])
                        db.execute('UPDATE kume SET ses=? WHERE id=?', (voice, best))
            finally:
                db.close()
        if count <= 3:   # a few original samples, to name the group later by ear
            with wave.open(str(self.samples / f'kume-{best}-{count}.wav'), 'wb') as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(RATE)
                out.writeframes((np.clip(audio, -1, 0.999) * 32767).astype(np.int16).tobytes())
        return best

    def voice(self, group, gender):
        try:
            named = json.loads((self.root / 'kumeler.json').read_text(encoding='utf-8')).get(str(group))
        except (OSError, ValueError):
            named = None
        if named:
            return resolve_character_voice(named, self.profile)
        db = self._db()
        try:
            row = db.execute('SELECT ses FROM kume WHERE id=?', (group,)).fetchone()
        finally:
            db.close()
        return (row and row[0]) or self.profile['voices'][gender]


def clip_name(hash_hex, voice, voices=None):
    table = voices or VOICES
    key = next((g for g, v in table.items() if v == voice), voice)
    return f'{hash_hex}_{key}.mp3'


def load_embedder(model):
    import kaldi_native_fbank as knf
    import onnxruntime as ort
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    session = ort.InferenceSession(str(model), options, providers=['CPUExecutionProvider'])

    def embed(audio):
        config = knf.FbankOptions()
        config.frame_opts.dither = 0
        config.frame_opts.window_type = 'hamming'
        config.mel_opts.num_bins = 80
        bank = knf.OnlineFbank(config)
        bank.accept_waveform(RATE, (audio * 32768).tolist())
        bank.input_finished()
        features = np.stack([bank.get_frame(i) for i in range(bank.num_frames_ready)]).astype(np.float32)
        features -= features.mean(axis=0)
        vector = session.run(None, {session.get_inputs()[0].name: features[None]})[0][0]
        return vector / np.linalg.norm(vector)

    return embed


class VoiceStore:
    def __init__(self, root, classify, synthesize=edge_tts_synthesize, speakers=None):
        self.speakers = speakers          # SpeakerBook or None
        self.root = Path(root)
        self.profile = speakers.profile if speakers is not None else load_character_profile(self.root)
        self.clips = self.root / 'ses-cinsiyet'
        self.clips.mkdir(parents=True, exist_ok=True)
        self.classify = classify          # audio -> ('male'|'female'|None, confidence)
        self.synthesize = synthesize
        self._locks = {}
        self._guard = threading.Lock()
        self._tts_slots = threading.Semaphore(4)
        self._has_speaker_col = self._detect_speaker_col()
        with self._db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS cinsiyet(hash TEXT PRIMARY KEY, cinsiyet TEXT, guven REAL, zaman REAL, kume INTEGER)')

    def _db(self):
        return sqlite3.connect(self.root / 'cinsiyet.sqlite', timeout=10)

    def _query(self, file, sql, args, fetch_all=False):
        db = sqlite3.connect(f'file:{self.root / file}?mode=ro', uri=True, timeout=10)
        try:
            cur = db.execute(sql, args)
            return cur.fetchall() if fetch_all else cur.fetchone()
        finally:
            db.close()

    def _detect_speaker_col(self):
        try:
            cols = self._query('replikler.sqlite', 'PRAGMA table_info(replik)', (), fetch_all=True)
            return any(col[1] == 'konusan_adi' for col in cols)
        except sqlite3.Error:
            return False

    def spoken_line(self, hash_hex):
        """Return (text, speaker_name) or (None, None) when the line is not spoken dialogue."""
        key = int(hash_hex, 16)
        cls = self._query('sinif.sqlite', 'SELECT sinif FROM sinif WHERE hash=?', (key,))
        if not cls or cls[0] != 'konusma':
            return None, None
        sql = ('SELECT seslendirme_metni, konusan_adi FROM replik WHERE hash=?'
               if self._has_speaker_col else 'SELECT seslendirme_metni FROM replik WHERE hash=?')
        row = self._query('replikler.sqlite', sql, (key,))
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>|~[^~]*~', ' ', row[0] if row else '')).strip()
        if not re.search(r'\w', text):
            return None, None
        speaker = row[1].strip() if (self._has_speaker_col and row and len(row) > 1 and row[1]) else None
        return text, speaker

    def spoken_text(self, hash_hex):
        """Text to read, or None when the line is not a character's spoken line."""
        return self.spoken_line(hash_hex)[0]

    def known_line(self, hash_hex):
        db = self._db()
        try:
            row = db.execute('SELECT cinsiyet, kume FROM cinsiyet WHERE hash=?', (hash_hex,)).fetchone()
            return row if row else (None, None)
        finally:
            db.close()

    def remember(self, hash_hex, gender, confidence, group=None):
        db = self._db()
        try:
            with db:
                db.execute('INSERT OR REPLACE INTO cinsiyet VALUES(?,?,?,?,?)', (hash_hex, gender, confidence, time.time(), group))
        finally:
            db.close()

    def clip(self, hash_hex, voice, text):
        dest = self.clips / clip_name(hash_hex, voice, self.profile['voices'])
        with self._guard:
            lock = self._locks.setdefault(dest.name, threading.Lock())
        with lock:
            if not dest.is_file() or dest.stat().st_size == 0:
                tmp = self.clips / f'.{dest.name}.tmp'
                with self._tts_slots:
                    self.synthesize(text, voice, tmp)
                os.replace(tmp, dest)
        return dest.read_bytes()

    def xtts_path(self, hash_hex, voice, text, censor):
        gender = next((g for g, v in self.profile['voices'].items() if v == voice), None)
        if not gender:
            return None
        swear = censor and censor_text(text) != text
        path = self.root / ('ses-xtts-sansur' if swear else 'ses-xtts') / f'{hash_hex}_{gender}.mp3'
        return path if path.is_file() and path.stat().st_size > 0 else None
    def out(self, hash_hex, voice, text, censor):
        # XTTS (erkek Damien, kadın Claribel): üretildiyse sabit, doğal Türkçe ses.
        xtts = self.xtts_path(hash_hex, voice, text, censor)
        if xtts is not None:
            return xtts.read_bytes()
        body = self.clip(hash_hex, voice, text)
        if not censor or not SWEAR_SPAN.search(text):
            return body
        try:
            return self.censored(hash_hex, voice, text)
        except Exception as exc:
            logger.warning('%s censor failed: %s', hash_hex, exc)
            return self.curse(voice).read_bytes()
    def curse(self, voice):
        dest = self.root / 'sansur' / 'lanet' / f'{voice}.mp3'
        if not dest.is_file() or dest.stat().st_size == 0:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f'.{dest.name}.tmp')
            with self._tts_slots:
                self.synthesize(CURSE_TEXT, voice, tmp)
            os.replace(tmp, dest)
        return dest
    def swear_spans(self, hash_hex, voice, text, source):
        """[[start_s, end_s], ...]: Whisper timings when known, else by character position."""
        gender = next((g for g, v in self.profile['voices'].items() if v == voice), None)
        db_path = self.root / 'sansur' / 'sansur.sqlite'
        if gender and db_path.is_file():
            try:
                row = self._query('sansur/sansur.sqlite', 'SELECT araliklar FROM sansur WHERE hash=? AND cinsiyet=?',
                                  (hash_hex, gender))
                if row and row[0] and row[0] != 'null':
                    return json.loads(row[0])
            except sqlite3.Error:
                pass
        length = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0',
                                       str(source)], capture_output=True, text=True, timeout=10).stdout or 0)
        return [[length * m.start() / len(text), length * m.end() / len(text)] for m in SWEAR_SPAN.finditer(text)]
    def censored(self, hash_hex, voice, text):
        source = self.clips / clip_name(hash_hex, voice, self.profile['voices'])
        dest = self.root / 'ses-sansur' / source.name
        if dest.is_file() and dest.stat().st_size > 0:
            return dest.read_bytes()
        dest.parent.mkdir(exist_ok=True)
        curse = self.curse(voice)
        spans = self.swear_spans(hash_hex, voice, text, source)
        parts, labels, at = [], [], 0.0
        for start, end in spans:
            if start > at + 0.02:
                parts.append(f'[0:a]atrim={at:.3f}:{start:.3f},asetpts=PTS-STARTPTS[p{len(parts)}]')
                labels.append(f'[p{len(parts) - 1}]')
            labels.append('[1:a]')
            at = max(at, end)
        parts.append(f'[0:a]atrim=start={at:.3f},asetpts=PTS-STARTPTS[p{len(parts)}]')
        labels.append(f'[p{len(parts) - 1}]')
        curses = labels.count('[1:a]')
        graph = ';'.join(parts)
        if curses > 1:
            graph += ';[1:a]asplit=' + str(curses) + ''.join(f'[c{i}]' for i in range(curses))
            k = iter(range(curses))
            labels = [f'[c{next(k)}]' if x == '[1:a]' else x for x in labels]
        graph += ';' + ''.join(labels) + f'concat=n={len(labels)}:v=0:a=1[o]'
        tmp = dest.with_name(f'.{dest.name}.tmp')
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(source), '-i', str(curse),
                        '-filter_complex', graph, '-map', '[o]', '-ac', '1', '-ar', '24000', '-c:a', 'libmp3lame',
                        '-b:a', '32k', '-f', 'mp3', str(tmp)], check=True, timeout=30)
        os.replace(tmp, dest)
        return dest.read_bytes()
    def _prepare(self, hash_hex, voice, text):
        try:
            self.clip(hash_hex, voice, text)
        except Exception as exc:
            logger.warning('%s %s prepare failed: %s', hash_hex, voice, exc)

    def handle(self, hash_hex, pcm, censor=False):
        """Return (status, body, headers). pcm is None for GET."""
        text, speaker = self.spoken_line(hash_hex)
        if text is None:
            return 204, b'', {'X-Neden': 'konusma_degil'}
        if speaker:
            low = speaker.lower()
            char_voice = self.profile['named'].get(low) or self.profile['named'].get(low.replace("'", ''))
            if char_voice:
                char_gender = self.profile['genders'].get(
                    low, self.profile['genders'].get(low.replace("'", ''), 'male'))
                return 200, self.out(hash_hex, char_voice, text, censor), {
                    'X-Cinsiyet': char_gender,
                    'X-Karakter': speaker,
                    'Content-Type': 'audio/mpeg',
                }
        gender, group = self.known_line(hash_hex)
        if gender is None:
            if pcm is None:
                for voice in self.profile['voices'].values():
                    threading.Thread(target=self._prepare, args=(hash_hex, voice, text), daemon=True).start()
                return 404, b'', {}
            audio = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32) / 32768
            if len(audio) < RATE * 0.6 or float(np.sqrt(np.mean(audio ** 2))) < 1e-3:
                return 204, b'', {'X-Neden': 'sessiz'}
            if is_radio(audio):
                return 204, b'', {'X-Neden': 'radyo'}
            gender, confidence = self.classify(audio)
            if gender is None:
                return 204, b'', {'X-Neden': 'emin_degil'}
            if self.speakers is not None:
                group = self.speakers.assign(audio, gender)
            self.remember(hash_hex, gender, confidence, group)
        voice = (self.speakers.voice(group, gender) if self.speakers is not None and group
                 else self.profile['voices'][gender])
        headers = {'X-Cinsiyet': gender, 'Content-Type': 'audio/mpeg'}
        if self.xtts_path(hash_hex, voice, text, censor) is not None:
            headers['X-Ses'] = 'xtts'
        return 200, self.out(hash_hex, voice, text, censor), headers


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
                status, body, headers = store.handle(match.group(1), pcm, censor=bool(match.group(2)))
            except Exception as exc:
                logger.warning('%s failed: %s', match.group(1), exc)
                return self._reply(502)
            logger.info('%s %s %s %s %.0f ms', self.command, match.group(1), status,
                        headers.get('X-Karakter') or headers.get('X-Neden') or headers.get('X-Cinsiyet') or '-',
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
    parser.add_argument('--speaker-model', default='', help='speaker embedding ONNX; empty: man/woman only')
    parser.add_argument('--features', default=str(here.parent / 'src/afudublaj/tts/speaker_gender.py'))
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=47711)
    parser.add_argument('--allow', action='append', default=[], help='client IP allowed (repeatable)')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    speakers = SpeakerBook(args.root, load_embedder(args.speaker_model)) if args.speaker_model else None
    store = VoiceStore(args.root, load_classifier(args.features, args.model), speakers=speakers)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(store, set(args.allow)))
    server.daemon_threads = True
    logger.info('listening on %s:%d', args.host, args.port)
    server.serve_forever()


if __name__ == '__main__':
    main()
