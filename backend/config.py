from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, PositiveInt


class StreamSettings(BaseModel):
    sample_rate_hz: PositiveInt = 1_562_500
    window_ms: int = Field(default=1, ge=1, le=1000)
    cadence_ms: int = Field(default=1, ge=1, le=1000)
    channels_per_scope: int = Field(default=2, ge=1, le=2)
    streaming_mode: bool = True
    trigger_enabled: bool = False
    trigger_threshold_v: float = Field(default=3.2, ge=0.0, le=20.0)
    trigger_direction: Literal["rising", "falling"] = "rising"
    trigger_pre_trigger_pct: int = Field(default=0, ge=0, le=90)
    trigger_auto_ms: int = Field(default=50, ge=10, le=10000)


class DeviceConfig(BaseModel):
    stream_id: int = 1              # slot number 1-5
    stream_name: str = "Stream 1"  # user-assigned name
    signal_type: Literal["CAN", "AUX"] = "CAN"
    serial: str = "AUTO"
    channel: Literal["A", "B"] = "A"
    enabled: bool = True
    driver_kind: Literal["ps2000a", "ps2000"] | None = None


class StorageSettings(BaseModel):
    spool_dir: Path = Path("/data/spool")
    spool_enabled: bool = False
    enable_postgres_upload: bool = False
    postgres_dsn: str = "postgresql://postgres:postgres@postgres:5432/signallogger"
    upload_batch_windows: int = Field(default=100, ge=1, le=10_000)


class GeekomSettings(BaseModel):
    enabled: bool = False
    ingest_url: str = "http://100.113.84.82:8010/ingest"
    post_timeout_s: int = Field(default=10, ge=1, le=60)
    max_queue: int = Field(default=2000, ge=1, le=10000)
    num_upload_workers: int = Field(default=3, ge=1, le=10)
    batch_size: int = Field(default=10, ge=1, le=100)


class AppConfig(BaseModel):
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    mode: Literal["picoscope"] = "picoscope"
    stream: StreamSettings = StreamSettings()
    storage: StorageSettings = StorageSettings()
    geekom: GeekomSettings = GeekomSettings()
    devices: list[DeviceConfig] = Field(default_factory=list)


def load_config(config_path: Path) -> AppConfig:
    if not config_path.exists():
        return AppConfig()

    with config_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    cfg = AppConfig.model_validate(raw)
    cfg.storage.spool_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def save_config(config_path: Path, config: AppConfig) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(config.model_dump(mode="json"), fh, sort_keys=False)
