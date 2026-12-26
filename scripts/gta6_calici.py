#!/usr/bin/env python3
"""GTA6 Turkish voice player without the window, for the game launcher's script.

Same pieces as the app's "GTA6 Turkish Voice" switch (settings from the app's own file):
listens on UDP 127.0.0.1:47710 for line hashes and `mod:0|1|2` (F8 in the game:
off / on / censored), fetches clips from the voice server, plays them.
Runs until it is stopped. One copy at a time: a second one exits (the UDP port is taken).
"""
import logging
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# comtypes initialises COM on the thread that first imports it: here, not on the capture
# thread, which asks for a multithreaded apartment (the app imports it early the same way).
import comtypes  # noqa: E402,F401

from afudublaj.core.config import get_settings  # noqa: E402
from afudublaj.game.gta6_udp import (  # noqa: E402
    AudioClipCache,
    Gta6VoiceService,
    SpeechClassFilter,
    parse_mode_datagram,
    resolve_default_cache_dir,
    resolve_default_sinif_db,
)
from gta6_f8 import F8Toggle  # noqa: E402

# Side characters' lines: percent of the dub volume (0 = side lines are not dubbed at all).
SIDE_VOLUME = 8


def main() -> int:
    log_dir = resolve_default_cache_dir().parent
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=log_dir / 'calici.log', level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    cfg = get_settings().gta6
    line_source = None
    if cfg.voice_server_url and cfg.remote_fetch:
        from afudublaj.game.gta6_server_voice import ServerLineSource
        base_dir = Path(cfg.cache_dir) if cfg.cache_dir else resolve_default_cache_dir()
        clip_dir = base_dir.parent / 'ses-cinsiyet'
        line_source = ServerLineSource(cfg.voice_server_url, local_dir=clip_dir)
        cache = AudioClipCache(cache_dir=clip_dir, fetcher=line_source.fetch)
    else:
        cache = AudioClipCache(cache_dir=cfg.cache_dir or None, http_base_url=cfg.http_base_url,
                               ssh_host=cfg.ssh_host, remote_ses_dir=cfg.remote_ses_dir,
                               remote_enabled=cfg.remote_fetch)
    service = Gta6VoiceService(
        line_source=line_source, udp_host=cfg.udp_host, udp_port=cfg.udp_port, cache=cache,
        class_filter=SpeechClassFilter(cfg.sinif_db_path or resolve_default_sinif_db()),
        volume=cfg.volume / 100.0, duck_enabled=cfg.duck_enabled, duck_level=cfg.duck_level / 100.0,
    )
    f8 = F8Toggle(service, log_dir / 'dublaj-mod.txt')
    f8.load()
    service.set_side_volume(SIDE_VOLUME)
    ingest = service.ingest_hash

    def ingest_and_note(payload):
        if parse_mode_datagram(payload) is not None:
            f8.game_sends_mode = True
        return ingest(payload)

    service.ingest_hash = ingest_and_note
    if not service.start():
        logging.error('not started: %s', service.status().error)
        return 1
    logging.info('listening on %s:%s', cfg.udp_host, service.status().bound_port)
    done = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, 'SIGBREAK', signal.SIGTERM)):
        signal.signal(sig, lambda *_: done.set())
    threading.Thread(target=f8.run, args=(done,), daemon=True, name='gta6-f8').start()
    done.wait()
    service.stop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
