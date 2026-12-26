import importlib.util
import socket
import sqlite3
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest

from afudublaj.game.gta6_server_voice import SAMPLE_RATE, ServerLineSource
from afudublaj.game.gta6_udp import AudioClipCache, Gta6VoiceService, SpeechClassFilter

_spec = importlib.util.spec_from_file_location(
    'gta6_voice_server', Path(__file__).resolve().parents[1] / 'scripts' / 'gta6_voice_server.py')
server_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server_mod)

SPOKEN, HINT = '00001234', '00005678'


def _tone(hz, seconds=1.0):
    n = np.arange(int(seconds * SAMPLE_RATE))
    return (0.2 * np.sin(2 * np.pi * hz * n / SAMPLE_RATE)).astype(np.float32)


class _Capture:
    error = None

    def __init__(self, audio):
        self.audio, self.asked = audio, []

    def start(self):
        return True

    def stop(self):
        pass

    def recent(self, seconds):
        self.asked.append(seconds)
        return self.audio


@pytest.fixture
def server(tmp_path):
    for file, sql, rows in (
        ('sinif.sqlite', 'CREATE TABLE sinif(hash INTEGER PRIMARY KEY, sinif TEXT, guven REAL)',
         [(0x1234, 'konusma', 1.0), (0x5678, 'arayuz_ipucu', 1.0)]),
        ('replikler.sqlite', 'CREATE TABLE replik(hash INTEGER PRIMARY KEY, seslendirme_metni TEXT)',
         [(0x1234, 'Hadi gidelim!'), (0x5678, 'Otur')]),
    ):
        db = sqlite3.connect(tmp_path / file)
        db.execute(sql)
        db.executemany(f'INSERT INTO {file.split(".")[0].replace("replikler", "replik")} VALUES({",".join("?" * len(rows[0]))})', rows)
        db.commit()
        db.close()
    calls = {'classify': 0, 'tts': []}

    def classify(audio):
        calls['classify'] += 1
        return 'female', 0.99

    def synthesize(text, voice, dest):
        calls['tts'].append((text, voice))
        Path(dest).write_bytes(b'MP3' + voice.encode())

    store = server_mod.VoiceStore(tmp_path, classify, synthesize)
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), server_mod.make_handler(store, {'127.0.0.1'}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{httpd.server_port}', calls, tmp_path
    httpd.shutdown()
    httpd.server_close()


def test_line_is_classified_once_then_served_without_audio(server, tmp_path):
    url, calls, root = server
    capture = _Capture(_tone(200))
    source = ServerLineSource(url, capture=capture, capture_sec=0.7)
    assert source.start()
    capture.audio = _tone(200)
    for _ in range(2):
        source.prefetch(SPOKEN)
        assert source.fetch(SPOKEN, root / 'out.mp3')
    assert (root / 'out.mp3').read_bytes() == b'MP3en-US-AvaMultilingualNeural'
    assert calls['classify'] == 1
    assert sorted(v for _, v in calls['tts']) == ['en-US-AvaMultilingualNeural', 'en-US-BrianMultilingualNeural']
    assert len(capture.asked) == 1  # second time: no audio taken or sent
    source.stop()


def test_hint_text_and_silence_are_not_voiced(server):
    url, calls, root = server
    source = ServerLineSource(url, capture=_Capture(np.zeros(SAMPLE_RATE, np.float32)), capture_sec=0.7)
    assert source.start()
    for line in (HINT, SPOKEN):
        source.prefetch(line)
        assert not source.fetch(line, root / 'out.mp3')
    assert calls['classify'] == 0
    assert all(text == 'Hadi gidelim!' for text, _ in calls['tts'])  # the hint is never synthesized
    source.stop()


def test_radio_filter():
    rng = np.random.default_rng(0)
    full = rng.normal(0, 0.1, SAMPLE_RATE).astype(np.float32)
    spectrum = np.fft.rfft(full)
    hz = np.fft.rfftfreq(len(full), 1 / SAMPLE_RATE)
    spectrum[(hz < 300) | (hz > 3400)] = 0
    assert server_mod.is_radio(np.fft.irfft(spectrum).astype(np.float32))
    assert not server_mod.is_radio(full)


@pytest.mark.parametrize('xtts, played_name', [(True, f'{SPOKEN}.mp3'), (False, f'.gecici-{SPOKEN}.mp3')])
def test_service_prefetches_and_plays(server, xtts, played_name):
    url, calls, root = server
    if xtts:  # the final voice is kept as <hash>.mp3; any other clip stays a scratch file
        (root / 'ses-xtts').mkdir()
        for gender in ('female', 'male'):
            (root / 'ses-xtts' / f'{SPOKEN}_{gender}.mp3').write_bytes(b'XTTS')
    clips = root / 'clips'

    class Player:
        played = []

        def play(self, path, volume, stop):
            self.played.append(path.name)
            return True

        def close(self):
            pass

    source = ServerLineSource(url, capture=_Capture(_tone(200)), local_dir=clips, capture_sec=0.7)
    service = Gta6VoiceService(
        udp_port=0, cache=AudioClipCache(cache_dir=clips, fetcher=source.fetch),
        class_filter=SpeechClassFilter(root / 'sinif.sqlite'), duck_enabled=False,
        player=Player(), line_source=source)
    assert service.start()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.sendto(f'{SPOKEN}\n'.encode(), ('127.0.0.1', service.status().bound_port))
    sock.close()
    deadline = time.monotonic() + 5
    while not Player.played and time.monotonic() < deadline:
        time.sleep(0.02)
    service.stop()
    assert Player.played == [played_name]
    assert (clips / f'{SPOKEN}.mp3').exists() == xtts


def test_tone_follows_the_line():
    assert server_mod.prosody('Hadi gidelim.') == {'rate': '+0%', 'pitch': '+0Hz', 'volume': '+0%'}
    assert server_mod.prosody('Kaç!')['rate'] == '+8%'
    assert server_mod.prosody('Siktir git!')['volume'] == '+20%'
    assert server_mod.prosody('Bilmiyorum...')['rate'] == '-10%'
    assert server_mod.prosody('Şşt, sessiz ol.')['volume'] == '-35%'


def test_each_speaker_keeps_a_voice_and_can_be_named(tmp_path):
    vectors = {1: np.array([1, 0, 0], np.float32), 2: np.array([0, 1, 0], np.float32)}
    book = server_mod.SpeakerBook(tmp_path, lambda audio: vectors[int(audio[0])])

    def line(who):
        return book.assign(np.full(100, who, np.float32), 'male')

    first = {line(1) for _ in range(5)}
    second = {line(2) for _ in range(5)}
    assert len(first) == 1 and len(second) == 1 and first != second
    a, b = first.pop(), second.pop()
    assert book.voice(a, 'male') == 'en-US-BrianMultilingualNeural'
    assert book.voice(b, 'male') == 'en-US-AndrewMultilingualNeural'
    (tmp_path / 'kumeler.json').write_text('{"%d": "jason"}' % b)
    assert book.voice(b, 'male') == 'en-US-BrianMultilingualNeural'
    assert len(list((tmp_path / 'kume-ornek').glob('*.wav'))) == 6
