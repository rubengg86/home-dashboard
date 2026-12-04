# Tapo Dashboard (local)

Controls your Tapo devices over the LAN with [python-kasa](https://github.com/python-kasa/python-kasa). Nothing goes through the Tapo cloud after login.

## Run

```bash
cd ~/dev/tapo-dashboard
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # fill in TAPO_USER / TAPO_PASS
python discover.py          # sanity check: lists devices, H100 children, features
python app.py               # open http://<this-machine-ip>:8000
```

## Run with Docker (home server)

Runs on port **8811** with host networking (Linux only), which LAN discovery of Tapo and Tuya devices needs. Config and state live in `./data`:

```bash
# from this Mac: copy the code, then the config + state into data/
rsync -av --exclude .venv --exclude .git --exclude .idea --exclude __pycache__ \
  --exclude '*.json' --exclude .env ./ user@server:~/tapo-dashboard/
ssh user@server mkdir -p tapo-dashboard/data
scp .env devices.json tinytuya.json .smartthings_tokens.json .smartthings_energy.json .tuya_energy.json .tuya_energy_hourly.json \
  user@server:~/tapo-dashboard/data/        # plus actions.json / rooms.json if you have them

# on the server
cd ~/tapo-dashboard
docker compose up -d --build   # open http://<server-ip>:8811
docker compose logs -f
```

- `PORT` in `data/.env` is ignored; set `DASHBOARD_PORT=...` in the shell (or a `.env` next to `docker-compose.yml`) to change it.
- The container runs as UID/GID 1000. If `data/` belongs to another user, set `DASHBOARD_UID`/`DASHBOARD_GID` (`id -u`, `id -g`).
- Login: set `DASHBOARD_USER` / `DASHBOARD_PASS` in `data/.env` (HTTP Basic auth on the page, API, camera streams and WebSocket; `/healthz` stays open for the healthcheck). It's plain HTTP, so keep it on the LAN or put HTTPS in front if you expose it.
- Run only one dashboard at a time: two instances polling the same plug log each other out (403 errors) and the Tuya switch only accepts one local connection.
- Update: re-run the `rsync` line, then `docker compose up -d --build` on the server.

## Features

- Bulbs, plugs and other switchable devices: on/off toggle, plus a brightness slider when the bulb is dimmable.
- H100 hub: paired devices are grouped under it. Sensor values (battery, temperature, humidity…) show as chips.
- T310/T315 temperature sensors: the reading shows big on the device tile, and the app's home screen gets a climate card with temperature and humidity.
- Rooms: copy `rooms.example.json` to `rooms.json` (next to `.env`; in `data/` on Docker) and map room name → list of device aliases. Devices are then grouped by room on the dashboard and in the app; unassigned ones land in "Other". The Tapo app keeps its room assignments in TP-Link's cloud with no public API, so this file is the source of truth — it's re-read when it changes, no restart needed. Without the file the UI keeps the flat Lights/Plugs layout.
- S200B buttons: the hub is polled every `HUB_POLL_SECONDS`. New trigger-log entries show up in the "Button presses" feed and the card flashes.
- Automations: copy `actions.example.json` to `actions.json` and map button alias → event → action. The supported actions are `toggle`, `on`, `off` (one alias or a list) and `"all_off"`. The file is reloaded on each press, so you don't need to restart. Event names come from the hub (e.g. `singleClick`, `doubleClick`, `rotation`); check the feed to see the exact names.
- Cameras (yi-hack): set `CAMERAS=Name=IP` in `.env`. The backend fetches the camera's `/cgi-bin/snapshot.sh` and the page refreshes it every `SNAPSHOT_SECONDS`. Click a camera to open **live video** in a modal (HD/SD toggle). The backend starts `ffmpeg` (`brew install ffmpeg`) on demand, turns the camera's RTSP stream into MJPEG (`LIVE_FPS`, `LIVE_MAX_WIDTH`), shares it between viewers and stops it 10 s after the last one closes. Without ffmpeg, the modal falls back to HD snapshots. The RTSP URL is shown on the card for VLC. Use `Name=http://user:pass@IP` if you set a web UI password; the credentials stay on the server.
- Samsung washer/dryer (SmartThings cloud, they have no local API): set `SMARTTHINGS_TOKEN` in `.env`. Status is polled every 30 s and shows state, phase, minutes left and a progress bar. `started` and `finished` events go to the Activity feed and work in `actions.json`, e.g. `"Washer": {"finished": {"toggle": "Living room bulb"}}`. New personal access tokens expire after 24 h. On a 401 the backend re-reads `.env`, so pasting a fresh token there is enough. Each appliance also gets its own series in the energy charts (web and app): the growth of its lifetime Wh counter (`powerConsumptionReport`) is banked into hourly/daily buckets in `.smartthings_energy.json`, and its live W feeds the "using now" widget. At startup the cloud's event history is imported too (SmartThings keeps ~7 days of events, though consumption reports are excluded from it); older months shown in the SmartThings app live only in Samsung's internal service and can't be fetched — but they can be typed over by hand into `data/smartthings_seed.json` (`{"Washer": {"2026-09": 5.0}}`, kWh per month, keyed by appliance name): a seeded month shows until the dashboard's own recording of it is bigger. Washers that report water consumption get a water chip on their card (today / last 7 days), banked daily the same way.
- Radiators via Home Assistant: live cards per heater (named by their HA area, e.g. *Bedroom*), on/off, target temperature steppers, live power, a combined "Heating" series in the energy charts and a weekly schedule editor. See [Radiators](#radiators-home-assistant--termoweb).
- **All off** scene and **Rediscover** button. Devices listed in `CONFIRM_OFF` (e.g. a fridge plug) ask for confirmation before switching off and are skipped by All off.
- Each device is polled on its own task with backoff, so one offline device doesn't slow down the others.

## API

| Method | Path | Body |
|---|---|---|
| GET | `/api/devices` | – |
| GET | `/api/events` | – |
| POST | `/api/devices/{id}/toggle` | – |
| POST | `/api/devices/{id}/state` | `{"on": true}` |
| POST | `/api/devices/{id}/brightness` | `{"value": 60}` |
| POST | `/api/scenes/all-off` | – |
| POST | `/api/discover` | – |
| GET | `/api/appliances` | – |
| GET | `/api/climate` | – (radiators + gateway warning) |
| POST | `/api/climate/{entity_id}/state` | `{"on": true}` (`null` toggles) |
| POST | `/api/climate/{entity_id}/temperature` | `{"value": 19.5}` |
| GET | `/api/ha/areas` | – (HA floors + areas) |
| GET/PUT | `/api/heating/schedule` | the schedule JSON |
| GET/PUT/DELETE | `/api/away` | `{"from", "until", "cap_c"}` (out-of-home plan) |
| GET | `/api/cameras` | – |
| GET | `/api/cameras/{id}/live?q=hd\|sd` | – (MJPEG stream) |
| GET | `/api/cameras/{id}/snapshot?res=low\|high` | – (JPEG) |
| WS | `/ws` | pushes `devices`, `events`, `event`, `climate`, `away` messages |

## Mobile app

Ionic Angular + Capacitor app in [`app/`](app/README.md) (iOS + Android): login, Home, Energy and Devices tabs, on top of the API below.

## Mobile app API (`/api/v1`)

Same features as the web dashboard, for the iOS/Android app. Interactive docs: `http://<server>:8811/docs` (browser login).

**Postman:** import `postman/home-dashboard.postman_collection.json` and `postman/home-dashboard.postman_environment.json`, set `password` in the environment, run **Auth > Login**. The collection sends the Bearer token, refreshes it before it expires, fetches stream tokens for camera URLs, and the *List* requests fill in device/heater/camera ids.

**Auth** (same user as the web login, `DASHBOARD_USER` / `DASHBOARD_PASS`):

| Call | What it does |
|---|---|
| `POST /api/v1/auth/login` `{username, password, device_name}` | → `access_token` (1 h), `refresh_token` (90 days), `session_id` |
| `POST /api/v1/auth/refresh` `{refresh_token}` | → new access + refresh token. Refresh tokens are single use: store the new one. Re-using an old one revokes the session |
| `GET /api/v1/auth/stream-token` | → 15-min read-only token for URLs that can't send headers |
| `GET /api/v1/auth/me`, `GET /api/v1/auth/sessions`, `DELETE /api/v1/auth/sessions/{id}`, `POST /api/v1/auth/logout` | session info / log out this or another phone |

Every other call sends `Authorization: Bearer <access_token>`. On a 401, refresh once and retry; if refresh fails, show the login screen. Camera images, the MJPEG live stream, recording clips and the WebSocket take `?token=<stream token>` instead (`<img src>`, `<video src>` and WebSockets can't set headers). Changing `DASHBOARD_PASS` logs out every app. 5 wrong passwords in 5 minutes from one IP block logins for a while (429).

**Endpoints:** `GET /overview` (devices, heaters, appliances, recent events, cameras, price: the home screen in one call) · `GET /devices` · `POST /devices/{id}/state {on}` · `POST /devices/{id}/toggle` · `POST /devices/{id}/brightness {value}` · `POST /scenes/all-off` · `POST /discover` · `GET /events` · `GET /tuya` · `POST /tuya/{id}/state {on}` · `POST /tuya/{id}/boost {minutes}` · `GET /appliances` · `GET /energy` · `GET /climate` · `POST /climate/{id}/state {on}` · `POST /climate/{id}/temperature {value}` · `GET /ha/areas` · `GET/PUT /heating/schedule` · `GET/PUT/DELETE /away` · `GET /cameras` · `GET /cameras/{id}/snapshot` · `GET /cameras/{id}/live?q=hd|sd` · `GET /cameras/{id}/recordings[?dir=]` · `GET /cameras/{id}/recordings/file?path=` (Range supported) · `GET /cameras/{id}/recordings/thumb?path=` (preview frame, cached) · `WS /api/v1/ws?token=` (live updates: `devices`, `tuya`, `appliances`, `events`, `event`, `climate`, `away` messages). All under `/api/v1`.

CORS allows the Capacitor/Ionic origins (`capacitor://localhost`, `http://localhost`, `http://localhost:8100` for `ionic serve`); change with `API_CORS_ORIGINS`. Tokens are signed with a key generated in `data/.api_secret` (or `API_SECRET`).

## Troubleshooting

- **Duplicated devices after the router restarted**: when DHCP hands out new IPs, each device is found again at its new address and the old entry would linger as an offline ghost. Duplicates are now dropped automatically on rediscovery (every 5 minutes, or press **Rediscover**); restarting the dashboard also clears them. Give the devices DHCP reservations to avoid the shuffle altogether.
- **No devices**: broadcast discovery doesn't cross VLANs or Docker bridge networks. Set `TAPO_HOSTS=192.168.1.20,...` (include the H100) and give the devices DHCP reservations.
- **Auth errors**: use your Tapo app email and password. Quote any special characters in `.env`.
- **Empty S200B cards / no presses**: run `python discover.py` and check whether the button lists `trigger logs`. If it doesn't, your python-kasa version may name the module differently.
- **Pin versions**: firmware or library updates can break the local protocol. Test before you upgrade.
- **`IoT Core service subscription has expired`** (heater energy import stops, log says `Energy history: Tuya cloud: statistics: IoT Core service subscription has expired`): Tuya's free cloud trial lapses roughly every **6 months** (last renewed 2026-11-09, so expect it around **May 2027**). Renew it for free: log in at <https://platform.tuya.com> with the developer account from the tinytuya wizard → **Cloud → Cloud Services → IoT Core → My Subscriptions** → **Extend Trial Period** and fill the short form (personal/testing). No config changes needed; the dashboard retries hourly and backfills the last 7 days from the device log, so renew within a week of it breaking and no chart data is lost. Heater control, boost and live power are local and keep working meanwhile.

## SmartThings auto-renewing login (OAuth)

Personal access tokens die after 24 h. With OAuth, the backend refreshes the access token before it expires and stores the rotated refresh token in `.smartthings_tokens.json`. You log in once.

1. Install the SmartThings CLI: `npm install -g @smartthings/cli`
2. `smartthings apps:create` → choose **OAuth-In App**. Give it any name, pick the scope `r:devices:*`, and add the redirect URI `https://httpbin.org/get`.
3. Copy the **OAuth Client Id** and **Client Secret** it prints (the secret is shown only once) into `.env` as `SMARTTHINGS_CLIENT_ID` / `SMARTTHINGS_CLIENT_SECRET`, then restart.
4. On the dashboard, under Appliances, click **Open SmartThings login** and allow access. You'll land on httpbin.org with `code=…` in the address. Paste that whole address into the box and press **Connect**.

If the dashboard is off for more than ~29 days, the refresh token expires and the Connect box comes back.

## Immersion heater (Tuya / Smart Life, local)

1. Run `python -m tinytuya wizard` in this folder. It writes `devices.json` (git-ignored, holds the local keys).
2. Restart. Every device in `devices.json` gets a card under Appliances.

- **Boost 30/60/90**: turns the heater on and sets the plug's *own* countdown, so it switches off on time even if the dashboard is down. **Cancel timer** clears it.
- **Status**: *Heating* (drawing > 300 W), *Hot water ready* (the switch is on but the tank thermostat has cut the element), *On*, *Off*.
- **Energy**: worked out from live power, stored per day in `.tuya_energy.json`. Set `ELECTRICITY_PRICE` to show cost.
- **Safety cap**: `HEATER_MAX_ON_MINUTES` (default 180) switches it off if it stays on without a timer.
- **Events / actions**: `heating`, `hot_water_ready`, `safety_off` (in Activity) plus `on`/`off`. In `actions.json`, `{"boost": {"Agua caliente": 30}}` works from any trigger, e.g. an S200B double press.
- If the plug moves IP, it's found again by broadcast after a few failed polls. Re-run the wizard if you re-pair it in Smart Life, since that changes its key.

## Radiators (Home Assistant + TermoWeb)

The electric radiators are driven through **Home Assistant**, which the dashboard mirrors live over HA's WebSocket API. Requirements:

- A Home Assistant server (here it runs on the same box as the dashboard).
- A TermoWeb radio gateway paired with the heaters, integrated into HA with [ha-termoweb](https://github.com/ha-termoweb/ha-termoweb). It creates one `climate` entity per heater plus its temperature/energy/power sensors.

Setup:

1. In HA, assign each heater to an **area** (and optionally a floor) — the dashboard uses the area as the heater's display name (e.g. *Bedroom*).
2. Create a long-lived access token: HA profile → **Security** → **Long-lived access tokens**.
3. Set `HA_URL` and `HA_TOKEN` in `.env` (in `data/` on Docker) and restart.

What you get, on the web dashboard and in the app:

- A **Heating** section with one card per `climate` entity: current and target temperature, Heating/Idle/Off state, on/off switch and ± target steppers. Changes made in HA, on the heater itself or by the schedule show up live.
- **Gateway watchdog**: HA keeps climate entities "available" with stale state when the radio gateway drops, so the dashboard follows each heater's `via_device` chain and watches the hub's connectivity sensors (e.g. the gateway's *online* sensor). When the gateway is down the cards gray out and a **"Heater gateway offline"** banner shows.
- **Energy**: the heaters' kWh sensors are summed into one **Heating** series in the energy charts (from HA's long-term statistics, with guards against counter-reset artifacts), and their live W feeds the "using now" widget.
- **Out of home**: the *Out of home* button (web, in the Heating section) or card (app, Schedule tab) takes a departure, a return and a max temperature (default 15 °C). While away, any radiator target above the cap is pulled back down — manual changes included — the immersion heater stays off and the weekly schedule pauses. For the last hour before the return the immersion heater runs (using the plug's own countdown, so it's bounded even if the dashboard dies), so there's hot water on arrival. Everything resumes by itself at the return time, and the plan (stored in `data/away.json`, so it survives restarts) can be cancelled at any time from either UI.
- **Weekly schedule**: the Schedule tab (app) / Schedule button (web) edits `data/heating_schedule.json` — programs (e.g. Weekdays/Weekend) with blocks that start at a time and run until the next one, each setting per-heater targets. A server-side scheduler (30 s tick) sends the targets when a block begins, so a manual change on a radiator holds until the next block, like a classic thermostat. It keeps retrying while HA is unreachable, and the block in effect right now is highlighted in the editor. Start from `heating_schedule.example.json`.

HA is also the long-term plan for the house layout: phase 2 will map the Tapo devices onto HA's areas and retire `rooms.json`.

## Camera recordings (FTP)

The film icon on a camera opens its recordings, read from the camera's FTP server (yi-hack's `record/` folder: hour folders such as `2026Y10M09D14H/` holding clips such as `05M00S60.mp4`). The mobile app has the same browser, plus a full-screen live view that turns to landscape on a portrait phone.

- Pick a day, then an hour, then a clip — every clip shows a preview frame. **Prev/Next** (or ← →) step through clips, crossing into the next hour. **Play continuously** goes on to the next clip by itself.
- The backend streams clips from FTP with HTTP range support, so seeking works. At most 3 FTP connections are open at once.
- Previews come from the camera's sidecar `.jpg` when it saves one; otherwise the server extracts a frame with ffmpeg (reading over FTP, so only a few hundred KB move) and caches it under `data/cache/thumbs/`.
- Settings (all optional): `CAMERA_FTP_USER` (default `root`), `CAMERA_FTP_PASS` (default empty), `CAMERA_RECORD_DIR` (detected automatically), `CAMERA_FTP_PORT` (default 21).
- Troubleshooting: `GET /api/debug/camera-ftp/<camera-id>` shows what the FTP server exposes.
