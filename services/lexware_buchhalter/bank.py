"""Bank transactions: fetch (Vivid API), read statement files, write MT940/CSV,
reconcile against a Lexware bank account and prepare missing bookings.

Supported inputs: MT940 (.sta/.mt940/.txt), camt.052/053 (.xml) and CSV exports
from Vivid (our script), StarMoney, GetMyInvoices and most bank portals
(semicolon CSV with a date, an amount and a text column).
Nothing here talks to Lexware's bank module or creates FinTS/HBCI contacts.
"""
from __future__ import annotations

import csv
import io
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from common.errors import ServiceError, validation_error
from .safety import Workspace, new_run_id

MAX_TX = 20000


@dataclass(frozen=True, slots=True)
class Txn:
    day: date
    amount: Decimal  # + = Eingang, - = Ausgang
    currency: str = "EUR"
    name: str = ""
    purpose: str = ""
    iban: str = ""
    ref: str = ""

    def public(self) -> dict[str, object]:
        return {"date": self.day.isoformat(), "amount": f"{self.amount:.2f}", "currency": self.currency,
                "name": self.name, "purpose": self.purpose, "iban": self.iban, "ref": self.ref}


@dataclass(slots=True)
class Statement:
    account: str
    transactions: list[Txn]
    opening: Decimal | None = None
    closing: Decimal | None = None
    source: str = ""

    def summary(self) -> dict[str, object]:
        tx = self.transactions
        return {"account": self.account, "source": self.source, "count": len(tx),
                "first_date": min(t.day for t in tx).isoformat() if tx else None,
                "last_date": max(t.day for t in tx).isoformat() if tx else None,
                "sum_in": f"{sum((t.amount for t in tx if t.amount > 0), Decimal(0)):.2f}",
                "sum_out": f"{sum((t.amount for t in tx if t.amount < 0), Decimal(0)):.2f}",
                "opening": f"{self.opening:.2f}" if self.opening is not None else None,
                "closing": f"{self.closing:.2f}" if self.closing is not None else None}


# --- parsing -----------------------------------------------------------------
def _num(text: str) -> Decimal:
    t = text.strip().replace(" ", "").replace(" ", "").replace("EUR", "")
    if re.match(r"^[+-]?\d{1,3}(\.\d{3})*(,\d+)?$", t) or ("," in t and "." not in t):
        t = t.replace(".", "").replace(",", ".")
    elif re.match(r"^[+-]?\d{1,3}(,\d{3})*(\.\d+)?$", t):
        t = t.replace(",", "")
    try:
        return Decimal(t)
    except InvalidOperation as exc:
        raise ValueError(f"Betrag nicht lesbar: {text!r}") from exc


def _day(text: str) -> date:
    t = text.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y", "%d/%m/%Y", "%Y%m%d"):
        try:
            return datetime.strptime(t[:10] if fmt == "%Y-%m-%d" else t, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Datum nicht lesbar: {text!r}")


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def parse_mt940(text: str) -> list[Statement]:
    statements: list[Statement] = []
    current: Statement | None = None
    tags: list[tuple[str, str]] = []
    for line in text.replace("\r", "").split("\n"):
        m = re.match(r"^:(\d{2}[A-Z]?):(.*)$", line)
        if m:
            tags.append((m.group(1), m.group(2)))
        elif tags and line.strip() and line.strip() != "-":
            tag, value = tags[-1]
            tags[-1] = (tag, value + ("\n" if tag != "86" else "") + line)
    pending: dict[str, object] | None = None

    def flush() -> None:
        nonlocal pending
        if pending is not None and current is not None:
            current.transactions.append(Txn(**pending))  # type: ignore[arg-type]
        pending = None

    for tag, value in tags:
        if tag == "25":
            flush()
            current = Statement(account=value.strip(), transactions=[], source="MT940")
            statements.append(current)
        elif tag in ("60F", "60M") and current is not None and current.opening is None:
            m = re.match(r"^([CD])(\d{6})([A-Z]{3})([\d,]+)", value)
            if m:
                current.opening = _num(m.group(4)) * (-1 if m.group(1) == "D" else 1)
        elif tag in ("62F", "62M") and current is not None:
            m = re.match(r"^([CD])(\d{6})([A-Z]{3})([\d,]+)", value)
            if m:
                current.closing = _num(m.group(4)) * (-1 if m.group(1) == "D" else 1)
        elif tag == "61" and current is not None:
            flush()
            m = re.match(r"^(\d{6})(\d{4})?(R?[CD])([A-Z])?([\d,]+)", value)
            if not m:
                continue
            day = datetime.strptime(m.group(1), "%y%m%d").date()
            amount = _num(m.group(5))
            sign = -1 if m.group(3) in ("D", "RC") else 1
            pending = {"day": day, "amount": amount * sign, "currency": "EUR"}
        elif tag == "86" and pending is not None:
            fields = dict(re.findall(r"\?(\d{2})([^?]*)", value))
            if fields:
                purpose = "".join(fields.get(f"{i}", "") for i in range(20, 30)) + "".join(fields.get(f"{i}", "") for i in range(60, 64))
                pending["purpose"] = purpose.strip()
                pending["name"] = (fields.get("32", "") + fields.get("33", "")).strip()
                pending["iban"] = fields.get("31", "").strip()
            else:
                pending["purpose"] = value.strip()
    flush()
    return statements


def parse_camt(text: str) -> list[Statement]:
    root = ET.fromstring(text)
    statements = []
    for stmt in root.iter():
        if not stmt.tag.endswith("}Stmt") and not stmt.tag.endswith("}Rpt") and stmt.tag not in ("Stmt", "Rpt"):
            continue
        iban = stmt.findtext(".//{*}Acct/{*}Id/{*}IBAN") or ""
        st = Statement(account=iban, transactions=[], source="camt")
        for bal in stmt.findall("{*}Bal"):
            code = bal.findtext(".//{*}Cd")
            amt = bal.findtext("{*}Amt")
            if amt is None:
                continue
            value = Decimal(amt) * (-1 if bal.findtext("{*}CdtDbtInd") == "DBIT" else 1)
            if code in ("OPBD", "PRCD") and st.opening is None:
                st.opening = value
            elif code in ("CLBD",):
                st.closing = value
        for entry in stmt.findall("{*}Ntry"):
            amt = Decimal(entry.findtext("{*}Amt") or "0")
            credit = entry.findtext("{*}CdtDbtInd") == "CRDT"
            if entry.findtext("{*}RvslInd") == "true":
                credit = not credit
            day_text = entry.findtext("{*}BookgDt/{*}Dt") or entry.findtext("{*}BookgDt/{*}DtTm") or entry.findtext("{*}ValDt/{*}Dt") or ""
            party = "Dbtr" if credit else "Cdtr"
            name = entry.findtext(f".//{{*}}RltdPties/{{*}}{party}/{{*}}Nm") or entry.findtext(f".//{{*}}RltdPties/{{*}}{party}/{{*}}Pty/{{*}}Nm") or ""
            iban_other = entry.findtext(f".//{{*}}RltdPties/{{*}}{party}Acct/{{*}}Id/{{*}}IBAN") or ""
            purpose = " ".join(x.text or "" for x in entry.iter() if x.tag.endswith("}Ustrd")) or entry.findtext("{*}AddtlNtryInf") or ""
            ref = entry.findtext("{*}AcctSvcrRef") or entry.findtext(".//{*}EndToEndId") or ""
            st.transactions.append(Txn(_day(day_text[:10]), amt if credit else -amt, entry.find("{*}Amt").get("Ccy", "EUR"),  # type: ignore[union-attr]
                                       name.strip(), purpose.strip(), iban_other, ref))
        statements.append(st)
    return statements


_COLS = {
    "date": ["datum", "buchungstag", "buchungsdatum", "buchung", "valuta", "wertstellung", "date"],
    "amount": ["betrag", "umsatz", "betrag (eur)", "betrag in eur", "amount", "betrag eur"],
    "name": ["gegenpartei", "zahlungspartner", "empfänger/auftraggeber", "auftraggeber/empfänger", "name",
             "beguenstigter/zahlungspflichtiger", "begünstigter/zahlungspflichtiger", "empfänger", "auftraggeber", "gegenkonto name"],
    "purpose": ["verwendungszweck", "beschreibung", "buchungstext", "text", "zweck"],
    "iban": ["iban_gegner", "iban", "kontonummer/iban", "gegenkonto iban", "iban gegenkonto"],
    "ref": ["vivid_id", "referenz", "id", "transaktions-id"],
    "currency": ["waehrung", "währung", "currency"],
    "sign": ["soll/haben", "s/h", "soll-haben"],
    "account": ["bankkonto", "konto", "eigene iban", "auftragskonto"],
}


def parse_csv(text: str, account_hint: str = "") -> list[Statement]:
    sample = text[:4096]
    delimiter = ";" if sample.count(";") >= sample.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [r for r in reader if any(c.strip() for c in r)]
    header_at = next((i for i, r in enumerate(rows[:30])
                      if any(c.strip().lower() in _COLS["date"] for c in r) and any(c.strip().lower() in _COLS["amount"] for c in r)), None)
    if header_at is None:
        raise ValueError("CSV: keine Kopfzeile mit Datum und Betrag gefunden")
    header = [c.strip().lower() for c in rows[header_at]]

    def col(kind: str) -> int | None:
        for name in _COLS[kind]:
            if name in header:
                return header.index(name)
        return None

    idx = {k: col(k) for k in _COLS}
    by_account: dict[str, Statement] = {}
    for r in rows[header_at + 1:]:
        if idx["date"] is None or idx["amount"] is None or len(r) <= max(idx["date"], idx["amount"]):
            continue
        try:
            day = _day(r[idx["date"]])
            amount = _num(r[idx["amount"]])
        except ValueError:
            continue

        def get(kind: str) -> str:
            i = idx[kind]
            return r[i].strip() if i is not None and i < len(r) else ""

        if get("sign").upper() in ("S", "SOLL", "D") and amount > 0:
            amount = -amount
        account = get("account") or account_hint
        st = by_account.setdefault(account, Statement(account=account, transactions=[], source="CSV"))
        st.transactions.append(Txn(day, amount, get("currency") or "EUR", get("name"), get("purpose"), get("iban"), get("ref")))
    return list(by_account.values())


def read_statements(path: Path) -> list[Statement]:
    raw = path.read_bytes()
    if len(raw) > 50 * 1024 * 1024:
        raise validation_error("Datei größer als 50 MB")
    text = _decode(raw)
    stripped = text.lstrip()
    if not stripped:
        return [Statement(account=_iban_from_name(path.name), transactions=[], source="leer")]
    if stripped.startswith("<"):
        result = parse_camt(text)
    elif re.search(r"^:20:", text, re.M) and re.search(r"^:61:", text, re.M):
        result = parse_mt940(text)
    else:
        result = parse_csv(text, account_hint=_iban_from_name(path.name))
    for st in result:
        st.transactions.sort(key=lambda t: (t.day, t.amount))
    return result


def _iban_from_name(name: str) -> str:
    m = re.search(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", name)
    return m.group(0) if m else ""


# --- writing -----------------------------------------------------------------
def _mt_text(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9 /\-().,'+]", " ", text.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
                  .replace("Ä", "Ae").replace("Ö", "Oe").replace("Ü", "Ue").replace("ß", "ss")).strip()


def _mt_amount(value: Decimal) -> str:
    return f"{abs(value):.2f}".replace(".", ",")


def to_mt940(st: Statement, reference: str) -> str:
    tx = st.transactions
    total = sum((t.amount for t in tx), Decimal(0))
    if st.closing is not None:
        closing, opening = st.closing, st.closing - total
    else:
        opening = st.opening if st.opening is not None else Decimal(0)
        closing = opening + total
    first = tx[0].day if tx else date.today()
    last = tx[-1].day if tx else date.today()
    lines = [f":20:{reference[:16]}", f":25:{st.account.replace(' ', '')[:35]}", ":28C:1",
             f":60F:{'D' if opening < 0 else 'C'}{first:%y%m%d}EUR{_mt_amount(opening)}"]
    for t in tx:
        lines.append(f":61:{t.day:%y%m%d}{t.day:%m%d}{'D' if t.amount < 0 else 'C'}{_mt_amount(t.amount)}NTRFNONREF")
        purpose = _mt_text(t.purpose + (f" ID {t.ref}" if t.ref else ""))
        parts = [purpose[i:i + 27] for i in range(0, min(len(purpose), 270), 27)]
        field86 = "166?00" + ("GUTSCHRIFT" if t.amount > 0 else "LASTSCHRIFT") + "".join(f"?{20 + i}{p}" for i, p in enumerate(parts))
        name = _mt_text(t.name)
        if t.iban:
            field86 += f"?31{_mt_text(t.iban)[:34]}"
        if name:
            field86 += f"?32{name[:27]}" + (f"?33{name[27:54]}" if len(name) > 27 else "")
        body = ":86:" + field86
        lines.extend(body[i:i + 65] for i in range(0, len(body), 65))  # MT940: at most 65 characters per line
    lines += [f":62F:{'D' if closing < 0 else 'C'}{last:%y%m%d}EUR{_mt_amount(closing)}", "-"]
    return "\r\n".join(lines) + "\r\n"


def to_csv(st: Statement) -> str:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow(["Datum", "Betrag", "Waehrung", "Name", "IBAN", "Verwendungszweck", "Referenz"])
    for t in st.transactions:
        w.writerow([t.day.strftime("%d.%m.%Y"), f"{t.amount:.2f}".replace(".", ","), t.currency, t.name, t.iban, t.purpose, t.ref])
    return out.getvalue()


# --- reconciliation ------------------------------------------------------------
def reconcile(bank: list[Txn], lexware: list[dict[str, object]], account: int, tolerance_days: int = 5) -> dict[str, object]:
    """Pairs bank transactions with Lexware bookings on ``account`` (same signed amount, closest date)."""
    lx = []
    for b in lexware:
        gross = Decimal(str(b.get("net_amount") or 0)) + Decimal(str(b.get("tax_amount") or 0))
        if b.get("debit_account") == account:
            signed = gross
        elif b.get("credit_account") == account:
            signed = -gross
        else:
            continue
        try:
            day = date.fromisoformat(str(b.get("document_date")))
        except ValueError:
            continue
        lx.append({"day": day, "amount": signed.quantize(Decimal("0.01")), "booking": b})
    used = [False] * len(lx)
    missing, matched = [], 0
    for t in sorted(bank, key=lambda x: x.day):
        if t.amount == 0:  # card checks and reversals with 0,00 EUR never get a booking
            continue
        best, best_gap = None, None
        for i, item in enumerate(lx):
            if used[i] or item["amount"] != t.amount.quantize(Decimal("0.01")):
                continue
            gap = abs((item["day"] - t.day).days)
            if gap <= tolerance_days and (best_gap is None or gap < best_gap):
                best, best_gap = i, gap
        if best is None:
            missing.append(t)
        else:
            used[best] = True
            matched += 1
    only_lexware = [lx[i] for i in range(len(lx)) if not used[i]]
    return {"matched": matched, "missing_in_lexware": missing, "only_in_lexware": only_lexware,
            "bank_sum": sum((t.amount for t in bank), Decimal(0)), "lexware_sum": sum((x["amount"] for x in lx), Decimal(0)), "lexware": lx}


@dataclass(slots=True)
class Bank:
    reader: object  # LexwareDesktopReader
    workspace: Workspace
    output_dir: Path
    vivid_script: Path

    @classmethod
    def from_env(cls, reader: object, workspace: Workspace) -> "Bank":
        home = Path.home()
        return cls(reader, workspace,
                   Path(os.getenv("BANK_OUTPUT_DIR", str(home / "Documents" / "Claude-Bankumsaetze"))),
                   Path(os.getenv("VIVID_SCRIPT", str(home / "Documents" / "Claude-Pruefung" / "Vivid" / "Vivid-Abruf.ps1"))))

    def _load(self, files: object) -> list[Statement]:
        if isinstance(files, str):
            files = [files]
        if not isinstance(files, list) or not files or len(files) > 50:
            raise validation_error("files: 1 bis 50 Dateipfade")
        result = []
        for f in files:
            path = self.workspace.allowed_file(f)
            try:
                result.extend(read_statements(path))
            except (ValueError, ET.ParseError) as exc:
                raise validation_error(f"{path.name}: {exc}") from exc
        return result

    def sources(self, _: dict[str, object] | None = None) -> dict[str, object]:
        key = self.vivid_script.parent / "vivid_key_RRF_UG.dpapi"
        return {"sources": [
            {"name": "Vivid RRF UG (7089, 7289, LU…2213)", "how": "bank_fetch_vivid", "automatic": True,
             "ready": self.vivid_script.is_file() and key.is_file(), "note": "API liefert nur die letzten 90 Tage"},
            {"name": "Vivid RRF e.K. (7077)", "how": "MT940 von Dirk, dann bank_read_statement", "automatic": False},
            {"name": "Qonto (DA, RRS, RRF e.K., RRF-UG-Unterkonten)", "how": "camt/CSV-Export oder Qonto-API (Schlüssel fehlt)", "automatic": False},
            {"name": "Postbank, Sparkasse HRV, Fyrst", "how": "StarMoney-Export auf lenovosrv, dann bank_read_statement", "automatic": False},
            {"name": "PayPal RRS", "how": "CSV-Export oder PayPal-API (Zugang fehlt)", "automatic": False},
            {"name": "GetMyInvoices-Bankkonten (Archiv)", "how": "bank_read_statement auf GMI-CSV", "automatic": False}],
            "allowed_folders": [str(r) for r in self.workspace.roots], "output_folder": str(self.output_dir)}

    def read(self, args: dict[str, object]) -> dict[str, object]:
        statements = self._load(args.get("files"))
        limit = int(args.get("limit") or 50)
        return {"statements": [st.summary() | {"transactions": [t.public() for t in st.transactions[:limit]]} for st in statements]}

    def convert(self, args: dict[str, object]) -> dict[str, object]:
        statements = self._load(args.get("files"))
        run = new_run_id("bank")
        folder = self.output_dir / run
        folder.mkdir(parents=True, exist_ok=True)
        out = []
        for n, st in enumerate(statements, start=1):
            if args.get("date_from") or args.get("date_to"):
                lo = date.fromisoformat(str(args.get("date_from") or "1900-01-01"))
                hi = date.fromisoformat(str(args.get("date_to") or "2999-12-31"))
                st = Statement(st.account, [t for t in st.transactions if lo <= t.day <= hi], None, None, st.source)
            base = folder / f"{re.sub(r'[^A-Za-z0-9]', '', st.account) or f'Konto{n}'}"
            Path(str(base) + ".sta").write_bytes(to_mt940(st, f"CL{datetime.now():%y%m%d%H%M}").encode("cp1252", "replace"))
            Path(str(base) + ".csv").write_text(to_csv(st), encoding="utf-8-sig")
            out.append(st.summary() | {"mt940": str(base) + ".sta", "csv": str(base) + ".csv"})
        return {"folder": str(folder), "files": out,
                "note": "MT940 ohne bekannten Anfangssaldo beginnt bei 0. Für Buchungen in Lexware den DATEV-Weg (bank_reconcile) nutzen."}

    def fetch_vivid(self, args: dict[str, object]) -> dict[str, object]:
        if os.name != "nt":
            raise ServiceError("NOT_AVAILABLE", "Vivid-Abruf läuft nur auf dem Windows-PC")
        if not self.vivid_script.is_file():
            raise ServiceError("NOT_CONFIGURED", f"Vivid-Skript fehlt: {self.vivid_script}")
        run = new_run_id("vivid")
        folder = self.output_dir / run
        folder.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.vivid_script),
                                   "-Firma", "RRF_UG", "-Ausgabe", str(folder)], capture_output=True, text=True,
                                  errors="replace", timeout=300, cwd=str(self.vivid_script.parent))
        except subprocess.TimeoutExpired as exc:
            raise ServiceError("UPSTREAM_TIMEOUT", "Vivid-Abruf dauerte länger als 5 Minuten") from exc
        if proc.returncode != 0:
            raise ServiceError("UPSTREAM_ERROR", "Vivid-Abruf fehlgeschlagen: " + (proc.stderr or proc.stdout)[-600:])
        files = sorted(str(p) for p in folder.glob("*.csv"))
        statements = []
        for f in files:
            try:
                found = read_statements(Path(f))
            except (ValueError, ServiceError) as exc:
                statements.append({"csv": f, "error": str(getattr(exc, "message", exc))})
                continue
            for st in found:
                statements.append(st.summary() | {"csv": f, "mt940": f[:-4] + ".sta" if Path(f[:-4] + ".sta").is_file() else None})
        return {"folder": str(folder), "accounts": statements, "log": proc.stdout[-1500:],
                "note": "Vivid liefert nur die letzten 90 Tage. Vorgemerkte Kartenzahlungen sind nicht enthalten."}

    def reconcile(self, args: dict[str, object]) -> dict[str, object]:
        company_id, year, account = args.get("company_id"), args.get("year"), args.get("account")
        if not isinstance(account, int) or not isinstance(year, int):
            raise validation_error("account (Lexware-Bankkonto) und year sind Pflicht")
        statements = self._load(args.get("files"))
        iban = str(args.get("iban") or "").replace(" ", "")
        if iban:
            statements = [s for s in statements if s.account.replace(" ", "") == iban] or statements
        lo, hi = date(year, 1, 1), date(year, 12, 31)
        if args.get("date_from"):
            lo = max(lo, date.fromisoformat(str(args["date_from"])))
        if args.get("date_to"):
            hi = min(hi, date.fromisoformat(str(args["date_to"])))
        bank_tx = [t for s in statements for t in s.transactions if lo <= t.day <= hi]
        if len(bank_tx) > MAX_TX:
            raise validation_error("zu viele Umsätze; Zeitraum eingrenzen")
        if args.get("auto_range", True) and bank_tx:
            lo, hi = max(lo, min(t.day for t in bank_tx)), min(hi, max(t.day for t in bank_tx))
        bookings, offset = [], 0
        while True:
            page = self.reader.journal({"company_id": company_id, "year": year, "source": "both", "account": account,  # type: ignore[attr-defined]
                                        "date_from": (lo - timedelta(days=7)).isoformat(), "date_to": (hi + timedelta(days=7)).isoformat(),
                                        "limit": 1000, "offset": offset})
            bookings.extend(page["bookings"])
            if page.get("next_offset") is None:
                break
            offset = page["next_offset"]
        tol = int(args.get("tolerance_days") or 5)
        res = reconcile(bank_tx, bookings, account, tol)
        in_range = [x for x in res["only_in_lexware"] if lo <= x["day"] <= hi]
        result: dict[str, object] = {
            "company_id": company_id, "year": year, "account": account, "period": [lo.isoformat(), hi.isoformat()],
            "bank_count": len(bank_tx), "matched": res["matched"],
            "missing_in_lexware": [t.public() for t in res["missing_in_lexware"]],
            "only_in_lexware": [{"date": x["day"].isoformat(), "amount": f"{x['amount']:.2f}", "number": x["booking"].get("number"),
                                 "source": x["booking"].get("source"), "text": x["booking"].get("text")} for x in in_range],
            "bank_sum": f"{res['bank_sum']:.2f}", "lexware_sum_in_period": f"{sum((x['amount'] for x in res['lexware'] if lo <= x['day'] <= hi), Decimal(0)):.2f}"}
        if args.get("create_datev") and res["missing_in_lexware"]:
            counter = int(args.get("counter_account") or 1590)
            bookings_out = []
            for t in res["missing_in_lexware"]:
                text = ("VORL " + (t.name or t.purpose or "Bankumsatz"))[:60]
                debit, credit = (account, counter) if t.amount > 0 else (counter, account)
                bookings_out.append({"date": t.day.isoformat(), "amount": float(abs(t.amount)), "debit_account": debit,
                                     "credit_account": credit, "text": text})
            result["datev"] = self.reader.create_datev_import({"company_id": company_id, "year": year, "bookings": bookings_out,  # type: ignore[attr-defined]
                                                               "label": f"Bank {account} Abgleich", "confirm": True})
        return result
