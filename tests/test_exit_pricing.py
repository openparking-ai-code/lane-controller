"""The exit's local decision, priced on the box: the folding a plate and a
registrar's identity meet under, the garage's local day, a transient priced
by the engine from the cached plans, and what the lane says when it cannot
price. Nothing here needs a coverage check: no car in these tests is covered.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from exit_world import ENTRY, NEW_YORK, NOW, PLAN, PLATFORM_LANE, a_cache, a_platform
from lane_controller import DecisionCache
from lane_controller.decision import normalise_identity
from lane_controller.exit_pricing import (
    ENGINE_REFUSED,
    NO_CACHED_ENTRY,
    PRICED,
    local_day,
    price_exit,
)

#: The plate vectors the O/0, I/1 folding is held to: what a registrar typed,
#: what the reader -- whose alphabet has no I and no O -- reads, and the one
#: key both fold to.
FOLD_VECTORS = [
    ("GO4IT", "G041T", "G041T"),
    ("go-4it", "G04 1T", "G041T"),
    ("OIL 101", "01L101", "01L101"),
    ("IO-OI", "10 01", "1001"),
    ("AB-123", "ab 123", "AB123"),
]


def test_the_one_folding_under_which_a_read_plate_and_a_typed_identity_meet():
    assert normalise_identity("AB-123") == normalise_identity("ab 123") == "AB123"
    assert normalise_identity("ab123") == "AB123"
    assert normalise_identity("AB-124") != normalise_identity("AB-123"), (
        "the control: different plates differ"
    )


def test_the_day_is_the_garages_local_day_and_a_bad_zone_says_it_fell_to_utc():
    late_evening_ny = datetime(2026, 6, 10, 23, 30, tzinfo=ZoneInfo(NEW_YORK)).timestamp()
    assert local_day(late_evening_ny, NEW_YORK) == (date(2026, 6, 10), NEW_YORK)
    assert local_day(late_evening_ny, "UTC")[0] == date(2026, 6, 11), "the control: UTC is tomorrow"
    day, clock = local_day(late_evening_ny, "Mars/Olympus")
    assert day == date(2026, 6, 11) and clock.startswith("UTC (")
    assert local_day(late_evening_ny, None)[1].startswith("UTC (")


def test_a_cached_transient_is_priced_on_the_box_by_the_engine_from_the_cached_plans():
    cache = a_cache(a_platform(stays=[("s-7", "TRNS-7", ENTRY)]))
    answer = price_exit("TRNS-7", cache, now=NOW)
    assert answer.status == PRICED, answer
    assert answer.fee_minor == 900 and answer.currency == "USD"  # 2.5 h, ceil to 3 periods at 300
    assert answer.plan_version == "flat-lot-2026-01"
    assert answer.session_id == "s-7" and answer.entry_at == ENTRY
    assert answer.exit_at == datetime.fromtimestamp(NOW, UTC).isoformat()
    assert answer.space_class == "standard"
    assert isinstance(answer.breakdown, list) and answer.breakdown, "the engine's ledger travels"
    detail = answer.to_detail()
    assert detail["fee_minor"] == 900 and "TRNS" not in json.dumps(detail)


def test_the_lanes_number_and_the_platforms_are_one_computation():
    """The same request through the engine's HTTP service -- what the
    platform's close calls -- and through `price_exit`: the same fee, the same
    plan, the same ledger, because both are `run_quote`."""
    from http.client import HTTPConnection

    from rate_engine.service import make_server

    server = make_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cache = a_cache(a_platform(stays=[("s-7", "TRNS-7", ENTRY)]))
        local = price_exit("TRNS-7", cache, now=NOW)
        body = json.dumps({
            "plans": [PLAN], "currency": "USD", "space_class": "standard",
            "entry_at": ENTRY, "exit_at": local.exit_at,
        })
        connection = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        connection.request(
            "POST", "/v1/quote", body=body, headers={"content-type": "application/json"},
        )
        response = connection.getresponse()
        remote = json.loads(response.read())
        assert response.status == 200, remote
        assert (remote["fee_minor"], remote["plan_version"], remote["breakdown"]) == (
            local.fee_minor, local.plan_version, local.breakdown)
    finally:
        server.shutdown()
        server.server_close()


def test_a_transient_with_no_cached_entry_cannot_be_priced_here_and_says_so():
    cache = a_cache(a_platform(stays=[("s-1", "OTHER-1", ENTRY)]))
    answer = price_exit("NEW-CAR", cache, now=NOW)
    assert answer.status == NO_CACHED_ENTRY
    assert answer.fee_minor is None and answer.covered_by == ()
    assert answer.to_detail()["status"] == "no_cached_entry"
    # CONTROL: the moment its entry arrives on the fast cadence, it is priced
    platform = a_platform(stays=[("s-1", "OTHER-1", ENTRY)])
    cache = a_cache(platform)
    stay = platform.stay_opened("s-2", plate="NEW-CAR")
    stay["entry_at"] = ENTRY
    cache.apply_stay_changes([stay], "2", now=NOW)
    assert price_exit("NEW-CAR", cache, now=NOW).status == PRICED


def test_a_plan_that_cannot_price_the_stay_is_the_engines_refusal_verbatim():
    platform = a_platform(stays=[("s-7", "TRNS-7", ENTRY)])
    platform.rate_plans = [
        {**PLAN, "space_classes": ["compact"], "rules": [{**PLAN["rules"][0],
        "space_classes": ["compact"]}]},
    ]
    cache = a_cache(platform)
    answer = price_exit("TRNS-7", cache, now=NOW)
    assert answer.status == ENGINE_REFUSED, answer
    assert answer.refusal and answer.refusal.get("refused") is True
    assert answer.refusal["findings"], "the engine's findings travel"
    assert answer.fee_minor is None and answer.session_id == "s-7"


def test_more_than_one_open_stay_under_one_identity_prices_the_newest_and_says_so():
    cache = a_cache(
        a_platform(stays=[("s-old", "DUP-1", "2026-06-09T10:00:00+00:00"),
        ("s-new", "DUP-1", ENTRY)]),
    )
    answer = price_exit("DUP-1", cache, now=NOW)
    assert answer.status == PRICED and answer.session_id == "s-new" and answer.ambiguous_stays == 2
    assert answer.to_detail()["ambiguous_stays"] == 2


@pytest.mark.parametrize(("typed", "read", "key"), FOLD_VECTORS)
def test_o_and_i_fold_to_0_and_1_on_both_sides(typed, read, key):
    assert normalise_identity(typed) == normalise_identity(read) == key


def test_the_fold_is_o_and_i_only():
    """The control: a letter the reader does output stays itself, so plates
    that differ in one keep differing."""
    assert normalise_identity("B123") != normalise_identity("8123")
    assert normalise_identity("S123") != normalise_identity("5123")
    assert normalise_identity("Z123") != normalise_identity("2123")
    assert normalise_identity("GO4IT") != normalise_identity("GO4ET")


def test_a_stay_opened_under_an_o_is_found_under_the_0_the_exit_reads():
    cache = a_cache(a_platform(stays=[("s-7", "TOOL-1", ENTRY)]))
    answer = price_exit("T00L-1", cache, now=NOW)
    assert answer.status == PRICED and answer.session_id == "s-7"


def test_the_lane_keeps_its_platform_id_from_the_payload_and_across_a_restart(tmp_path):
    from lane_controller.durable import CACHE_DIR_MODE, DurableStore

    cache = a_cache(a_platform())
    assert cache.lane_id == PLATFORM_LANE
    assert a_cache(a_platform(lane_id="  lane-uuid-padded ")).lane_id == "lane-uuid-padded"
    for unreadable in (None, "", "   ", 42):
        assert a_cache(a_platform(lane_id=unreadable)).lane_id is None, unreadable
    directory = tmp_path / "lane-cache"
    directory.mkdir(mode=CACHE_DIR_MODE)
    directory.chmod(CACHE_DIR_MODE)
    first = DecisionCache(max_age_seconds=3600, store=DurableStore(directory / "cache.sqlite"))
    first.load_payload(a_platform().get_rules())
    second = DecisionCache(max_age_seconds=3600, store=DurableStore(directory / "cache.sqlite"))
    assert second.lane_id == PLATFORM_LANE, "the restart keeps the lane's platform id"
