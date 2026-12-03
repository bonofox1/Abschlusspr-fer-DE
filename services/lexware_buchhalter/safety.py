"""Shared guard rails for every tool that changes something on the Lexware PC.

* ``LockManager``: one reservation for Lexware at a time, with a waiting queue
  and a time limit. Booking, receipt and import threads ask for it first, so two
  of them never write at the same time. The state lives in a JSON file, so it
  survives restarts and other scripts on the PC can read it.
* ``lexware_running``: Lexware (pcbh32.exe) must be closed before its files
  are changed, otherwise it may overwrite or ignore the change.
* ``Workspace``: backups before each write, a protocol per run (used for undo)
  and the list of folders from which files may be read.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from common.errors import ServiceError, validation_error

RUN_ID = re.compile(r"^[a-z]+_\d{8}_\d{6}_[0-9a-f]{6}$")
MAX_LOCK_MINUTES = 120
DEFAULT_LOCK_MINUTES = 30
QUEUE_STALE_SECONDS = 15 * 60  # a queued caller that stopped asking drops out


def lexware_running() -> bool:
    """True while Lexware buchhaltung (pcbh32.exe) runs in any session."""
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq pcbh32.exe", "/NH"], capture_output=True,
                             text=True, errors="replace", timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return True  # unknown counts as running: better refuse than corrupt
    return "pcbh32.exe" in out.lower()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def new_run_id(kind: str) -> str:
    return f"{kind}_{datetime.now():%Y%m%d_%H%M%S}_{secrets.token_hex(3)}"


@dataclass(slots=True)
class LockManager:
    state_file: Path
    clock: Callable[[], float] = time.time
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _load(self) -> dict[str, object]:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        holder = data.get("holder") if isinstance(data.get("holder"), dict) else None
        queue = [q for q in data.get("queue", []) if isinstance(q, dict)] if isinstance(data.get("queue"), list) else []
        now = self.clock()
        if holder and float(holder.get("expires", 0)) <= now:
            holder = None
        queue = [q for q in queue if now - float(q.get("seen", 0)) < QUEUE_STALE_SECONDS]
        return {"holder": holder, "queue": queue}

    def _save(self, state: dict[str, object]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_file)

    @staticmethod
    def _public(entry: dict[str, object] | None) -> dict[str, object] | None:
        if not entry:
            return None
        out = {k: entry[k] for k in ("name", "purpose") if k in entry}
        for key in ("since", "expires", "enqueued"):
            if key in entry:
                out[key] = datetime.fromtimestamp(float(entry[key])).isoformat(timespec="seconds")
        return out

    def acquire(self, args: dict[str, object]) -> dict[str, object]:
        name = str(args.get("name") or "").strip()
        purpose = str(args.get("purpose") or "").strip()
        if not 2 <= len(name) <= 60 or len(purpose) > 200:
            raise validation_error("name (2-60 Zeichen) ist Pflicht, purpose höchstens 200 Zeichen")
        minutes = args.get("minutes", DEFAULT_LOCK_MINUTES)
        if not isinstance(minutes, int) or not 1 <= minutes <= MAX_LOCK_MINUTES:
            raise validation_error(f"minutes muss 1..{MAX_LOCK_MINUTES} sein")
        with self._lock:
            state = self._load()
            now = self.clock()
            holder = state["holder"]
            queue: list[dict[str, object]] = state["queue"]  # type: ignore[assignment]
            if holder and holder.get("name") == name:
                holder["expires"] = now + minutes * 60
                holder["purpose"] = purpose or holder.get("purpose", "")
                self._save(state)
                return {"granted": True, "token": holder["token"], "holder": self._public(holder), "extended": True}
            if not holder and (not queue or queue[0].get("name") == name):
                queue = [q for q in queue if q.get("name") != name]
                holder = {"token": secrets.token_urlsafe(16), "name": name, "purpose": purpose,
                          "since": now, "expires": now + minutes * 60}
                state.update(holder=holder, queue=queue)
                self._save(state)
                return {"granted": True, "token": holder["token"], "holder": self._public(holder),
                        "note": "Reservierung gilt bis 'expires'. Danach verfällt sie automatisch. Mit lxbh_lock_release freigeben."}
            entry = next((q for q in queue if q.get("name") == name), None)
            if entry is None:
                entry = {"name": name, "purpose": purpose, "enqueued": now}
                queue.append(entry)
            entry["seen"] = now
            state.update(queue=queue)
            self._save(state)
            return {"granted": False, "position": queue.index(entry) + 1, "holder": self._public(holder),
                    "queue": [self._public(q) for q in queue],
                    "note": "Lexware ist reserviert. Du stehst in der Warteschlange. In 1-2 Minuten erneut lxbh_lock_acquire aufrufen; "
                            "wer länger als 15 Minuten nicht nachfragt, fällt heraus."}

    def release(self, args: dict[str, object]) -> dict[str, object]:
        token = str(args.get("token") or "")
        with self._lock:
            state = self._load()
            holder = state["holder"]
            if not holder or holder.get("token") != token:
                return {"released": False, "note": "Diese Reservierung besteht nicht (mehr)."}
            state["holder"] = None
            self._save(state)
            return {"released": True}

    def status(self, _: dict[str, object] | None = None) -> dict[str, object]:
        with self._lock:
            state = self._load()
        return {"holder": self._public(state["holder"]),  # type: ignore[arg-type]
                "queue": [self._public(q) for q in state["queue"]],  # type: ignore[union-attr]
                "lexware_running": lexware_running()}

    def check(self, token: object) -> str:
        """Raises unless ``token`` holds the reservation. Returns the holder name."""
        with self._lock:
            state = self._load()
        holder = state["holder"]
        if not holder:
            raise ServiceError("LOCK_REQUIRED", "Erst Lexware reservieren: lxbh_lock_acquire, dann lock_token mitgeben.")
        if holder.get("token") != token:
            raise ServiceError("LOCKED", f"Lexware ist reserviert von {holder.get('name')} "
                                         f"bis {self._public(holder)['expires']}.")  # type: ignore[index]
        return str(holder.get("name"))


@dataclass(slots=True)
class Workspace:
    backup_dir: Path
    protocol_dir: Path
    roots: tuple[Path, ...]
    running: Callable[[], bool] = lexware_running

    @classmethod
    def from_env(cls) -> "Workspace":
        home = Path.home()
        backup = Path(os.getenv("LXBH_BACKUP_DIR", str(home / "Documents" / "Claude-Sicherung" / "Connector")))
        protocol = Path(os.getenv("LXBH_PROTOCOL_DIR", str(home / "Documents" / "Claude-Pruefung" / "Connector-Protokolle")))
        default_roots = [home / "Documents", home / "Downloads", home / "Desktop", Path(r"C:\Users\Public")]
        raw = os.getenv("LXBH_FILE_ROOTS")
        roots = [Path(p) for p in raw.split(";") if p.strip()] if raw else default_roots
        return cls(backup, protocol, tuple(roots))

    def allowed_file(self, value: object, *, must_exist: bool = True) -> Path:
        if not isinstance(value, str) or not value.strip() or len(value) > 400:
            raise validation_error("Dateipfad fehlt oder ist zu lang")
        path = Path(value.strip())
        if not path.is_absolute():
            raise validation_error("Dateipfad muss absolut sein")
        resolved = path.resolve()
        if not any(_inside(resolved, root) for root in self.roots):
            raise validation_error("Datei liegt außerhalb der freigegebenen Ordner: " + "; ".join(str(r) for r in self.roots))
        if must_exist and not resolved.is_file():
            raise validation_error(f"Datei nicht gefunden: {path}")
        return resolved

    def require_closed(self) -> None:
        if self.running():
            raise ServiceError("LEXWARE_OPEN", "Lexware läuft (pcbh32.exe). Bitte Lexware schließen und erneut versuchen.")

    def backup(self, run_id: str, files: list[tuple[Path, str]]) -> dict[str, object]:
        """Copies each existing file (plus SQLite side files) to backup_dir/run_id/<label>."""
        target = self.backup_dir / run_id
        manifest = []
        for source, label in files:
            for candidate in (source, Path(str(source) + "-journal"), Path(str(source) + "-wal")):
                if candidate.is_file():
                    dest = target / label / candidate.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(candidate, dest)
                    manifest.append({"source": str(candidate), "backup": str(dest), "sha256": sha256_file(dest)})
        target.mkdir(parents=True, exist_ok=True)
        (target / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        return {"folder": str(target), "files": manifest}

    def write_protocol(self, run_id: str, data: dict[str, object]) -> Path:
        self.protocol_dir.mkdir(parents=True, exist_ok=True)
        path = self.protocol_dir / f"{run_id}.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        return path

    def read_protocol(self, run_id: object, kind: str) -> dict[str, object]:
        if not isinstance(run_id, str) or not RUN_ID.match(run_id) or not run_id.startswith(kind + "_"):
            raise validation_error("run_id ist ungültig")
        path = self.protocol_dir / f"{run_id}.json"
        if not path.is_file():
            raise ServiceError("NOT_FOUND", "Protokoll nicht gefunden")
        return json.loads(path.read_text(encoding="utf-8"))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve())
        return True
    except ValueError:
        return False
