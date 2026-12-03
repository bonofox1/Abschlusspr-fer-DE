"""Search the GetMyInvoices backup on lenovosrv and copy single receipts out.

The backup (read only) has one JSON line per receipt in
``Belegindex-Metadaten-Vorlaeufig.jsonl``: supplier, number, date, gross
amount and where the file sits (``source_package`` = ZIP below the backup
root, ``source_archive_entry`` = name inside the ZIP). A found receipt can be
copied to a local folder and then attached with ``lxbh_attach_receipts``.
"""
from __future__ import annotations

import json
import os
import re
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from common.errors import ServiceError, validation_error

INDEX_NAME = "Belegindex-Metadaten-Vorlaeufig.jsonl"
DEFAULT_ROOT = r"\\lenovosrv\I$\GetMyInvoices-Sicherung-2026-11-24"
MAX_RESULTS = 200


def _amount(text: object) -> Decimal | None:
    if text is None or text == "":
        return None
    raw = str(text).strip().replace("€", "").replace(" ", "")
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        return Decimal(raw).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _day(text: object) -> date | None:
    raw = str(text or "").strip()[:10]
    for pattern, order in ((r"^(\d{4})-(\d{2})-(\d{2})$", (1, 2, 3)), (r"^(\d{2})\.(\d{2})\.(\d{4})$", (3, 2, 1))):
        m = re.match(pattern, raw)
        if m:
            try:
                return date(int(m.group(order[0])), int(m.group(order[1])), int(m.group(order[2])))
            except ValueError:
                return None
    return None


def compact(record: dict[str, object]) -> dict[str, object] | None:
    """Keeps only what search needs from one index line."""
    fields = record.get("fields") if isinstance(record.get("fields"), dict) else {}
    csv = record.get("csv_fields") if isinstance(record.get("csv_fields"), dict) else {}
    uid = str(record.get("document_uid") or "").strip()
    if not uid:
        return None
    supplier = fields.get("company_name") or csv.get("Firma/Portal") or ""
    number = fields.get("document_number") or csv.get("Dokumentennummer") or ""
    day = _day(fields.get("document_date") or csv.get("Dokumentendatum"))
    gross = _amount(fields.get("gross_amount") or csv.get("Bruttobetrag"))
    doc_type = csv.get("Dokumententyp") or fields.get("document_type") or ""
    note = " ".join(str(csv.get(k) or "") for k in ("Notiz", "Tags", "Bestellnummer", "Kreditornummer")).strip()
    flags = record.get("review_flags")
    flags = "; ".join(str(f) for f in flags) if isinstance(flags, list) else str(flags or "")
    return {"uid": uid, "supplier": str(supplier), "number": str(number), "date": day, "gross": gross,
            "currency": str(fields.get("currency") or "EUR"), "type": str(doc_type),
            "package": str(record.get("source_package") or ""), "entry": str(record.get("source_archive_entry") or ""),
            "bytes": record.get("source_entry_bytes"), "note": note, "flags": flags,
            "_text": " ".join([str(supplier), str(number), str(record.get("source_archive_entry") or ""), note]).lower()}


def public(item: dict[str, object]) -> dict[str, object]:
    out = {k: v for k, v in item.items() if not k.startswith("_")}
    out["date"] = item["date"].isoformat() if item.get("date") else None  # type: ignore[union-attr]
    out["gross"] = f"{item['gross']:.2f}" if item.get("gross") is not None else None
    return out


@dataclass(slots=True)
class GmiArchive:
    root: Path
    output_dir: Path
    _cache: tuple[float, list[dict[str, object]]] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def from_env(cls) -> "GmiArchive":
        home = Path.home()
        return cls(Path(os.getenv("GMI_BACKUP_DIR", DEFAULT_ROOT)),
                   Path(os.getenv("GMI_OUTPUT_DIR", str(home / "Documents" / "Claude-Belege" / "gmi"))))

    def _index(self) -> list[dict[str, object]]:
        path = self.root / INDEX_NAME
        try:
            stamp = path.stat().st_mtime
        except OSError as exc:
            raise ServiceError("NOT_AVAILABLE", f"GMI-Sicherung nicht erreichbar: {path}", retryable=True) from exc
        with self._lock:
            if self._cache and self._cache[0] == stamp:
                return self._cache[1]
            items: list[dict[str, object]] = []
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = compact(json.loads(line))
                    except ValueError:
                        continue
                    if item:
                        items.append(item)
            self._cache = (stamp, items)
            return items

    def search(self, args: dict[str, object]) -> dict[str, object]:
        query = str(args.get("query") or "").strip().lower()
        amount = _amount(args.get("amount")) if args.get("amount") is not None else None
        tolerance = _amount(args.get("amount_tolerance")) or Decimal("0.00")
        lo = _day(args.get("date_from")) if args.get("date_from") else None
        hi = _day(args.get("date_to")) if args.get("date_to") else None
        if not query and amount is None and not lo and not hi:
            raise validation_error("Mindestens query, amount oder Datum angeben")
        words = [w for w in re.split(r"\s+", query) if w]
        limit = min(int(args.get("limit") or 50), MAX_RESULTS)
        hits = []
        for item in self._index():
            if words and not all(w in item["_text"] for w in words):  # type: ignore[operator]
                continue
            if amount is not None and (item["gross"] is None or abs(abs(item["gross"]) - abs(amount)) > tolerance):  # type: ignore[operator, arg-type]
                continue
            if lo and (not item["date"] or item["date"] < lo):  # type: ignore[operator]
                continue
            if hi and (not item["date"] or item["date"] > hi):  # type: ignore[operator]
                continue
            hits.append(item)
        hits.sort(key=lambda x: (x["date"] or date.min), reverse=True)  # type: ignore[return-value]
        return {"count": len(hits), "results": [public(h) for h in hits[:limit]],
                "note": "Lieferant laut GMI; die empfangende Firma steht nur im Beleg selbst. Kopieren mit gmi_copy_receipt."}

    def copy(self, args: dict[str, object]) -> dict[str, object]:
        uid = str(args.get("uid") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", uid):
            raise validation_error("uid fehlt oder ist ungültig")
        item = next((i for i in self._index() if i["uid"] == uid), None)
        if item is None:
            raise ServiceError("NOT_FOUND", f"Beleg {uid} nicht im GMI-Index")
        package = str(item["package"]).replace("\\", "/")
        if not package or ".." in package.split("/"):
            raise ServiceError("NOT_FOUND", "Beleg hat keinen Ablageort")
        source = self.root.joinpath(*package.split("/"))
        entry = str(item["entry"])
        safe = re.sub(r"[^\w.\- ]", "_", Path(entry.replace("\\", "/")).name)[-120:] or "beleg"
        target = self.output_dir / f"{uid}_{safe}"
        if target.is_file():
            return {"file": str(target), "copied": False, "receipt": public(item), "note": "Schon vorhanden."}
        self.output_dir.mkdir(parents=True, exist_ok=True)
        try:
            if source.suffix.lower() == ".zip":
                with zipfile.ZipFile(source) as archive:
                    names = {n.replace("\\", "/"): n for n in archive.namelist()}
                    name = names.get(entry.replace("\\", "/")) or next(
                        (n for k, n in names.items() if k.rsplit("/", 1)[-1] == entry.rsplit("/", 1)[-1]), None)
                    if name is None:
                        raise ServiceError("NOT_FOUND", f"{entry} fehlt in {package} (bekannte Lücke: ZIP nur mit invoices.xml)")
                    with archive.open(name) as src, open(target, "wb") as dst:
                        dst.write(src.read())
            else:
                target.write_bytes(source.read_bytes())
        except OSError as exc:
            target.unlink(missing_ok=True)
            raise ServiceError("NOT_AVAILABLE", f"GMI-Sicherung nicht lesbar: {exc}", retryable=True) from exc
        return {"file": str(target), "copied": True, "bytes": target.stat().st_size, "receipt": public(item),
                "note": "Kopie zum Anhängen (lxbh_attach_receipts). Das Original in der Sicherung bleibt unverändert."}
