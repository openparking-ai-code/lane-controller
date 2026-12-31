"""The camera driver, against a stand-in that answers as an Axis camera does.

Nothing here touches a network or a camera: `FakeCamera` is on 127.0.0.1 and
challenges Digest (or Basic), checking the response it is sent. What is
asserted:

  * a frame is one GET with the password in a header -- never in the URL,
    which is refused at startup if it carries one -- and never in a log line,
    an error or a `repr`;
  * every way a camera can fail (not there, too slow, dripping bytes, a
    refusal, a redirect, something that is not a JPEG) is a NAMED failure that
    costs pictures, never an exception into the lane and never an open;
  * the failure reaches the health route as `camera_feed_lost`, `active`, and
    a camera that answers again clears it.
"""

from __future__ import annotations

import logging
import os
import time
import tomllib
from pathlib import Path

import pytest

from axis_standins import BASIC_CHALLENGE, JPEG, PASSWORD, USER, FakeCamera, free_port
from lane_controller import (
    CameraConfig,
    DecisionCache,
    GateConfig,
    LaneConfig,
    LaneController,
    Rule,
    VehicleIdentity,
    cli,
)
from lane_controller.contract import HealthState, MalfunctionCode
from lane_controller.device_http import DeviceConfigRefused
from lane_controller.service import LaneService
from lane_controller.simulated import (
    CannedCameraFeed,
    RecordingVendOutput,
    SimulatedLoopInput,
    StubVehicleIdentifier,
)
from lane_controller.snapshot import (
    CameraRefusedUs,
    CameraUnreachable,
    SnapshotCamera,
    SnapshotCameraFeed,
)
from serving import serving

EXAMPLE = Path(__file__).parent.parent / "config" / "lane.example.toml"
ROUTE = "/axis-cgi/jpg/image.cgi"


def a_camera(base: str, *, camera_id: str = "cam-1", password: str = PASSWORD,
             timeout_s: float = 2.0, max_bytes: int = 1 << 20) -> SnapshotCamera:
    return SnapshotCamera(
        camera_id, f"{base}{ROUTE}?resolution=1920x1080", USER, password,
        timeout_s=timeout_s, max_bytes=max_bytes,
    )


def dead_base() -> str:
    return f"http://127.0.0.1:{free_port()}"


# --- one snapshot ---------------------------------------------------------------


def test_a_snapshot_is_one_jpeg_and_the_password_only_ever_in_the_digest_header():
    camera = FakeCamera()
    with serving(camera.server()) as base:
        assert a_camera(base).snapshot() == JPEG
    assert camera.checked == [("Digest", True)]
    assert PASSWORD not in camera.wire_text()
    assert not any(USER in path or PASSWORD in path for path in camera.paths())


def test_a_camera_that_asks_for_basic_is_answered_with_basic():
    camera = FakeCamera(challenge=BASIC_CHALLENGE)
    with serving(camera.server()) as base:
        assert a_camera(base).snapshot() == JPEG
    assert camera.checked == [("Basic", True)]
    assert not any(PASSWORD in path for path in camera.paths())


def test_a_wrong_password_is_a_refusal_asked_once():
    camera = FakeCamera()
    with serving(camera.server()) as base:
        with pytest.raises(CameraRefusedUs) as refused:
            a_camera(base, password="not-the-password").snapshot()
    assert refused.value.status == 401
    assert len(camera.requests) == 2, "a challenge, then ONE answer to it"


def test_a_camera_that_is_not_there_is_named():
    with pytest.raises(CameraUnreachable) as failed:
        a_camera(dead_base()).snapshot()
    assert failed.value.cause == "network"


def test_a_camera_that_answers_too_late_is_a_timeout_not_a_wait():
    camera = FakeCamera()
    camera.answer_after = 1.5
    with serving(camera.server()) as base:
        started = time.monotonic()
        with pytest.raises(CameraUnreachable) as failed:
            a_camera(base, timeout_s=0.3).snapshot()
        elapsed = time.monotonic() - started
    assert failed.value.cause == "timeout"
    assert elapsed < 1.2


def test_a_camera_dripping_bytes_cannot_hold_the_lane_past_the_deadline():
    camera = FakeCamera()
    camera.drip = (40, 0.1)  # the whole picture would take about 1.5 s
    with serving(camera.server()) as base:
        started = time.monotonic()
        with pytest.raises(CameraUnreachable) as failed:
            a_camera(base, timeout_s=0.4).snapshot()
        elapsed = time.monotonic() - started
    assert failed.value.cause == "timeout"
    assert elapsed < 1.0


def test_a_camera_trickling_its_reply_headers_cannot_hold_the_lane_past_the_deadline():
    """THE DEADLINE COVERS THE WHOLE REQUEST, the headers too. Each byte here
    comes well inside the socket timeout, so only the whole-request deadline
    stops it -- and until that request ends, the camera is skipped rather
    than asked a second time."""
    camera = FakeCamera()
    camera.header_trickle = 0.05  # about 14 s for the headers alone
    with serving(camera.server()) as base:
        cam = a_camera(base, timeout_s=0.4)
        started = time.monotonic()
        with pytest.raises(CameraUnreachable) as failed:
            cam.snapshot()
        assert failed.value.cause == "timeout"
        assert time.monotonic() - started < 1.0

        asked = len(camera.requests)
        started = time.monotonic()
        with pytest.raises(CameraUnreachable) as skipped:
            cam.snapshot()
        assert skipped.value.cause == "timeout"
        assert time.monotonic() - started < 0.2, "skipped at once, not waited for"
        assert len(camera.requests) == asked, "not asked again while it still answers"

        camera.stop_trickle.set()
        cam._busy.join(timeout=5)
        camera.header_trickle = None
        assert cam.snapshot() == JPEG, "asked again once that request has ended"


def test_a_late_challenge_and_a_late_answer_are_one_deadline_not_two():
    """Two answers each just inside the socket timeout are, together, past
    the deadline: a timeout, not a picture twice as late as allowed."""
    camera = FakeCamera()
    camera.challenge_after = 0.35
    camera.answer_after = 0.35
    with serving(camera.server()) as base:
        cam = a_camera(base, timeout_s=0.4)
        started = time.monotonic()
        with pytest.raises(CameraUnreachable) as failed:
            cam.snapshot()
        elapsed = time.monotonic() - started
        cam._busy.join(timeout=5)
    assert failed.value.cause == "timeout"
    assert elapsed < 0.65


def test_a_camera_that_always_says_stale_is_answered_once_then_refused():
    camera = FakeCamera()
    camera.stale = "always"
    with serving(camera.server()) as base:
        with pytest.raises(CameraRefusedUs) as refused:
            a_camera(base).snapshot()
    assert refused.value.status == 401
    assert len(camera.requests) == 3, "a challenge, ONE stale retry, then the refusal"


def test_a_digest_type_the_camera_driver_cannot_answer_is_a_refusal_by_name():
    """A camera asking for a Digest type this driver cannot answer refused the
    lane's sign-in: said so, with the type it asked for, not as an unreadable
    picture or an unnamed error."""
    camera = FakeCamera(
        challenge='Digest realm="AXIS_ACCC8E000000", qop="auth", nonce="0a1b2c3d4e5f6789", '
        "algorithm=SHA-512-256"
    )
    with serving(camera.server()) as base:
        with pytest.raises(CameraRefusedUs) as refused:
            a_camera(base).snapshot()
    assert refused.value.status == 401
    assert "Digest type this driver cannot answer (SHA-512-256)" in str(refused.value)
    assert "ValueError" not in str(refused.value)
    assert len(camera.requests) == 1, "no credential was sent"


def test_an_answer_that_is_not_a_jpeg_is_not_a_picture():
    camera = FakeCamera(body=b"<html>please sign in</html>")
    with serving(camera.server()) as base:
        with pytest.raises(CameraUnreachable) as failed:
            a_camera(base).snapshot()
    assert failed.value.cause == "not_a_picture"


def test_an_answer_larger_than_the_ceiling_is_not_read_whole():
    camera = FakeCamera(body=JPEG + b"\x00" * 4000)
    with serving(camera.server()) as base:
        with pytest.raises(CameraUnreachable) as failed:
            a_camera(base, max_bytes=2048).snapshot()
    assert failed.value.cause == "not_a_picture"


@pytest.mark.parametrize(("status", "kind"), [(500, CameraUnreachable), (503, CameraUnreachable),
                                              (404, CameraRefusedUs), (403, CameraRefusedUs)])
def test_an_http_failure_is_named_by_whose_it_is(status, kind):
    camera = FakeCamera()
    camera.status = status
    with serving(camera.server()) as base:
        with pytest.raises(kind):
            a_camera(base).snapshot()


def test_a_redirect_is_not_followed_anywhere():
    elsewhere = FakeCamera()
    with serving(elsewhere.server()) as other:
        camera = FakeCamera()
        camera.redirect_to = f"{other}{ROUTE}"
        with serving(camera.server()) as base:
            with pytest.raises(CameraRefusedUs) as refused:
                a_camera(base).snapshot()
    assert refused.value.status == 302
    assert elsewhere.requests == [], "nothing went where the redirect pointed"


def test_the_camera_object_never_shows_its_password():
    camera = a_camera(dead_base())
    assert PASSWORD not in repr(camera)
    assert PASSWORD not in str(camera)


# --- the feed -------------------------------------------------------------------


def test_every_camera_gives_a_frame_in_turn():
    front, back = FakeCamera(), FakeCamera()
    with serving(front.server()) as a, serving(back.server()) as b:
        feed = SnapshotCameraFeed([a_camera(a, camera_id="cam-1"), a_camera(b, camera_id="cam-2")])
        frames = feed.grab(3)
    assert [f.camera_id for f in frames] == ["cam-1", "cam-2", "cam-1"]
    assert all(f.image_bytes == JPEG for f in frames)
    assert feed.fault() is None


def test_a_camera_that_fails_is_asked_once_per_car_and_the_others_still_give_frames():
    broken, working = FakeCamera(), FakeCamera()
    broken.status = 500
    with serving(broken.server()) as a, serving(working.server()) as b:
        feed = SnapshotCameraFeed([a_camera(a, camera_id="cam-1"), a_camera(b, camera_id="cam-2")])
        frames = feed.grab(3)
    assert [f.camera_id for f in frames] == ["cam-2", "cam-2", "cam-2"]
    assert len(broken.checked) == 1, "a dead camera costs the car one try, not one per frame"
    assert feed.fault() == "cam-1: server_error"


def test_a_feed_with_no_camera_answering_gives_no_frames_and_never_raises(caplog):
    caplog.set_level(logging.WARNING)
    feed = SnapshotCameraFeed(
        [a_camera(dead_base(), camera_id="cam-1"), a_camera(dead_base(), camera_id="cam-2")],
        lane_id="lane-test",
    )
    assert list(feed.grab(3)) == []
    assert feed.fault() == "cam-1: network"
    assert "CAMERA FEED LOST" in caplog.text


def test_a_camera_that_answers_again_clears_the_fault(caplog):
    caplog.set_level(logging.WARNING)
    camera = FakeCamera()
    camera.status = 500
    with serving(camera.server()) as base:
        feed = SnapshotCameraFeed([a_camera(base)], lane_id="lane-test")
        assert list(feed.grab(1)) == []
        assert feed.fault() == "cam-1: server_error"
        camera.status = 200
        assert len(feed.grab(1)) == 1
    assert feed.fault() is None
    assert "answering again" in caplog.text


def test_no_camera_failure_puts_the_password_in_a_log_line_or_an_error(caplog):
    caplog.set_level(logging.DEBUG)
    errors: list[str] = []
    wrong = FakeCamera()
    not_jpeg = FakeCamera(body=b"nope")
    with serving(wrong.server()) as a, serving(not_jpeg.server()) as b:
        cameras = [
            a_camera(dead_base(), camera_id="dead"),
            a_camera(a, camera_id="wrong", password="wrong-" + PASSWORD),
            a_camera(b, camera_id="not-jpeg"),
        ]
        for camera in cameras:
            try:
                camera.snapshot()
            except (CameraUnreachable, CameraRefusedUs) as exc:
                errors += [str(exc), repr(exc)]
        SnapshotCameraFeed(cameras, lane_id="lane-test").grab(3)
    assert len(errors) == 6
    assert not [e for e in errors if PASSWORD in e]
    assert PASSWORD not in caplog.text


# --- the configuration ------------------------------------------------------------


def credentials(tmp_path: Path, name: str = "camera.auth", mode: int = 0o600) -> str:
    path = tmp_path / name
    path.write_text(f"{USER}:{PASSWORD}\n")
    os.chmod(path, mode)
    return str(path)


def example_with_cameras(tmp_path: Path, url: str = "http://192.0.2.10" + ROUTE) -> dict:
    raw = tomllib.loads(EXAMPLE.read_text())
    raw["camera"]["snapshot_url"] = url
    raw["camera"]["credentials_file"] = credentials(tmp_path)
    raw["camera"]["more"] = [
        {"id": "cam-2", "snapshot_url": "http://192.0.2.11" + ROUTE,
         "credentials_file": credentials(tmp_path, "camera-2.auth")}
    ]
    return raw


def test_the_example_with_two_snapshot_cameras_loads(tmp_path):
    config = LaneConfig.from_dict(example_with_cameras(tmp_path))
    assert config.camera.snapshot_url.endswith(ROUTE)
    assert [c.camera_id for c in config.more_cameras] == ["cam-2"]


@pytest.mark.parametrize(
    "url",
    [
        f"http://{USER}:{PASSWORD}@192.0.2.10{ROUTE}",
        f"http://{USER}@192.0.2.10{ROUTE}",
        f"http://192.0.2.10{ROUTE}?resolution=640x480&pwd={PASSWORD}",
        f"http://192.0.2.10/cgi-bin/snapshot.cgi?user={USER}&password={PASSWORD}",
        f"http://192.0.2.10/snap.jpg?Token={PASSWORD}",
    ],
)
def test_a_snapshot_address_with_a_credential_in_it_is_refused_without_repeating_it(
    tmp_path, url
):
    with pytest.raises(DeviceConfigRefused) as refused:
        LaneConfig.from_dict(example_with_cameras(tmp_path, url=url))
    assert PASSWORD not in str(refused.value)


def test_an_rtsp_address_with_a_password_is_refused_too(tmp_path):
    raw = example_with_cameras(tmp_path)
    raw["camera"]["rtsp_url"] = f"rtsp://{USER}:{PASSWORD}@192.0.2.10:554/axis-media/media.amp"
    with pytest.raises(DeviceConfigRefused) as refused:
        LaneConfig.from_dict(raw)
    assert PASSWORD not in str(refused.value)


def _camera_edit(key, value):
    def edit(raw):
        if value is None:
            raw["camera"].pop(key, None)
        else:
            raw["camera"][key] = value
    return edit


def _more_edit(key, value):
    def edit(raw):
        raw["camera"]["more"][0][key] = value
    return edit


@pytest.mark.parametrize(
    ("edit", "words"),
    [
        (_camera_edit("credentials_file", None), "credentials_file"),
        (_camera_edit("password", PASSWORD), "credentials_file"),
        (_camera_edit("user", USER), "credentials_file"),
        (_camera_edit("snapshot_url", "ftp://192.0.2.10/snap.jpg"), "http"),
        (_camera_edit("snapshot_url", "rtsp://192.0.2.10/snap.jpg"), "http"),
        (_camera_edit("snapshot_timeout_s", 0), "snapshot_timeout_s"),
        (_camera_edit("snapshot_timeout_s", float("nan")), "snapshot_timeout_s"),
        (_camera_edit("max_snapshot_bytes", 100), "max_snapshot_bytes"),
        (_more_edit("id", "cam-1"), "share an id"),
        (_more_edit("password", PASSWORD), "credentials_file"),
    ],
)
def test_a_camera_configuration_this_lane_will_not_run_is_refused_by_name(
    tmp_path, edit, words
):
    raw = example_with_cameras(tmp_path)
    edit(raw)
    with pytest.raises((DeviceConfigRefused, ValueError), match=words) as refused:
        LaneConfig.from_dict(raw)
    assert PASSWORD not in str(refused.value)


def test_a_credential_file_with_no_snapshot_address_is_refused(tmp_path):
    raw = tomllib.loads(EXAMPLE.read_text())
    raw["camera"]["credentials_file"] = credentials(tmp_path)
    with pytest.raises(DeviceConfigRefused, match="no snapshot_url"):
        LaneConfig.from_dict(raw)


def test_more_cameras_need_the_first_one_read_the_same_way(tmp_path):
    raw = example_with_cameras(tmp_path)
    del raw["camera"]["snapshot_url"]
    del raw["camera"]["credentials_file"]
    with pytest.raises(DeviceConfigRefused, match="snapshot_url"):
        LaneConfig.from_dict(raw)


# --- wired into the lane ------------------------------------------------------------


def a_lane_config(tmp_path: Path, *bases: str) -> LaneConfig:
    cameras = [
        CameraConfig(
            camera_id=f"cam-{i + 1}",
            rtsp_url="",
            frames_per_read=len(bases),
            snapshot_url=f"{base}{ROUTE}",
            credentials_file=credentials(tmp_path, f"camera-{i + 1}.auth"),
        )
        for i, base in enumerate(bases)
    ]
    return LaneConfig(
        lane_id="lane-bench",
        site_id="site-bench",
        camera=cameras[0],
        more_cameras=tuple(cameras[1:]),
        gate=GateConfig(),
    )


def test_serve_says_the_cameras_are_real_and_reads_each_credential_from_its_file(tmp_path):
    wired = cli.wire_lane(a_lane_config(tmp_path, dead_base(), dead_base()), platform=None)
    assert isinstance(wired.controller.camera, SnapshotCameraFeed)
    assert wired.seams["camera"].startswith("REAL HTTP snapshot, 2 camera(s): cam-1, cam-2")
    assert PASSWORD not in " ".join(wired.seams.values())


def test_serve_refuses_a_camera_credential_file_others_can_read(tmp_path):
    config = a_lane_config(tmp_path, dead_base())
    os.chmod(config.camera.credentials_file, 0o644)
    with pytest.raises(DeviceConfigRefused, match="chmod 600") as refused:
        cli.wire_lane(config, platform=None)
    assert PASSWORD not in str(refused.value)


def test_a_lane_with_no_snapshot_address_still_says_its_camera_is_simulated():
    config = LaneConfig(
        lane_id="lane-bench",
        site_id="site-bench",
        camera=CameraConfig(camera_id="cam-1", rtsp_url="", frames_per_read=1),
        gate=GateConfig(),
    )
    wired = cli.wire_lane(config, platform=None)
    assert isinstance(wired.controller.camera, CannedCameraFeed)
    assert wired.seams["camera"].startswith("SIMULATED")


def test_the_health_route_reads_the_camera_active_or_unknown_never_ok(tmp_path):
    camera = FakeCamera()
    with serving(camera.server()) as base:
        wired = cli.wire_lane(a_lane_config(tmp_path, base), platform=None)
        service = LaneService(wired.controller)
        assert service.derived_states()[MalfunctionCode.CAMERA_FEED_LOST] is HealthState.UNKNOWN
        wired.controller.camera.grab(1)
        assert service.derived_states()[MalfunctionCode.CAMERA_FEED_LOST] is HealthState.UNKNOWN
        camera.status = 503
        wired.controller.camera.grab(1)
        assert service.derived_states()[MalfunctionCode.CAMERA_FEED_LOST] is HealthState.ACTIVE


def test_a_simulated_camera_never_reads_ok():
    assert LaneService._device_fault(CannedCameraFeed()) is HealthState.UNKNOWN


def test_a_dead_camera_costs_the_car_its_pictures_and_nothing_else():
    """The lane is served with no frame and does not fall over."""
    cache = DecisionCache()
    cache.load([Rule(plate="SIM-0001", allow=True, rate_plan="monthly")])
    controller = LaneController(
        LaneConfig(
            lane_id="lane-bench",
            site_id="site-bench",
            camera=CameraConfig(camera_id="cam-1", rtsp_url="", frames_per_read=2),
            gate=GateConfig(),
        ),
        loop=SimulatedLoopInput(arrivals=1),
        camera=SnapshotCameraFeed([a_camera(dead_base())]),
        vend=RecordingVendOutput(),
        identifier=StubVehicleIdentifier([VehicleIdentity(plate=None, confidence=0.0)]),
        cache=cache,
    )
    decision = controller.run_once(timeout=0)
    assert decision is not None
    captured = next(e for e in list(controller.events._queue) if e.kind == "frames_captured")
    assert captured.detail["count"] == 0
