#!/usr/bin/env python3
"""Küfür sansürü: küfürlü repliklerde küfrün klip içindeki zamanını bulur -> sansur/sansur.sqlite.
Ayrıca her ses için tek 'Lanet olsun!' klibi üretir -> sansur/lanet/<ses>.mp3.
Kullanım: venv/bin/python sansur/sansur_hizala.py [--isci 14] [--deneme 20]
"""
import argparse, asyncio, difflib, importlib.util, json, multiprocessing as mp, re, sqlite3, time
from pathlib import Path

KOK = Path(__file__).resolve().parent.parent
SANSUR = KOK / 'sansur'
SES_DIR = KOK / 'ses-cinsiyet'
KUFUR = re.compile(
    r"(has+iktir|siktir(\s+git|\s+ol)?|sikey[ia]m|sikerim|sikim|sikik\w*|sikti\w*|sikiş\w*|\bsik\w*"
    r"|amına\s+(koy\w*|soku\w*)|amına|amk|\bamcık\w*|orospu(\s+çocuğu)?\w*|piç\w*|göt\w*|kaltak\w*"
    r"|yavşak\w*|pezevenk\w*|ibne\w*|kahpe\w*|sürtük\w*|şerefsiz\w*|puşt\w*|gavat\w*)", re.I)
SESLER = ['en-US-BrianMultilingualNeural', 'en-US-AvaMultilingualNeural', 'en-US-AndrewMultilingualNeural',
          'en-AU-WilliamMultilingualNeural', 'it-IT-GiuseppeMultilingualNeural', 'ko-KR-HyunsuMultilingualNeural',
          'en-US-EmmaMultilingualNeural', 'pt-BR-ThalitaMultilingualNeural']


def norm(w):
    return re.sub(r'[^\wçğıöşü]', '', w.lower().replace('İ', 'i').replace('I', 'ı'))


def sunucu_modulu():
    spec = importlib.util.spec_from_file_location('srv', KOK / 'wt-s5/scripts/gta6_voice_server.py')
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


def lanet_uret():
    srv = sunucu_modulu(); d = SANSUR / 'lanet'; d.mkdir(parents=True, exist_ok=True)
    async def bir(v):
        hedef = d / f'{v}.mp3'
        if not hedef.exists():
            await srv.edge_save('Lanet olsun!', v, hedef)
    async def hepsi():
        await asyncio.gather(*(bir(v) for v in SESLER))
    asyncio.run(hepsi())
    print('lanet klipleri:', sorted(p.name for p in d.glob('*.mp3')), flush=True)


def isler():
    db = sqlite3.connect(f'file:{KOK / "replikler.sqlite"}?mode=ro', uri=True)
    db.execute('ATTACH ? AS s', (str(KOK / 'sinif.sqlite'),))
    q = ("SELECT r.hash, r.seslendirme_metni FROM replik r JOIN s.sinif c ON c.hash=r.hash "
         "WHERE c.sinif='konusma'")
    for key, raw in db.execute(q):
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>|~[^~]*~', ' ', raw or '')).strip()
        if text and KUFUR.search(text):
            h = f'{key:08x}'
            for cins in ('male', 'female'):
                if (SES_DIR / f'{h}_{cins}.mp3').exists():
                    yield h, cins, text


_model = None
def hizala(is_):
    global _model
    h, cins, text = is_
    if _model is None:
        from faster_whisper import WhisperModel
        _model = WhisperModel('base', device='cpu', compute_type='int8', cpu_threads=4)
    try:
        import subprocess, numpy as np
        pcm = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(SES_DIR / f'{h}_{cins}.mp3'),
                              '-f', 's16le', '-ac', '1', '-ar', '16000', '-'], capture_output=True, check=True).stdout
        ses = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
        segs, _ = _model.transcribe(ses, language='tr', word_timestamps=True,
                                    initial_prompt=text, beam_size=1, vad_filter=False)
        kelimeler = [w for s in segs for w in (s.words or [])]
    except Exception as e:
        return h, cins, None, 'hata:' + type(e).__name__
    # metindeki küfür kelime indeksleri
    metin_k = text.split()
    kufur_idx = []
    for m in KUFUR.finditer(text):
        bas = len(text[:m.start()].split()); son = bas + len(m.group(0).split())
        kufur_idx.append((bas, son))
    a = [norm(w) for w in metin_k]; b = [norm(w.word) for w in kelimeler]
    eslesme = {}
    for blk in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
        for i in range(blk.size):
            eslesme[blk.a + i] = blk.b + i
    araliklar, eksik = [], False
    for bas, son in kufur_idx:
        ws = [eslesme[i] for i in range(bas, son) if i in eslesme]
        if not ws:
            eksik = True; continue
        araliklar.append([round(kelimeler[min(ws)].start, 3), round(kelimeler[max(ws)].end, 3)])
    if not araliklar:
        return h, cins, None, 'bulunamadi'
    return h, cins, araliklar, 'kismi' if eksik else 'tam'


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--isci', type=int, default=14); ap.add_argument('--deneme', type=int, default=0)
    arg = ap.parse_args()
    SANSUR.mkdir(exist_ok=True)
    lanet_uret()
    db = sqlite3.connect(SANSUR / 'sansur.sqlite')
    db.execute('CREATE TABLE IF NOT EXISTS sansur (hash TEXT, cinsiyet TEXT, araliklar TEXT, yontem TEXT, '
               'PRIMARY KEY(hash, cinsiyet))')
    yapilan = {(h, c) for h, c in db.execute('SELECT hash, cinsiyet FROM sansur')}
    liste = [x for x in isler() if (x[0], x[1]) not in yapilan]
    if arg.deneme:
        liste = liste[:arg.deneme]
    toplam = len(liste) + len(yapilan); bitti = len(yapilan); t0 = time.time()
    print('kalan', len(liste), 'toplam', toplam, flush=True)
    with mp.Pool(arg.isci) as havuz:
        for i, (h, c, ar, y) in enumerate(havuz.imap_unordered(hizala, liste, chunksize=8), 1):
            db.execute('INSERT OR REPLACE INTO sansur VALUES (?,?,?,?)', (h, c, json.dumps(ar), y))
            if i % 200 == 0 or i == len(liste):
                db.commit(); hiz = i / (time.time() - t0)
                (SANSUR / 'durum.json').write_text(json.dumps({
                    'toplam': toplam, 'tamam': bitti + i, 'yuzde': round(100 * (bitti + i) / toplam, 2),
                    'saniyede': round(hiz, 1), 'kalan_saat': round((len(liste) - i) / hiz / 3600, 2),
                    'zaman': time.strftime('%Y-%m-%d %H:%M:%S')}))
    db.commit()
    for y, n in db.execute('SELECT yontem, count(*) FROM sansur GROUP BY yontem'):
        print(y, n)


if __name__ == '__main__':
    main()
