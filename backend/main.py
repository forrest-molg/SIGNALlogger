from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from capture_service import CaptureService
from config import AppConfig, DeviceConfig, load_config, save_config
from diagnostics import run_pico_diagnostics
from models import ConfigUpdateRequest, StartCaptureRequest

LOG_LEVEL = os.getenv("SIGNALLOGGER_LOG_LEVEL", "DEBUG").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

APP_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = APP_ROOT.parent
CONFIG_PATH = PROJECT_ROOT / "config" / "default.yaml"
FRONTEND_DIST_DIR = PROJECT_ROOT / "frontend" / "dist"
FRONTEND_DIST_ASSETS_DIR = FRONTEND_DIST_DIR / "assets"

# ── Wizard state ────────────────────────────────────────────────────────────

@dataclass
class WizardScope:
    slot: int           # 1-N
    serial: str
    stream_name: str
    signal_type: str    # "CAN" or "AUX"


@dataclass
class WizardState:
    step: str = "IDLE"          # IDLE | SCANNING | FOUND | CONFIGURED
    found_serials: list = field(default_factory=list)   # serials from last scan
    scopes: list = field(default_factory=list)          # list[WizardScope] after configure


wizard = WizardState()


# ── Hardware enumeration ────────────────────────────────────────────────────

_MAX_BUSES = 5


def _has_pico_connected() -> bool:
    """Fast sysfs check — no driver calls, no sleep. Returns True if any
    PicoTech USB device (vendor 0ce9) is currently attached."""
    sys_usb = Path("/sys/bus/usb/devices")
    try:
        for dev in sys_usb.iterdir():
            vf = dev / "idVendor"
            if vf.exists() and vf.read_text(encoding="utf-8").strip().lower() == "0ce9":
                return True
    except Exception:
        pass
    return False


def _enumerate_serials() -> list[str]:
    """Return sorted list of all currently attached PicoScope S/Ns.

    Tries ps2000a enumerate first (returns serials without opening units).
    Falls back to ps2000 legacy: opens handles one-by-one via a timed polling
    loop so multiple scopes loading firmware at different rates are all captured.
    """
    import time as _time

    detected: list[str] = []

    # --- ps2000a enumerate (preferred — no open/close needed) ---
    try:
        from picosdk.ps2000a import ps2000a as ps  # type: ignore
        count = ctypes.c_int16(0)
        serials_len = ctypes.c_int16(1024)
        serials_buf = ctypes.create_string_buffer(1024)
        status = int(ps.ps2000aEnumerateUnits(ctypes.byref(count), serials_buf, ctypes.byref(serials_len)))
        if status == 0 and int(count.value) > 0:
            raw = serials_buf.value.decode("utf-8", errors="ignore")
            detected = sorted(s.strip() for s in raw.split(",") if s.strip())
            logger.info("ps2000a enumeration: %d scope(s): %s", len(detected), detected)
            return detected
    except Exception as exc:
        logger.debug("ps2000a enumeration unavailable: %s", exc)

    # --- ps2000 legacy fallback ---
    sys_usb = Path("/sys/bus/usb/devices")
    pico_count = 0
    try:
        for dev in sys_usb.iterdir():
            vf = dev / "idVendor"
            if vf.exists() and vf.read_text(encoding="utf-8").strip().lower() == "0ce9":
                pico_count += 1
    except Exception:
        pass

    if pico_count == 0:
        return []

    target = min(pico_count, _MAX_BUSES)
    logger.debug("ps2000 legacy probe: sysfs=%d scope(s) target=%d", pico_count, target)

    try:
        from picosdk.ps2000 import ps2000 as ps_legacy  # type: ignore

        import concurrent.futures as _cf
        import threading as _threading

        def _open_unit_timed() -> int:
            """Call ps2000_open_unit() with a 5-second hard timeout.
            Returns the handle value, or -1 if the USB layer hung."""
            result: list[int] = [0]
            ev = _threading.Event()
            def _call():
                result[0] = int(ps_legacy.ps2000_open_unit())
                ev.set()
            t = _threading.Thread(target=_call, daemon=True)
            t.start()
            if ev.wait(timeout=5.0):
                return result[0]
            logger.warning("ps2000_open_unit blocked for >5s — USB may be hung")
            return -1  # thread still running as daemon; will finish or die with process

        handles: list[tuple[ctypes.c_int16, str]] = []
        # Timed polling loop: keep calling ps2000_open_unit() until we have
        # 'target' handles or the deadline expires.  This handles multiple
        # scopes loading firmware at different rates without any fixed sleep
        # and without breaking early when one scope isn't ready yet.
        deadline = _time.monotonic() + 8.0
        poll_s = 0.25  # start polling every 250 ms, back off to 1 s max

        while len(handles) < target and _time.monotonic() < deadline:
            hv = _open_unit_timed()
            if hv == -1:
                logger.warning("ps2000_open_unit timed out — aborting probe loop")
                break
            if hv > 0:
                h = ctypes.c_int16(hv)
                sb = ctypes.create_string_buffer(128)
                ps_legacy.ps2000_get_unit_info(h, sb, ctypes.c_int16(128), ctypes.c_int16(4))
                serial = sb.value.decode("utf-8", errors="ignore").strip() or f"PS2000-{len(handles)+1:03d}"
                handles.append((h, serial))
                logger.debug("ps2000 opened handle=%d serial=%s (%d/%d)",
                             hv, serial, len(handles), target)
                poll_s = 0.25  # reset back-off after a successful open
            else:
                logger.debug("ps2000_open_unit=0 — have %d/%d, retrying in %.2fs",
                             len(handles), target, poll_s)
                _time.sleep(poll_s)
                poll_s = min(poll_s * 1.5, 1.0)

        for h, _ in handles:
            ps_legacy.ps2000_close_unit(h)

        detected = sorted(serial for _, serial in handles)
        if len(detected) < target:
            logger.warning("ps2000: found %d/%d scope(s) within timeout: %s",
                           len(detected), target, detected)
        else:
            logger.info("ps2000 enumeration: %d scope(s): %s", len(detected), detected)

    except Exception as exc:
        logger.warning("ps2000 fallback failed: %s", exc)

    return detected


def _build_devices_from_wizard() -> list[DeviceConfig]:
    """Build config.devices from wizard.scopes (2 DeviceConfig entries per scope)."""
    devices: list[DeviceConfig] = []
    for scope in wizard.scopes:
        devices.append(DeviceConfig(
            stream_id=scope.slot, stream_name=scope.stream_name,
            signal_type=scope.signal_type, serial=scope.serial, channel="A", enabled=True,
        ))
        devices.append(DeviceConfig(
            stream_id=scope.slot, stream_name=scope.stream_name,
            signal_type=scope.signal_type, serial=scope.serial, channel="B", enabled=True,
        ))
    return devices


# ── App startup ─────────────────────────────────────────────────────────────

config: AppConfig = load_config(CONFIG_PATH)
capture_service = CaptureService(config)

logger.info("SIGNALlogger API initializing")


@asynccontextmanager
async def _lifespan(app_: FastAPI):
    logger.info("SIGNALlogger API ready — log level %s", LOG_LEVEL)
    yield


app = FastAPI(title="SIGNALlogger API", version="0.1.0", lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)

if FRONTEND_DIST_ASSETS_DIR.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST_ASSETS_DIR), name="assets")


# ── Static / health ──────────────────────────────────────────────────────────

@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/")
def ui() -> FileResponse:
    index_file = FRONTEND_DIST_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="GUI not found. Build frontend first.")
    return FileResponse(index_file)


# ── Config ────────────────────────────────────────────────────────────────────

@app.get("/api/config")
def get_config() -> dict:
    return config.model_dump(mode="json")


@app.post("/api/config")
def update_config(update: ConfigUpdateRequest) -> dict:
    if capture_service.runtime_status().running:
        raise HTTPException(status_code=409, detail="Stop capture before updating config")
    if update.sample_rate_hz is not None:
        config.stream.sample_rate_hz = update.sample_rate_hz
    if update.window_ms is not None:
        config.stream.window_ms = update.window_ms
    if update.cadence_ms is not None:
        config.stream.cadence_ms = update.cadence_ms
    save_config(CONFIG_PATH, config)
    return config.model_dump(mode="json")


# ── Capture control ──────────────────────────────────────────────────────────

@app.post("/api/capture/start")
async def start_capture(request: StartCaptureRequest) -> dict:
    if wizard.step != "CONFIGURED":
        raise HTTPException(status_code=409,
                            detail="Complete setup wizard before starting capture")
    status = await capture_service.start(request)
    return status.model_dump(mode="json")


@app.post("/api/capture/stop")
async def stop_capture() -> dict:
    status = await capture_service.stop()
    return status.model_dump(mode="json")


@app.post("/api/capture/snapshot")
async def capture_snapshot() -> dict:
    try:
        snapshot = await capture_service.capture_snapshot()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return snapshot.model_dump(mode="json")


@app.get("/api/status")
def status() -> dict:
    runtime = capture_service.runtime_status().model_dump(mode="json")
    runtime["storage_queue"] = capture_service.queue_size()
    runtime["wizard_step"] = wizard.step
    runtime["wizard_found_serials"] = wizard.found_serials
    runtime["wizard_scopes"] = [
        {"slot": s.slot, "serial": s.serial,
         "stream_name": s.stream_name, "signal_type": s.signal_type}
        for s in wizard.scopes
    ]
    return runtime


# ── Wizard endpoints ─────────────────────────────────────────────────────────

def _wizard_scope_payload() -> list[dict]:
    return [
        {"slot": s.slot, "serial": s.serial,
         "stream_name": s.stream_name, "signal_type": s.signal_type}
        for s in wizard.scopes
    ]


@app.get("/api/wizard/state")
def wizard_state() -> dict:
    """Return current wizard state. Auto-resets if scopes are gone and capture is stopped."""
    if wizard.scopes and not capture_service._running and not _has_pico_connected():
        logger.info("Wizard: PicoScope disconnected — auto-resetting wizard")
        wizard.step = "IDLE"
        wizard.found_serials.clear()
        wizard.scopes.clear()
        config.devices.clear()
        capture_service.reinit_devices()
    return {
        "step": wizard.step,
        "found_serials": wizard.found_serials,
        "scopes": _wizard_scope_payload(),
    }


@app.post("/api/wizard/scan")
async def wizard_scan() -> dict:
    """Scan USB for all connected PicoScopes and return their serial numbers."""
    if capture_service.runtime_status().running:
        raise HTTPException(status_code=409, detail="Stop capture before rescanning")

    wizard.step = "SCANNING"
    wizard.found_serials.clear()

    try:
        serials = await asyncio.wait_for(
            asyncio.to_thread(_enumerate_serials),
            timeout=12.0,
        )
    except asyncio.TimeoutError:
        wizard.step = "IDLE"
        raise HTTPException(
            status_code=504,
            detail="Scope scan timed out (12 s). Unplug and replug scopes, then try again.",
        )
    except Exception as exc:
        wizard.step = "IDLE"
        raise HTTPException(status_code=500, detail=f"Hardware scan failed: {exc}")

    wizard.found_serials = serials
    wizard.step = "FOUND" if serials else "IDLE"
    logger.info("Wizard scan: found %d scope(s): %s", len(serials), serials)
    return {
        "step": wizard.step,
        "found_serials": serials,
        "count": len(serials),
    }


class ScopeAssignment(BaseModel):
    serial: str
    stream_name: str
    signal_type: Literal["CAN", "AUX"]


@app.post("/api/wizard/configure")
def wizard_configure(assignments: list[ScopeAssignment]) -> dict:
    """Accept name+type assignments for all found scopes and finalize config."""
    if wizard.step not in ("FOUND",):
        raise HTTPException(
            status_code=409,
            detail="Run /api/wizard/scan first before configuring.",
        )
    if not assignments:
        raise HTTPException(status_code=422, detail="At least one scope assignment required.")
    for a in assignments:
        name = a.stream_name.strip()
        if not name or len(name) > 48:
            raise HTTPException(
                status_code=422,
                detail=f"stream_name for {a.serial!r} must be 1–48 characters",
            )
        if a.serial not in wizard.found_serials:
            raise HTTPException(
                status_code=422,
                detail=f"Serial {a.serial!r} was not found in the last scan.",
            )

    if capture_service.runtime_status().running:
        raise HTTPException(status_code=409, detail="Stop capture before reconfiguring")

    wizard.scopes = [
        WizardScope(slot=i + 1, serial=a.serial,
                    stream_name=a.stream_name.strip(), signal_type=a.signal_type)
        for i, a in enumerate(assignments)
    ]
    config.devices = _build_devices_from_wizard()
    config.geekom.enabled = True
    capture_service.reinit_devices()
    wizard.step = "CONFIGURED"

    logger.info("Wizard: configured %d scope(s): %s",
                len(wizard.scopes), [(s.serial, s.stream_name) for s in wizard.scopes])
    return {"step": "CONFIGURED", "scopes": _wizard_scope_payload()}


@app.post("/api/wizard/reset")
def wizard_reset() -> dict:
    """Reset wizard to IDLE — capture must be stopped first."""
    if capture_service.runtime_status().running:
        raise HTTPException(status_code=409, detail="Stop capture before reconfiguring")
    wizard.step = "IDLE"
    wizard.found_serials.clear()
    wizard.scopes.clear()
    config.devices.clear()
    capture_service.reinit_devices()
    logger.info("Wizard: reset to IDLE")
    return {"step": "IDLE"}


# ── Device rescan ────────────────────────────────────────────────────────────

@app.post("/api/devices/rescan")
async def rescan_devices() -> dict:
    if capture_service.runtime_status().running:
        raise HTTPException(status_code=409, detail="Stop capture before rescanning")
    return {"message": "Use the wizard to reconfigure scopes. Call /api/wizard/reset first."}


# ── Diagnostics ───────────────────────────────────────────────────────────────

@app.get("/api/diagnostics/pico")
async def pico_diagnostics() -> dict:
    return await asyncio.to_thread(run_pico_diagnostics, False)


@app.get("/api/diagnostics/pico/deep")
async def pico_diagnostics_deep() -> dict:
    return await asyncio.to_thread(run_pico_diagnostics, True)


# ── DB connection test ────────────────────────────────────────────────────────

@app.get("/api/geekom/test")
async def test_geekom_connection() -> dict:
    import urllib.error
    import urllib.request
    base_url = config.geekom.ingest_url.rstrip("/").rsplit("/ingest", 1)[0]
    health_url = f"{base_url}/health"
    start = time.monotonic()
    http_status: int | None = None
    error_detail: str | None = None
    try:
        req = urllib.request.Request(health_url, method="GET")
        with urllib.request.urlopen(req, timeout=config.geekom.post_timeout_s) as resp:
            http_status = resp.status
    except urllib.error.HTTPError as exc:
        http_status = exc.code
    except Exception as exc:
        error_detail = str(exc)
    latency_ms = round((time.monotonic() - start) * 1000, 1)
    ok = http_status is not None and http_status < 500
    return {
        "ok": ok, "http_status": http_status, "latency_ms": latency_ms,
        "error": error_detail, "ingest_url": config.geekom.ingest_url,
        "geekom_enabled": config.geekom.enabled, "health_url": health_url,
    }
