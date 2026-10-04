"""Robot management endpoints — register robots and assign skills."""

from __future__ import annotations

import json
import logging

import asyncpg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("core_gateway.robots")

router = APIRouter(tags=["robots"])

#: Capabilities every robot provides today. A skill declaring anything outside
#: this set is not installable, and the marketplace can say why instead of
#: letting it fail at run time.
#:
#: "voice" joins when the ESP32-S3 mic/speaker pins are assigned; "vision" when
#: the Raspberry Pi camera lands. Making this per-robot (a column, or reported
#: by the firmware at connect) is the obvious next step once SKUs differ.
BASE_CAPABILITIES = ["web", "sense", "robot", "store", "brain"]

# get_pg_pool is injected by main.py at import time
_get_pg_pool = None


def init(pool_getter):
    global _get_pg_pool
    _get_pg_pool = pool_getter


async def get_pool():
    return await _get_pg_pool()


@router.post("/v1/robots")
async def create_robot(request: Request) -> JSONResponse:
    """Register a new robot.

    Body::
        {"robot_uuid": "MPX-DOG-02", "aes_key_hex": "<64 hex chars>"}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "invalid JSON"})

    robot_uuid = (body.get("robot_uuid", "") or "").strip()
    aes_key_hex = (body.get("aes_key_hex", "") or "").strip()

    if not robot_uuid or not aes_key_hex:
        return JSONResponse(status_code=422, content={"error": "robot_uuid and aes_key_hex required"})

    if len(aes_key_hex) != 64:
        return JSONResponse(
            status_code=422,
            content={"error": "aes_key_hex must be exactly 64 hex chars (32 bytes)"},
        )

    pool = await get_pool()
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO robots (robot_uuid, aes_key_hex) VALUES ($1, $2)",
                robot_uuid, aes_key_hex,
            )
    except asyncpg.UniqueViolationError:
        return JSONResponse(status_code=409, content={"error": f"robot '{robot_uuid}' already exists"})

    logger.info("Registered robot: %s", robot_uuid)
    return JSONResponse(content={"status": "created", "robot_uuid": robot_uuid}, status_code=201)


@router.get("/v1/robots")
async def list_robots() -> JSONResponse:
    """List all registered robots."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT robot_uuid, created_at, last_seen_at FROM robots ORDER BY created_at DESC",
        )
    robots = [
        {
            "robot_uuid": row["robot_uuid"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "last_seen_at": row["last_seen_at"].isoformat() if row["last_seen_at"] else None,
        }
        for row in rows
    ]
    return JSONResponse(content=robots)


@router.get("/v1/robots/{robot_uuid}")
async def get_robot(robot_uuid: str) -> JSONResponse:
    """Get a robot's info."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT robot_uuid, created_at, last_seen_at FROM robots WHERE robot_uuid = $1",
            robot_uuid,
        )
    if row is None:
        return JSONResponse(status_code=404, content={"error": "robot not found"})

    return JSONResponse(content={
        "robot_uuid": row["robot_uuid"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "last_seen_at": row["last_seen_at"].isoformat() if row["last_seen_at"] else None,
    })


def _fetch_manifest_requires(skill_id: str, version: str) -> list[str] | None:
    """Read a skill's declared capabilities from its manifest in GCS.

    Returns None when there is no manifest or it does not declare any -- which
    is the normal case for every skill published before capabilities existed,
    and must not be treated as an error.

    Imported lazily so this module keeps working (minus capability data) in
    environments where GCS is not configured, such as local tests.
    """
    try:
        from config import storage_settings
        from main import get_gcs_client

        blob = (
            get_gcs_client()
            .bucket(storage_settings.bucket)
            .blob(f"skills/{skill_id}/versions/v{version}/manifest.json")
        )
        if not blob.exists():
            return None
        manifest = json.loads(blob.download_as_bytes())
        requires = manifest.get("requires")
        return requires if isinstance(requires, list) else None
    except Exception as exc:
        # Never fail the listing over this. A robot that cannot read a manifest
        # should still be able to see its skills.
        logger.warning("Could not read manifest for %s v%s: %s", skill_id, version, exc)
        return None


@router.get("/v1/robots/{robot_uuid}/skills")
async def get_robot_skills(robot_uuid: str, include: str = "") -> JSONResponse:
    """List skills assigned to a robot, with their enabled state.

    Pass ``?include=capabilities`` to also return, per skill, the capabilities
    its manifest declares, plus the set this robot provides. The AWA worker
    needs this to decide what to inject into a skill's sandbox.

    It is opt-in because resolving capabilities costs one GCS read per skill,
    and the robot firmware polls this endpoint continuously -- making it the
    default would put a network round trip per skill into that hot path.
    """
    want_capabilities = "capabilities" in include
    pool = await get_pool()
    async with pool.acquire() as conn:
        robot = await conn.fetchrow(
            "SELECT robot_uuid FROM robots WHERE robot_uuid = $1", robot_uuid,
        )
        if robot is None:
            return JSONResponse(status_code=404, content={"error": "robot not found"})

        rows = await conn.fetch(
            """SELECT rs.skill_id, rs.enabled, rs.assigned_at,
                      ms.title, ms.skill_type, ms.current_version
               FROM robot_skills rs
               JOIN marketplace_skills ms ON ms.id = rs.skill_id
               WHERE rs.robot_uuid = $1
               ORDER BY rs.enabled DESC, rs.assigned_at DESC""",
            robot_uuid,
        )
    skills = [
        {
            "skill_id": row["skill_id"],
            "title": row["title"],
            "skill_type": row["skill_type"],
            "current_version": row["current_version"],
            "enabled": row["enabled"],
            "assigned_at": row["assigned_at"].isoformat() if row["assigned_at"] else None,
        }
        for row in rows
    ]

    if not want_capabilities:
        # Unchanged response shape -- the firmware and PWA depend on this.
        return JSONResponse(content=skills)

    provides = list(BASE_CAPABILITIES)
    for skill in skills:
        requires = _fetch_manifest_requires(skill["skill_id"], skill["current_version"]) or []
        skill["requires"] = requires

        # Namespace only: "sense:activity" and "sense:burst" both need "sense".
        needed = {entry.split(":")[0] for entry in requires if entry}
        missing = sorted(needed - set(provides))

        skill["missing_capabilities"] = missing
        # A skill can be enabled in the DB and still not runnable -- an owner
        # may have enabled it before the hardware it needs was removed, or the
        # skill may have been updated to require something new. The worker
        # checks this rather than assuming enabled means runnable.
        skill["runnable"] = skill["enabled"] and not missing

    return JSONResponse(content={
        "robot_uuid": robot_uuid,
        "provides": provides,
        "skills": skills,
    })


@router.post("/v1/robots/{robot_uuid}/skills")
async def assign_robot_skill(robot_uuid: str, request: Request) -> JSONResponse:
    """Assign a skill to a robot.

    Body::
        {"skill_id": "haris_dev~amazon"}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "invalid JSON"})

    skill_id = (body.get("skill_id", "") or "").strip()
    if not skill_id:
        return JSONResponse(status_code=422, content={"error": "skill_id required"})

    pool = await get_pool()
    async with pool.acquire() as conn:
        robot = await conn.fetchrow(
            "SELECT robot_uuid FROM robots WHERE robot_uuid = $1", robot_uuid,
        )
        if robot is None:
            return JSONResponse(status_code=404, content={"error": "robot not found"})

        skill = await conn.fetchrow(
            "SELECT id FROM marketplace_skills WHERE id = $1", skill_id,
        )
        if skill is None:
            return JSONResponse(status_code=404, content={"error": f"skill '{skill_id}' not found"})

        try:
            await conn.execute(
                "INSERT INTO robot_skills (robot_uuid, skill_id) VALUES ($1, $2)",
                robot_uuid, skill_id,
            )
        except asyncpg.UniqueViolationError:
            return JSONResponse(
                status_code=409,
                content={"error": f"skill '{skill_id}' already assigned to robot '{robot_uuid}'"},
            )

    logger.info("Skill %s assigned to robot %s", skill_id, robot_uuid)
    return JSONResponse(content={"status": "assigned", "robot_uuid": robot_uuid, "skill_id": skill_id}, status_code=201)


@router.patch("/v1/robots/{robot_uuid}/skills/{skill_id}")
async def toggle_robot_skill(robot_uuid: str, skill_id: str, request: Request) -> JSONResponse:
    """Toggle a skill's enabled status on a robot.

    Body::
        {"enabled": true}   # or false
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "invalid JSON"})

    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return JSONResponse(status_code=422, content={"error": "'enabled' must be a boolean"})

    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE robot_skills SET enabled = $1 WHERE robot_uuid = $2 AND skill_id = $3",
            enabled, robot_uuid, skill_id,
        )
    if result == "UPDATE 0":
        return JSONResponse(status_code=404, content={"error": "assignment not found"})

    status = "enabled" if enabled else "disabled"
    logger.info("Skill %s %s for robot %s", skill_id, status, robot_uuid)
    return JSONResponse(content={
        "status": status,
        "robot_uuid": robot_uuid,
        "skill_id": skill_id,
        "enabled": enabled,
    })


@router.delete("/v1/robots/{robot_uuid}/skills/{skill_id}")
async def remove_robot_skill(robot_uuid: str, skill_id: str) -> JSONResponse:
    """Permanently remove a skill assignment from a robot."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM robot_skills WHERE robot_uuid = $1 AND skill_id = $2",
            robot_uuid, skill_id,
        )
    if result == "DELETE 0":
        return JSONResponse(status_code=404, content={"error": "assignment not found"})

    logger.info("Skill %s removed from robot %s", skill_id, robot_uuid)
    return JSONResponse(content={"status": "removed", "robot_uuid": robot_uuid, "skill_id": skill_id})
