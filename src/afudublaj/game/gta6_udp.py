"""GTA6 UDP Turkish voice player (Lane 4).

Listens for 8-char hex line hashes on UDP 127.0.0.1:47710, filters to
"konusma" lines using sinif.sqlite, plays cached ses/<hash>.mp3 clips
(or fetches missing ones from the server over HTTP/SSH and otherwise skips),
queues simultaneous lines sequentially, and ducks game audio with A4 timings.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from afudublaj.core.paths import CACHE_DIR
from afudublaj.i18n import t

logger = logging.getLogger(__name__)

DEFAULT_UDP_HOST = '127.0.0.1'
DEFAULT_UDP_PORT = 47710
DEFAULT_REMOTE_SSH_HOST = 'sunucu@100.65.108.37'
DEFAULT_REMOTE_SES_DIR = '~/gta6-turkce-ses/ses'

# A4 ducking timing & level constants (A4-gecikme-kalite.md §5 & §8)
DUCK_LEVEL = 0.25
DUCK_PRE_MS = 50
DUCK_ATTACK_MS = 80
DUCK_HOLD_MS = 250
DUCK_RELEASE_MS = 300
DUCK_TICK_MS = 15

DEFAULT_REPEAT_WINDOW_SEC = 3.0
DEFAULT_INTER_LINE_GAP_MS = 120
DEFAULT_MAX_QUEUE_SIZE = 12
DEFAULT_MAX_AGE_SEC = 5.0

_HEX_RE = re.compile(r'^(?:0[xX])?([0-9a-fA-F]{1,8})$')
_HASH_COLS = ('hash_hex', 'hash', 'replik_hash', 'line_hash', 'id')
_CLASS_COLS = ('sinif', 'sinif_adi', 'class', 'label', 'kategori', 'tur', 'tip', 'etiket')
_PREF_TABLES = ('sinif', 'siniflar', 'replik_sinif', 'replik', 'lines')
_CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


MODE_OFF, MODE_ON, MODE_CENSORED = 0, 1, 2
_MODE_RE = re.compile(r'^mod:([012])$')


def parse_mode_datagram(payload: bytes | str) -> int | None:
    """b'mod:2\\n' from the launcher's F8 key -> 2; anything else -> None."""
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode('ascii', errors='replace')
    if not isinstance(payload, str):
        return None
    match = _MODE_RE.match(payload.strip())
    return int(match.group(1)) if match else None


def parse_side_datagram(payload: bytes | str) -> int | None:
    """b'side:0\n' from the game: side-character volume 0..100 (0 = main lines only)."""
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode('ascii', errors='replace')
    if not isinstance(payload, str):
        return None
    match = re.match(r'^side:(\d{1,3})$', payload.strip())
    return min(100, int(match.group(1))) if match else None


def parse_hash_datagram(payload: bytes | str) -> str | None:
    """Parse a UDP payload like b'00001234\\n' into an 8-char lowercase hex string."""
    if isinstance(payload, (bytes, bytearray)):
        try:
            text = payload.decode('utf-8', errors='strict')
        except UnicodeDecodeError:
            return None
    elif isinstance(payload, str):
        text = payload
    else:
        return None

    token = text.strip()
    if not token:
        return None
    match = _HEX_RE.match(token)
    if not match:
        return None
    return f'{int(match.group(1), 16):08x}'


def _normalize_class_name(value: object) -> str:
    if value is None:
        return ''
    text = str(value).strip().casefold()
    return text.replace('ş', 's').replace('ı', 'i')


def _default_sinif_candidates() -> list[Path]:
    candidates = [
        CACHE_DIR.parent / 'gta6' / 'sinif.sqlite',
        Path(__file__).resolve().parents[4] / 's3-ayiklama' / 'sinif.sqlite',
    ]
    repo_gorev = Path.home() / 'Desktop' / 'afuproject' / '_gorev' / '2026-12-08-gta6-turkce-ses' / 's3-ayiklama' / 'sinif.sqlite'
    if repo_gorev not in candidates:
        candidates.append(repo_gorev)
    return candidates


def resolve_default_sinif_db() -> Path | None:
    """Return the first existing sinif.sqlite path from standard locations."""
    for candidate in _default_sinif_candidates():
        if candidate.is_file():
            return candidate
    return None


def resolve_default_cache_dir() -> Path:
    """Return the default local directory for cached ses/<hash>.mp3 files."""
    return CACHE_DIR.parent / 'gta6' / 'ses'


class SpeechClassFilter:
    """Read-only filter allowing only hashes classified as 'konusma' in sinif.sqlite."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        allowed_class: str = 'konusma',
        allow_when_missing: bool = False,
    ):
        self.db_path = Path(db_path) if db_path else None
        self.allowed_class = _normalize_class_name(allowed_class)
        self.allow_when_missing = allow_when_missing
        self._speech_hashes: frozenset[str] = frozenset()
        self._loaded = False
        self._error = ''
        if self.db_path is not None:
            self.reload()
        else:
            self._error = t('Speech class list not found. Prepare the class file first.')

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def error(self) -> str:
        return self._error

    @property
    def count(self) -> int:
        return len(self._speech_hashes)

    def reload(self) -> bool:
        """Load speech hashes from sinif.sqlite in read-only mode."""
        self._speech_hashes = frozenset()
        self._loaded = False
        self._error = ''
        if self.db_path is None or not self.db_path.is_file():
            self._error = t('Speech class list not found. Prepare the class file first.')
            return False

        conn = None
        try:
            uri = f'{self.db_path.resolve().as_uri()}?mode=ro'
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            table_info = self._detect_table(conn)
            if table_info is None:
                self._error = t('Speech class file format is not recognized. Rebuild the class list.')
                return False
            table, hash_col, class_col, is_hex_col = table_info
            # Query all rows once and filter in Python so Turkish/case variants match uniformly
            cur = conn.execute(f'SELECT "{hash_col}", "{class_col}" FROM "{table}"')
            speech: set[str] = set()
            for raw_hash, raw_cls in cur:
                if _normalize_class_name(raw_cls) != self.allowed_class:
                    continue
                norm = self._coerce_hash(raw_hash, is_hex_col)
                if norm is not None:
                    speech.add(norm)
            self._speech_hashes = frozenset(speech)
            self._loaded = True
            logger.info('[GTA6] Loaded %d "%s" hashes from %s', len(self._speech_hashes), self.allowed_class, self.db_path)
            return True
        except Exception as exc:
            logger.warning('[GTA6] Failed to read class filter %s: %s', self.db_path, exc)
            self._error = t('Could not read the speech class file. Check file permissions.')
            return False
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def _coerce_hash(raw_hash: object, prefer_hex: bool) -> str | None:
        if raw_hash is None:
            return None
        if isinstance(raw_hash, int) and not isinstance(raw_hash, bool):
            if 0 <= raw_hash <= 0xFFFFFFFF:
                return f'{raw_hash:08x}'
            return None
        text = str(raw_hash).strip()
        if not text:
            return None
        if not prefer_hex and text.isdigit() and len(text) != 8:
            val = int(text, 10)
            if 0 <= val <= 0xFFFFFFFF:
                return f'{val:08x}'
            return None
        return parse_hash_datagram(text)

    @staticmethod
    def _detect_table(conn: sqlite3.Connection) -> tuple[str, str, str, bool] | None:
        tables = [
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        ]
        ordered = sorted(tables, key=lambda n: (_PREF_TABLES.index(n) if n in _PREF_TABLES else len(_PREF_TABLES), n))
        for table in ordered:
            cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
            lower_map = {c.lower(): c for c in cols}
            hash_col = next((lower_map[c] for c in _HASH_COLS if c in lower_map), None)
            class_col = next((lower_map[c] for c in _CLASS_COLS if c in lower_map), None)
            if hash_col and class_col:
                return table, hash_col, class_col, ('hex' in hash_col.lower())
        return None

    def is_speech(self, hash_hex: str) -> bool:
        """Return True if the normalized hash belongs to the allowed 'konusma' class."""
        norm = parse_hash_datagram(hash_hex)
        if norm is None:
            return False
        if not self._loaded:
            return self.allow_when_missing
        return norm in self._speech_hashes


class AudioClipCache:
    """Resolves <hash>.mp3 from local cache or pulls it from HTTP/SSH server on miss."""

    def __init__(
        self,
        cache_dir: str | Path | None = None,
        http_base_url: str = '',
        ssh_host: str = DEFAULT_REMOTE_SSH_HOST,
        remote_ses_dir: str = DEFAULT_REMOTE_SES_DIR,
        remote_enabled: bool = True,
        timeout_sec: float = 1.5,
        miss_ttl_sec: float = 30.0,
        circuit_cooldown_sec: float = 15.0,
        fetcher: Callable[[str, Path], bool] | None = None,
    ):
        self.cache_dir = Path(cache_dir) if cache_dir else resolve_default_cache_dir()
        self.http_base_url = http_base_url.strip().rstrip('/')
        self.ssh_host = ssh_host.strip()
        self.remote_ses_dir = remote_ses_dir.strip().rstrip('/')
        self.remote_enabled = remote_enabled
        self.timeout_sec = max(0.2, float(timeout_sec))
        self.miss_ttl_sec = max(1.0, float(miss_ttl_sec))
        self.circuit_cooldown_sec = max(1.0, float(circuit_cooldown_sec))
        self._fetcher = fetcher
        self._lock = threading.Lock()
        self._missing_until: OrderedDict[str, float] = OrderedDict()
        self._transport_failures = 0
        self._circuit_open_until = 0.0
        self._plain_dir = self.cache_dir
        self._censor = False
        self._ana_only = False

    def _refresh_dir(self) -> None:
        name = self._plain_dir.name + ('-sansur' if self._censor else '') + ('-ana' if self._ana_only else '')
        self.cache_dir = self._plain_dir.parent / name
        with self._lock:
            self._missing_until.clear()

    def set_censor(self, on: bool) -> None:
        """Censored clips live in a sibling folder, so the two never mix."""
        self._censor = bool(on)
        self._refresh_dir()

    def set_ana_only(self, on: bool) -> None:
        """Main-story lines only: clips live in their own folder, so side lines cached earlier never play."""
        self._ana_only = bool(on)
        self._refresh_dir()

    def local_path(self, hash_hex: str) -> Path:
        return self.cache_dir / f'{hash_hex}.mp3'

    def get_local(self, hash_hex: str) -> Path | None:
        path = self.local_path(hash_hex)
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            pass
        return None

    def fetch(self, hash_hex: str, stop_event: threading.Event | None = None) -> tuple[Path | None, str]:
        """Return (path, source) where source is 'local', 'remote', or 'miss'."""
        norm = parse_hash_datagram(hash_hex)
        if norm is None:
            return None, 'miss'

        local = self.get_local(norm)
        if local is not None:
            return local, 'local'

        if not self.remote_enabled and self._fetcher is None:
            return None, 'miss'
        if stop_event is not None and stop_event.is_set():
            return None, 'miss'

        now = time.monotonic()
        with self._lock:
            until = self._missing_until.get(norm)
            if until is not None:
                if now < until:
                    return None, 'miss'
                del self._missing_until[norm]
            if self._fetcher is None and now < self._circuit_open_until:
                return None, 'miss'

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        dest = self.local_path(norm)
        tmp = self.cache_dir / f'.{norm}.{threading.get_ident()}.tmp'
        ok = False
        transport_error = False

        try:
            if self._fetcher is not None:
                result = self._fetcher(norm, tmp)
                ok = bool(result)
                if result == 'temporary':
                    # Not the final voice: played from a scratch name, never found as cached.
                    dest = self.cache_dir / f'.gecici-{norm}.mp3'
            elif self.http_base_url:
                ok, transport_error = self._fetch_http(norm, tmp)
            elif self.ssh_host and self.remote_ses_dir:
                ok, transport_error = self._fetch_scp(norm, tmp)

            if ok and tmp.is_file() and tmp.stat().st_size > 0:
                os.replace(tmp, dest)
                with self._lock:
                    self._transport_failures = 0
                    self._circuit_open_until = 0.0
                    self._missing_until.pop(norm, None)
                return dest, 'remote'
        except Exception as exc:
            logger.debug('[GTA6] Fetch error for %s: %s', norm, exc)
            transport_error = True
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

        with self._lock:
            if transport_error:
                self._transport_failures += 1
                if self._transport_failures >= 3:
                    self._circuit_open_until = time.monotonic() + self.circuit_cooldown_sec
            else:
                self._transport_failures = 0
                self._missing_until[norm] = time.monotonic() + self.miss_ttl_sec
                while len(self._missing_until) > 4096:
                    self._missing_until.popitem(last=False)
        return None, 'miss'

    def _fetch_http(self, hash_hex: str, tmp: Path) -> tuple[bool, bool]:
        url = f'{self.http_base_url}/{hash_hex}.mp3'
        req = urllib.request.Request(url, method='GET')
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                if resp.status != 200:
                    return False, resp.status >= 500
                data = resp.read()
                if not data:
                    return False, False
                tmp.write_bytes(data)
                return True, False
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                return False, False
            return False, True
        except Exception:
            return False, True

    def _fetch_scp(self, hash_hex: str, tmp: Path) -> tuple[bool, bool]:
        scp_bin = shutil.which('scp')
        if not scp_bin:
            return False, True
        remote = f'{self.ssh_host}:{self.remote_ses_dir}/{hash_hex}.mp3'
        cmd = [
            scp_bin,
            '-o', 'BatchMode=yes',
            '-o', f'ConnectTimeout={max(1, int(math.ceil(self.timeout_sec)))}',
            '-q',
            remote,
            str(tmp),
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                timeout=max(2.0, self.timeout_sec + 1.5),
                creationflags=_CREATE_NO_WINDOW if sys.platform == 'win32' else 0,
            )
            if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                return True, False
            stderr = (res.stderr or b'').decode('utf-8', errors='ignore').lower()
            if 'no such file' in stderr or 'not found' in stderr:
                return False, False
            return False, True
        except Exception:
            return False, True


class AudioSessionHandle(Protocol):
    pid: int
    name: str
    active: bool

    def get_volume(self) -> float: ...
    def set_volume(self, level: float) -> None: ...


class _PycawSessionHandle:
    def __init__(self, pid: int, name: str, active: bool, ctl):
        self.pid = pid
        self.name = name
        self.active = active
        self._ctl = ctl

    def get_volume(self) -> float:
        return float(self._ctl.GetMasterVolume())

    def set_volume(self, level: float) -> None:
        self._ctl.SetMasterVolume(max(0.0, min(1.0, float(level))), None)


def _foreground_pid() -> int | None:
    if sys.platform != 'win32':
        return None
    try:
        import ctypes
        import ctypes.wintypes
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = ctypes.wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) or None
    except Exception:
        return None


def _pycaw_sessions(own_pid: int) -> list[AudioSessionHandle]:
    if sys.platform != 'win32':
        return []
    from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume

    found: list[AudioSessionHandle] = []
    for session in AudioUtilities.GetAllSessions():
        proc = session.Process
        if proc is None or proc.pid == own_pid:
            continue
        try:
            ctl = session._ctl.QueryInterface(ISimpleAudioVolume)
            active = getattr(session, 'State', 1) == 1
            found.append(_PycawSessionHandle(proc.pid, proc.name(), active, ctl))
        except Exception:
            continue
    return found


def _scurve(progress: float) -> float:
    clamped = max(0.0, min(1.0, progress))
    return 0.5 * (1.0 - math.cos(math.pi * clamped))


class SmoothAudioDucker:
    """A4-compliant smooth S-curve ducker with targeted sessions and crash-safe restore."""

    def __init__(
        self,
        level: float = DUCK_LEVEL,
        attack_ms: int = DUCK_ATTACK_MS,
        hold_ms: int = DUCK_HOLD_MS,
        release_ms: int = DUCK_RELEASE_MS,
        tick_ms: int = DUCK_TICK_MS,
        state_file: Path | None = None,
        session_provider: Callable[[int], list[AudioSessionHandle]] | None = None,
        foreground_pid_provider: Callable[[], int | None] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self._level = max(0.05, min(1.0, float(level)))
        self._attack_sec = max(0.0, attack_ms / 1000.0)
        self._hold_sec = max(0.0, hold_ms / 1000.0)
        self._release_sec = max(0.0, release_ms / 1000.0)
        self._tick_sec = max(0.002, tick_ms / 1000.0)
        self._own_pid = os.getpid()
        self._state_file = state_file if state_file is not None else (CACHE_DIR / 'gta6_duck_state.json')
        self._session_provider = session_provider or _pycaw_sessions
        self._fg_pid_provider = foreground_pid_provider or _foreground_pid
        self._clock = clock or time.monotonic

        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._failed = False

        self._want_duck = False
        self._multiplier = 1.0
        self._ramp_from = 1.0
        self._ramp_to = 1.0
        self._ramp_start = 0.0
        self._ramp_duration = 0.0
        self._release_requested_at: float | None = None
        # list of [handle, original_vol, last_written_vol]
        self._tracked: list[list[object]] = []

    @property
    def is_available(self) -> bool:
        if self._failed:
            return False
        if self._session_provider is not _pycaw_sessions:
            return True
        if sys.platform != 'win32':
            return False
        try:
            import pycaw.pycaw  # noqa: F401
            return True
        except Exception:
            return False

    @property
    def current_multiplier(self) -> float:
        with self._lock:
            return self._multiplier

    def set_level(self, level: float) -> None:
        with self._lock:
            self._level = max(0.05, min(1.0, float(level)))
            if self._want_duck:
                self._start_ramp_locked(self._level, self._attack_sec)
        self._wake.set()

    def start(self) -> bool:
        if not self.is_available:
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._restore_crash_state()
        self._stop.clear()
        self._wake.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name='Gta6SmoothDucker')
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._restore_tracked()

    def request_duck(self) -> None:
        with self._lock:
            self._want_duck = True
            self._release_requested_at = None
            if self._multiplier > self._level or self._ramp_to != self._level:
                self._start_ramp_locked(self._level, self._attack_sec)
        self._wake.set()

    def request_release(self) -> None:
        with self._lock:
            if self._want_duck:
                self._want_duck = False
                self._release_requested_at = self._clock()
        self._wake.set()

    def _start_ramp_locked(self, target: float, duration: float, start_at: float | None = None) -> None:
        self._ramp_from = self._multiplier
        self._ramp_to = target
        self._ramp_start = self._clock() if start_at is None else start_at
        self._ramp_duration = duration

    def step_once(self) -> bool:
        """Advance one transition tick. Returns True while ramping/holding, False when idle."""
        now = self._clock()
        with self._lock:
            want = self._want_duck
            rel_at = self._release_requested_at
            if not want and rel_at is not None and self._multiplier < 1.0:
                if (now - rel_at) >= self._hold_sec and self._ramp_to != 1.0:
                    self._start_ramp_locked(1.0, self._release_sec, start_at=rel_at + self._hold_sec)

            if self._ramp_to != self._multiplier:
                if self._ramp_duration <= 0.0:
                    new_mult = self._ramp_to
                else:
                    elapsed = max(0.0, now - self._ramp_start)
                    progress = min(1.0, elapsed / self._ramp_duration)
                    eased = _scurve(progress)
                    new_mult = self._ramp_from + (self._ramp_to - self._ramp_from) * eased
                self._multiplier = new_mult
                target_mult = new_mult
                need_more = abs(self._ramp_to - self._multiplier) > 1e-4
                if not need_more:
                    self._multiplier = self._ramp_to
                    target_mult = self._ramp_to
            else:
                target_mult = self._multiplier
                need_more = not want and rel_at is not None and self._multiplier < 1.0

        if target_mult < 0.999:
            self._ensure_tracked()
            self._apply_multiplier(target_mult)
        elif self._tracked:
            self._restore_tracked()

        return need_more

    def _loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    active = self.step_once()
                except Exception as exc:
                    logger.warning('[GTA6] Ducker error, disabling: %s', exc)
                    self._failed = True
                    break
                if active:
                    self._stop.wait(self._tick_sec)
                else:
                    self._wake.wait()
                    self._wake.clear()
        finally:
            self._restore_tracked()

    def _select_targets(self) -> list[AudioSessionHandle]:
        sessions = self._session_provider(self._own_pid)
        if not sessions:
            return []
        fg_pid = self._fg_pid_provider()
        fg_matches = [s for s in sessions if fg_pid and s.pid == fg_pid]
        if fg_matches:
            return fg_matches
        active = [s for s in sessions if s.active]
        return active if active else sessions

    def _ensure_tracked(self) -> None:
        if self._tracked:
            return
        targets = self._select_targets()
        tracked: list[list[object]] = []
        crash_records = []
        for handle in targets:
            try:
                orig = float(handle.get_volume())
            except Exception:
                continue
            tracked.append([handle, orig, orig])
            crash_records.append({'pid': handle.pid, 'name': handle.name, 'volume': orig})
        self._tracked = tracked
        if crash_records:
            self._write_crash_state(crash_records)

    def _apply_multiplier(self, multiplier: float) -> None:
        for entry in self._tracked:
            handle, orig, last_written = entry
            try:
                current = float(handle.get_volume())
                # Respect manual user changes in Windows Volume Mixer
                if abs(current - float(last_written)) > 0.04:
                    continue
                target = max(0.0, min(1.0, float(orig) * multiplier))
                handle.set_volume(target)
                entry[2] = target
            except Exception:
                continue

    def _restore_tracked(self) -> None:
        if not self._tracked:
            self._clear_crash_state()
            return
        for handle, orig, last_written in self._tracked:
            try:
                current = float(handle.get_volume())
                if abs(current - float(last_written)) <= 0.04:
                    handle.set_volume(float(orig))
            except Exception:
                continue
        self._tracked = []
        with self._lock:
            self._multiplier = 1.0
            self._ramp_from = 1.0
            self._ramp_to = 1.0
            self._release_requested_at = None
        self._clear_crash_state()

    def _write_crash_state(self, records: list[dict]) -> None:
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(json.dumps(records), encoding='utf-8')
        except OSError:
            pass

    def _clear_crash_state(self) -> None:
        try:
            if self._state_file.exists():
                self._state_file.unlink()
        except OSError:
            pass

    def _restore_crash_state(self) -> None:
        if not self._state_file.is_file():
            return
        try:
            records = json.loads(self._state_file.read_text(encoding='utf-8'))
            if isinstance(records, list) and records:
                by_pid = {int(r['pid']): float(r['volume']) for r in records if 'pid' in r and 'volume' in r}
                for handle in self._session_provider(self._own_pid):
                    if handle.pid in by_pid:
                        try:
                            handle.set_volume(by_pid[handle.pid])
                        except Exception:
                            pass
        except Exception:
            pass
        finally:
            self._clear_crash_state()


class ClipPlayer(Protocol):
    def play(self, path: Path, volume: float, stop_event: threading.Event) -> bool: ...
    def close(self) -> None: ...


class PygameMp3Player:
    """Plays MP3 files sequentially via pygame.mixer.music on the worker thread."""

    def __init__(self):
        self._initialized = False

    def _ensure_mixer(self) -> bool:
        if self._initialized:
            return True
        os.environ.setdefault('PYGAME_HIDE_SUPPORT_PROMPT', '1')
        import pygame
        if not pygame.mixer.get_init():
            try:
                pygame.mixer.init(frequency=48000, size=-16, channels=2, buffer=1024)
            except Exception:
                pygame.mixer.init(frequency=24000, size=-16, channels=2, buffer=1024)
        self._initialized = True
        return True

    def play(self, path: Path, volume: float, stop_event: threading.Event) -> bool:
        if stop_event.is_set():
            return False
        import pygame
        self._ensure_mixer()
        pygame.mixer.music.load(str(path))
        pygame.mixer.music.set_volume(max(0.0, min(1.0, float(volume))))
        pygame.mixer.music.play()
        try:
            while pygame.mixer.music.get_busy():
                if stop_event.wait(0.02):
                    pygame.mixer.music.stop()
                    return False
            return True
        finally:
            try:
                pygame.mixer.music.unload()
            except Exception:
                pass

    def close(self) -> None:
        if not self._initialized:
            return
        try:
            import pygame
            if pygame.mixer.get_init():
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
        except Exception:
            pass


@dataclass(frozen=True)
class Gta6Status:
    state: str = 'off'  # 'off' | 'listening' | 'playing' | 'error'
    error: str = ''
    active_hash: str = ''
    queued_count: int = 0
    played_count: int = 0
    skipped_class_count: int = 0
    skipped_missing_count: int = 0
    skipped_duplicate_count: int = 0
    skipped_stale_count: int = 0
    cache_hits: int = 0
    remote_hits: int = 0
    bound_port: int = 0


class Gta6VoiceService:
    """Self-contained GTA6 UDP voice mode: listen -> filter -> fetch/cache -> queue -> duck & play."""

    def __init__(
        self,
        udp_host: str = DEFAULT_UDP_HOST,
        udp_port: int = DEFAULT_UDP_PORT,
        cache: AudioClipCache | None = None,
        class_filter: SpeechClassFilter | None = None,
        ducker: SmoothAudioDucker | None = None,
        player: ClipPlayer | None = None,
        volume: float = 1.0,
        duck_enabled: bool = True,
        duck_level: float = DUCK_LEVEL,
        repeat_window_sec: float = DEFAULT_REPEAT_WINDOW_SEC,
        inter_line_gap_ms: int = DEFAULT_INTER_LINE_GAP_MS,
        pre_duck_ms: int = DUCK_PRE_MS,
        max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE,
        max_age_sec: float = DEFAULT_MAX_AGE_SEC,
        on_state_change: Callable[[Gta6Status], None] | None = None,
        line_source=None,
    ):
        self._line_source = line_source
        self._host = udp_host
        self._port = int(udp_port)
        self._cache = cache or AudioClipCache()
        if class_filter is not None:
            self._filter = class_filter
        else:
            default_db = resolve_default_sinif_db()
            self._filter = SpeechClassFilter(default_db) if default_db else SpeechClassFilter(None)
        self._duck_enabled = duck_enabled
        self._ducker = ducker if ducker is not None else (SmoothAudioDucker(level=duck_level) if duck_enabled else None)
        self._player = player or PygameMp3Player()
        self._volume = max(0.0, min(1.0, float(volume)))
        self._repeat_window_sec = max(0.0, float(repeat_window_sec))
        self._inter_line_gap_sec = max(0.0, inter_line_gap_ms / 1000.0)
        self._pre_duck_sec = max(0.0, pre_duck_ms / 1000.0)
        self._max_queue_size = max(1, int(max_queue_size))
        self._max_age_sec = max(0.1, float(max_age_sec))
        self._on_state_change = on_state_change

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._udp_thread: threading.Thread | None = None
        self._play_thread: threading.Thread | None = None
        self._queue: deque[tuple[float, str]] = deque()
        self._queued_hashes: set[str] = set()
        self._recent_seen: dict[str, float] = {}
        self._status = Gta6Status()
        self._mode = MODE_ON
        self._ana_only = False
        self._side_volume = 1.0

    @property
    def mode(self) -> int:
        return self._mode

    def set_side_volume(self, volume: int) -> None:
        """0: only the main story lines are dubbed; above 0 the side lines play at that percentage."""
        self._side_volume = max(0, min(100, volume)) / 100.0
        ana_only = volume <= 0
        if ana_only == self._ana_only:
            return
        self._ana_only = ana_only
        logger.info('[GTA6] Main lines only: %s', ana_only)
        self._cache.set_ana_only(ana_only)
        if self._line_source is not None and hasattr(self._line_source, 'set_ana_only'):
            self._line_source.set_ana_only(ana_only)

    def set_mode(self, mode: int) -> None:
        """MODE_OFF: stay silent; MODE_ON: dub; MODE_CENSORED: dub with swears as 'Lanet olsun'."""
        if mode not in (MODE_OFF, MODE_ON, MODE_CENSORED):
            return
        if mode != self._mode:
            logger.info('[GTA6] Mode %d', mode)
        self._mode = mode
        censor = mode == MODE_CENSORED
        self._cache.set_censor(censor)
        if self._line_source is not None and hasattr(self._line_source, 'set_censor'):
            self._line_source.set_censor(censor)
        with self._lock:
            if mode == MODE_OFF:
                self._queue.clear()
                self._queued_hashes.clear()
            self._emit_status_locked()

    @property
    def is_running(self) -> bool:
        return self._udp_thread is not None and self._udp_thread.is_alive() and not self._stop.is_set()

    def status(self) -> Gta6Status:
        with self._lock:
            return self._status

    def set_volume(self, volume: float) -> None:
        with self._lock:
            self._volume = max(0.0, min(1.0, float(volume)))

    def set_duck_enabled(self, enabled: bool) -> None:
        self._duck_enabled = bool(enabled)
        if not enabled and self._ducker is not None:
            self._ducker.request_release()

    def set_duck_level(self, level: float) -> None:
        if self._ducker is not None:
            self._ducker.set_level(level)

    def _emit_status_locked(self, **changes) -> None:
        self._status = replace(self._status, queued_count=len(self._queue), **changes)
        cb = self._on_state_change
        snapshot = self._status
        if cb is not None:
            try:
                cb(snapshot)
            except Exception:
                logger.debug('[GTA6] Status callback failed', exc_info=True)

    def start(self) -> bool:
        if self.is_running:
            return True

        if not self._filter.is_loaded and not self._filter.allow_when_missing:
            if not self._filter.reload():
                with self._lock:
                    self._emit_status_locked(state='error', error=self._filter.error)
                return False

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((self._host, self._port))
        except OSError:
            sock.close()
            with self._lock:
                self._emit_status_locked(
                    state='error',
                    error=t('Voice listener could not start. Close any other listener and try again.'),
                )
            return False

        if self._line_source is not None and not self._line_source.start():
            sock.close()
            with self._lock:
                self._emit_status_locked(state='error', error=self._line_source.error)
            return False

        bound_port = sock.getsockname()[1]
        self._stop.clear()
        with self._lock:
            self._sock = sock
            self._queue.clear()
            self._queued_hashes.clear()
            self._recent_seen.clear()
            self._emit_status_locked(state='listening', error='', active_hash='', bound_port=bound_port)

        if self._duck_enabled and self._ducker is not None and self._ducker.is_available:
            self._ducker.start()

        self._udp_thread = threading.Thread(target=self._udp_loop, daemon=True, name='Gta6UdpListener')
        self._play_thread = threading.Thread(target=self._playback_loop, daemon=True, name='Gta6VoicePlayer')
        self._udp_thread.start()
        self._play_thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            sock = self._sock
            self._sock = None
            self._queue.clear()
            self._queued_hashes.clear()
            self._cond.notify_all()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        for th in (self._udp_thread, self._play_thread):
            if th is not None and th.is_alive():
                th.join(timeout=2.0)
        self._udp_thread = None
        self._play_thread = None
        if self._ducker is not None:
            self._ducker.stop()
        self._player.close()
        if self._line_source is not None:
            self._line_source.stop()
        with self._lock:
            self._emit_status_locked(state='off', error='', active_hash='', bound_port=0)

    def ingest_hash(self, raw_payload: bytes | str) -> bool:
        """Validate, deduplicate, class-filter, and enqueue one incoming hash payload."""
        mode = parse_mode_datagram(raw_payload)
        if mode is not None:
            self.set_mode(mode)
            return False
        side = parse_side_datagram(raw_payload)
        if side is not None:
            self.set_side_volume(side)
            return False
        if self._mode == MODE_OFF:
            return False
        hash_hex = parse_hash_datagram(raw_payload)
        if hash_hex is None:
            return False

        now = time.monotonic()
        with self._lock:
            # Prune expired deduplication timestamps occasionally
            if len(self._recent_seen) > 1024:
                cutoff = now - self._repeat_window_sec
                self._recent_seen = {k: ts for k, ts in self._recent_seen.items() if ts > cutoff}

            last_ts = self._recent_seen.get(hash_hex)
            is_active = hash_hex == self._status.active_hash or hash_hex in self._queued_hashes
            if is_active or (last_ts is not None and (now - last_ts) < self._repeat_window_sec):
                self._emit_status_locked(skipped_duplicate_count=self._status.skipped_duplicate_count + 1)
                return False
            self._recent_seen[hash_hex] = now

        if not self._filter.is_speech(hash_hex):
            with self._lock:
                self._emit_status_locked(skipped_class_count=self._status.skipped_class_count + 1)
            return False

        if self._line_source is not None:
            self._line_source.prefetch(hash_hex)  # the original line is audible now

        with self._lock:
            if len(self._queue) >= self._max_queue_size:
                _, dropped = self._queue.popleft()
                self._queued_hashes.discard(dropped)
            self._queue.append((now, hash_hex))
            self._queued_hashes.add(hash_hex)
            self._emit_status_locked()
            self._cond.notify()
        return True

    def _udp_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                data, _addr = sock.recvfrom(256)
            except OSError:
                if self._stop.is_set():
                    break
                continue
            self.ingest_hash(data)

    def _playback_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                while not self._queue and not self._stop.is_set():
                    if self._status.state != 'listening' or self._status.active_hash:
                        self._emit_status_locked(state='listening', active_hash='')
                    self._cond.wait(timeout=0.5)
                if self._stop.is_set():
                    break
                enqueued_at, hash_hex = self._queue.popleft()
                self._queued_hashes.discard(hash_hex)
                volume = self._volume

            if (time.monotonic() - enqueued_at) > self._max_age_sec:
                with self._lock:
                    self._emit_status_locked(skipped_stale_count=self._status.skipped_stale_count + 1)
                continue

            clip_path, source = self._cache.fetch(hash_hex, stop_event=self._stop)
            if clip_path is None:
                with self._lock:
                    self._emit_status_locked(skipped_missing_count=self._status.skipped_missing_count + 1)
                continue
            side = self._line_source is not None and getattr(self._line_source, 'is_side', lambda _h: False)(hash_hex)
            if side:
                volume *= self._side_volume
            # A quiet side line does not turn the game down: its original voice stays audible.
            duck = self._duck_enabled and not (side and self._side_volume < 0.5)
            logger.info('[GTA6] Play %s %s after %.0f ms (%s, volume %.0f%%)', hash_hex, source,
                        (time.monotonic() - enqueued_at) * 1000, 'side' if side else 'main', volume * 100)

            with self._lock:
                self._emit_status_locked(
                    state='playing',
                    active_hash=hash_hex,
                    cache_hits=self._status.cache_hits + (1 if source == 'local' else 0),
                    remote_hits=self._status.remote_hits + (1 if source == 'remote' else 0),
                )

            if duck and self._ducker is not None:
                self._ducker.request_duck()
                if self._pre_duck_sec > 0 and self._stop.wait(self._pre_duck_sec):
                    break
            elif self._ducker is not None:
                self._ducker.request_release()  # still down from the main line before

            played = False
            try:
                played = self._player.play(clip_path, volume, self._stop)
            except Exception as exc:
                logger.warning('[GTA6] Playback error for %s: %s', hash_hex, exc)

            with self._lock:
                if played:
                    self._emit_status_locked(played_count=self._status.played_count + 1, active_hash='')
                else:
                    self._emit_status_locked(active_hash='')
                has_more = bool(self._queue)

            if has_more:
                if self._inter_line_gap_sec > 0 and self._stop.wait(self._inter_line_gap_sec):
                    break
            elif self._duck_enabled and self._ducker is not None:
                self._ducker.request_release()
