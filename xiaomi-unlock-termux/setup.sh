#!/data/data/com.termux/files/usr/bin/bash
# Installationshilfe für das Xiaomi-Unlock-Tool unter Termux.
# Nutzung:  bash setup.sh
set -e

echo "== Xiaomi Unlock (Termux) – Setup =="

if command -v pkg >/dev/null 2>&1; then
    echo "[1/3] Pakete aktualisieren…"
    pkg update -y && pkg upgrade -y || true
    echo "[2/3] Python (und optional termux-api) installieren…"
    pkg install -y python || true
    pkg install -y termux-api || echo "  (termux-api optional – für Wake-Lock)"
else
    echo "Hinweis: 'pkg' nicht gefunden. Dieses Skript ist für Termux gedacht."
fi

echo "[3/3] Python-Abhängigkeiten installieren…"
python -m pip install --upgrade pip >/dev/null 2>&1 || true
python -m pip install urllib3 ntplib

echo
echo "Fertig. Prüfe die Installation mit:"
echo "    python xiaomi_unlock_termux.py --check"
echo
echo "Für den Wake-Lock zusätzlich die App 'Termux:API' aus F-Droid installieren."
