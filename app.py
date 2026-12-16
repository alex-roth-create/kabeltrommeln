"""Mehrweg-Kabeltrommeln – Streamlit-App.
Start: streamlit run app.py
DB:    SQLite (Standard) oder PostgreSQL via Umgebungsvariable
       DATABASE_URL=postgresql+psycopg2://user:pw@host:5432/db
"""
import io, os, re
from datetime import date, datetime, timedelta

import bcrypt
import pandas as pd
import streamlit as st
from dateutil.relativedelta import relativedelta
from sqlalchemy import (Boolean, Column, Date, DateTime, ForeignKeyConstraint, Index, Integer, LargeBinary,
                        MetaData, String, Table, Text, UniqueConstraint, create_engine, event,
                        func, inspect, insert, select, text, update)
from sqlalchemy.exc import IntegrityError

# ------------------------------------------------------------------ DB
DB_URL = os.getenv("DATABASE_URL", "sqlite:///kabeltrommeln.db")
engine = create_engine(DB_URL, future=True)
if DB_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _fk(dbapi, _):
        dbapi.execute("PRAGMA foreign_keys=ON")

md = MetaData()
benutzer = Table("benutzer", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("email", String(255), nullable=False, unique=True),
    Column("passwort_hash", String(255), nullable=False),
    Column("rolle", String(20), nullable=False),
    Column("aktiv", Boolean, nullable=False, default=True),
    Column("firmen", String(255)),  # Sichtbare Firmen (nur Vertrieb): "*" = alle, sonst "70,71"
    Column("erstellt_am", DateTime, nullable=False, default=datetime.now))
kunden = Table("kunden", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("firma", String(2), nullable=False),
    Column("kundennummer", String(30), nullable=False),
    Column("kundenname", String(200), nullable=False),
    Column("ansprechpartner", String(200)),
    Column("email", String(255)),
    Column("versand_aktiv", Boolean, nullable=False, default=False),
    UniqueConstraint("firma", "kundennummer", name="uq_kunde_firma_knr"))
# Aktiv = Trommel ist beim Kunden (Offen oder bereits Verrechnet)
AKTIV_SQL = "status IN ('Offen','Verrechnet')"
bewegungen = Table("trommelbewegungen", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("firma", String(2), nullable=False),
    Column("kundennummer", String(30), nullable=False),
    Column("auftragsnummer", String(50), nullable=False),
    Column("trommelnummer", String(50), nullable=False),
    Column("auftragsdatum", Date, nullable=False),
    Column("mietzeit_bis", Date, nullable=False),
    Column("infotext", Text),
    Column("eingangsdatum", Date),
    Column("status", String(20), nullable=False, default="Offen"),
    # Status: Offen | Verrechnet | Eingegangen | Gutschrift offen | Gutschrift erstellt
    Column("verrechnungsdatum", Date),
    Column("verrechnungsnummer", String(50)),
    Column("gutschriftsdatum", Date),
    Column("gutschriftsnummer", String(50)),
    Column("stornogrund", Text),
    Column("erstellt_am", DateTime, nullable=False, default=datetime.now),
    ForeignKeyConstraint(["firma", "kundennummer"], ["kunden.firma", "kunden.kundennummer"]),
    # Regel 2: DB-seitig nur EIN offener Vorgang je Trommel
    Index("uq_aktive_trommel", "trommelnummer", unique=True,
          sqlite_where=text(AKTIV_SQL), postgresql_where=text(AKTIV_SQL)))
# Vorbereitung E-Mail-Versand (Protokoll, welche Trommeln wann gemeldet wurden)
versandprotokoll = Table("versandprotokoll", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("firma", String(2), nullable=False),
    Column("kundennummer", String(30), nullable=False),
    Column("empfaenger", String(255)),
    Column("gesendet_am", DateTime, default=datetime.now),
    Column("trommelnummern", Text),
    Column("art", String(20)),  # manuell / automatisch
    Column("gesendet_von", String(255)),
    ForeignKeyConstraint(["firma", "kundennummer"], ["kunden.firma", "kunden.kundennummer"]))

# Änderungsprotokoll: wer hat wann was gemacht
protokoll = Table("protokoll", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("zeit", DateTime, nullable=False),
    Column("benutzer", String(255)), Column("aktion", String(60), nullable=False),
    Column("firma", String(2)), Column("kundennummer", String(30)), Column("trommelnummer", String(50)),
    Column("bewegung_id", Integer), Column("details", Text),
    Index("ix_protokoll_bewegung", "bewegung_id"))

# Eingänge, die nicht gebucht werden konnten (Trommel nicht vorhanden / nicht beim Kunden)
eingang_fehler = Table("eingang_fehler", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("zeit", DateTime, nullable=False), Column("benutzer", String(255)),
    Column("trommelnummer", String(50), nullable=False), Column("eingangsdatum", Date),
    Column("grund", Text), Column("status", String(20), nullable=False, default="Offen"),
    Column("erledigt_am", DateTime), Column("erledigt_von", String(255)), Column("bemerkung", Text),
    Index("ix_eingang_fehler_status", "status"))

# Dokumenteinstellungen je Firma (PDF-Mahnlisten): Fußzeile, Infotext, Logo
dokumente = Table("firmen_dokumente", md,
    Column("firma", String(2), primary_key=True),
    Column("fusszeile", Text), Column("infotext", Text),
    Column("logo", LargeBinary), Column("logo_name", String(255)),
    Column("bezeichnung", String(100)),
    Column("mietdauer_monate", Integer),          # Standard 6
    Column("verrechnung_nach_monate", Integer))   # Anzeige unter "Verrechnung" nach X Monaten (Standard 6)

def init_db():
    """Tabellen anlegen/erweitern. Der Cache hängt an der Tabellenliste, damit neue Tabellen nach einem Update sofort angelegt werden."""
    return _init_db(",".join(sorted(md.tables)))

@st.cache_resource
def _init_db(schema_key):
    md.create_all(engine)
    # Migration für bestehende Datenbanken (neue Spalten + neuer Index)
    have = {c["name"] for c in inspect(engine).get_columns("trommelbewegungen")}
    have_d = {c["name"] for c in inspect(engine).get_columns("firmen_dokumente")}
    with engine.begin() as c:
        for name, typ in (("verrechnungsdatum", "DATE"), ("verrechnungsnummer", "VARCHAR(50)"),
                          ("gutschriftsdatum", "DATE"), ("gutschriftsnummer", "VARCHAR(50)"), ("stornogrund", "TEXT")):
            if name not in have:
                c.execute(text(f"ALTER TABLE trommelbewegungen ADD COLUMN {name} {typ}"))
        for name, typ in (("bezeichnung", "VARCHAR(100)"), ("mietdauer_monate", "INTEGER"),
                          ("verrechnung_nach_monate", "INTEGER")):
            if name not in have_d:
                c.execute(text(f"ALTER TABLE firmen_dokumente ADD COLUMN {name} {typ}"))
        if "firmen" not in {x["name"] for x in inspect(engine).get_columns("benutzer")}:
            c.execute(text("ALTER TABLE benutzer ADD COLUMN firmen VARCHAR(255)"))
            c.execute(text("UPDATE benutzer SET firmen='*'"))  # bestehende Benutzer behalten Zugriff auf alle Firmen
        c.execute(text("DROP INDEX IF EXISTS uq_offene_trommel"))
        c.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_aktive_trommel ON trommelbewegungen "
                       f"(trommelnummer) WHERE {AKTIV_SQL}"))
    if os.getenv("DEMO") == "1": demo_seed()
    with engine.begin() as c:  # Standardfirmen sicherstellen (D1: Verrechnung nach 5 Monaten, alle anderen nach 6)
        for fnr, vn in (("70", 6), ("71", 6), ("73", 6), ("C1", 6), ("D1", 5), ("D9", 6)):
            if not c.execute(select(dokumente.c.firma).where(dokumente.c.firma == fnr)).first():
                c.execute(insert(dokumente).values(firma=fnr, bezeichnung="", mietdauer_monate=6, verrechnung_nach_monate=vn))
    return True

DEMO_PW = "Demo-Passwort-2026"
DEMO_INFO = ("Die Mehrweg-Kabeltrommeln sind bis zum Ende der Mietzeit zurückzugeben. Trommeln, die nicht rechtzeitig "
             "zurückgegeben werden, werden in vollem Umfang verrechnet. Wird die Trommel nach der Verrechnung "
             "zurückgegeben, erfolgt eine anteilige Gutschrift.")

def demo_seed():
    """Demo-Modus (Umgebungsvariable DEMO=1): füllt eine LEERE Datenbank mit Beispieldaten für Präsentationen."""
    import random
    rnd = random.Random(7)
    with engine.begin() as c:
        if c.execute(select(func.count()).select_from(benutzer)).scalar(): return
        pw = hash_pw(DEMO_PW)
        for em, rolle, fi in (("admin@demo.at", "Admin", "*"), ("verwaltung@demo.at", "Verwaltung", "*"),
                              ("vertrieb@demo.at", "Vertrieb", "70,71"), ("wareneingang@demo.at", "Wareneingang", "*")):
            c.execute(insert(benutzer).values(email=em, passwort_hash=pw, rolle=rolle, aktiv=True, firmen=fi))
        namen = ["Elektro Huber", "Elektro Gruber", "Bau Steiner", "Installationen Berger", "Elektrotechnik Wagner",
                 "Haustechnik Müller", "Solar Pichler", "Energie Maier", "Netzbau Hofer", "Tiefbau Leitner"]
        orte = ["Wien", "Graz", "Linz", "Salzburg", "Innsbruck", "Klagenfurt", "Münster", "St. Pölten"]
        ansp = ["Max Mustermann", "Anna Beispiel", "Peter Huber", "Lisa Gruber", "Thomas Berger", "Julia Wagner"]
        infos = ["Baustelle Münster", "Direktlieferung", "Abholung Lager", "Neubau Siedlung", "Hauptleitung",
                 "Reparatur", "Fotovoltaik-Anlage", "Industriehalle", "Kundenlager", "Sonderbestellung", "", ""]
        kd = []
        for f in ("70", "71", "73", "D9", "C1", "D1"):
            for n in sorted(rnd.sample(range(10, 60), 8)):
                mail = f"trommeln{n}@kunde-{f.lower()}.at" if n % 4 else ""
                c.execute(insert(kunden).values(firma=f, kundennummer=str(n),
                    kundenname=f"{rnd.choice(namen)} {rnd.choice(orte)} GmbH", ansprechpartner=rnd.choice(ansp),
                    email=mail, versand_aktiv=bool(mail)))
                kd.append((f, str(n)))
            c.execute(insert(dokumente).values(firma=f, infotext=DEMO_INFO, bezeichnung=f"Beispiel Elektrohandel {f}",
                mietdauer_monate=6, verrechnung_nach_monate=5,
                fusszeile=f"Beispiel Elektrohandel {f} GmbH · Musterstraße 1 · 1010 Wien\nTel. +43 1 234 567 · office@beispiel.at"))
        heute = date.today()
        ago = lambda a, b: heute - timedelta(days=rnd.randint(a, b))
        for i, t in enumerate(rnd.sample(range(1000, 1400), 200)):
            f, k = rnd.choice(kd); x = rnd.random()
            if x < .12:  # zurückgekommen, ohne Verrechnung -> Historie
                d = ago(20, 400)
                extra = dict(status="Eingegangen", eingangsdatum=min(heute, d + timedelta(days=rnd.randint(5, 170))))
            elif x < .20:  # verrechnet und danach zurückgekommen -> Gutschrift
                d = ago(200, 420); vd = min(heute, mietzeit_bis(d) + timedelta(days=rnd.randint(1, 5)))
                ein = min(heute, vd + timedelta(days=rnd.randint(1, 12)))
                extra = dict(status="Gutschrift offen", eingangsdatum=ein, verrechnungsdatum=vd, verrechnungsnummer=f"RE-{2600000 + i}")
                if x >= .17:
                    extra.update(status="Gutschrift erstellt", gutschriftsdatum=min(heute, ein + timedelta(days=2)),
                                 gutschriftsnummer=f"GS-{2700000 + i}")
            elif x < .40:  # verrechnet, noch beim Kunden
                d = ago(200, 420)
                extra = dict(status="Verrechnet", verrechnungsdatum=min(heute, mietzeit_bis(d) + timedelta(days=rnd.randint(1, 5))),
                             verrechnungsnummer=f"RE-{2600000 + i}")
            elif x < .60: d = ago(195, 420); extra = dict(status="Offen")  # Mietzeit überschritten
            else: d = ago(0, 175); extra = dict(status="Offen")  # aktuell
            c.execute(insert(bewegungen).values(firma=f, kundennummer=k, auftragsnummer=str(470000 + i * 7),
                trommelnummer=f"TR-{t}", auftragsdatum=d, mietzeit_bis=mietzeit_bis(d), infotext=rnd.choice(infos), **extra))

def q(sql, **p):
    with engine.connect() as c:
        return pd.read_sql(text(sql), c, params=p)

# ------------------------------------------------------------------ Rechte
ROLES = ["Admin", "Verwaltung", "Vertrieb", "Wareneingang"]
PERM = {
    "ausgang": {"Admin", "Verwaltung"}, "eingang": {"Admin", "Verwaltung", "Wareneingang"},
    "fehler_sehen": {"Admin", "Verwaltung", "Wareneingang"}, "fehler_bearbeiten": {"Admin", "Verwaltung"},
    "trommel_import": {"Admin", "Verwaltung"},
    "verrechnung": {"Admin", "Verwaltung"}, "gutschrift": {"Admin", "Verwaltung"},
    "kunden": {"Admin", "Verwaltung", "Vertrieb"}, "kunden_import": {"Admin", "Verwaltung"},
    "lesen": {"Admin", "Verwaltung", "Vertrieb"}, "benutzer": {"Admin"}, "dokumente": {"Admin"}, "protokoll": {"Admin"},
    "korrektur": {"Admin", "Verwaltung"}, "versandlog": {"Admin", "Verwaltung"},
}
class Forbidden(Exception): ...

def require(perm):
    """Serverseitige Prüfung – in JEDER schreibenden Funktion aufgerufen. Rolle wird frisch aus der DB gelesen."""
    uid = st.session_state.get("uid")
    if not uid: raise Forbidden("Nicht angemeldet.")
    with engine.connect() as c:
        r = c.execute(select(benutzer.c.rolle, benutzer.c.aktiv, benutzer.c.firmen).where(benutzer.c.id == uid)).first()
    if not r or not r.aktiv or r.rolle not in PERM[perm]:
        raise Forbidden("Keine Berechtigung für diese Aktion.")
    return r

def erlaubte_firmen(u):
    """None = alle Firmen sichtbar, sonst Liste. Nur Vertrieb kann eingeschränkt sein (ohne Eintrag = keine Firma)."""
    if u.rolle != "Vertrieb": return None
    f = (u.firmen or "").strip() if isinstance(u.firmen, str) else ""
    if f == "*": return None
    return [x for x in f.split(",") if x]

def nur_erlaubt(df, u, col="firma"):
    fl = erlaubte_firmen(u)
    return df if fl is None else df[df[col].isin(fl)]

def alle_firmen():
    return q("SELECT firma FROM kunden UNION SELECT firma FROM trommelbewegungen "
             "UNION SELECT firma FROM firmen_dokumente ORDER BY firma").firma.tolist()

def firmen_regeln():
    """{firma: (Mietdauer in Monaten, Verrechnung nach Monaten)}; ohne Eintrag gilt (6, 6)."""
    with engine.connect() as c:
        rows = c.execute(select(dokumente.c.firma, dokumente.c.mietdauer_monate,
                                dokumente.c.verrechnung_nach_monate)).fetchall()
    return {r.firma: (r.mietdauer_monate or 6, r.verrechnung_nach_monate or 6) for r in rows}

def mietdauer(firma, regeln=None):
    return (regeln if regeln is not None else firmen_regeln()).get(firma, (6, 6))[0]

def firmen_wert(rolle, sel):
    return "*" if rolle != "Vertrieb" or "Alle" in sel else ",".join(sorted(sel))

# ------------------------------------------------------------------ Hilfen
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
def hash_pw(pw): return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()
def check_pw(pw, h):
    try: return bcrypt.checkpw(pw.encode(), h.encode())
    except Exception: return False
def pw_error(pw, pw2):
    if len(pw) < 10: return "Das Passwort muss mindestens 10 Zeichen lang sein."
    if pw != pw2: return "Die Passwörter stimmen nicht überein."
def norm_firma(s): return (s or "").strip().upper()
def norm_knr(s): return (s or "").strip()
def mietzeit_bis(d, monate=6): return d + relativedelta(months=monate)
def fmt(d): return d.strftime("%d.%m.%Y") if isinstance(d, (date, datetime)) and not pd.isna(d) else ""
def parse_date(s):
    s = str(s).strip()
    for f in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y", "%d/%m/%Y"):
        try: return datetime.strptime(s, f).date()
        except ValueError: pass
    return None
def truthy(s): return str(s).strip().lower() in {"ja", "j", "1", "true", "x", "yes", "y", "wahr"}
def msg(kind, text_): getattr(st, kind)(text_)

def xv(v):
    """Wert für Excel aufbereiten (NaN -> leer, Timestamp -> Datum, numpy -> Python)."""
    if v is None: return None
    try:
        if pd.isna(v): return None
    except (TypeError, ValueError): pass
    if isinstance(v, pd.Timestamp): return v.date()
    if hasattr(v, "item") and not isinstance(v, (str, bytes)):
        try: v = v.item()
        except Exception: pass
    return v

def df_xlsx(df, blatt="Export"):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook(); ws = wb.active; ws.title = re.sub(r"[\\/*?:\[\]]", "_", blatt)[:31]
    ws.append([str(c) for c in df.columns])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="1D1D1B")
    breiten = [len(str(c)) for c in df.columns]
    for row in df.itertuples(index=False):
        vals = [xv(v) for v in row]; ws.append(vals)
        for j, v in enumerate(vals):
            if isinstance(v, date): ws.cell(ws.max_row, j + 1).number_format = "DD.MM.YYYY"; ln = 10
            else: ln = len(str(v)) if v is not None else 0
            breiten[j] = max(breiten[j], ln)
    for j, b in enumerate(breiten, start=1): ws.column_dimensions[get_column_letter(j)].width = min(max(b + 2, 10), 50)
    ws.freeze_panes = "A2"; ws.auto_filter.ref = ws.dimensions
    bio = io.BytesIO(); wb.save(bio); return bio.getvalue()

def xlsx_button(df, name, key):
    """Excel-Export genau der gerade angezeigten (gefilterten) Daten – für alle Benutzer."""
    if df is None or df.empty: return
    st.download_button(f"⬇ Excel-Export ({len(df)} Zeilen)", df_xlsx(df, name),
        file_name=f"{name}_{date.today():%Y-%m-%d}.xlsx", key=key,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

def jetzt():
    """Aktuelle Zeit in Wiener Ortszeit (ohne Zeitzone gespeichert)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Vienna")).replace(tzinfo=None)
    except Exception:
        return datetime.now()

def logw(c, aktion, details="", firma=None, knr=None, trommel=None, bid=None):
    """Eintrag ins Änderungsprotokoll – innerhalb derselben Transaktion wie die Änderung selbst."""
    c.execute(insert(protokoll).values(zeit=jetzt(), benutzer=st.session_state.get("mail"), aktion=aktion,
              firma=firma, kundennummer=knr, trommelnummer=trommel, bewegung_id=bid, details=details))

def kunde_get(firma, knr):
    with engine.connect() as c:
        return c.execute(select(kunden).where(kunden.c.firma == firma, kunden.c.kundennummer == knr)).first()

def offen_get(trommel):
    with engine.connect() as c:
        return c.execute(text("""SELECT b.*, k.kundenname FROM trommelbewegungen b
            LEFT JOIN kunden k ON k.firma=b.firma AND k.kundennummer=b.kundennummer
            WHERE b.trommelnummer=:t AND b.status IN ('Offen','Verrechnet')"""), {"t": trommel}).first()

# ------------------------------------------------------------------ Fachlogik
def check_ausgang(conn, firma, knr, auftrag, trommel, datum):
    """Gibt Liste von Fehlern zurück (leer = ok)."""
    err = []
    if not firma: err.append("Firma fehlt.")
    elif len(firma) != 2: err.append("Firma muss genau 2 Zeichen lang sein.")
    if not knr: err.append("Kundennummer fehlt.")
    if firma and len(firma) == 2 and knr and not conn.execute(select(kunden.c.id).where(
            kunden.c.firma == firma, kunden.c.kundennummer == knr)).first():
        err.append(f"Kunde {firma}/{knr} existiert nicht in der Kundendatenbank.")
    if not auftrag: err.append("Auftragsnummer fehlt.")
    if not trommel: err.append("Trommelnummer fehlt.")
    if datum is None: err.append("Auftragsdatum fehlt oder ungültig.")
    if trommel and conn.execute(select(bewegungen.c.id).where(
            bewegungen.c.trommelnummer == trommel, bewegungen.c.status.in_(["Offen", "Verrechnet"]))).first():
        err.append(f"Trommel {trommel} hat bereits einen offenen Vorgang.")
    return err

def ausgang_buchen(firma, knr, auftrag, trommel, datum, info, verr_datum=None, verr_nr=None):
    """Optional mit Verrechnungsdatum und -nummer (CSV-Import): Die Trommel wird dann gleich als Verrechnet angelegt."""
    require("ausgang")
    verr = verr_datum is not None and bool((verr_nr or "").strip())
    if verr: require("verrechnung")
    firma, knr, auftrag, trommel = norm_firma(firma), norm_knr(knr), auftrag.strip(), trommel.strip()
    monate = mietdauer(firma)  # Mietdauer der Firma (vor der Transaktion lesen)
    with engine.begin() as c:
        err = check_ausgang(c, firma, knr, auftrag, trommel, datum)
        if err: return err
        try:
            res = c.execute(insert(bewegungen).values(firma=firma, kundennummer=knr, auftragsnummer=auftrag,
                trommelnummer=trommel, auftragsdatum=datum, mietzeit_bis=mietzeit_bis(datum, monate),
                infotext=(info or "").strip(), status="Verrechnet" if verr else "Offen",
                verrechnungsdatum=verr_datum if verr else None, verrechnungsnummer=verr_nr.strip() if verr else None))
        except IntegrityError:
            return [f"Trommel {trommel} hat bereits einen offenen Vorgang."]
        bid_ = res.inserted_primary_key[0]
        logw(c, "Ausgang gebucht", f"Auftrag {auftrag}; Auftragsdatum {fmt(datum)}; Mietzeit bis {fmt(mietzeit_bis(datum, monate))}",
             firma, knr, trommel, bid_)
        if verr: logw(c, "Verrechnet", f"Verrechnungsnr. {verr_nr.strip()}; Datum {fmt(verr_datum)} (CSV-Import)", firma, knr, trommel, bid_)
    return []

def eingang_buchen(bew_id, eingang):
    """Offen -> Eingegangen (Historie). Verrechnet -> Gutschrift offen. Rückgabe: (Fehler, neuer Status)."""
    require("eingang")
    with engine.begin() as c:
        r = c.execute(select(bewegungen).where(bewegungen.c.id == bew_id,
                      bewegungen.c.status.in_(["Offen", "Verrechnet"]))).first()
        if not r: return "Kein offener Vorgang gefunden.", None
        if eingang < r.auftragsdatum: return "Das Eingangsdatum darf nicht vor dem Auftragsdatum liegen.", None
        neu = "Gutschrift offen" if r.status == "Verrechnet" else "Eingegangen"
        c.execute(update(bewegungen).where(bewegungen.c.id == bew_id).values(eingangsdatum=eingang, status=neu))
        logw(c, "Eingang gebucht", f"{r.status} → {neu}; Eingangsdatum {fmt(eingang)}", r.firma, r.kundennummer,
             r.trommelnummer, bew_id)
    return None, neu

def fehler_speichern(items, eingang):
    """items: Liste (trommelnummer, grund). Legt nicht buchbare Eingänge unter „Fehler Trommeln“ ab."""
    require("eingang")
    with engine.begin() as c:
        for t, grund in items:
            c.execute(insert(eingang_fehler).values(zeit=jetzt(), benutzer=st.session_state.get("mail"), trommelnummer=t,
                      eingangsdatum=eingang, grund=grund, status="Offen"))
            logw(c, "Eingang nicht buchbar", f"{grund}; Eingangsdatum {fmt(eingang)}", trommel=t)

def fehler_bearbeiten(ids, bemerkung, nachbuchen=False):
    """Fehler-Trommeln erledigen oder erneut buchen. Rückgabe: (erledigt, Meldungen)."""
    require("fehler_bearbeiten")
    n, meld = 0, []
    for fid in ids:
        with engine.connect() as c0:
            f = c0.execute(select(eingang_fehler).where(eingang_fehler.c.id == fid, eingang_fehler.c.status == "Offen")).first()
        if not f: continue
        text_ = (bemerkung or "").strip()
        if nachbuchen:
            r = offen_get(f.trommelnummer)
            if not r: meld.append(f"{f.trommelnummer}: weiterhin keine offene Buchung."); continue
            err, neu = eingang_buchen(int(r.id), f.eingangsdatum or date.today())
            if err: meld.append(f"{f.trommelnummer}: {err}"); continue
            text_ = (text_ + " " if text_ else "") + f"Nachgebucht ({neu})."
        with engine.begin() as c:
            c.execute(update(eingang_fehler).where(eingang_fehler.c.id == fid).values(
                status="Erledigt", erledigt_am=jetzt(), erledigt_von=st.session_state.get("mail"), bemerkung=text_))
            logw(c, "Fehler-Trommel erledigt", text_, trommel=f.trommelnummer)
        n += 1
    return n, meld

def verrechnung_speichern(changes):
    """changes: Liste (art, id, datum, nummer); art 'set' = verrechnet, 'undo' = zurück auf Offen."""
    require("verrechnung")
    n = 0
    with engine.begin() as c:
        for art, bid, dat, nr in changes:
            info = c.execute(select(bewegungen.c.firma, bewegungen.c.kundennummer, bewegungen.c.trommelnummer)
                             .where(bewegungen.c.id == bid)).first()
            if art == "set":
                res = c.execute(update(bewegungen).where(bewegungen.c.id == bid,
                    bewegungen.c.status.in_(["Offen", "Verrechnet"])).values(
                    status="Verrechnet", verrechnungsdatum=dat, verrechnungsnummer=nr))
            else:
                res = c.execute(update(bewegungen).where(bewegungen.c.id == bid, bewegungen.c.status == "Verrechnet")
                    .values(status="Offen", verrechnungsdatum=None, verrechnungsnummer=None))
            if res.rowcount and info:
                if art == "set": logw(c, "Verrechnet", f"Verrechnungsnr. {nr}; Datum {fmt(dat)}", *info, bid)
                else: logw(c, "Verrechnung zurückgenommen", "", *info, bid)
            n += res.rowcount
    return n

def gutschrift_speichern(changes):
    """changes: Liste (id, datum, nummer) -> Status 'Gutschrift erstellt'."""
    require("gutschrift")
    n = 0
    with engine.begin() as c:
        for bid, dat, nr in changes:
            info = c.execute(select(bewegungen.c.firma, bewegungen.c.kundennummer, bewegungen.c.trommelnummer)
                             .where(bewegungen.c.id == bid)).first()
            res = c.execute(update(bewegungen).where(bewegungen.c.id == bid, bewegungen.c.status == "Gutschrift offen")
                .values(status="Gutschrift erstellt", gutschriftsdatum=dat, gutschriftsnummer=nr))
            if res.rowcount and info: logw(c, "Gutschrift erstellt", f"Gutschriftsnr. {nr}; Datum {fmt(dat)}", *info, bid)
            n += res.rowcount
    return n

def kunde_speichern(firma, knr, name, ansp, mail, versand, update_existing=True):
    """Rückgabe: ('neu'|'aktualisiert'|'übersprungen', None) oder (None, Fehler)."""
    ru = require("kunden")
    firma, knr, name = norm_firma(firma), norm_knr(knr), (name or "").strip()
    if len(firma) != 2: return None, "Firma muss genau 2 Zeichen lang sein."
    fl = erlaubte_firmen(ru)
    if fl is not None and firma not in fl: return None, "Keine Berechtigung für diese Firma."
    if not knr: return None, "Kundennummer fehlt."
    if not name: return None, "Kundenname fehlt."
    mail = (mail or "").strip()
    if mail and not EMAIL_RE.match(mail): return None, "E-Mail-Adresse ungültig."
    if versand and not mail: return None, "E-Mail-Versand aktiv, aber keine E-Mail-Adresse."
    vals = dict(kundenname=name, ansprechpartner=(ansp or "").strip(), email=mail, versand_aktiv=bool(versand))
    with engine.begin() as c:
        ex = c.execute(select(kunden.c.id).where(kunden.c.firma == firma, kunden.c.kundennummer == knr)).first()
        if ex:
            if ru.rolle == "Vertrieb": return None, "Vertrieb darf bestehende Kunden nicht ändern."
            if not update_existing: return "übersprungen", None
            c.execute(update(kunden).where(kunden.c.id == ex.id).values(**vals))
            logw(c, "Kunde geändert", f"{name}; Ansprechpartner {vals['ansprechpartner'] or '–'}; E-Mail {mail or '–'}; "
                 f"Versand {'ja' if versand else 'nein'}", firma, knr)
            return "aktualisiert", None
        c.execute(insert(kunden).values(firma=firma, kundennummer=knr, **vals))
        logw(c, "Kunde angelegt", f"{name}; Ansprechpartner {vals['ansprechpartner'] or '–'}; E-Mail {mail or '–'}", firma, knr)
        return "neu", None

def dok_einstellungen():
    """{firma: {fusszeile, infotext, logo(bytes|None), logo_name, bezeichnung, mietdauer, verrechnung_nach}}"""
    with engine.connect() as c:
        rows = c.execute(select(dokumente)).fetchall()
    return {r.firma: dict(fusszeile=r.fusszeile or "", infotext=r.infotext or "",
                          logo=bytes(r.logo) if r.logo else None, logo_name=r.logo_name,
                          bezeichnung=r.bezeichnung or "", mietdauer=r.mietdauer_monate,
                          verrechnung_nach=r.verrechnung_nach_monate) for r in rows}

def _bew(c, bid):
    return c.execute(select(bewegungen).where(bewegungen.c.id == bid)).first()

def _aktiv_vorhanden(c, trommel, ausser_id):
    return c.execute(select(bewegungen.c.id).where(bewegungen.c.trommelnummer == trommel, bewegungen.c.id != ausser_id,
                     bewegungen.c.status.in_(["Offen", "Verrechnet"]))).first()

def storno_ausgang(bid, grund):
    """Falsch gebuchten, noch offenen Ausgang stornieren (nichts wird gelöscht). Rückgabe: Fehlertext oder None."""
    require("korrektur")
    grund = (grund or "").strip()
    if not grund: return "Bitte einen Grund angeben."
    with engine.begin() as c:
        r = _bew(c, bid)
        if not r: return "Buchung nicht gefunden."
        if r.status != "Offen":
            return {"Verrechnet": "Die Trommel ist verrechnet – zuerst unter „Offene Trommeln“ die Verrechnung zurücknehmen.",
                    "Storniert": "Diese Buchung ist bereits storniert."}.get(
                    r.status, "Nur offene Ausgänge können storniert werden. Bei zurückgegebenen Trommeln zuerst den Eingang rückgängig machen.")
        c.execute(update(bewegungen).where(bewegungen.c.id == bid).values(status="Storniert", stornogrund=grund))
        logw(c, "Ausgang storniert", f"Auftrag {r.auftragsnummer}; Grund: {grund}", r.firma, r.kundennummer, r.trommelnummer, bid)
    return None

def eingang_rueckgaengig(bid, grund):
    """Falsch gebuchten Eingang zurücknehmen: Eingegangen -> Offen, Gutschrift offen -> Verrechnet."""
    require("korrektur")
    grund = (grund or "").strip()
    if not grund: return "Bitte einen Grund angeben."
    with engine.begin() as c:
        r = _bew(c, bid)
        if not r: return "Buchung nicht gefunden."
        neu = {"Eingegangen": "Offen", "Gutschrift offen": "Verrechnet"}.get(r.status)
        if not neu:
            return ("Die Gutschrift wurde bereits erstellt – das kann hier nicht zurückgenommen werden." if r.status == "Gutschrift erstellt"
                    else "Nur Trommeln im Status „Eingegangen“ oder „Gutschrift offen“ können zurückgenommen werden.")
        if _aktiv_vorhanden(c, r.trommelnummer, bid):
            return f"Die Trommel {r.trommelnummer} ist inzwischen wieder ausgegeben – Rückgängig nicht möglich."
        try:
            c.execute(update(bewegungen).where(bewegungen.c.id == bid).values(status=neu, eingangsdatum=None))
        except IntegrityError:
            return f"Die Trommel {r.trommelnummer} ist inzwischen wieder ausgegeben – Rückgängig nicht möglich."
        logw(c, "Eingang rückgängig", f"{r.status} → {neu}; Eingang war {fmt(r.eingangsdatum)}; Grund: {grund}",
             r.firma, r.kundennummer, r.trommelnummer, bid)
    return None

def korrigieren(bid, knr, auftrag, trommel, datum, info, eingang, grund):
    """Daten einer Buchung korrigieren. Rückgabe: Fehlertext oder None."""
    require("korrektur")
    knr, auftrag, trommel, info = norm_knr(knr), (auftrag or "").strip(), (trommel or "").strip(), (info or "").strip()
    if not knr or not auftrag or not trommel or datum is None:
        return "Kundennummer, Auftragsnummer, Trommelnummer und Auftragsdatum dürfen nicht leer sein."
    with engine.connect() as c0:
        firma = c0.execute(select(bewegungen.c.firma).where(bewegungen.c.id == bid)).scalar()
    monate = mietdauer(firma) if firma else 6
    with engine.begin() as c:
        r = _bew(c, bid)
        if not r: return "Buchung nicht gefunden."
        if r.status == "Storniert": return "Stornierte Buchungen können nicht korrigiert werden."
        if not c.execute(select(kunden.c.id).where(kunden.c.firma == r.firma, kunden.c.kundennummer == knr)).first():
            return f"Kunde {r.firma}/{knr} existiert nicht in der Kundendatenbank."
        ein_neu = eingang if (r.eingangsdatum is not None and eingang is not None) else r.eingangsdatum
        if ein_neu is not None and ein_neu < datum: return "Das Eingangsdatum darf nicht vor dem Auftragsdatum liegen."
        if trommel != r.trommelnummer and r.status in ("Offen", "Verrechnet") and _aktiv_vorhanden(c, trommel, bid):
            return f"Die Trommel {trommel} hat bereits einen offenen Vorgang."
        vals = dict(kundennummer=knr, auftragsnummer=auftrag, trommelnummer=trommel, auftragsdatum=datum, infotext=info,
                    eingangsdatum=ein_neu)
        if datum != r.auftragsdatum: vals["mietzeit_bis"] = mietzeit_bis(datum, monate)
        namen = {"kundennummer": "Kundennummer", "auftragsnummer": "Auftragsnummer", "trommelnummer": "Trommelnummer",
                 "auftragsdatum": "Auftragsdatum", "mietzeit_bis": "Mietzeit bis", "infotext": "Infotext", "eingangsdatum": "Eingangsdatum"}
        def t(v): return fmt(v) if isinstance(v, date) else (str(v) if v not in (None, "") else "–")
        diffs = [f"{namen[k]}: {t(getattr(r, k))} → {t(v)}" for k, v in vals.items()
                 if (getattr(r, k) or None) != (v or None)]
        if not diffs: return "Es wurde nichts geändert."
        try:
            c.execute(update(bewegungen).where(bewegungen.c.id == bid).values(**vals))
        except IntegrityError:
            return f"Die Trommel {trommel} hat bereits einen offenen Vorgang."
        logw(c, "Buchung korrigiert", "; ".join(diffs) + (f"; Grund: {grund.strip()}" if (grund or "").strip() else ""),
             r.firma, knr, trommel, bid)
    return None

def _monate_ok(*vals):
    return all(isinstance(v, int) and 1 <= v <= 36 for v in vals)

def firma_anlegen(firma, bezeichnung, mietdauer_m, verr_nach):
    """Neue Firma anlegen. Rückgabe: Fehlertext oder None."""
    require("dokumente")
    firma = norm_firma(firma)
    if len(firma) != 2 or not firma.isalnum(): return "Das Firmenkürzel muss genau 2 Zeichen (Buchstaben oder Ziffern) haben."
    if firma in alle_firmen(): return f"Die Firma {firma} existiert bereits."
    if not _monate_ok(mietdauer_m, verr_nach): return "Die Monate müssen zwischen 1 und 36 liegen."
    with engine.begin() as c:
        c.execute(insert(dokumente).values(firma=firma, bezeichnung=(bezeichnung or "").strip()[:100],
                  mietdauer_monate=mietdauer_m, verrechnung_nach_monate=verr_nach))
        logw(c, "Firma angelegt", f"Bezeichnung {(bezeichnung or '').strip() or '–'}; Mietdauer {mietdauer_m}; Verrechnung nach {verr_nach} Monaten", firma)
    return None

def dok_speichern(firma, fuss, info, logo, logo_name, logo_entfernen, bezeichnung="", mietdauer_m=6, verr_nach=6):
    """Rückgabe: Fehlertext oder None. logo=None -> Logo unverändert."""
    require("dokumente")
    firma = norm_firma(firma)
    if len(firma) != 2: return "Firma ungültig."
    if len([z for z in (fuss or "").splitlines() if z.strip()]) > 4: return "Die Fußzeile darf höchstens 4 Zeilen haben."
    if not _monate_ok(mietdauer_m, verr_nach): return "Die Monate müssen zwischen 1 und 36 liegen."
    if logo is not None:
        if len(logo) > 2 * 1024 * 1024: return "Das Logo ist größer als 2 MB."
        if not (logo[:4] == b"\x89PNG" or logo[:2] == b"\xff\xd8"): return "Das Logo muss eine PNG- oder JPG-Datei sein."
    vals = dict(fusszeile=(fuss or "").strip(), infotext=(info or "").strip(), bezeichnung=(bezeichnung or "").strip()[:100],
                mietdauer_monate=mietdauer_m, verrechnung_nach_monate=verr_nach)
    if logo_entfernen: vals.update(logo=None, logo_name=None)
    elif logo is not None: vals.update(logo=logo, logo_name=logo_name)
    with engine.begin() as c:
        if c.execute(select(dokumente.c.firma).where(dokumente.c.firma == firma)).first():
            c.execute(update(dokumente).where(dokumente.c.firma == firma).values(**vals))
        else:
            c.execute(insert(dokumente).values(firma=firma, **vals))
        logw(c, "Firmeneinstellungen geändert", f"Mietdauer {mietdauer_m}; Verrechnung nach {verr_nach} Monaten; Bezeichnung "
             f"{vals['bezeichnung'] or '–'}" + ("; Logo geändert" if logo is not None else "")
             + ("; Logo entfernt" if logo_entfernen else ""), firma)
    return None

# ------------------------------------------------------------------ CSV
def read_csv(upload):
    raw = upload.getvalue()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try: txt = raw.decode(enc); break
        except UnicodeDecodeError: continue
    head = txt.splitlines()[0] if txt else ""
    sep = ";" if head.count(";") >= head.count(",") else ","
    df = pd.read_csv(io.StringIO(txt), sep=sep, dtype=str, keep_default_na=False)
    df.columns = [c.strip().lower().replace("-", "").replace(" ", "").replace("_", "") for c in df.columns]
    return df

def col(df, *names):
    for n in names:
        if n in df.columns: return df[n]
    return pd.Series([""] * len(df), index=df.index)

# ------------------------------------------------------------------ Auth-UI
def login_page():
    st.title("🔌 Kabeltrommel-Verwaltung")
    if os.getenv("DEMO") == "1":
        st.info(f"**Demo-Modus** – Beispieldaten, keine echten Kunden.  \nZugänge: `admin@demo.at` (alles), "
                f"`verwaltung@demo.at` (Buchungen), `vertrieb@demo.at` (nur Ansicht, Firmen 70 und 71), `wareneingang@demo.at` (nur Trommeleingang)  \n"
                f"Passwort für alle: `{DEMO_PW}`")
    with engine.connect() as c:
        n = c.execute(select(func.count()).select_from(benutzer)).scalar()
    if n == 0:
        st.subheader("Ersteinrichtung: ersten Admin anlegen")
        with st.form("setup"):
            e = st.text_input("E-Mail-Adresse"); p = st.text_input("Passwort", type="password")
            p2 = st.text_input("Passwort wiederholen", type="password")
            if st.form_submit_button("Admin anlegen"):
                e = e.strip().lower()
                err = None if EMAIL_RE.match(e) else "E-Mail-Adresse ungültig."
                err = err or pw_error(p, p2)
                if err: st.error(err)
                else:
                    with engine.begin() as c:
                        if c.execute(select(func.count()).select_from(benutzer)).scalar() == 0:
                            c.execute(insert(benutzer).values(email=e, passwort_hash=hash_pw(p), rolle="Admin", aktiv=True))
                    st.success("Admin angelegt. Bitte anmelden."); st.rerun()
        return
    with st.form("login"):
        e = st.text_input("E-Mail-Adresse"); p = st.text_input("Passwort", type="password")
        if st.form_submit_button("Anmelden"):
            with engine.connect() as c:
                u = c.execute(select(benutzer).where(benutzer.c.email == e.strip().lower())).first()
            if u and u.aktiv and check_pw(p, u.passwort_hash):
                st.session_state.uid = u.id; st.rerun()
            else:
                st.error("Anmeldung fehlgeschlagen (falsche Daten oder Zugang deaktiviert).")

def current_user():
    uid = st.session_state.get("uid")
    if not uid: return None
    with engine.connect() as c:
        u = c.execute(select(benutzer).where(benutzer.c.id == uid)).first()
    if not u or not u.aktiv:
        st.session_state.clear(); return None
    st.session_state.mail = u.email
    return u

# ------------------------------------------------------------------ Seiten
def page_ausgang(u):
    st.header("Trommelausgang")
    if u.rolle not in PERM["ausgang"]: st.warning("Keine Berechtigung."); return
    k = st.session_state.get("aus_k", 0)
    c1, _ = st.columns([1, 3])
    with c1:
        firma = st.text_input("Firma (2 Zeichen)", max_chars=2, key=f"af{k}")
        knr = st.text_input("Kundennummer", key=f"ak{k}")
        auftrag = st.text_input("Auftragsnummer", key=f"aa{k}")
        trommel = st.text_input("Trommelnummer", key=f"at{k}")
        datum = st.date_input("Auftragsdatum", value=date.today(), format="DD.MM.YYYY", key=f"ad{k}")
        st.text_input("Mietzeit bis (automatisch)", value=fmt(mietzeit_bis(datum, mietdauer(norm_firma(firma)))),
                      disabled=True, key=f"am{k}_{datum}_{norm_firma(firma)}")
        info = st.text_area("Infotext", height=80, key=f"ai{k}")
    f, n = norm_firma(firma), norm_knr(knr)
    if len(f) == 2 and n:
        kd = kunde_get(f, n)
        if kd: st.success(f"Kunde: {kd.kundenname}")
        else: st.error(f"Kunde {f}/{n} nicht vorhanden.")
    if st.button("Trommelausgang speichern", type="primary"):
        try:
            err = ausgang_buchen(firma, knr, auftrag, trommel, datum, info)
        except Forbidden as e: err = [str(e)]
        if err:
            for x in err: st.error(x)
        else:
            st.session_state.aus_k = k + 1; st.session_state.flash = "Trommelausgang gespeichert."; st.rerun()

def show_df(df, search_key, export_name=None):
    s = st.text_input("🔍 Suche (Firma, Kundennr., Kunde, Auftrag, Trommel)", key=search_key).strip().lower()
    if s:
        m = df[["firma", "kundennummer", "kundenname", "auftragsnummer", "trommelnummer"]].fillna("").astype(str) \
            .apply(lambda c: c.str.lower().str.contains(s, regex=False)).any(axis=1)
        df = df[m]
    out = df.copy()
    datumsspalten = ("auftragsdatum", "mietzeit_bis", "eingangsdatum", "verrechnungsdatum", "gutschriftsdatum")
    for c in datumsspalten:
        if c in out: out[c] = pd.to_datetime(out[c]).dt.date
    out = out.rename(columns={"firma": "Firma", "kundennummer": "Kundennummer", "kundenname": "Kunde",
        "auftragsnummer": "Auftragsnummer", "trommelnummer": "Trommelnummer", "auftragsdatum": "Auftragsdatum",
        "mietzeit_bis": "Mietzeit bis", "infotext": "Infotext", "eingangsdatum": "Eingangsdatum", "status": "Status",
        "verrechnungsdatum": "Verrechnungsdatum", "verrechnungsnummer": "Verrechnungsnummer",
        "gutschriftsdatum": "Gutschriftsdatum", "gutschriftsnummer": "Gutschriftsnummer", "stornogrund": "Stornogrund"})
    disp = out.copy()
    for c in ("Auftragsdatum", "Mietzeit bis", "Eingangsdatum", "Verrechnungsdatum", "Gutschriftsdatum"):
        if c in disp: disp[c] = disp[c].map(fmt)
    st.caption(f"{len(disp)} Einträge")
    st.dataframe(disp, hide_index=True)
    if export_name: xlsx_button(out, export_name, "x_" + search_key)
    return out

BASE = """SELECT b.firma,b.kundennummer,k.kundenname,b.auftragsnummer,b.trommelnummer,b.auftragsdatum,
 b.mietzeit_bis,b.infotext,b.eingangsdatum,b.status,b.verrechnungsdatum,b.verrechnungsnummer,
 b.gutschriftsdatum,b.gutschriftsnummer,b.stornogrund FROM trommelbewegungen b
 LEFT JOIN kunden k ON k.firma=b.firma AND k.kundennummer=b.kundennummer"""

BASE_ID = BASE.replace("SELECT b.firma,", "SELECT b.id,b.firma,", 1)

def page_offen(u):
    st.header("Offene Trommeln")
    df = nur_erlaubt(q(BASE + " WHERE b.status IN ('Offen','Verrechnet') ORDER BY b.mietzeit_bis"), u).reset_index(drop=True)
    heute = date.today()
    df["status"] = ["Verrechnet" if s == "Verrechnet" else
                    ("Offen (Mietzeit überschritten)" if pd.to_datetime(m).date() < heute else "Offen")
                    for s, m in zip(df["status"], df["mietzeit_bis"])]
    c1, _ = st.columns([1, 3])
    with c1: fsel = firma_auswahl(sorted(df.firma.unique()), "off_f")
    if fsel != "Alle": df = df[df.firma == fsel]
    sicht = st.radio("Anzeigen", ["Alle", "Offen", "Offen (Mietzeit überschritten)", "Verrechnet"], horizontal=True)
    if sicht != "Alle": df = df[df["status"] == sicht]
    df = df.drop(columns=["eingangsdatum", "gutschriftsdatum", "gutschriftsnummer", "stornogrund"])
    show_df(df, "s_offen", "Offene_Trommeln")
    if u.rolle in PERM["verrechnung"]:
        v = nur_erlaubt(q("""SELECT b.id,b.firma,b.kundennummer,k.kundenname,b.trommelnummer,b.verrechnungsnummer
            FROM trommelbewegungen b LEFT JOIN kunden k ON k.firma=b.firma AND k.kundennummer=b.kundennummer
            WHERE b.status='Verrechnet' ORDER BY b.trommelnummer"""), u)
        if not v.empty:
            st.subheader("Verrechnung zurücknehmen")
            opts = {f"{r.trommelnummer} – {r.firma}/{r.kundennummer} {sx(r.kundenname)} – Verr.-Nr. {sx(r.verrechnungsnummer)}": int(r.id)
                    for r in v.itertuples()}
            uk = st.session_state.get("undo_k", 0)
            sel = st.multiselect("Verrechnete Trommeln wählen", list(opts), key=f"undo_sel{uk}")
            if st.button("Verrechnung zurücknehmen", disabled=not sel):
                try: n = verrechnung_speichern([("undo", opts[x], None, None) for x in sel])
                except Forbidden as e: st.error(str(e)); return
                st.session_state.undo_k = uk + 1
                st.session_state.flash = f"Verrechnung bei {n} Trommel(n) zurückgenommen – sie stehen wieder unter „Verrechnung“."
                st.rerun()

def page_historie(u):
    st.header("Historie")
    df = nur_erlaubt(q(BASE + " ORDER BY b.auftragsdatum DESC, b.id DESC"), u)
    c1, c2 = st.columns([1, 3])
    with c1: fsel = firma_auswahl(sorted(df.firma.unique()), "hist_f")
    if fsel != "Alle": df = df[df.firma == fsel]
    alle = ["Eingegangen", "Gutschrift erstellt", "Gutschrift offen", "Verrechnet", "Offen", "Storniert"]
    with c2: sel = st.multiselect("Status", alle, default=["Eingegangen", "Gutschrift erstellt"])
    show_df(df[df["status"].isin(sel)], "s_hist", "Historie")

def to_date(x):
    if x is None or pd.isna(x): return None
    return x.date() if isinstance(x, datetime) else x  # pd.Timestamp ist eine datetime-Unterklasse

def _basis_editor(df, extra_cols):
    """Gemeinsame Anzeigespalten für die Editor-Tabellen."""
    ed = pd.DataFrame({"id": df["id"], "Firma": df["firma"], "Kundennr.": df["kundennummer"], "Kunde": df["kundenname"],
        "Auftragsnr.": df["auftragsnummer"], "Trommelnr.": df["trommelnummer"],
        "Auftragsdatum": pd.to_datetime(df["auftragsdatum"]).dt.date,
        "Mietzeit bis": pd.to_datetime(df["mietzeit_bis"]).dt.date})
    for k, v in extra_cols.items(): ed[k] = v
    return ed

DATUM = dict(format="DD.MM.YYYY")

def zu_verrechnen(u):
    """Offene Trommeln, bei denen Auftragsdatum + 'Verrechnung nach X Monaten' (je Firma einstellbar) erreicht ist."""
    df = q("""SELECT b.id,b.firma,b.kundennummer,k.kundenname,b.auftragsnummer,b.trommelnummer,b.auftragsdatum,
        b.mietzeit_bis,b.status,b.verrechnungsdatum,b.verrechnungsnummer FROM trommelbewegungen b
        LEFT JOIN kunden k ON k.firma=b.firma AND k.kundennummer=b.kundennummer
        WHERE b.status='Offen' ORDER BY b.auftragsdatum, b.firma, b.kundennummer""")
    df = nur_erlaubt(df, u)
    reg, heute = firmen_regeln(), date.today()
    ab = [pd.to_datetime(a).date() + relativedelta(months=reg.get(f, (6, 6))[1]) for a, f in zip(df.auftragsdatum, df.firma)]
    df = df.assign(verr_ab=ab)
    return df[pd.Series([d <= heute for d in ab], index=df.index, dtype=bool)]

def page_verrechnung(u):
    st.header("Verrechnung")
    kann = u.rolle in PERM["verrechnung"]
    st.caption("Hier erscheinen offene Trommeln, sobald die je Firma eingestellte Frist bis zur Verrechnung erreicht ist "
               "(Einstellung unter Dokumenten-Management). Haken bei „Verrechnet“ setzen, "
               "Datum und Nummer eintragen, dann speichern – die Trommel verschwindet danach aus dieser Liste "
               "und steht in „Offene Trommeln“ mit dem Status Verrechnet.")
    if not kann: st.info("Nur Ansicht – keine Berechtigung zum Bearbeiten.")
    df = zu_verrechnen(u)
    c1, _ = st.columns([1, 3])
    with c1: fsel = firma_auswahl(sorted(df.firma.unique()), "verr_f")
    if fsel != "Alle": df = df[df.firma == fsel]
    s = st.text_input("🔍 Suche (Firma, Kundennr., Kunde, Auftrag, Trommel)", key="s_verr").strip().lower()
    if s:
        m = df[["firma", "kundennummer", "kundenname", "auftragsnummer", "trommelnummer"]].fillna("").astype(str) \
            .apply(lambda c: c.str.lower().str.contains(s, regex=False)).any(axis=1)
        df = df[m]
    df = df.reset_index(drop=True)
    if df.empty: st.success("Nichts zu verrechnen."); return
    orig = _basis_editor(df, {
        "Verrechnung ab": df.verr_ab.tolist(),
        "Verrechnet": (df.status == "Verrechnet").tolist(),
        "Verrechnungsdatum": [to_date(d) if pd.notna(d) else date.today() for d in pd.to_datetime(df.verrechnungsdatum)],
        "Verrechnungsnummer": df.verrechnungsnummer.fillna("").tolist()})
    st.caption(f"{len(df)} Trommeln zu verrechnen")
    xlsx_button(orig.drop(columns=["id", "Verrechnet", "Verrechnungsdatum", "Verrechnungsnummer"]), "Zu_verrechnen", "x_verr")
    fixed = ["Firma", "Kundennr.", "Kunde", "Auftragsnr.", "Trommelnr.", "Auftragsdatum", "Mietzeit bis", "Verrechnung ab"]
    edited = st.data_editor(orig, hide_index=True, num_rows="fixed",
        disabled=fixed + (["id"] if kann else list(orig.columns)),
        column_config={"id": None,
            "Auftragsdatum": st.column_config.DateColumn(**DATUM), "Mietzeit bis": st.column_config.DateColumn(**DATUM),
            "Verrechnung ab": st.column_config.DateColumn("Verrechnung ab", **DATUM),
            "Verrechnet": st.column_config.CheckboxColumn("Verrechnet"),
            "Verrechnungsdatum": st.column_config.DateColumn("Verrechnungsdatum", **DATUM),
            "Verrechnungsnummer": st.column_config.TextColumn("Verrechnungsnummer")})
    if not kann: return
    if st.button("Verrechnung speichern", type="primary"):
        changes, errs, ohne_haken = [], [], 0
        for i in orig.index:
            o, n = orig.loc[i], edited.loc[i]
            nr, dat = str(n["Verrechnungsnummer"] or "").strip(), to_date(n["Verrechnungsdatum"])
            if n["Verrechnet"]:
                if not nr or dat is None:
                    errs.append(f"Trommel {o['Trommelnr.']}: Verrechnungsdatum und -nummer müssen ausgefüllt sein."); continue
                if not o["Verrechnet"] or nr != str(o["Verrechnungsnummer"]).strip() or dat != o["Verrechnungsdatum"]:
                    changes.append(("set", int(o["id"]), dat, nr))
            elif o["Verrechnet"]:
                changes.append(("undo", int(o["id"]), None, None))
            elif nr:
                ohne_haken += 1
        for e in errs: st.error(e)
        if errs: return
        if not changes:
            st.info("Keine Änderungen zum Speichern." + (f" ({ohne_haken} Zeile(n) mit Nummer, aber ohne Haken, wurden nicht gespeichert.)" if ohne_haken else ""))
            return
        try: n = verrechnung_speichern(changes)
        except Forbidden as e: st.error(str(e)); return
        st.session_state.flash = f"{n} Trommel(n) aktualisiert."; st.rerun()

def zeitspanne(mietende, eingang):
    """Text: Abstand zwischen Mietzeitende und Eingangsdatum in Monaten und Tagen."""
    try:
        a, b = pd.to_datetime(mietende).date(), pd.to_datetime(eingang).date()
    except Exception:
        return ""
    von, bis = (b, a) if b < a else (a, b)
    rd = relativedelta(bis, von)
    teile = []
    if rd.years * 12 + rd.months: teile.append(f"{rd.years * 12 + rd.months} Monat" + ("e" if rd.years * 12 + rd.months != 1 else ""))
    if rd.days: teile.append(f"{rd.days} Tag" + ("e" if rd.days != 1 else ""))
    return ", ".join(teile) or "0 Tage"

def page_gutschrift(u):
    st.header("Gutschrift erstellen")
    kann = u.rolle in PERM["gutschrift"]
    st.caption("Hier erscheinen Trommeln, die nach der Verrechnung zurückgekommen sind. "
               "Nach dem Erstellen der Gutschrift Haken setzen, Datum und Nummer eintragen und speichern – "
               "danach wandert der Vorgang in die Historie.")
    if not kann: st.info("Nur Ansicht – keine Berechtigung zum Bearbeiten.")
    df = q("""SELECT b.id,b.firma,b.kundennummer,k.kundenname,b.auftragsnummer,b.trommelnummer,b.auftragsdatum,
        b.mietzeit_bis,b.eingangsdatum,b.verrechnungsdatum,b.verrechnungsnummer FROM trommelbewegungen b
        LEFT JOIN kunden k ON k.firma=b.firma AND k.kundennummer=b.kundennummer
        WHERE b.status='Gutschrift offen' ORDER BY b.eingangsdatum, b.firma, b.kundennummer""")
    df = nur_erlaubt(df, u)
    c1, _ = st.columns([1, 3])
    with c1: fsel = firma_auswahl(sorted(df.firma.unique()), "gut_f")
    if fsel != "Alle": df = df[df.firma == fsel]
    s = st.text_input("🔍 Suche (Firma, Kundennr., Kunde, Auftrag, Trommel)", key="s_gut").strip().lower()
    if s:
        m = df[["firma", "kundennummer", "kundenname", "auftragsnummer", "trommelnummer"]].fillna("").astype(str) \
            .apply(lambda c: c.str.lower().str.contains(s, regex=False)).any(axis=1)
        df = df[m]
    df = df.reset_index(drop=True)
    if df.empty: st.success("Keine offenen Gutschriften."); return
    orig = _basis_editor(df, {
        "Eingangsdatum": pd.to_datetime(df.eingangsdatum).dt.date,
        "Mietzeitende → Eingang": [zeitspanne(m, e) for m, e in zip(df.mietzeit_bis, df.eingangsdatum)],
        "Verrechnungsnr.": df.verrechnungsnummer.fillna("").tolist(),
        "Verrechnungsdatum": pd.to_datetime(df.verrechnungsdatum).dt.date,
        "Gutschrift erstellt": [False] * len(df), "Gutschriftsdatum": [date.today()] * len(df),
        "Gutschriftsnummer": [""] * len(df)})
    st.caption(f"{len(df)} offene Gutschriften")
    xlsx_button(orig.drop(columns=["id", "Gutschrift erstellt", "Gutschriftsdatum", "Gutschriftsnummer"]), "Gutschriften_offen", "x_gut")
    fixed = ["Firma", "Kundennr.", "Kunde", "Auftragsnr.", "Trommelnr.", "Auftragsdatum", "Mietzeit bis",
             "Eingangsdatum", "Mietzeitende → Eingang", "Verrechnungsnr.", "Verrechnungsdatum"]
    edited = st.data_editor(orig, hide_index=True, num_rows="fixed",
        disabled=fixed + (["id"] if kann else list(orig.columns)),
        column_config={"id": None,
            **{c: st.column_config.DateColumn(c, **DATUM) for c in ("Auftragsdatum", "Mietzeit bis", "Eingangsdatum", "Verrechnungsdatum")},
            "Gutschrift erstellt": st.column_config.CheckboxColumn("Gutschrift erstellt"),
            "Gutschriftsdatum": st.column_config.DateColumn("Gutschriftsdatum", **DATUM)})
    if not kann: return
    if st.button("Gutschriften speichern", type="primary"):
        changes, errs = [], []
        for i in orig.index:
            n = edited.loc[i]
            if not n["Gutschrift erstellt"]: continue
            nr, dat = str(n["Gutschriftsnummer"] or "").strip(), to_date(n["Gutschriftsdatum"])
            if not nr or dat is None:
                errs.append(f"Trommel {orig.loc[i, 'Trommelnr.']}: Gutschriftsdatum und -nummer müssen ausgefüllt sein."); continue
            changes.append((int(orig.loc[i, "id"]), dat, nr))
        for e in errs: st.error(e)
        if errs: return
        if not changes: st.info("Keine Haken gesetzt – nichts zu speichern."); return
        try: n = gutschrift_speichern(changes)
        except Forbidden as e: st.error(str(e)); return
        st.session_state.flash = f"{n} Gutschrift(en) erledigt und in die Historie verschoben."; st.rerun()

# ------------------------------------------------------------------ Mahnliste / Statistik
MAHN_SPALTEN = ["Trommelnummer", "Auftragsnummer", "Auftragsdatum", "Mietzeitende", "Infotext", "Status"]

def firma_auswahl(firmen, key, label="Firma"):
    """Dropdown (Alle + Firmen); steht nur eine Firma zur Verfügung, gibt es kein Dropdown."""
    if len(firmen) == 1:
        st.markdown(f"**{label}:** {firmen[0]}"); return firmen[0]
    return st.selectbox(label, ["Alle"] + list(firmen), key=key)

def sx(x):
    return "" if x is None or (not isinstance(x, str) and pd.isna(x)) else str(x)

def mahn_pdf(groups, einst=None):
    """groups: Liste (Firma, Kunde, Ansprechpartner, [Zeilen]); Zeile = (Trommel, Auftrag, Datum, Mietzeitende, Info, Status).
    einst: Dokumenteinstellungen je Firma (Logo rechts oben, Infotext unter dem Kundenkopf, zentrierte Fußzeile).
    Jeder Kunde beginnt auf einer neuen Seite."""
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import (BaseDocTemplate, Frame, NextPageTemplate, PageBreak, PageTemplate, Paragraph,
                                    Spacer, Table, TableStyle)
    einst = einst or {}
    ss = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=ss["Heading1"], fontSize=16, spaceAfter=4)
    norm = ParagraphStyle("n", parent=ss["Normal"], fontSize=10, leading=13)
    infost = ParagraphStyle("i", parent=norm, backColor=colors.HexColor("#F0F0F0"), borderColor=colors.HexColor("#B8B8B8"),
                            borderWidth=0.5, borderPadding=5, spaceAfter=10)
    cell = ParagraphStyle("c", parent=norm, fontSize=9, leading=11)
    head = ParagraphStyle("hd", parent=cell, textColor=colors.white, fontName="Helvetica-Bold")
    breite, hoehe = landscape(A4)
    def fuss(fm):
        return [z.strip() for z in (einst.get(fm, {}).get("fusszeile") or "").splitlines() if z.strip()][:4]
    firmen = list(dict.fromkeys(g[0] for g in groups))
    maxz = max([len(fuss(fm)) for fm in firmen] + [0])
    unten, oben = 10 * mm + maxz * 9.5 + 5 * mm, 26 * mm
    def seite_cb(fm):
        logo, zl = einst.get(fm, {}).get("logo"), fuss(fm)
        def cb(canvas, doc):
            canvas.saveState()
            if logo:
                try:
                    img = ImageReader(io.BytesIO(logo)); iw, ih = img.getSize()
                    sc = min(55 * mm / iw, 17 * mm / ih); w, h = iw * sc, ih * sc
                    canvas.drawImage(img, breite - 15 * mm - w, hoehe - 8 * mm - h, width=w, height=h, mask="auto")
                except Exception: pass
            canvas.setFont("Helvetica", 8); canvas.setFillColor(colors.HexColor("#444444"))
            for i, z in enumerate(zl):
                canvas.drawCentredString(breite / 2, 10 * mm + (len(zl) - 1 - i) * 9.5, z)
            canvas.setFillColor(colors.grey)
            canvas.drawString(15 * mm, 5 * mm, f"Stand: {date.today():%d.%m.%Y}")
            canvas.drawRightString(breite - 15 * mm, 5 * mm, f"Seite {doc.page}"); canvas.restoreState()
        return cb
    bio = io.BytesIO()
    doc = BaseDocTemplate(bio, pagesize=(breite, hoehe), title="Offene Mehrweg-Kabeltrommeln")
    doc.addPageTemplates([PageTemplate(id=fm, onPage=seite_cb(fm), frames=[Frame(15 * mm, unten, breite - 30 * mm,
        hoehe - oben - unten, id="f" + fm, leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)]) for fm in firmen])
    story = []
    for gi, (fm, kunde, ansp, rows) in enumerate(groups):
        if gi: story += [NextPageTemplate(fm), PageBreak()]
        story += [Paragraph("Offene Mehrweg-Kabeltrommeln", h1), Paragraph(f"<b>Kunde:</b> {escape(kunde)}", norm)]
        if ansp: story.append(Paragraph(f"<b>Ansprechpartner:</b> {escape(ansp)}", norm))
        story += [Paragraph(f"<b>Stand:</b> {date.today():%d.%m.%Y} &nbsp;&nbsp;&nbsp; <b>Anzahl Trommeln:</b> {len(rows)}", norm),
                  Spacer(1, 4 * mm)]
        info = (einst.get(fm, {}).get("infotext") or "").strip()
        if info: story += [Spacer(1, 2 * mm), Paragraph(escape(info).replace("\n", "<br/>"), infost)]
        data = [[Paragraph(h, head) for h in MAHN_SPALTEN]]
        for t, a, d1, d2, inf, stt in rows:
            farbe = "#B70E0C" if stt == "Mietzeit überschritten" else "#000000"
            data.append([Paragraph(escape(str(t)), cell), Paragraph(escape(str(a)), cell), Paragraph(fmt(d1), cell),
                         Paragraph(fmt(d2), cell), Paragraph(escape(inf or ""), cell),
                         Paragraph(f'<font color="{farbe}">{escape(stt)}</font>', cell)])
        tbl = Table(data, colWidths=[36 * mm, 34 * mm, 32 * mm, 32 * mm, 80 * mm, 53 * mm], repeatRows=1)
        tbl.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1D1D1B")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F0F0F0")]),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#B8B8B8")), ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
        story.append(tbl)
    doc.build(story)
    return bio.getvalue()

def page_mahnliste(u):
    st.header("Mahnliste pro Kunde")
    st.caption("Alle Trommeln, die in „Offene Trommeln“ stehen (Status Offen oder Verrechnet), mit Mietzeitende. "
               "Für die monatliche Liste an den Kunden als PDF herunterladen.")
    df = q("""SELECT b.firma,b.kundennummer,k.kundenname,k.ansprechpartner,k.email,k.versand_aktiv,b.trommelnummer,
        b.auftragsnummer,b.auftragsdatum,b.mietzeit_bis,b.infotext,b.status FROM trommelbewegungen b
        LEFT JOIN kunden k ON k.firma=b.firma AND k.kundennummer=b.kundennummer
        WHERE b.status IN ('Offen','Verrechnet') ORDER BY b.firma,b.kundennummer,b.mietzeit_bis,b.trommelnummer""")
    df = nur_erlaubt(df, u).copy()
    if df.empty: st.info("Keine offenen Trommeln vorhanden."); return
    heute = date.today()
    df["auftragsdatum"] = pd.to_datetime(df["auftragsdatum"]).dt.date
    df["mietzeit_bis"] = pd.to_datetime(df["mietzeit_bis"]).dt.date
    df["Status"] = ["Verrechnet" if s == "Verrechnet" else ("Mietzeit überschritten" if m < heute else "Offen")
                    for s, m in zip(df["status"], df["mietzeit_bis"])]
    def zeilen(g):
        return [(r.trommelnummer, r.auftragsnummer, r.auftragsdatum, r.mietzeit_bis, sx(r.infotext), r.Status)
                for r in g.itertuples()]
    c1, c2 = st.columns(2)
    with c1:
        fsel = firma_auswahl(sorted(df.firma.unique()), "mahn_f")
    d = df if fsel == "Alle" else df[df.firma == fsel]
    kd = d.drop_duplicates(["firma", "kundennummer"])[["firma", "kundennummer", "kundenname"]]
    cnt = d.groupby(["firma", "kundennummer"]).size()
    kunden_l = [(r.firma, r.kundennummer, sx(r.kundenname), int(cnt[(r.firma, r.kundennummer)])) for r in kd.itertuples()]
    def lbl(k): return f"{k[1]} – {k[2]}  ·  Firma {k[0]}  ·  {k[3]} Trommeln"
    optionen = {lbl(k): (k[0], k[1]) for k in sorted(kunden_l, key=lambda k: (k[1], k[0]))}
    st.session_state.mahn_multi = [x for x in st.session_state.get("mahn_multi", []) if x in optionen]
    def waehlen(l):
        if l not in st.session_state.mahn_multi: st.session_state.mahn_multi = st.session_state.mahn_multi + [l]
        st.session_state.mahn_q = ""
    with c2:
        qtxt = st.text_input("Kunde suchen (Kundennummer oder Name) – Vorschlag anklicken zum Hinzufügen", key="mahn_q").strip()
    # Sammel-PDF für alle Kunden der gewählten Firma (wird erst auf Klick erstellt)
    with c1:
        if st.button("📄 PDF für alle Kunden erstellen"):
            alle = [(a, f"{x.kundenname.iloc[0]} ({a}/{b})", sx(x.ansprechpartner.iloc[0]), zeilen(x))
                    for (a, b), x in d.groupby(["firma", "kundennummer"], sort=True)]
            st.session_state.mahn_all = (fsel, mahn_pdf(alle, dok_einstellungen()))
        ma = st.session_state.get("mahn_all")
        if ma and ma[0] == fsel:
            st.download_button(f"⬇ Alle Kunden ({fsel}) herunterladen – eine Seite je Kunde", ma[1],
                file_name=f"Mahnlisten_{fsel}_{heute:%Y-%m-%d}.pdf", mime="application/pdf")
    if qtxt:
        toks = qtxt.lower().split()
        treffer = [k for k in kunden_l if all(t in f"{k[1]} {k[2]}".lower() for t in toks)]
        if not treffer: st.warning("Kein Kunde mit offenen Trommeln gefunden.")
        else:
            st.caption(f"{len(treffer)} Vorschläge – zum Hinzufügen anklicken" + (" (die ersten 10)" if len(treffer) > 10 else ""))
            for k in sorted(treffer, key=lambda k: (k[1], k[0]))[:10]:
                st.button(f"➕ {lbl(k)}", key=f"sug_{k[0]}_{k[1]}", on_click=waehlen, args=(lbl(k),))
    gew = st.multiselect("Ausgewählte Kunden (mehrere möglich, Eintrag mit ✕ entfernen)", list(optionen), key="mahn_multi")
    if not gew:
        st.info("Kunden über die Suche hinzufügen oder direkt im Feld oben auswählen."); return
    sel = [optionen[x] for x in gew]
    gruppen = []
    for f, n in sel:
        g = d[(d.firma == f) & (d.kundennummer == n)]
        r0 = g.iloc[0]
        gruppen.append((f, n, g, r0))
    gesamt = pd.concat([x[2] for x in gruppen])
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Kunden", len(gruppen)); m2.metric("Trommeln gesamt", len(gesamt))
    m3.metric("Mietzeit überschritten", int((gesamt.Status == "Mietzeit überschritten").sum()))
    m4.metric("Verrechnet", int((gesamt.Status == "Verrechnet").sum()))
    pdf_gr = [(f, f"{r0.kundenname} ({f}/{n})", sx(r0.ansprechpartner), zeilen(g)) for f, n, g, r0 in gruppen]
    st.download_button(f"⬇ PDF für {len(gruppen)} ausgewählte Kunden – eine Seite je Kunde",
        mahn_pdf(pdf_gr, dok_einstellungen()), file_name=f"Mahnlisten_Auswahl_{heute:%Y-%m-%d}.pdf",
        mime="application/pdf", type="primary", key="mahn_pdf_sel")
    for f, n, g, r0 in gruppen:
        st.divider()
        st.markdown(f"**{r0.kundenname}** ({f} / {n})  \n"
                    f"Ansprechpartner: {sx(r0.ansprechpartner) or '–'}  \n"
                    f"E-Mail: {sx(r0.email) or '–'} · Versand aktiv: {'Ja' if r0.versand_aktiv else 'Nein'}  \n"
                    f"{len(g)} Trommeln · {int((g.Status == 'Mietzeit überschritten').sum())} Mietzeit überschritten · "
                    f"{int((g.Status == 'Verrechnet').sum())} verrechnet")
        show = pd.DataFrame(zeilen(g), columns=MAHN_SPALTEN)
        for c in ("Auftragsdatum", "Mietzeitende"): show[c] = show[c].map(fmt)
        st.dataframe(show, hide_index=True)
        fn = re.sub(r"[^A-Za-z0-9._-]", "_", f"Mahnliste_{f}_{n}_{heute:%Y-%m-%d}")
        st.download_button("⬇ PDF nur für diesen Kunden", mahn_pdf([(f, f"{r0.kundenname} ({f}/{n})",
            sx(r0.ansprechpartner), zeilen(g))], dok_einstellungen()), file_name=fn + ".pdf", mime="application/pdf",
            key=f"mahn_pdf_{f}_{n}")

def page_eingang(u):
    st.header("Trommeleingang")
    if u.rolle not in PERM["eingang"]: st.warning("Keine Berechtigung."); return
    k = st.session_state.get("se_k", 0)
    pend = st.session_state.get("se_pending")
    if pend is None:
        st.caption("Trommelnummern untereinander eintragen und mit der **Tab-Taste** zur nächsten Zeile springen. "
                   "Es müssen nicht alle 10 Zeilen befüllt sein, leere Zeilen werden ignoriert (auch eine einzelne Trommel genügt). **Nicht Enter drücken** – Enter schickt das Formular ab. "
                   "Danach folgt eine Kontrollansicht, gebucht wird erst nach Bestätigung.")
        c0, _ = st.columns([1, 3])
        with c0:
            n = 10  # fest 10 Zeilen
            ed = st.date_input("Eingangsdatum (für alle)", value=date.today(), format="DD.MM.YYYY", key=f"se_d{k}")
        with st.form(f"se_form_{k}"):
            c1, _ = st.columns([1, 3])
            with c1:
                vals = [st.text_input(f"Trommel {i + 1}", key=f"se{k}_{i}", placeholder=f"Trommelnummer {i + 1}",
                                      label_visibility="collapsed") for i in range(n)]
            go = st.form_submit_button("Prüfen", type="primary")
        if go:
            raw = [(i + 1, v.strip()) for i, v in enumerate(vals) if v.strip()]
            if not raw: st.warning("Bitte mindestens eine Trommelnummer eintragen."); return
            seen, rows = set(), []
            for pos, t in raw:
                r = offen_get(t); fehler, ziel = "", ""
                if t in seen: fehler = "Doppelt eingegeben"
                elif not r:
                    zuletzt = q("SELECT status,firma,kundennummer FROM trommelbewegungen WHERE trommelnummer=:t ORDER BY id DESC LIMIT 1", t=t)
                    fehler = ("Trommel nicht vorhanden (nie ausgegeben)" if zuletzt.empty else
                              f"Trommel nicht beim Kunden (zuletzt: {zuletzt.status.iloc[0]}, {zuletzt.firma.iloc[0]}/{zuletzt.kundennummer.iloc[0]})")
                elif ed < pd.to_datetime(r.auftragsdatum).date(): fehler = "Eingangsdatum liegt vor dem Auftragsdatum"
                else: ziel = "Gutschrift erstellen" if r.status == "Verrechnet" else "Historie"
                seen.add(t)
                rows.append(dict(Zeile=pos, Trommelnummer=t, id=(int(r.id) if r else None),
                    Kunde=(f"{r.firma}/{r.kundennummer} {r.kundenname}" if r else ""),
                    Auftragsnummer=(r.auftragsnummer if r else ""), Status=(r.status if r else ""),
                    Ziel=ziel, Fehler=fehler))
            st.session_state.se_pending = {"ed": ed, "rows": rows}; st.rerun()
        return
    ed, rows = pend["ed"], pend["rows"]
    ok = [r for r in rows if not r["Fehler"]]
    st.subheader(f"Kontrolle – Eingangsdatum {fmt(ed)}")
    st.dataframe(pd.DataFrame(rows).drop(columns=["id"]), hide_index=True)
    fehl = [r for r in rows if r["Fehler"] and r["Fehler"] != "Doppelt eingegeben"]
    st.write(f"Buchbar: **{len(ok)}** · Fehler: **{len(rows) - len(ok)}**"
             + (f" – davon **{len(fehl)}** kommen nach „Fehler Trommeln“ (Doppelte werden ignoriert)." if fehl else ""))
    b1, b2, _ = st.columns([1, 1, 3])
    with b1:
        buchen = st.button(f"{len(ok)} buchen" + (f" + {len(fehl)} Fehler ablegen" if fehl else ""), type="primary",
                           disabled=not ok and not fehl)
    with b2:
        if st.button("Zurück zur Eingabe"): st.session_state.se_pending = None; st.rerun()
    if buchen:
        done, hist, gut, fails = 0, 0, 0, []
        for r in ok:
            try: err, neu = eingang_buchen(r["id"], ed)
            except Forbidden as e: st.error(str(e)); return
            if err: fails.append(f"{r['Trommelnummer']}: {err}")
            else:
                done += 1; gut += neu == "Gutschrift offen"; hist += neu == "Eingegangen"
        zu_fehler = [(r["Trommelnummer"], r["Fehler"]) for r in fehl] + \
                    [(x.split(": ", 1)[0], x.split(": ", 1)[1]) for x in fails]
        if zu_fehler:
            try: fehler_speichern(zu_fehler, ed)
            except Forbidden as e: st.error(str(e)); return
        st.session_state.se_pending = None; st.session_state.se_k = k + 1
        st.session_state.flash = (f"{done} Trommeln gebucht: {hist} in die Historie, {gut} zu „Gutschrift erstellen“."
                                  + (f" {len(zu_fehler)} Trommeln unter „Fehler Trommeln“ abgelegt." if zu_fehler else ""))
        st.rerun()

def page_fehler(u):
    st.header("Fehler Trommeln")
    if u.rolle not in PERM["fehler_sehen"]: st.warning("Keine Berechtigung."); return
    kann = u.rolle in PERM["fehler_bearbeiten"]
    st.caption("Hier landen Trommeln, deren Eingang nicht gebucht werden konnte (z. B. Trommel nicht vorhanden oder nicht beim Kunden). "
               "Verwaltung/Admin klären den Fall, buchen ihn erneut oder markieren ihn als erledigt.")
    c1, _ = st.columns([1, 3])
    with c1: sicht = st.radio("Anzeigen", ["Offen", "Erledigt", "Alle"], horizontal=True, key="fe_s")
    df = q("SELECT id,zeit,benutzer,trommelnummer,eingangsdatum,grund,status,erledigt_am,erledigt_von,bemerkung "
           "FROM eingang_fehler ORDER BY id DESC LIMIT 5000")
    if sicht != "Alle": df = df[df.status == sicht]
    if df.empty: st.success("Keine Einträge." if sicht != "Offen" else "Keine offenen Fehler-Trommeln."); return
    d = lambda x: pd.to_datetime(x).dt.strftime("%d.%m.%Y %H:%M") if len(x) else x
    out = pd.DataFrame({"id": df.id, "Erfasst": d(df.zeit), "Von": df.benutzer, "Trommelnummer": df.trommelnummer,
        "Eingangsdatum": pd.to_datetime(df.eingangsdatum).dt.strftime("%d.%m.%Y"), "Grund": df.grund, "Status": df.status,
        "Erledigt am": [fmt(pd.to_datetime(x)) if pd.notna(x) else "" for x in df.erledigt_am],
        "Erledigt von": df.erledigt_von.fillna(""), "Bemerkung": df.bemerkung.fillna("")})
    st.caption(f"{len(out)} Einträge")
    st.dataframe(out.drop(columns=["id"]), hide_index=True)
    xlsx_button(out.drop(columns=["id"]), "Fehler_Trommeln", "x_fehler")
    offen = out[out.Status == "Offen"]
    if not kann or offen.empty: return
    st.subheader("Bearbeiten")
    lab = {f"{r.Trommelnummer} · {r.Erfasst} · {r.Grund}": int(r.id) for r in offen.itertuples()}
    sel = st.multiselect("Einträge wählen", list(lab), key="fe_sel")
    bem = st.text_input("Bemerkung (optional)", key="fe_bem")
    a, b, _ = st.columns([1, 1, 2])
    with a: nach = st.button("Erneut buchen", help="Bucht den Eingang, falls die Trommel inzwischen beim Kunden steht (z. B. Ausgang nachgetragen)")
    with b: erl = st.button("Als erledigt markieren")
    if (nach or erl) and not sel: st.warning("Bitte Einträge wählen.")
    elif nach or erl:
        try: n, meld = fehler_bearbeiten([lab[x] for x in sel], bem, nachbuchen=nach)
        except Forbidden as e: st.error(str(e)); return
        for m in meld: st.warning(m)
        if n: st.session_state.flash = f"{n} Einträge erledigt."; st.rerun()

def page_statistik(u):
    st.header("Statistik")
    heute = date.today().isoformat()
    df = q("""SELECT b.firma,b.kundennummer,k.kundenname,
        SUM(CASE WHEN b.status='Offen' THEN 1 ELSE 0 END) AS offen,
        SUM(CASE WHEN b.status='Verrechnet' THEN 1 ELSE 0 END) AS verrechnet,
        SUM(CASE WHEN b.status='Offen' AND b.mietzeit_bis < :h THEN 1 ELSE 0 END) AS ueber
        FROM trommelbewegungen b LEFT JOIN kunden k ON k.firma=b.firma AND k.kundennummer=b.kundennummer
        WHERE b.status IN ('Offen','Verrechnet') GROUP BY b.firma,b.kundennummer,k.kundenname""", h=heute)
    df = nur_erlaubt(df, u)
    gut = nur_erlaubt(q("SELECT firma, COUNT(*) AS n FROM trommelbewegungen WHERE status='Gutschrift offen' GROUP BY firma"), u).n.sum()
    if df.empty: st.info("Keine offenen oder verrechneten Trommeln vorhanden."); return
    for c in ("offen", "verrechnet", "ueber"): df[c] = df[c].astype(int)
    m = st.columns(5)
    m[0].metric("Trommeln beim Kunden", int(df.offen.sum() + df.verrechnet.sum())); m[1].metric("Offen", int(df.offen.sum()))
    m[2].metric("Verrechnet", int(df.verrechnet.sum())); m[3].metric("Mietzeit überschritten (offen)", int(df.ueber.sum()))
    m[4].metric("Gutschriften offen", int(gut))
    farben = ["#B70E0C", "#B9B9B9"]  # Offen = Rot, Verrechnet = Hellgrau
    st.subheader("Pro Firma")
    fi = df.groupby("firma")[["offen", "verrechnet", "ueber"]].sum().sort_index()
    st.bar_chart(fi[["offen", "verrechnet"]].rename(columns={"offen": "Offen", "verrechnet": "Verrechnet"}),
                 color=farben)
    st.dataframe(fi.rename(columns={"offen": "Offen", "verrechnet": "Verrechnet", "ueber": "davon Mietzeit überschritten"})
                 .rename_axis("Firma"))
    st.subheader("Pro Kunde")
    c1, c2, _ = st.columns([1, 1, 2])
    with c1: fsel = firma_auswahl(sorted(df.firma.unique()), "stat_f")
    with c2: top = int(st.number_input("Max. Kunden im Diagramm", 5, 200, 30, step=5))
    d = df if fsel == "Alle" else df[df.firma == fsel]
    d = d.assign(gesamt=d.offen + d.verrechnet).sort_values("gesamt", ascending=False).head(top)
    d = d.sort_values(["firma", "kundennummer"])
    d["Kunde"] = [f"{r.firma}/{r.kundennummer} {sx(r.kundenname)[:20]}" for r in d.itertuples()]
    st.caption(f"Diagramm zeigt die {len(d)} Kunden mit den meisten Trommeln." if len(df if fsel == 'Alle' else df[df.firma == fsel]) > top else "")
    st.bar_chart(d.set_index("Kunde")[["offen", "verrechnet"]].rename(columns={"offen": "Offen", "verrechnet": "Verrechnet"}),
                 color=farben)
    st.dataframe(d[["Kunde", "offen", "verrechnet", "ueber"]].rename(columns={"offen": "Offen", "verrechnet": "Verrechnet",
                 "ueber": "davon Mietzeit überschritten"}), hide_index=True)

def page_kunden(u):
    st.header("Kunden")
    fl = erlaubte_firmen(u); vertrieb = u.rolle == "Vertrieb"
    df = nur_erlaubt(q("SELECT firma,kundennummer,kundenname,ansprechpartner,email,versand_aktiv FROM kunden ORDER BY firma,kundennummer"), u)
    s = st.text_input("🔍 Suche").strip().lower()
    if s: df = df[df.astype(str).apply(lambda c: c.str.lower().str.contains(s, regex=False)).any(axis=1)]
    st.dataframe(df.rename(columns={"firma": "Firma", "kundennummer": "Kundennummer", "kundenname": "Kundenname",
        "ansprechpartner": "Ansprechpartner", "email": "E-Mail", "versand_aktiv": "Versand aktiv"}),
        hide_index=True)
    st.subheader("Kunde anlegen" if vertrieb else "Kunde anlegen / ändern")
    st.caption("Es können nur neue Kunden angelegt werden, bestehende Kunden sind für Vertrieb gesperrt." if vertrieb
               else "Existiert Firma + Kundennummer bereits, werden die Stammdaten aktualisiert.")
    c1, _ = st.columns([1, 3])
    with c1:
        f = st.text_input("Firma (2 Zeichen)", max_chars=2, key="kf") if fl is None else st.selectbox("Firma", fl, key="kf_sel")
        n = st.text_input("Kundennummer", key="kn")
        ex = kunde_get(norm_firma(f), norm_knr(n)) if len(norm_firma(f)) == 2 and norm_knr(n) else None
        sperre = bool(ex and vertrieb)
        if ex: st.info("Dieser Kunde existiert bereits und kann nicht geändert werden." if vertrieb else "Bestehender Kunde wird bearbeitet.")
        key = f"{norm_firma(f)}|{norm_knr(n)}"
        name = st.text_input("Kundenname", value=ex.kundenname if ex else "", key="kname" + key, disabled=sperre)
        ap = st.text_input("Ansprechpartner", value=(ex.ansprechpartner or "") if ex else "", key="kap" + key, disabled=sperre)
        em = st.text_input("E-Mail-Adresse", value=(ex.email or "") if ex else "", key="kem" + key, disabled=sperre)
        vs = st.checkbox("E-Mail-Versand aktiv", value=bool(ex.versand_aktiv) if ex else False, key="kvs" + key, disabled=sperre)
        if st.button("Speichern", type="primary", disabled=sperre):
            try: res, err = kunde_speichern(f, n, name, ap, em, vs)
            except Forbidden as e: res, err = None, str(e)
            if err: st.error(err)
            else: st.session_state.flash = f"Kunde {res}."; st.rerun()

def page_import(u):
    st.header("CSV-Import")
    opts = []
    if u.rolle in PERM["kunden_import"]: opts.append("Kunden")
    if u.rolle in PERM["trommel_import"]: opts.append("Trommelausgänge")
    typ = st.radio("Was importieren?", opts, horizontal=True)
    up = st.file_uploader("CSV-Datei (Semikolon oder Komma)", type=["csv", "txt"])
    if not up: return
    try: df = read_csv(up)
    except Exception as e: st.error(f"Datei nicht lesbar: {e}"); return
    if typ == "Kunden": import_kunden(df, u)
    else: import_trommeln(df)

def import_kunden(df, u):
    fl = erlaubte_firmen(u)
    rows = pd.DataFrame({"Firma": col(df, "firma").map(norm_firma), "Kundennummer": col(df, "kundennummer", "kundennr").map(norm_knr),
        "Kundenname": col(df, "kundenname", "name"), "Ansprechpartner": col(df, "ansprechpartner"),
        "E-Mail": col(df, "email", "emailadresse"), "Versand aktiv": col(df, "versandaktiv", "versand").map(truthy)})
    ex = {(r.firma, r.kundennummer) for r in q("SELECT firma,kundennummer FROM kunden").itertuples()}
    stat, err, seen = [], [], set()
    for r in rows.itertuples(index=False):
        k = (r[0], r[1]); e = None
        if len(r[0]) != 2: e = "Firma muss genau 2 Zeichen haben"
        elif not r[1]: e = "Kundennummer fehlt"
        elif not str(r[2]).strip(): e = "Kundenname fehlt"
        elif r[4] and not EMAIL_RE.match(r[4].strip()): e = "E-Mail ungültig"
        elif r[5] and not r[4].strip(): e = "Versand aktiv ohne E-Mail"
        elif fl is not None and r[0] not in fl: e = "Keine Berechtigung für diese Firma"
        elif u.rolle == "Vertrieb" and k in ex: e = "Kunde existiert bereits (Vertrieb darf nicht ändern)"
        elif k in seen: e = "Doppelt in Datei"
        seen.add(k); err.append(e or ""); stat.append("Fehler" if e else ("Update" if k in ex else "Neu"))
    rows.insert(0, "Zeile", range(2, len(rows) + 2)); rows["Status"] = stat; rows["Fehler"] = err
    st.subheader("Vorschau"); st.dataframe(rows, hide_index=True)
    ok = rows[rows.Status != "Fehler"]
    st.write(f"Neu: {(ok.Status=='Neu').sum()} · Aktualisieren: {(ok.Status=='Update').sum()} · Fehler: {(rows.Status=='Fehler').sum()}")
    if len(ok) and st.button("Gültige Kunden jetzt importieren", type="primary"):
        done, fails = 0, []
        try:
            for r in ok.itertuples(index=False):
                _, err = kunde_speichern(r[1], r[2], r[3], r[4], r[5], r[6])
                if err: fails.append(f"Zeile {r[0]}: {err}")
                else: done += 1
        except Forbidden as e: st.error(str(e)); return
        st.success(f"{done} Kunden verarbeitet. Nicht importiert: {(rows.Status=='Fehler').sum() + len(fails)} Zeilen.")
        for x in fails: st.error(x)

def import_trommeln(df):
    rows = pd.DataFrame({"Firma": col(df, "firma").map(norm_firma), "Kundennummer": col(df, "kundennummer", "kundennr").map(norm_knr),
        "Auftragsnummer": col(df, "auftragsnummer", "auftrag").str.strip(), "Trommelnummer": col(df, "trommelnummer", "trommel").str.strip(),
        "Auftragsdatum": col(df, "auftragsdatum", "datum").map(parse_date), "Infotext": col(df, "infotext", "info"),
        "Verrechnungsdatum": col(df, "verrechnungsdatum", "verrechnetam").map(lambda x: parse_date(x) if str(x).strip() else None),
        "Verrechnungsnummer": col(df, "verrechnungsnummer", "verrechnungsnr").str.strip()})
    vd_roh = col(df, "verrechnungsdatum", "verrechnetam").astype(str).str.strip()
    cust = {(r.firma, r.kundennummer) for r in q("SELECT firma,kundennummer FROM kunden").itertuples()}
    offen = set(q(f"SELECT trommelnummer FROM trommelbewegungen WHERE {AKTIV_SQL}").trommelnummer)
    err, seen = [], set()
    for r in rows.itertuples(index=False):
        e = None
        if not r[0]: e = "Firma fehlt"
        elif len(r[0]) != 2: e = "Firma nicht genau 2 Zeichen"
        elif not r[1]: e = "Kundennummer fehlt"
        elif (r[0], r[1]) not in cust: e = f"Kunde {r[0]}/{r[1]} nicht in Kundendatenbank"
        elif not r[2]: e = "Auftragsnummer fehlt"
        elif not r[3]: e = "Trommelnummer fehlt"
        elif r[4] is None: e = "Auftragsdatum ungültig"
        elif vd_roh.iloc[len(err)] and r[6] is None: e = "Verrechnungsdatum ungültig"
        elif (r[6] is None) != (not r[7]): e = "Verrechnungsdatum und Verrechnungsnummer nur gemeinsam angeben"
        elif r[6] is not None and r[6] < r[4]: e = "Verrechnungsdatum liegt vor dem Auftragsdatum"
        elif r[3] in offen: e = "Trommel hat bereits offenen Vorgang"
        elif r[3] in seen: e = "Trommel in Datei mehrfach (nur ein offener Vorgang möglich)"
        if not e: seen.add(r[3])
        err.append(e or "")
    rows.insert(0, "Zeile", range(2, len(rows) + 2))
    reg = firmen_regeln()
    rows["Mietzeit bis"] = [mietzeit_bis(d, mietdauer(fm, reg)) if d else None for d, fm in zip(rows["Auftragsdatum"], rows["Firma"])]
    rows["Status"] = ["Fehler" if e else ("OK + verrechnet" if (r7 is not None and r8) else "OK")
                      for e, r7, r8 in zip(err, rows["Verrechnungsdatum"], rows["Verrechnungsnummer"])]
    rows["Fehler"] = err
    show = rows.copy()
    for c in ("Auftragsdatum", "Mietzeit bis", "Verrechnungsdatum"): show[c] = show[c].map(lambda d: fmt(d) if d else "")
    st.subheader("Vorschau"); st.dataframe(show, hide_index=True)
    ok = rows[rows.Status.isin(["OK", "OK + verrechnet"])]; bad = len(rows) - len(ok)
    st.write(f"Gültig: {len(ok)} · Fehlerhaft (werden nicht importiert): {bad}")
    if len(ok) and st.button("Gültige Trommeln jetzt importieren", type="primary"):
        n, fails = 0, []
        for r in ok.itertuples(index=False):
            try: e = ausgang_buchen(r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8])
            except Forbidden as ex_: st.error(str(ex_)); return
            if e: fails.append(f"Zeile {r[0]}: {'; '.join(e)}")
            else: n += 1
        st.success(f"{n} Trommelausgänge importiert.")
        for f in fails: st.error(f)

def page_dokumente(u):
    st.header("Dokumenten-Management")
    try: require("dokumente")
    except Forbidden as e: st.error(str(e)); return
    st.caption("Firmenverwaltung und Einstellungen – für jede Firma getrennt: Mietdauer, Verrechnungsfrist, "
               "Fußzeile, Infotext und Firmenlogo (für die PDF-Mahnlisten).")
    ein_alle = dok_einstellungen()
    with st.expander("➕ Neue Firma anlegen"):
        nk = st.session_state.get("nf_k", 0)
        a1, a2, a3, a4 = st.columns([1, 2, 1, 1])
        nf = a1.text_input("Kürzel (2 Zeichen)", max_chars=2, key=f"nf_{nk}")
        nb = a2.text_input("Bezeichnung (optional)", key=f"nb_{nk}")
        nm = a3.number_input("Mietdauer (Monate)", 1, 36, 6, key=f"nm_{nk}")
        nv = a4.number_input("Verrechnung nach (Monate)", 1, 36, 5, key=f"nv_{nk}")
        if st.button("Firma anlegen"):
            try: err = firma_anlegen(nf, nb, int(nm), int(nv))
            except Forbidden as ex: err = str(ex)
            if err: st.error(err)
            else:
                st.session_state.nf_k = nk + 1; st.session_state.dok_f = norm_firma(nf)
                st.session_state.flash = (f"Firma {norm_firma(nf)} angelegt – Fußzeile, Infotext und Logo "
                                          "kannst du jetzt direkt darunter ergänzen.")
                st.rerun()
    firmen = alle_firmen()
    if not firmen: st.info("Es gibt noch keine Firmen – oben eine neue Firma anlegen."); return
    c0, _ = st.columns([1, 3])
    with c0:
        f = st.selectbox("Firma", firmen, key="dok_f",
                         format_func=lambda x: f"{x} – {ein_alle[x]['bezeichnung']}" if ein_alle.get(x, {}).get("bezeichnung") else x)
    e = ein_alle.get(f, {})
    k = st.session_state.get("dok_k", 0); sfx = f"{f}_{k}"
    bez = st.text_input("Bezeichnung der Firma (optional)", value=e.get("bezeichnung", ""), key="dok_bez_" + sfx)
    st.markdown("**Mietzeit und Verrechnung**")
    m1, m2, m3 = st.columns([1, 1, 2])
    with m1: mdauer = st.number_input("Mietdauer (Monate)", 1, 36, int(e.get("mietdauer") or 6), key="dok_md_" + sfx)
    with m2: vnach = st.number_input("Anzeige unter „Verrechnung“ nach (Monate)", 1, 36,
                                     int(e.get("verrechnung_nach") or 6), key="dok_vn_" + sfx)
    with m3: st.caption("„Mietzeit bis“ = Auftragsdatum + Mietdauer (gilt für neu gebuchte Ausgänge; bestehende Trommeln "
                        "behalten ihr Datum). Eine offene Trommel erscheint unter „Verrechnung“, sobald Auftragsdatum + "
                        "diese Monate erreicht sind (gilt sofort für alle offenen Trommeln dieser Firma).")
    c1, c2 = st.columns(2)
    with c1:
        fuss = st.text_area("Fußzeile (wird zentriert auf jeder Seite gedruckt, max. 4 Zeilen)",
                            value=e.get("fusszeile", ""), height=120, key="dok_fuss_" + sfx,
                            placeholder="Firmenname GmbH · Straße 1 · 1010 Wien\nTel. … · office@firma.at")
        info = st.text_area("Infotext (wird auf jeder Mahnliste dieser Firma unter dem Kundenkopf gedruckt)",
                            value=e.get("infotext", ""), height=180, key="dok_info_" + sfx)
    with c2:
        st.markdown("**Firmenlogo** (PNG oder JPG, max. 2 MB – erscheint rechts oben im PDF)")
        if e.get("logo"):
            st.image(e["logo"], width=200); st.caption(f"Aktuelles Logo: {e.get('logo_name') or ''}")
            entf = st.checkbox("Logo entfernen", key="dok_entf_" + sfx)
        else:
            st.caption("Noch kein Logo hinterlegt."); entf = False
        up = st.file_uploader("Neues Logo hochladen", type=["png", "jpg", "jpeg"], key="dok_up_" + sfx)
    logo_neu = up.getvalue() if up else None
    b1, b2, _ = st.columns([1, 1, 3])
    with b1:
        if st.button("Speichern", type="primary"):
            try: err = dok_speichern(f, fuss, info, logo_neu, up.name if up else None, entf, bez, int(mdauer), int(vnach))
            except Forbidden as ex: err = str(ex)
            if err: st.error(err)
            else:
                st.session_state.dok_k = k + 1
                st.session_state.flash = f"Einstellungen für Firma {f} gespeichert."; st.rerun()
    with b2:
        if st.button("Vorschau-PDF erstellen"):
            logo = None if entf else (logo_neu or e.get("logo"))
            beispiel = [("TR-1001", "470001", date(2025, 6, 2), date(2025, 12, 2), "Baustelle Beispiel", "Mietzeit überschritten"),
                        ("TR-1002", "470015", date(2026, 9, 14), date(2027, 3, 14), "", "Offen")]
            st.session_state.dok_prev = (f, mahn_pdf([(f, f"Beispielkunde GmbH ({f}/12345)", "Max Mustermann", beispiel)],
                {f: dict(fusszeile=fuss, infotext=info, logo=logo)}))
    pv = st.session_state.get("dok_prev")
    if pv and pv[0] == f:
        st.download_button("⬇ Vorschau-PDF herunterladen", pv[1], file_name=f"Vorschau_{f}.pdf", mime="application/pdf")

def page_start(u):
    st.header("Startseite")
    df = nur_erlaubt(q(BASE), u).copy()
    if df.empty: st.info("Noch keine Buchungen vorhanden."); return
    heute = date.today()
    c1, _ = st.columns([1, 3])
    with c1: fsel = firma_auswahl(sorted(df.firma.unique()), "start_f")
    if fsel != "Alle": df = df[df.firma == fsel].copy()
    for c in ("auftragsdatum", "mietzeit_bis", "eingangsdatum"): df[c] = pd.to_datetime(df[c]).dt.date
    aktiv = df[df.status.isin(["Offen", "Verrechnet"])].copy()
    ueber = aktiv[(aktiv.status == "Offen") & pd.Series([m < heute for m in aktiv.mietzeit_bis], index=aktiv.index, dtype=bool)]
    zv = zu_verrechnen(u)
    if fsel != "Alle": zv = zv[zv.firma == fsel]
    monat = date(heute.year, heute.month, 1)
    n_aus = int(sum(1 for d, s_ in zip(df.auftragsdatum, df.status) if s_ != "Storniert" and d >= monat))
    n_ein = int(sum(1 for d in df.eingangsdatum if pd.notna(d) and d >= monat))
    a = st.columns(4)
    a[0].metric("Trommeln beim Kunden", len(aktiv)); a[1].metric("Mietzeit überschritten", len(ueber))
    a[2].metric("Zu verrechnen", len(zv)); a[3].metric("Verrechnet (noch beim Kunden)", int((aktiv.status == "Verrechnet").sum()))
    b = st.columns(4)
    b[0].metric("Gutschriften offen", int((df.status == "Gutschrift offen").sum()))
    b[1].metric("Ausgänge diesen Monat", n_aus); b[2].metric("Eingänge diesen Monat", n_ein)
    farben = ["#B70E0C", "#B9B9B9"]
    g1, g2 = st.columns(2)
    with g1:
        st.subheader("Ausgänge und Eingänge pro Monat")
        lab = [str(pd.Period(heute, "M") - i) for i in range(11, -1, -1)]
        ma = pd.Series([f"{d:%Y-%m}" for d, s_ in zip(df.auftragsdatum, df.status) if s_ != "Storniert"], dtype=str).value_counts()
        me = pd.Series([f"{d:%Y-%m}" for d in df.eingangsdatum if pd.notna(d)], dtype=str).value_counts()
        st.bar_chart(pd.DataFrame({"Ausgänge": [int(ma.get(x, 0)) for x in lab], "Eingänge": [int(me.get(x, 0)) for x in lab]},
                                  index=lab), color=farben)
    with g2:
        st.subheader("Top 10 Kunden – Trommeln beim Kunden")
        if aktiv.empty: st.caption("Keine Trommeln beim Kunden.")
        else:
            t = aktiv.groupby(["firma", "kundennummer", "kundenname", "status"]).size().unstack(fill_value=0)
            t = t.reindex(columns=["Offen", "Verrechnet"], fill_value=0)
            t = t.assign(g=t.sum(axis=1)).sort_values("g", ascending=False).head(10).drop(columns="g").reset_index()
            t["Kunde"] = [f"{r.firma}/{r.kundennummer} {sx(r.kundenname)[:18]}" for r in t.itertuples()]
            st.bar_chart(t.set_index("Kunde")[["Offen", "Verrechnet"]], color=farben)
    st.subheader("Am längsten überfällig (Top 10)")
    if ueber.empty: st.caption("Keine überfälligen Trommeln.")
    else:
        top = ueber.sort_values("mietzeit_bis").head(10)
        st.dataframe(pd.DataFrame({"Firma": top.firma, "Kunde": [f"{r.kundennummer} {sx(r.kundenname)}" for r in top.itertuples()],
            "Trommelnummer": top.trommelnummer, "Auftragsnummer": top.auftragsnummer,
            "Mietzeit bis": [fmt(m) for m in top.mietzeit_bis], "Tage überfällig": [(heute - m).days for m in top.mietzeit_bis]}),
            hide_index=True)

def kunden_auswahl(u, key):
    """Firma-Dropdown + Kundensuche (Nummer oder Name) mit Vorschlägen zum Anklicken. Rückgabe (firma, knr) oder None."""
    kd = nur_erlaubt(q("SELECT firma,kundennummer,kundenname FROM kunden ORDER BY firma,kundennummer"), u)
    if kd.empty: st.info("Keine Kunden vorhanden."); return None
    c1, c2 = st.columns(2)
    with c1: fsel = firma_auswahl(sorted(kd.firma.unique()), key + "_f")
    if fsel != "Alle": kd = kd[kd.firma == fsel]
    gueltig = {(r.firma, r.kundennummer): (r.firma, r.kundennummer, sx(r.kundenname)) for r in kd.itertuples()}
    def waehlen(fk, nk, lbl):
        st.session_state[key + "_sel"] = (fk, nk); st.session_state[key + "_q"] = lbl
    with c2: qtxt = st.text_input("Kunde (Kundennummer oder Name eingeben)", key=key + "_q").strip()
    sel = st.session_state.get(key + "_sel")
    if sel not in gueltig: sel = None
    if not qtxt: st.info("Kundennummer oder Name eingeben, dann den passenden Vorschlag anklicken."); return None
    if sel and qtxt == f"{sel[1]} – {gueltig[sel][2]}": return sel
    toks = qtxt.lower().split()
    treffer = [k for k in gueltig.values() if all(t in f"{k[1]} {k[2]}".lower() for t in toks)]
    if not treffer: st.warning("Kein Kunde gefunden."); return None
    st.caption(f"{len(treffer)} Vorschläge – zum Auswählen anklicken" + (" (die ersten 10)" if len(treffer) > 10 else ""))
    for k in sorted(treffer, key=lambda k: (k[1], k[0]))[:10]:
        st.button(f"{k[1]} – {k[2]}   ·   Firma {k[0]}", key=f"{key}_sug_{k[0]}_{k[1]}",
                  on_click=waehlen, args=(k[0], k[1], f"{k[1]} – {k[2]}"))
    return None

def page_kundenansicht(u):
    st.header("Kundenansicht")
    sel = kunden_auswahl(u, "kv")
    if not sel: return
    f, n = sel
    kd = kunde_get(f, n)
    df = q(BASE + " WHERE b.firma=:f AND b.kundennummer=:k ORDER BY b.auftragsdatum DESC, b.trommelnummer", f=f, k=n)
    heute = date.today()
    st.markdown(f"### {kd.kundenname}  \n**Firma {f} · Kundennummer {n}**  \n"
                f"Ansprechpartner: {sx(kd.ansprechpartner) or '–'}  \nE-Mail: {sx(kd.email) or '–'} · "
                f"Versand aktiv: {'Ja' if kd.versand_aktiv else 'Nein'}")
    mz = pd.to_datetime(df.mietzeit_bis).dt.date if not df.empty else pd.Series([], dtype=object)
    offen = df.status == "Offen"
    ueber = int(sum(1 for s_, m in zip(df.status, mz) if s_ == "Offen" and m < heute))
    a = st.columns(5)
    a[0].metric("Beim Kunden", int(df.status.isin(["Offen", "Verrechnet"]).sum())); a[1].metric("Mietzeit überschritten", ueber)
    a[2].metric("Verrechnet", int((df.status == "Verrechnet").sum())); a[3].metric("Gutschrift offen", int((df.status == "Gutschrift offen").sum()))
    a[4].metric("Buchungen gesamt", int((df.status != "Storniert").sum()))
    if df.empty: st.info("Für diesen Kunden gibt es noch keine Trommelbuchungen."); return
    akt = df[df.status.isin(["Offen", "Verrechnet"])]
    if not akt.empty:
        rows = [(r.trommelnummer, r.auftragsnummer, to_date(pd.to_datetime(r.auftragsdatum)), to_date(pd.to_datetime(r.mietzeit_bis)),
                 sx(r.infotext), "Verrechnet" if r.status == "Verrechnet" else
                 ("Mietzeit überschritten" if pd.to_datetime(r.mietzeit_bis).date() < heute else "Offen"))
                for r in akt.sort_values("mietzeit_bis").itertuples()]
        st.download_button("⬇ Mahnliste als PDF", mahn_pdf([(f, f"{kd.kundenname} ({f}/{n})", sx(kd.ansprechpartner), rows)],
            dok_einstellungen()), file_name=f"Mahnliste_{f}_{re.sub(r'[^A-Za-z0-9._-]', '_', n)}_{heute:%Y-%m-%d}.pdf",
            mime="application/pdf", key="kv_pdf")
    alle = ["Offen", "Verrechnet", "Gutschrift offen", "Eingegangen", "Gutschrift erstellt", "Storniert"]
    sicht = st.multiselect("Status anzeigen", alle, default=["Offen", "Verrechnet", "Gutschrift offen"], key="kv_status")
    df = df[df.status.isin(sicht)].copy()
    df["status"] = ["Offen (Mietzeit überschritten)" if (s_ == "Offen" and pd.to_datetime(m).date() < heute) else s_
                    for s_, m in zip(df.status, df.mietzeit_bis)]
    show_df(df, "s_kv", f"Kunde_{f}_{n}")

def page_korrektur(u):
    st.header("Korrektur / Storno")
    if u.rolle not in PERM["korrektur"]: st.warning("Keine Berechtigung."); return
    st.caption("Falsch gebuchte Vorgänge korrigieren, stornieren oder einen Eingang rückgängig machen. "
               "Es wird nichts gelöscht – jede Änderung steht mit Benutzer und Grund im Änderungsprotokoll.")
    c1, _ = st.columns([1, 3])
    with c1: qtxt = st.text_input("Trommelnummer oder Auftragsnummer", key="kor_q").strip()
    if not qtxt: st.info("Trommelnummer oder Auftragsnummer (auch nur ein Teil davon) eingeben."); return
    df = nur_erlaubt(q(BASE_ID + " WHERE LOWER(b.trommelnummer) LIKE :p OR LOWER(b.auftragsnummer) LIKE :p "
                       "ORDER BY b.id DESC LIMIT 30", p=f"%{qtxt.lower()}%"), u)
    if df.empty: st.warning("Keine Buchung gefunden."); return
    labels = {f"#{r.id} · {r.trommelnummer} · {r.firma}/{r.kundennummer} {sx(r.kundenname)} · Auftrag {r.auftragsnummer} · "
              f"{fmt(pd.to_datetime(r.auftragsdatum).date())} · {r.status}": r for r in df.itertuples()}
    sel = st.selectbox("Buchung wählen", list(labels), key="kor_sel")
    r = labels[sel]; bid = int(r.id)
    dat = lambda x: fmt(pd.to_datetime(x).date()) if pd.notna(x) else ""
    st.table(pd.DataFrame({"Feld": ["Status", "Firma", "Kunde", "Auftragsnummer", "Trommelnummer", "Auftragsdatum", "Mietzeit bis",
        "Eingangsdatum", "Verrechnungsnr.", "Verrechnungsdatum", "Gutschriftsnr.", "Infotext", "Stornogrund"],
        "Wert": [r.status, r.firma, f"{r.kundennummer} {sx(r.kundenname)}", r.auftragsnummer, r.trommelnummer, dat(r.auftragsdatum),
                 dat(r.mietzeit_bis), dat(r.eingangsdatum), sx(r.verrechnungsnummer), dat(r.verrechnungsdatum),
                 sx(r.gutschriftsnummer), sx(r.infotext), sx(r.stornogrund)]}).set_index("Feld"))
    k = f"{bid}_{st.session_state.get('kor_k', 0)}"
    def fertig(text_):
        st.session_state.kor_k = st.session_state.get("kor_k", 0) + 1; st.session_state.flash = text_; st.rerun()
    t1, t2, t3 = st.tabs(["✏️ Korrigieren", "🚫 Ausgang stornieren", "↩ Eingang rückgängig"])
    with t1:
        if r.status == "Storniert": st.info("Stornierte Buchungen können nicht korrigiert werden.")
        else:
            a1, a2 = st.columns(2)
            knr = a1.text_input("Kundennummer", value=r.kundennummer, key="kk_" + k)
            auf = a1.text_input("Auftragsnummer", value=r.auftragsnummer, key="ka_" + k)
            tro = a1.text_input("Trommelnummer", value=r.trommelnummer, key="kt_" + k)
            adat = a2.date_input("Auftragsdatum", value=pd.to_datetime(r.auftragsdatum).date(), format="DD.MM.YYYY", key="kd_" + k)
            ein = a2.date_input("Eingangsdatum", value=pd.to_datetime(r.eingangsdatum).date(), format="DD.MM.YYYY",
                                key="ke_" + k) if pd.notna(r.eingangsdatum) else None
            inf = a2.text_area("Infotext", value=sx(r.infotext), height=80, key="ki_" + k)
            gr = st.text_input("Grund / Bemerkung (optional)", key="kg_" + k)
            st.caption("Ändert sich das Auftragsdatum, wird „Mietzeit bis“ nach der Mietdauer der Firma neu berechnet.")
            if st.button("Korrektur speichern", type="primary", key="kb_" + k):
                try: err = korrigieren(bid, knr, auf, tro, adat, inf, ein, gr)
                except Forbidden as e: err = str(e)
                if err: st.error(err)
                else: fertig("Buchung korrigiert.")
    with t2:
        if r.status != "Offen":
            st.info({"Verrechnet": "Die Trommel ist verrechnet – zuerst unter „Offene Trommeln“ die Verrechnung zurücknehmen.",
                     "Storniert": "Diese Buchung ist bereits storniert."}.get(r.status,
                     "Nur offene Ausgänge können storniert werden. Bei zurückgegebenen Trommeln zuerst den Eingang rückgängig machen."))
        else:
            st.write("Der Ausgang wird als **Storniert** markiert (bleibt in der Historie sichtbar). Die Trommel ist danach wieder frei.")
            gr = st.text_input("Grund (Pflicht)", key="sg_" + k)
            if st.button("Ausgang stornieren", type="primary", key="sb_" + k):
                try: err = storno_ausgang(bid, gr)
                except Forbidden as e: err = str(e)
                if err: st.error(err)
                else: fertig("Ausgang storniert.")
    with t3:
        if r.status not in ("Eingegangen", "Gutschrift offen"):
            st.info("Nur Trommeln im Status „Eingegangen“ oder „Gutschrift offen“ können zurückgenommen werden.")
        else:
            ziel = "Offen" if r.status == "Eingegangen" else "Verrechnet"
            st.write(f"Der Eingang wird zurückgenommen, die Trommel steht danach wieder als **{ziel}** beim Kunden.")
            gr = st.text_input("Grund (Pflicht)", key="eg_" + k)
            if st.button("Eingang rückgängig machen", type="primary", key="eb_" + k):
                try: err = eingang_rueckgaengig(bid, gr)
                except Forbidden as e: err = str(e)
                if err: st.error(err)
                else: fertig("Eingang zurückgenommen.")
    v = q("SELECT zeit,benutzer,aktion,details FROM protokoll WHERE bewegung_id=:i ORDER BY id DESC", i=bid)
    if not v.empty:
        st.subheader("Verlauf dieser Buchung")
        v["zeit"] = pd.to_datetime(v.zeit).dt.strftime("%d.%m.%Y %H:%M")
        st.dataframe(v.rename(columns={"zeit": "Zeit", "benutzer": "Benutzer", "aktion": "Aktion", "details": "Details"}), hide_index=True)

def page_protokoll(u):
    st.header("Änderungsprotokoll")
    try: require("protokoll")
    except Forbidden as e: st.error(str(e)); return
    df = q("SELECT zeit,benutzer,aktion,firma,kundennummer,trommelnummer,details FROM protokoll ORDER BY id DESC LIMIT 5000")
    if df.empty: st.info("Noch keine Einträge."); return
    df["zeit"] = pd.to_datetime(df.zeit)
    c1, c2, c3 = st.columns(3)
    von = c1.date_input("Von", value=date.today() - timedelta(days=30), format="DD.MM.YYYY")
    bis = c2.date_input("Bis", value=date.today(), format="DD.MM.YYYY")
    ben = c3.multiselect("Benutzer", sorted(df.benutzer.dropna().unique()))
    akt = st.multiselect("Aktion", sorted(df.aktion.unique()))
    s_ = st.text_input("🔍 Suche (Trommel, Kunde, Text)").strip().lower()
    d = df[(df.zeit.dt.date >= von) & (df.zeit.dt.date <= bis)]
    if ben: d = d[d.benutzer.isin(ben)]
    if akt: d = d[d.aktion.isin(akt)]
    if s_: d = d[d.astype(str).apply(lambda c: c.str.lower().str.contains(s_, regex=False)).any(axis=1)]
    out = pd.DataFrame({"Zeit": d.zeit.dt.strftime("%d.%m.%Y %H:%M:%S"), "Benutzer": d.benutzer, "Aktion": d.aktion, "Firma": d.firma,
                        "Kundennummer": d.kundennummer, "Trommelnummer": d.trommelnummer, "Details": d.details})
    st.caption(f"{len(out)} Einträge (es werden maximal die letzten 5000 geladen)")
    st.dataframe(out, hide_index=True)
    xlsx_button(out, "Aenderungsprotokoll", "x_prot")

def page_versandlog(u):
    st.header("Versandprotokoll")
    try: require("versandlog")
    except Forbidden as e: st.error(str(e)); return
    st.caption("Mahnlisten, die per E-Mail verschickt wurden (automatischer Monatsversand). Abgelegt vom Skript versand.py.")
    df = q("""SELECT v.gesendet_am, v.firma, v.kundennummer, k.kundenname, v.empfaenger, v.trommelnummern, v.art, v.gesendet_von
        FROM versandprotokoll v LEFT JOIN kunden k ON k.firma=v.firma AND k.kundennummer=v.kundennummer
        ORDER BY v.id DESC LIMIT 5000""")
    if df.empty: st.info("Noch kein E-Mail-Versand protokolliert."); return
    out = pd.DataFrame({"Gesendet am": pd.to_datetime(df.gesendet_am).dt.strftime("%d.%m.%Y %H:%M"), "Firma": df.firma,
        "Kundennr.": df.kundennummer, "Kunde": df.kundenname, "Empfänger": df.empfaenger, "Trommeln": df.trommelnummern,
        "Art": df.art, "Gesendet von": df.gesendet_von})
    s_ = st.text_input("🔍 Suche").strip().lower()
    if s_: out = out[out.astype(str).apply(lambda c: c.str.lower().str.contains(s_, regex=False)).any(axis=1)]
    st.caption(f"{len(out)} Einträge")
    st.dataframe(out, hide_index=True)
    xlsx_button(out, "Versandprotokoll", "x_versand")

def page_benutzer(u):
    st.header("Benutzerverwaltung")
    try: require("benutzer")
    except Forbidden as e: st.error(str(e)); return
    users = q("SELECT id,email,rolle,aktiv,firmen,erstellt_am FROM benutzer ORDER BY email")
    anz = users.assign(firmen=[("Alle" if v == "*" else (v if isinstance(v, str) and v else "–")) if r == "Vertrieb" else ""
                               for v, r in zip(users.firmen, users.rolle)])
    st.dataframe(anz.drop(columns=["id"]).rename(columns={"email": "E-Mail", "rolle": "Rolle", "aktiv": "Aktiv",
                 "firmen": "Sichtbare Firmen (Vertrieb)", "erstellt_am": "Erstellt am"}), hide_index=True)
    def admins_left(excl):
        return int(((users.rolle == "Admin") & users.aktiv & (users.id != excl)).sum())
    st.subheader("Neuen Benutzer anlegen")
    with st.form("nu", clear_on_submit=True):
        e = st.text_input("E-Mail"); r = st.selectbox("Rolle", ROLES, index=1)
        fsel = st.multiselect("Sichtbare Firmen (gilt nur für Vertrieb)", ["Alle"] + alle_firmen())
        p = st.text_input("Startpasswort (min. 10 Zeichen)", type="password")
        if st.form_submit_button("Anlegen"):
            e = e.strip().lower(); err = None if EMAIL_RE.match(e) else "E-Mail ungültig."
            err = err or (pw_error(p, p))
            if not err and r == "Vertrieb" and not fsel: err = "Für Vertrieb bitte mindestens eine Firma (oder „Alle“) wählen."
            if err: st.error(err)
            else:
                try:
                    with engine.begin() as c:
                        c.execute(insert(benutzer).values(email=e, passwort_hash=hash_pw(p), rolle=r, aktiv=True, firmen=firmen_wert(r, fsel)))
                        logw(c, "Benutzer angelegt", f"{e}; Rolle {r}; Firmen {firmen_wert(r, fsel)}")
                    st.success("Benutzer angelegt.")
                except IntegrityError: st.error("Diese E-Mail existiert bereits.")
    st.subheader("Benutzer ändern")
    sel = st.selectbox("Benutzer", users.email.tolist())
    row = users[users.email == sel].iloc[0]; uid = int(row.id)
    rol = st.selectbox("Rolle", ROLES, index=ROLES.index(row.rolle), key="rolsel" + sel)
    cur = row.firmen if isinstance(row.firmen, str) else ""
    curl = ["Alle"] if cur == "*" else [x for x in cur.split(",") if x]
    fsel2 = st.multiselect("Sichtbare Firmen (Vertrieb)", ["Alle"] + sorted(set(alle_firmen()) | (set(curl) - {"Alle"})),
                           default=curl, key="fsel" + sel) if rol == "Vertrieb" else []
    akt = st.checkbox("Aktiv", value=bool(row.aktiv), key="aktsel" + sel)
    npw = st.text_input("Neues Passwort (leer = unverändert)", type="password", key="npw" + sel)
    if st.button("Änderungen speichern"):
        if (rol != "Admin" or not akt) and row.rolle == "Admin" and row.aktiv and admins_left(uid) == 0:
            st.error("Der letzte aktive Admin kann nicht herabgestuft oder deaktiviert werden.")
        elif npw and len(npw) < 10: st.error("Passwort muss mindestens 10 Zeichen haben.")
        elif rol == "Vertrieb" and not fsel2: st.error("Für Vertrieb bitte mindestens eine Firma (oder „Alle“) wählen.")
        else:
            vals = dict(rolle=rol, aktiv=akt, firmen=firmen_wert(rol, fsel2))
            if npw: vals["passwort_hash"] = hash_pw(npw)
            with engine.begin() as c:
                c.execute(update(benutzer).where(benutzer.c.id == uid).values(**vals))
                logw(c, "Benutzer geändert", f"{sel}; Rolle {rol}; aktiv {akt}; Firmen {vals['firmen']}" + ("; Passwort geändert" if npw else ""))
            st.session_state.flash = "Benutzer aktualisiert."; st.rerun()

# ------------------------------------------------------------------ Main
LOGO_B64 = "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"

def design_css():
    """Klickbares Logo (Seitenleiste) und drehendes Logo statt des Lade-Männchens."""
    img = f"url(data:image/jpeg;base64,{LOGO_B64})"
    st.markdown(f"""<style>
    .st-key-logo_home {{ display: flex; justify-content: center; }}
    .st-key-logo_home button {{ background: {img} center / contain no-repeat; width: 120px; height: 120px; min-height: 120px;
        padding: 0; border: none; border-radius: 6px; color: transparent !important; box-shadow: none; }}
    .st-key-logo_home button:hover, .st-key-logo_home button:focus {{ border: none; color: transparent !important;
        background: {img} center / contain no-repeat; opacity: .85; }}
    .st-key-logo_home button p {{ color: transparent !important; }}
    [data-testid="stStatusWidget"] {{ position: relative; min-width: 34px; min-height: 34px; }}
    [data-testid="stStatusWidget"] > * {{ display: none !important; }}
    [data-testid="stStatusWidget"]::before {{ content: ""; display: block; width: 30px; height: 30px; border-radius: 4px;
        background: {img} center / contain no-repeat; animation: hg-spin 1.2s linear infinite; }}
    @keyframes hg-spin {{ from {{ transform: perspective(120px) rotateY(0deg); }} to {{ transform: perspective(120px) rotateY(360deg); }} }}
    </style>""", unsafe_allow_html=True)

def main():
    st.set_page_config(page_title="Kabeltrommeln", page_icon="🔌", layout="wide")
    init_db()
    design_css()
    u = current_user()
    if not u: login_page(); return
    pages = {"Trommelausgang": page_ausgang, "Trommeleingang": page_eingang,
             "Offene Trommeln": page_offen, "Kundenansicht": page_kundenansicht, "Mahnliste": page_mahnliste,
             "Verrechnung": page_verrechnung, "Gutschrift erstellen": page_gutschrift, "Statistik": page_statistik,
             "Kunden": page_kunden, "CSV-Import": page_import, "Historie": page_historie}
    if u.rolle in PERM["korrektur"]: pages["Korrektur / Storno"] = page_korrektur
    if u.rolle in PERM["fehler_sehen"]: pages["Fehler Trommeln"] = page_fehler
    if u.rolle == "Wareneingang": pages = {"Trommeleingang": page_eingang, "Fehler Trommeln": page_fehler}
    if u.rolle in PERM["versandlog"]: pages["Versandprotokoll"] = page_versandlog
    if u.rolle == "Vertrieb":
        for x in ("Trommelausgang", "Trommeleingang", "CSV-Import"): pages.pop(x)
    if u.rolle == "Admin":
        pages["Änderungsprotokoll"] = page_protokoll; pages["Benutzerverwaltung"] = page_benutzer
        pages["Dokumenten-Management"] = page_dokumente
    if "Fehler Trommeln" in pages and "Gutschrift erstellen" in pages:  # Menüreihenfolge: direkt unter „Gutschrift erstellen“
        neu = {}
        for k_, v_ in pages.items():
            if k_ != "Fehler Trommeln": neu[k_] = v_
            if k_ == "Gutschrift erstellen": neu["Fehler Trommeln"] = pages["Fehler Trommeln"]
        pages = neu
    with st.sidebar:
        st.button("Start", key="logo_home", help="Zur Startseite",
                  on_click=lambda: st.session_state.update(nav=None))
        st.markdown(f"**Angemeldet:** {u.email}  \n**Rolle:** {u.rolle}"
                    + (f"  \n**Firmen:** {'Alle' if erlaubte_firmen(u) is None else (', '.join(erlaubte_firmen(u)) or 'keine')}"
                       if u.rolle == "Vertrieb" else ""))
        if st.button("Abmelden"): st.session_state.clear(); st.rerun()
        gcnt = nur_erlaubt(q("SELECT firma, COUNT(*) AS n FROM trommelbewegungen WHERE status='Gutschrift offen' GROUP BY firma"), u)
        nfe = int(q("SELECT COUNT(*) AS n FROM eingang_fehler WHERE status='Offen'").n.iloc[0]) if u.rolle in PERM["fehler_sehen"] else 0
        badge = {"Fehler Trommeln": nfe} if u.rolle == "Wareneingang" else \
                {"Verrechnung": len(zu_verrechnen(u)), "Gutschrift erstellen": int(gcnt.n.sum()), "Fehler Trommeln": nfe}
        st.divider()
        choice = st.radio("Bereich", list(pages), index=None, key="nav", format_func=lambda nm: f"{nm} ({badge[nm]})" if nm in badge else nm)
    if st.session_state.get("flash"): st.success(st.session_state.pop("flash"))
    try: (pages[choice] if choice in pages else (page_eingang if u.rolle == "Wareneingang" else page_start))(u)
    except Forbidden as e: st.error(str(e))

if __name__ == "__main__":  # beim Import (z. B. durch versand.py) nicht starten
    main()
