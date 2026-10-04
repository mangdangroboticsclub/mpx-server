"""Checkout passthrough — forwards PWA checkout/order calls to mpx-payments.

The robot firmware only knows one upstream (the gateway), so the gateway
proxies checkout + order-status calls to the standalone mpx-payments
service on the shared docker mesh. The firmware injects the robot UUID
into the path (same convention as the existing /v1/marketplace/robot/*
translation), so the buyer identity comes from the URL, not the body.
"""

from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from config import payments_settings

logger = logging.getLogger("core_gateway.checkout")

router = APIRouter(tags=["checkout"])


async def _forward(method: str, url: str, json_body: dict | None = None) -> JSONResponse:
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request(method, url, json=json_body)
    except httpx.HTTPError as exc:
        logger.warning("mpx-payments unreachable (%s): %s", url, exc)
        return JSONResponse(
            status_code=502, content={"error": "payments service unreachable"},
        )
    try:
        content = resp.json()
    except ValueError:
        content = {"error": resp.text[:200]}
    return JSONResponse(status_code=resp.status_code, content=content)


@router.post("/v1/robots/{robot_uuid}/checkout")
async def robot_checkout(robot_uuid: str, request: Request) -> JSONResponse:
    """Create a checkout order + hosted HTTPS checkout URL for a robot.

    Body::
        {"skill_id": "haris_dev~amazon"}

    Returns (from mpx-payments)::
        {"order_id", "checkout_url", "status", ...}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "invalid JSON"})

    skill_id = (body.get("skill_id", "") or "").strip()
    if not skill_id:
        return JSONResponse(status_code=422, content={"error": "skill_id required"})

    payload = {"robot_uuid": robot_uuid, "skill_id": skill_id}
    # The PWA knows its own address (ESP32, dynamic LAN IP) — pass it
    # through so the post-payment redirect can return the buyer's browser
    # to the robot app.
    if (body.get("return_url") or "").strip():
        payload["return_url"] = str(body["return_url"]).strip()

    return await _forward("POST", f"{payments_settings.url}/v1/checkout", payload)


@router.get("/v1/robots/{robot_uuid}/orders")
async def robot_orders(robot_uuid: str) -> JSONResponse:
    """List a robot's orders (purchase history)."""
    return await _forward(
        "GET", f"{payments_settings.url}/v1/orders?robot_uuid={robot_uuid}",
    )


@router.get("/v1/orders/{order_id}")
async def order_status(order_id: str) -> JSONResponse:
    """Order status — the PWA polls this while payment is pending."""
    return await _forward("GET", f"{payments_settings.url}/v1/orders/{order_id}")


@router.post("/v1/orders/{order_id}/refund")
async def order_refund(order_id: str) -> JSONResponse:
    """Refund an order — marks it refunded and unassigns the skill from the robot.

    Passthrough to mpx-payments (same convention as checkout/order-status).
    """
    return await _forward(
        "POST", f"{payments_settings.url}/v1/orders/{order_id}/refund",
    )
