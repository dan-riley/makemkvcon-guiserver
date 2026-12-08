#!/usr/bin/env python3
"""Stand-in engine for the case where a drive scan outlives the call that
started it, which is what happens with no optical drive installed: the engine
reports "The program can't find any usable optical drives." while a scan job is
still running.

It records whether its scan job had finished by the time the open command
arrived, so the test can prove the client does not open an image in the middle
of a drive scan.
"""
import os, sys, struct, time

i, o = sys.stdin.buffer, sys.stdout.buffer
SCAN_SECONDS = float(os.environ.get("SCAN_SECONDS", "0.4"))

scan_open = False      # a scan job is currently in flight
scan_finished = None   # when the in-flight scan ended, for ordering checks


def w(b):
    o.write(b)
    o.flush()


def send(c, a=(), d=b""):
    if not a and not d and c < 16:
        w(bytes([0xf0 | c]))
        return
    w(struct.pack("<%dI" % (1 + len(a)), (c << 24) | (len(a) << 16) | len(d), *a) + d)


def recv():
    f = i.read(1)
    if not f:
        sys.exit()
    if f[0] >= 0xf0:
        return f[0] - 0xf0, [], b""
    h = struct.unpack("<I", f + i.read(3))[0]
    n = (h >> 16) & 255
    return h >> 24, list(struct.unpack("<%dI" % n, i.read(4 * n))), i.read(h & 0xffff)


def cb(*a):
    send(*a)
    assert recv()[0] == 2


def record(value):
    path = os.environ.get("ORDER_LOG")
    if path:
        with open(path, "a") as handle:
            handle.write(value + "\n")


w(b"A0001:std$\xaa")
assert i.read(1) == b"\xbb"
scan_end = None

while True:
    c, a, d = recv()
    if c == 32:
        send(1, [1], b"fake\0")
        continue
    if c == 17:  # UpdateAvailableDrives: start a scan, answer, keep scanning
        cb(192)  # enter job
        cb(200, [3400, 0], b"The program can't find any usable optical drives.\0")
        scan_open, scan_end = True, time.monotonic() + SCAN_SECONDS
        send(1, [1])
        continue
    if c == 4:  # OnIdle: the scan finishes some time after it was started
        if scan_open and time.monotonic() >= scan_end:
            cb(193)  # leave job
            scan_open, scan_finished = False, time.monotonic()
        send(1, [1])
        continue
    if c in (18, 19, 20, 38):  # the open itself
        record("scan_still_running=%s" % scan_open)
        cb(192)
        cb(202, [1, 0, 3])
        for t in range(3):
            cb(203, [t, 10 + t, 0, 1, 0, 0, 0])
            cb(204, [t, 0, 20 + t, 0])
        cb(193)
        send(1, [1])
        continue
    if c == 3:
        send(1, [1])
        break
    send(1, [1])
