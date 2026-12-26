"""Kaggle GPU: GTA6 Türkçe replikleri XTTS-v2 ile üretir (erkek Damien Black, kadın Claribel Dervla).

Girdi: /kaggle/input/gta6-tr-xtts-isler/isler.json  [{"k": anahtar, "g": "male"|"female", "m": metin}]
Çıktı: /kaggle/working/parca_NNN.tar (her birinde <anahtar>.mp3; 24 kHz mono 32 kbps, uçlar kırpılmış)
Her ekran kartı için bir süreç; 11 saat dolunca temiz biter.
"""
import glob
import json
import os
import subprocess
import sys
import tarfile
import time

BASLA = time.time()
SURE = 11 * 3600
SESLER = {'male': 'Damien Black', 'female': 'Claribel Dervla'}
OUT = '/kaggle/working'
KIRP = ('silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05,areverse,'
        'silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.12,areverse')


def kur():
    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'coqui-tts[codec]', 'transformers<5', 'six'],
                   check=True)


def isci(gpu, adet):
    os.environ['CUDA_VISIBLE_DEVICES'] = str(gpu)
    os.environ['COQUI_TOS_AGREED'] = '1'
    from TTS.api import TTS
    tts = TTS('tts_models/multilingual/multi-dataset/xtts_v2').to('cuda')
    isler = json.load(open(glob.glob('/kaggle/input/*/isler.json')[0], encoding='utf-8'))[gpu::adet]
    gecici = f'/tmp/g{gpu}'
    os.makedirs(gecici, exist_ok=True)
    biten, parca = [], 0

    def paketle():
        nonlocal biten, parca
        if not biten:
            return
        with tarfile.open(f'{OUT}/parca_g{gpu}_{parca:03d}.tar', 'w') as t:
            for p in biten:
                t.add(p, arcname=os.path.basename(p))
                os.remove(p)
        print(f'gpu{gpu} paket {parca}: {len(biten)} klip', flush=True)
        biten, parca = [], parca + 1

    for n, i in enumerate(isler, 1):
        if time.time() - BASLA > SURE:
            break
        wav, mp3 = f'{gecici}/{i["k"]}.wav', f'{gecici}/{i["k"]}.mp3'
        try:
            tts.tts_to_file(text=i['m'], speaker=SESLER[i['g']], language='tr', file_path=wav)
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', wav, '-af', KIRP, '-ac', '1',
                            '-ar', '24000', '-c:a', 'libmp3lame', '-b:a', '32k', '-f', 'mp3', mp3],
                           check=True, timeout=30)
            os.remove(wav)
            biten.append(mp3)
        except Exception as e:  # tek replik hatası işi durdurmasın
            print(f'gpu{gpu} hata {i["k"]}: {e}', flush=True)
        if len(biten) >= 2000:
            paketle()
        if n % 200 == 0:
            hiz = n / (time.time() - BASLA)
            print(f'gpu{gpu} {n}/{len(isler)} saniyede {hiz:.2f}', flush=True)
    paketle()


if __name__ == '__main__':
    if len(sys.argv) > 1:
        isci(int(sys.argv[1]), int(sys.argv[2]))
    else:
        kur()
        import torch
        adet = max(1, torch.cuda.device_count())
        print('ekran karti:', adet, [torch.cuda.get_device_name(i) for i in range(adet)], flush=True)
        surecler = [subprocess.Popen([sys.executable, __file__, str(g), str(adet)]) for g in range(adet)]
        for s in surecler:
            s.wait()
        print('bitti', round((time.time() - BASLA) / 3600, 2), 'saat', flush=True)
