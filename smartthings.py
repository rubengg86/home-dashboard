"""Samsung laundry (washer / dryer) status via the SmartThings cloud API.

Samsung appliances have no local API, so this polls https://api.smartthings.com.
Auth is pluggable (see smartthings_auth.py): OAuth with automatic refresh (recommended), or a
24 h personal access token from .env.

Energy: powerConsumptionReport carries a lifetime Wh counter; each poll banks the growth
since the previous one into hourly/daily buckets kept on disk, for the electricity chart.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from smartthings_auth import NeedsLogin, OAuth, PatAuth

log = logging.getLogger("tapo.smartthings")
API = "https://api.smartthings.com/v1"

WASHER_CAPS = {"washerOperatingState", "samsungce.washerOperatingState"}
DRYER_CAPS = {"dryerOperatingState", "samsungce.dryerOperatingState"}

Emit = Callable[[dict], Awaitable[None]]


def _val(status: dict, cap: str, attr: str) -> Any:
    return ((status.get(cap) or {}).get(attr) or {}).get("value")


def _parse_time(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _pretty(s: Any) -> str | None:
    if not s or not isinstance(s, str):
        return None
    out = "".join(" " + c.lower() if c.isupper() else c for c in s).strip()
    return out[:1].upper() + out[1:]


class Appliance:
    def __init__(self, device: dict) -> None:
        self.id = device["deviceId"]
        self.location = device.get("locationId")
        self.name = device.get("label") or device.get("name") or self.id
        caps = {c["id"] for comp in device.get("components", []) for c in comp.get("capabilities", [])}
        self.kind = "washer" if caps & WASHER_CAPS else "dryer"
        self.state: dict = {}
        self.prev_machine_state: str | None = None
        self.raw_water: dict | None = None

    def update(self, status: dict) -> dict:
        main = (status.get("components") or {}).get("main") or {}
        k = self.kind  # "washer" / "dryer"
        ce = f"samsungce.{k}OperatingState"
        std = f"{k}OperatingState"

        machine = _val(main, std, "machineState") or _val(main, ce, "operatingState")  # run | pause | stop | ready
        job = _val(main, ce, "jobState") or _val(main, std, f"{k}JobState")
        self.raw_water = wcr = _val(main, "samsungce.waterConsumptionReport", "waterConsumption")
        water = None
        if isinstance(wcr, dict) and isinstance(wcr.get("cumulativeAmount"), (int, float)):
            # Samsung counts milliliters (no unit field; the app renders e.g. 241100 as "241,10 L")
            unit = str(wcr.get("unit") or "").lower()
            water = wcr["cumulativeAmount"] / (1 if unit in ("l", "liter", "litre") else 1000)
        ends_at = _parse_time(_val(main, std, "completionTime"))
        remaining = _val(main, ce, "remainingTime")  # minutes
        progress = _val(main, ce, "progress")         # percent
        power = _val(main, "switch", "switch")
        pcr = _val(main, "powerConsumptionReport", "powerConsumption") or {}

        running = machine in ("run", "pause")
        if running and remaining is None and ends_at:
            remaining = max(0, round((ends_at - dt.datetime.now(dt.timezone.utc)).total_seconds() / 60))
        if running and ends_at is None and isinstance(remaining, (int, float)):
            ends_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=remaining)

        self.state = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "online": True,
            "power": power,                              # on | off
            "machine_state": machine,
            "status": ("Paused" if machine == "pause" else "Running" if machine == "run"
                       else "Off" if power == "off" else "Idle"),
            "phase": _pretty(job) if running or job in ("finish", "finished") else None,
            "remaining_min": remaining if running else None,
            "ends_at": ends_at.isoformat() if running and ends_at else None,
            "progress": progress if running else None,
            "remote_control": _val(main, "remoteControlStatus", "remoteControlEnabled"),
            "power_w": pcr.get("power") if isinstance(pcr, dict) else None,
            "energy_wh": pcr.get("energy") if isinstance(pcr, dict) else None,  # lifetime counter
            "water_l": water,  # lifetime counter too (washers only)
            "updated": dt.datetime.now().isoformat(timespec="seconds"),
        }
        return self.state


class SmartThings:
    def __init__(self, auth: OAuth | PatAuth, poll_seconds: float = 30,
                 device_ids: list[str] | None = None, energy_file: Path | None = None) -> None:
        self.auth = auth
        self._wake = asyncio.Event()
        self.poll_seconds = poll_seconds
        self.device_ids = [d.strip() for d in (device_ids or []) if d.strip()]
        self.appliances: dict[str, Appliance] = {}
        self.error: str | None = None
        self.client = httpx.AsyncClient(base_url=API, timeout=15)
        self.task: asyncio.Task | None = None
        self._on_update: list[Emit] = []
        self._on_event: list[Emit] = []
        self.energy_file = energy_file
        # id -> {name, kind, last_wh, last_at, hourly {"YYYY-MM-DDTHH": kWh}, daily {"YYYY-MM-DD": kWh}}
        self._energy: dict[str, dict] = self._load_energy()
        self._last_save = 0.0
        self._backfill_tries: dict[str, int] = {}  # id -> attempts left (0 = done or given up)
        self._water_logged: set[str] = set()

    def on_update(self, fn: Emit) -> None:
        self._on_update.append(fn)

    def on_event(self, fn: Emit) -> None:
        self._on_event.append(fn)

    def snapshot(self) -> dict:
        apps = []
        for a in self.appliances.values():
            if not a.state:
                continue
            state = dict(a.state)
            wd = (self._energy.get(a.id) or {}).get("water_daily") or {}
            if wd or state.get("water_l") is not None:  # water adds up by day, like the energy history
                today = dt.date.today()
                state["water_today_l"] = round(wd.get(today.isoformat(), 0.0), 1)
                state["water_7d_l"] = round(sum(
                    v for k, v in wd.items() if k >= (today - dt.timedelta(days=6)).isoformat()), 1)
            apps.append(state)
        return {"error": self.error, "auth": self.auth.status(), "appliances": apps}

    def poke(self) -> None:
        """Poll now (e.g. right after the user connected)."""
        self._wake.set()

    async def start(self) -> None:
        await self.auth.start()
        self.task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.auth.stop()
        await self.client.aclose()
        self._save_energy(force=True)

    # -------------------------------------------------------------- energy history
    def _load_energy(self) -> dict:
        if not self.energy_file or not self.energy_file.exists():
            return {}
        try:
            return json.loads(self.energy_file.read_text())
        except Exception as e:  # noqa: BLE001
            log.error("Could not read %s: %s", self.energy_file, e)
            return {}

    def _save_energy(self, force: bool = False) -> None:
        now = time.time()
        if not self.energy_file or (not force and now - self._last_save < 60):
            return
        self._last_save = now
        keep = (dt.datetime.now() - dt.timedelta(days=14)).strftime("%Y-%m-%dT%H")
        for rec in self._energy.values():
            rec["hourly"] = {h: v for h, v in rec["hourly"].items() if h >= keep}
        tmp = self.energy_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._energy, indent=1))
            tmp.replace(self.energy_file)
        except OSError as e:
            log.error("Could not save appliance energy history to %s: %s", self.energy_file, e)

    def _record_energy(self, a: Appliance) -> None:
        """Bank the growth of the appliance's lifetime counters: energy (Wh -> kWh, hourly and
        daily buckets) and, on machines that report it, water (L, daily buckets)."""
        rec = self._energy.setdefault(a.id, {"hourly": {}, "daily": {}})
        rec["name"], rec["kind"] = a.name, a.kind
        # stale baseline (dashboard was down a while): rebaseline, don't dump old use into "now"
        stale = time.time() - rec.get("last_at", 0) > 2 * 3600
        now = dt.datetime.now()

        def bank(counter: str, cur, scale: float, buckets: list[tuple[str, str]]) -> bool:
            if not isinstance(cur, (int, float)):
                return False
            last = rec.get(counter)
            rec[counter] = cur
            if last is None or cur == last:
                return last is None
            if cur < last:  # the appliance was reset / replaced: start a new baseline
                log.info("SmartThings %s: %s went backwards (%.0f -> %.0f), rebaselining", a.name, counter, last, cur)
                return True
            if stale:
                return True
            for field, key in buckets:
                d = rec.setdefault(field, {})
                d[key] = round(d.get(key, 0.0) + (cur - last) / scale, 4)
            return True

        if a.raw_water and a.id not in self._water_logged:  # once, to calibrate units against the app
            self._water_logged.add(a.id)
            log.info("SmartThings %s waterConsumptionReport: %s", a.name, json.dumps(a.raw_water)[:300])
        changed = bank("last_wh", a.state.get("energy_wh"), 1000,
                       [("hourly", now.strftime("%Y-%m-%dT%H")), ("daily", now.strftime("%Y-%m-%d"))])
        changed |= bank("last_water", a.state.get("water_l"), 1, [("water_daily", now.strftime("%Y-%m-%d"))])
        rec["last_at"] = time.time()
        if changed:
            self._save_energy()

    async def _backfill_energy(self, a: Appliance) -> None:
        """Rebuild recent buckets from the cloud's event history (undocumented /history/devices,
        which keeps ~7 days), so the chart isn't empty on a fresh deploy and a restart recovers
        the energy used while the dashboard was down."""
        samples: dict[int, float] = {}  # epoch ms -> lifetime Wh
        seen: dict[str, int] = {}       # capability.attribute -> count, to see what history actually holds
        sample_pcr: dict | None = None
        cutoff = (time.time() - 8 * 86400) * 1000
        path = f"/history/devices?deviceId={a.id}&limit=300&oldestFirst=false" \
               + (f"&locationId={a.location}" if a.location else "")
        for _ in range(40):  # paging cap: plenty for a week of two appliances
            data = await self._get(path)
            items = data.get("items") or []
            for ev in items:
                v, epoch = ev.get("value"), ev.get("epoch")
                seen[f"{ev.get('capability')}.{ev.get('attribute')}"] = \
                    seen.get(f"{ev.get('capability')}.{ev.get('attribute')}", 0) + 1
                if ev.get("attribute") == "powerConsumption" and isinstance(v, str):
                    try:  # some endpoints stringify structured values
                        v = json.loads(v)
                    except ValueError:
                        pass
                if (ev.get("attribute") == "powerConsumption" and isinstance(v, dict)
                        and isinstance(v.get("energy"), (int, float)) and isinstance(epoch, (int, float))):
                    samples[int(epoch)] = v["energy"]
                elif sample_pcr is None and ev.get("capability") == "powerConsumptionReport":
                    sample_pcr = ev  # whatever shape it has, show one so the parser can be fixed
            nxt = (data.get("_links") or {}).get("next") or {}
            path = nxt.get("href", "").replace(API, "")
            oldest = min((e["epoch"] for e in items if isinstance(e.get("epoch"), (int, float))), default=0)
            if not path or not items or oldest <= cutoff:
                break
        if len(samples) < 2:
            top = ", ".join(f"{k} x{n}" for k, n in sorted(seen.items(), key=lambda kv: -kv[1])[:12])
            if sample_pcr is not None:
                log.info("SmartThings %s: unparsed powerConsumptionReport history event: %s",
                         a.name, json.dumps(sample_pcr)[:500])
            return log.info("SmartThings %s: no energy history to backfill (%d usable of %d events; saw: %s)",
                            a.name, len(samples), sum(seen.values()), top or "nothing")
        rec = self._energy.setdefault(a.id, {"hourly": {}, "daily": {}})
        rec["name"], rec["kind"] = a.name, a.kind
        found: dict[str, dict[str, float]] = {"hourly": {}, "daily": {}}
        pts = sorted(samples.items())
        for (_, e0), (t1, e1) in zip(pts, pts[1:]):
            if e1 <= e0:  # no growth, or the counter was reset inside the window
                continue
            when = dt.datetime.fromtimestamp(t1 / 1000)
            for field, key in (("hourly", when.strftime("%Y-%m-%dT%H")), ("daily", when.strftime("%Y-%m-%d"))):
                found[field][key] = found[field].get(key, 0.0) + (e1 - e0) / 1000
        # history and live polling read the same counter, so the bigger value is the complete one
        for field, vals in found.items():
            for key, kwh in vals.items():
                rec[field][key] = max(rec[field].get(key, 0.0), round(kwh, 4))
        if rec.get("last_wh") is None or pts[-1][1] >= rec["last_wh"]:  # live polling continues from here
            rec["last_wh"], rec["last_at"] = pts[-1][1], pts[-1][0] / 1000
        self._save_energy(force=True)
        log.info("SmartThings %s: backfilled %.2f kWh over %d days from %d history events",
                 a.name, sum(found["daily"].values()), len(found["daily"]), len(samples))

    def _monthly_seeds(self) -> dict[str, dict]:
        """data/smartthings_seed.json, e.g. {"Washer": {"2026-09": 5.0}}: monthly kWh typed over
        from the SmartThings app, whose long history has no API. Keys are appliance names or ids.
        The dashboard never writes this file, so it can be edited at any time."""
        path = self.energy_file.with_name("smartthings_seed.json") if self.energy_file else None
        if not path or not path.exists():
            return {}
        try:
            return {str(k).lower(): v for k, v in json.loads(path.read_text()).items()}
        except Exception as e:  # noqa: BLE001
            log.warning("Ignoring %s: %s", path, e)
            return {}

    def energy_history(self) -> list[dict]:
        """Same shape as DeviceManager.energy_history, for the electricity chart."""
        out = []
        seeds = self._monthly_seeds()
        for did, rec in self._energy.items():
            daily = rec.get("daily", {})
            # a month both seeded and recorded keeps the larger figure, so they merge without double-counting
            seed = seeds.get((rec.get("name") or "").lower()) or seeds.get(did.lower()) or {}
            monthly = {m: round(float(v), 4) for m, v in seed.items() if isinstance(v, (int, float))}
            agg: dict[str, float] = {}
            for day, kwh in daily.items():
                agg[day[:7]] = agg.get(day[:7], 0.0) + kwh
            for m, kwh in agg.items():
                monthly[m] = round(max(monthly.get(m, 0.0), kwh), 4)
            state = self.appliances[did].state if did in self.appliances else {}
            out.append({"id": did, "name": rec.get("name") or did, "kind": rec.get("kind", "appliance"),
                        "hourly": rec.get("hourly", {}), "daily": daily, "monthly": monthly,
                        "since": min(daily) if daily else None,
                        "power_w": state.get("power_w") if state.get("online") else None})
        return out

    # -------------------------------------------------------------- http
    async def _get(self, path: str) -> dict:
        for attempt in (1, 2):
            token = await self.auth.get_token()  # OAuth refreshes here when close to expiry
            r = await self.client.get(path, headers={"Authorization": f"Bearer {token}"})
            if r.status_code == 401 and attempt == 1 and await self.auth.on_unauthorized():
                continue
            if r.status_code == 401:
                if self.auth.mode == "pat":
                    raise PermissionError("SmartThings token expired or invalid. Paste a new one in .env "
                                          "(SMARTTHINGS_TOKEN), or switch to OAuth for automatic renewal.")
                raise NeedsLogin("SmartThings rejected the login, connect again")
            if r.status_code == 429:
                raise RuntimeError("SmartThings rate limit hit; backing off")
            r.raise_for_status()
            return r.json()
        raise RuntimeError("unreachable")

    async def _discover(self) -> None:
        items: list[dict] = []
        path: str | None = "/devices"
        while path:
            data = await self._get(path)
            items += data.get("items", [])
            nxt = (data.get("_links") or {}).get("next") or {}
            path = nxt.get("href", "").replace(API, "") or None
        for d in items:
            caps = {c["id"] for comp in d.get("components", []) for c in comp.get("capabilities", [])}
            wanted = d["deviceId"] in self.device_ids if self.device_ids else bool(caps & (WASHER_CAPS | DRYER_CAPS))
            if wanted and d["deviceId"] not in self.appliances:
                a = Appliance(d)
                self.appliances[a.id] = a
                log.info("SmartThings %s: %s (%s)", a.kind, a.name, a.id)
        if not self.appliances:
            log.warning("SmartThings: no washer/dryer found on this account (%d devices total)", len(items))

    # -------------------------------------------------------------- polling
    async def _loop(self) -> None:
        delay = 0.0
        while True:
            try:
                if not self.appliances:
                    await self._discover()
                for a in list(self.appliances.values()):
                    left = self._backfill_tries.setdefault(a.id, 3 if self.energy_file else 0)
                    if left > 0:  # before the first status poll, so live recording takes over seamlessly
                        try:
                            await self._backfill_energy(a)
                            self._backfill_tries[a.id] = 0
                        except (PermissionError, RuntimeError, NeedsLogin):
                            raise  # auth / rate limit: back off in the outer loop without burning a try
                        except Exception as e:  # noqa: BLE001 - the history API is undocumented: fail soft
                            self._backfill_tries[a.id] = left - 1
                            log.warning("SmartThings %s: energy history backfill failed: %s", a.name, e)
                for a in list(self.appliances.values()):
                    try:
                        state = a.update(await self._get(f"/devices/{a.id}/status"))
                    except (PermissionError, RuntimeError, NeedsLogin):
                        raise
                    except Exception as e:  # noqa: BLE001
                        log.warning("SmartThings %s: %s", a.name, e)
                        a.state = {**(a.state or {"id": a.id, "name": a.name, "kind": a.kind}),
                                   "online": False, "error": str(e)}
                        continue
                    self._record_energy(a)
                    await self._detect_events(a, state)
                self.error = None
                delay = self.poll_seconds
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                msg = str(e) or type(e).__name__
                if msg != self.error:
                    log.warning("SmartThings: %s", msg)
                self.error = msg
                delay = (30 if isinstance(e, NeedsLogin) else 300 if isinstance(e, PermissionError)
                         else max(self.poll_seconds * 2, 120))
            await self._fire(self._on_update, {"type": "appliances", **self.snapshot()})
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = 0.0

    async def _detect_events(self, a: Appliance, state: dict) -> None:
        now_ms, prev = state["machine_state"], a.prev_machine_state
        a.prev_machine_state = now_ms
        if prev is None or now_ms == prev:
            return  # first poll, or nothing changed
        event = None
        if now_ms == "run" and prev != "pause":
            event = "started"
        elif prev in ("run", "pause") and now_ms not in ("run", "pause"):
            event = "finished"
        if event:
            ev = {
                "device_id": a.id,
                "alias": a.name,
                "event": event,
                "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
                "received": dt.datetime.now().isoformat(timespec="seconds"),
                "source": "smartthings",
            }
            log.info("%s %s", a.name, event)
            await self._fire(self._on_event, ev)

    @staticmethod
    async def _fire(fns: list[Emit], msg: dict) -> None:
        for fn in fns:
            try:
                await fn(msg)
            except Exception as e:  # noqa: BLE001
                log.debug("listener failed: %s", e)
