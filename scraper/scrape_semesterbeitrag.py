import json
import os
import re
import sys
from datetime import datetime

import requests
from bs4 import BeautifulSoup

URL = "https://h-da.de/studium/studienorganisation/semesterbeitrag"
OUT_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
HISTORY_PATH = os.path.join(OUT_DIR, "history.json")


def clean_amount(text):
    if not text:
        return None
    t = text.strip()
    t = t.replace("\xa0", " ")
    return t


def amount_to_number(text):
    if not text:
        return None
    # akzeptiert z.B. "103,00 €" oder " 2,71 €"
    m = re.search(r"[-\d\.,]+", text)
    if not m:
        return None
    num = m.group(0).strip().replace(".", "").replace(",", ".")
    try:
        return float(num)
    except Exception:
        return None


def parse_total_text(text):
    txt = clean_amount(" ".join(str(text).split()))
    if not txt:
        return None

    m = re.match(r"^((?:Sommer|Winter)semester\s+\d{4}(?:/\d{2,4})?)\s*:\s*(.+)", txt, flags=re.IGNORECASE)
    if m:
        semester = m.group(1).strip()
        amount = m.group(2).strip()
        return semester, "{}: {}".format(semester, amount), amount_to_number(amount)

    m = re.search(
        r"Semesterbeitrag\s+f.r\s+das\s+((?:Sommer|Winter)semester\s+\d{4}(?:/\d{2,4})?)\s+betr.gt\s+([0-9][0-9.,]*\s*(?:€|EUR|Euro)?)",
        txt,
        flags=re.IGNORECASE,
    )
    if m:
        semester = m.group(1).strip()
        amount = m.group(2).strip()
        return semester, "{}: {}".format(semester, amount), amount_to_number(amount)

    return None


def parse(html):
    soup = BeautifulSoup(html, "html.parser")
    result = {"source": URL, "fetched_at": datetime.utcnow().isoformat() + "Z", "semester": None,
              "total": None, "total_value": None, "items": []}

    # Suche nach Überschrift "Betrag" und direkt folgendes h3 (z.B. "Sommersemester 2026: 383 €")
    h2 = soup.find(lambda tag: tag.name == "h2" and "Betrag" in tag.get_text())
    if h2:
        h3 = h2.find_next_sibling("h3")
        if h3:
            txt = h3.get_text(strip=True)
            result["total"] = clean_amount(txt)
            # Extrahiere semester und nummer falls möglich
            m = re.match(r"(.+?):\s*(.+)", txt)
            if m:
                result["semester"] = m.group(1).strip()
                result["total_value"] = amount_to_number(m.group(2))
            else:
                result["semester"] = txt
        if not result["semester"]:
            for text in h2.find_all_next(string=True, limit=30):
                parsed_total = parse_total_text(text)
                if parsed_total:
                    result["semester"], result["total"], result["total_value"] = parsed_total
                    break
    if not result["semester"]:
        for tag in soup.find_all(["p", "div", "span"]):
            parsed_total = parse_total_text(tag.get_text(" ", strip=True))
            if parsed_total:
                result["semester"], result["total"], result["total_value"] = parsed_total
                break
    if not result["semester"]:
        for text in soup.find_all(string=True):
            parsed_total = parse_total_text(text)
            if parsed_total:
                result["semester"], result["total"], result["total_value"] = parsed_total
                break

    # Tabelle: Zusammensetzung
    # Suche nach table im nächsten container
    table = None
    if h2:
        table = h2.find_next("table")
    if not table:
        table = soup.find("table", {"class": "ce-table"})
    if table:
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) >= 2:
                name = tds[0].get_text(" ", strip=True)
                val = tds[1].get_text(" ", strip=True)
                name = name.replace("\xa0", " ").strip()
                val = clean_amount(val)
                if name and name.lower() != "zusammensetzung":
                    item = {"name": name, "amount": val, "value": amount_to_number(val)}
                    result["items"].append(item)

    return result


def log_parsed_result(result):
    print(
        "Gescannte Daten: semester={!r}, total={!r}, total_value={!r}, items={}".format(
            result.get("semester"),
            result.get("total"),
            result.get("total_value"),
            len(result.get("items", [])),
        )
    )
    if not result.get("semester") or not result.get("total") or result.get("total_value") is None:
        print(
            "WARNUNG: Parsergebnis unvollstaendig "
            "(semester={!r}, total={!r}, total_value={!r})".format(
                result.get("semester"),
                result.get("total"),
                result.get("total_value"),
            ),
            file=sys.stderr,
        )


def parsed_entry_errors(result):
    errors = []
    if not result.get("semester"):
        errors.append("semester fehlt")
    if not result.get("total"):
        errors.append("total fehlt")
    if result.get("total_value") is None:
        errors.append("total_value fehlt")
    if not result.get("items"):
        errors.append("items fehlen")
    return errors


def save(result):
    os.makedirs(OUT_DIR, exist_ok=True)

    def semester_key(s):
        # einfache Normalisierung des Semester-Labels für den Vergleich
        if not s:
            return None
        return str(s).strip().lower()

    changed_any = False

    # Lade vorhandene History
    history = []
    if os.path.exists(HISTORY_PATH):
        try:
            with open(HISTORY_PATH, "r", encoding="utf-8") as f:
                history = json.load(f)
        except (OSError, json.JSONDecodeError):
            history = []

    print("History geladen: {} Eintraege".format(len(history)))

    # Baue Set existierender Semester-Keys (nur Einträge mit 'semester')
    existing_semesters = set()
    for h in history:
        sk = semester_key(h.get("semester"))
        if sk:
            existing_semesters.add(sk)

    result_sem = semester_key(result.get("semester"))
    print("Normalisierter Semester-Key: {!r}".format(result_sem))
    if not result_sem:
        print("Kein gueltiges Semester erkannt, history.json wird nicht veraendert.", file=sys.stderr)
        return False

    # Wenn das Semester bereits in history existiert -> skip (keine doppelte Semester-Zeile)
    if result_sem and result_sem in existing_semesters:
        print("Eintrag übersprungen: Semester '{}' bereits in history.".format(result.get("semester")))
        return False

    # Neues oder unbekanntes Semester -> immer anhängen
    print("Eintrag wird angehaengt: Semester-Key {!r} ist noch nicht in history.".format(result_sem))
    history.append(result)
    try:
        with open(HISTORY_PATH, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
        changed_any = True
    except Exception as e:
        print("Fehler beim Schreiben von history.json:", e, file=sys.stderr)

    return changed_any


def main():
    try:
        resp = requests.get(URL, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        print("Fehler beim Laden der Seite:", e, file=sys.stderr)
        sys.exit(2)
    parsed = parse(resp.text)
    log_parsed_result(parsed)
    parse_errors = parsed_entry_errors(parsed)
    if parse_errors:
        print("Fehler beim Parsen der Seite, history.json wird nicht veraendert:", file=sys.stderr)
        for err in parse_errors:
            print("- " + err, file=sys.stderr)
        sys.exit(1)

    changed = save(parsed)
    if changed:
        print("Daten haben sich geändert — Dateien aktualisiert.")
        # Rückgabewert 0 auch bei Änderung (workflow entscheidet über Commit)
        sys.exit(0)
    else:
        print("Keine Änderung.")
        sys.exit(0)


if __name__ == "__main__":
    main()
