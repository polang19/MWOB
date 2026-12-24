"""Runtime configuration (CLI flags + optional JSON file)."""

from __future__ import annotations

import json
import os
import socket
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .relay import Relay

DEFAULT_PORT = 45870


def default_machine_id() -> str:
    """A stable, human friendly id: hostname (the arrangement keys on it)."""
    base = socket.gethostname().strip() or "pc"
    return base.lower().replace(" ", "-")


def _state_dir() -> Path:
    appdata = os.environ.get("LOCALAPPDATA") or str(Path.home())
    d = Path(appdata) / "mwob"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_or_create_fallback_id() -> str:
    """Only used when two instances share one hostname (tests, demos)."""
    p = _state_dir() / "instance-id"
    if p.exists():
        return p.read_text(encoding="utf-8").strip()
    value = f"{default_machine_id()}-{uuid.uuid4().hex[:6]}"
    p.write_text(value, encoding="utf-8")
    return value


@dataclass
class Config:
    machine_id: str = field(default_factory=default_machine_id)
    name: str = ""
    port: int = DEFAULT_PORT
    bind: str = "0.0.0.0"
    key: str = ""
    peers: list[tuple[str, int]] = field(default_factory=list)
    positions: dict[str, tuple[int, int]] = field(default_factory=dict)
    local_policy: str = "reclaim"
    speed: float = 1.0
    speed_mode: str = "pixels"
    clipboard: bool = True
    discover: bool = False
    verbose: bool = False
    connect_timeout: float = 5.0
    relay: Relay | None = None

    def __post_init__(self) -> None:
        if not self.name:
            self.name = self.machine_id

    @classmethod
    def from_file(cls, path: str, **overrides) -> "Config":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        peers = []
        for item in data.get("peers", []):
            if isinstance(item, str):
                host, _, port = item.partition(":")
                peers.append((host, int(port or DEFAULT_PORT)))
            else:
                peers.append((str(item["host"]), int(item.get("port", DEFAULT_PORT))))
        positions = {
            str(k): (int(v[0]), int(v[1])) for k, v in (data.get("positions") or {}).items()
        }
        known = set(cls.__dataclass_fields__)
        cfg = cls(
            machine_id=str(data.get("machine_id") or default_machine_id()),
            name=str(data.get("name") or ""),
            port=int(data.get("port", DEFAULT_PORT)),
            bind=str(data.get("bind", "0.0.0.0")),
            key=str(data.get("key", "")),
            peers=peers,
            relay=Relay.parse(data["relay"], os.getenv("MWOB_ROOM", ""), bool(data.get("rpc")))
            if data.get("relay") else None,
            positions=positions,
            local_policy=str(data.get("local_policy", "reclaim")),
            speed=float(data.get("speed", 1.0)),
            speed_mode=str(data.get("speed_mode", "pixels")),
            clipboard=bool(data.get("clipboard", True)),
            discover=bool(data.get("discover", False)),
            verbose=bool(data.get("verbose", False)),
        )
        for k, v in overrides.items():
            if v is not None and k in known:
                setattr(cfg, k, v)
        return cfg
