#!/usr/bin/env python3
"""Medienmonitor: holt Feeds, filtert, bewertet und schreibt docs/data/articles.json."""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse

import feedparser
import requests
import yaml
from rapidfuzz import fuzz

TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|cmpid|wt_mc)", re.I)
UA = {"User-Agent": "Medienmonitor/1.0 (+RSS-Reader)"}


def jetzt():
    return datetime.now(timezone.utc)


def normalize_url(url: str) -> str:
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if not TRACKING.match(k)]
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", urlencode(q), ""))


def strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def entry_date(e) -> datetime:
    for key in ("published_parsed", "updated_parsed"):
        t = e.get(key)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc)
    return jetzt()


def _seiten_url(url, n):
    return url if n == 1 else url + ("&" if "?" in url else "?") + f"paged={n}"


def anriss(text, saetze=2, maxlen=350):
    """Die ersten Sätze eines Textes als Kurzfassung."""
    text = re.sub(r"\s+", " ", text or "").strip()
    teile = re.split(r"(?<=[.!?])\s+(?=[A-ZÄÖÜ„\"(])", text)
    out = " ".join(teile[:saetze])
    return out if len(out) <= maxlen else out[:maxlen].rsplit(" ", 1)[0] + " …"


def textanfang(text):
    """hib-Seiten beginnen mit Kopfzeilen; der eigentliche Text folgt nach „(hib/XXX)“."""
    m = re.search(r"\(hib/[A-Za-z]+\)\s*(.+)", text or "", re.S)
    return m.group(1) if m else (text or "")


def google_titel(titel):
    """Google News hängt das Medium an: „Titel - Medium“. Liefert (Titel, Medium). Immer abtrennen, auch wenn
    die Organisation schon feststeht, damit derselbe Artikel aus zwei Suchen als Dublette erkannt wird.
    Bindestriche im Mediennamen sind erlaubt (Blaulichtreport-Saarland.de), getrennt wird am letzten „ - “."""
    m = re.match(r"^(.*\S)\s+[-–]\s+(\S.{0,58}?)\s*$", titel)
    if m and " - " not in m.group(2) and " – " not in m.group(2):
        return m.group(1), m.group(2)
    return titel, None


def collect(cfg, fetch=None):
    """Liefert Rohartikel aus allen Quellen. `fetch` erlaubt Tests ohne Netz.
    Feeds mit `seiten: N` werden über WordPress-Paging (?paged=2 …) tiefer gelesen."""
    quellen = []
    for f in cfg.get("feeds", []):
        quellen.append(dict(name=f["name"], url=f["url"], seiten=f.get("seiten", 1), vt=bool(f.get("volltext")),
                            kategorie=f.get("kategorie"), organisation=f.get("organisation"), google=False, streng=bool(f.get("streng"))))
    for q in cfg.get("google_news", []):
        d = q if isinstance(q, dict) else {"suche": q}
        url = f"https://news.google.com/rss/search?q={quote_plus(d['suche'])}&hl=de&gl=DE&ceid=DE:de"
        quellen.append(dict(name=f"Google News: {d['suche'].strip(chr(34))}", url=url, seiten=1, vt=False,
                            kategorie=d.get("kategorie"), organisation=d.get("organisation"), google=True, streng=bool(d.get("streng"))))

    items, fehler = [], []
    for qd in quellen:
        name, url = qd["name"], qd["url"]
        for n in range(1, qd["seiten"] + 1):
            try:
                if fetch:
                    raw = fetch(_seiten_url(url, n))
                else:
                    if qd["google"]:
                        time.sleep(1)  # ~70 Google-Suchen pro Lauf: kurze Pause gegen „429 Too Many Requests“
                    r = requests.get(_seiten_url(url, n), headers=UA, timeout=20)
                    r.raise_for_status()
                    raw = r.content
                entries = feedparser.parse(raw).entries
                for e in entries:
                    link = e.get("link")
                    if not link:
                        continue
                    titel, org = strip_html(e.get("title", "")), qd["organisation"]
                    if qd["google"]:
                        titel, medium = google_titel(titel)
                        org = org or medium
                    items.append({
                        "url": normalize_url(link),
                        "titel": titel,
                        "auszug": strip_html(e.get("summary", ""))[:500],
                        "quelle": name,
                        "kategorie": qd["kategorie"],
                        "organisation": org,
                        "datum": entry_date(e).isoformat(),
                        "_vt": qd["vt"],
                        "_streng": qd.get("streng", False),
                    })
                if not entries:
                    break
            except Exception as ex:  # eine kaputte Quelle darf den Lauf nicht stoppen
                if n == 1:
                    fehler.append(f"{name}: {ex}")
                break  # tiefere Seiten nicht vorhanden: kein Fehler
    return items, fehler


def lade_begriffe(cfg):
    """Liefert [(Begriff, Themenfeld)] aus der Excel-Datei (Spalten Thema, Suchbegriff)
    und/oder der Liste `einschliessen` (Liste oder {Themenfeld: [Begriffe]})."""
    st = dict(cfg["stichworte"], min_treffer_streng=cfg.get("min_treffer_streng", 2))
    begriffe = []
    if st.get("datei"):
        import openpyxl

        ws = openpyxl.load_workbook(st["datei"], read_only=True).active
        for thema, term, *_ in ws.iter_rows(min_row=2, values_only=True):
            if term and str(term).strip():
                begriffe.append((str(term).strip(), str(thema or "Allgemein").strip()))
    inc = st.get("einschliessen") or []
    if isinstance(inc, dict):
        begriffe += [(t, th) for th, ts in inc.items() for t in ts]
    else:
        begriffe += [(t, "Allgemein") for t in inc]
    return begriffe


def begriff_regex(term):
    """Kurze Begriffe und Abkürzungen (KI, OECD, NOOTS): exakt als ganzes Wort, Groß-/Kleinschreibung
    beachtet. Mehrwortbegriffe: ganze Wörter (mit optionalem Plural-s). Lange Einzelwörter:
    Teilwort-Suche, damit Komposita und Beugungen (Registermodernisierungsgesetz) treffen."""
    t = term.strip()
    if t.isupper() or len(t) <= 4:
        return re.compile(rf"(?<!\w){re.escape(t)}(?!\w)")
    if " " in t:
        return re.compile(rf"(?<!\w){re.escape(t)}s?(?!\w)", re.I)
    return re.compile(re.escape(t), re.I)


BOILERPLATE = re.compile(r"erschien zuerst auf|appeared first on|^%PDF|weiterlesen\s*$", re.I)


def brauchbar(text, titel=""):
    """Ist das ein echter Anriss aus dem Artikel? Nicht: zu kurz, nur der Titel noch einmal (Google News),
    WordPress-Floskel („erschien zuerst auf …“), Binärmüll aus PDF-Dateien."""
    t = (text or "").strip()
    if len(t) < 80 or BOILERPLATE.search(t) or "\ufffd" in t:
        return False
    if sum(c.isalpha() or c.isspace() for c in t) / len(t) < 0.7:
        return False
    if titel and fuzz.partial_ratio(titel.lower(), t.lower()) >= 90 and len(t) < len(titel) + 60:
        return False
    return True


def originalanriss(x):
    """Die ersten Sätze des Artikels selbst, sonst "". Google-News-Treffer haben keinen Artikeltext."""
    if "news.google.com" in x.get("url", ""):
        return ""
    kandidaten = [x.get("auszug", "")]
    if "(hib/" in x.get("text", ""):
        kandidaten.append(textanfang(x["text"]))
    for k in kandidaten:
        k = textanfang(k)
        if "bundestag.de" in x.get("url", ""):  # hib-Rubrik vorn: „Digitales und Staatsmodernisierung/Antwort Die …“
            k = re.sub(r"^[A-ZÄÖÜ][^.!?/]{2,80}/(?:Kleine Anfrage|Große Anfrage|[A-ZÄÖÜ][\wäöüß-]*)\s+(?=[A-ZÄÖÜ„\"])", "", k.strip())
        a = anriss(k)
        if brauchbar(a, x.get("titel", "")):
            return a
    return ""


def hole_text(url, get=None):
    """Lädt die Artikelseite und gibt den Haupttext zurück (ohne Navigation/Fußzeile)."""
    html = (get or (lambda u: requests.get(u, headers=UA, timeout=10).text))(url)
    if html.lstrip().startswith("%PDF"):  # verlinkte PDF-Datei (z. B. bei hib): kein lesbarer Text
        return ""
    m = re.search(r"<main\b.*?</main>", html, re.S | re.I) or re.search(r"<article\b.*?</article>", html, re.S | re.I)
    body = m.group(0) if m else html
    body = re.sub(r"<(script|style|nav|header|footer|aside|form)\b.*?</\1>", " ", body, flags=re.S | re.I)
    return strip_html(body)[:4000]


AMTLICH = ("Bundesregierung", "Bundestag", "Behörde", "Europa")  # hier zählt auch ein „nicht_allein“-Begriff allein


def keyword_filter(items, cfg):
    st = dict(cfg["stichworte"], min_treffer_streng=cfg.get("min_treffer_streng", 2))
    muster = [(begriff_regex(t), t, th) for t, th in lade_begriffe(cfg)]
    exc = [w.lower() for w in st.get("ausschliessen") or []]
    allein_nicht = set(st.get("nicht_allein") or [])
    out = []
    for it in items:
        text = f"{it['titel']} {it['auszug']} {it.get('text', '')}"
        treffer = [(t, th) for rx, t, th in muster if rx.search(text)]
        if treffer and it.get("kategorie") not in AMTLICH and all(t in allein_nicht for t, _ in treffer):
            treffer = []  # Presse mit nur „KI“: zu allgemein, zählt nur zusammen mit einem anderen Begriff
        if treffer and it.get("_streng"):
            # breite Quelle: mind. N verschiedene Begriffe, davon einer in Titel/Anriss
            kurz = f"{it['titel']} {it['auszug']}"
            im_kopf = any(rx.search(kurz) for rx, t, th in muster)
            if len({t for t, _ in treffer}) < st.get("min_treffer_streng", 2) or not im_kopf:
                treffer = []
        if (treffer or not muster) and not any(w in text.lower() for w in exc):
            it["treffer"] = sorted({t for t, _ in treffer})
            it["themenfelder"] = sorted({th for _, th in treffer})
            out.append(it)
    return out


FEEDBACK_PRAEFIX = "Nicht relevant:"
HINZU_PRAEFIX = "Artikel hinzufügen:"
VERTRAUT = ("OWNER", "MEMBER", "COLLABORATOR")
KATEGORIEN = ("Bundesregierung", "Bundestag", "Behörde", "Europa", "Presse", "Personal")


def lade_feedback(get=None):
    """Meldungen aus dem Dashboard, die als GitHub-Issues ankommen:
    - „Nicht relevant: <Titel>“ mit der Artikeladresse im Text (art = nicht_relevant)
    - „Artikel hinzufügen: …“ mit einer oder mehreren Adressen, optional „Kategorie:“ und „Titel:“ (art = hinzufuegen)
    Gezählt werden nur Issues von Repository-Mitgliedern, damit Fremde weder Artikel entfernen oder einschleusen
    noch der KI Text unterschieben können. Liefert [] ohne GITHUB_REPOSITORY/GITHUB_TOKEN (z. B. lokal)."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not get and not (repo and token):
        return []
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=100&sort=created&direction=desc"
    if get:
        daten = get(url)
    else:
        r = requests.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}, timeout=20)
        r.raise_for_status()
        daten = r.json()
    out = []
    for i in daten:
        titel = i.get("title", "")
        if "pull_request" in i or i.get("author_association") not in VERTRAUT:
            continue
        body = i.get("body") or ""
        urls = re.findall(r"https?://[^\s<>\"]+", body)
        basis = {"nummer": i["number"], "offen": i.get("state") == "open", "urls": urls, "url": urls[0] if urls else ""}
        if titel.startswith(FEEDBACK_PRAEFIX):
            out.append({**basis, "art": "nicht_relevant", "titel": titel[len(FEEDBACK_PRAEFIX):].strip()})
        elif titel.startswith(HINZU_PRAEFIX):
            out.append({**basis, "art": "hinzufuegen", "artikel": _hinzu_zeilen(body)})
    return out


def _hinzu_zeilen(body):
    """Je Zeile „Link | Blatt | Titel“ (Blatt und Titel optional). Ältere Meldungen: Links je Zeile und darunter
    „Kategorie: …“ / „Titel: …“ für alle (Titel nur bei einem einzigen Link)."""
    kat = re.search(r"^Kategorie:\s*(.+?)\s*$", body, re.M)
    vorgabe = re.search(r"^Titel:\s*(.+?)\s*$", body, re.M)
    standard = kat.group(1) if kat and kat.group(1) in KATEGORIEN else "Presse"
    artikel = []
    for zeile in body.splitlines():
        m = re.match(r"^\s*(https?://[^\s|<>\"]+)\s*(?:\|\s*([^|]*?)\s*)?(?:\|\s*(.*?)\s*)?$", zeile)
        if not m or any(a["url"] == m.group(1) for a in artikel):
            continue
        k = (m.group(2) or "").strip()
        artikel.append({"url": m.group(1), "kategorie": k if k in KATEGORIEN else standard, "titel": (m.group(3) or "").strip()})
    if vorgabe and len(artikel) == 1 and not artikel[0]["titel"]:
        artikel[0]["titel"] = vorgabe.group(1)
    return artikel


def _meta(html, *namen):
    """Inhalt des ersten passenden <meta property/name=…>-Tags (Reihenfolge der Attribute egal)."""
    import html as h
    for n in namen:
        for tag in re.findall(r"<meta\b[^>]*>", html, re.I):
            if re.search(rf"""(?:property|name|itemprop)\s*=\s*["']{re.escape(n)}["']""", tag, re.I):
                m = re.search(r"""content\s*=\s*(["'])(.*?)\1""", tag, re.I | re.S)
                if m and m.group(2).strip():
                    return h.unescape(m.group(2)).strip()
    return ""


def _lade_html(url):
    r = requests.get(url, headers={**UA, "User-Agent": "Mozilla/5.0 (Medienmonitor)"}, timeout=15)
    r.raise_for_status()
    if "charset" not in r.headers.get("content-type", "").lower():
        r.encoding = r.apparent_encoding  # sonst wird bei fehlender Angabe ISO-8859-1 angenommen (Umlaute kaputt)
    return r.text


def artikel_von_seite(url, cfg, kategorie="Presse", titel_vorgabe="", get=None):
    """Baut aus einer Artikelseite einen Eintrag (Titel, Anriss, Datum, Medium). Ist die Seite nicht abrufbar
    (Paywall, Sperre), entsteht ein Eintrag mit Titel aus der Meldung bzw. der Adresse."""
    import html as h
    eintrag = {"url": normalize_url(url), "quelle": "Manuell hinzugefügt", "kategorie": kategorie,
               "organisation": urlparse(url).netloc.removeprefix("www."), "titel": titel_vorgabe or url,
               "auszug": "", "datum": jetzt().isoformat(), "manuell": True}
    try:
        seite = (get or _lade_html)(url)
    except Exception as ex:
        print(f"Manuell: {url} nicht abrufbar ({ex}), nur mit Adresse übernommen", file=sys.stderr)
        seite = ""
    if seite:
        t = _meta(seite, "og:title", "twitter:title")
        if not t:
            m = re.search(r"<title[^>]*>(.*?)</title>", seite, re.S | re.I)
            t = h.unescape(strip_html(m.group(1))) if m else ""
        # „Kommune21 online | Kommune21 - E-Government …“ -> „Kommune21 online“
        org = re.split(r"\s+[|–—]\s+|\s+-\s+", _meta(seite, "og:site_name"))[0].strip() or eintrag["organisation"]
        # Mediennamen am Titelende abtrennen („Titel - Kommune21 online | …“, „Titel | SZ.de“)
        if t and org:
            t = re.split(rf"\s+[-|–—]\s+{re.escape(org)}", t)[0].strip()
        auszug = _meta(seite, "og:description", "description", "twitter:description")
        auszug = re.sub(r"^\((?:Bild|Foto|Quelle)[^)]*\)\s*", "", auszug)
        eintrag.update(titel=titel_vorgabe or t or url, auszug=auszug[:500], organisation=org)
        datum = _meta(seite, "article:published_time", "datePublished", "date", "dc.date")
        if not datum:
            m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', seite)
            datum = m.group(1) if m else ""
        try:
            d = datetime.fromisoformat(datum.replace("Z", "+00:00"))
            d = d if d.tzinfo else d.replace(tzinfo=timezone.utc)
            # Älter als die Aufbewahrungsfrist: Tagesdatum nehmen, sonst fiele der Artikel sofort wieder heraus
            if d >= jetzt() - timedelta(days=cfg.get("behalten_tage", 30)):
                eintrag["datum"] = d.astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
        eintrag["text"] = hole_text(url, lambda u: seite)
    treffer = keyword_filter([{**eintrag, "_streng": False}], {**cfg, "stichworte": {**cfg.get("stichworte", {}), "ausschliessen": []}})
    eintrag["treffer"] = treffer[0]["treffer"] if treffer else []
    eintrag["themenfelder"] = treffer[0]["themenfelder"] if treffer else []
    eintrag.update(relevanz=None, tonalitaet="unbewertet", thema="", zusammenfassung="")
    return eintrag


def manuell_hinzufuegen(bestand, gesehen, fb, cfg, get=None):
    """Offene „Artikel hinzufügen“-Meldungen übernehmen. Liefert (neue Einträge, erledigte Issue-Nummern)."""
    vorhanden = {a["url"] for a in bestand}
    neu, erledigt = [], []
    for f in fb:
        if f["art"] != "hinzufuegen" or not f["offen"]:
            continue
        for a in f["artikel"]:
            n = normalize_url(a["url"])
            if n in vorhanden:
                continue
            e = artikel_von_seite(a["url"], cfg, a["kategorie"], a["titel"], get)
            gesehen.pop(n, None)
            vorhanden.add(n)
            neu.append(e)
        erledigt.append(f["nummer"])
    return neu, erledigt


def schliesse_feedback(nummern):
    """Erledigte Meldungen schließen (bleiben als Beispiele für die KI erhalten)."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    for n in nummern:
        try:
            requests.patch(f"https://api.github.com/repos/{repo}/issues/{n}", json={"state": "closed"}, timeout=20,
                           headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        except Exception as ex:
            print(f"Issue #{n} nicht geschlossen: {ex}", file=sys.stderr)


def feedback_anwenden(bestand, gesehen, fb):
    """Gemeldete Artikel aus dem Bestand nehmen und als gesehen merken (kommen nicht wieder)."""
    weg = {f["url"] for f in fb if f["art"] == "nicht_relevant" and f["url"]}
    heute = jetzt().isoformat()
    for u in weg:
        gesehen.setdefault(u, heute)
    return [a for a in bestand if a["url"] not in weg]


def _feedback_sicher(fehler=None):
    """Feedback laden; ein Fehler bei GitHub darf den Lauf nicht stoppen."""
    try:
        return lade_feedback()
    except Exception as ex:
        print(f"Feedback nicht geladen: {ex}", file=sys.stderr)
        if fehler is not None:
            fehler.append(f"Feedback (GitHub-Issues): {str(ex)[:100]}")
        return []


def negativbeispiele(fb, n=30):
    fb = [f for f in fb if f["art"] == "nicht_relevant"]
    if not fb:
        return ""
    zeilen = "\n".join(f"- {f['titel']}" for f in fb[:n])
    return ("\n\nDer Nutzer hat diese Artikel als NICHT relevant markiert. Bewerte ähnliche Artikel "
            f"ebenfalls niedrig:\n{zeilen}")


def dedupe(neu, vorhanden):
    """Entfernt identische URLs und sehr ähnliche Titel (Agenturmeldungen)."""
    urls = {a["url"] for a in vorhanden}
    titel = [a["titel"] for a in vorhanden]
    out = []
    for it in neu:
        if it["url"] in urls:
            continue
        if any(fuzz.token_set_ratio(it["titel"], t) >= 92 for t in titel):
            continue
        urls.add(it["url"])
        titel.append(it["titel"])
        out.append(it)
    return out


SYSTEM = (
    "Du bewertest Presseartikel für ein Medienmonitoring. Antworte ausschließlich mit "
    "einem JSON-Objekt: {\"relevanz\": 0-100, \"tonalitaet\": \"positiv|neutral|negativ\", "
    "\"thema\": \"1-3 Wörter\", \"zusammenfassung\": \"max. 2 Sätze, deutsch\"}. "
    "Relevanz 0 = Fehltreffer (z. B. Namensverwechslung), 100 = zentral für das Beobachtungsziel."
)


class KontingentFehler(RuntimeError):
    """Gratis-Kontingent oder Dienst erschöpft: weitere Anfragen in diesem Lauf sind sinnlos."""


def _frage_anthropic(prompt, b):
    import anthropic

    msg = anthropic.Anthropic().messages.create(
        model=b["modell"], max_tokens=300, system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text


def _frage_gemini(prompt, b, post=requests.post, pause=time.sleep):
    """Fragt Gemini. Probiert bei „Modell unbekannt“ (404) die Ersatzmodelle aus `modell_alternativen`."""
    modelle = [m for m in [b["modell"]] + list(b.get("modell_alternativen") or []) if m not in b.setdefault("_unbekannt", set())]
    letzter_fehler = "kein Modell verfügbar"
    for modell in modelle:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{modell}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"parts": [{"text": prompt}]}],
            # Großzügiges Budget: Modelle mit „Denkphase“ zählen diese zur Ausgabegrenze
            "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 4000},
        }
        for versuch in range(2):  # bei 429 einmal kurz warten (Minutenlimit), dann aufgeben
            r = post(url, json=body, timeout=45, headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
            if r.status_code in (429, 503):
                if versuch == 0:
                    pause(20)
                    continue
                raise KontingentFehler(f"Gemini-Kontingent erschöpft oder Dienst überlastet (HTTP {r.status_code})")
            break
        if r.status_code == 404:
            b["_unbekannt"].add(modell)
            letzter_fehler = f"Modell „{modell}“ unbekannt (404)"
            print(letzter_fehler + ", versuche nächstes Modell.", file=sys.stderr)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Gemini HTTP {r.status_code} bei {modell}: {str(getattr(r, 'text', ''))[:200]}")
        data = r.json()
        kand = data.get("candidates") or []
        if not kand:
            raise RuntimeError(f"Keine Antwort von {modell}: {str(data.get('promptFeedback') or data)[:200]}")
        teile = (kand[0].get("content") or {}).get("parts") or []
        text = "".join(t.get("text", "") for t in teile if not t.get("thought"))
        if not text.strip():
            raise RuntimeError(f"Leere Antwort von {modell} (finishReason={kand[0].get('finishReason')})")
        return text
    raise RuntimeError(letzter_fehler)


def _prompt_artikel(it, laenge):
    return (f"Titel: {it['titel']}\nQuelle: {it['quelle']}\nAuszug: {it['auszug']}\n"
            f"Text: {it.get('text', '')[:laenge]}\nGefundene Suchbegriffe: {', '.join(it.get('treffer', [])) or '-'}")


def _uebernehme(it, d):
    it.update(relevanz=int(d["relevanz"]), tonalitaet=d.get("tonalitaet", "neutral"),
              thema=d.get("thema", ""), zusammenfassung=d.get("zusammenfassung", ""))


def ki_bewerten(items, cfg, frage=None):
    """Bewertet höchstens `max_ki_pro_lauf` Artikel, höchstens `max_ki_sekunden` lang. Mit `bewertung.batch` > 1
    werden mehrere Artikel in EINER Anfrage bewertet (spart das Tageskontingent). Bei erschöpftem Kontingent
    wird der Lauf sofort abgebrochen. Nicht bewertete Artikel bleiben „unbewertet“ und kommen später erneut dran."""
    b = cfg["bewertung"]
    gemini = b.get("anbieter", "gemini") == "gemini"
    if frage is None:
        frage = _frage_gemini if gemini else _frage_anthropic
    n = max(1, int(b.get("batch", 1)))
    ok, meldungen = [], []
    start = time.time()
    liste = items[: b["max_ki_pro_lauf"]]
    for i in range(0, len(liste), n):
        gruppe = liste[i:i + n]
        if time.time() - start > b.get("max_ki_sekunden", 420):
            meldungen.append("KI-Bewertung: Zeitbudget des Laufs erreicht, Rest folgt im nächsten Lauf.")
            break
        try:
            if n == 1:
                prompt = f"Beobachtungsziel: {cfg['thema']}{cfg.get('_negativ', '')}\n\n" + _prompt_artikel(gruppe[0], 1500)
                d = json.loads(re.search(r"\{.*\}", frage(prompt, b), re.S).group(0))
                _uebernehme(gruppe[0], d)
                ok.append(gruppe[0])
            else:
                prompt = (f"Beobachtungsziel: {cfg['thema']}{cfg.get('_negativ', '')}\n\nBewerte die folgenden {len(gruppe)} Artikel einzeln. "
                          'Antworte mit einem JSON-Array, ein Objekt je Artikel: [{"nr": 1, "relevanz": ..., '
                          '"tonalitaet": ..., "thema": ..., "zusammenfassung": ...}, ...]\n\n')
                prompt += "\n\n".join(f"### Artikel {k}\n" + _prompt_artikel(it, 700) for k, it in enumerate(gruppe, 1))
                arr = json.loads(re.search(r"\[.*\]", frage(prompt, b), re.S).group(0))
                for d in arr:
                    k = int(d["nr"]) - 1
                    if 0 <= k < len(gruppe) and "relevanz" in d and gruppe[k] not in ok:
                        _uebernehme(gruppe[k], d)
                        ok.append(gruppe[k])
        except KontingentFehler as ex:
            meldungen.append(f"KI-Bewertung abgebrochen: {ex}. Rest folgt im nächsten Lauf.")
            print(meldungen[-1], file=sys.stderr)
            break
        except Exception as ex:
            if len(meldungen) < 3:
                meldungen.append(f"KI-Bewertung: {str(ex)[:150]}")
            print(f"KI-Bewertung fehlgeschlagen für {gruppe[0]['url']}: {ex}", file=sys.stderr)
        if gemini:
            time.sleep(b.get("pause_sekunden", 4))  # Rate-Limit schonen
    return ok, meldungen


def quellenliste(cfg):
    """Alle konfigurierten Quellen (für die Übersicht im Dashboard)."""
    q = []
    for f in cfg.get("feeds", []):
        q.append(dict(name=f["name"], art="Feed", url=f["url"], kategorie=f.get("kategorie") or "Presse",
                      organisation=f.get("organisation") or "", streng=bool(f.get("streng"))))
    for g in cfg.get("google_news", []):
        d = g if isinstance(g, dict) else {"suche": g}
        q.append(dict(name=f"Google News: {d['suche'].strip(chr(34))}", art="Google-Suche", url="",
                      kategorie=d.get("kategorie") or "Presse", organisation=d.get("organisation") or "",
                      streng=bool(d.get("streng"))))
    return q


def _quellen_status(cfg, out, roh, treffer_urls, fehler):
    """Übersicht je Quelle inkl. Ergebnis des letzten Laufs; letzter Erfolg bleibt über Läufe erhalten."""
    alt = {}
    if out.exists():
        alt = {q["name"]: q for q in json.loads(out.read_text(encoding="utf-8")).get("quellen", [])}
    n = {}
    for x in roh:
        z = n.setdefault(x["quelle"], [0, 0])
        z[0] += 1
        z[1] += x["url"] in treffer_urls
    res = []
    for q in quellenliste(cfg):
        fe = next((f for f in fehler if f.startswith(q["name"] + ":")), None)
        o = alt.get(q["name"], {})
        q["letzter_lauf_neu"], q["letzter_lauf_treffer"] = n.get(q["name"], [0, 0])
        q["fehler"] = fe[len(q["name"]) + 2:][:150] if fe else ""
        q["zuletzt_ok"] = o.get("zuletzt_ok", "") if fe else jetzt().isoformat()
        res.append(q)
    return res


def _lade(out):
    if out.exists():
        d = json.loads(out.read_text(encoding="utf-8"))
        return d.get("artikel", []), d.get("gesehen", {}), d.get("fehler", [])
    return [], {}, []


def _speichere(out, cfg, bestand, gesehen, fehler, quellen=None):
    grenze = jetzt() - timedelta(days=cfg.get("behalten_tage", 30))
    gesehen = {u: d for u, d in gesehen.items() if datetime.fromisoformat(d) >= grenze}
    alle = [x for x in bestand if datetime.fromisoformat(x["datum"]) >= grenze]
    for x in alle:
        if "anriss" not in x:  # neue Artikel und einmalig der Altbestand
            x["anriss"] = originalanriss(x)
        x.pop("_vt", None)
        x.pop("_streng", None)
        x.pop("text", None)
    alle.sort(key=lambda x: x["datum"], reverse=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    if quellen is None and out.exists():  # Phase 2 lässt die Quellenübersicht unverändert
        quellen = json.loads(out.read_text(encoding="utf-8")).get("quellen", [])
    out.write_text(json.dumps({
        "aktualisiert": jetzt().isoformat(), "fehler": fehler, "quellen": quellen or [],
        "artikel": alle, "gesehen": gesehen,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    return alle


def suche(cfg, out, bestand=None, fetch=None, seite=None):
    """Phase 1 (schnell, ohne KI): Feeds holen, nach Suchbegriffen filtern, Treffer sofort speichern."""
    alt_bestand, gesehen, alt_fehler = _lade(out)
    bestand = alt_bestand if bestand is None else bestand
    roh, fehler = collect(cfg, fetch)
    gesamt_geholt = len(roh)
    fb = _feedback_sicher(fehler)
    bestand = feedback_anwenden(bestand, gesehen, fb)
    manuell, _ = manuell_hinzufuegen(bestand, gesehen, fb, cfg, seite)
    bestand = manuell + bestand
    for m in manuell:
        print(f"  Manuell hinzugefügt: {m['titel'][:80]}")
    if cfg.get("max_alter_tage"):
        grenze_neu = (jetzt() - timedelta(days=cfg["max_alter_tage"])).isoformat()
        roh = [x for x in roh if x["datum"] >= grenze_neu]

    # Schon bekannte Artikel (gespeichert oder bereits geprüft und aussortiert) überspringen
    bekannt = set(gesehen) | {a["url"] for a in bestand}
    frisch, urls = [], set()
    for x in roh:
        if x["url"] not in bekannt and x["url"] not in urls:
            urls.add(x["url"])
            frisch.append(x)
    roh = frisch

    # Optional: Volltext laden (z. B. hib-Titel sind sehr kurz)
    geladen = 0
    for x in roh:
        if x.get("_vt") and geladen < cfg.get("max_volltext_pro_lauf", 40):
            geladen += 1
            try:
                x["text"] = hole_text(x["url"], seite)
                if not brauchbar(x["auszug"], x["titel"]) and x["text"]:
                    x["auszug"] = anriss(textanfang(x["text"]))
            except Exception as ex:
                if len(fehler) < 8:
                    fehler.append(f"Volltext {x['url']}: {str(ex)[:100]}")

    gefiltert = keyword_filter(roh, cfg)
    treffer_urls = {x["url"] for x in gefiltert}
    neu = dedupe(gefiltert, bestand)
    # Treffer ohne echten Anriss (z. B. Kommune21: „Der Beitrag … erschien zuerst auf …“): Kurzbeschreibung von der
    # Artikelseite holen. Nur für Treffer, damit die Stichwortsuche selbst unverändert bleibt.
    holen = seite or (None if fetch else _lade_html)  # Tests mit `fetch`, aber ohne `seite`: kein Netz
    for n in neu:
        if not holen or geladen >= cfg.get("max_volltext_pro_lauf", 40):
            break
        if "news.google.com" in n["url"] or originalanriss(n):
            continue
        geladen += 1
        try:
            html = holen(n["url"])
            if html.lstrip().startswith("%PDF"):
                continue
            beschr = _meta(html, "og:description", "description", "twitter:description")
            if brauchbar(beschr, n["titel"]):
                n["auszug"] = beschr[:500]
        except Exception as ex:
            print(f"Anriss nicht geladen für {n['url']}: {ex}", file=sys.stderr)
    for n in neu:  # sofort sichtbar, die KI-Bewertung folgt in Phase 2
        n.update(relevanz=None, tonalitaet="unbewertet", thema="", zusammenfassung="")

    heute = jetzt().isoformat()
    neu_urls = {n["url"] for n in neu}
    for x in roh:  # ohne Suchbegriff oder Titel-Dublette: nicht noch einmal prüfen
        if x["url"] not in treffer_urls or x["url"] not in neu_urls:
            gesehen[x["url"]] = heute

    fehler += [f for f in alt_fehler if f.startswith("KI-Bewertung")]  # KI-Hinweise bleiben stehen
    alle = _speichere(out, cfg, neu + bestand, gesehen, fehler,
                      _quellen_status(cfg, out, roh, treffer_urls, fehler))

    pro = {}
    for x in roh:
        z = pro.setdefault(x["quelle"], [0, 0])
        z[0] += 1
        z[1] += x["url"] in treffer_urls
    for name, (n, t) in pro.items():
        print(f"  {name}: {n} neue Einträge, {t} mit Suchbegriff")
    if roh and not gefiltert:
        print("  Beispiele ohne Treffer:")
        for x in roh[:6]:
            print(f"    - {x['quelle']} | {x['titel'][:70]} | {(x.get('text') or x['auszug'])[:70]!r}")
    offen = [f["nummer"] for f in fb if f["offen"]]
    if offen:
        schliesse_feedback(offen)
        print(f"  {len(offen)} Meldung(en) aus dem Dashboard übernommen und geschlossen")
    print(f"SUCHE: {gesamt_geholt} geholt, {len(roh)} noch nicht geprüft, {len(gefiltert)} nach Stichwortfilter, "
          f"{len(neu)} neu gespeichert, {len(alle)} gesamt, {len(fehler)} Meldungen")
    return 0


def bewerten(cfg, out, bestand=None):
    """Phase 2 (kann dauern): gespeicherte, noch unbewertete Artikel von der KI bewerten lassen.
    Artikel unter `mindest_relevanz` werden entfernt. Schlägt die KI fehl, bleibt Phase 1 erhalten."""
    alt_bestand, gesehen, alt_fehler = _lade(out)
    bestand = alt_bestand if bestand is None else bestand
    fb = _feedback_sicher()
    bestand = feedback_anwenden(bestand, gesehen, fb)
    cfg = {**cfg, "_negativ": negativbeispiele(fb)}
    nachholen = [a for a in bestand if a.get("tonalitaet") == "unbewertet"]
    fehler = [f for f in alt_fehler if not f.startswith("KI-Bewertung")]
    if not nachholen:
        print("BEWERTUNG: nichts zu bewerten")
        _speichere(out, cfg, bestand, gesehen, fehler)
        return 0
    var = "GEMINI_API_KEY" if cfg["bewertung"].get("anbieter", "gemini") == "gemini" else "ANTHROPIC_API_KEY"
    if not os.environ.get(var):
        print(f"{var} fehlt, KI-Bewertung übersprungen.", file=sys.stderr)
        fehler.append(f"KI-Bewertung: {var} fehlt (Secret in GitHub anlegen und in scan.yml unter env eintragen).")
        _speichere(out, cfg, bestand, gesehen, fehler)
        return 0
    warteschlange = sorted(nachholen, key=lambda x: x["datum"], reverse=True)
    bewertet, ki_fehler = ki_bewerten(warteschlange, cfg)
    fehler += ki_fehler
    mind = cfg["bewertung"]["mindest_relevanz"]
    abgelehnt = {x["url"] for x in bewertet if x["relevanz"] < mind and not x.get("manuell")}  # manuelle bleiben
    heute = jetzt().isoformat()
    for x in bewertet:
        gesehen[x["url"]] = heute
    bestand = [a for a in bestand if a["url"] not in abgelehnt]
    _speichere(out, cfg, bestand, gesehen, fehler)
    print(f"BEWERTUNG: {len(bewertet)} von {len(nachholen)} bewertet, {len(abgelehnt)} unter Schwelle entfernt, "
          f"{len(nachholen) - len(bewertet)} offen, {len(fehler)} Meldungen")
    return 0


def lauf(cfg, out, bestand, ki, fetch=None, seite=None):
    suche(cfg, out, bestand, fetch, seite)
    return bewerten(cfg, out) if ki else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yml")
    ap.add_argument("--out", default="docs/data/articles.json")
    ap.add_argument("--phase", choices=["suche", "bewertung", "beide"], default="beide")
    ap.add_argument("--ohne-ki", action="store_true")
    a = ap.parse_args()
    cfg = yaml.safe_load(Path(a.config).read_text(encoding="utf-8"))
    out = Path(a.out)
    ki = cfg["bewertung"]["ki_aktiv"] and not a.ohne_ki
    if a.phase in ("suche", "beide"):
        suche(cfg, out)
    if a.phase in ("bewertung", "beide") and ki:
        bewerten(cfg, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
