"""Robot RPC — run Lua on a connected robot from an HTTP request.



Why this exists

---------------

A capability skill (``$sense.activity()``, ``$robot.gait()``) runs in a V8

isolate in the AWA worker. The IMU and the servos are on an ESP32-S3 that is

behind NAT and reachable only through the encrypted WebSocket *it* opened to

this gateway. The worker cannot dial the robot; the robot never listens.



The link already exists and already carries executable payloads: OpenClaw

sends Lua in ``chat_reply.commands[]``, and ``lua_worker_task`` in the

firmware's ``chat_ws.cc`` runs it. This module makes that path callable

synchronously over HTTP, so ``GatewayRobotLink`` in the worker can do::



    POST /v1/robots/MPX-DOG-01/rpc

    {"fn": "lua", "args": {"script": "print(robot.get_mode())"}}



How the round trip works

------------------------

1. ``_handle_ingress`` registers each connected robot's send callable here.

2. ``call_lua`` allocates a correlation id, parks an ``asyncio.Future``,

   and sends a ``chat_reply`` frame carrying the script.

3. The firmware runs it and echoes the output back upstream as

   ``{"type": "user_chat_input", "text": "LUA: <output>", "session_id": <id>}``

   -- the *same* session_id it was given, which is what makes correlation work.

4. ``try_resolve`` (called from ``_process_chat_frame`` before the OpenClaw

   path) matches the id, resolves the future, and swallows the frame so the

   agent never sees it as user chat.



Two firmware behaviours this code is built around

-------------------------------------------------

* **A script that prints nothing sends nothing back.** ``chat_ws.cc`` only

  forwards output when ``lua_output[0] != 0 || lua_ret != ESP_OK``. Every

  script sent from here therefore ends in a ``print``, otherwise the request

  would hang until it timed out even though the robot did the work.



* **The upstream buffer is 1536 bytes** (``char upstream_json[1536]``). Output

  longer than roughly 1.4 KB is truncated *on the robot*, silently. This is

  what caps an IMU burst at ~30 samples per call -- see ``MAX_BURST_SAMPLES``.

"""



from __future__ import annotations



import asyncio

import hmac

import json

import logging

import os

import uuid as uuidlib

from typing import Awaitable, Callable



import jwt as pyjwt

from fastapi import APIRouter, Request

from fastapi.responses import JSONResponse



from config import db_settings



logger = logging.getLogger(__name__)



router = APIRouter(tags=["robot-rpc"])



# ---------------------------------------------------------------------------

# Limits

# ---------------------------------------------------------------------------



#: Hard ceiling on how long we wait for a robot to answer.

DEFAULT_TIMEOUT_S = 15.0

MAX_TIMEOUT_S = 30.0



#: Longest script we will send. The firmware's LuaCommand.script buffer is

#: fixed-size and silently truncates -- refuse here instead, so the caller gets

#: an error rather than a script that half-ran.

MAX_SCRIPT_BYTES = 900



#: Samples per IMU burst.

#:

#: MEASURED ON REAL HARDWARE, not derived from the JSON envelope size. A

#: request for 30 samples came back with exactly 15, which puts the real

#: ceiling at a ~512-byte Lua output buffer in the firmware -- well below the

#: 1536-byte upstream_json[] this was originally sized against.

#:

#: 14 samples x ~34 bytes ~= 476 bytes, leaving headroom for the separator and

#: any sign changes that widen a field. Raising this silently loses the tail of

#: every capture, so do not raise it without re-measuring against a robot.

MAX_BURST_SAMPLES = 14



#: Correlation ids use this prefix so try_resolve can recognise an RPC reply

#: without a dictionary lookup on every chat frame.

RPC_PREFIX = "rpc-"



#: Marker the firmware prepends to Lua output when echoing it upstream.

LUA_OUTPUT_PREFIX = "LUA: "





# ---------------------------------------------------------------------------

# Authentication

# ---------------------------------------------------------------------------

#

# This endpoint executes arbitrary Lua on a physical robot, and the Lua surface

# includes fs.write and fs.delete alongside every servo. On a gateway that is

# reachable from the public internet -- and the access logs show it being

# scanned continuously -- an unauthenticated version of this is a remote

# control for someone else's robot.

#

# Two kinds of caller need in, so two mechanisms:

#

#   1. The AWA worker. A service with no human behind it, so it presents a

#      shared secret in X-MPX-Service-Token. Set MPX_RPC_SERVICE_TOKEN on both

#      the gateway and the worker.

#

#   2. A developer using the CLI. Already has a JWT from `mpx-awa login`, so

#      the same Bearer token /v1/publish accepts works here.

#

# It FAILS CLOSED. With no service token configured and no valid JWT presented,

# every call is refused. A deployment that forgets to configure this is broken

# and says so, rather than silently open.



SERVICE_TOKEN_HEADER = "X-MPX-Service-Token"





def _service_token() -> str:

    """The shared secret, read at call time so it can be rotated by restart."""

    return os.getenv("MPX_RPC_SERVICE_TOKEN", "")





def check_auth(request: Request) -> JSONResponse | None:

    """Authorise an RPC call. Returns None to allow, or the error to return.



    Order matters: the service token is checked first because it is the hot

    path (the worker calls this far more often than a human does).

    """

    # ── 1. Service token ──────────────────────────────────────────────

    configured = _service_token()

    presented = request.headers.get(SERVICE_TOKEN_HEADER, "")

    if configured and presented:

        # Constant-time compare: a plain == leaks the secret one byte at a

        # time to anyone who can measure response latency.

        if hmac.compare_digest(configured, presented):

            return None

        logger.warning("RPC: bad service token from %s", request.client.host if request.client else "?")

        return JSONResponse(status_code=403, content={"error": "invalid service token"})



    # ── 2. Developer JWT ──────────────────────────────────────────────

    auth = request.headers.get("Authorization", "")

    if auth.startswith("Bearer "):

        try:

            pyjwt.decode(auth[7:], db_settings.jwt_secret, algorithms=["HS256"])

            return None

        except pyjwt.ExpiredSignatureError:

            return JSONResponse(status_code=401, content={"error": "token expired"})

        except pyjwt.InvalidTokenError:

            return JSONResponse(status_code=401, content={"error": "invalid token"})



    # ── 3. Nothing valid presented ────────────────────────────────────

    logger.warning(

        "RPC: unauthenticated attempt from %s",

        request.client.host if request.client else "?",

    )

    return JSONResponse(

        status_code=401,

        content={

            "error": "authentication required",

            "detail": (

                "This endpoint runs code on a physical robot. Present either "

                f"{SERVICE_TOKEN_HEADER} (set MPX_RPC_SERVICE_TOKEN on the gateway "

                "and the worker) or an Authorization: Bearer <JWT> from "

                "/v1/auth/login."

            ),

        },

    )





# ---------------------------------------------------------------------------

# Connected-robot registry

# ---------------------------------------------------------------------------



#: robot_uuid -> async callable taking a dict payload and sending it downstream.

_SENDERS: dict[str, Callable[[dict], Awaitable[None]]] = {}



#: correlation id -> Future resolved with the robot's Lua output.

_PENDING: dict[str, asyncio.Future] = {}





def register_robot(robot_uuid: str, sender: Callable[[dict], Awaitable[None]]) -> None:

    """Record that a robot is connected and how to push JSON to it.



    A reconnecting robot replaces its previous entry. Any in-flight requests

    against the old socket are failed rather than left to time out, because the

    reply can no longer arrive on a socket that is gone.

    """

    if robot_uuid in _SENDERS:

        logger.info("Robot %s re-registered; failing in-flight RPCs", robot_uuid)

        _fail_pending_for_reconnect(robot_uuid)

    _SENDERS[robot_uuid] = sender

    logger.info("RPC: robot %s registered (%d connected)", robot_uuid, len(_SENDERS))





def unregister_robot(robot_uuid: str) -> None:

    """Forget a disconnected robot and fail anything still waiting on it."""

    _SENDERS.pop(robot_uuid, None)

    _fail_pending_for_reconnect(robot_uuid)

    logger.info("RPC: robot %s unregistered (%d connected)", robot_uuid, len(_SENDERS))





def _fail_pending_for_reconnect(robot_uuid: str) -> None:

    for corr_id, fut in list(_PENDING.items()):

        if fut.done():

            continue

        owner = getattr(fut, "_mpx_robot", None)

        if owner == robot_uuid:

            fut.set_exception(ConnectionError(f"robot {robot_uuid} disconnected mid-request"))

            _PENDING.pop(corr_id, None)





def is_connected(robot_uuid: str) -> bool:

    """Is this robot currently holding a WebSocket to us?"""

    return robot_uuid in _SENDERS





def connected_robots() -> list[str]:

    return sorted(_SENDERS.keys())





# ---------------------------------------------------------------------------

# Reply correlation

# ---------------------------------------------------------------------------



def try_resolve(session_id: str, text: str) -> bool:

    """Consume a frame if it is the answer to an outstanding RPC.



    Called from ``_process_chat_frame`` *before* the OpenClaw path. Returning

    True means "this was an RPC reply, do not treat it as user chat" -- without

    that, every ``$robot.gait()`` call would also land in the agent's

    conversation as if a human had typed it.

    """

    if not session_id or not session_id.startswith(RPC_PREFIX):

        return False



    fut = _PENDING.pop(session_id, None)

    if fut is None:

        # Late arrival: the request already timed out. Swallow it anyway --

        # forwarding stale Lua output to the agent would be worse than dropping.

        logger.debug("RPC: reply for unknown/expired id %s", session_id)

        return True



    if not fut.done():

        output = text[len(LUA_OUTPUT_PREFIX):] if text.startswith(LUA_OUTPUT_PREFIX) else text

        fut.set_result(output)

    return True





# ---------------------------------------------------------------------------

# Calling into the robot

# ---------------------------------------------------------------------------



async def call_lua(robot_uuid: str, script: str, timeout: float = DEFAULT_TIMEOUT_S) -> str:

    """Run a Lua script on a robot and return whatever it printed.



    :raises ConnectionError: robot is not connected, or dropped mid-request.

    :raises ValueError: script is empty or too long.

    :raises asyncio.TimeoutError: no reply within *timeout*.

    """

    if not script or not script.strip():

        raise ValueError("script must not be empty")



    encoded = script.encode("utf-8")

    if len(encoded) > MAX_SCRIPT_BYTES:

        raise ValueError(

            f"script is {len(encoded)} bytes; the firmware truncates above "

            f"{MAX_SCRIPT_BYTES}. Split it into several calls."

        )



    sender = _SENDERS.get(robot_uuid)

    if sender is None:

        raise ConnectionError(

            f"robot {robot_uuid} is not connected. It opens the WebSocket, so "

            f"nothing can be pushed to it until it does."

        )



    corr_id = f"{RPC_PREFIX}{uuidlib.uuid4().hex[:16]}"



    loop = asyncio.get_running_loop()

    fut: asyncio.Future = loop.create_future()

    # Tag the future so a disconnect can fail exactly this robot's requests.

    fut._mpx_robot = robot_uuid  # type: ignore[attr-defined]

    _PENDING[corr_id] = fut



    # The firmware executes commands[] where type == "lua". text is what the

    # PWA would display; keep it short and obviously machine-origin.

    payload = {

        "type": "chat_reply",

        "text": "",

        "session_id": corr_id,

        "commands": [{"type": "lua", "script": script}],

    }



    try:

        await sender(payload)

    except Exception as exc:

        _PENDING.pop(corr_id, None)

        raise ConnectionError(f"failed to send to {robot_uuid}: {exc}") from exc



    try:

        return await asyncio.wait_for(fut, timeout=min(timeout, MAX_TIMEOUT_S))

    except asyncio.TimeoutError:

        _PENDING.pop(corr_id, None)

        logger.warning("RPC: %s timed out after %.1fs: %.60s", robot_uuid, timeout, script)

        raise

    finally:

        _PENDING.pop(corr_id, None)





def build_imu_burst_script(samples: int, interval_ms: int) -> str:

    """Lua that captures a window of IMU samples and prints them as CSV.



    Runs entirely against ``robot.imu_read()``, which already returns a table of

    ax/ay/az/gx/gy/gz -- so IMU capture needs **no firmware change and no ABI

    bump**.



    Timing caveat worth knowing before you trust the numbers: ``delay_ms``

    spacing is nominal, not measured. Real jitter is unknown until someone

    captures on hardware, so the worker's filter treats dt defensively rather

    than assuming a fixed rate.

    """

    samples = max(2, min(MAX_BURST_SAMPLES, int(samples)))

    interval_ms = max(5, min(100, int(interval_ms)))

    return (

        "local o={} "

        f"for i=1,{samples} do "

        "local s=robot.imu_read() "

        'o[#o+1]=string.format("%.3f,%.3f,%.3f,%.1f,%.1f,%.1f",s.ax,s.ay,s.az,s.gx,s.gy,s.gz) '

        f"robot.delay_ms({interval_ms}) "

        "end "

        'print(table.concat(o,";"))'

    )





def parse_imu_burst(output: str, interval_ms: int) -> list[dict]:

    """Turn the CSV the robot printed into sample dicts the worker expects.



    Timestamps are synthesised from the nominal interval -- the firmware does

    not stamp samples. Malformed rows are skipped rather than failing the whole

    capture, because a truncated final row is the expected symptom of the

    1536-byte upstream cap and losing one sample beats losing the window.

    """

    samples: list[dict] = []

    for idx, row in enumerate(output.strip().split(";")):

        parts = row.split(",")

        if len(parts) != 6:

            continue

        try:

            ax, ay, az, gx, gy, gz = (float(p) for p in parts)

        except ValueError:

            continue

        samples.append({

            "ax": ax, "ay": ay, "az": az,

            "gx": gx, "gy": gy, "gz": gz,

            "t": idx * interval_ms,

        })

    return samples





# ---------------------------------------------------------------------------

# HTTP surface

# ---------------------------------------------------------------------------



@router.get("/v1/robots/connected")

async def list_connected(request: Request) -> JSONResponse:

    """Which robots are holding a live WebSocket right now.



    Mostly a debugging aid: "why does my skill say the robot is offline" is

    otherwise very hard to answer from the outside. Authenticated anyway --

    which robots exist and are online is not public information.

    """

    denied = check_auth(request)

    if denied is not None:

        return denied

    return JSONResponse(content={"connected": connected_robots()})





@router.post("/v1/robots/{robot_uuid}/rpc")

async def robot_rpc(robot_uuid: str, request: Request) -> JSONResponse:

    """Execute a capability call on a robot.



    Body::



        {"fn": "lua",       "args": {"script": "print(robot.get_mode())"}}

        {"fn": "imu_burst", "args": {"durationMs": 1000, "hz": 100}}



    Status codes are chosen so the worker can tell the cases apart:

    404 the robot is not connected, 408 it did not answer, 422 the request was

    malformed, 502 the link broke mid-call.

    """

    denied = check_auth(request)

    if denied is not None:

        return denied



    try:

        body = await request.json()

    except Exception:

        return JSONResponse(status_code=400, content={"error": "invalid JSON"})



    fn = body.get("fn", "")

    args = body.get("args") or {}



    if not is_connected(robot_uuid):

        return JSONResponse(

            status_code=404,

            content={

                "error": "robot not connected",

                "detail": (

                    f"{robot_uuid} has no active WebSocket. The robot dials in; "

                    f"it cannot be reached until it does."

                ),

                "connected": connected_robots(),

            },

        )



    try:

        # ── raw Lua ────────────────────────────────────────────────────

        if fn == "lua":

            script = args.get("script", "")

            timeout = float(args.get("timeoutMs", DEFAULT_TIMEOUT_S * 1000)) / 1000.0



            # A script that prints nothing sends nothing back, so the request

            # would hang for the full timeout even though the robot ran it.

            # Appending a terminator is friendlier than rejecting the call.

            if "print(" not in script:

                script = f'{script.rstrip().rstrip(";")} print("ok")'



            output = await call_lua(robot_uuid, script, timeout)

            return JSONResponse(content={"ok": True, "output": output})



        # ── IMU burst ──────────────────────────────────────────────────

        if fn == "imu_burst":

            duration_ms = float(args.get("durationMs", 1000))

            hz = float(args.get("hz", 100))

            hz = max(10.0, min(200.0, hz))



            interval_ms = max(5, int(round(1000.0 / hz)))

            requested = int(round(duration_ms / interval_ms))

            samples = max(2, min(MAX_BURST_SAMPLES, requested))



            script = build_imu_burst_script(samples, interval_ms)

            # Give the robot the capture time plus slack for the round trip.

            timeout = (samples * interval_ms) / 1000.0 + 8.0



            output = await call_lua(robot_uuid, script, timeout)

            parsed = parse_imu_burst(output, interval_ms)



            if len(parsed) < 2:

                return JSONResponse(

                    status_code=502,

                    content={

                        "error": "imu_burst returned unusable data",

                        "detail": f"parsed {len(parsed)} sample(s) from {len(output)} bytes",

                        "raw": output[:200],

                    },

                )



            # Report what actually ARRIVED, not what was asked for.

            #

            # The first version set "capped" from `requested > MAX_BURST`, which

            # described our own clamp and said nothing about the firmware

            # truncating the reply. On real hardware a 30-sample request came

            # back with 15 and was reported as complete. Anything that halves a

            # capture while claiming success is worse than an error, so both

            # numbers are surfaced and the flags describe the delivered data.

            returned = len(parsed)

            return JSONResponse(content={

                "ok": True,

                "samples": parsed,

                "requested": requested,

                "returned": returned,

                "clamped": requested > MAX_BURST_SAMPLES,

                "truncated": returned < samples,

                "intervalMs": interval_ms,

                "windowMs": returned * interval_ms,

            })



        return JSONResponse(

            status_code=422,

            content={"error": f"unknown fn '{fn}'", "supported": ["lua", "imu_burst"]},

        )



    except ValueError as exc:

        return JSONResponse(status_code=422, content={"error": str(exc)})

    except ConnectionError as exc:

        return JSONResponse(status_code=502, content={"error": str(exc)})

    except asyncio.TimeoutError:

        return JSONResponse(

            status_code=408,

            content={

                "error": "robot did not reply in time",

                "detail": (

                    "The robot may be running a long gait, or the script printed "

                    "nothing. Only scripts that print send a reply."

                ),

            },

        )

    except Exception as exc:

        logger.exception("RPC failed for %s", robot_uuid)

        return JSONResponse(status_code=500, content={"error": str(exc)})

