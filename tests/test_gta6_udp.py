import json
import socket
import sqlite3
import threading
import time
from pathlib import Path

from afudublaj.core import config
from afudublaj.game.gta6_udp import (
    DUCK_ATTACK_MS,
    DUCK_HOLD_MS,
    DUCK_LEVEL,
    DUCK_PRE_MS,
    DUCK_RELEASE_MS,
    DUCK_TICK_MS,
    AudioClipCache,
    Gta6VoiceService,
    SmoothAudioDucker,
    SpeechClassFilter,
    MODE_CENSORED,
    MODE_OFF,
    MODE_ON,
    parse_hash_datagram,
    parse_mode_datagram,
)


class _FakeSession:
    def __init__(self, pid: int, name: str, volume: float = 1.0, active: bool = True):
        self.pid = pid
        self.name = name
        self.volume = volume
        self.active = active

    def get_volume(self) -> float:
        return self.volume

    def set_volume(self, level: float) -> None:
        self.volume = level


class _FakePlayer:
    def __init__(self, play_delay_sec: float = 0.01):
        self.played: list[tuple[str, float]] = []
        self.concurrent_violations = 0
        self._active = 0
        self._lock = threading.Lock()
        self._delay = play_delay_sec
        self.closed = False

    def play(self, path: Path, volume: float, stop_event: threading.Event) -> bool:
        with self._lock:
            self._active += 1
            if self._active > 1:
                self.concurrent_violations += 1
        try:
            if stop_event.wait(self._delay):
                return False
            self.played.append((path.stem, volume))
            return True
        finally:
            with self._lock:
                self._active -= 1

    def close(self) -> None:
        self.closed = True


def _make_sinif_db(db_path: Path, rows: list[tuple[str | int, str]], *, hex_col: bool = True) -> None:
    conn = sqlite3.connect(db_path)
    try:
        if hex_col:
            conn.execute('CREATE TABLE sinif (hash_hex TEXT PRIMARY KEY, sinif TEXT NOT NULL)')
            conn.executemany('INSERT INTO sinif (hash_hex, sinif) VALUES (?, ?)', rows)
        else:
            conn.execute('CREATE TABLE replik (hash INTEGER PRIMARY KEY, tur TEXT NOT NULL)')
            conn.executemany('INSERT INTO replik (hash, tur) VALUES (?, ?)', rows)
        conn.commit()
    finally:
        conn.close()


def test_parse_hash_datagram():
    assert parse_hash_datagram(b'00001234\n') == '00001234'
    assert parse_hash_datagram(b'DEADBEEF\r\n') == 'deadbeef'
    assert parse_hash_datagram('0xabcdef') == '00abcdef'
    assert parse_hash_datagram('1a') == '0000001a'
    assert parse_hash_datagram(b'') is None
    assert parse_hash_datagram(b'zzzzzzzz\n') is None
    assert parse_hash_datagram(b'123456789\n') is None
    assert parse_hash_datagram(b'\xff\xfe') is None


def test_speech_class_filter_only_konusma(tmp_path):
    db_hex = tmp_path / 'sinif.sqlite'
    _make_sinif_db(
        db_hex,
        [
            ('0000aaaa', 'konusma'),
            ('0000bbbb', 'arayuz'),
            ('0000cccc', 'Konuşma'),
            ('0000dddd', 'hud'),
        ],
        hex_col=True,
    )
    flt = SpeechClassFilter(db_hex)
    assert flt.is_loaded
    assert flt.count == 2
    assert flt.is_speech('0000aaaa')
    assert flt.is_speech('0000CCCC')
    assert not flt.is_speech('0000bbbb')
    assert not flt.is_speech('0000dddd')
    assert not flt.is_speech('ffffffff')

    db_int = tmp_path / 'replik_sinif.sqlite'
    _make_sinif_db(db_int, [(0x1234, 'konusma'), (0x5678, 'menu')], hex_col=False)
    flt_int = SpeechClassFilter(db_int)
    assert flt_int.is_speech('00001234')
    assert not flt_int.is_speech('00005678')

    missing = SpeechClassFilter(tmp_path / 'yok.sqlite')
    assert not missing.is_loaded
    assert missing.error
    assert not missing.is_speech('0000aaaa')


def test_clip_cache_local_remote_and_skip(tmp_path):
    cache_dir = tmp_path / 'ses'
    cache_dir.mkdir()
    local_file = cache_dir / '0000aaaa.mp3'
    local_file.write_bytes(b'ID3-local')

    fetched_calls: list[str] = []

    def fake_fetcher(hash_hex: str, dest_tmp: Path) -> bool:
        fetched_calls.append(hash_hex)
        if hash_hex == '0000eeee':
            dest_tmp.write_bytes(b'ID3-remote')
            return True
        return False

    cache = AudioClipCache(cache_dir=cache_dir, fetcher=fake_fetcher)

    p1, src1 = cache.fetch('0000aaaa')
    assert p1 == local_file and src1 == 'local'
    assert fetched_calls == []

    p2, src2 = cache.fetch('0000eeee')
    assert p2 == cache_dir / '0000eeee.mp3' and src2 == 'remote'
    assert fetched_calls == ['0000eeee']

    # Subsequent fetch hits local cache without calling fetcher again
    p2_again, src2_again = cache.fetch('0000eeee')
    assert p2_again == p2 and src2_again == 'local'
    assert fetched_calls == ['0000eeee']

    # Missing file skips cleanly without creating empty file
    p3, src3 = cache.fetch('0000cccc')
    assert p3 is None and src3 == 'miss'
    assert not (cache_dir / '0000cccc.mp3').exists()


def test_smooth_ducker_a4_timings_and_crash_restore(tmp_path):
    assert DUCK_LEVEL == 0.25
    assert DUCK_PRE_MS == 50
    assert DUCK_ATTACK_MS == 80
    assert DUCK_HOLD_MS == 250
    assert DUCK_RELEASE_MS == 300
    assert DUCK_TICK_MS == 15

    now = [0.0]
    game = _FakeSession(pid=4242, name='gta6.exe', volume=1.0, active=True)
    bg = _FakeSession(pid=9999, name='music.exe', volume=1.0, active=True)
    state_file = tmp_path / 'duck_state.json'

    ducker = SmoothAudioDucker(
        state_file=state_file,
        session_provider=lambda _own: [game, bg],
        foreground_pid_provider=lambda: 4242,
        clock=lambda: now[0],
    )

    ducker.request_duck()
    now[0] += 0.040  # halfway through 80 ms attack
    assert ducker.step_once()
    assert 0.25 < game.volume < 1.0
    assert bg.volume == 1.0  # targeted foreground session only

    now[0] += 0.050  # past 80 ms attack
    ducker.step_once()
    assert abs(game.volume - 0.25) < 1e-3

    # Release enters 250 ms hold first — volume stays ducked
    ducker.request_release()
    now[0] += 0.150
    assert ducker.step_once()
    assert abs(game.volume - 0.25) < 1e-3

    # After 250 ms hold, 300 ms release ramp begins
    now[0] += 0.150  # 300 ms since release request -> 50 ms into 300 ms release
    assert ducker.step_once()
    assert 0.25 < game.volume < 1.0

    now[0] += 0.300  # complete release
    ducker.step_once()
    assert abs(game.volume - 1.0) < 1e-3
    assert not state_file.exists()

    # Crash-safe restore on start()
    game.volume = 0.20
    state_file.write_text(json.dumps([{'pid': 4242, 'name': 'gta6.exe', 'volume': 0.85}]), encoding='utf-8')
    assert ducker.start()
    ducker.stop()
    assert abs(game.volume - 0.85) < 1e-3
    assert not state_file.exists()


def test_gta6_service_udp_queue_filter_and_ducking(tmp_path):
    db_path = tmp_path / 'sinif.sqlite'
    _make_sinif_db(
        db_path,
        [
            ('0000aaaa', 'konusma'),
            ('0000bbbb', 'arayuz'),
            ('0000cccc', 'konusma'),
            ('0000dddd', 'konusma'),
            ('0000eeee', 'konusma'),
        ],
    )
    cache_dir = tmp_path / 'ses'
    cache_dir.mkdir()
    (cache_dir / '0000aaaa.mp3').write_bytes(b'ID3-a')
    (cache_dir / '0000dddd.mp3').write_bytes(b'ID3-d')

    def fake_fetcher(hash_hex: str, dest_tmp: Path) -> bool:
        if hash_hex == '0000eeee':
            dest_tmp.write_bytes(b'ID3-e')
            return True
        return False

    game = _FakeSession(pid=777, name='gta6.exe', volume=1.0, active=True)
    ducker = SmoothAudioDucker(
        hold_ms=20,
        release_ms=20,
        attack_ms=10,
        tick_ms=5,
        state_file=tmp_path / 'duck.json',
        session_provider=lambda _own: [game],
        foreground_pid_provider=lambda: 777,
    )
    player = _FakePlayer(play_delay_sec=0.015)

    svc = Gta6VoiceService(
        udp_host='127.0.0.1',
        udp_port=0,
        cache=AudioClipCache(cache_dir=cache_dir, fetcher=fake_fetcher),
        class_filter=SpeechClassFilter(db_path),
        ducker=ducker,
        player=player,
        volume=0.8,
        pre_duck_ms=5,
        inter_line_gap_ms=5,
        repeat_window_sec=3.0,
    )

    assert svc.start()
    port = svc.status().bound_port
    assert port > 0

    try:
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for pkt in (
                b'0000aaaa\n',   # speech + local cache -> play #1
                b'0000aaaa\n',   # duplicate within 3s -> skip
                b'0000bbbb\n',   # arayuz -> filtered out
                b'0000cccc\n',   # speech + missing -> skip
                b'0000dddd\n',   # speech + local cache -> queued play #2
                b'0000eeee\n',   # speech + remote pull -> queued play #3
            ):
                sender.sendto(pkt, ('127.0.0.1', port))
        finally:
            sender.close()

        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            st = svc.status()
            if st.played_count == 3 and st.skipped_missing_count == 1 and st.skipped_class_count == 1:
                break
            time.sleep(0.01)

        st = svc.status()
        assert [h for h, _vol in player.played] == ['0000aaaa', '0000dddd', '0000eeee']
        assert all(abs(vol - 0.8) < 1e-6 for _h, vol in player.played)
        assert player.concurrent_violations == 0
        assert st.played_count == 3
        assert st.cache_hits == 2
        assert st.remote_hits == 1
        assert st.skipped_class_count == 1
        assert st.skipped_missing_count == 1
        assert st.skipped_duplicate_count >= 1
    finally:
        svc.stop()

    assert player.closed
    assert svc.status().state == 'off'
    assert abs(game.volume - 1.0) < 1e-3


def test_gta6_config_roundtrip(tmp_path, monkeypatch):
    cfg = tmp_path / 'settings.json'
    cfg.write_text(
        json.dumps({'gta6': {'enabled': True, 'volume': 72, 'udp_port': 47710, 'unknown': 1}}),
        encoding='utf-8',
    )
    monkeypatch.setattr(config, 'CONFIG_FILE', cfg)
    s = config._load_settings()
    assert s.gta6.enabled is True
    assert s.gta6.volume == 72
    assert s.gta6.udp_port == 47710


def test_clip_cache_http_fetch_404_and_circuit_breaker(tmp_path, monkeypatch):
    import io
    import urllib.error
    import urllib.request

    class _FakeResp:
        def __init__(self, status: int, body: bytes):
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    calls: list[str] = []

    def fake_urlopen(req, timeout=1.0):
        calls.append(req.full_url)
        if req.full_url.endswith('00001111.mp3'):
            return _FakeResp(200, b'ID3-http-ok')
        if req.full_url.endswith('00002222.mp3'):
            raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, io.BytesIO(b''))
        raise OSError('connection refused')

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    cache = AudioClipCache(cache_dir=tmp_path / 'ses', http_base_url='http://127.0.0.1:9999/ses')

    p, src = cache.fetch('00001111')
    assert p is not None and src == 'remote' and p.read_bytes() == b'ID3-http-ok'

    # 404 skips immediately and negative-caches without tripping circuit breaker
    p404, s404 = cache.fetch('00002222')
    assert p404 is None and s404 == 'miss'
    assert cache.fetch('00002222') == (None, 'miss')
    assert calls.count('http://127.0.0.1:9999/ses/00002222.mp3') == 1

    # 3 transport failures open the circuit breaker so the 4th skips immediately
    for h in ('00003331', '00003332', '00003333', '00003334'):
        assert cache.fetch(h) == (None, 'miss')
    assert len([u for u in calls if '0000333' in u]) == 3


def test_gta6_service_missing_sinif_db_sets_error(tmp_path):
    svc = Gta6VoiceService(
        udp_port=0,
        cache=AudioClipCache(cache_dir=tmp_path / 'ses', remote_enabled=False),
        class_filter=SpeechClassFilter(tmp_path / 'missing.sqlite'),
        duck_enabled=False,
        player=_FakePlayer(),
    )
    assert not svc.start()
    st = svc.status()
    assert st.state == 'error'
    assert st.error



def test_mode_datagram_off_and_censored(tmp_path):
    assert parse_mode_datagram(b'mod:2\n') == MODE_CENSORED
    assert parse_mode_datagram('mod:0') == MODE_OFF
    assert parse_mode_datagram(b'mod:9\n') is None
    assert parse_mode_datagram(b'00001234\n') is None
    assert parse_hash_datagram(b'mod:1\n') is None

    db_path = tmp_path / 'sinif.sqlite'
    _make_sinif_db(db_path, [('0000aaaa', 'konusma')])
    plain = tmp_path / 'ses'
    plain.mkdir()
    (plain / '0000aaaa.mp3').write_bytes(b'ID3-plain')
    censored = tmp_path / 'ses-sansur'
    censored.mkdir()
    (censored / '0000aaaa.mp3').write_bytes(b'ID3-censored')
    cache = AudioClipCache(cache_dir=plain, fetcher=lambda h, t: False)
    svc = Gta6VoiceService(udp_host='127.0.0.1', udp_port=0, cache=cache,
                           class_filter=SpeechClassFilter(db_path), player=_FakePlayer(), duck_enabled=False)
    assert svc.mode == MODE_ON
    assert svc.ingest_hash(b'mod:0\n') is False and svc.mode == MODE_OFF
    assert svc.ingest_hash(b'0000aaaa\n') is False  # silent while off
    svc.ingest_hash(b'mod:2\n')
    assert svc.mode == MODE_CENSORED
    path, _ = cache.fetch('0000aaaa')
    assert path.read_bytes() == b'ID3-censored'
    svc.ingest_hash(b'mod:1\n')
    path, _ = cache.fetch('0000aaaa')
    assert path.read_bytes() == b'ID3-plain'


def test_temporary_clip_is_played_but_not_kept(tmp_path):
    answers = iter(['temporary', True])

    def fetcher(hash_hex, tmp):
        tmp.write_bytes(b'ID3-clip')
        return next(answers)

    cache = AudioClipCache(cache_dir=tmp_path, fetcher=fetcher)
    path, source = cache.fetch('0000aaaa')
    assert source == 'remote' and path.read_bytes() == b'ID3-clip'
    assert cache.get_local('0000aaaa') is None  # old voice: asked again next time
    path, _ = cache.fetch('0000aaaa')
    assert cache.get_local('0000aaaa') == path  # XTTS voice: kept


def test_side_datagram_and_main_lines_only(tmp_path):
    from afudublaj.game.gta6_udp import parse_side_datagram
    assert parse_side_datagram(b'side:0\n') == 0
    assert parse_side_datagram('side:250') == 100
    assert parse_side_datagram(b'mod:1\n') is None
    cache = AudioClipCache(cache_dir=tmp_path / 'ses')
    cache.set_ana_only(True)
    assert cache.cache_dir.name == 'ses-ana'
    cache.set_censor(True)
    assert cache.cache_dir.name == 'ses-sansur-ana'
    cache.set_ana_only(False)
    assert cache.cache_dir.name == 'ses-sansur'
