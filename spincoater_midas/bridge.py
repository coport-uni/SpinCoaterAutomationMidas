"""Put the PC between keypad and mainboard on JP4 (wiring B).

Two RS-232 lines replace the Blue and White wires. One faces the
keypad: it receives keypad frames and sends mainboard frames to the
keypad. The other faces the mainboard: it sends keypad frames to the
mainboard and receives mainboard frames.

Each line is a channel of a WIZ752SR serial-to-Ethernet board, opened
as ``socket://HOST:PORT`` (channel 0, port 5000, faces the mainboard;
channel 1, port 5001, faces the keypad). A local serial device path
works too.

Modes:
    listen   Read both cables, write nothing.
    forward  Pass frames through so the front panel works as before.
    run      Drive one recipe step from the PC while mainboard frames
             keep reaching the keypad LCD.

The run stops the spindle (speed 0, run off, vacuum kept on so the
substrate stays held) as soon as anything looks wrong: a key changes
the keypad frame, either side goes quiet, or the vacuum reading drops.
"""

import argparse
import csv
import datetime
import socket
import time
from dataclasses import dataclass, replace

from spincoater_midas import jp4_protocol as jp4
from spincoater_midas.profile import StepProfile

# The keypad sends about 19.2 frames per second (bench, 2026-11-17).
send_period_seconds = 0.052
poll_seconds = 0.002
# A side counts as silent after this long without a valid frame
# (about ten missed frames).
silence_limit_seconds = 0.5
# After a step or an abort, keep sending the stop frame this long so
# the mainboard is sure to see it before forwarding resumes.
stop_hold_seconds = 0.5
# Vacuum with a wafer read 643; an empty chuck read 163. A run needs a
# reading between the two to be sure a substrate is held.
default_min_vacuum = 400
# How long `run` waits for the operator to switch the vacuum on.
ready_timeout_seconds = 60.0
countdown_seconds = 3
# WIZ752SR channels (TCP server ports): channel 0 faces the mainboard,
# channel 1 the keypad (bench, 2026-12-07).
mainboard_tcp_port = 5000
keypad_tcp_port = 5001
# Wait this long between attempts to reopen a lost line.
reconnect_seconds = 1.0
# Reopen a line that has been silent this long. An unanswered keypad
# repeats its frame every 2.1 s, so a live line is never this quiet; a
# line that is, is most likely a TCP connection the board has dropped
# (power cycle, cable pulled) without the PC noticing.
stale_link_seconds = 5.0


def stop_frame(baseline: jp4.KeypadCommand) -> bytes:
    """Build a frame for speed 0 and run off, with the vacuum kept on.

    Args:
        baseline: Keypad command whose constant fields are copied.

    Returns:
        The complete frame, ready to send to the mainboard.
    """
    return jp4.build_keypad_frame(
        jp4.KeypadCommand(
            speed_rpm=0,
            vacuum=True,
            run=False,
            prefix=baseline.prefix,
            tail=baseline.tail,
        )
    )


class Link:
    """One serial line with its frame splitter.

    A line that fails (a TCP connection dropped, a USB cable pulled) is
    closed instead of raising: it then reads nothing and drops what is
    sent, so the bridge sees it as a quiet side and stops any run. With
    ``reopen`` it is opened again every `reconnect_seconds`, and also
    when it has been silent for `stale_link_seconds`.

    Args:
        port: Open port, or None to start closed.
        name: ``"keypad"`` or ``"mainboard"``, for the log.
        reopen: Optional function that opens the line again and
            returns the new port.
        clock: Monotonic clock in seconds.
        record: Function ``(event, detail)`` for the session log.
    """

    def __init__(
        self,
        port,
        name: str,
        reopen=None,
        clock=time.monotonic,
        record=None,
    ) -> None:
        self.port = port
        self.name = name
        self.reopen = reopen
        self.clock = clock
        self.record = record or (lambda event, detail="": None)
        self.splitter = jp4.FrameSplitter()
        self.next_attempt = clock()
        self.last_rx_time = clock()

    @property
    def connected(self) -> bool:
        """True while the line is open."""
        return self.port is not None

    def drop(self, error: Exception) -> None:
        """Close a failed line; `poll` reopens it later."""
        self.record("link_lost", f"{self.name}: {error}")
        try:
            self.port.close()
        except Exception:  # noqa: BLE001 - already failed; just let go
            pass
        self.port = None
        self.next_attempt = self.clock() + reconnect_seconds

    def try_reopen(self) -> None:
        """Open a closed line again, at most every `reconnect_seconds`."""
        if self.reopen is None or self.clock() < self.next_attempt:
            return
        self.next_attempt = self.clock() + reconnect_seconds
        try:
            self.port = self.reopen()
        except Exception as error:  # noqa: BLE001 - retried next time
            self.record("link_retry", f"{self.name}: {error}")
            return
        self.splitter = jp4.FrameSplitter()
        self.last_rx_time = self.clock()
        self.record("link_open", self.name)

    def poll(self) -> list[bytes]:
        """Return every complete frame received since the last poll."""
        if self.port is None:
            self.try_reopen()
            return []
        if (
            self.reopen is not None
            and self.clock() - self.last_rx_time > stale_link_seconds
        ):
            self.drop(TimeoutError("silent; reopening"))
            return []
        try:
            waiting = self.port.in_waiting
            if not waiting:
                return []
            data = self.port.read(waiting)
        except (OSError, ValueError, Exception) as error:  # noqa: BLE001
            self.drop(error)
            return []
        if data:
            self.last_rx_time = self.clock()
        return self.splitter.feed(data)

    def send(self, frame: bytes) -> None:
        """Write one complete frame (with STX and ETX), if the line is up."""
        if self.port is None:
            return
        try:
            self.port.write(frame)
        except Exception as error:  # noqa: BLE001 - see the class docstring
            self.drop(error)


@dataclass
class RunResult:
    """Outcome of one `Bridge.run_step` call.

    Attributes:
        completed: True if the whole step ran without an abort.
        reason: Why the run ended.
        peak_measured_rpm: Highest speed the mainboard reported.
    """

    completed: bool
    reason: str
    peak_measured_rpm: int


class Bridge:
    """Frame-level bridge between the keypad and mainboard cables.

    Args:
        keypad_port: Serial port wired to the keypad side.
        mainboard_port: Serial port wired to the mainboard side.
        clock: Monotonic clock in seconds; injectable for tests.
        sleep: Sleep function; injectable for tests.
        log: Optional ``csv.writer`` for every frame and event.
        reopen_keypad: Optional function that reopens the keypad line.
        reopen_mainboard: Optional function that reopens the mainboard
            line.
    """

    def __init__(
        self,
        keypad_port,
        mainboard_port,
        clock=time.monotonic,
        sleep=time.sleep,
        log=None,
        reopen_keypad=None,
        reopen_mainboard=None,
    ) -> None:
        self.clock = clock
        self.sleep = sleep
        self.log = log
        self.keypad = Link(
            keypad_port, "keypad", reopen_keypad, clock, self.record
        )
        self.mainboard = Link(
            mainboard_port, "mainboard", reopen_mainboard, clock, self.record
        )
        self.last_command = None
        self.last_command_time = None
        self.last_status = None
        self.last_status_time = None
        self.bad_frames = 0
        # The command the PC is sending during a run; None otherwise.
        self.last_sent_command = None
        # Set after a PC run; see `forward_once`. It also starts set, so a
        # bridge started while the keypad is mid-recipe (for example right
        # after another bridge process aborted a run) does not adopt it.
        self.stop_latched = True
        # The vacuum the PC asks for. It starts from the keypad's state,
        # each VACUUM press on the keypad toggles it, and the web page
        # can set it, so both act on one state.
        self.vacuum_on = None
        self.keypad_vacuum_seen = None

    def record(self, event: str, detail: str = "") -> None:
        """Write one line to the session log, if there is one."""
        if self.log is not None:
            self.log.writerow([f"{self.clock():.3f}", event, detail])

    def read_keypad(self) -> list[bytes]:
        """Poll the keypad cable and remember the latest valid command."""
        frames = []
        for frame in self.keypad.poll():
            try:
                self.last_command = jp4.parse_keypad_frame(frame)
            except jp4.FrameError:
                self.bad_frames += 1
                self.record("keypad_bad", frame.decode("ascii", "replace"))
                continue
            self.last_command_time = self.clock()
            self.record("keypad_rx", frame.decode("ascii"))
            self.track_keypad_vacuum(self.last_command.vacuum)
            frames.append(frame)
        return frames

    def track_keypad_vacuum(self, keypad_vacuum: bool) -> None:
        """Toggle the shared vacuum state when VACUUM is pressed.

        The keypad flips its own vacuum flag on each press, so a change
        in the flag is a press, whatever the PC has set meanwhile.
        """
        if self.vacuum_on is None:
            self.vacuum_on = keypad_vacuum
        elif keypad_vacuum != self.keypad_vacuum_seen:
            self.vacuum_on = not self.vacuum_on
            self.record("vacuum", f"keypad toggled it to {self.vacuum_on}")
        self.keypad_vacuum_seen = keypad_vacuum

    def set_vacuum(self, on: bool) -> None:
        """Switch the shared vacuum state from the PC."""
        self.vacuum_on = on
        self.record("vacuum", f"PC set it to {on}")

    def vacuum_command(self) -> bool:
        """Return the vacuum bit to send to the mainboard.

        It is the shared state, except that it stays on while the spindle
        turns, so a substrate is never released while spinning.
        """
        turning = self.last_status is not None and self.last_status.speed_rpm
        return bool(self.vacuum_on) or bool(turning)

    def read_mainboard(self) -> list[bytes]:
        """Poll the mainboard cable and remember the latest status."""
        frames = []
        for frame in self.mainboard.poll():
            try:
                self.last_status = jp4.parse_mainboard_frame(frame)
            except jp4.FrameError:
                self.bad_frames += 1
                self.record("mainboard_bad", frame.decode("ascii", "replace"))
                continue
            self.last_status_time = self.clock()
            self.record("mainboard_rx", frame.decode("ascii"))
            frames.append(frame)
        return frames

    def is_quiet(self, last_time) -> bool:
        """True if a side has not sent a valid frame recently."""
        return (
            last_time is None
            or self.clock() - last_time > silence_limit_seconds
        )

    def listen_once(self) -> None:
        """Read both cables without writing anything."""
        self.read_keypad()
        self.read_mainboard()

    def keypad_idle(self) -> bool:
        """True if the keypad is not running a recipe of its own."""
        command = self.last_command
        return not command.run and not command.speed_rpm

    def forward_once(self) -> None:
        """Pass every valid frame through to the other side.

        The vacuum bit is replaced by the shared vacuum state (see
        `vacuum_command`). After a PC run, a stop frame replaces each
        keypad frame until the keypad itself is idle. START and STOP are
        one key, so pressing it during a PC run starts the keypad's own
        recipe; without the latch that recipe would take over the
        spindle when forwarding resumed (bench, 2026-11-17).
        """
        for frame in self.read_keypad():
            if self.stop_latched and not self.keypad_idle():
                frame = stop_frame(self.last_command)
                self.record("to_mainboard", frame[1:-1].decode("ascii"))
                self.mainboard.send(frame)
                continue
            if self.stop_latched:
                self.stop_latched = False
                self.record("stop_released", "keypad is idle")
            command = replace(
                jp4.parse_keypad_frame(frame), vacuum=self.vacuum_command()
            )
            self.mainboard.send(jp4.build_keypad_frame(command))
        for frame in self.read_mainboard():
            self.keypad.send(jp4.wrap_frame(frame[:-2].decode("ascii")))

    def spin(self, seconds: float, step) -> None:
        """Call ``step`` repeatedly for a number of seconds."""
        end = self.clock() + seconds
        while self.clock() < end:
            step()
            self.sleep(poll_seconds)

    def ready_problem(self, min_vacuum: int) -> str:
        """Explain why a run may not start, or return an empty string."""
        if self.is_quiet(self.last_command_time):
            return "no frames from the keypad"
        if self.is_quiet(self.last_status_time):
            return "no frames from the mainboard"
        command = self.last_command
        if command.run or command.speed_rpm:
            return "keypad is running its own recipe"
        if not self.vacuum_on:
            return "vacuum is off (press VACUUM on the keypad or the page)"
        if self.last_status.speed_rpm:
            return "spindle is still turning"
        if self.last_status.vacuum_reading < min_vacuum:
            return (
                f"vacuum reading {self.last_status.vacuum_reading} is "
                f"below {min_vacuum} (is a substrate on the chuck?)"
            )
        return ""

    def send_stop(self, baseline: jp4.KeypadCommand) -> None:
        """Command speed 0 and run off, keeping vacuum, for a moment."""
        stop = stop_frame(baseline)
        self.last_sent_command = jp4.parse_keypad_frame(stop)
        end = self.clock() + stop_hold_seconds
        next_send = self.clock()
        while self.clock() < end:
            if self.clock() >= next_send:
                self.mainboard.send(stop)
                self.record("to_mainboard", stop[1:-1].decode("ascii"))
                next_send += send_period_seconds
            for frame in self.read_mainboard():
                self.keypad.send(jp4.wrap_frame(frame[:-2].decode("ascii")))
            self.read_keypad()
            self.sleep(poll_seconds)

    def run_step(
        self, profile: StepProfile, min_vacuum: int, cancel=None
    ) -> RunResult:
        """Drive one step from the PC, then hand back to the keypad.

        Call only when `ready_problem` returns an empty string. Keypad
        frames are watched but not forwarded during the run; mainboard
        frames keep going to the keypad.

        Args:
            profile: Speed, acceleration time and hold time.
            min_vacuum: Abort if the vacuum reading falls below this.
            cancel: Optional function polled during the run; the run
                stops as soon as it returns True (the web Stop button).

        Returns:
            Whether the step completed, and why the run ended.
        """
        baseline = self.last_command
        start = self.clock()
        next_send = start
        peak = 0
        reason = ""
        self.record("run_start", repr(profile))
        try:
            while True:
                now = self.clock()
                elapsed = now - start
                if elapsed >= profile.total_seconds:
                    break
                if now >= next_send:
                    command = jp4.KeypadCommand(
                        speed_rpm=profile.command_at(elapsed),
                        vacuum=True,
                        run=True,
                        prefix=baseline.prefix,
                        tail=baseline.tail,
                    )
                    frame = jp4.build_keypad_frame(command)
                    self.mainboard.send(frame)
                    self.last_sent_command = command
                    self.record("to_mainboard", frame[1:-1].decode("ascii"))
                    next_send += send_period_seconds
                for frame in self.read_mainboard():
                    self.keypad.send(jp4.wrap_frame(frame[:-2].decode("ascii")))
                    peak = max(peak, self.last_status.speed_rpm)
                if cancel is not None and cancel():
                    reason = "stopped from the PC"
                    break
                for _ in self.read_keypad():
                    if self.last_command != baseline:
                        reason = "keypad frame changed (a key was pressed)"
                if not reason and self.is_quiet(self.last_command_time):
                    reason = "keypad went quiet"
                if not reason and self.is_quiet(self.last_status_time):
                    reason = "mainboard went quiet"
                if not reason and self.last_status.vacuum_reading < min_vacuum:
                    reason = (
                        f"vacuum dropped to {self.last_status.vacuum_reading}"
                    )
                if reason:
                    break
                self.sleep(poll_seconds)
        except KeyboardInterrupt:
            reason = "interrupted by the operator"
        finally:
            self.send_stop(baseline)
            self.stop_latched = True
            self.last_sent_command = None
        completed = not reason
        reason = reason or "step completed"
        self.record("run_end", reason)
        return RunResult(completed, reason, peak)


class PortBusyError(RuntimeError):
    """A JP4 line is already open in another program."""


def tcp_url(host: str, port: int) -> str:
    """Return the pyserial URL of one WIZ752SR channel."""
    return f"socket://{host}:{port}"


def coater_urls(host: str) -> tuple[str, str]:
    """Return the (keypad, mainboard) URLs of the WIZ752SR at ``host``."""
    return tcp_url(host, keypad_tcp_port), tcp_url(host, mainboard_tcp_port)


def open_port(path: str):
    """Open one JP4 line: 19200 8N1, non-blocking.

    ``path`` is either ``socket://HOST:PORT`` (a WIZ752SR channel, whose
    baud rate is set on the board) or a local serial device.

    A local port is locked and a WIZ752SR channel takes one client at a
    time, so the bridge and the web server (or two copies of either)
    cannot both send frames to the mainboard.

    Raises:
        PortBusyError: If another program holds the line.
        serial.SerialException: If the line cannot be opened at all.
    """
    import serial

    if "://" in path:
        return open_tcp(path)
    port = serial.Serial()
    port.port = path
    port.baudrate = jp4.baud_rate
    port.timeout = 0
    port.dtr = False
    port.rts = False
    port.exclusive = True
    try:
        port.open()
    except serial.SerialException as error:
        if "lock" not in str(error):
            raise
        raise PortBusyError(
            f"{path} is in use; is the bridge or the server already running?"
        ) from error
    port.reset_input_buffer()
    return port


def open_tcp(url: str):
    """Open a WIZ752SR channel through pyserial's ``socket://`` handler.

    Nagle's algorithm is switched off so each 16-byte frame leaves at
    once instead of waiting for the previous one to be acknowledged.

    Raises:
        PortBusyError: If the board refuses the connection, which it
            does while another client holds the channel.
        serial.SerialException: If the board cannot be reached.
    """
    import serial

    port = serial.serial_for_url(url, do_not_open=True)
    port.timeout = 0
    try:
        port.open()
    except serial.SerialException as error:
        text = str(error).lower()
        if "refused" in text or "10061" in text:
            raise PortBusyError(
                f"{url} refused the connection; is the bridge, the server "
                "or the WIZnet tool's Terminal already connected?"
            ) from error
        raise
    sock = getattr(port, "_socket", None)
    if sock is not None:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    return port


def connect(
    keypad_path: str,
    mainboard_path: str,
    log=None,
    lazy: bool = False,
    **kwargs,
):
    """Open both lines and build a `Bridge` that reopens them if lost.

    Args:
        keypad_path: URL or device of the keypad line.
        mainboard_path: URL or device of the mainboard line.
        log: Optional ``csv.writer`` for every frame and event.
        lazy: Start with both lines closed and let the bridge open them
            in the background, so an unreachable coater does not stop
            a server that runs several.

    Raises:
        PortBusyError: If another program holds either line (only when
            not ``lazy``).
    """
    if lazy:
        return Bridge(
            None,
            None,
            log=log,
            reopen_keypad=lambda: open_port(keypad_path),
            reopen_mainboard=lambda: open_port(mainboard_path),
            **kwargs,
        )
    keypad = open_port(keypad_path)
    try:
        mainboard = open_port(mainboard_path)
    except Exception:
        keypad.close()
        raise
    return Bridge(
        keypad,
        mainboard,
        log=log,
        reopen_keypad=lambda: open_port(keypad_path),
        reopen_mainboard=lambda: open_port(mainboard_path),
        **kwargs,
    )


def identify(paths: list[str], seconds: float = 2.0) -> dict[str, str]:
    """Report which cable hears the keypad and which the mainboard.

    Only reads; nothing is written. The cable that receives ``C``
    frames is on the keypad side.

    Args:
        paths: Serial device paths or ``socket://`` URLs to check.
        seconds: Listening time per port.

    Returns:
        Map from path to ``"keypad"``, ``"mainboard"``, ``"silent"``,
        ``"garbled"`` (bytes but no valid frame: check the baud rate),
        ``"busy"`` if another program holds the port, or
        ``"unreachable"``.
    """
    import serial

    roles = {}
    for path in paths:
        try:
            port = open_port(path)
        except PortBusyError:
            roles[path] = "busy"
            continue
        except serial.SerialException:
            roles[path] = "unreachable"
            continue
        splitter = jp4.FrameSplitter()
        frames = []
        received = 0
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            data = port.read(port.in_waiting or 1)
            received += len(data)
            frames += splitter.feed(data)
            if not data:
                time.sleep(poll_seconds)
        port.close()
        keypad_frames = sum(1 for f in frames if f.startswith(b"C"))
        if not frames:
            roles[path] = "garbled" if received else "silent"
        elif keypad_frames > len(frames) // 2:
            roles[path] = "keypad"
        else:
            roles[path] = "mainboard"
    return roles


def main() -> None:
    """Command-line entry point; see ``--help``."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--host",
        help="WIZ752SR address; sets both ports (keypad on 5001, "
        "mainboard on 5000)",
    )
    parser.add_argument("--keypad-port", help="socket://HOST:PORT or device")
    parser.add_argument("--mainboard-port", help="socket://HOST:PORT or device")
    parser.add_argument("--log", help="CSV file for every frame and event")
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("identify", help="find which port faces which board")
    for name, text in (
        ("listen", "log both directions, write nothing"),
        ("forward", "pass frames both ways so the keypad works"),
    ):
        mode = sub.add_parser(name, help=text)
        mode.add_argument("--seconds", type=float, default=60.0)
    run = sub.add_parser("run", help="drive one step from the PC")
    run.add_argument("--rpm", type=int, required=True)
    run.add_argument("--accel", type=float, required=True)
    run.add_argument("--hold", type=float, required=True)
    run.add_argument(
        "--min-vacuum",
        type=int,
        default=default_min_vacuum,
        help="stop the run if the vacuum reading falls below this",
    )
    run.add_argument(
        "--start-vacuum",
        type=int,
        help="reading needed to start (default: --min-vacuum); set it "
        "above --min-vacuum so reading noise cannot stop a run at once",
    )
    run.add_argument(
        "--yes",
        action="store_true",
        help="confirm that the operator is at the machine",
    )
    args = parser.parse_args()
    if args.host:
        keypad_url, mainboard_url = coater_urls(args.host)
        args.keypad_port = args.keypad_port or keypad_url
        args.mainboard_port = args.mainboard_port or mainboard_url

    if args.mode == "identify":
        if args.keypad_port or args.mainboard_port:
            paths = [p for p in (args.mainboard_port, args.keypad_port) if p]
        else:
            import glob

            paths = sorted(glob.glob("/dev/serial/by-id/*"))
        for path, role in identify(paths).items():
            print(f"{role:11s} {path}")
        return
    if not (args.keypad_port and args.mainboard_port):
        parser.error("give --host, or --keypad-port and --mainboard-port")
    if args.mode == "run" and not args.yes:
        parser.error("run needs --yes: the operator must be at the machine")
    if args.mode == "run":
        if args.start_vacuum is None:
            args.start_vacuum = args.min_vacuum
        if args.start_vacuum < args.min_vacuum:
            parser.error("--start-vacuum must not be below --min-vacuum")

    log_file = open(args.log, "w", newline="") if args.log else None
    log = csv.writer(log_file) if log_file else None
    if log:
        log.writerow(["monotonic", "event", "detail"])
        log.writerow(
            [f"{time.monotonic():.3f}", "wall_clock", datetime.datetime.now()]
        )
    try:
        bridge = connect(args.keypad_port, args.mainboard_port, log=log)
    except PortBusyError as error:
        parser.exit(1, f"error: {error}\n")
    try:
        if args.mode == "listen":
            bridge.spin(args.seconds, bridge.listen_once)
        elif args.mode == "forward":
            bridge.spin(args.seconds, bridge.forward_once)
        else:
            profile = StepProfile(args.rpm, args.accel, args.hold)
            deadline = time.monotonic() + ready_timeout_seconds
            problem = "waiting"
            while problem and time.monotonic() < deadline:
                bridge.spin(0.5, bridge.forward_once)
                problem = bridge.ready_problem(args.start_vacuum)
                if problem:
                    print(f"not ready: {problem}", flush=True)
            if problem:
                print("gave up waiting; nothing was started")
                return
            for count in range(countdown_seconds, 0, -1):
                print(f"starting in {count} s (Ctrl+C to cancel)", flush=True)
                bridge.spin(1.0, bridge.forward_once)
                problem = bridge.ready_problem(args.start_vacuum)
                if problem:
                    print(f"cancelled: {problem}")
                    return
            result = bridge.run_step(profile, args.min_vacuum)
            print(
                f"{result.reason}; peak measured {result.peak_measured_rpm} rpm"
            )
            bridge.spin(2.0, bridge.forward_once)
    except KeyboardInterrupt:
        print("stopped by the operator")
    finally:
        last = bridge.last_status
        print(f"bad frames: {bridge.bad_frames}; last mainboard status: {last}")
        if log_file:
            log_file.close()


if __name__ == "__main__":
    main()
