import json
import sys
import tempfile
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scanner"))
import scan  # noqa: E402

NOW = format_datetime(datetime.now(timezone.utc))
FEED = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Beispiel GmbH stellt Beispielprodukt vor</title><link>https://a.de/x?utm_source=foo</link><description>Neu</description><pubDate>{NOW}</pubDate></item>
<item><title>Beispiel GmbH stellt Beispielprodukt vor!</title><link>https://b.de/y</link><description>Agenturmeldung</description><pubDate>{NOW}</pubDate></item>
<item><title>Gewinnspiel der Beispiel GmbH</title><link>https://c.de/z</link><description>Preise</description><pubDate>{NOW}</pubDate></item>
<item><title>Wetter morgen</title><link>https://d.de/w</link><description>Sonne</description><pubDate>{NOW}</pubDate></item>
</channel></rss>""".encode()

CFG = {
    "thema": "Test", "behalten_tage": 30,
    "stichworte": {"einschliessen": ["Beispiel GmbH"], "ausschliessen": ["Gewinnspiel"]},
    "feeds": [{"name": "Test", "url": "http://x/ok"}, {"name": "Kaputt", "url": "http://x/bad"}],
    "bewertung": {"ki_aktiv": False, "modell": "m", "mindest_relevanz": 40, "max_ki_pro_lauf": 5},
}


def fake_fetch(url):
    if url.endswith("bad"):
        raise RuntimeError("Timeout")
    return FEED


def test_pipeline():
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "a.json"
        scan.lauf(CFG, out, [], ki=False, fetch=fake_fetch)
        data = json.loads(out.read_text())
        assert len(data["artikel"]) == 1, data          # Dublette + Ausschluss + Fehltreffer entfernt
        assert data["artikel"][0]["url"] == "https://a.de/x"  # Tracking entfernt
        assert len(data["fehler"]) == 1                 # kaputte Quelle gemeldet, Lauf lief weiter
        scan.lauf(CFG, out, data["artikel"], ki=False, fetch=fake_fetch)
        assert len(json.loads(out.read_text())["artikel"]) == 1  # zweiter Lauf: keine Duplikate


def test_gemini():
    class R:
        def __init__(self, code, data=None): self.status_code, self._d = code, data
        def json(self): return self._d
        def raise_for_status(self): pass
    antworten = [R(429), R(200, {"candidates": [{"content": {"parts": [{"text": '{"relevanz": 80, "tonalitaet": "positiv", "thema": "Produkt", "zusammenfassung": "Ok."}'}]}}]})]
    import os; os.environ["GEMINI_API_KEY"] = "x"
    wartezeiten = []
    txt = scan._frage_gemini("p", {"modell": "m"}, post=lambda *a, **k: antworten.pop(0), pause=wartezeiten.append)
    assert wartezeiten == [20]  # nach 429 einmal gewartet
    items = [{"titel": "t", "quelle": "q", "auszug": "a", "url": "u"}]
    cfg = {"thema": "x", "bewertung": {"anbieter": "gemini", "max_ki_pro_lauf": 5, "pause_sekunden": 0}}
    out, fehler = scan.ki_bewerten(items, cfg, frage=lambda p, b: txt)
    assert not fehler
    assert out[0]["relevanz"] == 80 and out[0]["tonalitaet"] == "positiv"


def test_ki_fehler_und_limit():
    items = [{"titel": f"t{i}", "quelle": "q", "auszug": "", "url": f"u{i}"} for i in range(5)]
    cfg = {"thema": "x", "bewertung": {"anbieter": "anthropic", "max_ki_pro_lauf": 3}}
    def f(p, b):
        if "t1" in p: raise RuntimeError("quota")
        return '{"relevanz": 50, "tonalitaet": "neutral", "thema": "a", "zusammenfassung": "b"}'
    out, fehler = scan.ki_bewerten(items, cfg, frage=f)
    assert [x["url"] for x in out] == ["u0", "u2"]  # u1 fehlgeschlagen, u3/u4 über dem Limit: nicht gespeichert
    assert len(fehler) == 1


def test_alter_und_leere_stichworte():
    alt = format_datetime(datetime(2020, 1, 1, tzinfo=timezone.utc))
    feed = FEED.replace(NOW.encode(), alt.encode(), 1)  # erster Artikel wird alt
    cfg = {**CFG, "max_alter_tage": 14, "stichworte": {"einschliessen": [], "ausschliessen": ["Gewinnspiel"]}}
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "a.json"
        scan.lauf(cfg, out, [], ki=False, fetch=lambda u: feed if u.endswith("ok") else (_ for _ in ()).throw(RuntimeError("x")))
        titel = [a["titel"] for a in json.loads(out.read_text())["artikel"]]
        assert "Wetter morgen" in titel and not any("Gewinnspiel" in x for x in titel)
        urls = [a["url"] for a in json.loads(out.read_text())["artikel"]]
        assert "https://a.de/x" not in urls  # älter als 14 Tage: nicht aufgenommen
        assert "https://b.de/y" in urls


def test_paging():
    abgerufen = []
    def f(u):
        abgerufen.append(u)
        if "paged=3" in u: raise RuntimeError("404")
        return FEED
    cfg = {**CFG, "feeds": [{"name": "T", "url": "http://x/feed", "seiten": 5}], "google_news": []}
    items, fehler = scan.collect(cfg, f)
    assert abgerufen == ["http://x/feed", "http://x/feed?paged=2", "http://x/feed?paged=3"]
    assert not fehler  # fehlende tiefere Seite ist kein Fehler


def test_begriffe():
    m = lambda term, text: bool(scan.begriff_regex(term).search(text))
    assert m("KI", "Neue KI-Strategie") and not m("KI", "Kinder und Ski")
    assert not m("KI", "ki im Text")                 # Abkürzung: exakte Schreibweise
    assert m("OECD", "OECD-Studie") and not m("OECD", "oecdx")
    assert m("Statistik", "Die Agrarstatistik zeigt") and m("Statistik", "Statistiken")
    assert m("Registermodernisierung", "Registermodernisierungsgesetz")
    assert m("Data Act", "Der Data Act gilt") and not m("Data Act", "data actually")
    assert m("Open Data", "open data portal")
    assert m("Bundeswahlleiterin", "Die Bundeswahlleiterin sagte")


def test_excel():
    cfg = {"stichworte": {"datei": str(Path(__file__).resolve().parent.parent / "suchbegriffe.xlsx"),
                          "einschliessen": [], "ausschliessen": []}}
    b = scan.lade_begriffe(cfg)
    assert len(b) == 92 and ("Destatis", "Allgemein") in b
    items = [{"titel": "Bundeswahlleiterin legt Wahlstatistik vor", "auszug": ""},
             {"titel": "Kinder spielen Ski", "auszug": ""}]
    out = scan.keyword_filter(items, cfg)
    assert len(out) == 1 and "Bundeswahlleiterin" in out[0]["themenfelder"] and "Wahlstatistik" in out[0]["treffer"]


def test_gesehen_und_volltext():
    cfg = {**CFG, "stichworte": {"einschliessen": ["Statistik"], "ausschliessen": []},
           "feeds": [{"name": "T", "url": "http://x/ok", "volltext": True}], "google_news": [],
           "max_volltext_pro_lauf": 10}
    seite = lambda u: ("<html><nav>Statistik Menü</nav><main><p>Heute geht es um die Statistik der Löhne.</p></main>"
                       "<footer>Datenschutz</footer></html>") if "a.de" in u else "<main>Nichts Passendes</main>"
    aufrufe = []
    def s2(u):
        aufrufe.append(u); return seite(u)
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "a.json"
        scan.lauf(cfg, out, [], ki=False, fetch=fake_fetch, seite=s2)
        daten = json.loads(out.read_text())
        assert [a["url"] for a in daten["artikel"]] == ["https://a.de/x"]   # Treffer nur im Haupttext, Menü ignoriert
        assert "text" not in daten["artikel"][0] and "_vt" not in daten["artikel"][0]
        assert "https://d.de/w" in daten["gesehen"]                        # Fehltreffer gemerkt
        n = len(aufrufe)
        scan.lauf(cfg, out, daten["artikel"], ki=False, fetch=fake_fetch, seite=s2)
        assert len(aufrufe) == n                                           # zweiter Lauf: keine erneuten Seitenabrufe


def test_ki_abgelehnt_wird_nicht_wiederholt():
    cfg = {**CFG, "bewertung": {**CFG["bewertung"], "anbieter": "gemini", "ki_aktiv": True, "pause_sekunden": 0}}
    cfg["stichworte"] = {"einschliessen": ["Beispiel GmbH"], "ausschliessen": []}
    import os; os.environ["GEMINI_API_KEY"] = "x"
    aufrufe = []
    orig = scan._frage_gemini
    scan._frage_gemini = lambda p, b: (aufrufe.append(p), '{"relevanz": 5, "tonalitaet": "neutral", "thema": "", "zusammenfassung": ""}')[1]
    try:
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "a.json"
            scan.lauf(cfg, out, [], ki=True, fetch=fake_fetch)
            assert json.loads(out.read_text())["artikel"] == []            # unter mindest_relevanz
            n = len(aufrufe); assert n >= 1
            scan.lauf(cfg, out, [], ki=True, fetch=fake_fetch)
            assert len(aufrufe) == n                                       # nicht erneut an die KI geschickt
    finally:
        scan._frage_gemini = orig


def test_google_titel():
    assert scan.google_titel("Bürokratieabbau: Der Staat will es leichter machen - SZ.de") == \
        ("Bürokratieabbau: Der Staat will es leichter machen", "SZ.de")
    assert scan.google_titel("Jeder Vierte hat keinen Pass - Blaulichtreport-Saarland.de")[1] == "Blaulichtreport-Saarland.de"
    assert scan.google_titel("Statistik - Weniger Einschulungen - Tagesspiegel") == ("Statistik - Weniger Einschulungen", "Tagesspiegel")
    assert scan.google_titel("Titel ohne Medium") == ("Titel ohne Medium", None)


def test_google_dublette_aus_zwei_suchen():
    feed = lambda medium: f"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Projekt ProAIT sichert Verwaltungswissen - {medium}</title><link>https://news.google.com/rss/articles/{medium}</link>
<description>x</description><pubDate>{NOW}</pubDate></item></channel></rss>""".encode()
    cfg = {**CFG, "feeds": [], "stichworte": {"einschliessen": ["Verwaltungswissen"], "ausschliessen": []},
           "google_news": [{"suche": "site:a.de", "organisation": "IT-Planungsrat"}, {"suche": "site:b.de", "organisation": "Background"}]}
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "a.json"
        scan.lauf(cfg, out, [], ki=False, fetch=lambda u: feed("IT-Planungsrat" if "a.de" in u else "Tagesspiegel Background"))
        artikel = json.loads(out.read_text())["artikel"]
        assert len(artikel) == 1 and artikel[0]["titel"] == "Projekt ProAIT sichert Verwaltungswissen"


def test_feedback():
    issues = [
        {"number": 1, "state": "open", "title": "Nicht relevant: Inflation sinkt", "body": "https://a.de/x\n\nText",
         "author_association": "OWNER"},
        {"number": 2, "state": "open", "title": "Nicht relevant: Fremd", "body": "https://b.de/y", "author_association": "NONE"},
        {"number": 3, "state": "closed", "title": "Anderes Thema", "body": "https://c.de", "author_association": "OWNER"},
        {"number": 4, "state": "open", "title": "Nicht relevant: PR", "body": "", "author_association": "OWNER", "pull_request": {}},
    ]
    fb = scan.lade_feedback(get=lambda u: issues)
    assert [f["nummer"] for f in fb] == [1]                      # nur eigene Meldungen, keine PRs/anderen Issues
    assert fb[0]["url"] == "https://a.de/x" and fb[0]["titel"] == "Inflation sinkt"
    gesehen = {}
    rest = scan.feedback_anwenden([{"url": "https://a.de/x"}, {"url": "https://b.de/y"}], gesehen, fb)
    assert [a["url"] for a in rest] == ["https://b.de/y"] and "https://a.de/x" in gesehen
    assert "Inflation sinkt" in scan.negativbeispiele(fb) and scan.negativbeispiele([]) == ""
    prompts = []
    scan.ki_bewerten([{"titel": "t", "quelle": "q", "auszug": "", "url": "u"}],
                     {"thema": "x", "_negativ": scan.negativbeispiele(fb), "bewertung": {"anbieter": "anthropic", "max_ki_pro_lauf": 5}},
                     frage=lambda p, b: (prompts.append(p), '{"relevanz": 5}')[1])
    assert "Inflation sinkt" in prompts[0]


SEITE = """<html><head><meta property="og:title" content="Registermodernisierung als Strukturreform">
<meta content="Der St&auml;dtetag fordert eine Neuordnung." name="description">
<meta property="og:site_name" content="Kommune21"><meta property="article:published_time" content="{datum}">
</head><body><nav>Menü</nav><main><p>Die Registermodernisierung soll Verwaltung vereinfachen.</p></main></body></html>"""


def test_manuell_hinzufuegen():
    issues = [
        {"number": 5, "state": "open", "title": "Artikel hinzufügen: https://k21.de/a", "author_association": "OWNER",
         "body": "https://k21.de/a?utm_source=x\n\nKategorie: Behörde\nTitel: Eigener Titel\n\nAus dem Medienmonitor."},
        {"number": 6, "state": "open", "title": "Artikel hinzufügen: 2 Artikel", "author_association": "OWNER",
         "body": "https://k21.de/b | Unsinn\nhttps://k21.de/kaputt | Europa | Titel mit | Strich\n\nAus dem Medienmonitor (je Zeile: Link | Blatt | Titel)."},
        {"number": 7, "state": "closed", "title": "Artikel hinzufügen: https://k21.de/c", "author_association": "OWNER", "body": "https://k21.de/c"},
        {"number": 8, "state": "open", "title": "Artikel hinzufügen: https://boese.de", "author_association": "NONE", "body": "https://boese.de"},
    ]
    fb = scan.lade_feedback(get=lambda u: issues)
    assert [f["nummer"] for f in fb] == [5, 6, 7]                      # Fremde zählen nicht
    assert fb[0]["artikel"] == [{"url": "https://k21.de/a?utm_source=x", "kategorie": "Behörde", "titel": "Eigener Titel"}]  # altes Format
    assert fb[1]["artikel"] == [{"url": "https://k21.de/b", "kategorie": "Presse", "titel": ""},      # unbekanntes Blatt -> Presse
                                {"url": "https://k21.de/kaputt", "kategorie": "Europa", "titel": "Titel mit | Strich"}]
    heute = datetime.now(timezone.utc).isoformat()
    def seite(u):
        if "kaputt" in u: raise RuntimeError("403")
        return SEITE.format(datum=heute)
    cfg = {**CFG, "stichworte": {"einschliessen": ["Registermodernisierung"], "ausschliessen": []}}
    gesehen = {"https://k21.de/b": "x"}
    neu, erledigt = scan.manuell_hinzufuegen([], gesehen, fb, cfg, get=seite)
    assert erledigt == [5, 6] and [e["url"] for e in neu] == ["https://k21.de/a", "https://k21.de/b", "https://k21.de/kaputt"]
    a, b, kaputt = neu
    assert a["titel"] == "Eigener Titel" and a["kategorie"] == "Behörde" and a["manuell"]
    assert b["titel"] == "Registermodernisierung als Strukturreform" and b["organisation"] == "Kommune21"
    assert b["auszug"] == "Der Städtetag fordert eine Neuordnung." and b["datum"].startswith(heute[:10])
    assert b["treffer"] == ["Registermodernisierung"] and b["tonalitaet"] == "unbewertet"
    assert "https://k21.de/b" not in gesehen                          # war gesehen, wird trotzdem aufgenommen
    assert kaputt["titel"] == "Titel mit | Strich" and kaputt["kategorie"] == "Europa"  # Seite gesperrt: Titel aus der Meldung
    assert kaputt["organisation"] == "k21.de"
    neu2, _ = scan.manuell_hinzufuegen(neu, gesehen, fb, cfg, get=seite)
    assert neu2 == []                                                  # schon im Bestand: nicht doppelt


def test_manuell_altes_datum_und_bewertung():
    e = scan.artikel_von_seite("https://x.de/alt", CFG, get=lambda u: SEITE.format(datum="2019-05-01T10:00:00Z"))
    assert e["datum"][:4] != "2019"                                    # sonst fiele er sofort aus dem Bestand
    cfg = {**CFG, "bewertung": {**CFG["bewertung"], "anbieter": "gemini", "ki_aktiv": True, "pause_sekunden": 0}}
    import os; os.environ["GEMINI_API_KEY"] = "x"
    orig = scan._frage_gemini
    scan._frage_gemini = lambda p, b: '{"relevanz": 5, "tonalitaet": "neutral", "thema": "", "zusammenfassung": "s"}'
    try:
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "a.json"
            scan._speichere(out, cfg, [e], {}, [])
            scan.bewerten(cfg, out)
            artikel = json.loads(out.read_text())["artikel"]
            assert len(artikel) == 1 and artikel[0]["relevanz"] == 5  # manuell: bleibt trotz niedriger Relevanz
    finally:
        scan._frage_gemini = orig


def test_originalanriss():
    gut = "Der Deutsche Städtetag fordert, die Registermodernisierung für eine Neuordnung gewachsener Verwaltungsstrukturen zu nutzen. Weiterer Satz. Dritter Satz."
    assert scan.originalanriss({"url": "https://k21.de/a", "titel": "Registermodernisierung", "auszug": gut}).endswith("Weiterer Satz.")
    assert scan.originalanriss({"url": "https://news.google.com/rss/articles/X", "titel": "T", "auszug": gut}) == ""   # Google: kein Artikeltext
    k21 = "Der Beitrag Geodaten innovativ nutzen erschien zuerst auf Kommune21 online | Kommune21 - E-Government, Internet und Informationstechnik."
    assert scan.originalanriss({"url": "https://k21.de/b", "titel": "Geodaten innovativ nutzen", "auszug": k21}) == ""
    pdf = "%PDF-1.7 %\ufffd\ufffd 158 0 obj 6778 endobj 3 0 obj > stream x\ufffd\ufffd=ێ%7n\ufffd\ufffd\ufffd]֍\ufffd \ufffd\ufffd\ufffdt# " * 3
    assert scan.originalanriss({"url": "https://bundestag.de/x", "titel": "T", "auszug": pdf}) == ""
    titel = "Bürokratieabbau in der EU: Brüssel muss härter arbeiten, sagt der Normenkontrollrat"
    assert scan.originalanriss({"url": "https://x.de/a", "titel": titel, "auszug": titel + " Handelsblatt"}) == ""   # nur der Titel
    hib = "Kopfzeile Menü (hib/STO) Die Bundesregierung will mit dem Programm Ende-zu-Ende-Digitalisierung die Verwaltung modernisieren. Das geht aus einer Antwort hervor."
    assert scan.originalanriss({"url": "https://bundestag.de/h", "titel": "Antwort", "auszug": "", "text": hib}).startswith("Die Bundesregierung")
    assert scan.hole_text("https://x.de/a.pdf", lambda u: "%PDF-1.7 binär") == ""
    rubrik = "Digitales und Staatsmodernisierung/Antwort Die Bundesregierung will mit dem Programm die Verwaltung modernisieren. Das geht aus einer Antwort hervor."
    assert scan.originalanriss({"url": "https://www.bundestag.de/presse/hib/1", "titel": "T", "auszug": rubrik}).startswith("Die Bundesregierung")
    kleine = "Inneres/Kleine Anfrage Die Fraktion fragt nach dem Stand der Registermodernisierung in den Ländern und Kommunen. Zweiter Satz folgt."
    assert scan.originalanriss({"url": "https://www.bundestag.de/presse/hib/2", "titel": "T", "auszug": kleine}).startswith("Die Fraktion")


def test_anriss_von_seite_fuer_treffer():
    feed = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Geodaten innovativ nutzen</title><link>https://k21.de/geo</link>
<description>Der Beitrag Geodaten innovativ nutzen erschien zuerst auf Kommune21.</description><pubDate>{NOW}</pubDate></item>
<item><title>Wetter morgen</title><link>https://k21.de/wetter</link><description>Der Beitrag Wetter erschien zuerst auf Kommune21.</description><pubDate>{NOW}</pubDate></item>
</channel></rss>""".encode()
    beschr = "Die Stadt nutzt Geodaten, um Flächenpotenziale schneller zu erkennen und Planungsverfahren zu beschleunigen. Ein Pilotprojekt startet im Frühjahr."
    abgerufen = []
    def seite(u):
        abgerufen.append(u)
        return f'<html><head><meta property="og:description" content="{beschr}"></head><body>x</body></html>'
    cfg = {**CFG, "feeds": [{"name": "K21", "url": "http://x/ok"}], "google_news": [],
           "stichworte": {"einschliessen": ["Geodaten"], "ausschliessen": []}}
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "a.json"
        scan.lauf(cfg, out, [], ki=False, fetch=lambda u: feed, seite=seite)
        a = json.loads(out.read_text())["artikel"]
        assert abgerufen == ["https://k21.de/geo"]                       # nur der Treffer, nicht „Wetter“
        assert a[0]["auszug"] == beschr and a[0]["anriss"] == beschr


def test_nicht_allein():
    cfg = {"stichworte": {"einschliessen": ["KI", "Datenschutz"], "ausschliessen": [], "nicht_allein": ["KI"]}}
    items = [{"titel": "KI-Gipfel in Paris", "auszug": ""},
             {"titel": "KI und Datenschutz", "auszug": ""},
             {"titel": "Datenschutz im Netz", "auszug": ""}]
    assert [x["titel"] for x in scan.keyword_filter(items, cfg)] == ["KI und Datenschutz", "Datenschutz im Netz"]
    amtlich = [{"titel": "KI-Gipfel in Paris", "auszug": "", "kategorie": "Behörde"}]
    assert len(scan.keyword_filter(amtlich, cfg)) == 1                 # amtliche Quelle: „KI“ allein genügt


if __name__ == "__main__":
    test_gemini()
    test_ki_fehler_und_limit()
    test_alter_und_leere_stichworte()
    test_paging()
    test_begriffe()
    test_excel()
    test_gesehen_und_volltext()
    test_ki_abgelehnt_wird_nicht_wiederholt()
    test_pipeline()
    test_google_titel()
    test_google_dublette_aus_zwei_suchen()
    test_feedback()
    test_manuell_hinzufuegen()
    test_manuell_altes_datum_und_bewertung()
    test_originalanriss()
    test_anriss_von_seite_fuer_treffer()
    test_nicht_allein()
    print("OK")
