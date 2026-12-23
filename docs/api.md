# PisoNet API Documentation

> **Base URL:** `http://<raspberry-pi-ip>`
> **Version:** 1.1.0

---

## Table of Contents

- [General](#general)
- [Authentication](#authentication)
- [PC Endpoints](#pc-endpoints)
- [Client Coin & Member Endpoints](#client-coin--member-endpoints)
- [Session Endpoints](#session-endpoints)
- [Admin Endpoints](#admin-endpoints)
- [Dashboard Endpoints](#dashboard-endpoints)

---

## General

### Health Check

```
GET /health
```

Returns server status. No authentication required.

**Response `200 OK`**
```json
{
  "status": "ok",
  "version": "1.1.0"
}
```

---

## Authentication

All admin API endpoints require a **Bearer token** obtained from this endpoint.
Dashboard pages use a **session cookie** (`pisonet_session`) instead.

---

### POST `/api/auth/token`

Authenticate as admin and receive a JWT access token.

**Content-Type:** `application/x-www-form-urlencoded`

**Request Body (form fields)**

| Field      | Type   | Required | Description        |
|------------|--------|----------|--------------------|
| `username` | string | ✅       | Admin username     |
| `password` | string | ✅       | Admin password     |

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/auth/token \
  -d "username=admin&password=<your-generated-password>"
```

> **Note:** The admin password is auto-generated on first startup. Check `server/.env` for the `ADMIN_PASSWORD` value.

**Response `200 OK`**
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "bearer"
}
```

**Response `401 Unauthorized`**
```json
{
  "detail": "Incorrect username or password"
}
```

> **Note:** Token expires in **8 hours**. Store it and include it as `Authorization: Bearer <token>` on all admin API requests.

---

## PC Endpoints

These endpoints are called by the **VB.NET client** running on each PC. When `CLIENT_API_KEY` is configured (via dashboard Settings), all PC endpoints require the `X-API-Key` header.

---

### POST `/api/pc/register`

Registers a PC with the server on first launch, or updates its MAC and IP on reconnect.

**Query Parameters**

| Param         | Type   | Required | Description                        |
|---------------|--------|----------|------------------------------------|
| `pc_number`   | int    | ✅       | Unique PC number (e.g. `1`, `2`)   |
| `mac_address` | string | ✅       | MAC address of the client machine  |

**Example Request**
```bash
curl -X POST "http://192.168.1.100/api/pc/register?pc_number=1&mac_address=AA:BB:CC:DD:EE:FF"
```

**Response `200 OK`**
```json
{
  "pc_id": 1,
  "pc_number": 1,
  "name": "PC-01",
  "registered": true
}
```

**Response `200 OK` (already registered — updated IP/MAC)**
```json
{
  "pc_id": 1,
  "pc_number": 1,
  "name": "PC-01",
  "registered": false
}
```

---

### POST `/api/pc/heartbeat/{pc_number}`

Sent by the client every **1 second**. Marks the PC as online and returns the current session state. If remaining time changed server-side (e.g. admin added time), the client re-syncs its local countdown here.

**Path Parameters**

| Param       | Type | Description         |
|-------------|------|---------------------|
| `pc_number` | int  | The PC's number     |

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/pc/heartbeat/1
```

**Response `200 OK` — Active session, PC unlocked**
```json
{
  "is_locked": false,
  "remaining_seconds": 1725,
  "session_token": "tok_abc123",
  "time_added_seconds": 0,
  "pending_command": null,
  "command_payload": null,
  "admin_message": null,
  "announcement": null,
  "coin_slot_enabled": true,
  "wallpaper_url": null,
  "wallpaper_hash": null,
  "membership_enabled": false,
  "absorption_enabled": false,
  "member_username": null,
  "member_balance_seconds": 0,
  "member_can_logout": false,
  "zero_time_logout_seconds": 0,
  "idle_shutdown_seconds": 0,
  "receiving_coins": false,
  "coin_progress_pesos": 0,
  "coin_progress_seconds": 0,
  "traditional_mode_enabled": false,
  "minimum_logout_minutes": 10,
  "capture_interval_ms": 0
}
```

> Every field above is read by the client (`client/PisoNetClient/Services/ApiService.vb`,
> class `HeartbeatResponse`) and **all three server variants return all of them** —
> `tools/smoke_test.py` fails if one goes missing. `traditional_mode_enabled` is only ever
> `true` on server-windows; `coin_progress_*` stay `0` there (no coin hardware);
> `capture_interval_ms` is `33` while an admin watches the PC live with FFmpeg streaming on.

> **Branch/earnings telemetry** (changed): the per-PC `branch_name`/`today_pesos`/`today_sessions`/`today_minutes` and `server_licensed` fields were removed from this response. The server now POSTs branch totals directly to `pisonex.com/api/status` on an hourly background loop (see `_hourly_status_ping_loop` in `main.py`), so the client no longer needs to forward them.

**Response `200 OK` — No session, PC locked**
```json
{
  "is_locked": true,
  "remaining_seconds": 0,
  "session_token": null,
  "time_added_seconds": 0
}
```

**Response `200 OK` — Admin just added time (client shows toast)**
```json
{
  "is_locked": false,
  "remaining_seconds": 3600,
  "session_token": "tok_abc123",
  "time_added_seconds": 1800
}
```

**Response `404 Not Found`**
```json
{
  "detail": "PC not registered"
}
```

> **v3.0 change:** `remaining_minutes` and `time_added_minutes` removed; replaced by single `remaining_seconds` and `time_added_seconds`. All time values are now seconds-based. Membership, wallpaper, coin slot, and command fields added.

> **Client behavior:** If `is_locked: true` and local timer hits zero → lock screen. If `time_added_seconds > 0` → show notification toast.

---

### GET `/api/pc/status`

> **Auth:** admin Bearer token (`POST /api/auth/token`). Anonymous calls get `401`.

Returns a list of all registered PCs with their current online/lock status. PCs that missed a heartbeat for more than `PC_HEARTBEAT_TIMEOUT` (30s) are automatically marked offline.

**Example Request**
```bash
curl http://192.168.1.100/api/pc/status -H "Authorization: Bearer <token>"
```

**Response `200 OK`**
```json
[
  {
    "pc_number": 1,
    "name": "PC-01",
    "is_online": true,
    "is_locked": false,
    "ip_address": "192.168.1.101",
    "last_seen": "2026-03-14T10:30:00",
    "remaining_seconds": 1725
  },
  {
    "pc_number": 2,
    "name": "PC-02",
    "is_online": false,
    "is_locked": true,
    "ip_address": "192.168.1.102",
    "last_seen": "2026-03-14T09:15:00",
    "remaining_seconds": 0
  }
]
```

---

### POST `/api/pc/{pc_number}/screenshot`

Client uploads a JPEG screenshot every 3 seconds (default, configurable 3-60s) for live monitoring in the dashboard. Stored in memory only (not persisted to disk).

**Path Parameters**

| Param       | Type | Description     |
|-------------|------|-----------------|
| `pc_number` | int  | The PC's number |

**Headers**

| Header         | Value              |
|----------------|--------------------|
| `Content-Type` | `image/jpeg`       |

**Body:** Raw JPEG binary (max **2 MB**)

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/pc/1/screenshot \
  -H "Content-Type: image/jpeg" \
  --data-binary @screenshot.jpg
```

**Response `200 OK`**
```json
{
  "status": "ok"
}
```

**Response `413`**
```json
{
  "detail": "Screenshot too large (max 2 MB)"
}
```

---

### POST `/api/pc/{pc_number}/lock`

> **Auth:** admin Bearer token. Anonymous calls get `401` (previously anyone on the LAN could lock PCs).

Ends the active session and immediately locks the PC.

**Path Parameters**

| Param       | Type | Description     |
|-------------|------|-----------------|
| `pc_number` | int  | The PC's number |

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/pc/1/lock -H "Authorization: Bearer <token>"
```

**Response `200 OK`**
```json
{
  "status": "locked",
  "pc_number": 1
}
```

---

## Client Coin & Member Endpoints

All of these are called by the VB.NET client and use the same optional
`X-API-Key` header as register/heartbeat.

| Method | Path | Body | Notes |
|--------|------|------|-------|
| POST | `/api/pc/{n}/request-coins` | — | User pressed "Insert Coin" / "＋ Add Time". Opens the coin slot for this PC. `503` when the server has no coin hardware (Windows / dev), `409` when the slot is busy with another PC, `403` in Traditional Café Mode (server-windows). |
| POST | `/api/pc/{n}/done-coins` | — | User pressed "Done inserting coins". Flushes pending pulses and closes the slot. |
| POST | `/api/pc/{n}/metrics` | JSON object | Performance snapshot (~every 10 s). Stored in memory only. |
| POST | `/api/pc/{n}/screenshot` | JPEG bytes (≤ 2 MB) | Monitoring snapshot (default every 1 s). Stored in memory only. |
| POST | `/api/member/login` | `{pc_number, username, password}` | Returns `{success, balance_seconds, absorbed_seconds, must_change_password, error}`. |
| POST | `/api/member/change-password` | `{pc_number, new_password, old_password?}` | Forced after first login with an admin-issued temp password (`old_password` omitted), or voluntary from the tray (`old_password` required). 6–128 chars. |
| POST | `/api/member/logout` | `{pc_number}` | Returns `{success, remaining_seconds, deducted_seconds, error}`. |
| GET | `/api/member/status/{n}` | — | Member bound to that PC, if any. |

> **Removed:** `POST /api/member/register`. Members are created only by an admin from
> the dashboard (`POST /dashboard/api/membership/create-member`), which returns a
> one-time temp password. This now applies to **all three** server variants.

---

## Session Endpoints

> **Auth:** every `/api/session/*` endpoint requires an admin Bearer token
> (`POST /api/auth/token`). They used to be open, which let anyone on the café LAN
> grant themselves free time. Nothing in the client, dashboard or hardware code calls
> them — they exist for scripts/integrations.

---

### POST `/api/session/add-time`

Adds time to a PC by converting pesos to seconds using the configured coin rates (greedy algorithm). For scripts/integrations (the hardware controller calls `SessionService` directly, not this endpoint).

**Content-Type:** `application/json`

**Request Body**

| Field       | Type | Required | Description                         |
|-------------|------|----------|-------------------------------------|
| `pc_number` | int  | ✅       | Target PC number                    |
| `pesos`     | int  | ✅       | Amount inserted (e.g. `5`, `10`)    |

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/session/add-time \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"pc_number": 1, "pesos": 5}'
```

**Response `200 OK`**
```json
{
  "pc_number": 1,
  "pesos_added": 5,
  "seconds_added": 1800,
  "total_seconds": 3600,
  "session_token": "tok_abc123"
}
```

**Response `404 Not Found`**
```json
{
  "detail": "PC 1 not found"
}
```

**Response `400 Bad Request`** (no matching coin rate)
```json
{
  "detail": "No rate configured for ₱5"
}
```

---

### GET `/api/session/{pc_number}`

Returns the current session status for a PC.

**Path Parameters**

| Param       | Type | Description     |
|-------------|------|-----------------|
| `pc_number` | int  | The PC's number |

**Example Request**
```bash
curl http://192.168.1.100/api/session/1
```

**Response `200 OK` — Active session**
```json
{
  "has_session": true,
  "remaining_seconds": 1725,
  "granted_seconds": 3600,
  "started_at": "2026-03-14T10:00:00",
  "session_token": "tok_abc123"
}
```

**Response `200 OK` — No active session**
```json
{
  "has_session": false,
  "remaining_seconds": 0,
  "granted_seconds": 0,
  "started_at": null,
  "session_token": null
}
```

---

### POST `/api/session/{pc_number}/end`

Ends the active session and locks the PC.

**Path Parameters**

| Param       | Type | Description     |
|-------------|------|-----------------|
| `pc_number` | int  | The PC's number |

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/session/1/end
```

**Response `200 OK`**
```json
{
  "status": "session ended",
  "pc_number": 1
}
```

---

## Admin Endpoints

> **Authentication required.** Include `Authorization: Bearer <token>` on every request.

---

### GET `/api/admin/earnings`

Returns total revenue for the last N days.

**Query Parameters**

| Param  | Type | Default | Description              |
|--------|------|---------|--------------------------|
| `days` | int  | `30`    | Look-back period in days |

**Example Request**
```bash
curl http://192.168.1.100/api/admin/earnings?days=7 \
  -H "Authorization: Bearer eyJhbGci..."
```

**Response `200 OK`**
```json
{
  "total_pesos": 1250,
  "total_transactions": 87,
  "period_days": 7
}
```

---

### GET `/api/admin/earnings/daily`

Returns per-day earnings breakdown for charting.

**Query Parameters**

| Param  | Type | Default | Description              |
|--------|------|---------|--------------------------|
| `days` | int  | `7`     | Number of days to return |

**Example Request**
```bash
curl http://192.168.1.100/api/admin/earnings/daily?days=7 \
  -H "Authorization: Bearer eyJhbGci..."
```

**Response `200 OK`**
```json
[
  { "date": "2026-03-08", "total_pesos": 150, "transactions": 10 },
  { "date": "2026-03-09", "total_pesos": 200, "transactions": 14 },
  { "date": "2026-03-10", "total_pesos": 175, "transactions": 12 },
  { "date": "2026-03-11", "total_pesos": 225, "transactions": 16 },
  { "date": "2026-03-12", "total_pesos": 190, "transactions": 13 },
  { "date": "2026-03-13", "total_pesos": 160, "transactions": 11 },
  { "date": "2026-03-14", "total_pesos": 150, "transactions": 11 }
]
```

---

### GET `/api/admin/transactions`

Returns paginated list of coin transactions, newest first.

**Query Parameters**

| Param    | Type | Default | Description               |
|----------|------|---------|---------------------------|
| `limit`  | int  | `100`   | Max records to return     |
| `offset` | int  | `0`     | Skip first N records      |

**Example Request**
```bash
curl "http://192.168.1.100/api/admin/transactions?limit=10&offset=0" \
  -H "Authorization: Bearer eyJhbGci..."
```

**Response `200 OK`**
```json
[
  {
    "id": 42,
    "pc_id": 1,
    "amount_php": 10,
    "seconds_added": 3600,
    "created_at": "2026-03-14T10:05:00"
  },
  {
    "id": 41,
    "pc_id": 3,
    "amount_php": 5,
    "seconds_added": 1800,
    "created_at": "2026-03-14T09:45:00"
  }
]
```

---

### GET `/api/admin/rates`

Returns all active coin rates ordered by peso amount.

**Example Request**
```bash
curl http://192.168.1.100/api/admin/rates \
  -H "Authorization: Bearer eyJhbGci..."
```

**Response `200 OK`**
```json
[
  { "id": 1, "pesos": 5,  "seconds": 1800, "label": "₱5 = 30 minutes",  "is_active": true },
  { "id": 2, "pesos": 10, "seconds": 3600, "label": "₱10 = 60 minutes", "is_active": true }
]
```

---

### POST `/api/admin/rates`

Creates a new coin rate. If a rate for the same peso amount already exists, the old one is deactivated.

**Content-Type:** `application/json`

**Request Body**

| Field     | Type   | Required | Description                        |
|-----------|--------|----------|------------------------------------|
| `pesos`   | int    | ✅       | Coin denomination (e.g. `5`)       |
| `seconds` | int    | ✅       | Seconds granted (e.g. `1800`)      |
| `label`   | string | ❌       | Display label; auto-generated if omitted |

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/admin/rates \
  -H "Authorization: Bearer eyJhbGci..." \
  -H "Content-Type: application/json" \
  -d '{"pesos": 5, "seconds": 1800}'
```

**Response `200 OK`**
```json
{
  "id": 3,
  "pesos": 5,
  "seconds": 1800,
  "label": "₱5 = 30 minutes",
  "is_active": true
}
```

---

### DELETE `/api/admin/rates/{rate_id}`

Soft-deletes a coin rate (marks `is_active = false`).

**Path Parameters**

| Param     | Type | Description              |
|-----------|------|--------------------------|
| `rate_id` | int  | ID of the rate to delete |

**Example Request**
```bash
curl -X DELETE http://192.168.1.100/api/admin/rates/1 \
  -H "Authorization: Bearer eyJhbGci..."
```

**Response `200 OK`**
```json
{
  "status": "deleted"
}
```

---

### POST `/api/admin/pc/add-time`

Admin manually adds time to a PC without going through coin conversion.

**Content-Type:** `application/json`

**Request Body**

| Field       | Type | Required | Description                        |
|-------------|------|----------|------------------------------------|
| `pc_number` | int  | ✅       | Target PC number                   |
| `seconds`   | int  | ✅       | Seconds to add (e.g. `1800`)       |

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/admin/pc/add-time \
  -H "Authorization: Bearer eyJhbGci..." \
  -H "Content-Type: application/json" \
  -d '{"pc_number": 2, "seconds": 1800}'
```

**Response `200 OK`**
```json
{
  "pc_number": 2,
  "seconds_added": 1800,
  "total_seconds": 5400
}
```

---

### POST `/api/admin/pc/{pc_number}/lock`

End session and lock a PC immediately.

**Path Parameters**

| Param       | Type | Description     |
|-------------|------|-----------------|
| `pc_number` | int  | The PC's number |

**Example Request**
```bash
curl -X POST http://192.168.1.100/api/admin/pc/2/lock \
  -H "Authorization: Bearer eyJhbGci..."
```

**Response `200 OK`**
```json
{
  "status": "locked"
}
```

---

### GET `/api/admin/logs`

Returns system logs with optional filtering.

**Query Parameters**

| Param    | Type   | Default | Description                                       |
|----------|--------|---------|---------------------------------------------------|
| `limit`  | int    | `200`   | Max log entries to return                         |
| `level`  | string | `null`  | Filter by level: `INFO`, `WARNING`, `ERROR`       |
| `source` | string | `null`  | Filter by source: `hardware`, `api`, `session`    |

**Example Request**
```bash
curl "http://192.168.1.100/api/admin/logs?level=ERROR&limit=50" \
  -H "Authorization: Bearer eyJhbGci..."
```

**Response `200 OK`**
```json
[
  {
    "id": 199,
    "level": "ERROR",
    "source": "hardware",
    "message": "Error processing ₱5 for PC 02: connection timeout",
    "created_at": "2026-03-14T10:22:00"
  }
]
```

---

### DELETE `/api/admin/logs`

Deletes system logs older than N days.

**Query Parameters**

| Param  | Type | Default | Description                       |
|--------|------|---------|-----------------------------------|
| `days` | int  | `30`    | Delete logs older than this many days |

**Example Request**
```bash
curl -X DELETE "http://192.168.1.100/api/admin/logs?days=7" \
  -H "Authorization: Bearer eyJhbGci..."
```

**Response `200 OK`**
```json
{
  "deleted": 142
}
```

---

## Dashboard Endpoints

The dashboard is a **server-rendered** web UI (Jinja2 + HTMX) accessible via browser. Authentication uses a session cookie (`pisonet_session`) set on login.

---

### POST `/dashboard/login`

**Content-Type:** `application/x-www-form-urlencoded`

| Field      | Type   | Description      |
|------------|--------|------------------|
| `username` | string | Admin username   |
| `password` | string | Admin password   |

On success: redirects to `/dashboard`, sets `pisonet_session` cookie (HTTPOnly, SameSite=lax, 8h expiry).
On failure: re-renders login page with error message.

---

### GET `/dashboard/monitor/status`

Used by the monitor page (HTMX polling) to refresh PC live status.

**Response `200 OK`**
```json
[
  {
    "pc_number": 1,
    "name": "PC-01",
    "is_online": true,
    "is_locked": false,
    "remaining_seconds": 1725,
    "has_screenshot": true
  }
]
```

---

### GET `/dashboard/api/pc/{pc_number}/screenshot`

Returns the latest in-memory JPEG screenshot for a PC.

**Response:** Binary JPEG (`image/jpeg`), `Cache-Control: no-store`

---

### POST `/dashboard/api/pc/add-time`

Same as `POST /api/admin/pc/add-time` but authenticated via session cookie (for dashboard UI use).

---

### POST `/dashboard/api/pc/{pc_number}/lock`

Same as `POST /api/admin/pc/{pc_number}/lock` but authenticated via session cookie.

---

### POST `/dashboard/api/pc/{pc_number}/wake`

Wake-on-LAN: broadcasts the magic packet to the MAC address the PC registered
with. Admin or cashier. `200 {"status": "sent", "pc_number": 1, "already_online": false}`;
`404` unknown PC; `422` the PC never reported a usable MAC (turn it on by hand once).

### POST `/dashboard/api/pcs/wake-all`

Sends the wake signal to every **offline** PC with a known MAC.
`200 {"status": "sent", "sent_count": 3, "no_mac_count": 1}`.

---

### POST `/dashboard/api/pc/{pc_number}/edit`

Change the name and MAC address of a PC. Admin only. Body: `{"name": "VIP 1", "mac_address": "AA:BB:CC:DD:EE:FF"}`.
`200 {"pc_number": 1, "name": "VIP 1", "mac_address": "AA:BB:CC:DD:EE:FF"}`; `409` another PC has that MAC;
`422` empty name or bad MAC.

### DELETE `/dashboard/api/pc/{pc_number}`

Remove a PC that is off and has no time. Admin only. Its sales stay in the reports; the PC returns if it
connects again. `409` when it is on or has time left.

### POST `/dashboard/api/pc/{pc_number}/pause` · `/resume` · `/transfer`

Pause the time, continue it, or move it to a free PC (`{"to_pc": 4}`). Permission `pause_transfer`.
`409` with the reason when it is not possible.

### POST `/dashboard/api/transactions/{id}/void`

Body `{"reason": "typed the wrong amount"}`. `200 {"status": "voided", "amount_php": 20, "seconds_taken_back": 7100}`.
Admin: any entry. Cashier: permission `void`, own entries of the last 24 hours. `409` already voided.

### Shifts and expenses

| Endpoint | Body |
|----------|------|
| POST `/dashboard/api/shift/open` | `{"opening_cash": 500}` |
| POST `/dashboard/api/shift/{id}/close` | `{"counted_cash": 1240.5, "note": ""}` → `{"expected": …, "difference": …}` |
| POST `/dashboard/api/expenses` | `{"amount": 45.5, "category": "Supplies", "note": "", "spent_on": "2026-12-23", "from_drawer": true}` |
| DELETE `/dashboard/api/expenses/{id}` | admin |
| POST `/dashboard/api/settings/receipt` | `{"name": "", "address": "", "footer": "", "width_mm": 58, "auto_print": false}`, admin |
| POST `/dashboard/api/settings/cashier-permissions` | `{"allowed": ["add_time", "lock", "pause_transfer", "void", "expenses", "announce", "coin_slot"]}`, admin |

---

### POST `/dashboard/api/security/generate-key`

Generate a new random client API key (48-char hex). Stored in DB and applied immediately (no restart needed). The key is returned once in the response for copying.

**Response `200 OK`**
```json
{
  "key": "a1b2c3d4e5f6..."
}
```

---

### POST `/dashboard/api/security/clear-key`

Disable client API key authentication. Clears the key from DB and memory immediately.

**Response `200 OK`**
```json
{
  "status": "disabled"
}
```

---

## Error Responses

All endpoints follow standard HTTP status codes:

| Status | Meaning                                  |
|--------|------------------------------------------|
| `200`  | Success                                  |
| `400`  | Bad request (invalid params or logic)    |
| `401`  | Unauthorized (missing or invalid token)  |
| `404`  | Resource not found                       |
| `413`  | Payload too large (screenshot upload)    |
| `422`  | Validation error (wrong field types)     |
| `500`  | Internal server error                    |

All error bodies follow this structure:
```json
{
  "detail": "Human-readable error message"
}
```

---

## Interactive Docs

FastAPI auto-generates interactive API docs. Open in browser while server is running:

- **Swagger UI:** `http://<pi-ip>/docs`
- **ReDoc:** `http://<pi-ip>/redoc`
