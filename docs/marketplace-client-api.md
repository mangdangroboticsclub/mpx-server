# MPX Marketplace — Client API Reference

> For web app developers building the skill marketplace + management UI.
> Base URL: `http://<gateway-host>:8080`

---

## Table of Contents

1. [Authentication](#1-authentication)
2. [Skill Discovery](#2-skill-discovery)
3. [Skill Details & Manifest](#3-skill-details--manifest)
4. [Robot Management](#4-robot-management)
5. [Skill Assignment](#5-skill-assignment)
6. [Skill Publishing (Developer)](#6-skill-publishing-developer)
7. [AWA Session Activation](#7-awa-session-activation)
8. [Appendix: Error Codes](#8-appendix-error-codes)

---

## 1. Authentication

All marketplace management endpoints require JWT auth.

### POST `/v1/auth/signup`

Register a new developer account.

**Request:**
```json
{
  "username": "my_dev",
  "password": "supersecret123"
}
```

**Constraints:**
- `username`: 3+ chars, must start with a letter, alphanumeric + `_` + `-`
- `password`: 8+ chars

**Response `201`:**

```json
{
  "status": "created",
  "username": "my_dev"
}
```

**Errors:** `409` (username taken), `422` (validation)

---

### POST `/v1/auth/login`

Authenticate and receive a JWT.

**Request:**
```json
{
  "username": "haris_dev",
  "password": "password123"
}
```

**Response `200`:**

```json
{
  "token": "eyJhbGciOiJIUzI1NiIs...",
  "expires_in": 86400
}
```

Token expires in 24 hours. Include it as `Authorization: Bearer <token>` on all management requests.

---

## 2. Skill Discovery

### GET `/v1/skills`

List all skills in the marketplace. **No auth required.**

**Response `200`:**
```json
[
  {
    "id": "haris_dev~amazon",
    "title": "Amazon Shopping",
    "skill_type": "AWA",
    "current_version": "1.0.0",
    "created_at": "2026-07-19T03:00:00+00:00"
  },
  {
    "id": "mangdang_dev~weather",
    "title": "Weather Fetcher",
    "skill_type": "WASM",
    "current_version": "0.2.0",
    "created_at": "2026-07-18T12:00:00+00:00"
  }
]
```

---

### GET `/v1/skills/{skill_id}`

Get a single skill's details. **No auth required.**

**Example:** `GET /v1/skills/haris_dev~amazon`

**Response `200`:**
```json
{
  "id": "haris_dev~amazon",
  "developer_id": 1,
  "title": "Amazon Shopping",
  "skill_type": "AWA",
  "current_version": "1.0.0",
  "source_language": "javascript",
  "created_at": "2026-07-19T03:00:00+00:00"
}
```

**Errors:** `404` (skill not found)

---

### GET `/v1/skills/{skill_id}/versions`

List all versions of a skill. **No auth required.**

**Example:** `GET /v1/skills/haris_dev~amazon/versions`

**Response `200`:**
```json
[
  {
    "version": "1.0.0",
    "gcs_artifact_path": "skills/haris_dev~amazon/versions/v1.0.0/skill.js",
    "created_at": "2026-07-19T03:00:00+00:00"
  }
]
```

---

## 3. Skill Details & Manifest

### GET `/v1/skills/{skill_id}/manifest`

Fetch the full manifest/README for a skill version. **No auth required.**

The manifest contains the human-readable description, capabilities, and metadata the UI should display so users know what a skill does.

**Query params:**
| Param | Required | Description |
|-------|----------|-------------|
| `version` | No | e.g. `"1.0.0"` or `"v1.0.0"`. Omitted → uses `current_version`. |

**Example:** `GET /v1/skills/haris_dev~amazon/manifest?version=1.0.0`

**Response `200`:** Returns the full manifest JSON. Shape is publisher-defined but **recommended fields:**
```json
{
  "name": "Amazon Shopping",
  "description": "Search and browse Amazon.com products, check prices, and add items to cart.",
  "author": "haris_dev",
  "version": "1.0.0",
  "icon_url": "https://...",
  "capabilities": ["search", "product_detail", "add_to_cart"],
  "readme": "## How to use\n\nThis skill lets your robot dog shop on Amazon...",
  "screenshots": ["https://..."],
  "tags": ["shopping", "amazon", "ecommerce"],
  "config": {
    "requires_proxy": true,
    "proxy_mode": "residential"
  }
}
```

**Errors:** `404` (skill or manifest not found)

> **💡 For the UI:** Use this endpoint to show a detail page with description, capabilities, screenshots, and README when a user is choosing a skill. Cache the result — manifests don't change between versions.

---

### GET `/v1/skills/check`

Check if a skill slug is available (for the authenticated developer). **Auth required** (Bearer token).

**Query params:** `slug` — the slug to check (e.g. `"sale"`)

**Response:**
```json
{ "exists": true, "skill_id": "haris_dev~sale" }
// or
{ "exists": false }
```

**Errors:** `401` (invalid/expired token), `422` (slug required)

---

## 4. Robot Management

### GET `/v1/robots`

List all registered robots. **No auth required.**

**Response `200`:**
```json
[
  {
    "robot_uuid": "MPX-DOG-01",
    "created_at": "2026-07-19T03:04:23+00:00",
    "last_seen_at": "2026-07-19T04:42:00+00:00"
  }
]
```

---

### GET `/v1/robots/{robot_uuid}`

Get a single robot's info. **No auth required.**

**Example:** `GET /v1/robots/MPX-DOG-01`

**Response `200`:**
```json
{
  "robot_uuid": "MPX-DOG-01",
  "created_at": "2026-07-19T03:04:23+00:00",
  "last_seen_at": "2026-07-19T04:42:00+00:00"
}
```

**Errors:** `404` (robot not found)

---

### POST `/v1/robots`

Register a new robot (provisioning tooling, not typically user-facing). **No auth required.**

**Request:**
```json
{
  "robot_uuid": "MPX-DOG-02",
  "aes_key_hex": "0000000000000000000000000000000000000000000000000000000000000001"
}
```

**Response `201`:**
```json
{ "status": "created", "robot_uuid": "MPX-DOG-02" }
```

**Errors:** `409` (already exists), `422` (validation)

---

## 5. Skill Assignment

### GET `/v1/robots/{robot_uuid}/skills`

List all skills currently assigned to a robot. **No auth required.**

**Example:** `GET /v1/robots/MPX-DOG-01/skills`

**Response `200`:**
```json
[
  {
    "skill_id": "haris_dev~amazon",
    "title": "Amazon Shopping",
    "skill_type": "AWA",
    "current_version": "1.0.0",
    "assigned_at": "2026-07-19T03:15:45+00:00"
  }
]
```

**Errors:** `404` (robot not found)

---

### POST `/v1/robots/{robot_uuid}/skills`

Assign a skill to a robot (enable it). **No auth required.**

**Request:**
```json
{
  "skill_id": "haris_dev~amazon"
}
```

**Response `201`:**
```json
{
  "status": "assigned",
  "robot_uuid": "MPX-DOG-01",
  "skill_id": "haris_dev~amazon"
}
```

**Errors:** `404` (robot or skill not found), `409` (already assigned)

---

### DELETE `/v1/robots/{robot_uuid}/skills/{skill_id}`

Remove a skill from a robot (disable/unassign). **No auth required.**

**Example:** `DELETE /v1/robots/MPX-DOG-01/skills/haris_dev~amazon`

**Response `200`:**
```json
{
  "status": "removed",
  "robot_uuid": "MPX-DOG-01",
  "skill_id": "haris_dev~amazon"
}
```

**Errors:** `404` (assignment not found)

---

## 6. Skill Publishing (Developer)

### POST `/v1/publish`

Publish a new skill or a new version of an existing skill. **Auth required** (Bearer token from the owning developer account).

**Request:**
```json
{
  "skill_id": "haris_dev~my-scraper",
  "title": "My Scraper",
  "skill_type": "AWA",
  "source_language": "javascript",
  "version": "1.0.0",
  "artifact": "<base64-encoded file content>",
  "manifest": {
    "name": "My Scraper",
    "description": "Scrapes product data from example.com",
    "capabilities": ["search", "product_detail"],
    "readme": "## Usage\n...",
    "tags": ["scraping", "example"],
    "config": {
      "requires_proxy": false
    }
  }
}
```

**Fields:**
| Field | Required | Notes |
|-------|----------|-------|
| `skill_id` | ✅ | Format: `{username}~{slug}`. Slug must match `[a-zA-Z][a-zA-Z0-9_-]*` |
| `title` | ✅ | Human-readable name |
| `skill_type` | ✅ | `WASM` or `AWA` |
| `source_language` | No | Default `"unknown"` |
| `version` | ✅ | Semver `X.Y.Z` — must be higher than current if re-publishing |
| `artifact` | ✅ | Base64-encoded file (`.wasm` for WASM, `.js` for AWA) |
| `manifest` | No | Full JSON manifest — the README/description lives here |

**Response `200` (new version) / `201` (first publish):**
```json
{
  "status": "published",
  "skill_id": "haris_dev~my-scraper",
  "version": "1.0.0",
  "path": "skills/haris_dev~my-scraper/versions/v1.0.0/skill.js"
}
```

**Errors:** `401` (invalid token), `409` (version must be higher than current), `422` (validation)

---

## 7. AWA Session Activation

These endpoints live on the **AWA worker service** at `http://<awa-host>:9808/v1/awa/`.

All require auth (`Authorization` header — same JWT as marketplace).

### POST `/v1/awa/session/start`

Create a new browser session for a skill. The worker loads the skill manifest + script from GCS, starts an isolated browser page, and prepares an isolate sandbox.

**Request:**
```json
{
  "skill_id": "haris_dev~mrbeast",
  "version": "v1.0.0",
  "capabilities": ["search"]
}
```

**Response `200`:**
```json
{
  "sessionId": "abc123...",
  "domain": "haris_dev~mrbeast",
  "capabilities": ["search", "product_detail"],
  "createdAt": 1700000000000,
  "idleTimeoutMs": 900000
}
```

**Errors:** `400` (validation), `404` (skill/script not found), `422` (capabilities not in manifest), `503` (overloaded)

---

### POST `/v1/awa/session/{sessionId}/action`

Dispatch an action to an active session. The action must be one of the capabilities declared in the skill's manifest.

**Request:**
```json
{
  "action": "search",
  "params": {
    "query": "naruto branded items"
  }
}
```

**Response `200`:**
```json
{
  "status": "success",
  "data": {
    "results": [...],
    "pageUrl": "https://..."
  },
  "sessionId": "abc123..."
}
```

**Blocked response (bot detection):**
```json
{
  "status": "blocked",
  "data": {
    "detection": ["captcha", "ip_block"],
    "blockedBy": "amazon.com"
  },
  "sessionId": "abc123...",
  "_warning": {
    "type": "BOT_DETECTION",
    "message": "Amazon blocked this request — configure PROXY_MODE=residential"
  }
}
```

**Errors:** `404` (session not found/expired), `400` (validation)

---

### POST `/v1/awa/session/{sessionId}/end`

End a session and release all resources (browser page + isolate).

**Response `200`:**
```json
{
  "status": "closed",
  "sessionId": "abc123...",
  "duration": 120
}
```

---

### GET `/v1/awa/session/{sessionId}`

Get current session status (alive, idle time, etc.).

**Response `200`:**
```json
{
  "id": "abc123...",
  "domain": "haris_dev~mrbeast",
  "status": "active",
  "idleMs": 45000,
  "createdAt": 1700000000000
}
```

---

### POST `/v1/awa/execute` (Legacy)

One-shot execution (no persistent session). Kept for backward compatibility.

**Request:**
```json
{
  "skill_id": "haris_dev~mrbeast",
  "version": "v1.0.0",
  "sku": "B0EXAMPLE",
  "targetUrl": "https://...",
  "quantity": 1,
  "options": {}
}
```

---

## 8. Appendix: Error Codes

| HTTP | Error | Meaning |
|------|-------|---------|
| 400 | `invalid JSON` | Request body not parseable |
| 401 | `missing or invalid Authorization header` | No JWT or bad JWT |
| 401 | `token expired` | JWT expired (>24h) |
| 401 | `invalid credentials` | Wrong username/password |
| 404 | `skill not found` | Skill ID doesn't exist |
| 404 | `robot not found` | Robot UUID doesn't exist |
| 404 | `manifest not found` | No manifest.json at GCS path |
| 404 | `SessionNotFound` | AWA session expired or never created |
| 409 | `username already taken` | Signup with existing username |
| 409 | `version must be greater than current` | Publish version not a bump |
| 409 | `already assigned` | Skill already on this robot |
| 422 | validation errors | Missing fields, bad format |
| 500 | `manifest is not valid JSON` | GCS manifest parse error |
| 503 | `Overloaded` | AWA worker at capacity |

---

## Typical UI Flows

### Flow A: User browses marketplace
1. `GET /v1/skills` → list cards
2. User clicks a card → `GET /v1/skills/{id}` + `GET /v1/skills/{id}/manifest` → detail page with README

### Flow B: User enables a skill on their robot
1. `GET /v1/robots/{uuid}/skills` → what's already enabled
2. `POST /v1/robots/{uuid}/skills` `{"skill_id": "haris_dev~amazon"}` → enable it
3. `DELETE /v1/robots/{uuid}/skills/{skill_id}` → disable it

### Flow C: Developer publishes a skill
1. `POST /v1/auth/signup` → register
2. `POST /v1/auth/login` → get JWT
3. `POST /v1/publish` → publish with manifest
