# 📌 Spickzettel – Xiaomi Bootloader Unlock

## Die 3 wichtigsten Fakten
- **1 frischer Token** reicht (egal wie viele Worker). Token läuft schnell ab → erst ~15 Min vorher holen.
- **Reset = 17:00 Uhr CET** (= 00:00 Peking). Lauf vorher starten, laufen lassen.
- **Banner muss `v1.4-termux…` zeigen** (sonst alte Datei).

## Token-Login
```
https://new.c.mi.com/global
```
Einloggen → Cookie-Editor → Cookie **`new_bbs_serviceToken`** → **Export (JSON)**.

---

## A) HANDY (Termux) — schnell
```bash
cd /sdcard/Download
# JSON-Export als cookies.json dort ablegen, dann:
python xiaomi_unlock_termux_8.py --check-only --cookies-json cookies.json   # muss "bereit" zeigen
python xiaomi_unlock_termux_8.py --cookies-json cookies.json                # echter Lauf
```
Test ohne Senden:
```bash
python xiaomi_unlock_termux_8.py --dry-run --target-in 120 --cookies-json cookies.json --verbose
```

---

## B) VPS SINGAPUR (beste Chance)

**Einmalig einrichten** (nach SSH-Login `ssh root@IP`):
```bash
apt update && apt install -y python3 python3-pip tmux
pip3 install urllib3 ntplib
```
**Tool hochladen** (vom PC, PowerShell):
```powershell
scp xiaomi_unlock_termux.py root@DEINE-IP:~/
```
**Latenz testen** (tcp_ms sollte 1–5 ms sein):
```bash
python3 xiaomi_unlock_termux.py --dry-run --target-in 120 --token "test" --verbose
```

**Am Versuchstag (~16:45 CET):**
```bash
nano cookies.json        # JSON einfügen, Strg+O, Enter, Strg+X
python3 xiaomi_unlock_termux.py --check-only --cookies-json cookies.json   # "bereit"?
tmux new -s unlock
python3 xiaomi_unlock_termux.py --cookies-json cookies.json   # starten (präzise Uhr ist Standard an)
# abkoppeln: Strg+B, dann D     | zurück: tmux attach -t unlock
```
**Danach:**
```bash
cat ~/xiaomi-unlock-run.log      # Protokoll ansehen
```
Server danach im Vultr-Dashboard **Destroy** (stoppt Kosten).

---

## C) TÄGLICH automatisch (`--daily`) — Ausdauer
Versucht es **jede Nacht automatisch**, bis es klappt. Am besten auf dem VPS in `tmux`:
```bash
tmux new -s unlock
python3 xiaomi_unlock_termux.py --daily --cookies-json cookies.json
# abkoppeln: Strg+B, dann D   |   zurück: tmux attach -t unlock
```
- **Token vor jeder Nacht neu** aus `cookies.json` gelesen → rechtzeitig frischen Export dort ablegen (sonst wird die Nacht übersprungen).
- Reboot-fest alternativ per **cron** (startet jede Nacht im Einzel-Modus):
```bash
crontab -e
# 16:45 CET = 15:45 UTC:
45 15 * * * cd /root && /usr/bin/python3 xiaomi_unlock_termux.py --cookies-json cookies.json >> daily-cron.log 2>&1
```

---

## Dateien
- `xiaomi_unlock_termux_8.py` → 8 Worker (sicherer, Banner `v1.4-termux-8w`)
- `xiaomi_unlock_termux.py` → 12 Worker (mehr Druck, Banner `v1.4-termux`)
- **Präzise Server-Uhr ist jetzt Standard an** (greift nur auf dem VPS; abschalten mit `--no-precise-clock`).

## Fehler
- **„Token abgelaufen" / 100004** → neuen Token holen (ist abgelaufen oder abgeschnitten).
- **HTTP 429 / Rate-Limit** → weniger Worker: `--workers 4` oder `--single`.
- **Ergebnis „quota"** → Kontingent war weg (zu spät). Nächster Tag neu.

## Nach Erfolg („genehmigt")
Entsperren am **PC mit USB** via **Mi Unlock** / `fastboot` — das macht der VPS/das Skript NICHT.
