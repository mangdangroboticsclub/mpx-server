from __future__ import annotations

import hashlib
import hmac
import json
import logging
import asyncio
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import asyncpg
import httpx
import jwt as pyjwt
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from google.cloud import storage as gcs_storage

from config import db_settings, storage_settings
from crypto import build_downstream_frame, build_downstream_frame_with_iv, decrypt_frame, load_keys_from_db, lookup_key_by_uuid, encrypt_wasm_for_robot
from robots import router as robots_router, init as init_robots
from marketplace import router as marketplace_router, init as init_marketplace
from fx import display_price_for, init as init_fx, normalise_currency
from checkout import router as checkout_router
from openclaw import openclaw_process, openclaw_process_stream, send_lua_output, shutdown_client
import robot_rpc
from robot_rpc import router as robot_rpc_router

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("core_gateway")

# ---------------------------------------------------------------------------
# Global pool / client references
# ---------------------------------------------------------------------------
pg_pool: asyncpg.Pool | None = None
gcs_client: gcs_storage.Client | None = None


async def get_pg_pool() -> asyncpg.Pool:
    global pg_pool
    if pg_pool is None:
        pg_pool = await asyncpg.create_pool(
            host=db_settings.host,
            port=db_settings.port,
            user=db_settings.user,
            password=db_settings.password,
            database=db_settings.db_name,
            min_size=1,
            max_size=5,
        )
    return pg_pool


def get_gcs_client() -> gcs_storage.Client:
    global gcs_client
    if gcs_client is None:
        gcs_client = gcs_storage.Client(
            project="openclaw-dev",
            client_options={"api_endpoint": storage_settings.endpoint},
        )
    return gcs_client


# ---------------------------------------------------------------------------
# Helper: verify pbkdf2_sha256 hash
# ---------------------------------------------------------------------------
def make_pbkdf2_sha256(password: str) -> str:
    """Hash a password using pbkdf2_sha256 and return the stored hash format."""
    import os as _os
    algorithm = "pbkdf2_sha256"
    iterations = 100000
    salt = _os.urandom(16).hex()
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations,
    )
    return f"{algorithm}${iterations}${salt}${digest.hex()}"


def verify_pbkdf2_sha256(password: str, stored_hash: str) -> bool:
    """Verify a password against a pbkdf2_sha256 hash string.

    Expected hash format::
        pbkdf2_sha256$iterations$salt$hex_digest
    """
    try:
        algorithm, iterations_str, salt, expected_hex = stored_hash.split("$", 3)
    except ValueError:
        return False
    if algorithm != "pbkdf2_sha256":
        return False
    iterations = int(iterations_str)
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations,
    )
    return hmac.compare_digest(actual.hex(), expected_hex)


# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan."""
    logger.info("Starting MPX Chat Ingress Gateway (protocol v1.0)")
    # Pre-warm the DB pool and load robot crypto keys
    pool = await get_pg_pool()
    init_robots(get_pg_pool)
    init_marketplace(get_pg_pool)
    init_fx(get_pg_pool)
    await load_keys_from_db(pool)
    yield
    logger.info("Shutting down core gateway...")
    global pg_pool, gcs_client
    if pg_pool is not None:
        await pg_pool.close()
        pg_pool = None
    if gcs_client is not None:
        gcs_client = None
    await shutdown_client()


app = FastAPI(title="MPX Chat Ingress Gateway", version="2.0.0", lifespan=lifespan)
app.include_router(robot_rpc_router)
app.include_router(robots_router)
app.include_router(marketplace_router)
app.include_router(checkout_router)


@app.get("/healthz")
async def healthz() -> JSONResponse:
    return JSONResponse({
        "status": "ok",
        "service": "core_gateway",
        "version": "2.0.0",
    })


# ---------------------------------------------------------------------------
# REST — Auth & Publish for mpx-cli
# ---------------------------------------------------------------------------


@app.get("/v1/skills/check")
async def check_skill_slug(request: Request) -> JSONResponse:
    """Check if a slug is already taken by the authenticated developer.

    Query params:
        slug (str): The slug to check (e.g., "sale")

    Returns::
        {"exists": true, "skill_id": "haris_dev~sale"}
        or
        {"exists": false}
    """
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return JSONResponse(status_code=401, content={"error": "missing or invalid Authorization header"})
    token = auth[7:]
    try:
        decoded = pyjwt.decode(token, db_settings.jwt_secret, algorithms=["HS256"])
    except pyjwt.InvalidTokenError:
        return JSONResponse(status_code=401, content={"error": "invalid token"})

    username = decoded.get("username", "")
    slug = request.query_params.get("slug", "")
    if not slug:
        return JSONResponse(status_code=422, content={"error": "slug query parameter required"})

    skill_id = f"{username}~{slug}"
    pool = await get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM marketplace_skills WHERE id = $1", skill_id,
        )

    if row:
        return JSONResponse(content={"exists": True, "skill_id": skill_id})
    return JSONResponse(content={"exists": False})


# ---------------------------------------------------------------------------
# REST — Marketplace discovery (no auth required)
# ---------------------------------------------------------------------------


@app.get("/v1/skills")
async def list_skills(currency: str | None = None) -> JSONResponse:
    """List all skills in the marketplace.

    No auth required.

    Query params:
        currency (str, optional): shopper display currency, e.g. "HKD". When it
            differs from a skill's listing currency and a rate is known, the
            skill also carries ``display_price`` — a converted quote for display
            only. The canonical ``price`` is always what checkout charges. Free
            skills and unknown currencies omit ``display_price``.

    Returns::
        [{"id", "title", "skill_type", "current_version", "created_at",
          "price": {"amount", "currency"},
          "display_price": {"amount", "currency"} | omitted}, ...]
    """
    pool = await get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, title, skill_type, current_version, created_at, "
            "price_cents, currency "
            "FROM marketplace_skills ORDER BY created_at DESC",
        )
    display_currency = normalise_currency(currency)
    skills = []
    for row in rows:
        skill = {
            "id": row["id"],
            "title": row["title"],
            "skill_type": row["skill_type"],
            "current_version": row["current_version"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "price": {
                "amount": round(row["price_cents"] / 100, 2),
                "currency": (row["currency"] or "USD").strip(),
            },
        }
        if display_currency:
            display_price = await display_price_for(
                row["price_cents"], skill["price"]["currency"], display_currency,
            )
            if display_price is not None:
                skill["display_price"] = display_price
        skills.append(skill)
    return JSONResponse(content=skills)


@app.get("/v1/skills/{skill_id}/versions")
async def list_skill_versions(skill_id: str) -> JSONResponse:
    """List all versions of a specific skill.

    No auth required.

    Returns::
        [{"version", "gcs_artifact_path", "created_at"}, ...]
    """
    pool = await get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT version, gcs_artifact_path, created_at "
            "FROM skill_versions WHERE skill_id = $1 "
            "ORDER BY created_at DESC",
            skill_id,
        )
    versions = [
        {
            "version": row["version"],
            "gcs_artifact_path": row["gcs_artifact_path"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        }
        for row in rows
    ]
    return JSONResponse(content=versions)


@app.get("/v1/skills/{skill_id}/manifest")
async def get_skill_manifest(skill_id: str, version: str | None = None) -> JSONResponse:
    """Get the manifest for a specific skill version.

    No auth required. If version is omitted, uses the current_version from
    marketplace_skills.

    Query params:
        version (str, optional): e.g., "v1.0.0"

    Returns::
        The manifest JSON content directly.
    """
    if not version:
        pool = await get_pg_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT current_version FROM marketplace_skills WHERE id = $1",
                skill_id,
            )
        if row is None:
            return JSONResponse(status_code=404, content={"error": "skill not found"})
        version = f"v{row['current_version']}"
    else:
        # Ensure it starts with v
        if not version.startswith("v"):
            version = f"v{version}"

    manifest_path = f"skills/{skill_id}/versions/{version}/manifest.json"
    logger.info("Fetching manifest from gs://%s/%s", storage_settings.bucket, manifest_path)

    client = get_gcs_client()
    bucket = client.bucket(storage_settings.bucket)
    blob = bucket.blob(manifest_path)

    if not blob.exists():
        return JSONResponse(
            status_code=404,
            content={"error": f"manifest not found at {manifest_path}"},
        )

    manifest_bytes = blob.download_as_bytes()
    try:
        manifest_data = json.loads(manifest_bytes)
    except json.JSONDecodeError:
        return JSONResponse(
            status_code=500,
            content={"error": "manifest is not valid JSON"},
        )

    return JSONResponse(content=manifest_data)


@app.get("/v1/skills/{skill_id}")
async def get_skill(skill_id: str, currency: str | None = None) -> JSONResponse:
    """Get a single skill by its ID, including current_version.

    No auth required.

    Query params:
        currency (str, optional): shopper display currency — same semantics as
            ``GET /v1/skills`` (adds ``display_price`` when a conversion
            applies).

    Returns::
        {"id", "title", "skill_type", "current_version", "created_at", ...}
    """
    pool = await get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, developer_id, title, skill_type, current_version, source_language, "
            "price_cents, currency, created_at "
            "FROM marketplace_skills WHERE id = $1",
            skill_id,
        )
    if row is None:
        return JSONResponse(status_code=404, content={"error": "skill not found"})

    skill = {
        "id": row["id"],
        "developer_id": row["developer_id"],
        "title": row["title"],
        "skill_type": row["skill_type"],
        "current_version": row["current_version"],
        "source_language": row["source_language"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "price": {
            "amount": round(row["price_cents"] / 100, 2),
            "currency": (row["currency"] or "USD").strip(),
        },
    }
    display_currency = normalise_currency(currency)
    if display_currency:
        display_price = await display_price_for(
            row["price_cents"], skill["price"]["currency"], display_currency,
        )
        if display_price is not None:
            skill["display_price"] = display_price
    return JSONResponse(content=skill)


@app.patch("/v1/skills/{skill_id}")
async def update_skill(skill_id: str, request: Request) -> JSONResponse:
    """Update a skill's listing metadata: title, price, currency.

    Portal/admin-facing (same trust level as the other write routes the
    portal uses — the portal session is the gate). Only mutable listing
    fields are editable: skill_id, skill_type, source_language, developer
    and version are immutable here (new versions go through POST /v1/publish).

    Body (any subset; at least one field required)::
        {
          "title": "Awesome Frontflip",
          "price_cents": 499,                        # integer cents (canonical)
          "price": {"amount": 4.99, "currency": "USD"},  # alternative form
          "currency": "USD"
        }

    Returns:: the updated skill (same shape as GET /v1/skills/{skill_id}).
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "invalid JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "body must be a JSON object"})

    sets: list[str] = []
    values: list = []
    changes: list[str] = []

    def add(field: str, value) -> None:
        sets.append(f"{field} = ${len(values) + 1}")
        values.append(value)
        changes.append(field)

    title = body.get("title")
    if title is not None:
        if not isinstance(title, str) or not title.strip():
            return JSONResponse(
                status_code=422, content={"error": "'title' must be a non-empty string"},
            )
        title = title.strip()
        if len(title) > 150:
            return JSONResponse(
                status_code=422, content={"error": "'title' must be at most 150 characters"},
            )
        add("title", title)

    # Price: integer cents (canonical) or {amount, currency} convenience form.
    price_cents = body.get("price_cents")
    price_obj = body.get("price")
    if price_cents is not None and price_obj is not None:
        return JSONResponse(
            status_code=422,
            content={"error": "provide either 'price_cents' or 'price', not both"},
        )
    if price_cents is not None:
        if isinstance(price_cents, bool) or not isinstance(price_cents, int) or price_cents < 0:
            return JSONResponse(
                status_code=422,
                content={"error": "'price_cents' must be a non-negative integer"},
            )
        add("price_cents", price_cents)
    elif price_obj is not None:
        if not isinstance(price_obj, dict):
            return JSONResponse(
                status_code=422,
                content={"error": "'price' must be an object like {\"amount\": 4.99, \"currency\": \"USD\"}"},
            )
        amount = price_obj.get("amount")
        if (
            isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or amount < 0
        ):
            return JSONResponse(
                status_code=422,
                content={"error": "'price.amount' must be a non-negative number"},
            )
        add("price_cents", round(float(amount) * 100))
        cur = price_obj.get("currency")
        if cur is not None:
            if not isinstance(cur, str) or len(cur.strip()) != 3 or not cur.strip().isalpha():
                return JSONResponse(
                    status_code=422,
                    content={"error": "'currency' must be a 3-letter ISO 4217 code"},
                )
            add("currency", cur.strip().upper())

    currency = body.get("currency")
    if currency is not None:
        if not isinstance(currency, str) or len(currency.strip()) != 3 or not currency.strip().isalpha():
            return JSONResponse(
                status_code=422,
                content={"error": "'currency' must be a 3-letter ISO 4217 code"},
            )
        add("currency", currency.strip().upper())

    if not sets:
        return JSONResponse(
            status_code=422,
            content={
                "error": "nothing to update — provide 'title', 'price_cents'/'price', or 'currency'",
            },
        )

    pool = await get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM marketplace_skills WHERE id = $1", skill_id,
        )
        if row is None:
            return JSONResponse(status_code=404, content={"error": "skill not found"})

        await conn.execute(
            f"UPDATE marketplace_skills SET {', '.join(sets)} WHERE id = ${len(values) + 1}",
            *values, skill_id,
        )
        updated = await conn.fetchrow(
            "SELECT id, developer_id, title, skill_type, current_version, source_language, "
            "price_cents, currency, created_at FROM marketplace_skills WHERE id = $1",
            skill_id,
        )

    logger.info("Skill %s updated (%s)", skill_id, ", ".join(changes))
    return JSONResponse(content={
        "id": updated["id"],
        "developer_id": updated["developer_id"],
        "title": updated["title"],
        "skill_type": updated["skill_type"],
        "current_version": updated["current_version"],
        "source_language": updated["source_language"],
        "created_at": updated["created_at"].isoformat() if updated["created_at"] else None,
        "price": {
            "amount": round(updated["price_cents"] / 100, 2),
            "currency": (updated["currency"] or "USD").strip(),
        },
    })


@app.post("/v1/auth/signup")
async def auth_signup(request: Request) -> JSONResponse:
    """Register a new developer account.

    Body::
        {"username": "my_dev", "password": "***"}

    Returns::
        {"status": "created", "username": "my_dev"}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "invalid JSON"})

    username = (body.get("username", "") or "").strip()
    password = body.get("password", "")

    if not username or not password:
        return JSONResponse(status_code=422, content={"error": "username and password required"})

    if len(username) < 3:
        return JSONResponse(status_code=422, content={"error": "username must be at least 3 characters"})
    if len(password) < 8:
        return JSONResponse(status_code=422, content={"error": "password must be at least 8 characters"})

    if not re.match(r"^[a-zA-Z][a-zA-Z0-9_-]+$", username):
        return JSONResponse(status_code=422, content={
            "error": "username must start with a letter and contain only letters, numbers, underscores, and hyphens",
        })

    password_hash = make_pbkdf2_sha256(password)

    pool = await get_pg_pool()
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO users (username, password_hash) VALUES ($1, $2)",
                username, password_hash,
            )
    except asyncpg.UniqueViolationError:
        return JSONResponse(status_code=409, content={"error": f"username '{username}' is already taken"})

    logger.info("New user registered: %s", username)
    return JSONResponse(content={"status": "created", "username": username}, status_code=201)


@app.post("/v1/auth/login")
async def auth_login(request: Request) -> JSONResponse:
    """Authenticate a developer and issue a JWT.

    Body::
        {"username": "haris_dev", "password": "password123"}

    Returns::
        {"token": "<JWT>", "expires_in": 86400}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "invalid JSON"})

    username = body.get("username", "")
    password = body.get("password", "")

    if not username or not password:
        return JSONResponse(status_code=422, content={"error": "username and password required"})

    pool = await get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, password_hash FROM users WHERE username = $1", username,
        )

    if row is None:
        return JSONResponse(status_code=401, content={"error": "invalid credentials"})

    if not verify_pbkdf2_sha256(password, row["password_hash"]):
        return JSONResponse(status_code=401, content={"error": "invalid credentials"})

    now = datetime.now(tz=timezone.utc)
    payload = {
        "sub": str(row["id"]),
        "username": username,
        "iat": now,
        "exp": now.timestamp() + 86400,  # 24 hours
    }
    token = pyjwt.encode(payload, db_settings.jwt_secret, algorithm="HS256")
    return JSONResponse(content={"token": token, "expires_in": 86400})


@app.post("/v1/publish")
async def publish_skill(request: Request) -> JSONResponse:
    """Publish a skill artifact (WASM or AWA) to the unified GCS bucket.

    Requires ``Authorization: Bearer <JWT>`` obtained from ``/v1/auth/login``.

    Body (multipart / JSON)::
        {
          "skill_id": "haris_dev~my-scraper",
          "title": "My Scraper",
          "skill_type": "AWA",          # "WASM" or "AWA"
          "source_language": "javascript",
          "version": "1.0.0",           # semver — required
          "artifact": "<base64-encoded file content>",
          "manifest": { ... }            # full manifest JSON
        }
    """
    # ── Validate JWT ────────────────────────────────────────────
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return JSONResponse(status_code=401, content={"error": "missing or invalid Authorization header"})
    token = auth[7:]
    try:
        decoded = pyjwt.decode(token, db_settings.jwt_secret, algorithms=["HS256"])
    except pyjwt.ExpiredSignatureError:
        return JSONResponse(status_code=401, content={"error": "token expired"})
    except pyjwt.InvalidTokenError:
        return JSONResponse(status_code=401, content={"error": "invalid token"})

    developer_id = int(decoded["sub"])

    # ── Parse body ──────────────────────────────────────────────
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "invalid JSON"})

    skill_id = body.get("skill_id", "")
    title = body.get("title", "")
    skill_type = (body.get("skill_type", "") or "").upper()
    source_language = body.get("source_language", "unknown")
    version = (body.get("version", "") or "").strip()
    artifact_b64 = body.get("artifact", "")
    manifest_data = body.get("manifest")

    if not all([skill_id, title, artifact_b64, version]):
        return JSONResponse(status_code=422, content={"error": "skill_id, title, version, and artifact are required"})
    # CAPABILITY is the skill_type for skills that declare what they need
    # ("requires": ["sense:activity", "robot:gait"]) instead of being tied to a
    # fixed runtime. Without it here, every AI skill is rejected at publish
    # with a 422 and can never reach the marketplace.
    if skill_type not in ("WASM", "AWA", "CAPABILITY"):
        return JSONResponse(
            status_code=422,
            content={"error": "skill_type must be 'WASM', 'AWA' or 'CAPABILITY'"},
        )

    # ── Validate semver format ──────────────────────────────────
    if not re.match(r"^\d+\.\d+\.\d+$", version):
        return JSONResponse(status_code=422, content={"error": f"version '{version}' is not valid semver (expected X.Y.Z)"})
    gcs_version = f"v{version}"

    # ── Determine file extension ────────────────────────────────
    ext = "wasm" if skill_type == "WASM" else "js"
    version_dir = f"skills/{skill_id}/versions/{gcs_version}"
    artifact_path = f"{version_dir}/skill.{ext}"
    manifest_path_gcs = f"{version_dir}/manifest.json"

    # ── Decode artifact ─────────────────────────────────────────
    import base64
    try:
        file_bytes = base64.b64decode(artifact_b64)
    except Exception:
        return JSONResponse(status_code=422, content={"error": "artifact must be base64-encoded"})

    # ── Upload both artifact and manifest to GCS ────────────────
    client = get_gcs_client()
    bucket = client.bucket(storage_settings.bucket)

    blob = bucket.blob(artifact_path)
    blob.upload_from_string(file_bytes, content_type="application/octet-stream")
    logger.info("Uploaded %s to gs://%s/%s", skill_id, storage_settings.bucket, artifact_path)

    if manifest_data:
        blob_m = bucket.blob(manifest_path_gcs)
        blob_m.upload_from_string(
            json.dumps(manifest_data, ensure_ascii=False),
            content_type="application/json",
        )
        logger.info("Uploaded manifest to gs://%s/%s", storage_settings.bucket, manifest_path_gcs)

    # ── Upsert marketplace_skills + version check ───────────────
    pool = await get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, current_version FROM marketplace_skills WHERE id = $1 AND developer_id = $2",
            skill_id, developer_id,
        )

        if row is None:
            # ── New skill ───────────────────────────────────────
            await conn.execute(
                """INSERT INTO marketplace_skills
                       (id, developer_id, title, skill_type, gcs_artifact_path, source_language, current_version)
                   VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                skill_id, developer_id, title, skill_type, artifact_path, source_language, version,
            )
        else:
            # ── Existing skill — enforce version bump ───────────
            current = row["current_version"]
            current_tuple = tuple(int(x) for x in current.split("."))
            new_tuple = tuple(int(x) for x in version.split("."))
            if new_tuple <= current_tuple:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": f"version {version} must be greater than current version {current}",
                        "current_version": current,
                    },
                )

            await conn.execute(
                "UPDATE marketplace_skills SET current_version = $1, gcs_artifact_path = $2 WHERE id = $3",
                version, artifact_path, skill_id,
            )

        # ── Record the immutable version ────────────────────────
        await conn.execute(
            """INSERT INTO skill_versions (skill_id, version, gcs_artifact_path)
               VALUES ($1, $2, $3)
               ON CONFLICT (skill_id, version) DO NOTHING""",
            skill_id, version, artifact_path,
        )

    return JSONResponse(content={
        "status": "published",
        "skill_id": skill_id,
        "version": version,
        "path": artifact_path,
    })


# ===========================================================================
# WASM Deploy — Download skills from GCS and push to robot
# ===========================================================================


@app.post("/v1/robots/{robot_uuid}/deploy")
async def deploy_wasm_skills(robot_uuid: str, request: Request) -> JSONResponse:
    """Download enabled WASM skills from GCS and return the data + Lua
    commands directly in the HTTP response for the robot firmware to execute.

    The robot calls this via its marketplace_proxy HTTP client (not WebSocket),
    so the WASM binary and deploy commands are returned inline — no queue needed.

    Request body (optional)::
        {"skill_id": "haris_dev~backflipping"}   # deploy just this skill
        {}                                         # deploy all enabled WASM skills
        {"encrypted": false}                      # deploy unencrypted (dev robots)

    Returns::
        {
          "status": "success",
          "robot_uuid": "MPX-DOG-01",
          "encrypted": true,                        # whether encryption was applied
          "skills": [{
            "skill_id": "...",
            "version": "1.0.0",
            "slug": "backflipping",
            "robot_path": "/backflipping.wasm",
            "size_bytes": 20045,
            "wasm_base64": "<base64-encoded binary>",
            "encrypted": true,                      # per-skill encryption flag
            "commands": [{"type": "lua", "script": "..."}, ...]
          }]
        }
    """
    # ── Parse optional body ────────────────────────────────────
    try:
        body = await request.json()
    except Exception:
        body = {}
    filter_skill_id = body.get("skill_id", "").strip()
    encrypted = body.get("encrypted", True)  # default: encrypted

    # ── Query DB for robot + AES key + enabled WASM skills ─────
    pool = await get_pg_pool()
    async with pool.acquire() as conn:
        robot = await conn.fetchrow(
            "SELECT robot_uuid, aes_key_hex FROM robots WHERE robot_uuid = $1", robot_uuid,
        )
        if robot is None:
            return JSONResponse(status_code=404, content={"error": "robot not found"})

        robot_key_hex = robot["aes_key_hex"]

        if filter_skill_id:
            rows = await conn.fetch(
                """SELECT ms.id, ms.title, ms.current_version,
                          sv.gcs_artifact_path as version_artifact_path
                   FROM robot_skills rs
                   JOIN marketplace_skills ms ON ms.id = rs.skill_id
                   JOIN skill_versions sv ON sv.skill_id = ms.id AND sv.version = ms.current_version
                   WHERE rs.robot_uuid = $1
                     AND ms.skill_type = 'WASM'
                     AND rs.enabled = true
                     AND ms.id = $2""",
                robot_uuid, filter_skill_id,
            )
        else:
            rows = await conn.fetch(
                """SELECT ms.id, ms.title, ms.current_version,
                          sv.gcs_artifact_path as version_artifact_path
                   FROM robot_skills rs
                   JOIN marketplace_skills ms ON ms.id = rs.skill_id
                   JOIN skill_versions sv ON sv.skill_id = ms.id AND sv.version = ms.current_version
                   WHERE rs.robot_uuid = $1
                     AND ms.skill_type = 'WASM'
                     AND rs.enabled = true""",
                robot_uuid,
            )

    if not rows:
        msg = "no enabled WASM skills" + (f" matching '{filter_skill_id}'" if filter_skill_id else "")
        return JSONResponse(status_code=404, content={"error": msg, "robot_uuid": robot_uuid})

    # ── For each skill, download from GCS and package ──────────
    import base64 as _b64

    gcs = get_gcs_client()
    bucket = gcs.bucket(storage_settings.bucket)
    import anyio as _anyio

    deployed_skills: list[dict] = []

    for row in rows:
        skill_id = row["id"]
        title = row["title"]
        version = row["current_version"]
        artifact_path = row["version_artifact_path"]
        slug = skill_id.split("~", 1)[1] if "~" in skill_id else skill_id
        robot_path = f"/{slug}.wasm"  # may change to .mpxe after encryption

        logger.info("Deploying %s v%s from gs://%s/%s", skill_id, version, storage_settings.bucket, artifact_path)

        blob = bucket.blob(artifact_path)
        if not await _anyio.to_thread.run_sync(blob.exists):
            logger.warning("Artifact not found at %s — skipping %s", artifact_path, skill_id)
            deployed_skills.append({
                "skill_id": skill_id,
                "slug": slug,
                "version": version,
                "status": "skipped",
                "error": "artifact not found in GCS",
            })
            continue

        wasm_data = await _anyio.to_thread.run_sync(blob.download_as_bytes)

        # ── Encrypt if requested ─────────────────────────────────────
        skill_encrypted = encrypted
        if skill_encrypted:
            if not robot_key_hex or len(robot_key_hex) != 64:
                logger.warning(
                    "Robot %s has no valid AES key — falling back to plain deploy",
                    robot_uuid,
                )
                skill_encrypted = False
            else:
                robot_key = bytes.fromhex(robot_key_hex)
                wasm_data = encrypt_wasm_for_robot(
                    robot_uuid, robot_key, skill_id, wasm_data,
                )
                logger.info(
                    "Encrypted %s → %d bytes MPXE blob",
                    artifact_path, len(wasm_data),
                )
                robot_path = f"/{slug}.mpxe"  # encrypted extension


        # Pad to multiple of 3 so base64 has NO = padding
        # The robot's crypto.base64_decode() appears to have an off-by-one
        # with = padding — pad + strip approach avoids this entirely.
        pad_len = (3 - len(wasm_data) % 3) % 3
        if pad_len:
            wasm_padded = wasm_data + b"\x00" * pad_len
        else:
            wasm_padded = wasm_data
        wasm_b64 = _b64.b64encode(wasm_padded).decode("ascii")
        logger.info(
            "Downloaded %s (%d bytes → %d base64, padded %d→%d)",
            artifact_path, len(wasm_data), len(wasm_b64),
            len(wasm_data), len(wasm_padded),
        )

        # Verify no ]] in base64 (would break Lua [[ long string ]]
        assert "]" not in wasm_b64, f"base64 contains ]] at unexpected position"

        # Lightweight Lua commands: write the base64 WASM to LittleFS
        # The robot firmware receives these and executes them locally
        #
        # Strategy: embed full base64 in a Lua [[ long-string ]],
        # pad-strip trailing null, write to LittleFS, then run.
        commands = [
            {
                "type": "lua",
                "script": "local i = fs.info(); print('FS: ' .. i.used .. '/' .. i.total)",
            },
            {
                "type": "lua",
                "script": f"""\
do
  local b64 = [[{wasm_b64}]]
  local raw = crypto.base64_decode(b64)
  -- strip trailing null padding byte (added to avoid base64 =)
  local sz = #raw
  if sz > 0 and raw:byte(sz) == 0 then raw = raw:sub(1, sz - 1) end
  local ok = fs.write("{robot_path}", raw)
  print("write=" .. tostring(ok) .. " size=" .. #raw)
end""".strip(),
            },
            {
                "type": "lua",
                "script": f"if fs.exists('{robot_path}') then print('✓ {slug} deployed ({len(wasm_data)}b)'); wasm.run('{robot_path}', 'on_start') else print('✗ deploy failed') end",
            },
        ]

        deployed_skills.append({
            "skill_id": skill_id,
            "title": title,
            "slug": slug,
            "version": version,
            "status": "ready",
            "size_bytes": len(wasm_data),
            "robot_path": robot_path,
            "wasm_base64": wasm_b64,
            "commands": commands,
            "encrypted": skill_encrypted,
        })

    return JSONResponse(content={
        "status": "success",
        "robot_uuid": robot_uuid,
        "encrypted": encrypted,
        "skill_count": len(deployed_skills),
        "skills": deployed_skills,
    })


# ===========================================================================
# WebSocket — Encrypted Binary Frame Ingress
# ===========================================================================
# Shared WebSocket handler — both / and /v1/chat/ingress point here
# because the ESP32 firmware connects to the root path by default.
# ===========================================================================


async def _handle_ingress(socket: WebSocket) -> None:
    """Encrypted binary-frame chat ingress for MPX robots.

    Protocol (Comm.md §2–§6):
      - Each binary frame: [16B uuid][12B IV][N ciphertext][16B auth_tag]
      - Payload is AES-256-GCM encrypted with robot_uuid as AAD
      - Upstream JSON: {"type":"user_chat_input","text":"..."}
      - Downstream JSON: {"type":"chat_reply","text":"...","actions":[...]}

    Uses a **single** ``async for`` loop to receive all frames.  The first
    valid frame establishes the robot's identity (UUID + AES key); subsequent
    frames are processed uniformly.
    """
    await socket.accept()

    robot_uuid: bytes | None = None
    robot_uuid_str: str | None = None
    key: bytes | None = None

    try:
        async for message in socket.iter_bytes():
            result = decrypt_frame(message)
            if result is None:
                if robot_uuid is None:
                    # First frame must authenticate
                    logger.warning("Auth failure — dropping connection")
                    await socket.close(code=1008, reason="Auth failure")
                    return
                # Subsequent decryption failures are silently skipped
                continue

            frame_uuid, iv, plaintext = result

            # ── First valid frame — discover robot identity ──────
            if robot_uuid is None:
                robot_uuid = frame_uuid
                robot_uuid_str = robot_uuid.decode("utf-8", errors="replace").rstrip("\x00")

                key = lookup_key_by_uuid(robot_uuid)
                if key is None:
                    logger.warning("No key for %s — dropping", robot_uuid_str)
                    await socket.close(code=1008, reason="Unknown robot")
                    return

                logger.info("Robot %s connected", robot_uuid_str)

                # ── Register for capability RPC ──────────────────
                # The robot dials us, so this socket is the only way to reach
                # it. Hand robot_rpc a closure that encrypts and pushes JSON
                # down this specific connection; it is unregistered in the
                # finally block below when the socket goes away.
                _uuid_bytes = robot_uuid
                _key = key

                async def _send_downstream(payload: dict) -> None:
                    frame = build_downstream_frame(
                        _uuid_bytes, _key, json.dumps(payload).encode("utf-8"),
                    )
                    await socket.send_bytes(frame)

                robot_rpc.register_robot(robot_uuid_str, _send_downstream)

                # ── Check for queued reply from previous session ─
                queued_reply = await _check_pending_reply(
                    robot_uuid_str, key, robot_uuid, socket,
                )
                if queued_reply is not None:
                    logger.info(
                        "Delivered queued reply to %s, awaiting next message",
                        robot_uuid_str,
                    )

            # ── Process every frame (chat, Lua output, etc.) ─────
            await _process_chat_frame(
                socket, robot_uuid, robot_uuid_str, key, iv, plaintext,
            )

    except WebSocketDisconnect:
        logger.info("Robot %s disconnected", robot_uuid_str or "unknown")
    except Exception as exc:
        logger.exception("WebSocket error for %s", robot_uuid_str or "unknown")
        try:
            await socket.close(code=1011, reason="Internal error")
        except Exception:
            pass
    finally:
        # Always unregister, on every exit path. A stale entry would make
        # /rpc report the robot as connected and then hang until timeout on
        # a socket that is already closed.
        if robot_uuid_str is not None:
            robot_rpc.unregister_robot(robot_uuid_str)


# Both paths handled by the same logic — the ESP32 firmware may
# connect to "/" (default) or "/v1/chat/ingress".

@app.websocket("/")
async def chat_ingress_root(socket: WebSocket) -> None:
    await _handle_ingress(socket)


@app.websocket("/v1/chat/ingress")
async def chat_ingress(socket: WebSocket) -> None:
    await _handle_ingress(socket)


async def _check_pending_reply(
    robot_uuid_str: str,
    key: bytes,
    robot_uuid: bytes,
    socket: WebSocket,
) -> dict | None:
    """Check the bridge for a queued reply from a previous session.

    Returns the reply dict if one was found and sent, None otherwise.
    """
    try:
        from config import openclaw_settings
        base = openclaw_settings.base_url.rstrip("/")
        url = f"{base}/v1/pending/{robot_uuid_str}"
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                reply_data = resp.json()
                if isinstance(reply_data, dict) and "type" in reply_data:
                    import os
                    fresh_iv = os.urandom(12)
                    reply_json = json.dumps(reply_data)
                    frame = build_downstream_frame_with_iv(
                        robot_uuid, key, fresh_iv, reply_json.encode(),
                    )
                    await socket.send_bytes(frame)
                    logger.info(
                        "Sent queued reply to %s: %.80s",
                        robot_uuid_str,
                        reply_data.get("text", "")[:80],
                    )
                    return reply_data
    except (httpx.RequestError, Exception) as exc:
        logger.debug(
            "Pending reply check for %s: %s", robot_uuid_str, exc,
        )
    return None


async def _process_chat_frame(
    socket: WebSocket,
    robot_uuid: bytes,
    robot_uuid_str: str,
    key: bytes,
    iv: bytes,
    plaintext: bytes,
) -> None:
    """Decrypt, route to OpenClaw via streaming, encrypt and send each message.

    For multi-step tasks, OpenClaw may return multiple frames:
      1. Zero or more ``step`` frames (intermediate progress)
      2. One ``chat_reply`` frame (final response with Lua commands)
    Each frame is encrypted independently with a fresh IV.
    """
    try:
        data = json.loads(plaintext)
    except json.JSONDecodeError:
        logger.warning("Non-JSON plaintext from %s", robot_uuid_str)
        return

    msg_type = data.get("type")
    session_id = data.get("session_id", "")

    # ── Capability RPC reply? ────────────────────────────────────
    # Must come before every other branch. The firmware echoes Lua output back
    # as a user_chat_input carrying the session_id it was given, so without
    # this check every $robot.gait() call would also land in the agent's
    # conversation as though a human had typed "LUA: ok".
    if robot_rpc.try_resolve(session_id, data.get("text", "")):
        return

    # ── session_reset: forward to OpenClaw, discard context ──────
    if msg_type == "session_reset":
        logger.info("Session reset for %s (session=%s)", robot_uuid_str, session_id)
        reply_json = await openclaw_process(data, robot_uuid_str)
        frame = build_downstream_frame_with_iv(robot_uuid, key, iv, reply_json.encode("utf-8"))
        await socket.send_bytes(frame)
        return

    # ── Only handle user_chat_input ──────────────────────────────
    if msg_type != "user_chat_input":
        # ── Forward any non-chat frame as Lua output to the agent ──
        lua_text = data.get("text", "")
        lua_session = data.get("session_id", "")
        if lua_text:
            logger.info(
                "Lua output from %s (type=%s, session=%s): %.120s",
                robot_uuid_str, msg_type, lua_session, lua_text,
            )
            await send_lua_output(robot_uuid_str, lua_text, lua_session)
        else:
            logger.debug(
                "Ignoring non-chat frame type=%s (no text) from %s",
                msg_type, robot_uuid_str,
            )
        return

    user_text = data.get("text", "").strip()
    if not user_text:
        return

    logger.info(
        "Chat from %s (session=%s): %.120s",
        robot_uuid_str, session_id, user_text,
    )

    # ── Call OpenClaw agent — streaming ──────────────────────────
    async for downstream_msg in openclaw_process_stream(data, robot_uuid_str):
        # Each message gets its own IV (step streaming uses fresh per-frame IVs)
        payload_bytes = json.dumps(downstream_msg).encode("utf-8")
        frame = build_downstream_frame(robot_uuid, key, payload_bytes)
        await socket.send_bytes(frame)
        logger.debug(
            "Sent downstream %s to %s: %.80s",
            downstream_msg.get("type", "?"),
            robot_uuid_str,
            str(downstream_msg.get("text", ""))[:80],
        )

    logger.info("Streaming reply complete for %s", robot_uuid_str)
