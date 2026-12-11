"""Own thermostats from KNX group addresses (like an ABB EAE room temperature controller).

Quint reads and writes group addresses through the Home Assistant KNX integration:
  - writing: the knx.send service
  - reading: the knx.event_register service (so telegrams of the group address are decoded and sent
    as knx_event) and knx.read (asks the devices for their value when Quint starts or settings change)
Anything that has no group address can use a Home Assistant entity instead.
"""
from __future__ import annotations

import asyncio
import logging
import re

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

_LOG = logging.getLogger(__name__)

GA_RE = re.compile(r"^(\d{1,2}/\d{1,2}/\d{1,3}|\d{1,2}/\d{1,4})$")
ENT_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
ID_RE = re.compile(r"^[a-z0-9_]{1,24}$")
TYPES = ("bool", "temp", "percent", "humidity", "mode", "u8", "s8", "lux", "power", "ppm", "speed")
XKNX = {"temp": "temperature", "percent": "percent", "humidity": "humidity", "lux": "illuminance", "power": "power", "ppm": "ppm", "speed": "wind_speed_ms"}

# own KNX devices (light, switch, shutter, sensor ...): kind -> {function: (default type, can be written, is followed)}
KD_KINDS = {
    "light": {"sw": ("bool", True, True), "dim": ("percent", True, True)},
    "switch": {"sw": ("bool", True, True)},
    "shutter": {"move": ("bool", True, False), "stop": ("bool", True, False), "pos": ("percent", True, True)},
    "sensor": {"val": ("temp", False, True)},
    "binary": {"st": ("bool", False, True)},
    "button": {"btn": ("bool", True, False)},
    "scene": {"scn": ("u8", True, False)},
}
KD_SENSOR = ("temp", "humidity", "percent", "lux", "power", "ppm", "speed", "u8", "s8")
KD_CLASSES = ("generic", "door", "window", "motion", "presence", "smoke", "water")

# function -> (default type, can be written)
FUNCS = {
    "temp": ("temp", False), "target": ("temp", True), "shift": ("s8", True), "opmode": ("mode", True),
    "onoff": ("bool", True), "hc": ("bool", True), "fan": ("u8", True),
    "m_comfort": ("bool", True), "m_standby": ("bool", True), "m_eco": ("bool", True), "m_frost": ("bool", True),
    "sp_comfort": ("temp", True), "sp_standby": ("temp", True), "sp_eco": ("temp", True), "sp_frost": ("temp", True),
    "hum": ("humidity", False), "valve": ("percent", False), "window": ("bool", False), "presence": ("bool", False),
    "heat_st": ("bool", False), "cool_st": ("bool", False), "outdoor": ("temp", False), "floor": ("temp", False),
    "lock": ("bool", True), "boost": ("bool", True),
}


def is_ga(text) -> bool:
    return bool(GA_RE.match(str(text or "")))


def clean_kt(raw) -> list:
    """Own thermostats: [{id, name, room, s: {function: {w, r, t}}}]; w / r is a group address or an entity id."""
    out = []
    if not isinstance(raw, list):
        return out
    seen = set()
    for t in raw[:20]:
        if not isinstance(t, dict) or not ID_RE.match(str(t.get("id", ""))) or t["id"] in seen:
            continue
        seen.add(t["id"])
        slots = {}
        for fn, sl in (t.get("s") or {}).items() if isinstance(t.get("s"), dict) else []:
            if fn not in FUNCS or not isinstance(sl, dict):
                continue
            row = {}
            for k in ("w", "r"):
                v = str(sl.get(k, "")).strip().lower()
                if is_ga(v) or ENT_RE.match(v):
                    row[k] = v
            if row:
                row["t"] = sl.get("t") if sl.get("t") in TYPES else FUNCS[fn][0]
                slots[fn] = row
        item = {"id": t["id"], "name": str(t.get("name", ""))[:40], "room": str(t.get("room", ""))[:64], "s": slots}
        for k in ("min", "max", "step"):
            try:
                item[k] = float(t[k])
            except (KeyError, TypeError, ValueError):
                pass
        out.append(item)
    return out


KD_MAX = 1000      # own KNX devices that can be saved (an ETS import adds hundreds at a time)
READ_CHUNK = 20    # group addresses asked for their value in one go
READ_PAUSE = 0.6   # seconds between two such requests, so a big project does not flood the bus
SEND_PAUSE = 0.05  # seconds between two writes of a group command (all lights off, all shutters open)
SEND_MAX = 1000    # writes in one group command


def clean_kd(raw) -> list:
    """Own KNX devices: [{id, name, room, kind, home, s: {function: {w, r, t}}, ...}]; w / r are group addresses."""
    out = []
    if not isinstance(raw, list):
        return out
    seen = set()
    for d in raw[:KD_MAX]:
        if not isinstance(d, dict) or not ID_RE.match(str(d.get("id", ""))) or d["id"] in seen or d.get("kind") not in KD_KINDS:
            continue
        seen.add(d["id"])
        kind = d["kind"]
        slots = {}
        for fn, sl in (d.get("s") or {}).items() if isinstance(d.get("s"), dict) else []:
            if fn not in KD_KINDS[kind] or not isinstance(sl, dict):
                continue
            row = {}
            for k in ("w", "r"):
                v = str(sl.get(k, "")).strip().lower()
                if is_ga(v):
                    row[k] = v
            if "w" in row and not KD_KINDS[kind][fn][1]:
                del row["w"]
            if row:
                t = sl.get("t")
                row["t"] = t if (t in KD_SENSOR if kind == "sensor" else t == KD_KINDS[kind][fn][0]) else KD_KINDS[kind][fn][0]
                slots[fn] = row
        item = {"id": d["id"], "name": str(d.get("name", ""))[:40], "room": str(d.get("room", ""))[:64], "kind": kind, "home": d.get("home") is not False, "s": slots}
        if kind == "sensor":
            item["unit"] = str(d.get("unit", ""))[:8]
        if kind == "binary":
            item["cls"] = d.get("cls") if d.get("cls") in KD_CLASSES else "generic"
        if kind == "scene":
            try:
                item["sn"] = max(1, min(64, int(d.get("sn", 1))))
            except (TypeError, ValueError):
                item["sn"] = 1
        out.append(item)
    return out


def watch_map(kt, kd=None) -> dict:
    """Group addresses to follow: {address: type}. A function without a status address follows its write address."""
    out: dict = {}
    for t in kt or []:
        for sl in (t.get("s") or {}).values():
            src = sl.get("r") or sl.get("w")
            if is_ga(src):
                out.setdefault(src, sl.get("t", "bool"))
    for d in kd or []:
        for fn, sl in (d.get("s") or {}).items():
            spec = KD_KINDS.get(d.get("kind"), {}).get(fn)
            src = sl.get("r") or (sl.get("w") if spec and spec[2] else None)
            if is_ga(src):
                out.setdefault(src, sl.get("t", "bool"))
    return out


def decode(t: str, value, data):
    """The value of a telegram: decoded by the KNX integration (value) or the raw bytes (data)."""
    if t in XKNX:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    raw = data
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
    try:
        raw = int(raw)
    except (TypeError, ValueError):
        try:
            raw = int(value)
        except (TypeError, ValueError):
            return None
    if t == "s8" and raw > 127:
        raw -= 256
    return raw


def encode(t: str, value):
    """(payload, type) for knx.send. Raises ValueError for values that do not fit."""
    if t == "bool":
        v = str(value).strip().lower() in ("1", "true", "on", "yes") if not isinstance(value, bool) else value
        return (1 if v else 0), None
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError("Needs a number")
    if t == "temp":
        if not -40 <= n <= 100:
            raise ValueError("Temperature out of range")
        return round(n, 2), XKNX[t]
    if t in ("percent", "humidity"):
        if not 0 <= n <= 100:
            raise ValueError("Needs 0 to 100")
        return round(n, 1), XKNX[t]
    if t in ("lux", "power", "ppm", "speed"):
        return round(n, 2), XKNX[t]
    i = int(n)
    if t == "mode":
        if not 1 <= i <= 4:
            raise ValueError("Mode is 1 (comfort) to 4 (frost protection)")
        return [i], None
    if t == "s8":
        if not -128 <= i <= 127:
            raise ValueError("Needs -128 to 127")
        return [i & 0xFF], None
    if t == "u8":
        if not 0 <= i <= 255:
            raise ValueError("Needs 0 to 255")
        return [i], None
    if t in ("lux", "power", "ppm", "speed"):
        return round(n, 2), XKNX[t]
    raise ValueError("Unknown type")


class QuintKnx:
    def __init__(self, hass: HomeAssistant, store: Store) -> None:
        self._hass = hass
        self._store = store
        self.cache: dict = {}
        self._watch: dict = {}
        self._reader = None
        self._unsub = None
        self._send_lock = asyncio.Lock()
        self._send_tasks: set = set()

    async def async_start(self) -> None:
        self._unsub = self._hass.bus.async_listen("knx_event", self._on_event)
        if self._hass.is_running:
            self._hass.async_create_task(self.async_sync())
        else:
            self._hass.bus.async_listen_once("homeassistant_started", lambda _e: self._hass.async_create_task(self.async_sync()))

    def stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
        for t in list(self._send_tasks):
            t.cancel()

    @property
    def available(self) -> bool:
        return self._hass.services.has_service("knx", "send")

    async def async_sync(self, cfg: dict | None = None) -> None:
        """Follow the group addresses of the own thermostats and ask the devices for their value."""
        cfg = cfg if cfg is not None else (await self._store.async_load() or {})
        self._watch = watch_map(cfg.get("kt"), cfg.get("kd"))
        self.cache = {k: v for k, v in self.cache.items() if k in self._watch}
        if not self._watch or not self._hass.services.has_service("knx", "event_register"):
            return
        by_type: dict = {}
        for ga, t in self._watch.items():
            by_type.setdefault(XKNX.get(t), []).append(ga)
        for xt, gas in by_type.items():
            data: dict = {"address": gas}
            if xt:
                data["type"] = xt
            try:
                await self._hass.services.async_call("knx", "event_register", data, blocking=True)
            except Exception as err:  # the KNX integration may not be ready yet
                _LOG.warning("Quint: could not follow %s: %s", gas, err)
        if self._hass.services.has_service("knx", "read"):
            if self._reader is not None and not self._reader.done():
                self._reader.cancel()
            self._reader = self._hass.async_create_task(self._read_all(list(self._watch)))

    async def _read_all(self, gas: list) -> None:
        """Ask the devices for their value in small batches with a pause, so hundreds of addresses do not flood the KNX bus."""
        for i in range(0, len(gas), READ_CHUNK):
            try:
                await self._hass.services.async_call("knx", "read", {"address": gas[i:i + READ_CHUNK]}, blocking=False)
            except Exception as err:
                _LOG.debug("Quint: knx.read failed: %s", err)
            if i + READ_CHUNK < len(gas):
                await asyncio.sleep(READ_PAUSE)

    @callback
    def _on_event(self, event) -> None:
        d = event.data or {}
        ga = d.get("destination")
        t = self._watch.get(ga)
        if t is None or d.get("telegramtype") not in (None, "GroupValueWrite", "GroupValueResponse"):
            return
        v = decode(t, d.get("value"), d.get("data"))
        if v is not None:
            self.cache[ga] = v

    async def async_send_many(self, items: list) -> dict:
        """Group command: items are (group address, type, value). Every value is checked first; the writes then go out in the
        background one after the other with a short pause, so a project with hundreds of lights does not flood the bus."""
        from homeassistant.exceptions import HomeAssistantError

        if not self.available:
            raise HomeAssistantError("The KNX integration is not running in Home Assistant")
        todo = list(items)[:SEND_MAX]
        for _ga, t, value in todo:
            try:
                encode(t, value)
            except ValueError as err:
                raise HomeAssistantError(str(err)) from err
        task = self._hass.async_create_task(self._send_all(todo))
        self._send_tasks.add(task)
        task.add_done_callback(self._send_tasks.discard)
        return {"ok": True, "sent": len(todo)}

    async def _send_all(self, todo: list) -> None:
        from homeassistant.exceptions import HomeAssistantError

        async with self._send_lock:
            for ga, t, value in todo:
                try:
                    await self.async_send(ga, t, value)
                except HomeAssistantError as err:
                    _LOG.warning("Quint group command: %s could not be written: %s", ga, err)
                await asyncio.sleep(SEND_PAUSE)

    async def async_send(self, ga: str, t: str, value) -> dict:
        from homeassistant.exceptions import HomeAssistantError

        if not self.available:
            raise HomeAssistantError("The KNX integration is not running in Home Assistant")
        try:
            payload, xt = encode(t, value)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        data: dict = {"address": ga, "payload": payload}
        if xt:
            data["type"] = xt
        await self._hass.services.async_call("knx", "send", data, blocking=True)
        if ga in self._watch:
            self.cache[ga] = value if t != "bool" else (1 if payload else 0)
        return {"ok": True}
