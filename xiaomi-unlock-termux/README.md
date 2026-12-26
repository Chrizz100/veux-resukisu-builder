# Xiaomi Bootloader-Unlock für Termux / Android

Ein einzelnes Kommandozeilen-Tool, das die **Autorisierung** für den
Bootloader-Unlock eines Xiaomi-Kontos exakt um **00:00 Uhr Peking-Zeit (UTC+8)**
anfragt – dort, wo das tägliche Kontingent freigeschaltet wird.

Es führt zwei bestehende Projekte zu einem Termux-tauglichen Werkzeug zusammen:

| Herkunft | Was übernommen wurde |
|---|---|
| **XiaomiUnlock 1.4.1** (Desktop/GUI) | Die bewährte Engine: NTP-Zeitsync über mehrere Server, Latenzausgleich, sauberes Mitternachts-Dispatch-Fenster, lokales 1-Anfrage-pro-Tag-Limit, keine Wiederholung bei unklarem Ergebnis. |
| **GetTokens / NScript** (GNOME/Linux) | Der schlanke CLI-Ablauf: Token bereitstellen → Status prüfen → auf Mitternacht warten → Anfrage senden. |

Für Termux wurden **GUI (Tkinter)**, **Selenium** und das **Auslesen von Desktop-Browser-Cookies**
entfernt – das funktioniert auf Android nicht. Stattdessen gibst du den
Session-Token **einmal manuell** an (siehe unten).

> ⚠️ **Wichtig & ehrlich:** Dieses Tool fragt nur die *Erlaubnis* an. Das
> eigentliche Entsperren des Geräts machst du danach separat mit **Mi Unlock**
> bzw. **fastboot**. Es gibt **keine Garantie**: Das Kontingent ist in
> Millisekunden weg, Xiaomi kann jederzeit eine Verifizierung verlangen, der
> Token kann ablaufen. Nutze es nur für dein **eigenes** Konto/Gerät.

---

## 1. Voraussetzungen

- Ein **Xiaomi-/Mi-Konto**, das älter als **30 Tage** ist und in dem in der
  **Mi Community App** bereits ein Gerät zum Entsperren hinterlegt wurde
  (`Einstellungen → Zusätzliche Einstellungen → Entwickleroptionen → Mi Unlock-Status`
  am Telefon bzw. der Antrag in der Community).
- **Termux** (am besten von F-Droid oder GitHub, nicht die veraltete Play-Store-Version).
- Internet. **WLAN empfohlen** – manche Mobilfunknetze blockieren NTP (UDP-Port 123),
  das Tool braucht aber eine genaue Uhrzeit.

## 2. Installation (in Termux)

```bash
pkg update && pkg upgrade -y
pkg install -y python
pip install urllib3 ntplib

# Optional, aber empfohlen: zuverlässiger Wake-Lock
pkg install -y termux-api
# und die App "Termux:API" aus F-Droid installieren
```

Oder einfach das beiliegende Skript ausführen:

```bash
bash setup.sh
```

Kopiere die Datei `xiaomi_unlock_termux.py` nach Termux (z. B. in `~/` oder
`~/storage/shared/` nach `termux-setup-storage`).

Abhängigkeiten prüfen (ohne Netzwerk):

```bash
python xiaomi_unlock_termux.py --check
```

## 3. Den Token `new_bbs_serviceToken` auf Android holen

Das ist der einzige manuelle Schritt. Du brauchst den Cookie
`new_bbs_serviceToken` von `new.c.mi.com` **nach dem Login**. Dieser Cookie ist
„HttpOnly“, `document.cookie` im Browser zeigt ihn also **nicht** – du brauchst
einen Cookie-Betrachter, der den Cookie-Speicher liest.

**Methode A – Cookie-Editor-JSON-Export (empfohlen, narrensicher):**

Beim manuellen Kopieren wird der lange Wert auf dem Handy leicht abgeschnitten.
Der JSON-Export umgeht das komplett – das Tool zieht sich den richtigen Eintrag
selbst heraus (automatisch den `.mi.com`-Eintrag, vollständiger Wert).

1. **Kiwi Browser** installieren (Chromium-basiert, unterstützt Erweiterungen).
2. Erweiterung **„Cookie-Editor“** aus dem Chrome Web Store hinzufügen.
3. In Kiwi **`https://c.mi.com`** öffnen (leitet auf `/global/` weiter) und mit
   deinem Mi-Konto **vollständig anmelden** (Profil/Avatar muss sichtbar sein).
4. Cookie-Editor öffnen → unten auf **Export** (Symbol) tippen. Das kopiert alle
   Cookies als JSON in die Zwischenablage.
5. In Termux in eine Datei einfügen, z. B.:
   ```bash
   nano /sdcard/Download/cookies.json
   ```
   Einfügen, speichern (`Strg+O`, Enter, `Strg+X`). Dann:
   ```bash
   cd /sdcard/Download && python xiaomi_unlock_termux.py --verbose --check-only
   ```
   Das Tool findet `cookies.json` automatisch und extrahiert den Token. (Oder
   explizit mit `--cookies-json /sdcard/Download/cookies.json`.)

**Methode B – Wert direkt kopieren:** In Cookie-Editor den Eintrag
**`new_bbs_serviceToken`** suchen (bei mehreren den mit Domain `.mi.com`) und mit
dem **Kopieren-Knopf** am Value-Feld kopieren (nicht von Hand markieren). In
`token.txt` als eine Zeile einfügen.

**Methode C – auf dem PC extrahieren, dann aufs Handy übertragen:**

1. Am PC in Firefox/Chrome bei `https://new.c.mi.com/global` anmelden.
2. Entwicklertools (F12) → *Application/Storage → Cookies → https://new.c.mi.com*.
3. Wert von `new_bbs_serviceToken` kopieren und sicher aufs Handy bringen
   (z. B. über die Zwischenablage-Synchronisierung oder eine Notiz).

> Du kannst entweder nur den reinen Wert oder den ganzen Cookie-String
> (`new_bbs_serviceToken=...;`) einfügen – das Tool extrahiert den Wert selbst.

## 4. Verwendung

**Zuerst den Token/Status prüfen (sendet nichts, plant nichts):**

```bash
python xiaomi_unlock_termux.py --check-only --token "DEIN_TOKEN"
```

Mögliche Status:
- *Sitzung bestätigt …* → alles bereit.
- *Berechtigung bereits erteilt …* → du kannst schon mit Mi Unlock weitermachen.
- *Anfragen bis … gesperrt* / *Konto jünger als 30 Tage* → warten.
- *Sitzung abgelaufen …* → neuen Token holen (Schritt 3).

**Für die nächste Mitternacht (Peking) planen:**

```bash
python xiaomi_unlock_termux.py --token "DEIN_TOKEN"
```

Das Tool synchronisiert die Zeit, zeigt die Zielzeit in deiner Ortszeit und in
Pekinger Zeit an und wartet. Lass Termux laufen und **das Gerät wach**. Abbrechen
jederzeit mit **Strg+C**.

**Token aus Datei (kompatibel zu `token.txt`):** Lege eine Datei `token.txt`
neben das Skript (erste gültige Zeile = Token) und starte ohne `--token`:

```bash
python xiaomi_unlock_termux.py
```

**Testlauf ohne echten Versand (zum Üben des Ablaufs/Timings):**

```bash
python xiaomi_unlock_termux.py --dry-run --token "DEIN_TOKEN"
```

Alle Optionen:

| Option | Bedeutung |
|---|---|
| `--token WERT` | Token direkt übergeben (roh, Cookie-String oder JSON-Export). |
| `--cookies-json PFAD` | Cookie-Editor-JSON-Export; Token wird automatisch extrahiert. |
| `--token-file PFAD` | Token aus dieser Datei lesen (sonst `./cookies.json` bzw. `./token.txt`). |
| `--decode` | Token URL-dekodieren (`%3D`→`=`). Standard: aus (Browser sendet unverändert). |
| `--check-only` | Nur Status prüfen und beenden. |
| `--dry-run` | Kompletter Zeitablauf, aber **kein** echter Request, keine Buchung. |
| `--days N` | N Tage im Voraus planen (1 = nächste Mitternacht, Standard). |
| `--daily` | **Täglich-Modus:** jede Nacht automatisch erneut versuchen, bis es klappt (Token wird vor jeder Nacht neu aus der Datei gelesen). In `tmux` starten – siehe Abschnitt 7. |
| `--lead-ms MS` | So viele ms vor Mitternacht senden (0–500). Standard: automatisch gemessen. |
| `--no-limit` | Lokales 1-Anfrage-pro-Tag-Limit deaktivieren (auf eigene Verantwortung). |
| `--workers N` | **Aggressiver Burst:** so viele parallele Verbindungen (Standard **12**, max. 32). |
| `--single` | Nur **einen** exakt getimten Request senden (wie `--workers 1`). |
| `--pre-ms MS` | Burst beginnt so viele ms **vor** Mitternacht zu feuern (Standard 400). |
| `--post-ms MS` | Burst feuert so viele ms **nach** Mitternacht weiter (Standard 1500). |
| `--precise-clock` | Server-Uhr **millisekundengenau** abtasten (**Standard: an**). Nur mit sehr niedriger Latenz wirksam (z. B. VPS nahe Singapur); sonst automatischer Rückfall auf die grobe Messung. |
| `--no-precise-clock` | Die präzise Messung abschalten (nur die grobe `Date`-Messung nutzen). |
| `--log PFAD` | Protokolldatei (JSON-Zeilen). Standard: `./xiaomi-unlock-run.log`. |
| `--no-log` | Keine Protokolldatei schreiben. |
| `--lang de\|en` | Sprache (Standard: `de`). |
| `--no-color` | Keine Farben. |
| `--verbose` | Diagnoseausgaben (Latenz, Dispatch-Versatz …). |
| `--check` | Nur Abhängigkeiten prüfen. |

Alternativ per Umgebungsvariable: `export XIAOMI_TOKEN="DEIN_TOKEN"`.

## 5. Wie das Timing funktioniert (ehrlich)

- Die Uhr wird gegen mehrere NTP-Server geprüft; mindestens zwei müssen
  übereinstimmen. ~90 s vor Mitternacht wird erneut synchronisiert.
- ~60 s vorher wird die Netzwerklatenz gemessen und der Versand um die halbe
  Laufzeit (max. 500 ms) **vorgezogen**, damit die Anfrage *nahe* Mitternacht
  **ankommt**. Mit `--lead-ms 0` abschaltbar.
- ~15 s vorher läuft die finale Statusprüfung (muss „bereit“ melden).
- ~4 s vorher öffnet der Burst seine Verbindungen vorab (vorgewärmt) und misst
  aus dem `Date`-Antwort-Header die **Server-Uhr** von Xiaomi gegen die NTP-Zeit.
  Weicht sie deutlich ab (≥ 0,75 s), wird das Ziel entsprechend verschoben –
  denn das Kontingent öffnet nach *Xiaomis* Uhr, nicht nach NTP.
- **Standardmäßig** (abschaltbar mit `--no-precise-clock`) wird die Server-Uhr
  vorab zusätzlich **feiner** bestimmt: das Tool tastet rund 2 s lang den
  `Date`-Header ab und findet die genauen Momente, in denen die Server-Sekunde
  umspringt – das pinnt den Versatz auf ~±20 ms statt der groben 1-s-Auflösung.
  Das greift nur, wenn die Antworten **deutlich schneller als 1 s** kommen (also
  auf einem VPS nahe dem Server); auf dem Handy fällt es automatisch auf die
  grobe Schätzung zurück, ohne zu stören.

### Aggressiver Burst (Standard)

Das Kontingent ist binnen Millisekunden weg, deshalb feuert das Tool
standardmäßig einen **parallelen Burst**: mehrere vorgewärmte Verbindungen
(Standard **12**, `--workers`) schießen in einem Zeitfenster rund um Mitternacht
wiederholt die Autorisierungsanfrage ab – von ~400 ms **vor** (`--pre-ms`) bis
~1500 ms **nach** dem Ziel (`--post-ms`). Das überdeckt die verbleibende
Server-Uhr-Unsicherheit und maximiert die Trefferchance.

- **Nur ein Erfolg** (genehmigt) stoppt den Burst vor Mitternacht. „Kontingent
  voll" kurz vor 00:00 ist noch das Kontingent des **Vortags** – der Burst
  feuert deshalb bewusst **durch** Mitternacht weiter, bis ein Slot aufgeht oder
  das Fenster endet. Erst **ab** dem Reset zählen „voll/gesperrt/abgelaufen" als
  endgültig und beenden den Burst.
- Antwortet der Server mit **Rate-Limit (HTTP 429)**, stoppt die betroffene
  Verbindung von selbst (kein Weiterhämmern).
- Die Worker-Starts werden über ~500 ms **gestaffelt**, damit die Anfragen zu
  *verschiedenen* Zeiten rund um den (auf wenige hundert ms unsicheren) Reset
  ankommen – statt dass alle denselben Moment treffen und gemeinsam daneben
  liegen.
- Um Mitternacht ist Xiaomis Server oft **zäh** (Antworten dauern Sekunden).
  Eine Anfrage, die länger als ~3 s hängt, wird **abgebrochen** und durch eine
  frische ersetzt, statt die Verbindung zu blockieren. Zum Schluss prüft das
  Tool noch einmal den Status – falls eine abgebrochene Anfrage doch genehmigt
  wurde.
- Das lokale Tageslimit wird **einmal pro Burst** gebucht, nicht pro Anfrage.
- Jeder Lauf schreibt ein **Protokoll** (`--log`, Standard
  `./xiaomi-unlock-run.log`): Zeitpunkte, Server-Versatz, jede Anfrage und das
  Ergebnis – gut für die Nachschau.

**Risiko (bewusst gewählt):** Viele parallele Anfragen erhöhen die Chance, aber
auch das Risiko, dass Xiaomi mit Rate-Limit oder einer kurzen Sperre reagiert
und der Tagesversuch verfällt. Wer das vermeiden will, nutzt `--single` (genau
ein exakt getimter Request) oder reduziert `--workers`.

Versand ≠ Ankunft: exakte Ankunft lässt sich nicht garantieren (Netz, DNS,
Server, Betriebssystem). Das ist eine Schätzung, keine Echtzeit-Garantie.

### Täglich-Modus (`--daily`): Ausdauer statt Einzelversuch

Das Kontingent ist oft in Millisekunden weg – eine einzige Nacht ist wie **ein
Lottoschein**. Der Täglich-Modus macht daraus **viele**: er versucht es **jede
Nacht automatisch erneut**, bis es klappt.

```bash
tmux new -s unlock
python3 xiaomi_unlock_termux.py --daily --cookies-json cookies.json
# abkoppeln: Strg+B, dann D   |   zurück: tmux attach -t unlock
```

- **Ablauf:** ~10 Minuten vor jeder Mitternacht wacht das Tool auf, liest den
  Token **neu aus der Datei**, prüft den Status, synchronisiert die Uhr und
  feuert den Burst. Bei Erfolg endet der Modus; sonst wartet es auf die nächste
  Nacht. `Strg+C` beendet ihn.
- **Wichtig – Token erneuern:** Tokens laufen schnell ab (oft < 1 Tag). Weil der
  Token vor **jeder** Nacht neu gelesen wird, genügt es, rechtzeitig einen
  frischen `cookies.json`-Export an dieselbe Stelle zu legen. Fehlt ein gültiger
  Token, wird die Nacht sauber übersprungen (kein Absturz).
- **Am besten auf einem VPS**, der durchläuft (siehe unten) – auf dem Handy
  müsste es 24 h wach bleiben.

**Reboot-fest per `cron` (Alternative zu `tmux`):** Statt eines Dauerprozesses
kann `cron` das Tool jede Nacht im **Einzel-Modus** starten (es wartet dann die
letzten Minuten bis Mitternacht selbst ab). Auf dem VPS:

```bash
# frischen Token in /root/cookies.json ablegen, dann:
crontab -e
# diese Zeile einfügen (16:45 CET = 15:45 UTC; VPS-Uhr ist i. d. R. UTC):
45 15 * * * cd /root && /usr/bin/python3 xiaomi_unlock_termux.py --cookies-json cookies.json >> daily-cron.log 2>&1
```

## 6. Problembehebung

- **„Zeit konnte nicht synchronisiert werden“**: Dein Netz blockiert NTP.
  Nutze WLAN; prüfe, dass `time.google.com`, `time.cloudflare.com`,
  `pool.ntp.org` erreichbar sind.
- **„Sitzung abgelaufen“ (Code 100004)**: Token ist alt → neu holen (Schritt 3).
- **Gerät schläft ein**: `pkg install termux-api` + App „Termux:API“ installieren
  (Wake-Lock). Zusätzlich Akku-Optimierung für Termux deaktivieren und Bildschirm
  anlassen.
- **„bereits eine Anfrage heute vermerkt“**: Das lokale Tageslimit greift
  (Schutz). Mit `--no-limit` umgehbar, wenn du weißt, was du tust.
- **Rate-Limit / „Der Server hat die Anfragen begrenzt“ (HTTP 429)**: Der Burst
  war dem Server zu aggressiv. Reduziere `--workers` (z. B. `--workers 4`) oder
  nutze `--single`. Das Protokoll (`./xiaomi-unlock-run.log`) zeigt, ab wann die
  429-Antworten kamen.
- **Nachschau nach dem Lauf**: In `./xiaomi-unlock-run.log` steht jede Anfrage
  mit Zeitpunkt (ms relativ zu Mitternacht), gemessenem Server-Versatz und
  Ergebnis.

## 7. Dateien

```
xiaomi_unlock_termux.py   Das Tool (alles in einer Datei)
selftest.py               Offline-Tests der Kernlogik:  python3 selftest.py
setup.sh                  Termux-Installationshilfe
README.md                 Diese Anleitung
xiaomi-unlock-run.log     Wird beim Lauf angelegt (Protokoll, per --no-log aus)
```

## 8. Credits

Zusammengeführt aus **XiaomiUnlock 1.4.1** und **GetTokens/NScript**
(Community-Arbeit von *byBestix* / *eramix3* im XDA-Forum). Die API-Endpunkte und
die Timing-Logik stammen aus diesen Vorlagen. Keine offizielle Xiaomi-Software,
keine Entsperr-Garantie.
