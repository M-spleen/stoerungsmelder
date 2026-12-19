"""U-Bahn-Störungsmonitor: holt BVG-Störungsmeldungen und schickt neue per ntfy.

Nutzung:
    python stoerungsmonitor.py --test    # schickt nur eine Test-Nachricht
    python stoerungsmonitor.py --once    # ein Durchlauf, dann Ende (für GitHub Actions)
    python stoerungsmonitor.py           # läuft dauerhaft (Beenden mit Strg+C)

Das ntfy-Topic kommt aus der Umgebungsvariable NTFY_TOPIC (bei GitHub: Secret).
"""
import os
import html
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

# ---- Einstellungen ---------------------------------------------------------
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = "https://ntfy.sh"
NTFY_ICON = "https://thumb.wikimedia.org/wikipedia/commons/thumb/d/d4/Bvg-logo.svg/250px-Bvg-logo.svg.png"  # "" = kein Icon
POLL_SECONDS = 300          # Pause zwischen zwei Abrufen
BLOCK_PAUSE_SECONDS = 1800  # Pause nach einer Sperre (HTTP 403)
STATE_FILE = Path(__file__).with_name("gesehen.json")
API_URL = "https://www.bvg.de/disruption-reports-service/disruptions/v1/{lang}?type=all&timeFrame=TODAY&page="
LINE_FILTER = re.compile(r"^U\d+$")  # nur U-Bahn-Linien
# ----------------------------------------------------------------------------


def clean_text(raw):
    """Wandelt den HTML-Text einer Meldung in normalen Text um."""
    raw = re.sub(r"<bds-signet-line.*?line-id='([^']*)'.*?</bds-signet-line>", r" \1 ", raw, flags=re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+([.,;:!?])", r"\1", text)    # kein Leerzeichen vor Satzzeichen
    text = re.sub(r"(?<=\S)(zu erreichen)", r" \1", text)  # "Seestraßezu erreichen" -> "Seestraße zu erreichen"
    return text


def fetch_disruptions(lang="de", dedupe=True):
    """Liefert eine Liste von U-Bahn-Meldungen (lang = "de" oder "en"):
    {"id": str, "lines": ["U2", ...], "title": str, "text": str}
    """
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    result = []
    page, pages = 1, 1
    while page <= pages:
        req = urllib.request.Request(API_URL.format(lang=lang) + str(page), headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        pages = data.get("numPages", 1)
        for el in data.get("elements", []):
            if el.get("messageType") != "TRAFFIC":  # keine Aufzugsstörungen o. Ä.
                continue
            lines = [ln["name"] for group in el.get("lines", []) for ln in group.get("subway", [])]
            if not any(LINE_FILTER.match(line) for line in lines):
                continue
            block = (el.get("content") or [{}])[0]
            title = block.get("headline", "Störung")
            if dedupe and any(r["lines"] == lines and r["title"] == title for r in result):
                continue  # gleiche Meldung doppelt
            result.append({
                "id": el["id"],
                "lines": lines,
                "title": title,
                "text": clean_text(block.get("content", "")),
            })
        page += 1
        if page <= pages:
            time.sleep(1)  # zwischen den Seiten kurz warten
    return result


def fetch_english_texts():
    """Holt dieselben Meldungen auf Englisch: {id: englischer Text}. Bei Fehler leer (dann nur Deutsch)."""
    try:
        return {item["id"]: item["text"] for item in fetch_disruptions("en", dedupe=False)}
    except Exception as exc:
        print(f"[{time.strftime('%H:%M')}] Englische Texte nicht verfügbar: {exc}")
        return {}


def daisy_text(item, english):
    """DAISY-Format: 'U1, U3: Deutscher Text // U1, U3: English text'"""
    lines = ", ".join(item["lines"])
    text = f"{lines}: {item['text']}"
    if english and english.strip() and english.strip() != item["text"]:
        text += f" // {lines}: {english.strip()}"
    return text


def send_ntfy(title, message, priority=4):
    if not NTFY_TOPIC:
        raise RuntimeError("NTFY_TOPIC fehlt (Umgebungsvariable bzw. GitHub-Secret)")
    payload = {
        "topic": NTFY_TOPIC,
        "title": title,
        "message": message,
        "priority": priority,
        "tags": ["warning"],
    }
    if NTFY_ICON:
        payload["icon"] = NTFY_ICON
    req = urllib.request.Request(
        NTFY_SERVER,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def load_seen():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except ValueError:  # Datei leer oder kaputt: von vorn anfangen
            return {}
    return {}


def save_seen(seen):
    tmp = STATE_FILE.with_suffix(".tmp")  # erst in Hilfsdatei, dann ersetzen: nie halb geschrieben
    tmp.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def check_once(first_run):
    """Ein Durchlauf. Gibt (Anzahl Meldungen, Anzahl gesendet) zurück."""
    seen = load_seen()
    items = fetch_disruptions()
    sent = 0
    en_texts = None  # englische Texte erst holen, wenn wirklich etwas gesendet wird
    for item in items:
        # Fingerabdruck aus Titel und Text: neue ODER geänderte Meldungen lösen aus
        fingerprint = item["title"] + "|" + item["text"]
        if seen.get(item["id"]) == fingerprint:
            continue
        lines = ", ".join(item["lines"])
        if not first_run:  # beim allerersten Lauf nur merken, nichts senden
            if en_texts is None:
                en_texts = fetch_english_texts()
            send_ntfy(f"{lines}: {item['title']}", daisy_text(item, en_texts.get(item["id"])))
            sent += 1
            print(f"[{time.strftime('%H:%M')}] Gesendet: {lines} - {item['title']}")
        seen[item["id"]] = fingerprint
        save_seen(seen)  # sofort merken, damit nichts doppelt kommt
    save_seen(seen)
    return len(items), sent


def main():
    if "--test" in sys.argv:
        send_ntfy("Test", "Dies ist eine Testbenachrichtigung.", priority=5)
        print("Testbenachrichtigung gesendet.")
        return

    first_run = not STATE_FILE.exists()

    if "--once" in sys.argv:  # ein einziger Durchlauf (GitHub Actions ruft das alle paar Minuten auf)
        try:
            count, sent = check_once(first_run)
            if first_run:
                print(f"Start: {count} Meldungen gemerkt, nichts gesendet.")
            else:
                print(f"Geprüft: {count} Meldungen, {sent} gesendet.")
        except Exception as exc:
            print(f"Fehler: {exc}")  # bewusst kein Absturz, sonst kommen Fehler-Mails alle 5 Minuten
        return

    print(f"Störungsmonitor läuft. Abruf alle {POLL_SECONDS} Sekunden. Beenden mit Strg+C.")
    try:
        while True:
            try:
                count, sent = check_once(first_run)
                if first_run:
                    print(f"[{time.strftime('%H:%M')}] Start: {count} Meldungen gemerkt, nichts gesendet.")
                    first_run = False
                elif sent == 0:
                    print(f"[{time.strftime('%H:%M')}] Geprüft: {count} Meldungen, nichts Neues.")
            except Exception as exc:  # Fehler sollen das Skript nicht beenden
                print(f"[{time.strftime('%H:%M')}] Fehler: {exc}")
                if "403" in str(exc):
                    print(f"Blockiert. Warte {BLOCK_PAUSE_SECONDS // 60} Minuten.")
                    time.sleep(BLOCK_PAUSE_SECONDS)
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        print("\nBeendet.")


if __name__ == "__main__":
    main()
