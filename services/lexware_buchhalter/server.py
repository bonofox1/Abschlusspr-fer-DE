from __future__ import annotations

import logging
import os
from pathlib import Path

from common.config import RuntimeConfig
from common.mcp_server import McpApplication, Tool, serve
from .bank import Bank
from .display import DisplayControl
from .fulltext import FulltextIndex
from .gmi import GmiArchive
from .importlist import ImportList
from .provider import LexwareDesktopReader
from .receipts import ReceiptStore
from .safety import LockManager, Workspace


BASE = {"type": "object", "additionalProperties": False}
COMPANY = {"company_id": {"type": "integer", "minimum": 0, "description": "Firmennummer aus lxbh_list_companies"}}
YEAR = {"year": {"type": "integer", "minimum": 1990, "maximum": 2100, "description": "Wirtschaftsjahr"}}
PAGING = {"limit": {"type": "integer", "minimum": 1, "maximum": 1000}, "offset": {"type": "integer", "minimum": 0}}
DATES = {"date_from": {"type": "string", "format": "date"}, "date_to": {"type": "string", "format": "date"}}


def schema(properties: dict[str, object], required: list[str] | None = None) -> dict[str, object]:
    result = BASE | {"properties": properties}
    if required:
        result["required"] = required
    return result


CONFIRM = {"confirm": {"type": "boolean", "description": "true fuehrt aus, sonst nur Trockenlauf"},
           "lock_token": {"type": "string", "description": "Token aus lxbh_lock_acquire (Pflicht beim Ausfuehren)"}}
FILES = {"files": {"type": "array", "minItems": 1, "maxItems": 50, "items": {"type": "string"},
                   "description": "Absolute Pfade auf dem Lexware-PC (MT940 .sta, camt .xml oder Bank-CSV)"}}
RUN = {"run_id": {"type": "string", "description": "run_id aus dem Protokoll des Laufs"}}


def _flag(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "ja")


def _state_dir() -> Path:
    base = os.getenv("LXBH_STATE_DIR") or os.path.join(os.getenv("LOCALAPPDATA") or str(Path.home()), "claude-lexware")
    return Path(base)


def build_application() -> McpApplication:
    runtime = RuntimeConfig.from_env()
    reader = LexwareDesktopReader.from_env()
    tools = [
        Tool("lxbh_list_companies", "Listet die Firmen in Lexware buchhaltung mit Nummer, Name und vorhandenen Wirtschaftsjahren.", schema({}), reader.list_companies),
        Tool("lxbh_list_accounts", "Kontenplan einer Firma (Kontonummer, Bezeichnung, bebucht, gesperrt).",
             schema(COMPANY | {"only_booked": {"type": "boolean"}}, ["company_id"]), reader.accounts),
        Tool("lxbh_list_bookings", "Buchungen eines Wirtschaftsjahres aus Journal (festgeschrieben) und/oder Buchungsstapel, optional nach Belegdatum und Konto gefiltert.",
             schema(COMPANY | YEAR | DATES | PAGING | {"source": {"type": "string", "enum": ["journal", "stapel", "both"]}, "account": {"type": "integer"}}, ["company_id", "year"]),
             reader.journal),
        Tool("lxbh_account_balances", "Kontensalden eines Wirtschaftsjahres: Vortrag, aktueller Stand, Stapelanteil und Monatswerte je Konto.",
             schema(COMPANY | YEAR, ["company_id", "year"]), reader.balances),
        Tool("lxbh_list_tables", "Technische Liste aller lesbaren Lexware-Tabellen einer Firma (und optional eines Jahres) mit Feldnamen und Zeilenzahl.",
             schema(COMPANY | YEAR, ["company_id"]), reader.list_tables),
        Tool("lxbh_read_table", "Liest eine beliebige Lexware-Tabelle aus lxbh_list_tables dekodiert. Ohne year: Kontenplan-Datei, mit year: Jahresdatei. where filtert exakt bzw. bei Text per Teilstring.",
             schema(COMPANY | YEAR | PAGING | {"table": {"type": "string"}, "where": {"type": "object"}}, ["company_id", "table"]),
             reader.read_table),
        Tool("lxbh_create_datev_import",
             "Erzeugt eine DATEV-Importdatei (Buchungsstapel, EXTF) fuer Lexware. Schreibt NIE in die Lexware-Datenbank. "
             "Ohne confirm=true wird nur geprueft und eine Vorschau geliefert. Betraege sind Bruttobetraege; auf Automatikkonten "
             "rechnet Lexware die Steuer selbst, dann keinen bu_key angeben. Die Datei importiert der Nutzer in Lexware "
             "(Datei > Import > DATEV-Import) und bucht sie dort nach Pruefung in den Stapel.",
             schema(COMPANY | YEAR | {
                 "bookings": {"type": "array", "minItems": 1, "maxItems": 1000, "items": {
                     "type": "object", "additionalProperties": False,
                     "required": ["date", "amount", "debit_account", "credit_account", "text"],
                     "properties": {
                         "date": {"type": "string", "format": "date", "description": "Belegdatum"},
                         "amount": {"type": "number", "exclusiveMinimum": 0, "description": "Bruttobetrag in EUR"},
                         "debit_account": {"type": "integer", "description": "Sollkonto"},
                         "credit_account": {"type": "integer", "description": "Habenkonto"},
                         "text": {"type": "string", "maxLength": 60},
                         "document_number": {"type": "string", "maxLength": 20, "description": "Belegnummer (A-Z, 0-9, $&%*+-/)"},
                         "bu_key": {"type": "string", "description": "DATEV-BU-Schluessel, nur fuer Konten ohne Automatik"},
                         "cost_centre_1": {"type": "string"}, "cost_centre_2": {"type": "string"},
                         "service_date": {"type": "string", "format": "date", "description": "Leistungsdatum"}}}},
                 "label": {"type": "string", "maxLength": 30, "description": "Bezeichnung des Stapels"},
                 "advisor_number": {"type": "integer", "minimum": 1001, "maximum": 9999999, "description": "DATEV-Beraternummer der Firma in Lexware"},
                 "client_number": {"type": "integer", "minimum": 1, "maximum": 99999, "description": "DATEV-Mandantennummer der Firma in Lexware"},
                 "fiscal_year_start": {"type": "string", "format": "date"},
                 "confirm": {"type": "boolean", "description": "true schreibt die Datei, sonst nur Pruefung"}},
                 ["company_id", "year", "bookings"]),
             reader.create_datev_import),
    ]
    tools += write_tools(reader)
    app = McpApplication("lexware-buchhaltung", "0.3.0", runtime, tools)
    return app


def write_tools(reader: LexwareDesktopReader) -> list[Tool]:
    state = _state_dir()
    locks = LockManager(state / "lexware_lock.json")
    workspace = Workspace.from_env()
    receipts = ReceiptStore(reader, workspace, locks, allow_write=_flag("LXBH_ALLOW_RECEIPTS", "1"))
    imports = ImportList(reader, workspace, locks, allow_write=_flag("LXBH_ALLOW_IMPORT", "0"))
    bank = Bank.from_env(reader, workspace)
    gmi = GmiArchive.from_env()
    fulltext = FulltextIndex.from_env()
    display = DisplayControl(state / "display_original.json")
    receipt_item = {"type": "object", "additionalProperties": False, "required": ["year", "booking_number", "file"], "properties": {
        "year": {"type": "integer"}, "booking_number": {"type": "integer", "minimum": 1, "description": "lNr der Buchung"},
        "source": {"type": "string", "enum": ["stapel", "journal"]},
        "file": {"type": "string", "description": "Absoluter Pfad der Belegdatei auf dem Lexware-PC"},
        "description": {"type": "string", "maxLength": 250}}}
    import_booking = {"type": "object", "additionalProperties": False,
                      "required": ["date", "amount", "debit_account", "credit_account", "text"], "properties": {
                          "date": {"type": "string", "format": "date"}, "amount": {"type": "number", "exclusiveMinimum": 0},
                          "debit_account": {"type": "integer"}, "credit_account": {"type": "integer"},
                          "text": {"type": "string", "maxLength": 75, "description": "\"VORL \" wird vorangestellt"},
                          "document_number": {"type": "string", "maxLength": 20}, "bu_key": {"type": "string"},
                          "cost_centre_1": {"type": "string"}, "cost_centre_2": {"type": "string"}}}
    return [
        # --- access queue -------------------------------------------------
        Tool("lxbh_lock_acquire",
             "Reserviert Lexware fuer schreibende Arbeit (Belege anhaengen, Import, Klicken). Ist Lexware belegt, kommt man in die "
             "Warteschlange und fragt nach 1-2 Minuten erneut. Gleicher name verlaengert die eigene Reservierung.",
             schema({"name": {"type": "string", "description": "Wer reserviert (z. B. Thread-Titel)"},
                     "purpose": {"type": "string", "maxLength": 200}, "minutes": {"type": "integer", "minimum": 1, "maximum": 120}}, ["name"]),
             locks.acquire),
        Tool("lxbh_lock_release", "Gibt die eigene Lexware-Reservierung frei.", schema({"token": {"type": "string"}}, ["token"]), locks.release),
        Tool("lxbh_lock_status", "Zeigt, wer Lexware reserviert hat, die Warteschlange und ob Lexware gerade laeuft.", schema({}), locks.status),
        # --- receipts -----------------------------------------------------
        Tool("lxbh_list_receipts", "Listet an Buchungen angehaengte Belege (MemoStorage) einer Firma.",
             schema(COMPANY | YEAR | {"booking_number": {"type": "integer"}, "source": {"type": "string", "enum": ["stapel", "journal"]},
                                      "limit": {"type": "integer", "minimum": 1, "maximum": 2000}}, ["company_id"]), receipts.list),
        Tool("lxbh_attach_receipts",
             "Haengt Belegdateien (PDF/Bild, hoechstens 2 MB) an bestehende Buchungen, wie 'Beleg einfuegen' in Lexware. Aendert keine Buchung. "
             "Ohne confirm nur Pruefung. Ausfuehren: Lexware geschlossen, lock_token, vorher automatische Sicherung, Protokoll fuer Ruecknahme.",
             schema(COMPANY | CONFIRM | {"items": {"type": "array", "minItems": 1, "maxItems": 2000, "items": receipt_item}},
                    ["company_id", "items"]), receipts.attach),
        Tool("lxbh_undo_receipts", "Nimmt einen Beleg-Lauf zurueck (nur die Eintraege und Kopien dieses Laufs).",
             schema(RUN | CONFIRM, ["run_id"]), receipts.undo),
        # --- import list (VORL) ---------------------------------------------
        Tool("lxbh_show_import_list", "Zeigt die Lexware-Importliste (Ansicht > Import Buchungsdaten) eines Jahres.",
             schema(COMPANY | YEAR, ["company_id", "year"]), imports.show),
        Tool("lxbh_stage_import",
             "Stellt Buchungen (Text immer mit VORL) in die Lexware-Importliste; gebucht wird erst in Lexware mit 'Import buchen (Stapel)'. "
             "Ohne confirm nur Pruefung. Ausfuehren ist gesperrt, solange LXBH_ALLOW_IMPORT nicht 1 ist.",
             schema(COMPANY | YEAR | CONFIRM | {"bookings": {"type": "array", "minItems": 1, "maxItems": 1000, "items": import_booking}},
                    ["company_id", "year", "bookings"]), imports.stage),
        Tool("lxbh_undo_import", "Entfernt die noch ungebuchten Zeilen eines Import-Laufs aus der Importliste.",
             schema(RUN | CONFIRM, ["run_id"]), imports.undo),
        # --- bank -------------------------------------------------------------
        Tool("bank_sources", "Welche Bankkonten wie abrufbar sind (automatisch oder per Export) und welche Ordner erlaubt sind.",
             schema({}), bank.sources),
        Tool("bank_fetch_vivid", "Ruft die Vivid-Umsaetze der RRF UG ueber die Vivid-API ab (letzte 90 Tage) und legt CSV und MT940 ab.",
             schema({}), bank.fetch_vivid),
        Tool("bank_read_statement", "Liest Kontoauszugsdateien (MT940, camt.053/052, Bank-CSV) und zeigt Konto, Zeitraum, Summen und Umsaetze.",
             schema(FILES | {"limit": {"type": "integer", "minimum": 1, "maximum": 1000}}, ["files"]), bank.read),
        Tool("bank_convert", "Wandelt Kontoauszuege je Konto in MT940 (.sta) und CSV um, die Lexware direkt einlesen kann.",
             schema(FILES | DATES, ["files"]), bank.convert),
        Tool("bank_reconcile",
             "Gleicht Bankumsaetze mit den Lexware-Buchungen eines Bankkontos ab (Betrag und Datum). Optional DATEV-Datei fuer fehlende "
             "Umsaetze (Texte mit VORL, Gegenkonto standardmaessig 1590), die nur geschrieben, nicht gebucht wird.",
             schema(COMPANY | YEAR | FILES | DATES | {
                 "account": {"type": "integer", "description": "Lexware-Bankkonto, z. B. 1200"}, "iban": {"type": "string"},
                 "tolerance_days": {"type": "integer", "minimum": 0, "maximum": 30}, "auto_range": {"type": "boolean"},
                 "create_datev": {"type": "boolean"}, "counter_account": {"type": "integer"}},
                 ["company_id", "year", "account", "files"]), bank.reconcile),
        # --- receipts search ----------------------------------------------------
        Tool("gmi_search", "Sucht Belege in der GetMyInvoices-Sicherung (Lieferant, Nummer, Betrag, Datum).",
             schema(DATES | {"query": {"type": "string"}, "amount": {"type": "number"}, "amount_tolerance": {"type": "number"},
                             "limit": {"type": "integer", "minimum": 1, "maximum": 200}}), gmi.search),
        Tool("gmi_copy_receipt", "Kopiert einen GMI-Beleg (uid aus gmi_search) in einen lokalen Ordner zum Anhaengen.",
             schema({"uid": {"type": "string"}}, ["uid"]), gmi.copy),
        Tool("fulltext_search", "Volltextsuche (inkl. OCR) ueber die Laufwerke D, I und G von lenovosrv.",
             schema({"query": {"type": "string"}, "mode": {"type": "string", "enum": ["all", "any", "phrase"]},
                     "path_contains": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, ["query"]),
             fulltext.search),
        Tool("fulltext_get_text", "Gibt den erkannten Text einer Datei aus der Volltextsuche zurueck.",
             schema({"cid": {"type": "integer"}}, ["cid"]), fulltext.text),
        Tool("fulltext_copy_file", "Kopiert eine Datei aus der Volltextsuche (auch aus ZIPs) in einen lokalen Ordner zum Anhaengen.",
             schema({"cid": {"type": "integer"}}, ["cid"]), fulltext.copy),
        # --- screen -------------------------------------------------------------
        Tool("display_status", "Aktuelle Bildschirmaufloesung des Lexware-PCs und ob Full HD moeglich ist.", schema({}), display.status),
        Tool("display_set_full_hd", "Stellt den Bildschirm voruebergehend auf 1920x1080 (vorher Dirk Bescheid geben). Ohne confirm nur Test.",
             schema({"confirm": {"type": "boolean"}}), display.set_full_hd),
        Tool("display_restore", "Stellt die vorherige Bildschirmaufloesung wieder her.", schema({"confirm": {"type": "boolean"}}), display.restore),
    ]


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    serve(build_application())


if __name__ == "__main__":
    main()
