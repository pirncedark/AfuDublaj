#!/usr/bin/env python3
"""Hizalanmış küfürlü replikler için sansürlü klipleri önceden üretir -> ses-sansur/. Artımlı; cron 30 dk."""
import importlib.util
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

KOK = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('srv', KOK / 'wt-s5/scripts/gta6_voice_server.py')
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)
st = srv.VoiceStore(KOK, classify=lambda a: (None, 0))
db = sqlite3.connect(f"file:{KOK / 'sansur/sansur.sqlite'}?mode=ro", uri=True, timeout=30)
rows = db.execute('SELECT hash, cinsiyet FROM sansur').fetchall()
klasor = KOK / 'ses-sansur'
hazir = {p.name for p in klasor.glob('*.mp3')} if klasor.is_dir() else set()
isler = [(h, g) for h, g in rows if f'{h}_{g}.mp3' not in hazir]


def bir(hg):
    h, g = hg
    text, _ = st.spoken_line(h)
    if text and srv.SWEAR_SPAN.search(text):
        st.censored(h, st.profile['voices'][g], text)


with ThreadPoolExecutor(6) as ex:
    hata = sum(1 for f in [ex.submit(bir, x) for x in isler] if f.exception())
print('uretilen', len(isler) - hata, 'hata', hata, flush=True)
