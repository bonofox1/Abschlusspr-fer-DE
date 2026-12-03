from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from common.errors import ServiceError
from services.lexware_buchhalter import bank
from services.lexware_buchhalter.display import DisplayControl
from services.lexware_buchhalter.fulltext import FulltextIndex, fts_query
from services.lexware_buchhalter.gmi import INDEX_NAME, GmiArchive
from services.lexware_buchhalter.importlist import ImportList
from services.lexware_buchhalter.provider import LexwareDesktopReader, encode_date
from services.lexware_buchhalter.receipts import ReceiptStore
from services.lexware_buchhalter.safety import LockManager, Workspace

MAPPING = "CREATE TABLE __mapping (ver TEXT, vtable TEXT, cid INTEGER, name TEXT, type TEXT, preset TEXT, rtable TEXT, rname TEXT, roff INT)"
IMPORT_COLS = [("lNr", "int32"), ("lCheck", "int16"), ("datBeleg", "int32"), ("szBelegNr", "char(12)"), ("szText", "char(80)"),
               ("dftBetrag", "float64"), ("lDatevSteuer", "int32"), ("lSoll", "int32"), ("lHaben", "int32"), ("lErrorCode", "int32"),
               ("lZusatzangaben", "int32"), ("szKst1", "char(8)"), ("szKst2", "char(8)"), ("lDatevNewTaxKey", "int32"),
               ("szBelegNr21", "char(21)"), ("szOSSLand", "char(16)"), ("dftOSSSteuerProzent", "float64"), ("szGeneralumkehr", "char(2)")]


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_company(base: Path, with_import: bool = True) -> Path:
    company = base / "00000004"
    (company / "2025").mkdir(parents=True)
    conn = sqlite3.connect(company / "BHStdAccountList.dbs")
    conn.execute(MAPPING)
    conn.executemany("INSERT INTO __mapping VALUES ('1','bh_konto_vtemp',?,?,?,NULL,'bh_konto',?,-1)",
                     [(1, "lNr", "int32", "col0"), (2, "szName", "char(40)", "col1"), (3, "bGesperrt", "int16", "col2"),
                      (4, "fDatevAutomatik", "int16", "col3"), (5, "lNr_Datev", "int32", "col4")])
    conn.execute("CREATE TABLE bh_konto (col0 INT, col1 TEXT, col2 INT, col3 INT, col4 INT)")
    conn.executemany("INSERT INTO bh_konto VALUES (?,?,?,?,?)", [(1200, "Bank", 0, 0, 1200), (4930, "Büro", 0, 0, 4930),
                                                                 (1576, "VSt 19", 0, 0, 1576)])
    conn.commit()
    conn.close()
    conn = sqlite3.connect(company / "2025" / "BHStdYear.dbs")
    conn.execute(MAPPING)
    for table in ("bh_stap4", "bh_jour4"):
        conn.execute(f"INSERT INTO __mapping VALUES ('1','{table}_vtemp',1,'lNr','int32',NULL,'{table}','col0',-1)")
        conn.execute(f"CREATE TABLE {table} (col0 INT)")
    conn.executemany("INSERT INTO bh_stap4 VALUES (?)", [(40,), (41,)])
    conn.execute("INSERT INTO bh_jour4 VALUES (7)")
    if with_import:
        conn.executemany("INSERT INTO __mapping VALUES ('1','bh_importdatev_vtemp',?,?,?,NULL,'bh_importdatev',?,-1)",
                         [(i, n, t, n) for i, (n, t) in enumerate(IMPORT_COLS, start=1)])
        conn.execute("CREATE TABLE bh_importdatev (" + ", ".join(n for n, _ in IMPORT_COLS) + ")")
        conn.execute("INSERT INTO bh_importdatev (lNr, lCheck, dftBetrag, lSoll, lHaben) VALUES (5, 0, 1.0, 1200, 4930)")
    conn.commit()
    conn.close()
    memo = sqlite3.connect(company / "MemoStorage.dbs")
    memo.execute("CREATE TABLE Files (Key integer primary key autoincrement, Id text, Content text, SourceLink text, "
                 "OriginalLink text, IsMarked integer default 0, modified text default (datetime('now')))")
    memo.commit()
    memo.close()
    (company / "MEMOSTORAGE").mkdir()
    return company


class SafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.locks = LockManager(Path(self.tmp.name) / "lock.json", self.clock)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_queue_order_and_expiry(self) -> None:
        a = self.locks.acquire({"name": "Belege", "minutes": 10})
        self.assertTrue(a["granted"])
        b = self.locks.acquire({"name": "Buchen"})
        self.assertFalse(b["granted"])
        self.assertEqual(b["position"], 1)
        c = self.locks.acquire({"name": "Bank"})
        self.assertEqual(c["position"], 2)
        with self.assertRaises(ServiceError) as ctx:
            self.locks.check(b"wrong")
        self.assertEqual(ctx.exception.error_code, "LOCKED")
        self.assertEqual(self.locks.check(a["token"]), "Belege")
        self.assertTrue(self.locks.release({"token": a["token"]})["released"])
        # Bank asks first, but Buchen is ahead in the queue
        self.assertFalse(self.locks.acquire({"name": "Bank"})["granted"])
        granted = self.locks.acquire({"name": "Buchen"})
        self.assertTrue(granted["granted"])
        self.clock.now += 31 * 60  # default 30 minutes expire
        self.assertTrue(self.locks.acquire({"name": "Bank"})["granted"])

    def test_stale_queue_entry_drops_out(self) -> None:
        self.locks.acquire({"name": "Belege", "minutes": 120})
        self.locks.acquire({"name": "Weg"})
        self.clock.now += 16 * 60
        self.locks.acquire({"name": "Bank"})
        status = self.locks.status()
        self.assertEqual([q["name"] for q in status["queue"]], ["Bank"])

    def test_same_name_extends_and_validation(self) -> None:
        first = self.locks.acquire({"name": "Belege", "minutes": 5})
        again = self.locks.acquire({"name": "Belege", "minutes": 60})
        self.assertEqual(first["token"], again["token"])
        self.assertTrue(again["extended"])
        with self.assertRaises(ServiceError):
            self.locks.acquire({"name": "x"})
        with self.assertRaises(ServiceError):
            self.locks.acquire({"name": "Bank", "minutes": 500})
        with self.assertRaises(ServiceError) as ctx:
            LockManager(Path(self.tmp.name) / "empty.json").check("x")
        self.assertEqual(ctx.exception.error_code, "LOCK_REQUIRED")

    def test_workspace_roots_backup_protocol(self) -> None:
        base = Path(self.tmp.name)
        (base / "ok").mkdir()
        (base / "ok" / "a.pdf").write_bytes(b"%PDF")
        (base / "secret.txt").write_text("x")
        ws = Workspace(base / "backup", base / "proto", (base / "ok",), running=lambda: False)
        self.assertEqual(ws.allowed_file(str(base / "ok" / "a.pdf")).name, "a.pdf")
        for bad in (str(base / "secret.txt"), "relative.pdf", str(base / "ok" / ".." / "secret.txt")):
            with self.assertRaises(ServiceError):
                ws.allowed_file(bad)
        info = ws.backup("receipts_20261203_120000_abcdef", [(base / "ok" / "a.pdf", "x")])
        self.assertEqual(len(info["files"]), 1)
        self.assertTrue((Path(info["folder"]) / "manifest.json").is_file())
        ws.write_protocol("receipts_20261203_120000_abcdef", {"a": 1})
        self.assertEqual(ws.read_protocol("receipts_20261203_120000_abcdef", "receipts"), {"a": 1})
        with self.assertRaises(ServiceError):
            ws.read_protocol("../../etc", "receipts")
        with self.assertRaises(ServiceError):
            ws.read_protocol("import_20261203_120000_abcdef", "receipts")
        closed = Workspace(base / "b", base / "p", (base,), running=lambda: True)
        with self.assertRaises(ServiceError) as ctx:
            closed.require_closed()
        self.assertEqual(ctx.exception.error_code, "LEXWARE_OPEN")


class LexwareWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.data = base / "Daten"
        self.company = make_company(self.data)
        self.files = base / "files"
        self.files.mkdir()
        (self.files / "rechnung.pdf").write_bytes(b"%PDF-1.4 test")
        (self.files / "gross.pdf").write_bytes(b"0" * (2 * 1024 * 1024 + 1))
        (self.files / "x.exe").write_bytes(b"MZ")
        self.reader = LexwareDesktopReader(self.data)
        self.ws = Workspace(base / "backup", base / "proto", (self.files,), running=lambda: False)
        self.locks = LockManager(base / "lock.json")
        self.token = self.locks.acquire({"name": "Test"})["token"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _memo_rows(self) -> list[tuple]:
        with sqlite3.connect(self.company / "MemoStorage.dbs") as conn:
            return conn.execute("SELECT Id, Content, SourceLink, OriginalLink FROM Files").fetchall()

    def test_attach_receipts_dry_run_write_and_undo(self) -> None:
        store = ReceiptStore(self.reader, self.ws, self.locks)
        items = [{"year": 2025, "booking_number": 40, "file": str(self.files / "rechnung.pdf"), "description": "GMX Januar"},
                 {"year": 2025, "booking_number": 7, "source": "journal", "file": str(self.files / "rechnung.pdf")},
                 {"year": 2025, "booking_number": 99, "file": str(self.files / "rechnung.pdf")},
                 {"year": 2025, "booking_number": 41, "file": str(self.files / "gross.pdf")},
                 {"year": 2025, "booking_number": 41, "file": str(self.files / "x.exe")},
                 {"year": 2025, "booking_number": 40, "file": str(self.files / "rechnung.pdf")}]
        dry = store.attach({"company_id": 4, "items": items})
        self.assertFalse(dry["written"])
        self.assertEqual(dry["attachable"], 2)
        self.assertEqual(len(dry["errors"]), 4)
        self.assertEqual(self._memo_rows(), [])
        with self.assertRaises(ServiceError) as ctx:
            store.attach({"company_id": 4, "items": items, "confirm": True})
        self.assertEqual(ctx.exception.error_code, "LOCKED")
        done = store.attach({"company_id": 4, "items": items, "confirm": True, "lock_token": self.token})
        self.assertEqual(done["attached"], 2)
        rows = self._memo_rows()
        self.assertEqual(rows[0][0], "BuchhalterStd.Booking.2025.40.0")
        self.assertEqual(rows[1][0], "BuchhalterStd.Booking.2025.7.1")
        self.assertEqual(rows[0][1], "GMX Januar")
        self.assertTrue((self.company / "MEMOSTORAGE" / rows[0][2]).is_file())
        self.assertTrue(Path(done["backup"], "00000004", "MemoStorage.dbs").is_file())
        listed = store.list({"company_id": 4, "year": 2025, "source": "stapel"})
        self.assertEqual(listed["count"], 1)
        again = store.attach({"company_id": 4, "items": items[:1]})
        self.assertIn("schon angehängt", again["errors"][0])
        undo = store.undo({"run_id": done["run_id"], "confirm": True, "lock_token": self.token})
        self.assertEqual(undo["removed"], 2)
        self.assertEqual(self._memo_rows(), [])
        self.assertEqual(list((self.company / "MEMOSTORAGE").iterdir()), [])

    def test_attach_refused_while_lexware_runs_or_disabled(self) -> None:
        item = [{"year": 2025, "booking_number": 40, "file": str(self.files / "rechnung.pdf")}]
        running = Workspace(self.ws.backup_dir, self.ws.protocol_dir, self.ws.roots, running=lambda: True)
        with self.assertRaises(ServiceError) as ctx:
            ReceiptStore(self.reader, running, self.locks).attach({"company_id": 4, "items": item, "confirm": True, "lock_token": self.token})
        self.assertEqual(ctx.exception.error_code, "LEXWARE_OPEN")
        with self.assertRaises(ServiceError) as ctx:
            ReceiptStore(self.reader, self.ws, self.locks, allow_write=False).attach(
                {"company_id": 4, "items": item, "confirm": True, "lock_token": self.token})
        self.assertEqual(ctx.exception.error_code, "WRITE_DISABLED")
        self.assertEqual(self._memo_rows(), [])

    def _import_rows(self) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.company / "2025" / "BHStdYear.dbs")
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM bh_importdatev ORDER BY lNr").fetchall()
        finally:
            conn.close()

    def test_stage_import_gated_and_vorl(self) -> None:
        bookings = [{"date": "2025-03-01", "amount": 119.0, "debit_account": 4930, "credit_account": 1200, "text": "Toner Büro",
                     "document_number": "RE-1"},
                    {"date": "2025-03-02", "amount": 19.0, "debit_account": 1576, "credit_account": 1200, "text": "VORL Steuer", "bu_key": "9"}]
        blocked = ImportList(self.reader, self.ws, self.locks)
        dry = blocked.stage({"company_id": 4, "year": 2025, "bookings": bookings})
        self.assertTrue(dry["valid"], dry["errors"])
        self.assertFalse(dry["written"])
        self.assertEqual(dry["already_in_list"], 1)
        self.assertEqual(dry["preview"][0]["text"], "VORL Toner Büro")
        with self.assertRaises(ServiceError) as ctx:
            blocked.stage({"company_id": 4, "year": 2025, "bookings": bookings, "confirm": True, "lock_token": self.token})
        self.assertEqual(ctx.exception.error_code, "WRITE_DISABLED")
        self.assertEqual(len(self._import_rows()), 1)
        bad = blocked.stage({"company_id": 4, "year": 2025, "bookings": [dict(bookings[0], bu_key="8")]})
        self.assertFalse(bad["valid"])
        imports = ImportList(self.reader, self.ws, self.locks, allow_write=True)
        done = imports.stage({"company_id": 4, "year": 2025, "bookings": bookings, "confirm": True, "lock_token": self.token})
        self.assertTrue(done["written"])
        rows = self._import_rows()
        self.assertEqual([r["lNr"] for r in rows], [5, 6, 7])
        self.assertEqual(bytes(rows[1]["szText"]).rstrip(b"\x00").decode("cp1252"), "VORL Toner Büro")
        self.assertEqual(len(bytes(rows[1]["szText"])), 80)
        self.assertEqual(rows[1]["datBeleg"], encode_date("2025-03-01"))
        self.assertEqual(rows[2]["lDatevSteuer"], 9)
        self.assertEqual(rows[2]["lDatevNewTaxKey"], 401)
        self.assertEqual(bytes(rows[2]["szText"]).rstrip(b"\x00"), b"VORL Steuer")
        shown = imports.show({"company_id": 4, "year": 2025})
        self.assertEqual(shown["count"], 3)
        undo = imports.undo({"run_id": done["run_id"], "confirm": True, "lock_token": self.token})
        self.assertEqual(undo["removed"], 2)
        self.assertEqual([r["lNr"] for r in self._import_rows()], [5])

    def test_stage_import_without_table(self) -> None:
        other = make_company(Path(self.tmp.name) / "Daten2", with_import=False)
        reader = LexwareDesktopReader(other.parent)
        res = ImportList(reader, self.ws, self.locks, allow_write=True).stage(
            {"company_id": 4, "year": 2025, "bookings": [{"date": "2025-03-01", "amount": 1, "debit_account": 4930,
                                                           "credit_account": 1200, "text": "x"}], "confirm": True, "lock_token": self.token})
        self.assertFalse(res["written"])
        self.assertIn("keine Importliste", res["errors"][0])


class BankTests(unittest.TestCase):
    def test_csv_mt940_roundtrip(self) -> None:
        text = ("Datum;Betrag;Waehrung;Art;Gegenpartei;IBAN_Gegner;Verwendungszweck;Fremdbetrag;Karte;Vivid_ID\n"
                "03.12.2026;-12,50;EUR;Karte;Bäckerei Müller;;Frühstück?20 test: x;;1234;abc\n"
                "01.12.2026;1.000,00;EUR;SEPA;Kunde GmbH;DE02120300000000202051;RE 4711;;;def\n")
        [st] = bank.parse_csv(text, "DE42202208000059487089")
        self.assertEqual(st.account, "DE42202208000059487089")
        self.assertEqual([t.amount for t in st.transactions], [Decimal("-12.50"), Decimal("1000.00")])
        st.transactions.sort(key=lambda t: t.day)
        mt = bank.to_mt940(st, "REF1")
        self.assertTrue(all(len(line) <= 65 for line in mt.split("\r\n")))
        [back] = bank.parse_mt940(mt)
        self.assertEqual([(t.day, t.amount) for t in back.transactions], [(date(2026, 12, 1), Decimal("1000.00")),
                                                                         (date(2026, 12, 3), Decimal("-12.50"))])
        self.assertEqual(back.transactions[1].name, "Baeckerei Mueller")
        self.assertIn("Fruehstueck", back.transactions[1].purpose)
        self.assertEqual(back.closing, Decimal("987.50"))

    def test_empty_export_is_an_empty_statement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Vivid_RRF_UG_LU788150000000012213_20261203.csv"
            path.write_bytes(b"\xef\xbb\xbf")
            [st] = bank.read_statements(path)
            self.assertEqual((st.account, st.transactions), ("LU788150000000012213", []))

    def test_camt_and_sign_column(self) -> None:
        camt = """<?xml version="1.0"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt><Stmt>
        <Acct><Id><IBAN>DE111</IBAN></Id></Acct>
        <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">100.00</Amt><CdtDbtInd>CRDT</CdtDbtInd></Bal>
        <Ntry><Amt Ccy="EUR">30.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><BookgDt><Dt>2026-11-02</Dt></BookgDt>
        <NtryDtls><TxDtls><RltdPties><Cdtr><Nm>Telekom</Nm></Cdtr></RltdPties><RmtInf><Ustrd>Rechnung 11</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>
        </Stmt></BkToCstmrStmt></Document>"""
        [st] = bank.parse_camt(camt)
        self.assertEqual((st.account, st.opening), ("DE111", Decimal("100.00")))
        t = st.transactions[0]
        self.assertEqual((t.amount, t.name, t.purpose), (Decimal("-30.00"), "Telekom", "Rechnung 11"))
        [sh] = bank.parse_csv("Buchungstag;Umsatz;Soll/Haben;Buchungstext\n05.01.2025;50,00;S;Miete\n06.01.2025;20,00;H;Gutschrift\n")
        self.assertEqual([t.amount for t in sh.transactions], [Decimal("-50.00"), Decimal("20.00")])

    def test_reconcile(self) -> None:
        txs = [bank.Txn(date(2025, 3, 3), Decimal("-119.00"), name="Otto"), bank.Txn(date(2025, 3, 9), Decimal("50.00")),
               bank.Txn(date(2025, 3, 9), Decimal("0.00"), name="Kartenprüfung")]
        lexware = [{"debit_account": 4930, "credit_account": 1200, "net_amount": 100.0, "tax_amount": 19.0, "document_date": "2025-03-01"},
                   {"debit_account": 1200, "credit_account": 8400, "net_amount": 10.0, "tax_amount": 0, "document_date": "2025-03-20"}]
        res = bank.reconcile(txs, lexware, 1200, 5)
        self.assertEqual(res["matched"], 1)
        self.assertEqual([t.amount for t in res["missing_in_lexware"]], [Decimal("50.00")])
        self.assertEqual(len(res["only_in_lexware"]), 1)


class SearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_gmi_search_and_copy(self) -> None:
        root = self.base / "gmi"
        (root / "Belege").mkdir(parents=True)
        with zipfile.ZipFile(root / "Belege" / "Belege-2025.zip", "w") as z:
            z.writestr("1-qonto-invoice-1.pdf", b"%PDF qonto")
        lines = [{"document_uid": "19712009", "source_package": "Belege\\Belege-2025.zip", "source_archive_entry": "1-qonto-invoice-1.pdf",
                  "csv_fields": {"Firma/Portal": "Qonto (Olinda SAS)", "Dokumentennummer": "10-25-1", "Bruttobetrag": "23,00",
                                 "Dokumentendatum": "25.10.2025", "Dokumententyp": "INCOMING_INVOICE"},
                  "review_flags": "Belegdatum liegt in der Zukunft"},
                 {"document_uid": "2", "source_package": "Belege\\fehlt.zip", "source_archive_entry": "x.pdf",
                  "fields": {"company_name": "GMX", "gross_amount": "9,99", "document_date": "2025-01-05"}}]
        (root / INDEX_NAME).write_text("\n".join(json.dumps(x) for x in lines) + "\nkaputt\n", encoding="utf-8")
        gmi = GmiArchive(root, self.base / "out")
        found = gmi.search({"query": "qonto"})
        self.assertEqual(found["count"], 1)
        self.assertEqual(found["results"][0]["flags"], "Belegdatum liegt in der Zukunft")
        res = gmi.search({"amount": 9.99, "date_from": "2025-01-01", "date_to": "2025-01-31"})
        self.assertEqual([r["uid"] for r in res["results"]], ["2"])
        self.assertEqual(res["results"][0]["gross"], "9.99")
        with self.assertRaises(ServiceError):
            gmi.search({})
        copied = gmi.copy({"uid": "19712009"})
        self.assertEqual(Path(copied["file"]).read_bytes(), b"%PDF qonto")
        self.assertFalse(gmi.copy({"uid": "19712009"})["copied"])
        with self.assertRaises(ServiceError):
            gmi.copy({"uid": "../x"})

    def test_fulltext(self) -> None:
        db = self.base / "Volltext.sqlite"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE docs (path TEXT, cid INTEGER, state TEXT)")
        conn.execute("CREATE VIRTUAL TABLE fulltext USING fts5(body)")
        conn.execute("INSERT INTO docs VALUES ('D:\\\\Belege\\\\re.pdf', 1, 'ok')")
        conn.execute("INSERT INTO fulltext(rowid, body) VALUES (1, 'Rechnung Nr 4711 Telekom Deutschland')")
        conn.execute("INSERT INTO docs VALUES ('I:\\\\Archiv\\\\a.zip :: innen/b.pdf', 2, 'ok')")
        conn.execute("INSERT INTO fulltext(rowid, body) VALUES (2, 'Telekom Mobilfunk Gutschrift')")
        conn.commit()
        conn.close()
        share_d = self.base / "D"
        (share_d / "Belege").mkdir(parents=True)
        (share_d / "Belege" / "re.pdf").write_bytes(b"%PDF re")
        share_i = self.base / "I"
        (share_i / "Archiv").mkdir(parents=True)
        with zipfile.ZipFile(share_i / "Archiv" / "a.zip", "w") as z:
            z.writestr("innen/b.pdf", b"%PDF b")
        ft = FulltextIndex(self.base, {"D": share_d, "I": share_i}, self.base / "out", database=db)
        self.assertEqual(ft.search({"query": "telekom"})["count"], 2)
        hit = ft.search({"query": "telekom 4711"})
        self.assertEqual([r["cid"] for r in hit["results"]], [1])
        self.assertIn("[4711]", hit["results"][0]["snippet"])
        self.assertEqual(ft.search({"query": "telekom", "path_contains": "Archiv"})["count"], 1)
        self.assertIn("Mobilfunk", ft.text({"cid": 2})["text"])
        self.assertEqual(Path(ft.copy({"cid": 1})["file"]).read_bytes(), b"%PDF re")
        self.assertEqual(Path(ft.copy({"cid": 2})["file"]).read_bytes(), b"%PDF b")
        self.assertEqual(fts_query('a" OR b'), '"a" AND "OR" AND "b"')
        with self.assertRaises(ServiceError):
            fts_query("  ")


class FakeDisplay:
    mode = {"width": 1280, "height": 800, "bits": 32, "hz": 60}

    def current(self):
        return dict(FakeDisplay.mode)

    def modes(self):
        return [{"width": 1280, "height": 800}, {"width": 1920, "height": 1080}]

    def apply(self, mode, test):
        if not test:
            FakeDisplay.mode = dict(mode)
        return 0


class DisplayTests(unittest.TestCase):
    def test_full_hd_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            control = DisplayControl(Path(tmp) / "orig.json", FakeDisplay)
            self.assertTrue(control.status()["full_hd_available"])
            self.assertFalse(control.set_full_hd({})["changed"])
            self.assertTrue(control.set_full_hd({"confirm": True})["changed"])
            self.assertEqual(FakeDisplay.mode["width"], 1920)
            self.assertTrue(control.restore({"confirm": True})["changed"])
            self.assertEqual(FakeDisplay.mode["width"], 1280)
            self.assertFalse(control.restore({"confirm": True})["changed"])


if __name__ == "__main__":
    unittest.main()
