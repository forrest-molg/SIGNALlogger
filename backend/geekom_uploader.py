"""SIGNALdb uploader.

Compresses and POSTs BusWaveformWindow data to the SIGNALdb ingest endpoint.
Supports CAN and AUX streams — channel A = Ch1, channel B = Ch2.

Wire format (one JSON object per window):
  [
    {
      "time_utc":        "ISO-8601+TZ",
      "stream_id":       1,
      "stream_name":     "Engine CAN",
      "signal_type":     "CAN",
      "n_samples":       1563,
      "samples_ch1_b64": "<base64(lz4(int16 ChA/CAN-H))>",
      "samples_ch2_b64": "<base64(lz4(int16 ChB/CAN-L))>"
    }
  ]
"""
from __future__ import annotations

import base64
import logging
import queue
import threading
from datetime import datetime, timezone

import lz4.frame
import numpy as np
import requests

from models import BusWaveformWindow

logger = logging.getLogger(__name__)

_MAX_ADC = 32767
_RANGE_V = 5.0
_WIRE_SAMPLE_RATE = 1_562_500


def _volts_to_int16(values_v: list[float]) -> np.ndarray:
    arr = np.asarray(values_v, dtype=np.float32)
    return np.round(arr / _RANGE_V * _MAX_ADC).clip(-32768, 32767).astype("<i2")


def _pack_samples(values_v: list[float]) -> str:
    adc = _volts_to_int16(values_v)
    return base64.b64encode(lz4.frame.compress(adc.tobytes())).decode("ascii")


_thread_session = threading.local()


def _get_session() -> requests.Session:
    if not hasattr(_thread_session, "session"):
        s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=4)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        _thread_session.session = s
    return _thread_session.session


def _upload_batch(windows: list[BusWaveformWindow], ingest_url: str, post_timeout_s: int) -> bool:
    payload = []
    for window in windows:
        if not window.can_h_values_v and not window.can_l_values_v:
            continue
        t_utc = datetime.fromtimestamp(window.started_at_us / 1_000_000, tz=timezone.utc)
        n_samples = max(len(window.can_h_values_v), len(window.can_l_values_v))
        payload.append({
            "time_utc":        t_utc.isoformat(),
            "stream_id":       window.stream_id,
            "stream_name":     window.stream_name,
            "signal_type":     window.signal_type,
            "n_samples":       n_samples,
            "samples_ch1_b64": _pack_samples(window.can_h_values_v) if window.can_h_values_v else "",
            "samples_ch2_b64": _pack_samples(window.can_l_values_v) if window.can_l_values_v else "",
        })
    if not payload:
        return True
    try:
        session = _get_session()
        resp = session.post(ingest_url, json=payload, timeout=post_timeout_s)
        resp.raise_for_status()
        logger.debug("Upload OK n=%d inserted=%s", len(payload), resp.json().get("inserted"))
        return True
    except requests.RequestException as exc:
        logger.warning("Upload failed n=%d — %s", len(payload), exc)
        return False


class GeekomAsyncUploader:
    def __init__(self, ingest_url: str, post_timeout_s: int, max_queue: int,
                 num_workers: int = 3, batch_size: int = 10) -> None:
        self._ingest_url = ingest_url
        self._post_timeout_s = post_timeout_s
        self._num_workers = num_workers
        self._batch_size = batch_size
        self._q: queue.Queue[BusWaveformWindow | None] = queue.Queue(maxsize=max_queue)
        self._threads: list[threading.Thread] = [
            threading.Thread(target=self._worker, name=f"signal-uploader-{i}", daemon=True)
            for i in range(num_workers)
        ]

    def start(self) -> None:
        for t in self._threads:
            t.start()
        logger.info("Uploader started url=%s workers=%d", self._ingest_url, self._num_workers)

    def stop(self) -> None:
        for _ in self._threads:
            self._q.put(None)
        for t in self._threads:
            t.join(timeout=15)
        logger.info("Uploader stopped")

    def enqueue(self, window: BusWaveformWindow) -> None:
        try:
            self._q.put_nowait(window)
        except queue.Full:
            logger.warning("Upload queue full — window dropped stream=%s", window.stream_name)

    def _worker(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                break
            batch = [item]
            for _ in range(self._batch_size - 1):
                try:
                    extra = self._q.get_nowait()
                    if extra is None:
                        self._q.put(None)
                        break
                    batch.append(extra)
                except queue.Empty:
                    break
            _upload_batch(batch, self._ingest_url, self._post_timeout_s)
