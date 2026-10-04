"""Marketplace discovery — the data behind the Store screen.

Why this is a separate module
-----------------------------
``/v1/skills`` already lists everything newest-first, which is all a developer
needs. A storefront needs three things it does not have:

* **who made it** — ``marketplace_skills`` stores ``developer_id``, not a name,
  so every listing said "Amazon Shopping Skill" by nobody.
* **what it asks for** — the permission count is the one piece of metadata an
  owner actually needs before handing a stranger's code control of a robot.
* **an opinion about what to show first** — a flat list is not a shop.

Adding all that to ``/v1/skills`` would change a response the PWA and the
firmware already consume. This router adds new endpoints instead and leaves
that one alone.

What "Featured" and "New" mean here
-----------------------------------
**Newest by publish date, and nothing else.**

That is a deliberate choice, not a placeholder. Real stores rank by installs,
ratings, revenue or editorial judgement, and this platform has none of those:
no telemetry, no reviews, no curation team. Any other rule would be invented
and would quietly mislead — a "Popular" row computed from nothing is worse
than no row at all.

So ``featured`` is the most recently published skill that this robot can
actually run, and ``is_new`` means published within NEW_WINDOW_DAYS. When
install counts exist, replace ``_sorted_skills`` and nothing else needs to move.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter
from fastapi.responses import JSONResponse

logger = logging.getLogger("core_gateway.marketplace")

router = APIRouter(tags=["marketplace"])

# get_pg_pool is injected by main.py at import time, matching robots.py.
_get_pg_pool = None


def init(pool_getter):
    global _get_pg_pool
    _get_pg_pool = pool_getter


async def get_pool():
    return await _get_pg_pool()


# ---------------------------------------------------------------------------
# Tuning
# ---------------------------------------------------------------------------

#: How recently a skill must have been published to carry the "New" badge.
NEW_WINDOW_DAYS = 14

#: Skills per curated section.
SECTION_SIZE = 6

#: Capabilities every MPX robot provides today. Mirrors robots.BASE_CAPABILITIES;
#: when that becomes per-robot, both should read from the same place.
BASE_CAPABILITIES = ["web", "sense", "robot", "store", "brain"]

#: Manifests live in GCS, so resolving permissions costs a network read per
#: skill. The storefront asks for a dozen at a time and manifests are immutable
#: per version, so a short TTL cache turns a page load from a dozen round trips
#: into zero on all but the first.
_MANIFEST_TTL_S = 300
_manifest_cache: dict[str, tuple[float, list[str]]] = {}

#: Display names for the three skill kinds. The API speaks in these so every
#: client does not reinvent the mapping — and so nobody labels AWA "AISkill"
#: again, which is what the PWA did before capability skills existed.
TYPE_LABELS = {"CAPABILITY": "AI", "AWA": "Web", "WASM": "Motion"}


def _fetch_requires(skill_id: str, version: str) -> list[str]:
    """A skill's declared capabilities, from its manifest in GCS.

    Returns [] for anything published before capabilities existed — that is
    the normal case for most of the catalogue, not an error.
    """
    key = f"{skill_id}@{version}"
    hit = _manifest_cache.get(key)
    if hit and (time.monotonic() - hit[0]) < _MANIFEST_TTL_S:
        return hit[1]

    requires: list[str] = []
    try:
        from config import storage_settings
        from main import get_gcs_client

        blob = (
            get_gcs_client()
            .bucket(storage_settings.bucket)
            .blob(f"skills/{skill_id}/versions/v{version}/manifest.json")
        )
        if blob.exists():
            manifest = json.loads(blob.download_as_bytes())
            raw = manifest.get("requires")
            if isinstance(raw, list):
                requires = raw
    except Exception as exc:
        # A storefront that 500s because one manifest is unreadable is worse
        # than one that shows a skill without its permission count.
        logger.warning("manifest unreadable for %s v%s: %s", skill_id, version, exc)

    _manifest_cache[key] = (time.monotonic(), requires)
    return requires


def _decorate(row, provides: set[str]) -> dict:
    """Turn a DB row into what the Store screen needs to draw one card."""
    skill_id = row["id"]
    version = row["current_version"] or ""
    created = row["created_at"]

    requires = _fetch_requires(skill_id, version) if version else []
    # "sense:activity" and "sense:orientation" are ONE permission to a person.
    namespaces = sorted({str(r).split(":")[0] for r in requires if r})
    missing = [n for n in namespaces if n not in provides]

    is_new = False
    if created:
        cutoff = datetime.now(timezone.utc) - timedelta(days=NEW_WINDOW_DAYS)
        is_new = created >= cutoff

    skill_type = (row["skill_type"] or "").upper()

    return {
        "skill_id": skill_id,
        "title": row["title"],
        "skill_type": skill_type,
        "type_label": TYPE_LABELS.get(skill_type, skill_type or "?"),
        "current_version": version,
        "created_at": created.isoformat() if created else None,
        # The name the store shows. developer_id alone was unusable.
        "publisher": row["publisher"] or "unknown",
        "requires": requires,
        "permissions": namespaces,
        "permission_count": len(namespaces),
        "missing_capabilities": missing,
        # Whether THIS robot could run it — the difference between a store
        # that explains itself and one that lets you install a dead skill.
        "runnable": not missing,
        "is_new": is_new,
    }


def _newest_first(value: str | None) -> float:
    """Sort key giving the most recent ISO timestamp the lowest value.

    Negated epoch seconds, so a plain ascending sort puts newest first.
    A missing or unparsable timestamp sorts last rather than crashing the
    storefront — one bad row should not take the page down.
    """
    if not value:
        return float("inf")
    try:
        return -datetime.fromisoformat(value).timestamp()
    except ValueError:
        return float("inf")


def _sorted_skills(skills: list[dict]) -> list[dict]:
    """The storefront's ordering: runnable first, then newest first.

    Skills this robot cannot run sink below the ones it can — an owner should
    not scroll past things that will not work on their hardware.

    THIS FUNCTION IS THE WHOLE RANKING POLICY. When install counts, ratings or
    editorial curation exist, change it here and nothing else in the storefront
    needs to move.
    """
    return sorted(
        skills,
        key=lambda s: (0 if s["runnable"] else 1, _newest_first(s["created_at"])),
    )


async def _load_catalogue(robot_uuid: str | None) -> tuple[list[dict], set[str], set[str]]:
    """Every published skill, decorated, plus what this robot has and owns."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT ms.id, ms.title, ms.skill_type, ms.current_version,
                      ms.created_at, u.username AS publisher
               FROM marketplace_skills ms
               LEFT JOIN users u ON u.id = ms.developer_id
               ORDER BY ms.created_at DESC""",
        )

        owned: set[str] = set()
        if robot_uuid:
            owned_rows = await conn.fetch(
                "SELECT skill_id FROM robot_skills WHERE robot_uuid = $1",
                robot_uuid,
            )
            owned = {r["skill_id"] for r in owned_rows}

    provides = set(BASE_CAPABILITIES)
    skills = [_decorate(r, provides) for r in rows]
    for s in skills:
        s["owned"] = s["skill_id"] in owned
    return skills, provides, owned


@router.get("/v1/storefront")
async def marketplace_home(robot_uuid: str | None = None, type: str | None = None) -> JSONResponse:
    """The Store screen in one request.

    Reached from the robot as ``/v1/marketplace/storefront``: the firmware
    proxy rewrites ``/v1/marketplace/{rest}`` to ``/v1/{rest}``.

    Pass ``?robot_uuid=MPX-DOG-01`` so the response knows what is already
    installed and what this robot can actually run; without it every skill
    comes back as un-owned and assumed runnable.

    ``?type=CAPABILITY|AWA|WASM`` narrows everything to one kind.

    Returns::
        {
          "featured": {...} | null,
          "sections": [{"key", "title", "skills": [...]}],
          "counts": {"all", "CAPABILITY", "AWA", "WASM"},
          "provides": [...],
          "ranking": "newest-by-publish-date"
        }
    """
    skills, provides, _owned = await _load_catalogue(robot_uuid)

    counts = {"all": len(skills)}
    for t in ("CAPABILITY", "AWA", "WASM"):
        counts[t] = sum(1 for s in skills if s["skill_type"] == t)

    if type:
        wanted = type.upper()
        skills = [s for s in skills if s["skill_type"] == wanted]

    ordered = _sorted_skills(skills)

    # ── Featured ────────────────────────────────────────────────────
    #
    # Preference order, most wanted first:
    #   1. recent, runnable, not owned  — the ideal: something to go and get
    #   2. recent, runnable             — you own it, but it is still the news
    #   3. runnable                     — nothing recent exists at all
    #   4. anything
    #
    # RECENCY OUTRANKS UNOWNED, and that ordering was learned the hard way. The
    # first version asked only for "newest you do not own", which on a robot
    # whose owner has installed nearly everything means the only candidates
    # left are the oldest test rows nobody wanted. A live gateway fronted its
    # store with a July fixture called "example.com merchant skill".
    #
    # A stale hero makes a store look abandoned. Featuring something the owner
    # already has is a much smaller failure — it still tells them what is new.
    featured = (
        next((s for s in ordered if s["is_new"] and s["runnable"] and not s["owned"]), None)
        or next((s for s in ordered if s["is_new"] and s["runnable"]), None)
        or next((s for s in ordered if s["runnable"]), None)
        or (ordered[0] if ordered else None)
    )

    sections = []

    new_skills = [s for s in ordered if s["is_new"] and s is not featured]
    if new_skills:
        sections.append({
            "key": "new",
            "title": f"New in the last {NEW_WINDOW_DAYS} days",
            "skills": new_skills[:SECTION_SIZE],
        })

    # One section per kind, so the categories on the screen have somewhere
    # to land. Skipped entirely when a type filter is already applied.
    if not type:
        for t in ("CAPABILITY", "AWA", "WASM"):
            of_type = [s for s in ordered if s["skill_type"] == t and s is not featured]
            if of_type:
                sections.append({
                    "key": t.lower(),
                    "title": f"{TYPE_LABELS.get(t, t)} skills",
                    "skills": of_type[:SECTION_SIZE],
                })
    else:
        rest = [s for s in ordered if s is not featured]
        if rest:
            sections.append({"key": "all", "title": "All", "skills": rest})

    return JSONResponse(content={
        "featured": featured,
        "sections": sections,
        "counts": counts,
        "provides": sorted(provides),
        # Stated in the payload so no client has to guess, and so the day this
        # changes every client can tell.
        "ranking": "newest-by-publish-date",
        "new_window_days": NEW_WINDOW_DAYS,
    })


@router.get("/v1/storefront/skills/{skill_id}")
async def marketplace_skill_detail(skill_id: str, robot_uuid: str | None = None) -> JSONResponse:
    """Everything needed to draw the install confirmation for one skill.

    The permission list is the point. A skill can ask to move a machine near a
    person, and an owner should see that written out before the assign call
    fires — not discover it afterwards.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT ms.id, ms.title, ms.skill_type, ms.current_version,
                      ms.created_at, u.username AS publisher
               FROM marketplace_skills ms
               LEFT JOIN users u ON u.id = ms.developer_id
               WHERE ms.id = $1""",
            skill_id,
        )
        if row is None:
            return JSONResponse(status_code=404, content={"error": "skill not found"})

        versions = await conn.fetch(
            """SELECT version, created_at FROM skill_versions
               WHERE skill_id = $1 ORDER BY created_at DESC LIMIT 5""",
            skill_id,
        )

        owned = False
        enabled = False
        if robot_uuid:
            rs = await conn.fetchrow(
                "SELECT enabled FROM robot_skills WHERE robot_uuid = $1 AND skill_id = $2",
                robot_uuid, skill_id,
            )
            if rs is not None:
                owned = True
                enabled = bool(rs["enabled"])

    detail = _decorate(row, set(BASE_CAPABILITIES))
    detail["owned"] = owned
    detail["enabled"] = enabled
    detail["versions"] = [
        {"version": v["version"],
         "created_at": v["created_at"].isoformat() if v["created_at"] else None}
        for v in versions
    ]

    # Readme lives in the manifest, not the DB.
    try:
        from config import storage_settings
        from main import get_gcs_client

        blob = (
            get_gcs_client()
            .bucket(storage_settings.bucket)
            .blob(f"skills/{skill_id}/versions/v{detail['current_version']}/manifest.json")
        )
        if blob.exists():
            manifest = json.loads(blob.download_as_bytes())
            detail["readme"] = manifest.get("readme") or ""
            detail["actions"] = sorted((manifest.get("actions") or {}).keys())
    except Exception as exc:
        logger.warning("detail manifest unreadable for %s: %s", skill_id, exc)
        detail["readme"] = ""
        detail["actions"] = []

    return JSONResponse(content=detail)
