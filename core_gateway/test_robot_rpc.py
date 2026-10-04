"""Tests for robot_rpc — the correlation logic, without a robot or a gateway.

Run: python3 test_robot_rpc.py

The round trip has three moving parts that can each fail silently in
production: correlation ids, the reply interception, and the burst encoding.
All three are exercised here against a fake robot.
"""

import asyncio
import sys

import robot_rpc

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}" + (f"  — {detail}" if detail else ""))
    else:
        failed += 1
        print(f"  FAIL  {name}" + (f"  — {detail}" if detail else ""))


class FakeRobot:
    """Stands in for an ESP32: records what it was sent, echoes Lua output back
    the way chat_ws.cc does — same session_id, "LUA: " prefix."""

    def __init__(self, output="ok", reply=True, delay=0.0):
        self.received = []
        self.output = output
        self.reply = reply
        self.delay = delay

    async def send(self, payload):
        self.received.append(payload)
        if not self.reply:
            return

        async def respond():
            if self.delay:
                await asyncio.sleep(self.delay)
            robot_rpc.try_resolve(payload["session_id"], f"LUA: {self.output}")

        asyncio.get_running_loop().create_task(respond())


async def main():
    print("\n1. Registry")
    robot_rpc._SENDERS.clear()
    robot_rpc._PENDING.clear()

    bot = FakeRobot()
    check("unknown robot is not connected", not robot_rpc.is_connected("MPX-DOG-01"))
    robot_rpc.register_robot("MPX-DOG-01", bot.send)
    check("registered robot is connected", robot_rpc.is_connected("MPX-DOG-01"))
    check("appears in connected list", robot_rpc.connected_robots() == ["MPX-DOG-01"])
    robot_rpc.unregister_robot("MPX-DOG-01")
    check("unregistered robot is gone", not robot_rpc.is_connected("MPX-DOG-01"))

    print("\n2. Lua round trip")
    bot = FakeRobot(output="standing")
    robot_rpc.register_robot("MPX-DOG-01", bot.send)

    out = await robot_rpc.call_lua("MPX-DOG-01", 'print(robot.get_mode())')
    check("returns the robot's output", out == "standing", f'got "{out}"')
    check("LUA: prefix stripped", not out.startswith("LUA:"))
    sent = bot.received[0]
    check("sent as chat_reply", sent["type"] == "chat_reply")
    check("script in commands[]", sent["commands"][0]["script"] == "print(robot.get_mode())")
    check("command type is lua", sent["commands"][0]["type"] == "lua")
    check("correlation id is prefixed", sent["session_id"].startswith("rpc-"),
          sent["session_id"])
    check("no pending futures leaked", len(robot_rpc._PENDING) == 0)

    print("\n3. Chat frames must not be swallowed")
    check("real chat session_id ignored",
          robot_rpc.try_resolve("8bf97edb-924c-4591-824f-fc4e0a36125e", "Hi") is False)
    check("empty session_id ignored", robot_rpc.try_resolve("", "Hi") is False)
    check("rpc id IS consumed even if unknown",
          robot_rpc.try_resolve("rpc-deadbeef", "LUA: late") is True)

    print("\n4. Failure modes")
    robot_rpc.unregister_robot("MPX-DOG-01")
    try:
        await robot_rpc.call_lua("MPX-DOG-01", "print(1)")
        check("disconnected robot raises", False)
    except ConnectionError as e:
        check("disconnected robot raises ConnectionError", True, str(e)[:45])

    silent = FakeRobot(reply=False)
    robot_rpc.register_robot("QUIET", silent.send)
    try:
        await robot_rpc.call_lua("QUIET", "print(1)", timeout=0.3)
        check("silent robot times out", False)
    except asyncio.TimeoutError:
        check("silent robot times out", True)
    check("timeout cleaned up its future", len(robot_rpc._PENDING) == 0)

    try:
        await robot_rpc.call_lua("QUIET", "x" * 2000, timeout=0.3)
        check("oversized script rejected", False)
    except ValueError as e:
        check("oversized script rejected before send", True, str(e)[:45])

    print("\n5. Disconnect mid-request fails fast")
    slow = FakeRobot(output="late", delay=5.0)
    robot_rpc.register_robot("SLOW", slow.send)
    task = asyncio.get_running_loop().create_task(robot_rpc.call_lua("SLOW", "print(1)", timeout=10))
    await asyncio.sleep(0.05)
    robot_rpc.unregister_robot("SLOW")
    try:
        await task
        check("disconnect fails in-flight request", False)
    except ConnectionError as e:
        check("disconnect fails in-flight request immediately", True, str(e)[:45])

    print("\n6. IMU burst encoding")
    script = robot_rpc.build_imu_burst_script(30, 10)
    check("burst script calls imu_read", "robot.imu_read()" in script)
    check("burst script prints", "print(" in script)
    check("burst script fits the firmware buffer",
          len(script.encode()) < robot_rpc.MAX_SCRIPT_BYTES, f"{len(script)} bytes")

    capped = robot_rpc.build_imu_burst_script(500, 10)
    check("burst capped at MAX_BURST_SAMPLES", f"i=1,{robot_rpc.MAX_BURST_SAMPLES}" in capped)

    raw = "0.010,0.020,1.000,0.4,-0.3,0.2;0.011,0.019,0.998,0.5,-0.2,0.1"
    samples = robot_rpc.parse_imu_burst(raw, 10)
    check("parses both samples", len(samples) == 2)
    check("fields decoded", samples[0]["az"] == 1.0 and samples[1]["gx"] == 0.5)
    check("timestamps synthesised", samples[0]["t"] == 0 and samples[1]["t"] == 10)

    # A truncated final row is the expected symptom of the 1536-byte cap.
    truncated = raw + ";0.012,0.018,0.99"
    check("truncated row skipped, rest kept",
          len(robot_rpc.parse_imu_burst(truncated, 10)) == 2)
    check("garbage yields nothing, does not raise",
          robot_rpc.parse_imu_burst("not,csv;at,all", 10) == [])

    print("\n7. Full burst through the RPC path")
    burst_out = ";".join("0.0{0},0.0{0},1.000,0.{0},0.{0},0.{0}".format(i % 9 + 1) for i in range(30))
    bot2 = FakeRobot(output=burst_out)
    robot_rpc.register_robot("MPX-DOG-01", bot2.send)
    script = robot_rpc.build_imu_burst_script(30, 10)
    out = await robot_rpc.call_lua("MPX-DOG-01", script)
    parsed = robot_rpc.parse_imu_burst(out, 10)
    check("30 samples survive the round trip", len(parsed) == 30, f"{len(parsed)} parsed")
    check("window spans the expected time", parsed[-1]["t"] == 290, f'{parsed[-1]["t"]}ms')

    print("\n" + "-" * 60)
    print(f"{passed} passed, {failed} failed")
    print("-" * 60 + "\n")
    return 0 if failed == 0 else 1


sys.exit(asyncio.run(main()))
