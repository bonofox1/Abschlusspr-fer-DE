"""Switch the HPVR screen to Full HD while Claude controls it, and back.

Uses ChangeDisplaySettingsExW without CDS_UPDATEREGISTRY, so the change is
temporary: it ends with ``restore``, at logoff or at a reboot. The resolution
before the first switch is saved to a small JSON file so ``restore`` can put it
back exactly. Nothing changes without ``confirm=true``.
"""
from __future__ import annotations

import ctypes
import json
import os
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from common.errors import ServiceError

ENUM_CURRENT_SETTINGS = 0xFFFFFFFF
DM_BITSPERPEL, DM_PELSWIDTH, DM_PELSHEIGHT, DM_DISPLAYFREQUENCY = 0x40000, 0x80000, 0x100000, 0x400000
CDS_TEST = 0x2
RESULTS = {0: "ok", 1: "Neustart nötig", -1: "fehlgeschlagen", -2: "Auflösung nicht unterstützt",
           -3: "Registry nicht schreibbar", -4: "ungültige Flags", -5: "ungültige Parameter", -6: "Grafiktreiber lehnt ab"}


class DEVMODEW(ctypes.Structure):
    _fields_ = [("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD), ("dmDriverVersion", wintypes.WORD),
                ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD), ("dmFields", wintypes.DWORD),
                ("dmPositionX", wintypes.LONG), ("dmPositionY", wintypes.LONG), ("dmDisplayOrientation", wintypes.DWORD),
                ("dmDisplayFixedOutput", wintypes.DWORD), ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short),
                ("dmYResolution", ctypes.c_short), ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
                ("dmFormName", wintypes.WCHAR * 32), ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD),
                ("dmPelsWidth", wintypes.DWORD), ("dmPelsHeight", wintypes.DWORD), ("dmDisplayFlags", wintypes.DWORD),
                ("dmDisplayFrequency", wintypes.DWORD), ("dmICMMethod", wintypes.DWORD), ("dmICMIntent", wintypes.DWORD),
                ("dmMediaType", wintypes.DWORD), ("dmDitherType", wintypes.DWORD), ("dmReserved1", wintypes.DWORD),
                ("dmReserved2", wintypes.DWORD), ("dmPanningWidth", wintypes.DWORD), ("dmPanningHeight", wintypes.DWORD)]


class WinDisplay:
    """Thin ctypes wrapper; replaced by a fake in tests."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise ServiceError("NOT_AVAILABLE", "Bildschirmsteuerung gibt es nur auf dem Windows-PC")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)

    def _mode(self, index: int) -> DEVMODEW | None:
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        return dm if self.user32.EnumDisplaySettingsW(None, wintypes.DWORD(index), ctypes.byref(dm)) else None

    def current(self) -> dict[str, int]:
        dm = self._mode(ENUM_CURRENT_SETTINGS)
        if dm is None:
            raise ServiceError("NOT_AVAILABLE", "Keine Anzeige in dieser Sitzung (Dienst läuft nicht am Bildschirm)")
        return {"width": dm.dmPelsWidth, "height": dm.dmPelsHeight, "bits": dm.dmBitsPerPel, "hz": dm.dmDisplayFrequency}

    def modes(self) -> list[dict[str, int]]:
        seen, out, i = set(), [], 0
        while (dm := self._mode(i)) is not None and i < 2000:
            key = (dm.dmPelsWidth, dm.dmPelsHeight)
            if key not in seen:
                seen.add(key)
                out.append({"width": dm.dmPelsWidth, "height": dm.dmPelsHeight})
            i += 1
        return out

    def apply(self, mode: dict[str, int], test: bool) -> int:
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        dm.dmPelsWidth, dm.dmPelsHeight = mode["width"], mode["height"]
        dm.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT
        if mode.get("bits"):
            dm.dmBitsPerPel, dm.dmFields = mode["bits"], dm.dmFields | DM_BITSPERPEL
        if mode.get("hz"):
            dm.dmDisplayFrequency, dm.dmFields = mode["hz"], dm.dmFields | DM_DISPLAYFREQUENCY
        return int(self.user32.ChangeDisplaySettingsExW(None, ctypes.byref(dm), None, CDS_TEST if test else 0, None))


@dataclass(slots=True)
class DisplayControl:
    state_file: Path
    backend_factory: object = WinDisplay

    def _backend(self):  # type: ignore[no-untyped-def]
        return self.backend_factory()  # type: ignore[operator]

    def _saved(self) -> dict[str, int] | None:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and data.get("width") else None
        except (OSError, ValueError):
            return None

    def status(self, _: dict[str, object] | None = None) -> dict[str, object]:
        backend = self._backend()
        modes = backend.modes()
        return {"current": backend.current(), "full_hd_available": {"width": 1920, "height": 1080} in modes,
                "saved_original": self._saved(), "modes": modes[-12:]}

    def set_full_hd(self, args: dict[str, object]) -> dict[str, object]:
        backend = self._backend()
        current = backend.current()
        target = {"width": 1920, "height": 1080}
        if current["width"] == 1920 and current["height"] == 1080:
            return {"changed": False, "current": current, "note": "Schon Full HD."}
        test = backend.apply(target, True)
        if test != 0:
            raise ServiceError("NOT_SUPPORTED", f"Full HD geht hier nicht: {RESULTS.get(test, test)}")
        if args.get("confirm") is not True:
            return {"changed": False, "current": current, "would_set": target,
                    "note": "Trockenlauf. Vorher Dirk Bescheid geben, dann mit confirm=true umstellen; zurück mit display_restore."}
        if self._saved() is None:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps(current), encoding="utf-8")
        code = backend.apply(target, False)
        if code != 0:
            raise ServiceError("UPSTREAM_ERROR", f"Umstellen fehlgeschlagen: {RESULTS.get(code, code)}")
        return {"changed": True, "before": current, "now": backend.current(),
                "note": "Vorübergehend bis display_restore, Abmeldung oder Neustart."}

    def restore(self, args: dict[str, object]) -> dict[str, object]:
        saved = self._saved()
        if saved is None:
            return {"changed": False, "note": "Keine gespeicherte Auflösung; nichts zu tun."}
        if args.get("confirm") is not True:
            return {"changed": False, "would_set": saved, "note": "Trockenlauf. Mit confirm=true zurückstellen."}
        backend = self._backend()
        code = backend.apply(saved, False)
        if code != 0:
            raise ServiceError("UPSTREAM_ERROR", f"Zurückstellen fehlgeschlagen: {RESULTS.get(code, code)}")
        self.state_file.unlink(missing_ok=True)
        return {"changed": True, "now": backend.current()}

