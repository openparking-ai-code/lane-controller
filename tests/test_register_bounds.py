"""A pass or monthly register is held only while the platform keeps confirming it.

Each module's register has its own confirmed-at time, set only when the rules
read actually carries that register. While the platform keeps answering:

  * a module it could not read (`unavailable`) keeps the register it had --
    an outage is not an empty register -- until the register has gone
    unconfirmed past the limit (`rules_max_age_seconds`; at a pass-only garage
    the longer of that and `pass_registers_offline_days`), and then it is
    dropped from memory and from disk;
  * a module it says is not linked, or does not carry at all, holds an empty
    register at once.

The bans and the owner's deny rules are not touched by any of this.
"""

from __future__ import annotations

import time

import pytest

from exit_world import NOW, REGISTER_KEY
from fake_platform import FakePlatform
from lane_controller import DecisionCache
from lane_controller.durable import CACHE_DIR_MODE, DurableStore

# isort: off
# isort: on

#: A register naming the car PASS-9. Without the coverage check any register
#: does: these tests are about keeping and dropping it, not about what it covers.
REGISTER = {"garage": "g-1", "registrations": [{"vehicle_identity": "PASS-9", "pass": "p-9"}]}
UNAVAILABLE = {"consulted": True, "unavailable": "exit 2: the module could not be read",
               "exit_code": 2}
NOT_LINKED = {"consulted": False, "reason": "not linked: the garage names no garage in this module"}

#: The lane's clock at the first read: a day the made-up pass is valid on.
T0 = NOW
MAX_AGE = 3_600.0
OFFLINE_DAYS = 2


@pytest.fixture
def store(tmp_path):
    directory = tmp_path / "lane-cache"
    directory.mkdir(mode=CACHE_DIR_MODE)
    directory.chmod(CACHE_DIR_MODE)
    return DurableStore(directory / "cache.sqlite")


def a_cache(store=None) -> DecisionCache:
    return DecisionCache(max_age_seconds=MAX_AGE, store=store,
                         pass_registers_offline_s=OFFLINE_DAYS * 86_400.0)


def platform_with_register(*, pass_only=False) -> FakePlatform:
    platform = FakePlatform()
    platform.entitlements[REGISTER_KEY] = {"consulted": True, "register": REGISTER}
    # The garage's one entry setting: a pass-only garage takes no transients.
    platform.transient_available = not pass_only
    return platform


def read(platform: FakePlatform, cache: DecisionCache, at: float, *, pass_only=False) -> None:
    """One rules read that answers, at `at` on the lane's clock."""
    payload = platform.get_rules()
    if pass_only:
        payload["transient_available"] = False
    cache.load_payload(payload, now=at)


def covers(cache: DecisionCache, plate: str = "PASS-9") -> bool:
    """The register covers the car, where the coverage check is attached;
    without it, the register is held in memory (what the drop takes away)."""
    fact = cache.entitlements.get(REGISTER_KEY) or {}
    return any(r.get("vehicle_identity") == plate
               for r in (fact.get("register") or {}).get("registrations") or [])


def held_on_disk(store) -> dict:
    return (store.read() or {}).get("entitlements") or {}


# ---------------------------------------------------------------------------
# A module the platform keeps answering `unavailable` for.
# ---------------------------------------------------------------------------


def test_an_unavailable_module_keeps_its_register_inside_the_limit_and_drops_it_past(store):
    platform = platform_with_register()
    cache = a_cache(store)
    read(platform, cache, T0)
    assert covers(cache) and REGISTER_KEY in held_on_disk(store)

    # THE MODULE CANNOT BE READ, and the platform goes on answering: every
    # read renews the cache, none renews the register.
    platform.entitlements[REGISTER_KEY] = dict(UNAVAILABLE)
    platform.entitlements["complete"] = False
    at = T0
    while at + 300 <= T0 + MAX_AGE:
        at += 300
        read(platform, cache, at)
        assert covers(cache), "an outage inside the limit dropped the register"
    assert not cache.is_stale(now=at)

    # Past the limit: dropped, from memory and from disk.
    read(platform, cache, T0 + MAX_AGE + 1)
    assert REGISTER_KEY not in cache.entitlements
    assert not covers(cache), "a register unconfirmed past the limit still covers a car"
    assert REGISTER_KEY not in held_on_disk(store)
    # The rest of the cache is the platform's latest answer, untouched.
    assert not cache.is_stale(now=T0 + MAX_AGE + 1) and cache.transient_available is True


def test_the_limit_is_also_applied_on_the_refresh_tick_between_reads(store):
    platform = platform_with_register()
    cache = a_cache(store)
    read(platform, cache, T0)
    platform.entitlements[REGISTER_KEY] = dict(UNAVAILABLE)
    read(platform, cache, T0 + MAX_AGE - 10)
    assert covers(cache)
    # No read since; the tick past the register's own limit drops it, though
    # the cache itself is still inside its bound.
    cache.expire_if_past_bound(now=T0 + MAX_AGE + 5)
    assert not covers(cache) and REGISTER_KEY not in held_on_disk(store)
    assert not cache.is_stale(now=T0 + MAX_AGE + 5)


def test_a_register_that_arrives_again_is_confirmed_again(store):
    platform = platform_with_register()
    cache = a_cache(store)
    read(platform, cache, T0)
    platform.entitlements[REGISTER_KEY] = dict(UNAVAILABLE)
    read(platform, cache, T0 + MAX_AGE - 10)
    # The module answers again: confirmed now, and the limit counts from here.
    platform.entitlements[REGISTER_KEY] = {"consulted": True, "register": REGISTER}
    read(platform, cache, T0 + MAX_AGE - 5)
    platform.entitlements[REGISTER_KEY] = dict(UNAVAILABLE)
    read(platform, cache, T0 + 2 * MAX_AGE - 10)
    assert covers(cache), "a register confirmed again was dropped on its old time"


def test_at_a_pass_only_garage_the_limit_is_the_offline_ceiling(store):
    platform = platform_with_register(pass_only=True)
    cache = a_cache(store)
    read(platform, cache, T0, pass_only=True)
    platform.entitlements[REGISTER_KEY] = dict(UNAVAILABLE)
    # Past the cache's bound, inside the ceiling: still held.
    read(platform, cache, T0 + MAX_AGE + 60, pass_only=True)
    assert covers(cache)
    read(platform, cache, T0 + OFFLINE_DAYS * 86_400.0 - 60, pass_only=True)
    assert covers(cache)
    # Past the ceiling: dropped.
    read(platform, cache, T0 + OFFLINE_DAYS * 86_400.0 + 60, pass_only=True)
    assert not covers(cache) and REGISTER_KEY not in held_on_disk(store)


def test_a_restart_keeps_each_registers_own_time(store):
    # A restart reads the file on the wall clock, so this one is set on it.
    start = time.time() - MAX_AGE + 100
    platform = platform_with_register()
    cache = a_cache(store)
    read(platform, cache, start)
    platform.entitlements[REGISTER_KEY] = dict(UNAVAILABLE)
    read(platform, cache, time.time() - 50)
    # THE RESTART: the file is all there is, and it remembers when the
    # register last arrived, not only when the cache was last renewed.
    again = a_cache(DurableStore(store.path))
    assert covers(again), "the restart lost a register inside its limit"
    again.expire_if_past_bound(now=start + MAX_AGE + 5)
    assert not covers(again) and REGISTER_KEY not in held_on_disk(store)
    assert not again.is_stale(now=start + MAX_AGE + 5), "the rest of the cache went with it"


# ---------------------------------------------------------------------------
# A module the platform says is not linked, or leaves out.
# ---------------------------------------------------------------------------


def test_a_module_the_platform_says_is_not_linked_is_an_empty_register_at_once(store):
    platform = platform_with_register()
    cache = a_cache(store)
    read(platform, cache, T0)
    assert covers(cache)
    platform.entitlements[REGISTER_KEY] = dict(NOT_LINKED)
    read(platform, cache, T0 + 300)
    assert REGISTER_KEY not in cache.entitlements and not covers(cache)
    assert REGISTER_KEY not in held_on_disk(store)


def test_a_module_left_out_of_the_payload_is_an_empty_register_at_once(store):
    platform = platform_with_register()
    cache = a_cache(store)
    read(platform, cache, T0)
    assert covers(cache)
    del platform.entitlements[REGISTER_KEY]
    read(platform, cache, T0 + 300)
    assert REGISTER_KEY not in cache.entitlements and not covers(cache)
    assert REGISTER_KEY not in held_on_disk(store)


def test_the_control_an_unavailable_module_is_not_not_linked(store):
    """The outage shape keeps the register; only the not-linked shape and a
    missing module empty it at once."""
    platform = platform_with_register()
    cache = a_cache(store)
    read(platform, cache, T0)
    platform.entitlements[REGISTER_KEY] = dict(UNAVAILABLE)
    read(platform, cache, T0 + 300)
    assert covers(cache) and REGISTER_KEY in held_on_disk(store)


def test_bans_and_deny_rules_are_not_touched_by_a_register_dropped(store):
    platform = platform_with_register()
    platform.banned = [{"id": "ban-1", "descriptor": "d-1"}]
    cache = a_cache(store)
    payload = platform.get_rules()
    payload["plate_rules"] = [{"plate": "DENY-1", "allow": False}]
    cache.load_payload(payload, now=T0)
    platform.entitlements[REGISTER_KEY] = dict(NOT_LINKED)
    payload = platform.get_rules()
    payload["plate_rules"] = [{"plate": "DENY-1", "allow": False}]
    cache.load_payload(payload, now=T0 + 300)
    assert not covers(cache)
    assert cache.banned == [{"id": "ban-1", "descriptor": "d-1"}]
    assert cache.lookup("DENY-1") is not None and cache.lookup("DENY-1").allow is False


