#!/usr/bin/env python3
"""Stand-in engine that answers an open command with a fatal exit, after writing
its complaint to stderr - the shape of the iso: failure being diagnosed."""
import os, sys, struct
i, o = sys.stdin.buffer, sys.stdout.buffer
sys.stderr.write("makemkvcon: cannot open the ISO: no UDF volume descriptor\n")
sys.stderr.flush()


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


w(b"A0001:std$\xaa")
assert i.read(1) == b"\xbb"
while True:
    c, a, d = recv()
    if c == 17:  # UpdateAvailableDrives: one drive with a disc in it
        cb(194, [0, 7, 2, 0], b"D\0X\0E\0")
        send(1, [1])
        continue
    if c in (18, 19):  # OpenFile / OpenCdDisk: the engine gives up instead
        cb(200, [4102, 0], b"disc open failed: cannot read UDF\0")
        send(201)  # apBackExit
        break
    send(1, [1])
sys.exit(3)
