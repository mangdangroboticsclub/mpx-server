"""Auth tests for the robot RPC endpoint.

Run: python3 test_rpc_auth.py

The property that matters most is that it FAILS CLOSED. An endpoint that runs
arbitrary Lua on a physical robot must refuse by default, not when someone
remembers to configure it.
"""
import os, sys, time
import jwt as pyjwt

os.environ.setdefault("JWT_SECRET", "mpx_super_secret_jwt_key_2026")
import robot_rpc
from config import db_settings

passed = failed = 0
def check(name, cond, detail=""):
    global passed, failed
    if cond: passed += 1; print(f"  PASS  {name}" + (f"  — {detail}" if detail else ""))
    else:    failed += 1; print(f"  FAIL  {name}" + (f"  — {detail}" if detail else ""))

class FakeClient:
    host = "203.0.113.9"

class FakeRequest:
    def __init__(self, headers=None):
        self.headers = headers or {}
        self.client = FakeClient()

def allowed(headers=None):
    return robot_rpc.check_auth(FakeRequest(headers)) is None

def status(headers=None):
    r = robot_rpc.check_auth(FakeRequest(headers))
    return None if r is None else r.status_code

print("\n1. Fails closed with nothing configured")
os.environ.pop("MPX_RPC_SERVICE_TOKEN", None)
check("no credentials → denied", not allowed())
check("denial is 401", status() == 401)
check("bogus service token → denied", not allowed({"X-MPX-Service-Token": "guess"}))
check("bogus bearer → denied", not allowed({"Authorization": "Bearer nonsense"}))
check("empty bearer → denied", not allowed({"Authorization": "Bearer "}))

print("\n2. Service token")
os.environ["MPX_RPC_SERVICE_TOKEN"] = "s3cret-worker-token"
check("correct token → allowed", allowed({"X-MPX-Service-Token": "s3cret-worker-token"}))
check("wrong token → 403", status({"X-MPX-Service-Token": "wrong"}) == 403)
check("still denied with no header at all", not allowed())
check("near-miss token rejected", not allowed({"X-MPX-Service-Token": "s3cret-worker-toke"}))

print("\n3. Developer JWT")
good = pyjwt.encode({"sub": "1", "username": "Bariest",
                     "exp": int(time.time()) + 3600},
                    db_settings.jwt_secret, algorithm="HS256")
check("valid JWT → allowed", allowed({"Authorization": f"Bearer {good}"}))

expired = pyjwt.encode({"sub": "1", "exp": int(time.time()) - 10},
                       db_settings.jwt_secret, algorithm="HS256")
check("expired JWT → 401", status({"Authorization": f"Bearer {expired}"}) == 401)

forged = pyjwt.encode({"sub": "1", "exp": int(time.time()) + 3600},
                      "not-the-real-secret", algorithm="HS256")
check("JWT signed with wrong secret → 401",
      status({"Authorization": f"Bearer {forged}"}) == 401)

# The alg=none attack: a token asserting no signature must not be trusted.
try:
    none_tok = pyjwt.encode({"sub": "1"}, key="", algorithm="none")
    check("alg=none token rejected", not allowed({"Authorization": f"Bearer {none_tok}"}))
except Exception:
    check("alg=none token rejected", True, "library refuses to even mint one")

print("\n4. Service token takes precedence, and does not fall through")
os.environ["MPX_RPC_SERVICE_TOKEN"] = "s3cret-worker-token"
# A bad service token must NOT be rescued by also sending a valid JWT --
# otherwise a leaked JWT re-opens the service path.
check("bad service token is final, even with a valid JWT",
      status({"X-MPX-Service-Token": "wrong",
              "Authorization": f"Bearer {good}"}) == 403)

print("\n5. Rotation without a restart of this module")
os.environ["MPX_RPC_SERVICE_TOKEN"] = "rotated-token"
check("old token stops working", not allowed({"X-MPX-Service-Token": "s3cret-worker-token"}))
check("new token works", allowed({"X-MPX-Service-Token": "rotated-token"}))

print("\n" + "-"*58)
print(f"{passed} passed, {failed} failed")
print("-"*58 + "\n")
sys.exit(0 if failed == 0 else 1)
