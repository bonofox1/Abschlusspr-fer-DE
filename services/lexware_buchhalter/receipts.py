"""Attach receipts (PDF, images) to existing Lexware bookings.

Lexware buchhaltung 2027 keeps attached receipts per company:
  * a copy of the file in ``<company>\\MemoStorage\\memostorage<uuid32>.<ext>``
  * a row in ``<company>\\MemoStorage.dbs`` table ``Files`` with
    ``Id = "BuchhalterStd.Booking.<year>.<lNr>.<0 = Stapel | 1 = Journal>"``.
This is exactly what "Beleg einfügen" in Lexware writes (verified on HPVR on
2026-12-03, receipts show up in Lexware, the booking stays unchanged).
Bookings are never touched. Original files are never changed.
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from common.errors import ServiceError, validation_error
from .safety import LockManager, Workspace, new_run_id, sha256_file

ALLOWED_SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".xml", ".doc", ".docx", ".xls", ".xlsx", ".odt", ".ods"}
MAX_BYTES = 2 * 1024 * 1024  # Lexware: höchstens 2 MB je Beleg
MAX_ITEMS = 2000
BOOKING_ID = re.compile(r"^BuchhalterStd\.Booking\.(\d{4})\.(\d+)\.([01])$")


def booking_id(year: int, number: int, source: str) -> str:
    return f"BuchhalterStd.Booking.{year}.{number}.{0 if source == 'stapel' else 1}"


def _memo_dir(company_dir: Path) -> Path:
    for entry in company_dir.iterdir():
        if entry.is_dir() and entry.name.lower() == "memostorage":
            return entry
    return company_dir / "MemoStorage"


@dataclass(slots=True)
class ReceiptStore:
    reader: object  # LexwareDesktopReader (kept untyped to avoid an import cycle)
    workspace: Workspace
    locks: LockManager
    allow_write: bool = True

    def _company(self, company_id: object) -> Path:
        return self.reader._company_dir(company_id)  # type: ignore[attr-defined]

    # --- read --------------------------------------------------------------
    def list(self, args: dict[str, object]) -> dict[str, object]:
        company = self._company(args.get("company_id"))
        db = company / "MemoStorage.dbs"
        if not db.is_file():
            return {"receipts": [], "count": 0}
        year, number, source = args.get("year"), args.get("booking_number"), args.get("source")
        rows = []
        with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            for key, ident, content, link, original, modified in conn.execute(
                    "SELECT Key, Id, Content, SourceLink, OriginalLink, modified FROM Files ORDER BY Key"):
                match = BOOKING_ID.match(ident or "")
                if not match:
                    continue
                y, n, s = int(match.group(1)), int(match.group(2)), "stapel" if match.group(3) == "0" else "journal"
                if (year is not None and y != year) or (number is not None and n != number) or (source and s != source):
                    continue
                rows.append({"key": key, "year": y, "booking_number": n, "source": s, "description": content,
                             "file_name": original, "stored_as": link, "added": modified})
        limit = int(args.get("limit") or 500)
        return {"receipts": rows[-limit:], "count": len(rows)}

    # --- attach ------------------------------------------------------------
    def _check(self, company: Path, items: object) -> tuple[list[dict[str, object]], list[str]]:
        if not isinstance(items, list) or not items:
            raise validation_error("items muss eine nicht leere Liste sein")
        if len(items) > MAX_ITEMS:
            raise validation_error(f"Höchstens {MAX_ITEMS} Belege je Aufruf")
        errors: list[str] = []
        ok: list[dict[str, object]] = []
        booked: dict[tuple[int, str], set[int]] = {}
        existing: set[tuple[str, str]] = set()
        db = company / "MemoStorage.dbs"
        if db.is_file():
            with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                existing = {(i, o) for i, o in conn.execute("SELECT Id, OriginalLink FROM Files")}
        seen: set[tuple[str, str]] = set()
        for n, item in enumerate(items, start=1):
            p = f"Beleg {n}: "
            if not isinstance(item, dict):
                errors.append(p + "muss ein Objekt sein")
                continue
            year, number, source = item.get("year"), item.get("booking_number"), item.get("source", "stapel")
            if not isinstance(year, int) or not isinstance(number, int) or number < 1 or source not in ("stapel", "journal"):
                errors.append(p + "year, booking_number (lNr) und source (stapel|journal) prüfen")
                continue
            try:
                path = self.workspace.allowed_file(item.get("file"))
            except ServiceError as exc:
                errors.append(p + exc.message)
                continue
            if path.suffix.lower() not in ALLOWED_SUFFIXES:
                errors.append(p + f"Dateityp {path.suffix} nicht erlaubt")
                continue
            if path.stat().st_size > MAX_BYTES:
                errors.append(p + "Datei größer als 2 MB (Lexware-Grenze)")
                continue
            key = (year, source)
            if key not in booked:
                try:
                    year_file = self.reader._file(int(company.name), year, "year")  # type: ignore[attr-defined]
                    rows, _ = self.reader._rows(year_file, "bh_stap4" if source == "stapel" else "bh_jour4", None, 10 ** 7, 0)  # type: ignore[attr-defined]
                    booked[key] = {int(r["lNr"]) for r in rows if isinstance(r.get("lNr"), int)}
                except ServiceError:
                    booked[key] = set()
            if number not in booked[key]:
                errors.append(p + f"Buchung {number} im {source} {year} nicht gefunden")
                continue
            ident = booking_id(year, number, source)
            if (ident, path.name) in existing:
                errors.append(p + "schon angehängt (gleicher Dateiname an derselben Buchung)")
                continue
            if (ident, path.name) in seen:
                errors.append(p + "doppelt in der Liste")
                continue
            seen.add((ident, path.name))
            description = str(item.get("description") or path.stem).strip()[:250]
            ok.append({"id": ident, "year": year, "booking_number": number, "source": source,
                       "file": path, "description": description})
        return ok, errors

    def attach(self, args: dict[str, object]) -> dict[str, object]:
        company = self._company(args.get("company_id"))
        ok, errors = self._check(company, args.get("items"))
        result: dict[str, object] = {
            "company_id": int(company.name), "attachable": len(ok), "errors": errors, "written": False,
            "preview": [{"year": x["year"], "source": x["source"], "booking_number": x["booking_number"],
                         "file": str(x["file"]), "description": x["description"]} for x in ok[:50]]}
        if args.get("confirm") is not True or not ok:
            result["note"] = "Trockenlauf: nichts geändert. Mit confirm=true und lock_token werden die gültigen Belege angehängt."
            return result
        if not self.allow_write:
            raise ServiceError("WRITE_DISABLED", "Belege anhängen ist in der Konfiguration abgeschaltet (LXBH_ALLOW_RECEIPTS).")
        holder = self.locks.check(args.get("lock_token"))
        self.workspace.require_closed()
        run_id = new_run_id("receipts")
        db = company / "MemoStorage.dbs"
        if not db.is_file():
            raise ServiceError("NOT_FOUND", "MemoStorage.dbs fehlt. Bitte in Lexware einmal einen Beleg per Hand anhängen.")
        backup = self.workspace.backup(run_id, [(db, company.name)])
        memo = _memo_dir(company)
        memo.mkdir(exist_ok=True)
        entries: list[dict[str, object]] = []
        copied: list[Path] = []
        conn = sqlite3.connect(db, timeout=15)
        try:
            conn.execute("BEGIN IMMEDIATE")
            for x in ok:
                source: Path = x["file"]  # type: ignore[assignment]
                link = f"memostorage{uuid.uuid4().hex}{source.suffix.lower()}"
                shutil.copy2(source, memo / link)
                copied.append(memo / link)
                cur = conn.execute("INSERT INTO Files(Id, Content, SourceLink, OriginalLink, IsMarked) VALUES (?, ?, ?, ?, 0)",
                                   (x["id"], x["description"], link, source.name))
                entries.append({"key": cur.lastrowid, "id": x["id"], "stored_as": link, "file_name": source.name,
                                "source_path": str(source), "sha256": sha256_file(source)})
            conn.commit()
        except Exception:
            conn.rollback()
            for path in copied:
                path.unlink(missing_ok=True)
            raise
        finally:
            conn.close()
        protocol = self.workspace.write_protocol(run_id, {"kind": "receipts", "company_id": int(company.name),
                                                          "by": holder, "backup": backup["folder"], "entries": entries})
        result.update({"written": True, "attached": len(entries), "run_id": run_id, "protocol": str(protocol),
                       "backup": backup["folder"],
                       "note": "In Lexware unter der Buchung über das Beleg-Symbol sichtbar. Rücknahme: lxbh_undo_receipts mit run_id."})
        return result

    def undo(self, args: dict[str, object]) -> dict[str, object]:
        protocol = self.workspace.read_protocol(args.get("run_id"), "receipts")
        company = self._company(protocol.get("company_id"))
        entries = protocol.get("entries") or []
        if args.get("confirm") is not True:
            return {"run_id": args.get("run_id"), "would_remove": len(entries), "written": False,
                    "note": "Trockenlauf. Mit confirm=true und lock_token werden diese Belege wieder entfernt."}
        self.locks.check(args.get("lock_token"))
        self.workspace.require_closed()
        run_id = new_run_id("undoreceipts")
        db = company / "MemoStorage.dbs"
        backup = self.workspace.backup(run_id, [(db, company.name)])
        memo = _memo_dir(company)
        removed = 0
        with closing(sqlite3.connect(db, timeout=15)) as conn, conn:
            for e in entries:
                cur = conn.execute("DELETE FROM Files WHERE Key = ? AND Id = ? AND SourceLink = ?",
                                   (e["key"], e["id"], e["stored_as"]))
                if cur.rowcount:
                    (memo / str(e["stored_as"])).unlink(missing_ok=True)
                    removed += 1
        return {"run_id": args.get("run_id"), "removed": removed, "of": len(entries), "written": True, "backup": backup["folder"]}
