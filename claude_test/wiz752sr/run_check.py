"""Run one step through the web server and record what the coater reports.

Switches the vacuum on, waits until the reading shows a held substrate,
starts one step, and polls the coater's status until the run ends and
the spindle is still. Every poll is written to a CSV (time, state, Set,
Act, vacuum reading, link health), and a summary is printed.

The operator must be at the machine: this spins the spindle.

Usage:
    python claude_test/wiz752sr/run_check.py --coater coater1 \
        --rpm 1234 --accel 5 --hold 5 --out run.csv
"""

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.request

poll_seconds = 0.2


def call(base: str, path: str, body=None):
    """GET when ``body`` is None, else POST it as JSON.

    Returns:
        The HTTP status code and the decoded reply.
    """
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        base + path,
        data=data,
        method="GET" if body is None else "POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as reply:
            return reply.status, json.load(reply)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def summarize(rows: list[list], accel: float) -> None:
    """Print the run's length, peak and hold speed, and vacuum range."""
    running = [r for r in rows if r[1] == "running"]
    if not running:
        print("never ran")
        return
    first = float(running[0][0])
    print(
        f"running {len(running)} polls, {float(running[-1][0]) - first:.1f} s"
    )
    acts = [r[3] for r in running if r[3] is not None]
    vacs = [r[4] for r in running if r[4] is not None]
    # Hold: from 1 s after ACL until the PC drops the command to 0.
    target = max(r[2] or 0 for r in running)
    hold = [
        r[3]
        for r in running
        if float(r[0]) - first > accel + 1.0
        and r[2] == target
        and r[3] is not None
    ]
    if acts:
        print(f"act peak {max(acts)} rpm")
    if hold:
        print(
            f"hold (from ACL + 1 s): avg {sum(hold) / len(hold):.0f} rpm, "
            f"min {min(hold)}, max {max(hold)}"
        )
    if vacs:
        print(f"vacuum during run: min {min(vacs)}, max {max(vacs)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--coater", default="coater1")
    parser.add_argument("--rpm", type=int, required=True)
    parser.add_argument("--accel", type=float, required=True)
    parser.add_argument("--hold", type=float, required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--vacuum-wait", type=float, default=10.0)
    parser.add_argument(
        "--vacuum-off-after",
        action="store_true",
        help="switch the vacuum off once the spindle has stopped",
    )
    args = parser.parse_args()
    root = f"/api/coaters/{args.coater}"

    _, status = call(args.server, root + "/status")
    print(
        f"before: links {status['links']}, vacuum_on {status['vacuum_on']}, "
        f"reading {status['vacuum_reading']}, act {status['act_rpm']}"
    )
    code, _ = call(args.server, root + "/vacuum", {"on": True})
    print(f"vacuum on -> HTTP {code}")
    deadline = time.monotonic() + args.vacuum_wait
    while time.monotonic() < deadline:
        _, status = call(args.server, root + "/status")
        if not status["ready_problem"]:
            break
        time.sleep(poll_seconds)
    print(
        f"vacuum reading {status['vacuum_reading']}; "
        f"ready_problem {status['ready_problem']!r}"
    )
    if status["ready_problem"]:
        print("not started")
        return 1

    body = {"rpm": args.rpm, "accel": args.accel, "hold": args.hold}
    code, reply = call(args.server, root + "/run", body)
    print(f"run {body} -> HTTP {code}")
    if code != 202:
        print(reply)
        return 1

    start = time.monotonic()
    rows = []
    seen_running = False
    while True:
        _, s = call(args.server, root + "/status")
        t = time.monotonic() - start
        rows.append(
            [
                f"{t:.2f}",
                s["state"],
                s["set_rpm"],
                s["act_rpm"],
                s["vacuum_reading"],
                s["vacuum_on"],
                s["links"]["keypad"],
                s["links"]["mainboard"],
                s["bad_frames"],
            ]
        )
        seen_running = seen_running or s["state"] == "running"
        # Back to forwarding: the run ended, or the countdown was cancelled.
        if s["state"] == "forwarding" and not s["act_rpm"]:
            break
        if t > args.accel + args.hold + 30:
            call(args.server, root + "/stop", {})
            print("timed out; stop sent")
            break
        time.sleep(poll_seconds)

    if args.vacuum_off_after:
        code, _ = call(args.server, root + "/vacuum", {"on": False})
        print(f"vacuum off -> HTTP {code}")
    with open(args.out, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "t_s",
                "state",
                "set_rpm",
                "act_rpm",
                "vacuum",
                "vacuum_on",
                "keypad_link",
                "mainboard_link",
                "bad_frames",
            ]
        )
        writer.writerows(rows)

    print(f"result: {s['last_result']}")
    summarize(rows, args.accel)
    print(f"bad frames {s['bad_frames']}; log {args.out}")
    result = s["last_result"]
    return 0 if result and result["completed"] else 1


if __name__ == "__main__":
    sys.exit(main())
