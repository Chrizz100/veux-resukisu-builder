#!/usr/bin/env python3
"""Xiaomi Bootloader Unlock – Termux / Android edition.

Ein einzelnes Kommandozeilen-Tool, das die Mitternachts-Autorisierung für den
Bootloader-Unlock eines Xiaomi-Kontos anfragt. Es führt zwei Vorlagen zusammen:

  * die robuste Engine aus "XiaomiUnlock 1.4.1" (NTP-Mehrquellen-Zeitsync,
    Latenzausgleich, sauberes Mitternachts-Dispatch-Fenster, lokales
    1-Anfrage-pro-Tag-Limit, keine Wiederholung bei unsicherem Ergebnis), und
  * den schlanken Ablauf aus GetTokens/NScript (Token wird bereitgestellt,
    Status prüfen -> auf 00:00 Peking warten -> Anfrage senden).

Auf Android gibt es keinen Desktop-Browser-Cookiespeicher und kein Selenium,
deshalb wird der Session-Token `new_bbs_serviceToken` manuell übergeben
(siehe README). Das Tool fragt nur die *Autorisierung* an – das eigentliche
Entsperren des Geräts erfolgt danach separat mit Mi Unlock bzw. fastboot.

Python 3.9+. Abhängigkeiten: urllib3, ntplib. Keine GUI.
Nutzung: python xiaomi_unlock_termux.py --help
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse


APP_VERSION = '1.3-termux-8w'
COMMUNITY_URL = 'https://new.c.mi.com/global'
API_BASE = 'https://sgp-api.buy.mi.com/bbs/api/global'
BEIJING = timezone(timedelta(hours=8))

MAX_ATTEMPTS = 1
WINDOW_SECONDS = 1.0
PREFLIGHT_SECONDS = 15
# --daily: so viele Sekunden VOR Mitternacht aufwachen, Token neu einlesen,
# Status prüfen und die Uhr synchronisieren (der eigentliche Burst wartet dann
# die letzten Minuten selbst ab). 10 Minuten lassen reichlich Luft.
DAILY_PRE_SECONDS = 600
PREPARE_MARGIN_SECONDS = 2
REFRESH_CUTOFF_SECONDS = 60
SPIN_SECONDS = 0.03
MAX_LEAD_SECONDS = 0.5
POST_CONNECT_SECONDS = 0.4
LATENCY_SAMPLES = 8
LATENCY_LEAD_SECONDS = 60
LATENCY_BUDGET_SECONDS = 10
LATENCY_PAUSE_SECONDS = 0.25
CONNECT_RETRIES = 2
DEPENDENCIES = ('urllib3', 'ntplib')

# Aggressiver Burst: viele parallele Verbindungen feuern um Mitternacht.
BURST_WORKERS_DEFAULT = 8
BURST_WORKERS_MAX = 32
BURST_PRE_MS = 400          # Feuern beginnt so viele ms VOR dem Ziel
BURST_POST_MS = 1500        # und endet so viele ms NACH dem Ziel
BURST_PREWARM_LEAD = 4.0    # Verbindungen so viele Sekunden vor dem Feuern öffnen
BURST_OFFSET_MIN = 0.75     # Server-Uhr-Versatz erst ab dieser Größe anwenden
BURST_READ_SECONDS = 3.0    # Hängende Anfrage im Burst nach so vielen s abbrechen.
                            # Um Mitternacht ist der Server zäh; 3 s reichen, um
                            # eine echte Antwort (quota/approved) zu lesen, statt
                            # alles als 'uncertain' abzuschneiden – aber nicht so
                            # lang, dass ein Worker 6 s an einer Anfrage klebt.
BURST_SPREAD_MS = 500       # Worker-Starts über so viele ms staffeln, damit die
                            # Anfragen zu verschiedenen Zeiten rund um den Reset
                            # ankommen (deckt die Server-Uhr-Unsicherheit ab,
                            # statt dass alle denselben Moment treffen).
# Präzise Server-Uhr (--precise-clock): die Sekundengrenze des Servers abtasten,
# um den Versatz auf ~±20 ms zu bestimmen (statt der groben 1-s-Date-Auflösung).
# Lohnt nur mit sehr niedriger Latenz (VPS nahe dem Server); auf dem Handy sind
# die Antworten zu langsam -> es wird automatisch auf die grobe Messung
# zurückgefallen.
PRECISE_SAMPLE_LEAD = 9.0      # ab T-9 s abtasten
PRECISE_SAMPLE_SECONDS = 2.0   # so lange abtasten (muss > 1 s sein)
PRECISE_SAMPLE_GAP = 0.04      # Abstand zwischen Abtastungen
PRECISE_MAX_JITTER = 0.08      # nur anwenden, wenn die Streuung darunter liegt
# Ergebnisse, die den GANZEN Burst stoppen – aber erst AB Mitternacht (die
# Zeit-Schranke steckt in dispatch_burst). 'quota', 'blocked' und 'deferred'
# stehen hier BEWUSST nicht: Vor dem Reset meldet der Server noch das (volle)
# Kontingent des Vortags; ein Stopp darauf würde das eigentliche Öffnungs-
# fenster um Mitternacht verpassen. Nur ein echter Erfolg stoppt auch davor.
BURST_STOP_ALL = {'approved', 'expired', 'forbidden', 'parameters', 'csrf'}
# Welches Ergebnis am aussagekräftigsten zu melden ist (höher = wichtiger).
BURST_PRIORITY = {
    'approved': 100, 'quota': 80, 'blocked': 80, 'expired': 70,
    'forbidden': 60, 'parameters': 60, 'csrf': 60, 'deferred': 55,
    'cooldown': 50, 'verify': 40, 'uncertain': 30, 'rejected': 20,
    'connect_failed': 10, 'error': 5,
}

# ---------------------------------------------------------------------------
# Übersetzungen / translations
# ---------------------------------------------------------------------------

CATALOG = {
    'de': {
        # Fristen
        'deadline': '{day:02d}.{month:02d}',
        'deadline_unknown': 'das im Xiaomi Community angezeigte Datum',
        'deadline_year': '{date}.{year}',
        'deadline_time': '{date} {hour:02d}:{minute:02d} (Peking, UTC+08:00)',
        # Statusprüfung
        'bad_status': 'Ungültige Statusantwort. Es wird nichts geplant.',
        'expired': 'Sitzung abgelaufen oder abgelehnt. Bitte neuen Token holen.',
        'status_failed': 'Xiaomi hat den Kontostatus nicht bestätigt. Bitte erneut prüfen.',
        'already_approved': 'Berechtigung bereits erteilt, gültig bis {deadline}. Weiter mit Mi Unlock.',
        'ready': 'Sitzung bestätigt. Xiaomi erlaubt eine Autorisierungsanfrage.',
        'blocked_status': 'Anfragen bis {deadline} gesperrt. Es wird nichts gesendet.',
        'young': 'Das Konto ist jünger als 30 Tage. Es wird nichts gesendet.',
        'unknown_status': 'Unbekannter Kontostatus. Prüfe den Bootloader-Bereich im Xiaomi Community. Es wird nichts gesendet.',
        # Anfrage/Antwort
        'bad_application': 'Ungültige Antwort; Zustellung unklar. Keine Wiederholung.',
        'application_expired': 'Die Sitzung ist abgelaufen. Weitere Anfragen wurden abgebrochen.',
        'rejected': 'Xiaomi hat diesen Versuch abgelehnt.',
        'verify': 'Die Antwort verlangt eine erneute Berechtigungsprüfung.',
        'approved': 'Xiaomi meldet: Anfrage genehmigt. Weiter mit Mi Unlock.',
        'quota': 'Kontingent erreicht. Versuche es nach {deadline}.',
        'blocked': 'Anfragen bis {deadline} gesperrt.',
        'deferred': 'Xiaomi bittet, es später zu versuchen. Heute keine weitere Anfrage.',
        'wait_minute': 'Xiaomi bittet um mindestens eine Minute Pause. Heute keine Wiederholung.',
        'unknown_application': 'Unbekannte Antwort; Zustellung unklar. Keine Wiederholung.',
        'parameters': 'Xiaomi hat die Anfrageparameter abgelehnt. Eine Wiederholung hilft nicht. Keine automatische Wiederholung.',
        'csrf': 'Xiaomi hat die Sitzungsprüfung (CSRF) abgelehnt. Bitte neu anmelden; keine Wiederholung.',
        # Netzwerk/HTTP
        'no_session': 'Keine gültige Sitzung. Bitte neuen Token holen.',
        'http_uncertain': 'HTTP {status}: Ergebnis nicht bestätigt. Keine Wiederholung.',
        'http_error': 'HTTP {status}: Konto konnte nicht geprüft werden.',
        'network_uncertain': 'Verbindung fehlgeschlagen oder Antwort ungültig. Anfrage evtl. angekommen; keine Wiederholung.',
        'network_status': 'Verbindung fehlgeschlagen oder Antwort ungültig bei der Kontoprüfung.',
        'approval_uncertain': 'Genehmigung nicht bestätigt. Im Xiaomi Community prüfen; keine Wiederholung.',
        'connect_failed': 'Verbindung zu Xiaomi konnte nicht geöffnet werden, es wurde nichts gesendet.',
        'rate_limit': 'Der Server hat die Anfragen begrenzt. Wartezeit wird respektiert; keine Wiederholung.',
        'forbidden': 'Der Server hat den Zugriff verweigert. Im Xiaomi Community prüfen; keine Wiederholung.',
        # Identität/Speicher
        'identity_failed': 'Konto-Identität konnte nicht bestätigt werden. Bitte neuen Token holen.',
        'account_changed': 'Das Konto hat sich während der Sitzungserneuerung geändert. Abgebrochen.',
        'local_limit': 'Für dieses Konto wurde heute (Peking-Zeit) bereits eine Anfrage vermerkt. Weitere Anfrage lokal gesperrt – auch nach Neustart.',
        'local_cooldown': 'Es läuft eine Wartezeit. Im Xiaomi Community prüfen und nach Ablauf erneut versuchen.',
        'storage_failed': 'Lokaler Versuchseintrag konnte nicht gelesen/gespeichert werden. Es wird nichts gesendet. Prüfe Zugriff und Speicher.',
        'record_warning': '{result} Der lokale Eintrag konnte nicht aktualisiert werden. Der Versuch bleibt reserviert; nicht wiederholen.',
        'record_uncertain': 'Eine Anfrage wurde gestartet, aber der lokale Wartezeit-Eintrag konnte nicht gespeichert werden. Im Xiaomi Community prüfen; nicht wiederholen.',
        'cooldown_record_failed': 'Der Server verlangte eine Wartezeit, die lokal nicht gespeichert werden konnte. Keine weitere Anfrage in diesem Lauf.',
        'already_running': 'Es läuft bereits eine Instanz dieses Tools für diesen Benutzer. Nutze jene.',
        # Zeit
        'ntp_error': 'Zeit konnte nicht synchronisiert werden. Verbindung prüfen und erneut planen.',
        'clock_changed': 'Die Uhr hat sich zu stark verändert, um dem Plan zu vertrauen. Nichts gesendet; bitte neu planen.',
        'clock_recheck': 'Uhr wird vor Mitternacht erneut geprüft…',
        # Ablauf
        'choose_count': 'Wähle zwischen 1 und 4 Versuchen.',
        'schedule_cancelled': 'Planung abgebrochen.',
        'late': 'Der geplante Zeitpunkt ist vorbei. Es wurde nichts gesendet.',
        'preflight': 'Sitzung wird kurz vor dem Zeitpunkt erneut geprüft…',
        'cancelled_count': 'Abgebrochen. Gestartete Versuche: {sent}.',
        'sending': 'Sende Versuch {sent}/{count}…',
        'finished': 'Fertig. Gestartete Versuche: {sent}/{count}. Keine weiteren automatischen Anfragen.',
        'refresh_late': 'Zu wenig Zeit, um die Sitzung vorzubereiten. Plane mind. eine Minute vor Mitternacht. Nichts gesendet.',
        'refresh_failed': 'Die Sitzung konnte nicht rechtzeitig vorbereitet werden. Nichts gesendet.',
        'refresh_start': 'Sitzung wird vor dem Zeitpunkt vorbereitet…',
        'refresh_ready': 'Sitzung geprüft und bereit für die geplante Anfrage.',
        'refresh_changed': 'Aktualisierter Sitzungstoken geholt und bestätigt.',
        'prepared': 'Anfrage vorbereitet. Warte auf Mitternacht; Datenträgerprüfungen abgeschlossen.',
        'prepare_early': 'Die Anfrage wurde vor dem geplanten Zeitpunkt aufgerufen. Nichts gesendet.',
        'prepare_late': 'Vorbereitung nicht mind. zwei Sekunden vor dem Senden fertig. Nichts gesendet; mit mehr Vorlauf neu planen.',
        'lead': 'Sende {ms} ms vor Mitternacht, um Netzwerklatenz auszugleichen.',
        # CLI-Oberfläche
        'cli_banner': 'Xiaomi Bootloader-Unlock – Termux/Android',
        'cli_subtitle': 'Autorisierungsanfrage um 00:00 Peking-Zeit (UTC+8). Ohne Gewähr.',
        'dry_run_done': 'TESTLAUF: Zeitpunkt erreicht – es wurde KEINE echte Anfrage gesendet.',
        'dep_missing': 'Fehlende Abhängigkeiten: {names}',
        'dep_install': 'Installiere sie mit:\n    pip install {names}',
        'dep_ok': 'Alle Abhängigkeiten vorhanden. Keine Verbindung hergestellt.',
        'need_token': 'Es wurde kein Token angegeben.',
        'token_prompt': 'Füge den new_bbs_serviceToken ein und drücke Enter:\n> ',
        'token_invalid': 'Der Token ist leer oder ungültig. Siehe README, wie man ihn auf Android bekommt.',
        'token_from_file': 'Token aus Datei geladen: {path}',
        'token_from_json': 'Token aus Cookie-JSON extrahiert: {path}',
        'json_no_token': 'In der JSON-Datei wurde kein new_bbs_serviceToken gefunden.',
        'token_decoded': 'Token war URL-kodiert und wurde dekodiert (z. B. %3D -> =).',
        'token_encoded_hint': 'Token enthält %-Zeichen (URL-kodiert) – wird unverändert gesendet. Mit --decode umschaltbar, falls nötig.',
        'syncing': 'Synchronisiere die Zeit über mehrere NTP-Server…',
        'synced': 'Zeit synchronisiert.',
        'checking': 'Prüfe Kontostatus…',
        'scheduled_for': 'Geplant für {local} Ortszeit  /  {beijing} Peking.',
        'remaining': 'Verbleibend bis Mitternacht Peking: {h:02d}:{m:02d}:{s:02d}',
        'keep_awake': 'Gerät wach halten, Akku-Optimierung für Termux deaktivieren, Verbindung halten.',
        'too_close': 'Achtung: Mitternacht ist sehr nah ({sec:.0f}s). Die Vorbereitung könnte nicht rechtzeitig fertig werden.',
        'test_target': 'TESTMODUS: Zielzeit künstlich auf jetzt + {sec:.0f}s gesetzt (nicht die echte Mitternacht).',
        'wakelock_on': 'termux-wake-lock aktiviert (verhindert Schlafmodus).',
        'wakelock_hint': 'Tipp: Installiere Termux:API und das Paket "termux-api" für einen stabilen Wake-Lock.',
        'cancel_hint': 'Abbrechen jederzeit mit Strg+C.',
        'cancelling': 'Breche ab… ein bereits gestarteter Vorgang kann einige Sekunden brauchen.',
        'result_header': 'ERGEBNIS',
        'device_note': 'Hinweis: Dies war nur die *Autorisierung*. Entsperre das Gerät danach mit Mi Unlock / fastboot.',
        # Burst / Server-Uhr / Protokoll
        'burst_mode': 'Aggressiver Burst-Modus: {workers} parallele Verbindungen, Zeitfenster −{pre} … +{post} ms um Mitternacht.',
        'burst_warn': 'Mehr parallele Anfragen erhöhen die Trefferchance, aber auch das Risiko eines Rate-Limits (HTTP 429) oder einer kurzen Sperre.',
        'burst_prewarm': 'Öffne {workers} Verbindungen vorab und messe die Server-Uhr…',
        'burst_fire': 'Burst scharf – warte auf das Zeitfenster und feuere dann parallel.',
        'burst_summary': 'Burst beendet: {sent} Anfragen gesendet ({kinds}).',
        'server_clock': 'Server-Uhr gegenüber NTP: {ms} ms Versatz gemessen.',
        'server_clock_shift': 'Zielzeit um {ms} ms an die Server-Uhr angepasst.',
        'server_clock_small': 'Versatz klein genug – das Burst-Zeitfenster deckt ihn ab.',
        'server_clock_none': 'Server-Uhr nicht messbar – es wird die NTP-Zeit genutzt.',
        'precise_sampling': 'Präzise Server-Uhr-Messung läuft (taste die Sekundengrenze ab)…',
        'server_clock_precise': 'Präziser Server-Versatz: {ms} ms (Streuung ±{jit} ms, {n} Übergänge) – angewandt.',
        'precise_failed': 'Präzise Messung unsicher (zu langsam/zu wenig Daten) – nutze die grobe Schätzung.',
        'log_to': 'Protokoll dieses Laufs: {path}',
        'daily_header': 'Täglich-Modus: Versuch in jeder Nacht um 00:00 Peking (17:00 CET), bis es klappt.',
        'daily_token_note': 'Der Token wird VOR jeder Nacht neu aus der Datei gelesen. Token laufen schnell ab – lege rechtzeitig einen frischen Export dort ab (sonst wird die Nacht übersprungen).',
        'daily_waiting': 'Warte bis zur nächsten Nacht: {local}. (Strg+C beendet den Täglich-Modus.)',
        'daily_night': '--- Nacht {night}: {local} ---',
        'daily_no_token': 'Kein gültiger Token in der Datei – diese Nacht wird übersprungen. Bitte Export erneuern.',
        'daily_retry': 'Diese Nacht ohne Erfolg ({kind}). Nächster Versuch morgen Nacht.',
        'daily_success': 'Erfolg nach {night} Nacht/Nächten – Täglich-Modus beendet.',
        'daily_stopped': 'Täglich-Modus beendet.',
    },
    'en': {
        'deadline': '{day:02d} {month_name}',
        'deadline_unknown': 'the date shown in Xiaomi Community',
        'deadline_year': '{date}/{year}',
        'deadline_time': '{date} {hour:02d}:{minute:02d} (Beijing, UTC+08:00)',
        'bad_status': 'Invalid status response. No requests will be scheduled.',
        'expired': 'Session expired or rejected. Get a fresh token.',
        'status_failed': 'Xiaomi did not confirm the account status. Try verifying again.',
        'already_approved': 'Permission already granted, valid until {deadline}. Continue with Mi Unlock.',
        'ready': 'Session validated. Xiaomi allows an authorization request.',
        'blocked_status': 'Requests blocked until {deadline}. No request will be sent.',
        'young': 'The account is less than 30 days old. No request will be sent.',
        'unknown_status': 'Unrecognized account status. Check the bootloader section in Xiaomi Community. No request will be sent.',
        'bad_application': 'Invalid response; delivery is uncertain. There will be no retry.',
        'application_expired': 'The session expired. Remaining requests were cancelled.',
        'rejected': 'Xiaomi rejected this attempt.',
        'verify': 'The response requires another permission check.',
        'approved': 'Xiaomi reported that the request was approved. Continue with Mi Unlock.',
        'quota': 'Quota reached. Try after {deadline}.',
        'blocked': 'Requests blocked until {deadline}.',
        'deferred': 'Xiaomi asked you to try later. No further request today.',
        'wait_minute': 'Xiaomi asked you to wait at least one minute. No retry today.',
        'unknown_application': 'Unrecognized response; delivery is uncertain. There will be no retry.',
        'parameters': 'Xiaomi rejected the request parameters. Repeating will not help. No automatic retry.',
        'csrf': 'Xiaomi rejected session verification (CSRF). Sign in again; no automatic retry.',
        'no_session': 'No valid session. Get a fresh token.',
        'http_uncertain': 'HTTP {status}: result unconfirmed. There will be no retry.',
        'http_error': 'HTTP {status}: unable to validate the account.',
        'network_uncertain': 'Connection failed or response invalid. The request may have arrived; no retry.',
        'network_status': 'Connection failed or response invalid while checking the account.',
        'approval_uncertain': 'Approval could not be confirmed. Check Xiaomi Community; no retry.',
        'connect_failed': 'The connection to Xiaomi could not be opened, so nothing was sent.',
        'rate_limit': 'The server limited requests. Its waiting period will be respected; no retry.',
        'forbidden': 'The server refused access. Check Xiaomi Community; no retry.',
        'identity_failed': 'Unable to confirm the account identity. Get a fresh token.',
        'account_changed': 'The account changed during session renewal. The schedule was stopped.',
        'local_limit': 'This app already recorded a request for this account today (Beijing time). Blocked locally, including after a restart.',
        'local_cooldown': 'A waiting period is active. Check Xiaomi Community and try again after it ends.',
        'storage_failed': 'Unable to read or save the local attempt record. No request will be sent. Check access and disk space.',
        'record_warning': '{result} The local record could not be updated. The attempt is still reserved; do not repeat it.',
        'record_uncertain': 'A request was started, but the local waiting-period record could not be saved. Check Xiaomi Community; do not repeat.',
        'cooldown_record_failed': 'The server requested a waiting period that could not be saved locally. No further request in this run.',
        'already_running': 'Another instance of this tool is already running for this user. Use that one.',
        'ntp_error': 'Unable to synchronize the time. Check your connection and try scheduling again.',
        'clock_changed': 'The clock changed too much to trust this schedule. No request was sent; schedule again.',
        'clock_recheck': 'Checking the clock again before midnight…',
        'choose_count': 'Choose between 1 and 4 attempts.',
        'schedule_cancelled': 'Schedule cancelled.',
        'late': 'The scheduled time has passed. No request was sent.',
        'preflight': 'Checking the session again before the scheduled time…',
        'cancelled_count': 'Cancelled. Attempts started: {sent}.',
        'sending': 'Sending attempt {sent}/{count}…',
        'finished': 'Finished. Attempts started: {sent}/{count}. No further automatic requests.',
        'refresh_late': 'Not enough time to prepare the session. Schedule at least one minute before midnight. Nothing sent.',
        'refresh_failed': 'The session could not be prepared in time. Nothing sent.',
        'refresh_start': 'Preparing the session before the scheduled time…',
        'refresh_ready': 'Session checked and ready for the scheduled request.',
        'refresh_changed': 'Updated session token retrieved and validated.',
        'prepared': 'Request prepared. Waiting for midnight; disk checks are complete.',
        'prepare_early': 'The request was called before its scheduled time. Nothing was sent.',
        'prepare_late': 'Preparation did not finish at least two seconds before dispatch. Nothing sent; schedule with more time.',
        'lead': 'Dispatching {ms} ms before midnight to offset network latency.',
        'cli_banner': 'Xiaomi Bootloader Unlock – Termux/Android',
        'cli_subtitle': 'Authorization request at 00:00 Beijing time (UTC+8). No guarantee.',
        'dry_run_done': 'DRY RUN: reached the moment – NO real request was sent.',
        'dep_missing': 'Missing dependencies: {names}',
        'dep_install': 'Install them with:\n    pip install {names}',
        'dep_ok': 'All dependencies available. No connection was made.',
        'need_token': 'No token was provided.',
        'token_prompt': 'Paste the new_bbs_serviceToken and press Enter:\n> ',
        'token_invalid': 'The token is empty or invalid. See the README for how to get it on Android.',
        'token_from_file': 'Token loaded from file: {path}',
        'token_from_json': 'Token extracted from cookie JSON: {path}',
        'json_no_token': 'No new_bbs_serviceToken was found in the JSON file.',
        'token_decoded': 'Token was URL-encoded and has been decoded (e.g. %3D -> =).',
        'token_encoded_hint': 'Token contains % (URL-encoded) – sent verbatim. Use --decode to switch if needed.',
        'syncing': 'Synchronizing time across several NTP servers…',
        'synced': 'Time synchronized.',
        'checking': 'Checking account status…',
        'scheduled_for': 'Scheduled for {local} local  /  {beijing} Beijing.',
        'remaining': 'Remaining until Beijing midnight: {h:02d}:{m:02d}:{s:02d}',
        'keep_awake': 'Keep the device awake, disable battery optimization for Termux, keep the connection.',
        'too_close': 'Warning: midnight is very close ({sec:.0f}s). Preparation may not finish in time.',
        'test_target': 'TEST MODE: target time set artificially to now + {sec:.0f}s (not the real midnight).',
        'wakelock_on': 'termux-wake-lock enabled (prevents sleep).',
        'wakelock_hint': 'Tip: install Termux:API and the "termux-api" package for a reliable wake lock.',
        'cancel_hint': 'Cancel at any time with Ctrl+C.',
        'cancelling': 'Cancelling… an operation already started may take a few seconds.',
        'result_header': 'RESULT',
        'device_note': 'Note: this was only the *authorization*. Unlock the device afterwards with Mi Unlock / fastboot.',
        'burst_mode': 'Aggressive burst mode: {workers} parallel connections, window −{pre} … +{post} ms around midnight.',
        'burst_warn': 'More parallel requests raise the hit chance but also the risk of a rate limit (HTTP 429) or a short block.',
        'burst_prewarm': 'Pre-opening {workers} connections and measuring the server clock…',
        'burst_fire': 'Burst armed – waiting for the window, then firing in parallel.',
        'burst_summary': 'Burst finished: {sent} requests sent ({kinds}).',
        'server_clock': 'Server clock vs NTP: {ms} ms offset measured.',
        'server_clock_shift': 'Target shifted by {ms} ms to match the server clock.',
        'server_clock_small': 'Offset small enough – the burst window covers it.',
        'server_clock_none': 'Server clock not measurable – using NTP time.',
        'precise_sampling': 'Measuring the server clock precisely (sampling the second boundary)…',
        'server_clock_precise': 'Precise server offset: {ms} ms (jitter ±{jit} ms, {n} transitions) – applied.',
        'precise_failed': 'Precise measurement unreliable (too slow/too little data) – using the coarse estimate.',
        'log_to': 'Run log: {path}',
        'daily_header': 'Daily mode: attempt every night at 00:00 Beijing (09:00 UTC) until it succeeds.',
        'daily_token_note': 'The token is re-read from the file BEFORE each night. Tokens expire quickly – drop a fresh export there in time (otherwise the night is skipped).',
        'daily_waiting': 'Waiting for the next night: {local}. (Ctrl+C ends daily mode.)',
        'daily_night': '--- Night {night}: {local} ---',
        'daily_no_token': 'No valid token in the file – skipping this night. Please refresh the export.',
        'daily_retry': 'No success this night ({kind}). Next attempt tomorrow night.',
        'daily_success': 'Success after {night} night(s) – daily mode done.',
        'daily_stopped': 'Daily mode stopped.',
    },
}

_MONTHS_EN = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
LANGUAGE = 'de'


@dataclass(frozen=True)
class Message:
    key: str
    parameters: dict = field(default_factory=dict)

    def __str__(self):
        return render(self)


def text(key, **parameters):
    return Message(key, parameters)


def render(message, language=None):
    language = language or LANGUAGE
    if not isinstance(message, Message):
        return str(message)
    if language not in CATALOG:
        language = 'en'
    parameters = {k: (render(v, language) if isinstance(v, Message) else v)
                  for k, v in message.parameters.items()}
    return CATALOG[language][message.key].format(**parameters)


class UserError(RuntimeError):
    """An actionable message constructed locally, never a raw server error."""

    def __init__(self, message):
        self.text = message
        super().__init__(render(message))


# ---------------------------------------------------------------------------
# Datenmodelle / data models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Credential:
    token: str = field(repr=False)
    device_id: str = field(default_factory=lambda: secrets.token_hex(20).upper())
    account_id: 'str | None' = field(default=None, repr=False)


@dataclass(frozen=True)
class Outcome:
    kind: str
    message: object
    retry_at: 'float | None' = None
    account_id: 'str | None' = field(default=None, repr=False)


def valid_token(value):
    return (isinstance(value, str) and 0 < len(value) <= 8192
            and value not in {'N/A', '1', '2', '3', '4'}
            and all(32 < ord(char) < 127 and char not in ';,"\\' for char in value))


def clean_token(value):
    """Accept a raw cookie value or a full cookie string and return the token.

    The token itself may contain '=' (e.g. base64 padding), so we must NEVER
    split on a bare '='. We only extract a value when the canonical cookie name
    is present; otherwise the input is taken verbatim (quotes and a trailing
    attribute after ';' removed).
    """
    if not isinstance(value, str):
        return ''
    value = value.strip()
    match = re.search(r'new_bbs_serviceToken\s*=\s*([^;]+)', value)
    if match:
        value = match.group(1)
    value = value.strip().strip('"').strip("'").strip()
    return value.split(';', 1)[0].strip()


def maybe_url_decode(token):
    """Many cookie viewers show the value percent-encoded (e.g. '=' as '%3D').

    Xiaomi expects the raw value the browser would send, so decode it. Only
    accept the result if it still looks like a valid token, and only report a
    change when decoding actually did something.
    """
    if isinstance(token, str) and '%' in token:
        import urllib.parse
        decoded = urllib.parse.unquote(token)
        if decoded != token and valid_token(decoded):
            return decoded, True
    return token, False


def extract_token_from_cookie_json(data_text):
    """Pull new_bbs_serviceToken out of a Cookie-Editor / EditThisCookie export.

    Accepts a JSON array of cookie objects, a dict with a nested list, or a
    single object. When several match, prefer a broad '.mi.com' domain and the
    longest value (a truncated copy is shorter). Returns the value or None.
    """
    try:
        data = json.loads(data_text)
    except (ValueError, TypeError):
        return None
    found = []

    def visit(obj):
        if isinstance(obj, dict):
            name = obj.get('name', obj.get('Name'))
            if isinstance(name, str) and name.strip() == 'new_bbs_serviceToken':
                value = obj.get('value', obj.get('Value'))
                if isinstance(value, str) and value:
                    domain = str(obj.get('domain', obj.get('Domain', '')))
                    found.append((domain, value.strip()))
                return
            for item in obj.values():
                visit(item)
        elif isinstance(obj, list):
            for item in obj:
                visit(item)

    visit(data)
    if not found:
        return None

    def score(entry):
        domain, value = entry
        low = domain.lower()
        return ('mi.com' in low, low.startswith('.'), len(value))

    return max(found, key=score)[1]


def token_from_blob(blob):
    """Interpret a pasted/loaded blob: a cookie JSON export, a cookie header
    string ('a=b; new_bbs_serviceToken=...;'), or a plain token value."""
    if not isinstance(blob, str):
        return ''
    stripped = blob.strip()
    if stripped[:1] in '[{':
        token = extract_token_from_cookie_json(stripped)
        if token:
            return token
    if 'new_bbs_serviceToken' in stripped:
        token = clean_token(stripped)
        if token:
            return token
    for line in stripped.splitlines():
        token = clean_token(line)
        if valid_token(token):
            return token
    return clean_token(stripped)


def token_reject_reason(value):
    """Explain, without revealing the value, why valid_token() rejects a token."""
    if not isinstance(value, str) or len(value) == 0:
        return 'leer / empty'
    if len(value) > 8192:
        return 'zu lang / too long'
    if value in {'N/A', '1', '2', '3', '4'}:
        return f'Platzhalter / placeholder ({value!r})'
    bad = []
    for char in sorted(set(value)):
        if 32 < ord(char) < 127 and char not in ';,"\\':
            continue
        if char == ' ':
            bad.append('SPACE')
        elif char == '\t':
            bad.append('TAB')
        elif ord(char) < 32 or ord(char) == 127:
            bad.append(f'CTRL-0x{ord(char):02X}')
        elif ord(char) > 127:
            bad.append(f'NON-ASCII-U+{ord(char):04X}')
        else:
            bad.append(repr(char))
    if bad:
        return 'unerlaubte Zeichen / illegal chars: ' + ', '.join(bad)
    return 'unbekannt / unknown'


def display_deadline(value):
    """The old API returns month/day without a year or a timezone."""
    if isinstance(value, str):
        try:
            match = re.fullmatch(r'(\d{1,2})/(\d{1,2})(?:/(\d{4}))?(?: (\d{1,2}):(\d{2}))?', value, re.ASCII)
            if not match:
                return text('deadline_unknown')
            month, day = int(match[1]), int(match[2])
            year = int(match[3]) if match[3] else None
            hour, minute = (int(match[4]), int(match[5])) if match[4] else (0, 0)
            datetime(year or 2000, month, day, hour, minute)
            result = text('deadline', day=day, month=month, month_name=_MONTHS_EN[month - 1])
            if year:
                result = text('deadline_year', date=result, year=year)
            if match[4]:
                result = text('deadline_time', date=result, hour=hour, minute=minute)
            return result
        except (ValueError, TypeError):
            pass
    return text('deadline_unknown')


def parse_status(payload):
    if not isinstance(payload, dict):
        return Outcome('error', text('bad_status'))
    if type(payload.get('code')) is not int:
        return Outcome('error', text('bad_status'))
    if payload.get('code') == 100004:
        return Outcome('expired', text('expired'))
    if payload.get('code') != 0 or not isinstance(payload.get('data'), dict):
        return Outcome('error', text('status_failed'))
    data = payload['data']
    if type(data.get('is_pass')) is not int:
        return Outcome('error', text('unknown_status'))
    deadline = display_deadline(data.get('deadline_format'))
    if data.get('is_pass') == 1:
        return Outcome('approved', text('already_approved', deadline=deadline))
    if data.get('is_pass') == 4:
        state = data.get('button_state')
        if type(state) is not int:
            return Outcome('error', text('unknown_status'))
        if state == 1:
            return Outcome('ready', text('ready'))
        if state == 2:
            return Outcome('blocked', text('blocked_status', deadline=deadline))
        if state == 3:
            return Outcome('young', text('young'))
    return Outcome('error', text('unknown_status'))


def parse_application(payload):
    if not isinstance(payload, dict):
        return Outcome('uncertain', text('bad_application'))
    code = payload.get('code')
    if type(code) is not int:
        return Outcome('uncertain', text('bad_application'))
    if code == 100004:
        return Outcome('expired', text('application_expired'))
    if code == 100001:
        if payload.get('msg') == 'need login':
            return Outcome('expired', text('expired'))
        return Outcome('parameters', text('parameters'))
    if code == 100002:
        return Outcome('csrf', text('csrf'))
    if code == 100003:
        return Outcome('verify', text('verify'))
    data = payload.get('data')
    if code == 0 and isinstance(data, dict):
        result = data.get('apply_result')
        if type(result) is not int:
            return Outcome('uncertain', text('unknown_application'))
        if result == 1:
            return Outcome('approved', text('approved'))
        if result == 3:
            return Outcome('quota', text('quota', deadline=display_deadline(data.get('deadline_format'))))
        if result in (2, 4):
            return Outcome('blocked', text('blocked', deadline=display_deadline(data.get('deadline_format'))))
        if result in (5, 7):
            return Outcome('deferred', text('deferred'))
        if result == 6:
            return Outcome('cooldown', text('wait_minute'))
    return Outcome('uncertain', text('unknown_application'))


def parse_identity(payload):
    """Official web UI uses userId after recursively camel-casing /user/data."""
    if not isinstance(payload, dict) or type(payload.get('code')) is not int or payload['code'] != 0:
        return Outcome('error', text('identity_failed'))
    data = payload.get('data')
    if not isinstance(data, dict):
        return Outcome('error', text('identity_failed'))
    identifiers = []
    for key in ('user_id', 'userId'):
        if key not in data:
            continue
        value = data[key]
        if type(value) not in (int, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', str(value), re.ASCII):
            return Outcome('error', text('identity_failed'))
        if str(value) in {'0', '-1', 'null', 'undefined'}:
            return Outcome('error', text('identity_failed'))
        identifiers.append(str(value))
    if not identifiers or len(set(identifiers)) != 1:
        return Outcome('error', text('identity_failed'))
    return Outcome('identity', text('ready'), account_id=identifiers[0])


def connection_never_made(exc):
    """True when the error proves no bytes of the request reached the server."""
    try:
        from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
    except ImportError:
        return False
    pending, seen = [exc], 0
    while pending and seen < 12:
        current = pending.pop()
        seen += 1
        if isinstance(current, (ConnectTimeoutError, NewConnectionError)):
            return True
        pending.extend(item for item in (current.__cause__, current.__context__, *current.args)
                       if isinstance(item, BaseException))
    return False


def bind_identity(client, credential):
    account_id = client.identify(credential)
    return Credential(credential.token, credential.device_id, account_id)


def retry_after_timestamp(value, now):
    if not isinstance(value, str) or len(value) > 128:
        return None
    try:
        value = value.strip()
        if re.fullmatch(r'[0-9]{1,9}', value, re.ASCII):
            result = now + int(value)
        else:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is None:
                return None
            result = stamp.timestamp()
        if math.isfinite(result) and now <= result <= now + 366 * 86400:
            return result
    except (ValueError, TypeError, OverflowError):
        pass
    return None


# ---------------------------------------------------------------------------
# Lokaler Zustand: Instanz-Sperre und 1-Anfrage-pro-Tag-Buch
# ---------------------------------------------------------------------------

def state_directory():
    base = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state')
    return base / 'XiaomiUnlockTermux'


class InstanceLock:
    """OS-owned lock; released after process death."""
    def __init__(self, path):
        self.path, self.handle = Path(path), None

    def acquire(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.handle = self.path.open('a+b')
            if self.handle.seek(0, 2) == 0:
                self.handle.write(b'0')
                self.handle.flush()
            self.handle.seek(0)
        except OSError:
            if self.handle:
                self.handle.close()
                self.handle = None
            raise UserError(text('storage_failed')) from None
        try:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self
        except OSError:
            if self.handle:
                self.handle.close()
                self.handle = None
            raise UserError(text('already_running')) from None
        except ImportError:
            return self  # Platforms without fcntl: best effort, no hard lock.

    def close(self):
        if self.handle:
            self.handle.close()
            self.handle = None


class AttemptLedger:
    """A local one-request/day policy, not a statement of Xiaomi's server quota."""
    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, timeout=0.5, isolation_level=None)
        try:
            con.execute('CREATE TABLE IF NOT EXISTS attempts (account TEXT, day TEXT, started REAL, outcome TEXT, PRIMARY KEY(account, day))')
            con.execute('CREATE TABLE IF NOT EXISTS cooldowns (account TEXT PRIMARY KEY, until_ts REAL)')
            return con
        except Exception:
            con.close()
            raise

    @staticmethod
    def key(account_id):
        if not account_id:
            raise UserError(text('identity_failed'))
        return hashlib.sha256(('xiaomi-community-v1:' + account_id).encode('utf-8')).hexdigest()

    @staticmethod
    def day(now):
        return datetime.fromtimestamp(now, BEIJING).strftime('%Y-%m-%d')

    def _check(self, con, key, now, include_attempts=True):
        row = con.execute('SELECT MAX(until_ts) FROM cooldowns WHERE account IN (?,?)',
                          (key, self.key('__service__'))).fetchone()
        if row and row[0] is not None and row[0] > now:
            return Outcome('cooldown', text('local_cooldown'), retry_at=row[0])
        if include_attempts and con.execute('SELECT 1 FROM attempts WHERE account=? AND day=?', (key, self.day(now))).fetchone():
            return Outcome('local_limit', text('local_limit'))
        return None

    def check(self, account_id, now, include_attempts=True):
        try:
            with closing(self._connect()) as con:
                return self._check(con, self.key(account_id), now, include_attempts=include_attempts)
        except (OSError, sqlite3.Error):
            raise UserError(text('storage_failed')) from None

    def reserve(self, account_id, now, target=None):
        target = now if target is None else target
        try:
            with closing(self._connect()) as con:
                con.execute('BEGIN IMMEDIATE')
                key = self.key(account_id)
                result = self._check(con, key, now, include_attempts=False)
                if result is None:
                    result = self._check(con, key, target)
                if result is None:
                    con.execute('INSERT INTO attempts VALUES (?,?,?,?)', (key, self.day(target), now, 'pending'))
                con.commit()
                return result
        except (OSError, sqlite3.Error):
            raise UserError(text('storage_failed')) from None

    def release(self, account_id, target, started):
        """Release only this process's reservation, and only before dispatch."""
        try:
            with closing(self._connect()) as con:
                con.execute('DELETE FROM attempts WHERE account=? AND day=? AND started=? AND outcome=?',
                            (self.key(account_id), self.day(target), started, 'pending'))
        except (OSError, sqlite3.Error):
            raise UserError(text('storage_failed')) from None

    def remember(self, account_id, outcome, now):
        try:
            with closing(self._connect()) as con:
                con.execute('BEGIN IMMEDIATE')
                key = self.key(account_id)
                con.execute("UPDATE attempts SET outcome=? WHERE account=? AND outcome='pending' AND day IN (?,?)",
                            (outcome.kind, key, self.day(now), self.day(now + 1)))
                if outcome.retry_at is not None and outcome.retry_at > now:
                    con.execute('INSERT INTO cooldowns VALUES (?,?) ON CONFLICT(account) DO UPDATE SET until_ts=MAX(until_ts,excluded.until_ts)',
                                (key, outcome.retry_at))
                con.commit()
        except (OSError, sqlite3.Error):
            raise UserError(text('storage_failed')) from None


# ---------------------------------------------------------------------------
# HTTP-Client zu Xiaomi
# ---------------------------------------------------------------------------

class MiClient:
    """One connection pool, no retries or redirects, and no credential logging."""

    def __init__(self, http=None, ledger=None, now=time.time, trace=None, dry_run=False):
        if http is None:
            import urllib3
            http = urllib3.PoolManager(
                maxsize=1, retries=False,
                timeout=urllib3.Timeout(connect=3, read=8),
            )
        self.http = http
        self.ledger, self.now, self.trace = ledger, now, trace
        self.dry_run = dry_run
        self._prepared = None
        self._lead = 0.0

    def close(self):
        try:
            self.discard_prepared()
        finally:
            self.http.clear()

    def _http_round_trip(self, credential, samples, cancel, deadline):
        import urllib3
        durations = []
        for _ in range(samples):
            if durations and cancel is not None and cancel.wait(LATENCY_PAUSE_SECONDS):
                return None
            remaining = deadline - self.now()
            if remaining <= 0 or (cancel is not None and cancel.is_set()):
                return None
            started = time.monotonic()
            result = self.request('GET', '/user/bl-switch/state', credential, cancel=cancel,
                                  timeout=urllib3.Timeout(total=min(2, remaining), connect=1, read=1))
            if self.now() >= deadline or result.kind not in {'ready', 'blocked', 'young', 'approved'}:
                return None
            durations.append(time.monotonic() - started)
        measured = sorted(durations[1:])
        return measured[len(measured) // 2] if measured else None

    def _tcp_round_trip(self, samples, cancel, deadline, address=None):
        import socket
        if self.now() >= deadline or (cancel is not None and cancel.is_set()):
            return None
        try:
            host = urlparse(API_BASE).hostname
            family, kind, proto, _, sockaddr = socket.getaddrinfo(
                host, 443, type=socket.SOCK_STREAM)[0] if address is None else address
        except (OSError, IndexError):
            return None
        durations = []
        for index in range(samples):
            if index and cancel is not None and cancel.wait(LATENCY_PAUSE_SECONDS):
                return None
            remaining = deadline - self.now()
            if remaining <= 0 or (cancel is not None and cancel.is_set()):
                return None
            started = time.monotonic()
            try:
                with socket.socket(family, kind, proto) as sock:
                    sock.settimeout(min(1.0, remaining))
                    sock.connect(sockaddr)
            except OSError:
                continue
            durations.append(time.monotonic() - started)
        if len(durations) < 3:
            return None
        durations.sort()
        return durations[len(durations) // 2]

    def measure_latency(self, credential, samples=LATENCY_SAMPLES, cancel=None):
        deadline = self.now() + LATENCY_BUDGET_SECONDS
        http = self._http_round_trip(credential, 3, cancel, deadline)
        if http is None:
            return 0.0
        tcp = self._tcp_round_trip(samples, cancel, deadline)
        if self.now() >= deadline or (cancel is not None and cancel.is_set()):
            return 0.0
        rtt = http if tcp is None else min(tcp, http)
        if self.trace is not None:
            self.trace({'operation': 'latency', 'http_ms': round(http * 1000),
                        'tcp_ms': None if tcp is None else round(tcp * 1000)})
        return min(rtt / 2, MAX_LEAD_SECONDS)

    def prepare_application(self, credential, target, cancel=None, lead=0.0):
        self.discard_prepared()
        self._lead = min(max(lead, 0.0), MAX_LEAD_SECONDS)
        if not valid_token(credential.token):
            return Outcome('expired', text('no_session'))
        started = self.now()
        if self.ledger is not None:
            guard = self.ledger.reserve(credential.account_id, started, target=target)
            if guard:
                return guard
        self._prepared = (credential, target, started, cancel)
        return None

    def discard_prepared(self):
        if self._prepared is not None:
            credential, target, started, _ = self._prepared
            if self.ledger is not None:
                self.ledger.release(credential.account_id, target, started)
            self._prepared = None

    def request(self, method, path, credential, decoder=None, deadline=None,
                prepared=None, cancel=None, timeout=None):
        if not valid_token(credential.token):
            return Outcome('expired', text('no_session'))
        if self.ledger is not None and prepared is None:
            guard = self.ledger.check('__service__', self.now())
            if guard:
                return guard
        headers = {
            'Cookie': f'new_bbs_serviceToken={credential.token};versionCode=500411;versionName=5.4.11;deviceId={credential.device_id};',
            'Accept': 'application/json',
            'User-Agent': 'okhttp/4.12.0',
        }
        body = None
        if method == 'POST':
            headers['Content-Type'] = 'application/json; charset=utf-8'
            body = b'{"is_retry":true}'
        response = None
        started = time.monotonic()
        diagnostic = {'operation': 'identity' if path == '/user/data' else ('apply' if method == 'POST' else 'status')}
        try:
            if prepared is not None:
                _, target, _, cancel = prepared
                if cancel is not None and cancel.is_set():
                    return Outcome('cancelled', text('schedule_cancelled'))
                if self.now() < target - self._lead:
                    return Outcome('error', text('prepare_early'))
            if method == 'POST' and deadline is not None and self.now() >= deadline:
                return Outcome('finished', text('late'))
            if cancel is not None and cancel.is_set():
                return Outcome('cancelled', text('schedule_cancelled'))
            if prepared is not None:
                diagnostic['dispatch_lateness_ms'] = round((self.now() - target) * 1000)
                self._prepared = None
            if timeout is None and method == 'POST':
                import urllib3
                timeout = urllib3.Timeout(connect=POST_CONNECT_SECONDS, read=8)
            extra = {} if timeout is None else {'timeout': timeout}
            response = self.http.request(method, API_BASE + path, headers=headers,
                                         body=body, retries=False, redirect=False, **extra)
            diagnostic['http_status'] = response.status
            retry_at = retry_after_timestamp(getattr(response, 'headers', {}).get('Retry-After'), self.now())
            if response.status == 429 or (response.status == 503 and retry_at is not None):
                result = Outcome('cooldown', text('rate_limit'), retry_at=retry_at or self.now() + 60)
                if self.ledger is not None:
                    try:
                        self.ledger.remember('__service__', result, self.now())
                    except UserError:
                        return Outcome('cooldown', text('cooldown_record_failed'), retry_at=result.retry_at)
                return result
            if response.status == 403:
                return Outcome('forbidden', text('forbidden'))
            if response.status != 200:
                if method == 'POST':
                    return Outcome('uncertain', text('http_uncertain', status=response.status))
                return Outcome('error', text('http_error', status=response.status))
            payload = json.loads(response.data.decode('utf-8'))
            if isinstance(payload, dict):
                if type(payload.get('code')) is int:
                    diagnostic['code'] = payload['code']
                if isinstance(payload.get('msg'), str) and payload['msg']:
                    diagnostic['msg'] = payload['msg'][:120]
                data = payload.get('data')
                if isinstance(data, dict):
                    for key in ('is_pass', 'button_state', 'apply_result'):
                        if type(data.get(key)) is int:
                            diagnostic[key] = data[key]
            result = (decoder or (parse_status if method == 'GET' else parse_application))(payload)
            diagnostic['outcome'] = result.kind
            if result.kind == 'cooldown' and result.retry_at is None:
                result = Outcome(result.kind, result.message, retry_at=max(self.now() + 60, retry_at or 0))
            return result
        except UserError:
            if method == 'POST':
                return Outcome('uncertain', text('record_uncertain'))
            raise
        except Exception as exc:
            if method == 'POST':
                if connection_never_made(exc):
                    return Outcome('connect_failed', text('connect_failed'))
                return Outcome('uncertain', text('network_uncertain'))
            return Outcome('error', text('network_status'))
        finally:
            if response is not None:
                response.release_conn()
            if self.trace is not None:
                diagnostic['elapsed_ms'] = round((time.monotonic() - started) * 1000)
                self.trace(diagnostic)

    def status(self, credential, cancel=None):
        if self.ledger is not None and credential.account_id:
            guard = self.ledger.check(credential.account_id, self.now(), include_attempts=False)
            if guard:
                return guard
        return self.request('GET', '/user/bl-switch/state', credential, cancel=cancel)

    def identify(self, credential):
        result = self.request('GET', '/user/data', credential, decoder=parse_identity)
        if result.kind != 'identity':
            raise UserError(result.message)
        return result.account_id

    def apply(self, credential, deadline=None):
        if self.dry_run:
            # Testlauf: kein echter POST und keine Buchung, aber dieselbe
            # Zeit-Schutzprüfung wie im Ernstfall, damit ein Timing-Problem
            # (z. B. 'prepare_early') auch im Test sichtbar würde.
            prepared = self._prepared
            try:
                if prepared is not None and self.now() < prepared[1] - self._lead:
                    return Outcome('error', text('prepare_early'))
                return Outcome('finished', text('dry_run_done'))
            finally:
                self.discard_prepared()
        prepared = self._prepared
        if prepared is not None and prepared[0] != credential:
            self.discard_prepared()
            return Outcome('account_changed', text('account_changed'))
        if prepared is not None:
            deadline = min(deadline if deadline is not None else float('inf'),
                           prepared[1] + WINDOW_SECONDS)
        if deadline is not None and self.now() >= deadline:
            self.discard_prepared()
            return Outcome('finished', text('late'))
        reservation = (prepared[1], prepared[2]) if prepared is not None else None
        if self.ledger is not None and prepared is None:
            started = self.now()
            guard = self.ledger.reserve(credential.account_id, started)
            if guard:
                return guard
            reservation = (started, started)
        if deadline is not None and self.now() >= deadline:
            result = Outcome('finished', text('late'))
            if prepared is not None:
                self.discard_prepared()
                return result
            if self.ledger is not None:
                self.ledger.remember(credential.account_id, result, self.now())
            return result
        try:
            result = self.request('POST', '/apply/bl-auth', credential, deadline=deadline, prepared=prepared)
            unsent = prepared is not None and self._prepared is not None
        finally:
            self.discard_prepared()
        if unsent:
            return result
        if result.kind == 'connect_failed':
            if self.ledger is not None and reservation is not None:
                try:
                    self.ledger.release(credential.account_id, *reservation)
                except UserError:
                    pass
            return result
        cancelled = prepared is not None and prepared[3] is not None and prepared[3].is_set()
        if result.kind in {'verify', 'uncertain'} and not cancelled:
            try:
                status = self.status(credential, cancel=prepared[3] if prepared is not None else None)
            except UserError:
                status = None
            if status is not None and status.kind == 'approved':
                result = status
            elif result.kind == 'verify':
                result = Outcome('uncertain', text('approval_uncertain'))
        elif result.kind == 'verify':
            result = Outcome('uncertain', text('approval_uncertain'))
        if self.ledger is not None:
            try:
                self.ledger.remember(credential.account_id, result, self.now())
            except UserError:
                return Outcome(result.kind, text('record_warning', result=result.message), retry_at=result.retry_at)
        return result


# ---------------------------------------------------------------------------
# Aggressiver paralleler Burst um Mitternacht
# ---------------------------------------------------------------------------

def parse_http_date(value):
    """Parse an HTTP 'Date' header into a POSIX timestamp (seconds), or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.timestamp()
    except (OverflowError, ValueError, OSError):
        return None


def _signed_ms(seconds):
    return f'{round(seconds * 1000):+d}'


class _BurstResult:
    """Thread-safe collector: counts outcomes and keeps the most important one."""
    def __init__(self):
        self._lock = threading.Lock()
        self.outcome = None
        self.count = 0
        self.by_kind = {}

    def record(self, outcome):
        with self._lock:
            self.count += 1
            self.by_kind[outcome.kind] = self.by_kind.get(outcome.kind, 0) + 1
            if (self.outcome is None or BURST_PRIORITY.get(outcome.kind, 0)
                    > BURST_PRIORITY.get(self.outcome.kind, 0)):
                self.outcome = outcome

    def describe(self):
        items = sorted(self.by_kind.items(), key=lambda kv: (-kv[1], kv[0]))
        return ', '.join(f'{kind}\u00d7{n}' for kind, n in items) or '—'


class BurstSender:
    """A pool of parallel HTTPS connections that fire POST /apply/bl-auth.

    Deliberately separate from MiClient: MiClient keeps the careful single
    request path (ledger reservation, no replay on an uncertain result). The
    burst opens many connections and hammers the apply endpoint across a short
    window around midnight; the local one-per-day ledger entry is handled by the
    caller, once for the whole burst, not per request.
    """
    def __init__(self, credential, workers):
        import urllib3
        parsed = urlparse(API_BASE)
        self.host = parsed.hostname
        self.base_path = parsed.path
        self.pool = urllib3.HTTPSConnectionPool(
            self.host, parsed.port or 443,
            maxsize=max(workers + 2, 4), block=False, retries=False,
            timeout=urllib3.Timeout(connect=POST_CONNECT_SECONDS, read=BURST_READ_SECONDS),
        )
        cookie = (f'new_bbs_serviceToken={credential.token};'
                  'versionCode=500411;versionName=5.4.11;'
                  f'deviceId={credential.device_id};')
        self.get_headers = {'Cookie': cookie, 'Accept': 'application/json',
                            'User-Agent': 'okhttp/4.12.0'}
        self.post_headers = dict(self.get_headers)
        self.post_headers['Content-Type'] = 'application/json; charset=utf-8'
        self.body = b'{"is_retry":true}'

    def warm(self):
        """Open one pooled connection; return the server 'Date' header, if any."""
        try:
            response = self.pool.urlopen(
                'GET', self.base_path + '/user/bl-switch/state',
                headers=self.get_headers, redirect=False, retries=False,
                preload_content=True)
            date = response.headers.get('Date')
            response.release_conn()
            return date
        except Exception:
            return None

    def send_once(self):
        """Fire one apply POST. Returns (Outcome, date_header_or_None)."""
        try:
            response = self.pool.urlopen(
                'POST', self.base_path + '/apply/bl-auth',
                headers=self.post_headers, body=self.body,
                redirect=False, retries=False, preload_content=True)
            status = response.status
            date = response.headers.get('Date')
            retry_at = retry_after_timestamp(response.headers.get('Retry-After'), time.time())
            try:
                if status == 429 or (status == 503 and retry_at is not None):
                    return (Outcome('cooldown', text('rate_limit'),
                                    retry_at=retry_at or time.time() + 60), date)
                if status == 403:
                    return Outcome('forbidden', text('forbidden')), date
                if status != 200:
                    return Outcome('uncertain', text('http_uncertain', status=status)), date
                payload = json.loads(response.data.decode('utf-8'))
                return parse_application(payload), date
            finally:
                response.release_conn()
        except Exception as exc:
            if connection_never_made(exc):
                return Outcome('connect_failed', text('connect_failed')), None
            return Outcome('uncertain', text('network_uncertain')), None

    def close(self):
        try:
            self.pool.close()
        except Exception:
            pass


def _measure_server_offset(sender, clock, cancel, workers, logger):
    """Open `workers` connections in parallel and estimate (server - our clock).

    The HTTP Date header has one-second resolution, so a single reading is only
    good to ~1 s. We sample several, take the median, and add 0.5 s to undo the
    server truncating its clock down to the whole second (a perfectly synced
    server then reads ~0). Sub-second residual is covered by the burst window,
    so only a clearly resolvable offset (>= BURST_OFFSET_MIN) is applied.
    Returns (applied_seconds, measured_seconds_or_None).
    """
    samples = []
    lock = threading.Lock()

    def one():
        start = clock.now()
        date = sender.warm()
        end = clock.now()
        epoch = parse_http_date(date)
        if epoch is not None:
            with lock:
                samples.append(epoch - (start + end) / 2.0)

    threads = [threading.Thread(target=one, daemon=True) for _ in range(max(workers, 1))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=6.0)
    if not samples:
        return 0.0, None
    samples.sort()
    measured = samples[len(samples) // 2] + 0.5
    applied = measured if abs(measured) >= BURST_OFFSET_MIN else 0.0
    if logger is not None:
        logger({'op': 'server_offset', 'measured_ms': round(measured * 1000),
                'applied_ms': round(applied * 1000), 'samples': len(samples)})
    return applied, measured


def _measure_server_boundary(sender, clock, cancel, seconds, gap):
    """Rapidly sample the server 'Date' header and locate the exact local
    moments its whole second ticks over, to pin (server - local) to within the
    sampling gap. Only works where responses are far faster than one second
    (i.e. a VPS near the server); otherwise too few transitions are seen.

    Returns (offset_seconds, jitter_seconds, transitions) or (None, None, 0).
    """
    samples = []  # (local_receive_time, server_whole_second)
    end = clock.now() + seconds
    while clock.now() < end and not cancel.is_set():
        before = clock.now()
        date = sender.warm()
        after = clock.now()
        epoch = parse_http_date(date)
        if epoch is not None:
            samples.append(((before + after) / 2.0, epoch))
        if gap and cancel.wait(gap):
            break
    offsets = []
    for (t0, s0), (t1, s1) in zip(samples, samples[1:]):
        if s1 == s0 + 1:  # the server's second ticked over between t0 and t1
            offsets.append(s1 - (t0 + t1) / 2.0)
    if not offsets:
        return None, None, 0
    offsets.sort()
    median = offsets[len(offsets) // 2]
    jitter = offsets[-1] - offsets[0] if len(offsets) > 1 else 0.0
    return median, jitter, len(offsets)


def dispatch_burst(sender, clock, target, cancel, emit, logger,
                   workers, lead, pre_ms, post_ms, send=True, precise=False):
    """Prewarm, align to the server clock, then fire a parallel burst.

    Returns (Outcome, requests_sent). With send=False (dry run) it walks the
    whole timing path and the server-clock measurement but sends no apply POST.
    With precise=True it first pins the server clock to ~tens of ms by sampling
    the second boundary (useful only on a low-latency host).
    """
    precise_offset = None
    if precise:
        if not clock.wait_until(target - PRECISE_SAMPLE_LEAD, cancel):
            return Outcome('cancelled', text('schedule_cancelled')), 0
        emit('log', text('precise_sampling'))
        off, jitter, transitions = _measure_server_boundary(
            sender, clock, cancel, PRECISE_SAMPLE_SECONDS, PRECISE_SAMPLE_GAP)
        if cancel.is_set():
            return Outcome('cancelled', text('schedule_cancelled')), 0
        if off is not None and jitter is not None and jitter <= PRECISE_MAX_JITTER:
            precise_offset = off
            emit('log', text('server_clock_precise', ms=_signed_ms(off),
                             jit=round(jitter * 1000), n=transitions))
            if logger is not None:
                logger({'op': 'server_boundary', 'offset_ms': round(off * 1000),
                        'jitter_ms': round(jitter * 1000), 'transitions': transitions})
        else:
            emit('log', text('precise_failed'))
            if logger is not None:
                logger({'op': 'server_boundary', 'offset_ms': None,
                        'jitter_ms': None if jitter is None else round(jitter * 1000),
                        'transitions': transitions})
    if not clock.wait_until(target - BURST_PREWARM_LEAD, cancel):
        return Outcome('cancelled', text('schedule_cancelled')), 0
    emit('log', text('burst_prewarm', workers=workers))
    applied, measured = _measure_server_offset(sender, clock, cancel, workers, logger)
    if cancel.is_set():
        return Outcome('cancelled', text('schedule_cancelled')), 0
    if precise_offset is not None:
        # Precise measurement wins over the coarse one, regardless of threshold.
        applied, measured = precise_offset, precise_offset
    elif measured is None:
        emit('log', text('server_clock_none'))
    else:
        emit('log', text('server_clock', ms=_signed_ms(measured)))
        emit('log', text('server_clock_shift', ms=_signed_ms(applied)) if applied
             else text('server_clock_small'))
    center = target - applied
    lead = min(max(lead, 0.0), MAX_LEAD_SECONDS)
    fire = center - lead - pre_ms / 1000.0
    deadline = center + post_ms / 1000.0
    # Worker-Starts über das Fenster staffeln (aber höchstens über die halbe
    # Fensterbreite), damit die Anfragen zu verschiedenen Zeiten rund um den
    # unsicheren Reset ankommen, statt alle denselben Moment zu treffen.
    spread = min(BURST_SPREAD_MS / 1000.0, max(0.0, (deadline - fire) * 0.5))
    step = spread / max(workers - 1, 1)
    if logger is not None:
        logger({'op': 'burst_plan', 'center_offset_ms': round((center - target) * 1000),
                'fire_in_s': round(fire - clock.now(), 3),
                'window_ms': round((deadline - fire) * 1000), 'workers': workers,
                'spread_ms': round(spread * 1000), 'read_s': BURST_READ_SECONDS,
                'lead_ms': round(lead * 1000), 'send': bool(send)})
    if clock.now() >= deadline:
        return Outcome('finished', text('late')), 0
    if not send:
        if not clock.wait_until(fire, cancel):
            return Outcome('cancelled', text('schedule_cancelled')), 0
        return Outcome('finished', text('dry_run_done')), 0

    emit('log', text('burst_fire'))
    result = _BurstResult()
    stop_all = threading.Event()

    def worker(index):
        if not clock.wait_until(fire + index * step, cancel):
            return
        while not stop_all.is_set() and not cancel.is_set() and clock.now() < deadline:
            outcome, _date = sender.send_once()
            result.record(outcome)
            if logger is not None:
                logger({'op': 'burst_send', 'worker': index, 'kind': outcome.kind,
                        't_ms': round((clock.now() - center) * 1000)})
            # Ein Erfolg stoppt den Burst sofort. Jedes andere definitive
            # Ergebnis zählt erst AB dem Reset (center) – davor ist z. B.
            # 'quota' nur das noch volle Kontingent des Vortags, und ein
            # vorzeitiger Stopp würde das Öffnungsfenster verpassen.
            if outcome.kind == 'approved':
                stop_all.set()
                break
            if clock.now() >= center and outcome.kind in BURST_STOP_ALL:
                stop_all.set()
                break
            if outcome.kind == 'cooldown':
                break  # this connection is rate-limited; stop hammering it

    threads = [threading.Thread(target=worker, args=(i,), daemon=True, name=f'burst-{i}')
               for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=max(1.0, deadline - clock.now() + 5.0))

    emit('log', text('burst_summary', sent=result.count, kinds=result.describe()))
    if logger is not None:
        logger({'op': 'burst_done', 'sent': result.count, 'by_kind': result.by_kind,
                'best': result.outcome.kind if result.outcome is not None else None})
    if result.outcome is not None:
        return result.outcome, result.count
    if cancel.is_set():
        return Outcome('cancelled', text('schedule_cancelled')), result.count
    return Outcome('finished', text('late')), result.count


# ---------------------------------------------------------------------------
# Uhr / NTP
# ---------------------------------------------------------------------------

def _finite_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


class SyncedClock:
    def __init__(self, timestamp, monotonic=time.monotonic):
        self.monotonic = monotonic
        self._reference = (timestamp, monotonic())

    @property
    def timestamp(self):
        return self._reference[0]

    @property
    def anchor(self):
        return self._reference[1]

    def now(self):
        timestamp, anchor = self._reference
        return timestamp + self.monotonic() - anchor

    def wait_until(self, target, cancel):
        while not cancel.is_set():
            remaining = target - self.now()
            if remaining <= 0:
                return True
            if remaining > SPIN_SECONDS:
                cancel.wait(min(remaining - SPIN_SECONDS, 1.0))
        return False

    def reanchor(self, other, max_change=2.0):
        anchor = self.monotonic()
        timestamp, previous_anchor = self._reference
        corrected = other.now()
        if (not _finite_number(corrected) or corrected < 0
                or not _finite_number(max_change) or max_change < 0):
            raise UserError(text('clock_changed'))
        change = corrected - (timestamp + anchor - previous_anchor)
        if not math.isfinite(change) or abs(change) > max_change:
            raise UserError(text('clock_changed'))
        self._reference = (corrected, anchor)
        return change


def synchronize_clock(cancel):
    import ntplib
    client = ntplib.NTPClient()
    samples = []
    for server in ('time.google.com', 'time.cloudflare.com', 'pool.ntp.org'):
        if cancel.is_set():
            return None
        try:
            response = client.request(server, version=3, timeout=1.5)
            if cancel.is_set():
                return None
            leap, stratum = response.leap, response.stratum
            offset, delay = response.offset, response.delay
            if (type(leap) is not int or not 0 <= leap <= 2
                    or type(stratum) is not int or not 1 <= stratum <= 15
                    or not _finite_number(offset) or not _finite_number(delay)
                    or not 0 <= delay <= 1.0):
                continue
            wall = time.time()
            anchor = time.monotonic()
            if not _finite_number(wall) or not _finite_number(anchor):
                continue
            corrected = wall + offset
            if not _finite_number(corrected) or corrected < 0:
                continue
            samples.append((corrected, anchor, delay))
        except Exception:
            continue
    if cancel.is_set():
        return None
    common_anchor = time.monotonic()
    projected = sorted((utc + common_anchor - anchor, delay)
                       for utc, anchor, delay in samples)
    clusters = []
    for index, (utc, _) in enumerate(projected):
        cluster = [sample for sample in projected[index:] if sample[0] - utc <= .250]
        if len(cluster) >= 2:
            clusters.append(cluster)
    if not clusters:
        raise UserError(text('ntp_error'))
    cluster = max(clusters, key=lambda group: (len(group), -min(item[1] for item in group)))
    timestamp, _ = min(cluster, key=lambda item: item[1])
    result = SyncedClock(timestamp, monotonic=time.monotonic)
    result._reference = (timestamp, common_anchor)
    return result


def next_midnight(timestamp):
    now = datetime.fromtimestamp(timestamp, BEIJING)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _sleep_until_wall(epoch, cancel, now_fn=time.time):
    """Interruptible sleep until a wall-clock epoch. Returns True if the moment
    was reached, False if cancelled first. Uses the system clock (good enough
    for the coarse day-to-day scheduling; the precise midnight timing is done
    later by the synced clock)."""
    while True:
        remaining = epoch - now_fn()
        if remaining <= 0:
            return not cancel.is_set()
        if cancel.wait(min(remaining, 30.0)):
            return False


def daily_loop(acquire, run_night, cancel, emit, logit,
               *, now_fn=time.time, sleep_until=_sleep_until_wall,
               pre_seconds=DAILY_PRE_SECONDS, max_nights=None):
    """Run one attempt per Beijing midnight until it is approved or cancelled.

    acquire()            -> token string ('' / falsy when none or invalid)
    run_night(token, tgt) -> outcome-kind string ('approved' on success)

    The token is fetched via acquire() only once we are close to each night, so
    a freshly dropped-in export is used (tokens expire fast). A night with no
    valid token is skipped. Returns the final outcome kind.
    """
    nights = 0
    last = 'pending'
    while not cancel.is_set():
        target = next_midnight(now_fn())
        emit('info', text('daily_waiting', local=fmt_local(target)))
        logit({'op': 'daily_wait', 'target': round(target),
               'wake_in_s': round(target - pre_seconds - now_fn())})
        if not sleep_until(target - pre_seconds, cancel):
            return 'cancelled'
        token = acquire()
        if token:
            nights += 1
            emit('info', text('daily_night', night=nights, local=fmt_local(target)))
            last = run_night(token, target)
            logit({'op': 'daily_result', 'night': nights, 'kind': last})
            if last == 'approved':
                emit('info', text('daily_success', night=nights))
                return last
            emit('hint', text('daily_retry', kind=last))
            if max_nights is not None and nights >= max_nights:
                return last
        else:
            emit('hint', text('daily_no_token'))
            logit({'op': 'daily_skip', 'reason': 'no_token', 'target': round(target)})
            last = 'expired'
        # Make sure we are past this midnight before recomputing the next one,
        # so the loop advances to the following day instead of re-firing tonight.
        if not sleep_until(target + 60, cancel):
            return 'cancelled'
    return last


# ---------------------------------------------------------------------------
# Kernablauf: Resync + Latenz + Statusprüfung, dann entweder ein einzelner,
# vorbereiteter POST ohne Replay – oder (bei dispatch=) der parallele Burst.
# ---------------------------------------------------------------------------

def run_batch(client, credential, clock, target, count, cancel, emit,
              resynchronize=None, lead=None, dispatch=None):
    if type(count) is not int or not 1 <= count <= MAX_ATTEMPTS:
        raise ValueError(render(text('choose_count')))
    if resynchronize is not None:
        if not clock.wait_until(target - 90, cancel):
            return Outcome('cancelled', text('schedule_cancelled'))
        if clock.now() >= target - PREFLIGHT_SECONDS - 5:
            return Outcome('error', text('clock_changed'))
        emit('log', text('clock_recheck'))
        try:
            corrected = resynchronize(cancel)
            if cancel.is_set():
                return Outcome('cancelled', text('schedule_cancelled'))
            if corrected is None:
                return Outcome('error', text('ntp_error'))
            change = clock.reanchor(corrected)
        except UserError as exc:
            return Outcome('error', exc.text)
        emit('diagnostic', {'operation': 'clock', 'correction_ms': round(change * 1000)})
        if clock.now() >= target - PREFLIGHT_SECONDS - 5:
            return Outcome('error', text('clock_changed'))
    if lead is None:
        if not clock.wait_until(target - LATENCY_LEAD_SECONDS, cancel):
            return Outcome('cancelled', text('schedule_cancelled'))
        measure = getattr(client, 'measure_latency', None)
        if measure is not None and clock.now() + LATENCY_BUDGET_SECONDS < target - PREFLIGHT_SECONDS:
            lead = measure(credential, cancel=cancel)
        if cancel.is_set():
            return Outcome('cancelled', text('schedule_cancelled'))
    if not clock.wait_until(target - PREFLIGHT_SECONDS, cancel):
        return Outcome('cancelled', text('schedule_cancelled'))
    lead = min(max(lead or 0.0, 0.0), MAX_LEAD_SECONDS)
    fire = target - lead
    prepare_by = fire - PREPARE_MARGIN_SECONDS
    if clock.now() >= prepare_by:
        return Outcome('finished', text('prepare_late'))
    emit('log', text('preflight'))
    state = client.status(credential)
    emit('status', state)
    if cancel.is_set():
        return Outcome('cancelled', text('schedule_cancelled'))
    if state.kind != 'ready':
        return state
    if clock.now() >= prepare_by:
        return Outcome('finished', text('prepare_late'))
    emit('diagnostic', {'operation': 'lead', 'lead_ms': round(lead * 1000)})
    emit('log', text('lead', ms=round(lead * 1000)))
    if dispatch is not None:
        # Aggressiver Burst statt des Einzel-Dispatchs: run_batch hat bis hier
        # neu synchronisiert, die Latenz gemessen und den Status als 'ready'
        # bestätigt; den eigentlichen parallelen Beschuss übernimmt der Callback.
        return dispatch(target, lead)
    prepare = getattr(client, 'prepare_application', None)
    if prepare is not None:
        guard = prepare(credential, target, cancel=cancel, lead=lead)
        if guard is not None:
            return guard
    try:
        emit('log', text('prepared'))
        if clock.now() >= prepare_by:
            return Outcome('finished', text('prepare_late'))
        sent = undelivered = 0
        while sent - undelivered < count:
            if not clock.wait_until(fire + (sent - undelivered) * 0.25, cancel):
                return Outcome('cancelled', text('cancelled_count', sent=sent - undelivered))
            if clock.now() >= target + WINDOW_SECONDS:
                break
            if cancel.is_set():
                return Outcome('cancelled', text('cancelled_count', sent=sent - undelivered))
            sent += 1
            emit('progress', (sent - undelivered, count))
            emit('log', text('sending', sent=sent - undelivered, count=count))
            outcome = client.apply(credential, deadline=target + WINDOW_SECONDS)
            emit('log', outcome.message)
            if outcome.kind == 'connect_failed' and undelivered < CONNECT_RETRIES:
                undelivered += 1
                continue
            if outcome.kind != 'rejected':
                return outcome
        if cancel.is_set():
            return Outcome('cancelled', text('cancelled_count', sent=sent - undelivered))
        return Outcome('finished', text('finished', sent=sent - undelivered, count=count))
    finally:
        discard = getattr(client, 'discard_prepared', None)
        if discard is not None:
            discard()


# ---------------------------------------------------------------------------
# Termux / Android: Wake-Lock und Terminalausgabe
# ---------------------------------------------------------------------------

class TermuxWakeLock:
    """Hält das Gerät über termux-wake-lock wach (falls Termux:API vorhanden)."""
    def __init__(self, emit):
        self.emit = emit
        self.active = False

    def __enter__(self):
        if shutil.which('termux-wake-lock'):
            try:
                subprocess.run(['termux-wake-lock'], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                self.active = True
                self.emit('info', text('wakelock_on'))
            except Exception:
                self.active = False
        else:
            self.emit('hint', text('wakelock_hint'))
        return self

    def __exit__(self, *exc):
        if self.active and shutil.which('termux-wake-unlock'):
            try:
                subprocess.run(['termux-wake-unlock'], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except Exception:
                pass
        return False


class Palette:
    def __init__(self, enabled):
        if enabled:
            self.reset = '\033[0m'
            self.dim = '\033[2m'
            self.bold = '\033[1m'
            self.green = '\033[32m'
            self.red = '\033[31m'
            self.yellow = '\033[33m'
            self.blue = '\033[34m'
            self.cyan = '\033[36m'
        else:
            self.reset = self.dim = self.bold = ''
            self.green = self.red = self.yellow = self.blue = self.cyan = ''


_GOOD = {'ready', 'approved', 'identity', 'finished'}
_BAD = {'expired', 'error', 'blocked', 'young', 'quota', 'rejected', 'parameters', 'csrf',
        'forbidden', 'account_changed', 'local_limit', 'local_cooldown', 'cooldown',
        'connect_failed', 'uncertain', 'deferred'}


def make_emitter(palette, verbose):
    """Return an emit(kind, value) that prints engine events to the terminal."""
    def emit(kind, value):
        if kind == 'status':
            msg = render(value.message)
            if value.kind in _GOOD:
                print(f'{palette.green}  [status] {msg}{palette.reset}')
            elif value.kind in _BAD:
                print(f'{palette.red}  [status] {msg}{palette.reset}')
            else:
                print(f'  [status] {msg}')
        elif kind == 'log':
            print(f'{palette.dim}  · {render(value)}{palette.reset}')
        elif kind == 'progress':
            sent, count = value
            print(f'{palette.cyan}  >> {render(text("sending", sent=sent, count=count))}{palette.reset}')
        elif kind == 'info':
            print(f'{palette.blue}  i {render(value)}{palette.reset}')
        elif kind == 'hint':
            print(f'{palette.yellow}  ! {render(value)}{palette.reset}')
        elif kind == 'diagnostic':
            if verbose:
                print(f'{palette.dim}  ~ {json.dumps(value)}{palette.reset}')
        # 'session' is unused on Termux (no browser refresh).
    return emit


# ---------------------------------------------------------------------------
# Token-Beschaffung
# ---------------------------------------------------------------------------

def acquire_token(args, emit):
    # 1) --cookies-json: Cookie-Editor-Export als Datei
    if getattr(args, 'cookies_json', None):
        try:
            blob = Path(args.cookies_json).read_text(encoding='utf-8', errors='replace')
        except OSError:
            blob = ''
        token = extract_token_from_cookie_json(blob) or ''
        if token:
            emit('info', text('token_from_json', path=args.cookies_json))
            return token
        emit('hint', text('json_no_token'))
    # 2) --token (akzeptiert Rohwert, Cookie-String oder JSON-Export)
    if args.token:
        return token_from_blob(args.token)
    # 3) Umgebungsvariable
    env = os.environ.get('XIAOMI_TOKEN')
    if env:
        return token_from_blob(env)
    # 4) Dateien: cookies.json (JSON-Export) oder token.txt (Wert/Cookie-String)
    candidates = []
    if args.token_file:
        candidates.append(Path(args.token_file))
    for base in (Path.cwd(), Path(__file__).resolve().parent):
        candidates.append(base / 'cookies.json')
        candidates.append(base / 'token.txt')
    for path in candidates:
        try:
            if path.is_file():
                token = token_from_blob(path.read_text(encoding='utf-8', errors='replace'))
                if valid_token(token):
                    emit('info', text('token_from_file', path=str(path)))
                    return token
        except OSError:
            continue
    # 5) interaktive Eingabe (eine Zeile: Rohwert oder Cookie-String)
    if sys.stdin and sys.stdin.isatty():
        try:
            return token_from_blob(input(render(text('token_prompt'))))
        except EOFError:
            return ''
    return ''


def acquire_valid_token(args, emit):
    """Fetch, normalise and validate the token in one step.

    Returns (token, reason) with reason one of 'ok' | 'missing' | 'invalid'.
    Applies the same --decode / percent-encoding handling as a single run, so
    the daily loop can re-read a freshly dropped-in export each night.
    """
    token = acquire_token(args, emit)
    if not token:
        return '', 'missing'
    if args.decode:
        token, decoded = maybe_url_decode(token)
        if decoded:
            emit('info', text('token_decoded'))
    elif '%' in token:
        # Likely percent-encoded; the browser sends it verbatim, so we do too.
        emit('hint', text('token_encoded_hint'))
    if not valid_token(token):
        return token, 'invalid'
    if args.verbose:
        preview = (token[:3] + '…' + token[-3:]) if len(token) > 8 else '…'
        emit('diagnostic', {'operation': 'token', 'length': len(token), 'preview': preview})
    return token, 'ok'


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def missing_dependencies():
    return [name for name in DEPENDENCIES if importlib.util.find_spec(name) is None]


def fmt_local(ts):
    return datetime.fromtimestamp(ts).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')


def fmt_beijing(ts):
    return datetime.fromtimestamp(ts, BEIJING).strftime('%Y-%m-%d %H:%M:%S (UTC+8)')


def build_parser():
    p = argparse.ArgumentParser(
        prog='xiaomi_unlock_termux.py',
        description='Xiaomi Bootloader-Unlock-Autorisierung für Termux/Android.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            'Token holen (Android): In einem Browser bei https://new.c.mi.com/global\n'
            'anmelden, dann den Cookie "new_bbs_serviceToken" auslesen (Desktop-Ansicht +\n'
            'Entwicklertools, oder eine Cookie-Erweiterung) und als --token / token.txt /\n'
            'Umgebungsvariable XIAOMI_TOKEN übergeben. Details siehe README.md.'
        ),
    )
    p.add_argument('--token', help='new_bbs_serviceToken (roh oder als Cookie-String).')
    p.add_argument('--token-file', help='Datei, aus der der Token gelesen wird (sonst ./token.txt bzw. ./cookies.json).')
    p.add_argument('--cookies-json', help='Cookie-Editor-/EditThisCookie-Export (JSON-Datei); der Token wird automatisch extrahiert.')
    p.add_argument('--check-only', action='store_true',
                   help='Nur den Kontostatus prüfen und beenden (sendet nichts, plant nichts).')
    p.add_argument('--dry-run', action='store_true',
                   help='Kompletter Zeitablauf bis Mitternacht, aber KEIN echter Request und keine Buchung.')
    p.add_argument('--days', type=int, default=1,
                   help='Für wie viele Tage im Voraus (1 = nächste Mitternacht Peking). Standard: 1.')
    p.add_argument('--daily', action='store_true',
                   help='Täglich-Modus: jede Nacht automatisch erneut versuchen, bis es klappt '
                        '(Token wird vor jeder Nacht neu aus der Datei gelesen). In tmux starten.')
    p.add_argument('--target-in', type=float, default=None, metavar='SEKUNDEN',
                   help='TEST: Zielzeit auf jetzt + N Sekunden setzen statt Mitternacht (am besten mit --dry-run; ~120 empfohlen).')
    p.add_argument('--lead-ms', type=float, default=None,
                   help=f'So viele ms vor Mitternacht senden (0–{int(MAX_LEAD_SECONDS * 1000)}); Standard: automatisch gemessen.')
    p.add_argument('--no-limit', action='store_true',
                   help='Lokales 1-Anfrage-pro-Tag-Limit deaktivieren (auf eigene Verantwortung).')
    p.add_argument('--workers', type=int, default=BURST_WORKERS_DEFAULT, metavar='N',
                   help=f'Aggressiver Burst: so viele parallele Verbindungen um Mitternacht '
                        f'(1 = klassischer Einzelversuch; max. {BURST_WORKERS_MAX}; Standard {BURST_WORKERS_DEFAULT}).')
    p.add_argument('--single', action='store_true',
                   help='Nur EINEN exakt getimten Request senden (wie --workers 1).')
    p.add_argument('--pre-ms', type=float, default=BURST_PRE_MS, metavar='MS',
                   help=f'Burst: so viele ms VOR Mitternacht zu feuern beginnen (Standard {int(BURST_PRE_MS)}).')
    p.add_argument('--post-ms', type=float, default=BURST_POST_MS, metavar='MS',
                   help=f'Burst: so viele ms NACH Mitternacht weiterfeuern (Standard {int(BURST_POST_MS)}).')
    p.add_argument('--precise-clock', dest='precise_clock', action='store_true', default=True,
                   help='Server-Uhr millisekundengenau abtasten (STANDARD: an). Nur mit sehr '
                        'niedriger Latenz wirksam, z. B. VPS nahe Singapur; sonst automatischer '
                        'Rückfall auf die grobe Messung.')
    p.add_argument('--no-precise-clock', dest='precise_clock', action='store_false',
                   help='Präzise Server-Uhr-Messung abschalten (nur die grobe Date-Messung nutzen).')
    p.add_argument('--log', default=None, metavar='PFAD',
                   help='Protokolldatei (JSON-Zeilen). Standard: ./xiaomi-unlock-run.log.')
    p.add_argument('--no-log', action='store_true', help='Keine Protokolldatei schreiben.')
    p.add_argument('--decode', action='store_true',
                   help='Token URL-dekodieren (%%3D->=). Standard: AUS – der Browser-Cookie wird '
                        'normalerweise unverändert gesendet, so wie die funktionierenden Tools es tun.')
    p.add_argument('--lang', choices=('de', 'en'), default='de', help='Sprache (Standard: de).')
    p.add_argument('--no-color', action='store_true', help='Keine Farbausgabe.')
    p.add_argument('--verbose', action='store_true', help='Diagnoseausgaben anzeigen.')
    p.add_argument('--check', action='store_true',
                   help='Abhängigkeiten prüfen, ohne Netzwerkzugriff.')
    p.add_argument('--version', action='version', version=f'%(prog)s {APP_VERSION}')
    return p


def run_attempt(args, client, token, cancel, emit, palette, logit, ledger, target=None):
    """Run one full scheduling attempt: bind identity, check status, synchronise
    the clock, then schedule and fire the burst for the next Beijing midnight.

    Returns (rc, outcome_kind). rc is a process-style return code (0 ok, 1 no
    success); outcome_kind is the Outcome.kind / status kind the daily loop keys
    on ('approved' == success). With `target` given the midnight timestamp is
    fixed by the caller (daily mode); otherwise it is derived from args. May
    raise UserError (e.g. an expired token at bind time); callers that loop
    should catch it.
    """
    credential = Credential(token)

    # 1) Identität binden (validiert den Token früh, liefert die Konto-ID)
    if ledger is not None and not args.check_only:
        credential = bind_identity(client, credential)

    # 2) Status prüfen (Systemuhr genügt hier)
    print(render(text('checking')))
    state = client.status(credential)
    emit('status', state)
    if args.check_only:
        return (0 if state.kind in ('ready', 'approved') else 1), state.kind
    if state.kind != 'ready':
        # approved / blocked / young / expired / error -> hier endet der Versuch.
        return (0 if state.kind == 'approved' else 1), state.kind

    # 3) Zeit präzise synchronisieren (nur fürs Mitternachts-Timing)
    print(render(text('syncing')))
    clock = synchronize_clock(cancel)
    if clock is None:
        raise UserError(text('schedule_cancelled'))
    emit('info', text('synced'))
    # Critical: the dispatch guards in apply()/request() compare against
    # client.now(). It must be the SAME synchronized clock that run_batch's
    # wait_until() uses, otherwise apply fires a hair early and is refused.
    client.now = clock.now

    # 4) Zielzeitpunkt bestimmen
    if target is None:
        if args.target_in is not None:
            target = clock.now() + max(args.target_in, 1.0)
            emit('hint', text('test_target', sec=args.target_in))
        else:
            target = next_midnight(clock.now()) + (args.days - 1) * 86400
    print()
    print(f'{palette.bold}{render(text("scheduled_for", local=fmt_local(target), beijing=fmt_beijing(target)))}{palette.reset}')
    remaining = target - clock.now()
    h = int(remaining // 3600)
    m = int((remaining % 3600) // 60)
    s = int(remaining % 60)
    print(render(text('remaining', h=h, m=m, s=s)))
    if remaining < PREFLIGHT_SECONDS + PREPARE_MARGIN_SECONDS + 10:
        emit('hint', text('too_close', sec=remaining))
    emit('hint', text('keep_awake'))
    emit('hint', text('cancel_hint'))
    print()

    # 5) Zeitnahe Neusynchronisation nur, wenn genug Zeit bleibt
    resync = synchronize_clock if remaining > 150 else None
    lead = None if args.lead_ms is None else min(max(args.lead_ms / 1000.0, 0.0), MAX_LEAD_SECONDS)

    dispatch = None
    if args.workers > 1:
        print()
        print(f'{palette.yellow}{render(text("burst_mode", workers=args.workers, pre=int(args.pre_ms), post=int(args.post_ms)))}{palette.reset}')
        print(f'{palette.dim}{render(text("burst_warn"))}{palette.reset}')
        print()

        def dispatch(target_ts, measured_lead):
            reserve_at = None
            if ledger is not None and credential.account_id:
                guard = ledger.reserve(credential.account_id, clock.now(), target=target_ts)
                if guard is not None:
                    return guard
                reserve_at = clock.now()
            sender = BurstSender(credential, args.workers)
            try:
                result, sent = dispatch_burst(
                    sender, clock, target_ts, cancel, emit, logit,
                    workers=args.workers, lead=measured_lead or 0.0,
                    pre_ms=args.pre_ms, post_ms=args.post_ms,
                    send=not args.dry_run, precise=args.precise_clock)
            finally:
                sender.close()
            # Am Ende einmal den Status nachschlagen, wenn nicht ohnehin schon
            # 'approved': Eine wegen des kurzen Lese-Timeouts abgebrochene Anfrage
            # (-> 'uncertain') kann serverseitig doch genehmigt worden sein.
            if result.kind != 'approved' and sent and not cancel.is_set():
                try:
                    confirmed = client.status(credential)
                except UserError:
                    confirmed = None
                if confirmed is not None and confirmed.kind == 'approved':
                    result = confirmed
            if ledger is not None and reserve_at is not None:
                # Only count the Beijing day as used if a request actually reached
                # the server; otherwise free the local slot for a retry.
                reached_server = sent > 0 and result.kind != 'connect_failed'
                try:
                    if reached_server:
                        ledger.remember(credential.account_id, result, clock.now())
                    else:
                        ledger.release(credential.account_id, target_ts, reserve_at)
                except UserError:
                    pass
            return result

    with TermuxWakeLock(emit):
        outcome = run_batch(client, credential, clock, target, MAX_ATTEMPTS, cancel, emit,
                            resynchronize=resync, lead=lead, dispatch=dispatch)

    # 6) Ergebnis
    print()
    print(f'{palette.bold}--- {render(text("result_header"))} ---{palette.reset}')
    msg = render(outcome.message)
    rc = 0
    if outcome.kind in _GOOD:
        print(f'{palette.green}{palette.bold}{msg}{palette.reset}')
    elif outcome.kind in _BAD:
        print(f'{palette.red}{msg}{palette.reset}')
        rc = 1
    else:
        print(msg)
    if outcome.kind == 'approved':
        print(f'{palette.yellow}{render(text("device_note"))}{palette.reset}')
    return rc, outcome.kind


def main(argv=None):
    global LANGUAGE
    args = build_parser().parse_args(argv)
    LANGUAGE = args.lang

    color_enabled = (not args.no_color) and sys.stdout.isatty() and not os.environ.get('NO_COLOR')
    palette = Palette(color_enabled)
    emit = make_emitter(palette, args.verbose)

    # Abhängigkeitsprüfung
    missing = missing_dependencies()
    if args.check:
        if missing:
            print(render(text('dep_missing', names=', '.join(missing))))
            print(render(text('dep_install', names=' '.join(missing))))
            return 2
        print(render(text('dep_ok')))
        return 0
    if args.lead_ms is not None and not _finite_number(args.lead_ms):
        print('--lead-ms muss eine endliche Zahl sein.')
        return 2
    if args.days < 1 or args.days > 30:
        print('--days muss zwischen 1 und 30 liegen.')
        return 2
    if args.daily and (args.check_only or args.target_in is not None):
        print('--daily lässt sich nicht mit --check-only oder --target-in kombinieren.')
        return 2
    if args.single:
        args.workers = 1
    if args.workers < 1 or args.workers > BURST_WORKERS_MAX:
        print(f'--workers muss zwischen 1 und {BURST_WORKERS_MAX} liegen.')
        return 2
    for _name, _value in (('--pre-ms', args.pre_ms), ('--post-ms', args.post_ms)):
        if not _finite_number(_value) or _value < 0 or _value > 60000:
            print(f'{_name} muss zwischen 0 und 60000 liegen.')
            return 2
    if missing:
        print(render(text('dep_missing', names=', '.join(missing))))
        print(render(text('dep_install', names=' '.join(missing))))
        return 2

    # Banner
    print(f'{palette.bold}{palette.cyan}=== {render(text("cli_banner"))} v{APP_VERSION} ==={palette.reset}')
    print(f'{palette.dim}{render(text("cli_subtitle"))}{palette.reset}')
    print()

    # Token. Im Einzel-Modus muss er jetzt gültig sein; im Täglich-Modus liest
    # die Schleife ihn VOR jeder Nacht neu ein, daher ist ein Fehlstart dort ok.
    token, reason = acquire_valid_token(args, emit)
    if reason != 'ok' and not args.daily:
        if reason == 'missing':
            print(f'{palette.red}{render(text("need_token"))}{palette.reset}')
            print(render(text('token_invalid')))
        else:
            print(f'{palette.red}{render(text("token_invalid"))}{palette.reset}')
            print(f'{palette.dim}  (Länge/length {len(token)}, {token_reject_reason(token)}){palette.reset}')
        return 2

    # Instanz-Sperre + Buch
    lock = InstanceLock(state_directory() / 'instance.lock')
    try:
        lock.acquire()
    except UserError as exc:
        print(f'{palette.red}{render(exc.text)}{palette.reset}')
        return 2

    use_ledger = not (args.no_limit or args.dry_run)
    ledger = AttemptLedger(state_directory() / 'attempts.sqlite3') if use_ledger else None

    cancel = threading.Event()

    def handle_sigint(signum, frame):
        if not cancel.is_set():
            print(f'\n{palette.yellow}{render(text("cancelling"))}{palette.reset}')
        cancel.set()
    signal.signal(signal.SIGINT, handle_sigint)

    log_handle = None
    if not args.no_log:
        log_path = Path(args.log) if args.log else Path.cwd() / 'xiaomi-unlock-run.log'
        try:
            log_handle = open(log_path, 'a', encoding='utf-8')
            emit('info', text('log_to', path=str(log_path)))
        except OSError:
            log_handle = None

    def logit(record):
        if log_handle is None:
            return
        try:
            log_handle.write(json.dumps({'ts': round(time.time(), 3), **record},
                                        ensure_ascii=False) + '\n')
            log_handle.flush()
        except Exception:
            pass

    logit({'op': 'start', 'version': APP_VERSION, 'workers': args.workers,
           'dry_run': bool(args.dry_run), 'lang': args.lang})

    def trace(record):
        if args.verbose:
            emit('diagnostic', record)
        logit(record)
    if not args.verbose and log_handle is None:
        trace = None

    client = MiClient(ledger=ledger, trace=trace, dry_run=args.dry_run)

    rc = 0
    try:
        if args.daily:
            # Täglich-Modus: jede Nacht automatisch neu versuchen, Token vorher
            # frisch aus der Datei lesen. Ein einzelner Fehlschlag (abgelaufener
            # Token, Kontingent voll) beendet die Schleife nicht.
            print(f'{palette.bold}{render(text("daily_header"))}{palette.reset}')
            emit('hint', text('daily_token_note'))

            def acquire():
                tk, why = acquire_valid_token(args, emit)
                return tk if why == 'ok' else ''

            def run_night(night_token, target_ts):
                try:
                    _rc, kind = run_attempt(args, client, night_token, cancel,
                                            emit, palette, logit, ledger, target=target_ts)
                    return kind
                except UserError as exc:
                    print(f'{palette.red}{render(exc.text)}{palette.reset}')
                    return 'expired'

            final = daily_loop(acquire, run_night, cancel, emit, logit)
            if final == 'approved':
                rc = 0
            elif final == 'cancelled':
                rc = 130
            else:
                rc = 1
        else:
            rc, _kind = run_attempt(args, client, token, cancel, emit,
                                    palette, logit, ledger)
    except UserError as exc:
        print(f'{palette.red}{render(exc.text)}{palette.reset}')
        rc = 2
    except KeyboardInterrupt:
        cancel.set()
        print(f'\n{render(text("schedule_cancelled"))}')
        rc = 130
    finally:
        client.close()
        lock.close()
        if log_handle is not None:
            try:
                logit({'op': 'end', 'rc': rc})
                log_handle.close()
            except Exception:
                pass
    return rc


if __name__ == '__main__':
    raise SystemExit(main())
