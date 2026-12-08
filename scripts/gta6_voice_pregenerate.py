#!/usr/bin/env python3
"""Pre-generate every spoken GTA6 line in both server voices (resumable).

Writes ses-cinsiyet/<hash>_<male|female>.mp3, which gta6_voice_server.py serves as is.
Identical texts are synthesized once and hard-linked. Progress: toplu-durum.json.
Order: lines seen in game, subtitle-timed lines, lines naming Jason/Lucia, the rest.
"""
import argparse
import asyncio
import importlib.util
import json
import os
import re
import sqlite3
import time
from pathlib import Path

_spec = importlib.util.spec_from_file_location('voice_server', Path(__file__).with_name('gta6_voice_server.py'))
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)


def load_jobs(root, seen_log):
    """[(priority, text, [hash_hex, ...])] for spoken lines, most useful first."""
    db = sqlite3.connect(f'file:{root / "replikler.sqlite"}?mode=ro', uri=True)
    db.execute('ATTACH ? AS s', (str(root / 'sinif.sqlite'),))
    seen = set()
    if seen_log and seen_log.is_file():
        seen = set(re.findall(r'^\d\d:\d\d:\d\d ([0-9a-f]{8}) ', seen_log.read_text('utf-8', 'replace'), re.M))
    texts = {}
    query = ("SELECT r.hash, r.seslendirme_metni, r.turkce_metin FROM replik r JOIN s.sinif c ON c.hash=r.hash "
             "WHERE c.sinif='konusma'")
    for key, raw, original in db.execute(query):
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>|~[^~]*~', ' ', raw or '')).strip()
        if not re.search(r'\w', text):
            continue
        hash_hex = f'{key:08x}'
        if hash_hex in seen:
            priority = 0
        elif '~sl:' in (original or ''):
            priority = 1
        elif re.search(r'\b(Jason|Lucia|Jay)\b', text):
            priority = 2
        else:
            priority = 3
        entry = texts.setdefault(text, [priority, []])
        entry[0] = min(entry[0], priority)
        entry[1].append(hash_hex)
    return sorted((p, text, hashes) for text, (p, hashes) in texts.items())


def link_all(clips, source, hashes, gender):
    for hash_hex in hashes:
        dest = clips / f'{hash_hex}_{gender}.mp3'
        if dest != source and not dest.exists():
            try:
                os.link(source, dest)
            except FileExistsError:
                pass


async def run(root, jobs, concurrency, synthesize):
    clips = root / 'ses-cinsiyet'
    clips.mkdir(exist_ok=True)
    queue = asyncio.Queue()
    stats = {'toplam': 0, 'tamam': 0, 'hata': 0, 'bayt': 0}
    for _priority, text, hashes in jobs:
        for gender in server.VOICES:
            stats['toplam'] += 1
            ready = next((p for p in (clips / f'{h}_{gender}.mp3' for h in hashes)
                          if p.is_file() and p.stat().st_size > 0), None)
            if ready:
                link_all(clips, ready, hashes, gender)
                stats['tamam'] += 1
            else:
                queue.put_nowait((text, hashes, gender, 0))
    started, base = time.time(), stats['tamam']
    failures = 0

    def report():
        rate = (stats['tamam'] - base) / max(1.0, time.time() - started)
        left = stats['toplam'] - stats['tamam']
        data = dict(stats, yuzde=round(100 * stats['tamam'] / max(1, stats['toplam']), 2),
                    saniyede=round(rate, 2), kalan_saat=round(left / rate / 3600, 1) if rate else None,
                    zaman=time.strftime('%Y-%m-%d %H:%M:%S'))
        (root / 'toplu-durum.json').write_text(json.dumps(data), encoding='utf-8')
        print(json.dumps(data), flush=True)

    async def worker():
        nonlocal failures
        while True:
            text, hashes, gender, tries = await queue.get()
            try:
                dest = clips / f'{hashes[0]}_{gender}.mp3'
                tmp = clips / f'.{dest.name}.toplu'
                try:
                    await asyncio.wait_for(synthesize(text, server.VOICES[gender], tmp), timeout=90)
                    size = tmp.stat().st_size
                    if size < 256:
                        raise OSError('empty clip')
                    os.replace(tmp, dest)
                    link_all(clips, dest, hashes, gender)
                    stats['tamam'] += 1
                    stats['bayt'] += size
                    failures = 0
                except Exception as exc:
                    tmp.unlink(missing_ok=True)
                    failures += 1
                    if tries < 4:
                        queue.put_nowait((text, hashes, gender, tries + 1))
                    else:
                        stats['hata'] += 1
                        print(f'vazgecildi {hashes[0]} {gender}: {exc!r}', flush=True)
                    # throttled or offline: every worker backs off, longer while it lasts
                    await asyncio.sleep(min(600, 2 ** min(failures, 10)))
            finally:
                queue.task_done()

    async def reporter():
        while True:
            report()
            await asyncio.sleep(60)

    tasks = [asyncio.create_task(worker()) for _ in range(concurrency)] + [asyncio.create_task(reporter())]
    await queue.join()
    for task in tasks:
        task.cancel()
    report()


async def edge_synthesize(text, voice, dest):
    import edge_tts
    await edge_tts.Communicate(text, voice).save(str(dest))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--seen-log', default='')
    parser.add_argument('--concurrency', type=int, default=8)
    args = parser.parse_args()
    root = Path(args.root)
    jobs = load_jobs(root, Path(args.seen_log) if args.seen_log else None)
    counts = [sum(1 for j in jobs if j[0] == p) for p in range(4)]
    print(f'tekil metin {len(jobs)}; oncelik 0/1/2/3 = {counts}', flush=True)
    asyncio.run(run(root, jobs, args.concurrency, edge_synthesize))


if __name__ == '__main__':
    main()
