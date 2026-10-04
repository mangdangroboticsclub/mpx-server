"""Tests for the storefront ranking and decoration.

Run: python3 test_marketplace.py

The DB and GCS are stubbed — what is under test is the POLICY: what gets
featured, what counts as new, how permissions collapse, and what happens when
a robot cannot run something.
"""
import sys
from datetime import datetime, timedelta, timezone

import marketplace as mk

passed = failed = 0
def check(name, cond, detail=""):
    global passed, failed
    if cond: passed += 1; print(f"  PASS  {name}" + (f"  — {detail}" if detail else ""))
    else:    failed += 1; print(f"  FAIL  {name}" + (f"  — {detail}" if detail else ""))

NOW = datetime.now(timezone.utc)

def row(id, title, type_, version, days_ago, publisher="maker"):
    return {"id": id, "title": title, "skill_type": type_,
            "current_version": version,
            "created_at": NOW - timedelta(days=days_ago),
            "publisher": publisher}

# Stub the GCS manifest read.
MANIFESTS = {
    "me~coach":   ["sense:activity", "sense:orientation", "robot:move", "brain:intent"],
    "me~finder":  ["vision:detect", "robot:move"],
    "me~shopper": [],
    "old~dance":  [],
}
mk._fetch_requires = lambda sid, ver: MANIFESTS.get(sid, [])

PROVIDES = set(mk.BASE_CAPABILITIES)

print("\n1. Decoration")
d = mk._decorate(row("me~coach", "Motion Coach", "CAPABILITY", "1.0.3", 1), PROVIDES)
check("type label is human", d["type_label"] == "AI", d["type_label"])
check("publisher surfaced", d["publisher"] == "maker")
check("sense:activity + sense:orientation collapse to one permission",
      d["permission_count"] == 3, f'{d["permissions"]}')
check("runnable on a robot with sense/robot/brain", d["runnable"] is True)
check("recent skill is new", d["is_new"] is True)

d2 = mk._decorate(row("me~finder", "Object Finder", "CAPABILITY", "0.1.0", 2), PROVIDES)
check("camera skill is not runnable", d2["runnable"] is False)
check("missing capability named", d2["missing_capabilities"] == ["vision"], str(d2["missing_capabilities"]))

d3 = mk._decorate(row("old~dance", "Dance", "WASM", "1.0.0", 90), PROVIDES)
check("old skill is not new", d3["is_new"] is False)
check("legacy skill with no requires still runnable", d3["runnable"] is True)
check("legacy skill shows zero permissions", d3["permission_count"] == 0)

print("\n2. Ranking policy")
skills = [
    mk._decorate(row("old~dance", "Dance", "WASM", "1.0.0", 90), PROVIDES),
    mk._decorate(row("me~finder", "Object Finder", "CAPABILITY", "0.1.0", 0), PROVIDES),
    mk._decorate(row("me~coach", "Motion Coach", "CAPABILITY", "1.0.3", 3), PROVIDES),
    mk._decorate(row("me~shopper", "Shopper", "AWA", "2.0.0", 1), PROVIDES),
]
order = [s["skill_id"] for s in mk._sorted_skills(skills)]
check("newest runnable first", order[0] == "me~shopper", str(order))
check("unrunnable sinks to the bottom despite being newest",
      order[-1] == "me~finder", str(order))
check("runnable ordered newest-first", order[:3] == ["me~shopper", "me~coach", "old~dance"], str(order))

print("\n3. Robustness")
# A row with no timestamp must sink below a dated one, not crash and not win.
undated = dict(skills[2]); undated["skill_id"] = "no~date"; undated["created_at"] = None
dated = skills[0]  # runnable, 90 days old
ordered = [s["skill_id"] for s in mk._sorted_skills([undated, dated])]
check("undated row sorts below a dated one", ordered == ["old~dance", "no~date"], str(ordered))
check("unparsable timestamp does not raise",
      mk._newest_first("not-a-date") == float("inf"))
check("None timestamp does not raise", mk._newest_first(None) == float("inf"))

print("\n4. The 'new' window is a stated policy, not a guess")
check("NEW_WINDOW_DAYS is documented and finite",
      isinstance(mk.NEW_WINDOW_DAYS, int) and 1 <= mk.NEW_WINDOW_DAYS <= 90,
      f"{mk.NEW_WINDOW_DAYS} days")
edge = mk._decorate(row("me~shopper", "S", "AWA", "1.0", mk.NEW_WINDOW_DAYS + 1), PROVIDES)
check("just outside the window is not new", edge["is_new"] is False)
inside = mk._decorate(row("me~shopper", "S", "AWA", "1.0", mk.NEW_WINDOW_DAYS - 1), PROVIDES)
check("just inside the window is new", inside["is_new"] is True)


print("\n5. Featured selection")

def pick(cands):
    """The same preference chain marketplace_home uses."""
    ordered = mk._sorted_skills(cands)
    return (
        next((s for s in ordered if s["is_new"] and s["runnable"] and not s["owned"]), None)
        or next((s for s in ordered if s["is_new"] and s["runnable"]), None)
        or next((s for s in ordered if s["runnable"]), None)
        or (ordered[0] if ordered else None)
    )

def cand(id, days_ago, owned, runnable=True, type_="AWA"):
    d = mk._decorate(row(id, id, type_, "1.0", days_ago), PROVIDES)
    d["owned"] = owned
    if not runnable:
        d["runnable"] = False
        d["missing_capabilities"] = ["vision"]
    return d

# The real regression: an owner who has installed nearly everything. The only
# un-owned skills left are ancient test rows.
mostly_owned = [
    cand("stale~example", 30, owned=False),   # old, unowned  <- used to win
    cand("me~fresh", 1, owned=True),          # new, owned
    cand("me~older", 20, owned=True),
]
check("a stale unowned row does NOT beat a fresh one",
      pick(mostly_owned)["skill_id"] == "me~fresh", pick(mostly_owned)["skill_id"])

# When something recent IS available to get, it should win outright.
with_fresh_unowned = mostly_owned + [cand("them~new", 2, owned=False)]
check("recent and unowned wins when it exists",
      pick(with_fresh_unowned)["skill_id"] == "them~new",
      pick(with_fresh_unowned)["skill_id"])

# Two recent unowned: newest of them.
two_new = [cand("them~a", 5, owned=False), cand("them~b", 1, owned=False)]
check("newest of several recent unowned", pick(two_new)["skill_id"] == "them~b")

# Nothing recent at all — fall back rather than showing an empty hero.
all_old = [cand("old~a", 60, owned=True), cand("old~b", 90, owned=False)]
check("falls back to newest runnable when nothing is recent",
      pick(all_old)["skill_id"] == "old~a", pick(all_old)["skill_id"])

# A skill the robot cannot run must never be the hero.
unrunnable_newest = [cand("no~cam", 0, owned=False, runnable=False),
                     cand("ok~one", 6, owned=False)]
check("an unrunnable skill is never featured",
      pick(unrunnable_newest)["skill_id"] == "ok~one",
      pick(unrunnable_newest)["skill_id"])

check("empty catalogue yields no hero, not a crash", pick([]) is None)

print("\n" + "-"*58)
print(f"{passed} passed, {failed} failed")
print("-"*58 + "\n")
sys.exit(0 if failed == 0 else 1)
