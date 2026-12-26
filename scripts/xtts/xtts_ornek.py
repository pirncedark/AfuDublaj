"""XTTS-v2 Türkçe örnekleri: hazır (klonsuz) seslerle cumleler.txt -> cikti/3-xtts-<ses>_<n>_<cinsiyet>.wav"""
import os
import time

os.environ['COQUI_TOS_AGREED'] = '1'
import torch  # noqa: E402
from TTS.api import TTS  # noqa: E402

torch.set_num_threads(16)
satir = [l.split('|', 1) for l in open('cumleler.txt', encoding='utf-8').read().strip().splitlines()]
t0 = time.time()
tts = TTS('tts_models/multilingual/multi-dataset/xtts_v2')
print('model yuklendi', round(time.time() - t0, 1), 'sn', flush=True)
sesler = {'erkek': ['Damien Black', 'Viktor Eka'], 'kadin': ['Ana Florence', 'Claribel Dervla']}
for i, (cins, metin) in enumerate(satir, 1):
    for ses in sesler[cins]:
        ad = ses.split()[0].lower()
        t = time.time()
        tts.tts_to_file(text=metin, speaker=ses, language='tr', file_path=f'cikti/3-xtts-{ad}_{i}_{cins}.wav')
        print(f'{ad} {i}: {time.time() - t:.1f} sn', flush=True)
