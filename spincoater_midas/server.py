"""Control one or more spin coaters from a web page over a REST API.

Each coater has one background thread that owns its two JP4 lines (the
two channels of its WIZ752SR) through a `Bridge`. It forwards frames so
the keypad keeps working, and on a web request it counts down, runs one
step from the PC, and goes back to forwarding. The same safety gates as
``bridge run`` apply: the vacuum must be on (switched from the keypad or
the page) and hold a substrate, and the spindle must be still. A key
press, a silent link, a vacuum drop or the web Stop button ends a run.

Run it with::

    python -m spincoater_midas.server --config coaters.toml

then open ``http://127.0.0.1:8080/`` in a browser on the same PC.
"""

import argparse
import csv
import datetime
import re
import threading
import time
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from spincoater_midas import bridge as bridge_module
from spincoater_midas.bridge import (
    Bridge,
    RunResult,
    coater_urls,
    connect,
)
from spincoater_midas.profile import StepProfile

# Speed limit set by the user (2026-11-17); --max-rpm overrides it.
default_max_rpm = 3000
# The keypad LCD shows ACL as 00.0 s and the step time as 000.0 s, so
# these are the longest times a keypad recipe can hold.
max_acceleration_seconds = 99.9
max_hold_seconds = 999.9
page_path = Path(__file__).with_name("web") / "index.html"
# 8000 is often taken on Windows (the System process holds it on the
# bench PC, 2026-12-07), so the page is served on 8080.
default_web_port = 8080
# A coater id goes into URLs, so keep it to plain characters.
coater_id_pattern = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class VacuumRequest(BaseModel):
    """Body of ``POST /api/vacuum``."""

    on: bool


class RunRequest(BaseModel):
    """Body of ``POST /api/run``."""

    rpm: int = Field(gt=0, description="Speed to reach and hold")
    accel: float = Field(
        gt=0, le=max_acceleration_seconds, description="Ramp time, s"
    )
    hold: float = Field(
        gt=0, le=max_hold_seconds, description="Time at speed, s"
    )


@dataclass
class Settings:
    """Limits fixed when the server starts.

    Attributes:
        max_rpm: Highest speed a web request may ask for.
        min_vacuum: Stop a run if the vacuum reading falls below this.
        start_vacuum: Reading needed to start a run.
    """

    max_rpm: int = default_max_rpm
    min_vacuum: int = bridge_module.default_min_vacuum
    start_vacuum: int = bridge_module.default_min_vacuum


class LockedWriter:
    """A ``csv.writer`` that the bridge thread and web requests share.

    Args:
        writer: The writer to guard.
    """

    def __init__(self, writer) -> None:
        self.writer = writer
        self.lock = threading.Lock()

    def writerow(self, row: list) -> None:
        """Write one row while holding the lock."""
        with self.lock:
            self.writer.writerow(row)


class Controller:
    """Run the bridge loop and accept run and stop requests.

    ``step`` does one unit of work and is what the background thread
    calls in a loop; tests call it directly with a simulated clock.

    Args:
        bridge: Bridge on the two JP4 lines.
        settings: Speed and vacuum limits.
        name: Name shown on the page.
        address: Where the coater is reached, shown on the page.
    """

    def __init__(
        self,
        bridge: Bridge,
        settings: Settings,
        name: str = "Coater",
        address: str = "",
    ) -> None:
        self.bridge = bridge
        self.settings = settings
        self.name = name
        self.address = address
        self.lock = threading.Lock()
        self.state = "forwarding"
        self.profile = None
        self.countdown_end = None
        self.run_start = None
        self.stop_requested = False
        self.last_result = None
        self.closing = False
        self.thread = None

    def request_run(self, profile: StepProfile) -> None:
        """Queue a run; it starts after the countdown.

        Raises:
            ValueError: If a run is already under way, the speed is
                over the limit, or the machine is not ready.
        """
        if profile.target_rpm > self.settings.max_rpm:
            raise ValueError(
                f"{profile.target_rpm} rpm is above the "
                f"{self.settings.max_rpm} rpm limit"
            )
        with self.lock:
            if self.state != "forwarding":
                raise ValueError(f"busy: {self.state}")
            problem = self.bridge.ready_problem(self.settings.start_vacuum)
            if problem:
                raise ValueError(problem)
            self.profile = profile
            self.stop_requested = False
            self.countdown_end = (
                self.bridge.clock() + bridge_module.countdown_seconds
            )
            self.state = "countdown"
        self.bridge.record("web_run", repr(profile))

    def request_vacuum(self, on: bool) -> None:
        """Switch the shared vacuum state.

        Raises:
            ValueError: If a countdown or run is under way.
        """
        with self.lock:
            if self.state != "forwarding":
                raise ValueError(f"not during a run: {self.state}")
            self.bridge.set_vacuum(on)

    def request_stop(self) -> None:
        """Cancel the countdown or stop the run at once."""
        self.stop_requested = True
        self.bridge.record("web_stop", self.state)

    def step(self) -> None:
        """Forward frames, or advance the countdown, or run the step."""
        if self.state == "countdown":
            self.bridge.forward_once()
            problem = self.bridge.ready_problem(self.settings.start_vacuum)
            if self.stop_requested or problem:
                reason = (
                    "stopped from the PC" if self.stop_requested else problem
                )
                self.finish(RunResult(False, f"cancelled: {reason}", 0))
            elif self.bridge.clock() >= self.countdown_end:
                self.state = "running"
                self.run_start = self.bridge.clock()
                result = self.bridge.run_step(
                    self.profile,
                    self.settings.min_vacuum,
                    cancel=lambda: self.stop_requested,
                )
                self.finish(result)
            return
        self.bridge.forward_once()

    def finish(self, result: RunResult) -> None:
        """Record how a run ended and go back to forwarding."""
        with self.lock:
            self.last_result = result
            self.state = "forwarding"
            self.run_start = None
            self.countdown_end = None

    def status(self) -> dict:
        """Return a snapshot for the web page.

        ``set_rpm`` is the speed being commanded: the PC's command
        during a web run, otherwise the keypad's. ``act_rpm`` is the
        speed the mainboard measures.
        """
        bridge = self.bridge
        now = bridge.clock()
        command = bridge.last_command
        status = bridge.last_status
        sent = bridge.last_sent_command
        if sent is not None:
            set_rpm = sent.speed_rpm
        else:
            set_rpm = command.speed_rpm if command else None
        profile = self.profile
        return {
            "state": self.state,
            "countdown_seconds": (
                max(0.0, self.countdown_end - now)
                if self.countdown_end is not None
                else None
            ),
            "elapsed_seconds": (
                now - self.run_start if self.run_start is not None else None
            ),
            "profile": (
                {
                    "rpm": profile.target_rpm,
                    "accel": profile.acceleration_seconds,
                    "hold": profile.hold_seconds,
                }
                if profile
                else None
            ),
            "set_rpm": set_rpm,
            "act_rpm": status.speed_rpm if status else None,
            "vacuum_reading": status.vacuum_reading if status else None,
            "vacuum_on": bridge.vacuum_on,
            "keypad": (
                {
                    "vacuum": command.vacuum,
                    "run": command.run,
                    "speed_rpm": command.speed_rpm,
                }
                if command
                else None
            ),
            "links": {
                "keypad": not bridge.is_quiet(bridge.last_command_time),
                "mainboard": not bridge.is_quiet(bridge.last_status_time),
            },
            "connected": {
                "keypad": bridge.keypad.connected,
                "mainboard": bridge.mainboard.connected,
            },
            "ready_problem": bridge.ready_problem(self.settings.start_vacuum),
            "last_result": (
                asdict(self.last_result) if self.last_result else None
            ),
            "bad_frames": bridge.bad_frames,
            "limits": asdict(self.settings),
        }

    def start(self) -> None:
        """Start the background thread."""
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self) -> None:
        """Call `step` until `close` is called."""
        while not self.closing:
            self.step()
            self.bridge.sleep(bridge_module.poll_seconds)

    def close(self) -> None:
        """Stop any run and end the background thread."""
        self.request_stop()
        self.closing = True
        if self.thread is not None:
            self.thread.join(timeout=5)


@dataclass
class CoaterConfig:
    """One coater as listed in the config file.

    Attributes:
        id: Short name used in URLs, such as ``coater1``.
        name: Name shown on the page.
        keypad_port: URL or device of the keypad line.
        mainboard_port: URL or device of the mainboard line.
        settings: Speed and vacuum limits for this coater.
    """

    id: str
    name: str
    keypad_port: str
    mainboard_port: str
    settings: Settings = field(default_factory=Settings)


def load_config(path: Path, defaults: Settings) -> list[CoaterConfig]:
    """Read the coaters from a TOML file.

    Each ``[[coater]]`` table needs ``id`` and either ``host`` (a
    WIZ752SR: keypad on port 5001, mainboard on 5000) or both
    ``keypad_port`` and ``mainboard_port``. ``name``, ``max_rpm``,
    ``min_vacuum`` and ``start_vacuum`` are optional; the limits fall
    back to the ``[limits]`` table, then to ``defaults``.

    Raises:
        ValueError: If the file lists no coater or one is incomplete.
    """
    # utf-8-sig: Windows Notepad may start the file with a byte order mark.
    data = tomllib.loads(Path(path).read_text(encoding="utf-8-sig"))
    shared = data.get("limits", {})
    coaters = []
    for table in data.get("coater", []):
        coater_id = str(table.get("id", ""))
        if not coater_id_pattern.match(coater_id):
            raise ValueError(
                f"coater id {coater_id!r}: use lower-case letters, digits, "
                "'-' and '_'"
            )
        if any(c.id == coater_id for c in coaters):
            raise ValueError(f"coater id {coater_id!r} is used twice")
        keypad = table.get("keypad_port")
        mainboard = table.get("mainboard_port")
        if "host" in table:
            keypad_url, mainboard_url = coater_urls(table["host"])
            keypad = keypad or keypad_url
            mainboard = mainboard or mainboard_url
        if not (keypad and mainboard):
            raise ValueError(
                f"coater {coater_id!r} needs host, or keypad_port and "
                "mainboard_port"
            )

        def limit(key, table=table):
            return int(table.get(key, shared.get(key, getattr(defaults, key))))

        min_vacuum = limit("min_vacuum")
        start_vacuum = int(
            table.get("start_vacuum", shared.get("start_vacuum", min_vacuum))
        )
        if start_vacuum < min_vacuum:
            raise ValueError(
                f"coater {coater_id!r}: start_vacuum is below min_vacuum"
            )
        coaters.append(
            CoaterConfig(
                id=coater_id,
                name=str(table.get("name", coater_id)),
                keypad_port=keypad,
                mainboard_port=mainboard,
                settings=Settings(limit("max_rpm"), min_vacuum, start_vacuum),
            )
        )
    if not coaters:
        raise ValueError(f"{path} lists no [[coater]]")
    return coaters


def create_app(controllers) -> FastAPI:
    """Build the web app around one controller per coater.

    Args:
        controllers: Map from coater id to its controller; a single
            controller is accepted too and gets the id ``coater1``.

    Returns:
        The FastAPI application.
    """
    if isinstance(controllers, Controller):
        controllers = {"coater1": controllers}
    app = FastAPI(title="SPIN-1200D web control")

    def find(coater_id: str) -> Controller:
        controller = controllers.get(coater_id)
        if controller is None:
            raise HTTPException(
                status_code=404, detail=f"no coater {coater_id!r}"
            )
        return controller

    def summary(coater_id: str, controller: Controller) -> dict:
        return {
            "id": coater_id,
            "name": controller.name,
            "address": controller.address,
            **controller.status(),
        }

    @app.get("/", include_in_schema=False)
    def page() -> FileResponse:
        return FileResponse(page_path)

    @app.get("/api/coaters")
    def get_coaters() -> list[dict]:
        """Every coater: name, address and live state."""
        return [summary(i, c) for i, c in controllers.items()]

    @app.get("/api/coaters/{coater_id}/status")
    def get_status(coater_id: str) -> dict:
        """Live state, Set/Act speed, vacuum and link health."""
        return summary(coater_id, find(coater_id))

    @app.post("/api/coaters/{coater_id}/run", status_code=202)
    def post_run(coater_id: str, request: RunRequest) -> dict:
        """Start one step after a 3 s countdown."""
        controller = find(coater_id)
        profile = StepProfile(request.rpm, request.accel, request.hold)
        try:
            controller.request_run(profile)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        return summary(coater_id, controller)

    @app.post("/api/coaters/{coater_id}/vacuum")
    def post_vacuum(coater_id: str, request: VacuumRequest) -> dict:
        """Switch the vacuum on or off, as the keypad's VACUUM key does."""
        controller = find(coater_id)
        try:
            controller.request_vacuum(request.on)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        return summary(coater_id, controller)

    @app.post("/api/coaters/{coater_id}/stop")
    def post_stop(coater_id: str) -> dict:
        """Cancel the countdown or stop the run on one coater."""
        controller = find(coater_id)
        controller.request_stop()
        return summary(coater_id, controller)

    @app.post("/api/stop")
    def post_stop_all() -> list[dict]:
        """Cancel every countdown and stop every run."""
        for controller in controllers.values():
            controller.request_stop()
        return [summary(i, c) for i, c in controllers.items()]

    return app


def open_log(log_dir: Path | None, coater_id: str):
    """Open a line-buffered CSV log for one coater, or return None.

    Line buffering puts every row on disk at once, so a log survives a
    killed server.
    """
    if log_dir is None:
        return None, None
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = open(
        log_dir / f"{stamp}_{coater_id}.csv", "w", newline="", buffering=1
    )
    log = LockedWriter(csv.writer(log_file))
    log.writerow(["monotonic", "event", "detail"])
    log.writerow(
        [f"{time.monotonic():.3f}", "wall_clock", datetime.datetime.now()]
    )
    return log_file, log


def main() -> None:
    """Command-line entry point; see ``--help``."""
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--config",
        type=Path,
        help="TOML file listing the coaters (see coaters.toml)",
    )
    parser.add_argument(
        "--coater-host",
        help="instead of --config: one WIZ752SR at this address",
    )
    parser.add_argument("--keypad-port", help="socket://HOST:PORT or device")
    parser.add_argument("--mainboard-port", help="socket://HOST:PORT or device")
    parser.add_argument(
        "--log-dir", type=Path, help="folder for one CSV log per coater"
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to listen on (default: this PC only; 0.0.0.0 opens "
        "it to the network, which has not been tested)",
    )
    parser.add_argument("--port", type=int, default=default_web_port)
    parser.add_argument("--max-rpm", type=int, default=default_max_rpm)
    parser.add_argument(
        "--min-vacuum", type=int, default=bridge_module.default_min_vacuum
    )
    parser.add_argument("--start-vacuum", type=int)
    args = parser.parse_args()
    start_vacuum = args.start_vacuum or args.min_vacuum
    if start_vacuum < args.min_vacuum:
        parser.error("--start-vacuum must not be below --min-vacuum")
    defaults = Settings(args.max_rpm, args.min_vacuum, start_vacuum)

    if args.config:
        try:
            coaters = load_config(args.config, defaults)
        except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
            parser.exit(1, f"error: {error}\n")
    else:
        keypad, mainboard = args.keypad_port, args.mainboard_port
        if args.coater_host:
            keypad_url, mainboard_url = coater_urls(args.coater_host)
            keypad, mainboard = keypad or keypad_url, mainboard or mainboard_url
        if not (keypad and mainboard):
            parser.error(
                "give --config, --coater-host, or --keypad-port and "
                "--mainboard-port"
            )
        coaters = [CoaterConfig("coater1", "Coater 1", keypad, mainboard)]
        coaters[0].settings = defaults

    controllers = {}
    log_files = []
    for coater in coaters:
        log_file, log = open_log(args.log_dir, coater.id)
        if log_file:
            log_files.append(log_file)
        bridge = connect(
            coater.keypad_port, coater.mainboard_port, log=log, lazy=True
        )
        controller = Controller(
            bridge,
            coater.settings,
            name=coater.name,
            address=coater.mainboard_port.rsplit(":", 1)[0].replace(
                "socket://", ""
            ),
        )
        controller.start()
        controllers[coater.id] = controller
        print(
            f"{coater.id}: {coater.name}, keypad {coater.keypad_port}, "
            f"mainboard {coater.mainboard_port}",
            flush=True,
        )
    try:
        uvicorn.run(create_app(controllers), host=args.host, port=args.port)
    finally:
        for coater_id, controller in controllers.items():
            controller.close()
            print(f"{coater_id}: bad frames {controller.bridge.bad_frames}")
        for log_file in log_files:
            log_file.close()


if __name__ == "__main__":
    main()
