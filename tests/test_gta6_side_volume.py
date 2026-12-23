import time

import pytest

from afudublaj.game.gta6_server_voice import ServerLineSource
from afudublaj.game.gta6_udp import AudioClipCache, Gta6VoiceService


class Capture:
    error = ''

    def start(self):
        return True

    def stop(self):
        pass


class Player:
    def __init__(self):
        self.volumes = []

    def play(self, path, volume, stop_event):
        self.volumes.append((path.stem.replace('.gecici-', ''), round(volume, 3)))
        return True

    def close(self):
        pass


class Ducker:
    is_available = True

    def __init__(self):
        self.ducks = 0

    def start(self):
        return True

    def stop(self):
        pass

    def request_duck(self):
        self.ducks += 1

    def request_release(self):
        pass


class Filter:
    is_loaded, error, count = True, '', 2

    def reload(self):
        return True

    def is_speech(self, _hash):
        return True


@pytest.mark.parametrize('final', [True, False])
def test_side_line_is_quiet_and_does_not_duck_also_from_cache(tmp_path, final):
    def source():
        s = ServerLineSource('http://x', capture=Capture(), local_dir=tmp_path)
        s._request = lambda h, pcm: (200, b'ID3', final, h == '0000aaaa')
        return s

    for _ in range(2):  # second run: a new player, the clip may come from the disk
        src, player, ducker = source(), Player(), Ducker()
        svc = Gta6VoiceService(udp_port=0, line_source=src, cache=AudioClipCache(cache_dir=tmp_path, fetcher=src.fetch),
                               class_filter=Filter(), player=player, ducker=ducker, pre_duck_ms=0)
        svc.set_side_volume(8)
        assert svc.start()
        svc.ingest_hash('0000aaaa')
        svc.ingest_hash('0000bbbb')
        end = time.monotonic() + 5
        while len(player.volumes) < 2 and time.monotonic() < end:
            time.sleep(0.02)
        svc.stop()
        assert player.volumes == [('0000aaaa', 0.08), ('0000bbbb', 1.0)]
        assert ducker.ducks == 1
