"""Read-only search in the full-text index on lenovosrv (drives D, I, G incl. OCR).

The index is a SQLite FTS5 database ``Volltext.sqlite`` with ``docs(path, cid,
state)`` and ``fulltext(body)`` (rowid = cid). The newest folder below the
index root that has ``Volltext\\Volltext.sqlite`` is used. Paths in the index
are local to lenovosrv (``D:\\...``, ``zip :: inner``); ``copy`` maps the
drive letter to its admin share and copies the file (or the ZIP member) into a
local folder, from where it can be attached as a receipt.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
import zipfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from common.errors import ServiceError, validation_error

DEFAULT_ROOT = r"\\lenovosrv\C$\Users\Administrator\Documents\Laufwerksindex"
DEFAULT_DRIVES = r"D=\\lenovosrv\D$;I=\\lenovosrv\I$;G=\\lenovosrv\G$"
MAX_RESULTS = 100
MAX_TEXT = 20000
QUERY_SECONDS = 45
MAX_COPY_BYTES = 50 * 1024 * 1024


def fts_query(text: str, mode: str = "all") -> str:
    """Turns user words into a safe FTS5 expression (each word quoted)."""
    words = [w for w in re.findall(r"[\w@.,/&+-]+", text, flags=re.UNICODE) if w.strip(".,/&+-")]
    if not words:
        raise validation_error("Suchbegriff fehlt")
    if len(words) > 12:
        raise validation_error("Höchstens 12 Suchwörter")
    quoted = ['"' + w.replace('"', '') + '"' for w in words]
    if mode == "phrase":
        return '"' + " ".join(w.replace('"', '') for w in words) + '"'
    return (" OR " if mode == "any" else " AND ").join(quoted)


def connect_ro(path: Path) -> sqlite3.Connection:
    """Opens the index read only. UNC paths do not work as SQLite URIs, so they fall back to a plain open."""
    text = str(path)
    if not text.startswith("\\\\"):
        conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=10, check_same_thread=False)
    else:
        conn = sqlite3.connect(text, timeout=10, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    return conn


@dataclass(slots=True)
class FulltextIndex:
    root: Path
    drives: dict[str, Path]
    output_dir: Path
    database: Path | None = None  # fixed file (tests, override)

    @classmethod
    def from_env(cls) -> "FulltextIndex":
        drives = {}
        for part in os.getenv("FULLTEXT_DRIVES", DEFAULT_DRIVES).split(";"):
            if "=" in part:
                letter, share = part.split("=", 1)
                drives[letter.strip().upper()[:1]] = Path(share.strip())
        fixed = os.getenv("FULLTEXT_DB")
        return cls(Path(os.getenv("FULLTEXT_ROOT", DEFAULT_ROOT)), drives,
                   Path(os.getenv("FULLTEXT_OUTPUT_DIR", str(Path.home() / "Documents" / "Claude-Belege" / "volltext"))),
                   Path(fixed) if fixed else None)

    def _db(self) -> Path:
        if self.database:
            return self.database
        try:
            candidates = [p / "Volltext" / "Volltext.sqlite" for p in self.root.iterdir() if p.is_dir()]
        except OSError as exc:
            raise ServiceError("NOT_AVAILABLE", f"Volltextindex nicht erreichbar: {self.root}", retryable=True) from exc
        existing = [c for c in candidates if c.is_file()]
        if not existing:
            raise ServiceError("NOT_FOUND", "Kein Volltextindex gefunden")
        return max(existing, key=lambda p: p.parent.parent.name)

    def search(self, args: dict[str, object]) -> dict[str, object]:
        expr = fts_query(str(args.get("query") or ""), str(args.get("mode") or "all"))
        path_filter = str(args.get("path_contains") or "").strip()
        limit = min(int(args.get("limit") or 20), MAX_RESULTS)
        db = self._db()
        deadline = time.monotonic() + QUERY_SECONDS
        with closing(connect_ro(db)) as conn:
            conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 20000)
            sql = ("SELECT d.cid, d.path, snippet(fulltext, 0, '[', ']', ' … ', 16) FROM fulltext "
                   "JOIN docs d ON d.cid = fulltext.rowid WHERE fulltext MATCH ?")
            params: list[object] = [expr]
            if path_filter:
                sql += " AND d.path LIKE ?"
                params.append(f"%{path_filter}%")
            sql += " LIMIT ?"
            params.append(limit)
            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    raise ServiceError("UPSTREAM_TIMEOUT", "Suche zu breit; Begriffe genauer fassen oder path_contains setzen") from exc
                raise validation_error(f"Suchausdruck ungültig: {exc}") from exc
        return {"index": str(db.parent.parent.name), "query": expr, "count": len(rows),
                "results": [{"cid": r[0], "path": r[1], "snippet": r[2]} for r in rows]}

    def text(self, args: dict[str, object]) -> dict[str, object]:
        cid = args.get("cid")
        if not isinstance(cid, int):
            raise validation_error("cid (aus fulltext_search) fehlt")
        with closing(connect_ro(self._db())) as conn:
            row = conn.execute("SELECT d.path, f.body FROM docs d JOIN fulltext f ON f.rowid = d.cid WHERE d.cid = ?", (cid,)).fetchone()
        if not row:
            raise ServiceError("NOT_FOUND", "Eintrag nicht gefunden")
        body = row[1] or ""
        return {"cid": cid, "path": row[0], "length": len(body), "text": body[:MAX_TEXT], "truncated": len(body) > MAX_TEXT}

    def _local(self, indexed: str) -> tuple[Path, str | None]:
        outer, _, inner = indexed.partition(" :: ")
        win = PureWindowsPath(outer.strip())
        letter = (win.drive[:1] or "").upper()
        share = self.drives.get(letter)
        if share is None or not win.drive.endswith(":"):
            raise ServiceError("NOT_AVAILABLE", f"Laufwerk {win.drive or '?'} ist nicht freigegeben (FULLTEXT_DRIVES)")
        rest = [p for p in win.parts[1:] if p not in ("\\", "/")]
        if ".." in rest:
            raise validation_error("Pfad ungültig")
        return share.joinpath(*rest), (inner.strip() or None)

    def copy(self, args: dict[str, object]) -> dict[str, object]:
        cid = args.get("cid")
        if not isinstance(cid, int):
            raise validation_error("cid (aus fulltext_search) fehlt")
        with closing(connect_ro(self._db())) as conn:
            row = conn.execute("SELECT path FROM docs WHERE cid = ?", (cid,)).fetchone()
        if not row:
            raise ServiceError("NOT_FOUND", "Eintrag nicht gefunden")
        source, inner = self._local(str(row[0]))
        name = PureWindowsPath((inner or str(row[0])).replace("/", "\\")).name
        safe = re.sub(r"[^\w.\- ]", "_", name)[-120:] or "datei"
        target = self.output_dir / f"{cid}_{safe}"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        try:
            if inner:
                with zipfile.ZipFile(source) as archive:
                    names = {n.replace("\\", "/"): n for n in archive.namelist()}
                    member = names.get(inner.replace("\\", "/"))
                    if member is None:
                        raise ServiceError("NOT_FOUND", f"{inner} fehlt im ZIP")
                    if archive.getinfo(member).file_size > MAX_COPY_BYTES:
                        raise validation_error("Datei größer als 50 MB")
                    with archive.open(member) as src, open(target, "wb") as dst:
                        dst.write(src.read())
            else:
                if source.stat().st_size > MAX_COPY_BYTES:
                    raise validation_error("Datei größer als 50 MB")
                target.write_bytes(source.read_bytes())
        except OSError as exc:
            target.unlink(missing_ok=True)
            raise ServiceError("NOT_AVAILABLE", f"Datei nicht lesbar: {exc}", retryable=True) from exc
        return {"cid": cid, "indexed_path": row[0], "file": str(target), "bytes": target.stat().st_size,
                "note": "Kopie; das Original bleibt unverändert. Anhängen mit lxbh_attach_receipts."}
