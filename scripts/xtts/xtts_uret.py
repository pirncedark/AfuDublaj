#!/usr/bin/env python3
"""GTA6 Türkçe replikleri XTTS-v2 ile üretir: erkek = Damien Black, kadın = Claribel Dervla.

Çıktı: ~/gta6-turkce-ses/ses-xtts/<hash>_<male|female>.mp3 (aynı metinler tek kez üretilip hard-link).
Küfürlü replikler ayrıca sansürlü metinle: ses-xtts-sansur/<hash>_<cinsiyet>.mp3 ("Lanet olsun").
Sıra: hikâye (altyazılı, ~sl) > oyunda duyulan (cinsiyet.sqlite) > geri kalan.
Kaldığı yerden devam eder. Kullanım: xtts-venv/bin/python xtts_uret.py --surec 7 --cekirdek 8
"""
import argparse
import hashlib
import importlib.util
import json
import multiprocessing as mp
import os
import re
import sqlite3
import time
from pathlib import Path

KOK = Path.home() / 'gta6-turkce-ses'
SESLER = {'male': 'Damien Black', 'female': 'Claribel Dervla'}


def sunucu():
    spec = importlib.util.spec_from_file_location('srv', KOK / 'wt-s5/scripts/gta6_voice_server.py')
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def isler():
    srv = sunucu()
    db = sqlite3.connect(f'file:{KOK / "replikler.sqlite"}?mode=ro', uri=True)
    db.execute('ATTACH ? AS s', (str(KOK / 'sinif.sqlite'),))
    duyulan = {}
    try:
        cdb = sqlite3.connect(f'file:{KOK / "cinsiyet.sqlite"}?mode=ro', uri=True)
        duyulan = dict(cdb.execute('SELECT hash, cinsiyet FROM cinsiyet'))
    except sqlite3.Error:
        pass
    metinler = {}  # (metin, sansur) -> [oncelik, cinsiyetler, hashler]
    q = ("SELECT r.hash, r.seslendirme_metni, r.turkce_metin FROM replik r JOIN s.sinif c ON c.hash=r.hash "
         "WHERE c.sinif='konusma'")
    for key, raw, orig in db.execute(q):
        metin = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>|~[^~]*~', ' ', raw or '')).strip()
        if not re.search(r'\w', metin):
            continue
        h = f'{key:08x}'
        if '~sl:' in (orig or ''):
            oncelik = 0
        elif h in duyulan:
            oncelik = 1
        else:
            oncelik = 2
        cinsler = {duyulan[h]} if h in duyulan else set(SESLER)
        surumler = [(metin, False, oncelik)]
        sansurlu = srv.censor_text(metin)
        if sansurlu != metin:
            # Sansürlü sürüm önce; küfürlü özgün sürüm en sona (kullanıcı kararı 12 Ara).
            surumler = [(sansurlu, True, oncelik), (metin, False, 3)]
        for m, sansur, onc in surumler:
            e = metinler.setdefault((m, sansur), [onc, set(), []])
            e[0] = min(e[0], onc)
            e[1] |= cinsler
            e[2].append(h)
    out = []
    for (m, sansur), (oncelik, cinsler, hashler) in metinler.items():
        for g in sorted(cinsler):
            out.append((oncelik, m, sansur, g, hashler))
    out.sort(key=lambda x: (x[0], x[3]))
    return out


_tts = None


def uret(is_):
    global _tts
    oncelik, metin, sansur, g, hashler = is_
    klasor = KOK / ('ses-xtts-sansur' if sansur else 'ses-xtts')
    hedefler = [klasor / f'{h}_{g}.mp3' for h in hashler]
    if all(p.exists() for p in hedefler):
        return 0
    anahtar = hashlib.sha1(f'{g}|{metin}'.encode()).hexdigest()[:16]
    ana = KOK / 'ses-xtts-metin' / f'{anahtar}.mp3'
    if not ana.exists():
        if _tts is None:
            os.environ['COQUI_TOS_AGREED'] = '1'
            import torch
            torch.set_num_threads(int(os.environ.get('XTTS_CEKIRDEK', '8')))
            from TTS.api import TTS
            _tts = TTS('tts_models/multilingual/multi-dataset/xtts_v2')
        wav = ana.with_suffix('.wav')
        _tts.tts_to_file(text=metin, speaker=SESLER[g], language='tr', file_path=str(wav))
        sunucu_mod.compact(wav, ana)
        wav.unlink(missing_ok=True)
    for p in hedefler:
        if not p.exists():
            os.link(ana, p)
    return 1


sunucu_mod = None


def baslat():
    global sunucu_mod
    sunucu_mod = sunucu()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--surec', type=int, default=7)
    ap.add_argument('--cekirdek', type=int, default=8)
    a = ap.parse_args()
    os.environ['XTTS_CEKIRDEK'] = str(a.cekirdek)
    for k in ('ses-xtts', 'ses-xtts-sansur', 'ses-xtts-metin'):
        (KOK / k).mkdir(exist_ok=True)
    liste = isler()
    toplam = len(liste)
    t0, yapilan = time.time(), 0
    durum = KOK / 'xtts-durum.json'
    with mp.Pool(a.surec, initializer=baslat) as havuz:
        for i, n in enumerate(havuz.imap(uret, liste, chunksize=1), 1):
            yapilan += n
            if i % 20 == 0 or i == toplam:
                hiz = yapilan / max(1, time.time() - t0)
                kalan = toplam - i
                durum.write_text(json.dumps({
                    'toplam': toplam, 'bitti': i, 'yuzde': round(100 * i / toplam, 2),
                    'hikaye_kalan': sum(1 for x in liste[i:] if x[0] == 0),
                    'saatte': round(hiz * 3600), 'kalan_gun': round(kalan / max(hiz, 1e-9) / 86400, 1),
                    'zaman': time.strftime('%Y-%m-%d %H:%M:%S')}))


if __name__ == '__main__':
    main()
