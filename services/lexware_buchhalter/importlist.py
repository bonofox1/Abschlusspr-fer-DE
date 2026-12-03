"""Put bookings into Lexware's import list ("Ansicht > Import Buchungsdaten").

This replaces the clicks of the DATEV import wizard. Lexware itself still books:
the user (or a thread with screen access) reviews the list and chooses
"Bearbeiten > Import buchen (Stapel)". Lexware then computes taxes and balances
with its own logic. Nothing is written to the Stapel or Journal tables here.

The list lives in the fiscal-year file ``BHStdYear.dbs``, table
``bh_importdatev`` (plain columns, text as NUL-padded cp1252 of fixed width).
Rows are only appended; rows that are already there (for example a foreign
import that was not booked) are left alone. Every text starts with "VORL".

Known unknowns (verify with one test booking before real use):
  * lCheck: all observed rows have 0, also unbooked ones that were un-ticked.
  * BU keys: only "9" has a known Lexware tax key (401); other keys are refused.
  * the wizard option "Steuer bei Automatikkonten berechnen" is not visible in
    the table; Lexware applies its company setting when booking.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from common.errors import ServiceError, validation_error
from . import datev
from .provider import encode_date
from .safety import LockManager, Workspace, new_run_id

TABLE = "bh_importdatev"
NEW_TAX_KEY = {"9": 401}  # observed in WB 2020: lDatevSteuer 9 <-> lDatevNewTaxKey 401
WIDTH = {"szBelegNr": 12, "szText": 80, "szKst1": 8, "szKst2": 8, "szBelegNr21": 21, "szOSSLand": 16, "szGeneralumkehr": 2}


def _fixed(text: str, width: int) -> bytes:
    raw = text.encode("cp1252")[: width - 1]
    return raw + b"\x00" * (width - len(raw))


def _vorl(text: str) -> str:
    return text if text.upper().startswith("VORL") else f"VORL {text}"


@dataclass(slots=True)
class ImportList:
    reader: object  # LexwareDesktopReader
    workspace: Workspace
    locks: LockManager
    allow_write: bool = False

    def _year_file(self, company_id: int, year: int):
        return self.reader._file(company_id, year, "year")  # type: ignore[attr-defined]

    def show(self, args: dict[str, object]) -> dict[str, object]:
        company = self.reader._company_dir(args.get("company_id"))  # type: ignore[attr-defined]
        path = self._year_file(int(company.name), args.get("year"))  # type: ignore[arg-type]
        try:
            rows, total = self.reader._rows(path, TABLE, None, 1000, 0)  # type: ignore[attr-defined]
        except ServiceError as exc:
            if exc.error_code == "NOT_FOUND":
                return {"rows": [], "count": 0, "note": "Dieses Jahr hat noch keine Importliste."}
            raise
        return {"rows": rows, "count": total}

    def stage(self, args: dict[str, object]) -> dict[str, object]:
        company = self.reader._company_dir(args.get("company_id"))  # type: ignore[attr-defined]
        company_id = int(company.name)
        year = args.get("year")
        if not isinstance(year, int) or not 1990 <= year <= 2100:
            raise validation_error("year must be a four-digit year")
        path = self._year_file(company_id, year)
        start = date(year, 1, 1)
        end = date(year, 12, 31)
        rows, _ = self.reader._rows(self.reader._file(company_id, None, "accounts"), "bh_konto", None, 10 ** 6, 0)  # type: ignore[attr-defined]
        accounts = {int(r["lNr"]): datev.Account(int(r["lNr"]), r.get("szName"), bool(r.get("bGesperrt")),
                                                 bool(r.get("fDatevAutomatik")), r.get("lNr_Datev"))
                    for r in rows if isinstance(r.get("lNr"), int)}
        try:
            personal, _ = self.reader._rows(path, "bh_soll4", None, 10 ** 6, 0)  # type: ignore[attr-defined]
        except ServiceError:
            personal = []
        known = frozenset(int(r["lNr"]) for r in personal if isinstance(r.get("lNr"), int))
        bookings, errors, warnings = datev.parse_bookings(args.get("bookings"), year, accounts, start, end, known)
        for n, b in enumerate(bookings, start=1):
            if b.bu_key and b.bu_key not in NEW_TAX_KEY:
                errors.append(f"Buchung {n}: BU-Schlüssel {b.bu_key} ist für die Importliste noch nicht erprobt; "
                              "bitte über lxbh_create_datev_import und den DATEV-Import gehen")
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
                errors.append("Dieses Jahr hat noch keine Importliste (bh_importdatev). Einmal einen DATEV-Import in Lexware ausführen.")
                existing = 0
            else:
                existing = conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        total = sum((b.amount for b in bookings), Decimal("0"))
        result: dict[str, object] = {
            "company_id": company_id, "year": year, "valid": not errors, "errors": errors, "warnings": warnings,
            "already_in_list": existing, "count": len(bookings), "total_amount": f"{total:.2f}", "written": False,
            "preview": [{"date": b.booking_date.isoformat(), "amount": f"{b.amount:.2f}", "debit_account": b.debit,
                         "credit_account": b.credit, "text": _vorl(b.text)[:80], "document_number": b.document_number,
                         "bu_key": b.bu_key or None} for b in bookings[:50]]}
        if existing:
            warnings.append(f"In der Importliste stehen schon {existing} ungebuchte Zeilen. Die neuen werden angehängt. "
                            "Achtung: ein DATEV-Import über die Lexware-Oberfläche überschreibt die ganze Liste.")
        if errors or args.get("confirm") is not True:
            result["note"] = "Trockenlauf: nichts geändert."
            return result
        if not self.allow_write:
            raise ServiceError("WRITE_DISABLED", "Import in Lexware ist derzeit gesperrt (Buchungen zurückgestellt). "
                                                 "Freigabe über LXBH_ALLOW_IMPORT=1 auf HPVR.")
        holder = self.locks.check(args.get("lock_token"))
        self.workspace.require_closed()
        run_id = new_run_id("import")
        backup = self.workspace.backup(run_id, [(path, f"{company_id:08d}_{year}")])
        written = []
        conn = sqlite3.connect(path, timeout=15)
        try:
            conn.execute("BEGIN IMMEDIATE")
            number = (conn.execute(f"SELECT MAX(lNr) FROM {TABLE}").fetchone()[0] or 0) + 1
            for b in bookings:
                text = _vorl(b.text)
                conn.execute(
                    f"INSERT INTO {TABLE} (lNr, lCheck, datBeleg, szBelegNr, szText, dftBetrag, lDatevSteuer, lSoll, lHaben, "
                    "lErrorCode, lZusatzangaben, szKst1, szKst2, lDatevNewTaxKey, szBelegNr21, szOSSLand, dftOSSSteuerProzent, "
                    "szGeneralumkehr) VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, 0.0, ?)",
                    (number, encode_date(b.booking_date.isoformat()), _fixed("", WIDTH["szBelegNr"]), _fixed(text, WIDTH["szText"]),
                     float(b.amount), int(b.bu_key) if b.bu_key else 0, b.debit, b.credit,
                     _fixed(b.cost_centre_1, WIDTH["szKst1"]), _fixed(b.cost_centre_2, WIDTH["szKst2"]),
                     NEW_TAX_KEY.get(b.bu_key, 0), _fixed(b.document_number, WIDTH["szBelegNr21"]),
                     _fixed("", WIDTH["szOSSLand"]), _fixed("", WIDTH["szGeneralumkehr"])))
                written.append({"lNr": number, "date": b.booking_date.isoformat(), "amount": f"{b.amount:.2f}",
                                "debit": b.debit, "credit": b.credit, "text": text[:80]})
                number += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        protocol = self.workspace.write_protocol(run_id, {"kind": "import", "company_id": company_id, "year": year,
                                                          "by": holder, "backup": backup["folder"], "rows": written})
        result.update({"written": True, "run_id": run_id, "protocol": str(protocol), "backup": backup["folder"],
                       "next_steps": "In Lexware: Firma und Jahr öffnen, Ansicht > Import Buchungsdaten, prüfen, "
                                     "Bearbeiten > Import buchen (Stapel). 'Ende' fragt nach dem Journal: immer Nein."})
        return result

    def undo(self, args: dict[str, object]) -> dict[str, object]:
        protocol = self.workspace.read_protocol(args.get("run_id"), "import")
        company_id, year = int(protocol["company_id"]), int(protocol["year"])
        rows = protocol.get("rows") or []
        if args.get("confirm") is not True:
            return {"run_id": args.get("run_id"), "would_remove": len(rows), "written": False,
                    "note": "Trockenlauf. Entfernt nur Zeilen, die noch ungebucht in der Importliste stehen."}
        self.locks.check(args.get("lock_token"))
        self.workspace.require_closed()
        path = self._year_file(company_id, year)
        run_id = new_run_id("undoimport")
        backup = self.workspace.backup(run_id, [(path, f"{company_id:08d}_{year}")])
        removed = 0
        with closing(sqlite3.connect(path, timeout=15)) as conn, conn:
            for r in rows:
                removed += conn.execute(f"DELETE FROM {TABLE} WHERE lNr = ? AND lSoll = ? AND lHaben = ? AND abs(dftBetrag - ?) < 0.005",
                                        (r["lNr"], r["debit"], r["credit"], float(r["amount"]))).rowcount
        return {"run_id": args.get("run_id"), "removed": removed, "of": len(rows), "written": True, "backup": backup["folder"],
                "note": "Bereits in den Stapel gebuchte Zeilen bleiben unberührt."}
