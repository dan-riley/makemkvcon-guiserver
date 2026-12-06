"""The two ways of talking to `makemkvcon guiserver`.

Both offer send(cmd, args, data), receive() -> (cmd, args, data) and close().
Windows uses shared memory; Linux and macOS use stdin/stdout.
"""
import ctypes
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time

from .errors import MakeMKVError

ABI = "A0001"
READ_TIMEOUT = 600


def find_makemkvcon():
    """Locate the real makemkvcon. The MAKEMKVCON environment variable wins."""
    override = os.environ.get("MAKEMKVCON")
    if override:
        return override
    if os.name == "nt":
        name = "makemkvcon64.exe" if sys.maxsize > 2**32 else "makemkvcon.exe"
        for variable in ("ProgramFiles(x86)", "ProgramFiles"):
            path = os.path.join(os.environ.get(variable, ""), "MakeMKV", name)
            if os.path.isfile(path):
                return path
    else:
        name = "makemkvcon"
        mac = "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon"
        if sys.platform == "darwin" and os.path.isfile(mac):
            return mac
    found = shutil.which(name)
    if found:
        return found
    raise MakeMKVError("cannot find %s; set the MAKEMKVCON environment variable to its path" % name)


def _header(cmd, args, data):
    return (cmd << 24) | (len(args) << 16) | len(data)


def _console_options():
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


class _Transport:
    suffix: str | None = None

    def __init__(self, executable):
        try:
            self.process = subprocess.Popen(
                [executable, "guiserver", "%s+%s" % (ABI, self.suffix)], bufsize=0,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                **_console_options())
        except OSError as error:
            raise MakeMKVError("could not start %s: %s" % (executable, error))
        self._incoming = queue.Queue()
        self._buffer = bytearray()
        threading.Thread(target=self._pump, daemon=True).start()
        try:
            self._connect(self._banner())
        except BaseException:
            self.close()
            raise

    def _pump(self):
        while True:
            try:
                chunk = self.process.stdout.read(65536)
            except (OSError, ValueError):
                chunk = b""
            self._incoming.put(chunk)
            if not chunk:
                return

    def _read(self, count, timeout=READ_TIMEOUT):
        while len(self._buffer) < count:
            try:
                chunk = self._incoming.get(timeout=timeout)
            except queue.Empty:
                raise MakeMKVError("timed out waiting for the engine")
            if not chunk:
                raise MakeMKVError("the engine closed the connection")
            self._buffer.extend(chunk)
        out = bytes(self._buffer[:count])
        del self._buffer[:count]
        return out

    def _banner(self):
        banner = bytearray()
        while not banner.endswith(b"$"):
            banner += self._read(1, timeout=30)
            if len(banner) > 512:
                break
        text = banner.decode("ascii", "replace").rstrip("$")
        version, _, answer = text.partition(":")
        if version != ABI:
            raise MakeMKVError("engine speaks %r, this library speaks %r" % (version, ABI))
        if answer in ("", "-"):
            raise MakeMKVError("engine refused the %r transport" % self.suffix)
        return answer

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


class PipeTransport(_Transport):
    suffix = "std"

    def _connect(self, answer):
        while self._read(1, timeout=30) != b"\xaa":
            pass
        self._write(b"\xbb")

    def _write(self, data):
        try:
            view = memoryview(data)
            while view:
                view = view[self.process.stdin.write(view):]
        except OSError as error:
            raise MakeMKVError("lost the engine: %s" % error)

    def send(self, cmd, args=(), data=b""):
        if not args and not data and cmd < 16:
            self._write(bytes([0xF0 | cmd]))
        else:
            self._write(struct.pack("<%dI" % (1 + len(args)), _header(cmd, args, data), *args) + data)

    def receive(self):
        first = self._read(1)
        if first[0] >= 0xF0:
            return first[0] - 0xF0, [], b""
        header = struct.unpack("<I", first + self._read(3))[0]
        count, size = (header >> 16) & 0xFF, header & 0xFFFF
        args = list(struct.unpack("<%dI" % count, self._read(4 * count)))
        return header >> 24, args, self._read(size)


def _windows_api():
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.MapViewOfFile.restype = ctypes.c_void_p
    k32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.ReleaseSemaphore.argtypes = [wintypes.HANDLE, wintypes.LONG, ctypes.c_void_p]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    return k32


class SharedMemoryTransport(_Transport):
    """Memory layout: command, flags, 2 unused words, 32 arguments, text buffer."""
    suffix = "shm"
    FLAGS, ARGS, TEXT = 4, 16, 144
    START, EXIT, NOMEM = 0x01000000, 0x02000000, 0x04000000

    def __init__(self, executable):
        self._api = None
        self._view = None
        self._handles = []
        super().__init__(executable)

    def _connect(self, answer):
        # The reply is a handle, hex written as a-p, that the engine put in OUR process.
        section = 0
        for letter in answer:
            digit = ord(letter) - ord("a")
            if not 0 <= digit < 16:
                raise MakeMKVError("unexpected engine reply %r" % answer)
            section = section * 16 + digit
        self._api = _windows_api()
        self._view = self._api.MapViewOfFile(section, 6, 0, 0, 0)  # read and write
        if not self._view:
            raise MakeMKVError("cannot map shared memory (Windows error %d)" % ctypes.get_last_error())
        self._to_engine, self._from_engine = struct.unpack("<2Q", self._peek(self.ARGS, 16))
        self._handles = [section, self._to_engine, self._from_engine]
        self._set_flags(self.START)

    def _peek(self, offset, size):
        return ctypes.string_at(self._view + offset, size)

    def _poke(self, offset, data):
        ctypes.memmove(self._view + offset, data, len(data))

    def _set_flags(self, bits):
        flags = struct.unpack("<I", self._peek(self.FLAGS, 4))[0]
        self._poke(self.FLAGS, struct.pack("<I", flags | bits))

    def send(self, cmd, args=(), data=b""):
        if args:
            self._poke(self.ARGS, struct.pack("<%dI" % len(args), *args))
        if data:
            self._poke(self.TEXT, data)
        self._poke(0, struct.pack("<I", _header(cmd, args, data)))
        if not self._api.ReleaseSemaphore(self._to_engine, 1, None):
            raise MakeMKVError("cannot signal the engine")

    def receive(self):
        deadline = time.monotonic() + READ_TIMEOUT
        while True:
            result = self._api.WaitForSingleObject(self._from_engine, 100)
            if result == 0:
                break
            if result != 0x102:  # 0x102: still waiting
                raise MakeMKVError("waiting for the engine failed")
            if self.process.poll() is not None:
                raise MakeMKVError("the engine exited")
            if time.monotonic() > deadline:
                raise MakeMKVError("timed out waiting for the engine")
        header, flags = struct.unpack("<2I", self._peek(0, 8))
        if flags & self.NOMEM:
            raise MakeMKVError("the engine is out of memory")
        count, size = (header >> 16) & 0xFF, header & 0xFFFF
        args = list(struct.unpack("<%dI" % count, self._peek(self.ARGS, 4 * count)))
        return header >> 24, args, self._peek(self.TEXT, size)

    def close(self):
        if self._view:
            self._set_flags(self.EXIT | 1)
        super().close()
        if self._view:
            self._api.UnmapViewOfFile(self._view)
            self._view = None
            for handle in self._handles:
                self._api.CloseHandle(handle)


def connect(executable):
    return (SharedMemoryTransport if os.name == "nt" else PipeTransport)(executable)
