import asyncio
import importlib.util
import json
import sqlite3
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    'pregen', Path(__file__).resolve().parents[1] / 'scripts' / 'gta6_voice_pregenerate.py')
pregen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pregen)


def test_priority_dedupe_and_resume(tmp_path):
    db = sqlite3.connect(tmp_path / 'replikler.sqlite')
    db.execute('CREATE TABLE replik(hash INTEGER PRIMARY KEY, seslendirme_metni TEXT, turkce_metin TEXT)')
    db.executemany('INSERT INTO replik VALUES(?,?,?)', [
        (1, 'Selam.', 'Selam.'), (2, 'Selam.', 'Selam.'), (3, 'Jason, bak!', 'Jason, bak!'),
        (4, 'Hadi.', '~sl:0:1~Hadi.'), (5, 'Otur', 'Otur')])
    db.commit()
    db.close()
    db = sqlite3.connect(tmp_path / 'sinif.sqlite')
    db.execute('CREATE TABLE sinif(hash INTEGER PRIMARY KEY, sinif TEXT)')
    db.executemany('INSERT INTO sinif VALUES(?,?)', [(1, 'konusma'), (2, 'konusma'), (3, 'konusma'),
                                                     (4, 'konusma'), (5, 'arayuz_ipucu')])
    db.commit()
    db.close()
    jobs = pregen.load_jobs(tmp_path, None)
    assert [j[1] for j in jobs] == ['Hadi.', 'Jason, bak!', 'Selam.']
    calls = []

    async def synthesize(text, voice, dest):
        calls.append(text)
        Path(dest).write_bytes(b'x' * 300)

    asyncio.run(pregen.run(tmp_path, jobs, 2, synthesize))
    assert len(calls) == 6  # three texts, two voices
    clips = tmp_path / 'ses-cinsiyet'
    assert (clips / '00000001_male.mp3').stat().st_ino == (clips / '00000002_male.mp3').stat().st_ino
    assert json.loads((tmp_path / 'toplu-durum.json').read_text())['yuzde'] == 100
    asyncio.run(pregen.run(tmp_path, jobs, 2, synthesize))
    assert len(calls) == 6  # nothing is synthesized twice
