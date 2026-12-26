#!/bin/bash
# Kaggle GPU döngüsü (sunucuda, PC'den bağımsız):
# liste yenile -> veri seti sürümü -> defter gönder ("hesap çok yeni" ise 20 dk sonra yine) ->
# bitmesini bekle -> çıktıyı indir -> ses-xtts-metin/ içine aç -> yeni tur. Üretici (xtts_uret) hash'lere bağlar.
cd ~/kaggle-xtts || exit 1
K=~/ses-ornek/xtts-venv/bin/kaggle
PY=~/ses-ornek/xtts-venv/bin/python
METIN=~/gta6-turkce-ses/ses-xtts-metin
log() { echo "$(date '+%F %T') $*" >> dongu.log; }

liste_yenile() {
  (cd ~/ses-ornek && $PY - <<'EOF'
import sys, json, hashlib
sys.argv = ["x"]; sys.path.insert(0, ".")
import xtts_uret as x
from pathlib import Path
liste = [i for i in x.isler() if i[0] == 0]
kok = x.KOK / "ses-xtts-metin"
out, gor = [], set()
for _, m, s, g, h in reversed(liste):
    k = hashlib.sha1(f"{g}|{m}".encode()).hexdigest()[:16]
    if k in gor or (kok / f"{k}.mp3").exists():
        continue
    gor.add(k); out.append({"k": k, "g": g, "m": m})
Path.home().joinpath("kaggle-xtts/veri/isler.json").write_text(json.dumps(out, ensure_ascii=False))
print(len(out))
EOF
  )
}

while true; do
  kalan=$(liste_yenile)
  log "liste: $kalan hikaye metni kaldi"
  [ "$kalan" = "0" ] && { log "hikaye bitti, dongu duruyor"; exit 0; }
  $K datasets version -p veri -m "tur $(date +%F-%H%M)" >> dongu.log 2>&1
  sleep 120
  while true; do
    r=$($K kernels push -p defter 2>&1 | tail -1)
    log "push: $r"
    echo "$r" | grep -qiE "too new|error|quota|limit" || break
    sleep 1200
  done
  while true; do
    sleep 900
    d=$($K kernels status afuu22/gta6-tr-xtts 2>&1 | tail -1)
    log "durum: $d"
    echo "$d" | grep -qiE "complete|error|cancel" && break
  done
  rm -rf cikti && mkdir cikti
  $K kernels output afuu22/gta6-tr-xtts -p cikti >> dongu.log 2>&1
  n=0
  for t in cikti/parca_*.tar; do [ -f "$t" ] && tar -xf "$t" -C "$METIN" --skip-old-files && n=$((n+1)); done
  log "indirildi: $n paket, ses-xtts-metin=$(ls $METIN | wc -l)"
done
