"""Tapo local dashboard: FastAPI backend.

Run:  python app.py   (reads .env if present)
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

import uvicorn
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from auth import TokenStore, auth_router
from cameras import CameraManager
from devices import DeviceManager
from ha import HomeAssistant
from away import AwayManager
from heating_schedule import HeatingSchedule
from smartthings import SmartThings
from smartthings_auth import OAuth, PatAuth
from tuya import TuyaManager

BASE = Path(__file__).parent
# config + state (.env, devices.json, tokens, energy history); a mounted volume in Docker
DATA = Path(os.getenv("DATA_DIR") or BASE)
load_dotenv(DATA / ".env")
if not os.access(DATA, os.W_OK):
    logging.getLogger("tapo.app").error(
        "%s is not writable by uid %s: logins and energy history won't be saved (chown the data folder)",
        DATA, os.getuid())

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("tapo.app")

USER = os.getenv("TAPO_USER")
PASS = os.getenv("TAPO_PASS")
if not USER or not PASS:
    raise SystemExit("Set TAPO_USER and TAPO_PASS (in .env or the environment).")

manager = DeviceManager(
    USER,
    PASS,
    hosts=[h for h in os.getenv("TAPO_HOSTS", "").split(",") if h.strip()],
    poll_seconds=float(os.getenv("POLL_SECONDS", "5")),
    hub_poll_seconds=float(os.getenv("HUB_POLL_SECONDS", "1.5")),
    rediscover_seconds=float(os.getenv("REDISCOVER_SECONDS", "300")),
    protected=os.getenv("CONFIRM_OFF", "").split(","),
    energy_file=DATA / ".plug_energy.json",
    rooms_file=DATA / "rooms.json",
)
cameras = CameraManager(
    os.getenv("CAMERAS", ""),
    min_interval=float(os.getenv("SNAPSHOT_CACHE_SECONDS", "1")),
    ffmpeg=os.getenv("FFMPEG") or None,
    live_fps=int(os.getenv("LIVE_FPS", "10")),
    live_max_width=int(os.getenv("LIVE_MAX_WIDTH", "1280")),
    ftp={"user": os.getenv("CAMERA_FTP_USER") or None,
         "password": os.getenv("CAMERA_FTP_PASS"),
         "root": os.getenv("CAMERA_RECORD_DIR") or None,
         "port": os.getenv("CAMERA_FTP_PORT") or None},
)
smartthings = None
_st_auth = None
if os.getenv("SMARTTHINGS_CLIENT_ID") and os.getenv("SMARTTHINGS_CLIENT_SECRET"):
    _st_auth = OAuth(
        os.environ["SMARTTHINGS_CLIENT_ID"],
        os.environ["SMARTTHINGS_CLIENT_SECRET"],
        redirect_uri=os.getenv("SMARTTHINGS_REDIRECT_URI", "https://httpbin.org/get"),
        scopes=os.getenv("SMARTTHINGS_SCOPES", "r:devices:*"),
        store=DATA / ".smartthings_tokens.json",
    )
elif os.getenv("SMARTTHINGS_TOKEN"):
    _st_auth = PatAuth(os.environ["SMARTTHINGS_TOKEN"], env_file=DATA / ".env")
if _st_auth:
    smartthings = SmartThings(
        _st_auth,
        poll_seconds=float(os.getenv("SMARTTHINGS_POLL_SECONDS", "30")),
        device_ids=os.getenv("SMARTTHINGS_DEVICES", "").split(","),
        energy_file=DATA / ".smartthings_energy.json",
    )

tuya = None
_tuya_file = DATA / os.getenv("TUYA_DEVICES_FILE", "devices.json")
if _tuya_file.exists():
    try:
        tuya = TuyaManager(
            _tuya_file,
            energy_file=DATA / ".tuya_energy.json",
            poll_seconds=float(os.getenv("TUYA_POLL_SECONDS", "3")),
            max_on_minutes=float(os.getenv("HEATER_MAX_ON_MINUTES", "0")),
            price_per_kwh=float(os.getenv("ELECTRICITY_PRICE", "0")),
            currency=os.getenv("CURRENCY", "€"),
            cloud_config=DATA / os.getenv("TUYA_CLOUD_CONFIG", "tinytuya.json"),
        )
    except Exception as e:  # noqa: BLE001
        log.error("Tuya disabled, could not load %s: %s", _tuya_file.name, e)
else:
    log.info("Tuya disabled: %s not found (create it with: python -m tinytuya wizard)", _tuya_file)

ha = None
schedule = None
if os.getenv("HA_URL") and os.getenv("HA_TOKEN"):
    ha = HomeAssistant(os.environ["HA_URL"], os.environ["HA_TOKEN"])
    schedule = HeatingSchedule(ha, DATA / "heating_schedule.json")
else:
    log.info("Home Assistant disabled: set HA_URL and HA_TOKEN (profile -> Security -> long-lived token)")

away = AwayManager(DATA / "away.json", ha=ha, tuya=tuya, schedule=schedule) if (ha or tuya) else None
if schedule and away:
    schedule.paused = away.active  # away caps the heaters itself; the weekly blocks wait

# ---------------------------------------------------------------- automations
# actions.json maps source alias -> event name -> action, e.g.
# {"Bedroom button": {"singleClick": {"toggle": "Bedside lamp"}, "doubleClick": {"boost": {"Agua caliente": 30}}},
#  "Agua caliente": {"hot_water_ready": {"toggle": "Kitchen bulb"}}}
ACTIONS_FILE = DATA / "actions.json"


def load_actions() -> dict:
    if not ACTIONS_FILE.exists():
        return {}
    try:
        data = json.loads(ACTIONS_FILE.read_text())
        return {k.strip().lower(): v for k, v in data.items()}
    except Exception as e:  # noqa: BLE001
        log.error("Could not read actions.json: %s", e)
        return {}


async def run_action(action) -> None:
    if action == "all_off":
        await manager.all_off()
        return
    if not isinstance(action, dict):
        log.warning("Unknown action %r", action)
        return
    for verb, target in action.items():
        # boost takes {"alias": minutes}; a bare alias / list uses 30 min
        if verb == "boost":
            items = target.items() if isinstance(target, dict) else [(t, 30) for t in
                                                                     (target if isinstance(target, list) else [target])]
            for alias, minutes in items:
                tid = tuya.find_by_alias(alias) if tuya else None
                if tid:
                    await tuya.boost(tid, float(minutes))
                else:
                    log.warning("Boost target %r not found", alias)
            continue
        targets = target if isinstance(target, list) else [target]
        for alias in targets:
            on = {"toggle": None, "on": True, "off": False}
            if verb not in on:
                log.warning("Unknown verb %r", verb)
                break
            if (did := manager.find_by_alias(alias)):
                await manager.set_on(did, on[verb])
            elif tuya and (tid := tuya.find_by_alias(alias)):
                await tuya.set_on(tid, on[verb])
            else:
                log.warning("Action target %r not found", alias)


async def on_message(msg: dict) -> None:
    if msg.get("type") != "event":
        return
    ev = msg["event"]
    rules = load_actions().get((ev["alias"] or "").strip().lower(), {})
    action = rules.get(ev["event"])
    if action:
        log.info("Running action for %s/%s: %s", ev["alias"], ev["event"], action)
        try:
            await run_action(action)
        except Exception as e:  # noqa: BLE001
            log.error("Action failed: %s", e)


# ---------------------------------------------------------------- websockets
clients: set[WebSocket] = set()


async def broadcast(msg: dict) -> None:
    dead = []
    for ws in list(clients):
        try:
            await ws.send_json(msg)
        except Exception:  # noqa: BLE001
            dead.append(ws)
    for ws in dead:
        clients.discard(ws)


@asynccontextmanager
async def lifespan(_: FastAPI):
    manager.subscribe(broadcast)
    manager.subscribe(on_message)
    asyncio.create_task(manager.start())  # don't block startup on discovery
    if smartthings:
        smartthings.on_update(broadcast)
        smartthings.on_event(publish_event)
        await smartthings.start()
    if tuya:
        tuya.on_update(broadcast)
        tuya.on_event(publish_event)
        await tuya.start()
    if ha:
        ha.on_update(broadcast)
        await ha.start()
    if schedule:
        await schedule.start()
    if away:
        away.on_update(broadcast)
        await away.start()
    yield
    if away:
        await away.stop()
    await manager.stop()
    await cameras.close()
    if smartthings:
        await smartthings.stop()
    if tuya:
        await tuya.stop()
    if schedule:
        await schedule.stop()
    if ha:
        await ha.stop()


async def publish_event(ev: dict) -> None:
    """Events from non-Tapo sources join the same activity feed and actions.json rules."""
    msg = {"type": "event", "event": ev}
    if not ev.get("quiet"):  # quiet events (plain on/off) only drive actions, not the feed
        manager.events.appendleft(ev)
        await broadcast(msg)
    await on_message(msg)


app = FastAPI(title="Tapo Dashboard", lifespan=lifespan)


class Auth:
    """Login on everything when DASHBOARD_USER / DASHBOARD_PASS are set. Accepted:
    - HTTP Basic (the web dashboard in a browser)
    - Authorization: Bearer <access token> (the mobile app, /api/v1)
    - ?token=<stream token> on camera streams/clips and the WebSocket, which can't send headers
    Open: /healthz (Docker healthcheck), app login/refresh, CORS preflights,
    and the PWA shell under /app (static files only; everything it calls needs a token)."""

    OPEN = {"/healthz", "/api/v1/auth/login", "/api/v1/auth/refresh"}
    STREAM = re.compile(r"^/api(/v1)?/(ws|cameras/[^/]+/(live|snapshot|recordings/(file|thumb)))$")

    def __init__(self, app, user: str, password: str, tokens: TokenStore) -> None:
        self.app, self.tokens = app, tokens
        self.basic = base64.b64encode(f"{user}:{password}".encode()).decode()

    def _allowed(self, scope) -> bool:
        path = scope["path"]
        if path in self.OPEN or scope.get("method") == "OPTIONS":
            return True
        if path == "/app" or path.startswith("/app/"):
            return True
        header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        scheme, _, cred = header.partition(" ")
        if scheme.lower() == "basic" and secrets.compare_digest(cred.strip(), self.basic):
            return True
        if scheme.lower() == "bearer" and self.tokens.verify(cred.strip()):
            return True
        if self.STREAM.match(path) or path == "/ws":
            token = (parse_qs(scope.get("query_string", b"").decode()).get("token") or [""])[0]
            return bool(token and self.tokens.verify(token, allow=("access", "stream")))
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or self._allowed(scope):
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        if scope["path"].startswith("/api/v1/"):  # the app: JSON, and no browser login popup
            headers, body = [(b"www-authenticate", b"Bearer"), (b"content-type", b"application/json")], \
                b'{"detail":"Not authenticated"}'
        else:
            headers, body = [(b"www-authenticate", b'Basic realm="Home dashboard", charset="UTF-8"'),
                             (b"content-type", b"text/plain")], b"Login required"
        await send({"type": "http.response.start", "status": 401, "headers": headers})
        await send({"type": "http.response.body", "body": body})


tokens: TokenStore | None = None
if os.getenv("DASHBOARD_USER") and os.getenv("DASHBOARD_PASS"):
    tokens = TokenStore(os.environ["DASHBOARD_USER"], os.environ["DASHBOARD_PASS"], DATA)
    app.add_middleware(Auth, user=os.environ["DASHBOARD_USER"], password=os.environ["DASHBOARD_PASS"], tokens=tokens)
else:
    log.warning("DASHBOARD_USER / DASHBOARD_PASS not set: the dashboard is open to anyone on the network")
# added last = outermost: answers the app's CORS preflights before auth runs
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.getenv(
        "API_CORS_ORIGINS", "capacitor://localhost,ionic://localhost,http://localhost,https://localhost,"
                            "http://localhost:8100").split(",") if o.strip()],
    allow_methods=["*"], allow_headers=["Authorization", "Content-Type", "Range"],
    expose_headers=["Content-Range", "Accept-Ranges", "Content-Length"],
)
api = APIRouter()  # mounted at /api (web dashboard) and /api/v1 (mobile app), see the bottom of this file


@app.get("/healthz", include_in_schema=False)
async def healthz():
    return {"ok": True}
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

# The mobile app as an installable PWA. Built from app/ with --base-href /app/;
# the Docker build stage puts it in ./app-www, a local checkout has it in app/www.
APP_WWW = next((p.resolve() for p in (BASE / "app-www", BASE / "app" / "www")
                if (p / "index.html").is_file()), None)
if APP_WWW:
    @app.get("/app", include_in_schema=False)
    @app.get("/app/{path:path}", include_in_schema=False)
    async def pwa(path: str = ""):
        file = (APP_WWW / path).resolve()
        if path and file.is_file() and file.is_relative_to(APP_WWW):
            return FileResponse(file)
        return FileResponse(APP_WWW / "index.html")  # deep links go to the Angular router
else:
    log.info("PWA build not found (app/www): /app not served")


# ---------------------------------------------------------------- REST
class OnBody(BaseModel):
    on: bool | None = None  # None = toggle


class BrightnessBody(BaseModel):
    value: int


def _wrap_errors(e: Exception):
    if isinstance(e, KeyError):
        raise HTTPException(404, f"Unknown device {e}")
    if isinstance(e, ValueError):
        raise HTTPException(400, str(e))
    log.exception("Device command failed")
    raise HTTPException(502, f"Device error: {e}")


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(BASE / "static" / "index.html")


@api.get("/devices")
async def list_devices():
    return manager.snapshot()


@api.get("/events")
async def list_events():
    return list(manager.events)


@api.get("/appliances")
async def list_appliances():
    return smartthings.snapshot() if smartthings else {"error": None, "appliances": []}


class CodeBody(BaseModel):
    code: str  # the bare code or the whole URL SmartThings redirected to


def _oauth() -> OAuth:
    if not isinstance(_st_auth, OAuth):
        raise HTTPException(400, "OAuth not configured: set SMARTTHINGS_CLIENT_ID and SMARTTHINGS_CLIENT_SECRET")
    return _st_auth


@api.get("/smartthings/auth-url")
async def smartthings_auth_url():
    a = _oauth()
    return {"url": a.authorize_url(), "redirect_uri": a.redirect_uri}


async def _connect(code: str) -> None:
    try:
        await _oauth().exchange(code)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except PermissionError as e:
        raise HTTPException(400, f"SmartThings refused the code (it is single-use and expires quickly): {e}")
    smartthings.poke()


@api.post("/smartthings/connect")
async def smartthings_connect(body: CodeBody):
    await _connect(body.code)
    return {"ok": True, **_oauth().status()}


@api.get("/smartthings/callback")
async def smartthings_callback(code: str):
    """Used only if SMARTTHINGS_REDIRECT_URI points at this dashboard."""
    await _connect(code)
    return RedirectResponse("/")


class BoostBody(BaseModel):
    minutes: float  # 0 cancels the countdown


def _tuya() -> TuyaManager:
    if not tuya:
        raise HTTPException(404, "No Tuya devices configured (devices.json missing)")
    return tuya


@api.get("/tuya")
async def tuya_list():
    return _tuya().snapshot() if tuya else []


@api.post("/tuya/{dev_id}/state")
async def tuya_state(dev_id: str, body: OnBody):
    try:
        await _tuya().set_on(dev_id, body.on)
    except Exception as e:  # noqa: BLE001
        _wrap_errors(e)
    return {"ok": True}


@api.post("/tuya/{dev_id}/boost")
async def tuya_boost(dev_id: str, body: BoostBody):
    try:
        await _tuya().boost(dev_id, body.minutes)
    except Exception as e:  # noqa: BLE001
        _wrap_errors(e)
    return {"ok": True}


@api.get("/debug/buttons")
async def debug_buttons():
    return await manager.debug_buttons()


@api.post("/devices/{device_id}/toggle")
async def toggle(device_id: str):
    try:
        await manager.set_on(device_id, None)
    except Exception as e:  # noqa: BLE001
        _wrap_errors(e)
    return {"ok": True}


@api.post("/devices/{device_id}/state")
async def set_state(device_id: str, body: OnBody):
    try:
        await manager.set_on(device_id, body.on)
    except Exception as e:  # noqa: BLE001
        _wrap_errors(e)
    return {"ok": True}


@api.post("/devices/{device_id}/brightness")
async def brightness(device_id: str, body: BrightnessBody):
    try:
        await manager.set_brightness(device_id, body.value)
    except Exception as e:  # noqa: BLE001
        _wrap_errors(e)
    return {"ok": True}


@api.post("/scenes/all-off")
async def all_off():
    return {"ok": True, "switched_off": await manager.all_off()}


# ---------------------------------------------------------------- Home Assistant heaters
def _ha() -> HomeAssistant:
    if ha is None:
        raise HTTPException(400, "Home Assistant not configured: set HA_URL and HA_TOKEN")
    return ha


@api.get("/climate")
async def climate():
    return ({"heaters": ha.snapshot(), "error": ha.error, "warning": ha.warning()}
            if ha else {"heaters": [], "error": None, "warning": None})


@api.post("/climate/{entity_id}/state")
async def climate_state(entity_id: str, body: OnBody):
    try:
        await _ha().set_state(entity_id, body.on)
    except Exception as e:  # noqa: BLE001
        _wrap_errors(e)
    return {"ok": True}


class TempBody(BaseModel):
    value: float  # target °C; clamped to the entity's min/max


@api.post("/climate/{entity_id}/temperature")
async def climate_temperature(entity_id: str, body: TempBody):
    try:
        await _ha().set_temperature(entity_id, body.value)
    except Exception as e:  # noqa: BLE001
        _wrap_errors(e)
    return {"ok": True}


@api.get("/ha/areas")
async def ha_areas():
    return _ha().areas_snapshot()


@api.get("/heating/schedule")
async def get_schedule():
    if schedule is None:
        raise HTTPException(400, "Home Assistant not configured: set HA_URL and HA_TOKEN")
    return schedule.snapshot()


@api.put("/heating/schedule")
async def put_schedule(body: dict):
    if schedule is None:
        raise HTTPException(400, "Home Assistant not configured: set HA_URL and HA_TOKEN")
    try:
        return await schedule.save(body)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------- out of home
class AwayBody(BaseModel):
    until: str                                      # return, YYYY-MM-DDTHH:MM local
    from_: str | None = Field(None, alias="from")   # departure; empty = leaving now
    cap_c: float = 15                               # max radiator target while away


@api.get("/away")
async def get_away():
    return away.snapshot() if away else {"plan": None, "active": False}


@api.put("/away")
async def put_away(body: AwayBody):
    if away is None:
        raise HTTPException(400, "No heaters configured")
    try:
        return await away.set(body.model_dump(by_alias=True))
    except ValueError as e:
        raise HTTPException(400, str(e))


@api.delete("/away")
async def delete_away():
    if away is None:
        raise HTTPException(400, "No heaters configured")
    return await away.cancel()


def _buckets(rng: str) -> list[tuple[str, str]]:
    """(key, ISO start) for each bar of a chart range, oldest first."""
    now = dt.datetime.now()
    if rng == "24h":
        hour = now.replace(minute=0, second=0, microsecond=0)
        return [((t := hour - dt.timedelta(hours=i)).strftime("%Y-%m-%dT%H"), t.isoformat()) for i in range(23, -1, -1)]
    if rng in ("7d", "30d"):
        days = 7 if rng == "7d" else 30
        return [((d := dt.date.today() - dt.timedelta(days=i)).isoformat(), d.isoformat()) for i in range(days - 1, -1, -1)]
    months = [(now.year - (now.month - 1 - i < 0), (now.month - 1 - i) % 12 + 1) for i in range(11, -1, -1)]
    return [(f"{y}-{m:02d}", f"{y}-{m:02d}-01") for y, m in months]


@api.get("/energy")
async def energy():
    """kWh per device for each chart range. null = no data for that bar (before a device's history starts)."""
    series = await manager.energy_history() + (tuya.energy_history() if tuya else []) \
        + (await ha.energy_history() if ha else []) \
        + (smartthings.energy_history() if smartthings else [])
    field = {"24h": "hourly", "7d": "daily", "30d": "daily", "12m": "monthly"}
    ranges = {}
    for rng, src in field.items():
        buckets = _buckets(rng)
        values = {}
        for sr in series:
            data = sr[src]
            first = min(data) if data else None
            values[sr["id"]] = [None if first is None or key < first[:len(key)] else round(data.get(key, 0.0), 4)
                                for key, _ in buckets]
        ranges[rng] = {"buckets": [start for _, start in buckets], "values": values}
    return {
        "price": float(os.getenv("ELECTRICITY_PRICE", "0")), "currency": os.getenv("CURRENCY", "€"),
        "series": [{k: sr.get(k) for k in ("id", "name", "kind", "power_w", "since")} for sr in series],
        "ranges": ranges,
    }


@api.get("/cameras")
async def list_cameras():
    return {"refresh_seconds": float(os.getenv("SNAPSHOT_SECONDS", "2")),
            "live": cameras.live_available, "cameras": cameras.list()}


@api.get("/cameras/{cam_id}/live")
async def camera_live(cam_id: str, request: Request, q: str = "hd"):
    """MJPEG stream (multipart/x-mixed-replace): works as a plain <img src>."""
    try:
        stream = cameras.live(cam_id, q)
    except KeyError:
        raise HTTPException(404, f"Unknown camera {cam_id}")
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    sub = stream.subscribe()

    async def frames():
        try:
            while not await request.is_disconnected():
                try:
                    frame = await asyncio.wait_for(sub.get(), timeout=20)
                except asyncio.TimeoutError:
                    log.warning("Live %s: no frame in 20s (%s)", cam_id, stream.last_error)
                    break
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                       + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
        finally:
            stream.unsubscribe(sub)

    return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


@api.get("/cameras/{cam_id}/snapshot")
async def camera_snapshot(cam_id: str, res: str = "low"):
    try:
        data = await cameras.snapshot(cam_id, res)
    except KeyError:
        raise HTTPException(404, f"Unknown camera {cam_id}")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Camera error: {e}")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- camera recordings (FTP)
def _recs(cam_id: str):
    try:
        return cameras.get(cam_id).recordings
    except KeyError:
        raise HTTPException(404, f"Unknown camera {cam_id}")


async def _ftp(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except HTTPException:
        raise
    except PermissionError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except Exception as e:  # noqa: BLE001
        log.warning("Camera FTP error: %s", e)
        raise HTTPException(502, f"Camera FTP: {e}")


@api.get("/cameras/{cam_id}/recordings")
async def recordings_list(cam_id: str, dir: str | None = None):
    """No dir: hour folders (newest first). With dir: the clips in that folder."""
    rec = _recs(cam_id)
    if dir:
        return {"dir": dir, "clips": await _ftp(rec.list_clips, dir)}
    return {"hours": await _ftp(rec.list_hours)}


@api.get("/cameras/{cam_id}/recordings/file")
async def recordings_file(cam_id: str, path: str, request: Request):
    """Stream a clip with HTTP Range support so the video player can seek."""
    rec = _recs(cam_id)
    total = await _ftp(rec.size, path)
    ext = os.path.splitext(path)[1].lower()
    media = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext, "application/octet-stream")
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}
    rng = request.headers.get("range", "")
    m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
        else:  # suffix range: last N bytes
            start, end = max(0, total - int(m.group(2))), total - 1
        if start >= total or start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
        length = end - start + 1
        headers.update({"Content-Range": f"bytes {start}-{end}/{total}", "Content-Length": str(length)})
        return StreamingResponse(rec.stream(path, start, length), status_code=206, media_type=media, headers=headers)
    headers["Content-Length"] = str(total)
    return StreamingResponse(rec.stream(path, 0, total), media_type=media, headers=headers)


_thumb_failed: dict[tuple[str, str], float] = {}  # (cam, path) -> when ffmpeg last gave up on it
_thumb_count = 0


def _prune_thumbs(cache: Path, keep: int = 6000) -> None:
    """Drop the oldest cached previews when the folder grows past ~80 MB worth."""
    files = sorted(cache.glob("*.jpg"), key=lambda f: f.stat().st_mtime)
    for f in files[: max(0, len(files) - keep)]:
        f.unlink(missing_ok=True)


@api.get("/cameras/{cam_id}/recordings/thumb")
async def recordings_thumb(cam_id: str, path: str):
    """A preview frame of a clip, extracted with ffmpeg and cached on disk. Clips the camera
    saved a sidecar .jpg for don't need this: the listing points at it and /file serves it."""
    rec = _recs(cam_id)
    if not re.fullmatch(r"[\w .-]+(/[\w .-]+)*\.(mp4|h264)", path, re.I):
        raise HTTPException(400, "invalid clip path")
    cache = DATA / "cache" / "thumbs" / re.sub(r"[^\w-]", "_", cam_id)
    out = cache / (path.replace("/", "__") + ".jpg")
    if not out.exists():
        key = (cam_id, path)
        if asyncio.get_running_loop().time() - _thumb_failed.get(key, -1e9) < 600:
            raise HTTPException(404, "no preview for this clip")
        try:
            await asyncio.to_thread(rec.thumbnail, path, out)
        except TimeoutError:  # transient (camera busy): retryable, so not memoised
            raise HTTPException(503, "camera FTP busy, retry shortly",
                                headers={"Retry-After": "10"})
        except PermissionError as e:
            raise HTTPException(400, str(e))
        except Exception as e:  # noqa: BLE001 - this clip really can't be decoded
            _thumb_failed[key] = asyncio.get_running_loop().time()
            log.warning("Thumbnail %s/%s failed: %s", cam_id, path, e)
            raise HTTPException(502, f"Camera FTP: {e}")
        if len(_thumb_failed) > 2000:
            _thumb_failed.clear()
        global _thumb_count
        _thumb_count += 1
        if _thumb_count % 100 == 0:
            await asyncio.to_thread(_prune_thumbs, cache)
    return FileResponse(out, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=604800"})


@api.get("/debug/camera-ftp/{cam_id}")
async def camera_ftp_debug(cam_id: str):
    return await _ftp(_recs(cam_id).debug)


@api.post("/discover")
async def rediscover():
    await manager.discover()
    return {"ok": True, "devices": len(manager.tracked)}


@app.websocket("/ws")
@app.websocket("/api/v1/ws")  # app: ?token=<stream token>; same messages as the web dashboard
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    clients.add(ws)
    await ws.send_json({"type": "devices", "devices": manager.snapshot()})
    await ws.send_json({"type": "events", "events": list(manager.events)})
    if smartthings:
        await ws.send_json({"type": "appliances", **smartthings.snapshot()})
    if tuya:
        await ws.send_json({"type": "tuya", "devices": tuya.snapshot()})
    if ha:
        await ws.send_json({"type": "climate", "heaters": ha.snapshot(), "error": ha.error,
                            "warning": ha.warning()})
    if away:
        await ws.send_json({"type": "away", **away.snapshot()})
    try:
        while True:
            await ws.receive_text()  # keepalive pings from the client
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(ws)


# ---------------------------------------------------------------- mobile app API (/api/v1)
app_api = APIRouter()


@app_api.get("/overview", summary="Everything for the app's home screen in one call")
async def overview():
    return {
        "devices": manager.snapshot(),
        "heaters": tuya.snapshot() if tuya else [],
        "climate": ha.snapshot() if ha else [],
        "appliances": smartthings.snapshot() if smartthings else {"error": None, "appliances": []},
        "away": away.snapshot() if away else {"plan": None, "active": False},
        "events": list(manager.events)[:20],
        "cameras": await list_cameras(),
        "price_per_kwh": float(os.getenv("ELECTRICITY_PRICE", "0")), "currency": os.getenv("CURRENCY", "€"),
    }


app.include_router(api, prefix="/api", include_in_schema=False)
app.include_router(auth_router(tokens), prefix="/api/v1")
app.include_router(app_api, prefix="/api/v1", tags=["app"])
app.include_router(api, prefix="/api/v1", tags=["dashboard"])

if __name__ == "__main__":
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")))
