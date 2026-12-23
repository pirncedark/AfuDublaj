"""PC side of the GTA6 voice server: send the original line's audio, receive the Turkish clip.

Kept deliberately light: the game audio ring buffer (16 kHz mono, our own voice excluded)
and one small HTTP request per new line. All analysis and speech synthesis run on the server.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import numpy as np

from afudublaj.i18n import t

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
CAPTURE_SEC = 1.0
RING_SEC = 4.0
MAX_PENDING = 32
# fetch() result: play the clip but do not keep it (not the final XTTS voice yet).
TEMPORARY = 'temporary'


class ServerLineSource:
    """prefetch(hash) when a line is heard, fetch(hash, tmp) when it is time to play it."""

    def __init__(
        self,
        base_url: str,
        capture=None,
        local_dir: str | Path | None = None,
        capture_sec: float = CAPTURE_SEC,
        timeout_sec: float = 15.0,
        max_wait_sec: float = 3.5,
        clock: Callable[[], float] = time.monotonic,
    ):
        if capture is None:
            from afudublaj.tts.game_audio import GameAudioCapture
            capture = GameAudioCapture(buffer_seconds=RING_SEC)
        self._base = base_url.rstrip('/')
        self._capture = capture
        self._local_dir = Path(local_dir) if local_dir else None
        self._capture_sec = capture_sec
        self._timeout = timeout_sec
        self._max_wait = max_wait_sec
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: OrderedDict[str, Future] = OrderedDict()
        self._pool: ThreadPoolExecutor | None = None
        self._plain_dir = self._local_dir
        self._censor = False
        self._ana_only = False
        self._side: set[str] = set()
        self.error = ''

    def _refresh_dir(self) -> None:
        if self._plain_dir is not None:
            name = self._plain_dir.name + ('-sansur' if self._censor else '') + ('-ana' if self._ana_only else '')
            self._local_dir = self._plain_dir.parent / name
        with self._lock:
            self._pending.clear()

    def set_censor(self, on: bool) -> None:
        """Ask the server for clips with swears read as 'Lanet olsun'; kept in their own folder."""
        self._censor = bool(on)
        self._refresh_dir()

    def set_ana_only(self, on: bool) -> None:
        """Skip the server's side ('cevre') lines; main lines keep a folder of their own."""
        self._ana_only = bool(on)
        self._refresh_dir()

    def is_side(self, hash_hex: str) -> bool:
        """True for a side character's line; known once it was fetched, kept in a marker file."""
        return hash_hex in self._side or (
            self._plain_dir is not None and (self._plain_dir / f'{hash_hex}.cevre').is_file())

    def _note_side(self, hash_hex: str) -> None:
        self._side.add(hash_hex)
        if self._plain_dir is not None:
            try:
                self._plain_dir.mkdir(parents=True, exist_ok=True)
                (self._plain_dir / f'{hash_hex}.cevre').touch()
            except OSError as exc:
                logger.debug('[GTA6] Side marker failed for %s: %s', hash_hex, exc)

    def start(self) -> bool:
        if not self._capture.start():
            logger.warning('[GTA6] Game audio capture failed: %s', self._capture.error)
            self.error = t('Could not listen to the game sound. Restart Windows audio and try again.')
            return False
        self.error = ''
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix='Gta6ServerVoice')
        return True

    def stop(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            self._pending.clear()
        self._capture.stop()

    def prefetch(self, hash_hex: str) -> None:
        if self._local_dir is not None and (self._local_dir / f'{hash_hex}.mp3').is_file():
            return
        with self._lock:
            if self._pool is None or hash_hex in self._pending:
                return
            self._pending[hash_hex] = self._pool.submit(self._work, hash_hex, self._clock())
            while len(self._pending) > MAX_PENDING:
                self._pending.popitem(last=False)[1].cancel()

    def fetch(self, hash_hex: str, tmp: Path) -> bool | str:
        """True: keep the clip (the final XTTS voice); TEMPORARY: play it but ask the server
        again next time, so the XTTS voice replaces it as soon as it is made."""
        with self._lock:
            future = self._pending.pop(hash_hex, None)
        if future is None:
            return False
        try:
            # A voice that arrives much later would talk over another scene: skip it. The server
            # still finishes the clip, so the same line is instant next time.
            result = future.result(timeout=self._max_wait)
        except Exception as exc:
            logger.debug('[GTA6] Server voice failed for %s: %s', hash_hex, exc)
            return False
        if not result or not result[0]:
            return False
        clip, final = result
        tmp.write_bytes(clip)
        return True if final else TEMPORARY

    def _request(self, hash_hex: str, pcm: bytes | None) -> tuple[int, bytes, bool, bool]:
        """(status, body, final XTTS voice, side line)."""
        query = '?sansur=1' if self._censor else ''
        request = urllib.request.Request(f'{self._base}/ses/{hash_hex}{query}', data=pcm,
                                         method='GET' if pcm is None else 'POST')
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return (response.status, response.read(), response.headers.get('X-Ses') == 'xtts',
                        response.headers.get('X-Tur') == 'cevre')
        except urllib.error.HTTPError as exc:
            return exc.code, b'', False, False

    def _work(self, hash_hex: str, heard_at: float) -> tuple[bytes, bool] | None:
        status, body, final, side = self._request(hash_hex, None)
        if status == 404:  # the server has not heard this line yet
            wait = heard_at + self._capture_sec - self._clock()
            if wait > 0:
                time.sleep(wait)
            age = self._clock() - heard_at
            if age > RING_SEC:
                return None
            audio = self._capture.recent(age)[: int(self._capture_sec * SAMPLE_RATE)]
            pcm = (np.clip(audio, -1.0, 32767 / 32768) * 32768).astype(np.int16).tobytes()
            status, body, final, side = self._request(hash_hex, pcm)
        if side:
            self._note_side(hash_hex)
        if side and self._ana_only:  # a side line: stays silent while only the main lines are on
            return None
        return (body, final) if status == 200 else None
