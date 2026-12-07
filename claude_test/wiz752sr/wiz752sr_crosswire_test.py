#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WIZ752SR-125 cross-wired RS-232 loopback 시험 스크립트

전제 조건
  1. 두 채널 모두 Operation mode 가 TCP server 이다.
  2. RS-232C-1 과 RS-232C-2 가 서로 교차 연결되어 있다.
     TXD(3번) 와 RXD(2번) 를 서로 엇갈리게, GND(5번) 는 서로 연결한다.
  3. 두 채널의 Baud rate, Data bit, Parity, Stop bit, Flow control 이 같다.
  4. 다른 프로그램이 5000, 5001 번 포트에 접속해 있지 않다.
     Configuration Tool 의 Terminal 이 열려 있으면 접속이 거부된다.

사용 예
  python wiz752sr_crosswire_test.py
  python wiz752sr_crosswire_test.py --host 192.168.1.111 --count 100 --size 256
  python wiz752sr_crosswire_test.py --sizes 1 20 512 2048 --baud 115200

표준 라이브러리만 사용하며 Python 3.6 이상에서 동작한다.
"""

import argparse
import os
import socket
import sys
import time


def open_socket(host, port, timeout):
    """보드의 TCP server 포트에 접속한다."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except ConnectionRefusedError:
        raise SystemExit(
            "[오류] {}:{} 접속이 거부되었습니다. 다른 프로그램이 이 포트를 "
            "사용 중인지, 채널이 TCP server 인지 확인하십시오.".format(
                host, port
            )
        )
    except (socket.timeout, OSError) as exc:
        raise SystemExit("[오류] {}:{} 접속 실패: {}".format(host, port, exc))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock


def read_exact(sock, length, timeout):
    """length 바이트가 모이거나 timeout 이 지날 때까지 수신한다."""
    data = bytearray()
    deadline = time.monotonic() + timeout
    while len(data) < length:
        remain = deadline - time.monotonic()
        if remain <= 0:
            break
        sock.settimeout(remain)
        try:
            chunk = sock.recv(length - len(data))
        except socket.timeout:
            break
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def drain(sock, wait):
    """시험 전에 남아 있는 수신 데이터를 비우고 그 크기를 돌려준다."""
    total = 0
    sock.settimeout(wait)
    while True:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        if not chunk:
            break
        total += len(chunk)
    return total


def make_payload(size, pattern):
    """시험용 데이터를 만든다."""
    if pattern == "random":
        return os.urandom(size)
    base = b"0123456789ABCDEF"
    return (base * (size // len(base) + 1))[:size]


def run_once(tx, rx, payload, timeout):
    """tx 로 보내고 rx 에서 받아 비교한다. (일치 여부, 수신 크기, 소요 ms)"""
    start = time.monotonic()
    tx.sendall(payload)
    received = read_exact(rx, len(payload), timeout)
    elapsed_ms = (time.monotonic() - start) * 1000.0
    return received == payload, len(received), elapsed_ms


def main():
    parser = argparse.ArgumentParser(
        description="WIZ752SR-125 cross-wired RS-232 loopback 시험"
    )
    parser.add_argument("--host", default="192.168.1.111", help="보드 IP")
    parser.add_argument(
        "--port0", type=int, default=5000, help="채널 0 Local port"
    )
    parser.add_argument(
        "--port1", type=int, default=5001, help="채널 1 Local port"
    )
    parser.add_argument(
        "--count", type=int, default=10, help="크기별, 방향별 반복 횟수"
    )
    parser.add_argument(
        "--sizes",
        type=int,
        nargs="+",
        default=[20, 512],
        help="전송 크기 목록, 단위 byte",
    )
    parser.add_argument("--size", type=int, help="전송 크기 하나만 지정")
    parser.add_argument(
        "--pattern",
        choices=["ascii", "random"],
        default="ascii",
        help="ascii 는 고정 문자열, random 은 임의의 binary",
    )
    parser.add_argument(
        "--baud",
        type=int,
        default=115200,
        help="예상 소요 시간 계산용 Baud rate",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="접속과 수신 대기 시간, 단위 초",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.05,
        help="전송 사이 대기 시간, 단위 초",
    )
    args = parser.parse_args()

    sizes = [args.size] if args.size else args.sizes

    print(
        "대상: {}  채널0={}  채널1={}".format(args.host, args.port0, args.port1)
    )
    sock0 = open_socket(args.host, args.port0, args.timeout)
    sock1 = open_socket(args.host, args.port1, args.timeout)
    print("두 포트 접속 완료")

    total = 0
    failed = 0
    try:
        time.sleep(0.3)
        stale0 = drain(sock0, 0.3)
        stale1 = drain(sock1, 0.3)
        print(
            "시험 전 잔여 데이터: 채널0={} B, 채널1={} B".format(stale0, stale1)
        )
        print()
        print(
            "{:<14}{:>8}{:>8}{:>8}{:>10}{:>10}{:>10}{:>10}".format(
                "방향",
                "크기B",
                "성공",
                "실패",
                "최소ms",
                "평균ms",
                "최대ms",
                "이론ms",
            )
        )

        directions = [
            ("{}->{}".format(args.port0, args.port1), sock0, sock1),
            ("{}->{}".format(args.port1, args.port0), sock1, sock0),
        ]
        for size in sizes:
            # 8-N-1 기준 1 byte 는 10 bit 이다.
            ideal_ms = size * 10 * 1000.0 / args.baud
            for label, tx, rx in directions:
                ok = 0
                ng = 0
                times = []
                for index in range(args.count):
                    payload = make_payload(size, args.pattern)
                    match, got, elapsed = run_once(
                        tx, rx, payload, args.timeout
                    )
                    if match:
                        ok += 1
                        times.append(elapsed)
                    else:
                        ng += 1
                        print(
                            "  [실패] {} {}회차: 송신 {} B, 수신 {} B".format(
                                label, index + 1, size, got
                            )
                        )
                        # 뒤늦게 도착하는 데이터가 다음 회차에 섞이지 않게 비운다.
                        drain(rx, 0.5)
                    time.sleep(args.interval)
                total += ok + ng
                failed += ng
                if times:
                    stats = (min(times), sum(times) / len(times), max(times))
                else:
                    stats = (0.0, 0.0, 0.0)
                print(
                    "{:<14}{:>8}{:>8}{:>8}{:>10.1f}{:>10.1f}{:>10.1f}{:>10.1f}".format(
                        label,
                        size,
                        ok,
                        ng,
                        stats[0],
                        stats[1],
                        stats[2],
                        ideal_ms,
                    )
                )

        # 송신한 쪽으로 되돌아온 데이터가 있는지 확인한다.
        echo0 = drain(sock0, 0.3)
        echo1 = drain(sock1, 0.3)
        print()
        print(
            "시험 후 잔여 데이터: 채널0={} B, 채널1={} B".format(echo0, echo1)
        )
    finally:
        sock0.close()
        sock1.close()

    print(
        "총 {}회 중 성공 {}회, 실패 {}회".format(total, total - failed, failed)
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
