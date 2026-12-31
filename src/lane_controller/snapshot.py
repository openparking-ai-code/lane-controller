"""The camera driver: one HTTP GET, one JPEG, the password in a header.

The lane asks its cameras for frames at the moment a car is on the arming loop
("pull, not subscribe", `interfaces.CameraFeed`). This driver does that with
each camera's HTTP snapshot route -- for the Axis M2036-LE class,
`/axis-cgi/jpg/image.cgi`, which VAPIX documents as a GET answering `200 OK`,
`image/jpeg` -- and hands the frames to the plate reader on loopback exactly as
the simulated feed did.

**The password is in a header, never in the URL.** The camera answers the
first request `401` with a `WWW-Authenticate` challenge, and urllib's handlers
answer it: Digest or Basic, the camera's choice. The snapshot URL is refused at
startup if it carries a user or password, or a query argument named like one
(`device_http.refuse_credentials_in_url`), and the credential comes from a
0600 file (`device_http.read_credentials_file`). No log line, error or `repr`
here carries it.

**There is no RTSP here.** Reading a stream means a decoder and a dependency;
a snapshot route is a GET and the standard library has one.

**A camera that fails costs pictures, never a guess and never an open.**
`grab` never raises: a camera that cannot be reached, times out, refuses the
credential or answers something that is not a JPEG gives no frame, and the
lane goes on with the frames it has. With none, the identifier is asked about
nothing and the lane holds no record of the car: the decision is a person's
(`fallback`, `no_picture`). The failure is logged by name and published on the
health surface as `camera_feed_lost`, `active`, which the malfunction monitor
carries to a person.

**NOT MEASURED, AND SAID SO.** No camera has been read by this code. The
stand-in in `tests/test_snapshot_camera.py` challenges Digest and checks the
response; what a real M2036-LE answers, and how long it takes, is for the
first bench test (`docs/home-test-one-lane.md`).
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence

from .device_http import Answered, DigestOnce, build_opener, unanswerable_challenge
from .interfaces import CameraFeed, Frame

log = logging.getLogger(__name__)

#: The published default for `[camera] snapshot_timeout_s`: a deadline on the
#: WHOLE read of one snapshot, not a socket option. A PER-SITE SETTING AND AN
#: ASSUMPTION -- nothing here has timed a real camera. Drawn above a local JPEG
#: read and short enough that a dead camera holds the car at the barrier for
#: seconds, not minutes, because the lane waits on it with a car there.
DEFAULT_SNAPSHOT_TIMEOUT_S = 2.0

#: The published default for `[camera] max_snapshot_bytes`: the most read from
#: one snapshot. A CEILING ON A READ, not a statement about picture size.
DEFAULT_MAX_SNAPSHOT_BYTES = 8 << 20

#: What a JPEG starts with. A camera answering an HTML login page served as
#: `image/jpeg` has not sent a picture.
JPEG_MAGIC = b"\xff\xd8\xff"

#: How much of a body is read between two looks at the deadline.
CHUNK_BYTES = 64 << 10


class CameraUnreachable(Exception):
    """Nothing usable came back: no answer, too late, a server error, or a
    body that is not a JPEG. `cause` says which."""

    def __init__(self, message: str, cause: str) -> None:
        super().__init__(message)
        self.cause = cause


class CameraRefusedUs(Exception):
    """The camera ANSWERED no: a credential it does not accept (401), a route
    it does not have (404), or a redirect this driver does not follow (3xx)."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class SnapshotCamera:
    """Reads one camera. Can do nothing else."""

    def __init__(
        self,
        camera_id: str,
        snapshot_url: str,
        username: str,
        password: str,
        timeout_s: float = DEFAULT_SNAPSHOT_TIMEOUT_S,
        max_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
        clock=time.monotonic,
    ) -> None:
        self.camera_id = camera_id
        self.snapshot_url = snapshot_url
        self.timeout_s = timeout_s
        self.max_bytes = max_bytes
        self._clock = clock
        manager = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        manager.add_password(None, snapshot_url, username, password)
        self._answered = Answered()
        self._opener = build_opener(
            self._answered,
            DigestOnce(manager),
            urllib.request.HTTPBasicAuthHandler(manager),
        )
        #: One snapshot at a time per camera: the handlers keep per-request
        #: state (the Digest nonce count, whether the camera answered).
        self._lock = threading.Lock()
        #: A request still running past its deadline. While it runs, this
        #: camera is skipped as `timeout`: a second request would share its
        #: Digest state, and a camera that is that slow has nothing to give.
        self._busy: threading.Thread | None = None

    def __repr__(self) -> str:
        return f"SnapshotCamera(camera_id={self.camera_id!r}, password=<not shown>)"

    def snapshot(self) -> bytes:
        """One JPEG, or one of the two named failures, within `timeout_s`.

        THE WHOLE REQUEST is held to the deadline -- the connect, the 401 round
        trip, the reply headers and the body -- and not just the body. A socket
        timeout bounds one network step: a camera that answers each step just
        inside it, or sends its headers a byte at a time, would hold the car at
        the barrier for as long as it liked. So the request runs on a worker,
        and the lane waits for it for `timeout_s` at most; a worker still
        running then is left to finish on its own, and this camera is skipped
        as `timeout` until it has.
        """
        with self._lock:
            if self._busy is not None and self._busy.is_alive():
                raise CameraUnreachable(
                    f"{self.camera_id}: still answering an earlier request; skipped", "timeout"
                )
            self._busy = None
            outcome: list = []
            worker = threading.Thread(
                target=self._work, args=(outcome,), name=f"snapshot-{self.camera_id}",
                daemon=True,
            )
            worker.start()
            worker.join(self.timeout_s)
            if worker.is_alive():
                self._busy = worker
                raise CameraUnreachable(
                    f"{self.camera_id}: no picture within {self.timeout_s:g}s", "timeout"
                )
            kind, value = outcome[0]
            if kind == "error":
                raise value
            return value

    def _work(self, outcome: list) -> None:
        try:
            outcome.append(("picture", self._snapshot()))
        except BaseException as exc:  # noqa: BLE001 -- handed to the waiting lane
            outcome.append(("error", exc))

    def _snapshot(self) -> bytes:
        request = urllib.request.Request(self.snapshot_url, method="GET")
        deadline = self._clock() + self.timeout_s
        self._answered.seen = False
        try:
            with self._opener.open(request, timeout=self.timeout_s) as response:
                chunks: list[bytes] = []
                read = 0
                while read <= self.max_bytes:
                    if self._clock() >= deadline:
                        raise CameraUnreachable(
                            f"{self.camera_id}: still answering after {self.timeout_s:g}s",
                            "timeout",
                        )
                    # `read1`, not `read`: `read(n)` waits for n bytes, so a
                    # camera dripping bytes would never reach the deadline.
                    chunk = response.read1(CHUNK_BYTES)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    read += len(chunk)
                body = b"".join(chunks)
        except urllib.error.HTTPError as exc:
            if exc.code >= 500:
                raise CameraUnreachable(
                    f"{self.camera_id}: HTTP {exc.code}", "server_error"
                ) from None
            raise CameraRefusedUs(f"{self.camera_id}: HTTP {exc.code}", exc.code) from None
        except CameraUnreachable:
            raise
        except Exception as exc:  # noqa: BLE001 -- nothing leaves unnamed
            if self._clock() >= deadline or isinstance(exc, TimeoutError) or isinstance(
                getattr(exc, "reason", None), TimeoutError
            ):
                cause = "timeout"
            elif self._answered.seen and isinstance(exc, ValueError):
                raise CameraRefusedUs(
                    f"{self.camera_id}: {unanswerable_challenge(exc)}", 401
                ) from None
            elif self._answered.seen:
                cause = "not_a_picture"
            else:
                cause = "network"
            raise CameraUnreachable(
                f"{self.camera_id}: {cause} ({type(exc).__name__})", cause
            ) from None
        if len(body) > self.max_bytes:
            raise CameraUnreachable(
                f"{self.camera_id}: answered more than {self.max_bytes} bytes", "not_a_picture"
            )
        if not body.startswith(JPEG_MAGIC):
            raise CameraUnreachable(
                f"{self.camera_id}: answered {len(body)} bytes that do not begin as a JPEG",
                "not_a_picture",
            )
        return body


class SnapshotCameraFeed(CameraFeed):
    """Every camera of one lane, as the lane's `CameraFeed`.

    `grab(count)` takes up to `count` frames, one camera after another in
    turn, so every camera gives a frame when `count` is at least the number of
    cameras. A camera that fails is not asked again in the same grab -- a dead
    camera costs the car one timeout, not one per frame -- and `grab` never
    raises: it returns the frames it got, possibly none.
    """

    def __init__(self, cameras: Sequence[SnapshotCamera], *, lane_id: str = "") -> None:
        if not cameras:
            raise ValueError("a snapshot feed needs at least one camera")
        self.cameras = list(cameras)
        self.lane_id = lane_id
        self._lock = threading.Lock()
        #: camera id -> the cause of its last failure, or None after a frame.
        self._last: dict[str, str | None] = {}

    @property
    def camera_id(self) -> str:
        return self.cameras[0].camera_id

    def grab(self, count: int = 1) -> Sequence[Frame]:
        frames: list[Frame] = []
        failed: set[str] = set()
        turn = 0
        while len(frames) < count and len(failed) < len(self.cameras):
            camera = self.cameras[turn % len(self.cameras)]
            turn += 1
            if camera.camera_id in failed:
                continue
            try:
                image = camera.snapshot()
            except (CameraUnreachable, CameraRefusedUs) as exc:
                failed.add(camera.camera_id)
                cause = exc.cause if isinstance(exc, CameraUnreachable) else f"http_{exc.status}"
                self._note(camera.camera_id, cause, exc)
                continue
            self._note(camera.camera_id, None, None)
            frames.append(
                Frame(image_bytes=image, captured_at=time.time(), camera_id=camera.camera_id)
            )
        return frames

    def _note(self, camera_id: str, cause: str | None, exc: Exception | None) -> None:
        with self._lock:
            before = self._last.get(camera_id, "unread")
            self._last[camera_id] = cause
        if cause is not None:
            log.error(
                "lane %s: CAMERA FEED LOST -- %s. No picture from this camera for this car; a "
                "car with no picture and no plate read goes to a person",
                self.lane_id,
                exc,
            )
        elif before not in (None, "unread"):
            log.warning("lane %s: camera %s is answering again", self.lane_id, camera_id)

    def fault(self) -> str | None:
        """The first camera whose last snapshot failed, `id: cause`; None when
        every camera asked gave its last frame or none has been asked."""
        with self._lock:
            for camera in self.cameras:
                cause = self._last.get(camera.camera_id)
                if cause is not None:
                    return f"{camera.camera_id}: {cause}"
        return None


__all__ = [
    "CHUNK_BYTES",
    "DEFAULT_MAX_SNAPSHOT_BYTES",
    "DEFAULT_SNAPSHOT_TIMEOUT_S",
    "JPEG_MAGIC",
    "CameraRefusedUs",
    "CameraUnreachable",
    "SnapshotCamera",
    "SnapshotCameraFeed",
]
