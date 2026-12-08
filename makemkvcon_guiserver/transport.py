"""The two ways of talking to `makemkvcon guiserver`.

Both offer send(cmd, args, data), receive() -> (cmd, args, data) and close().
Windows and Linux use shared memory; macOS uses stdin/stdout.
"""
import ctypes
import mmap
import os
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

from .errors import MakeMKVError

from . import __version__

ABI = "A0001"
READ_TIMEOUT = 600

# Windows aborts are far more informative than the raw number.
EXIT_NAMES = {
    0xC0000005: "access violation - the engine crashed",
    0xC0000374: "heap corruption - the engine crashed",
    0xC0000409: "stack buffer overrun - the engine crashed",
    0x80000003: "breakpoint / debugger present",
}


def describe_exit(code):
    """An engine exit code, named when it is a known Windows abort."""
    if code is None:
        return ""
    name = EXIT_NAMES.get(code & 0xFFFFFFFF, "")
    return " (exit code %s%s)" % (code, ": " + name if name else "")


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
        # Keep whatever the engine writes to stderr: when it dies mid-command its
        # own words are usually the only clue, and discarding them makes every
        # failure look like "the engine exited". MAKEMKVCON_LOG keeps the file.
        keep = os.environ.get("MAKEMKVCON_LOG")
        if keep:
            try:
                # Unbuffered, so transcript lines written by us and the engine's
                # own stderr share one append position and stay in order.
                self._stderr_file = open(keep, "wb", buffering=0)
            except OSError as error:
                raise MakeMKVError("cannot write %s: %s" % (keep, error))
            self.stderr_path = keep
            self._keep_stderr = True
        else:
            fd, self.stderr_path = tempfile.mkstemp(prefix="makemkvcon-", suffix=".stderr.log")
            self._stderr_file = os.fdopen(fd, "wb")
            self._keep_stderr = False
        self.log("makemkvcon-guiserver %s: %s guiserver %s+%s"
                 % (__version__, executable, ABI, self.suffix))
        try:
            self.process = subprocess.Popen(
                [executable, "guiserver", "%s+%s" % (ABI, self.suffix)], bufsize=0,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr_file,
                **_console_options())
        except OSError as error:
            self._drop_stderr()
            raise MakeMKVError("could not start %s: %s" % (executable, error))
        self._incoming = queue.Queue()
        self._buffer = bytearray()
        threading.Thread(target=self._pump, daemon=True).start()
        try:
            self._connect(self._banner())
        except BaseException:
            self.close()
            raise

    def _drop_stderr(self):
        try:
            self._stderr_file.close()
        except OSError:
            pass
        if self._keep_stderr:
            return
        try:
            os.unlink(self.stderr_path)
        except OSError:
            pass

    def stderr_tail(self, limit=1500):
        """The last lines the engine wrote to stderr, flattened onto one line."""
        try:
            self._stderr_file.flush()
            with open(self.stderr_path, "rb") as handle:
                data = handle.read()[-limit:]
        except (OSError, ValueError):
            return ""
        lines = [" ".join(line.split()) for line in data.decode("utf-8", "replace").splitlines()]
        return " | ".join(line for line in lines if line)

    def exit_detail(self):
        """Why the engine is no longer answering: exit code plus anything it said."""
        detail = describe_exit(self.process.poll())
        tail = self.stderr_tail()
        if tail:
            detail += "; engine stderr: %s" % tail
        return detail

    def retain_log(self):
        """Keep the transcript instead of deleting it, and say where it is.

        Only when MAKEMKVCON_LOG was not set, so the failure can be read after
        the fact without having remembered to ask for a log first.
        """
        if self._keep_stderr:
            return self.stderr_path
        self._keep_stderr = True
        return self.stderr_path

    def log(self, line):
        """Append a transcript line when MAKEMKVCON_LOG is set. Cheap no-op
        otherwise: this is what shows the exact string the engine was given."""
        if not self._keep_stderr:
            return
        try:
            self._stderr_file.write(("%s\n" % line).encode("utf-8", "replace"))
        except OSError:
            pass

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
                raise MakeMKVError("timed out waiting for the engine%s" % self.exit_detail())
            if not chunk:
                raise MakeMKVError("the engine closed the connection%s" % self.exit_detail())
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
        self._drop_stderr()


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
                raise MakeMKVError("the engine exited%s" % self.exit_detail())
            if time.monotonic() > deadline:
                raise MakeMKVError("timed out waiting for the engine%s" % self.exit_detail())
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


def _posix_api():
    """librt semaphores and libc mmap, for mapping semaphores by file."""
    import ctypes.util
    lib = ctypes.CDLL("librt.so.1" if os.path.exists("/lib/x86_64-linux-gnu/librt.so.1")
                      else (ctypes.util.find_library("rt") or "librt.so.1"))
    lib.sem_post.argtypes = [ctypes.c_void_p]
    lib.sem_timedwait.restype = ctypes.c_int
    lib.sem_timedwait.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    libc = ctypes.CDLL("libc.so.6")
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, ctypes.c_long]
    libc.close.argtypes = [ctypes.c_int]
    return lib, libc


def _sem_file(directory, name):
    """The /dev/shm file backing a named semaphore the engine created."""
    return os.path.join(directory, "sem." + name.lstrip("/"))


def _open_semaphore(libc, path):
    """Map a semaphore file and return its address; the file stays open."""
    handle = os.open(path, os.O_RDWR)
    # PROT_READ|PROT_WRITE, MAP_SHARED
    address = libc.mmap(None, 32, 3, 1, handle, 0)
    if address in (None, ctypes.c_void_p(-1).value):
        os.close(handle)
        return None
    return address, handle


class PosixSharedMemoryTransport(_Transport):
    """Same AP_SHMEM layout as the Windows transport, over POSIX primitives.

    The engine creates a shared memory object and two named semaphores, and
    answers the banner with the object's name. The semaphore names are stored
    as offsets into the args area, as strings. The snap's private /dev/shm
    shows up under /dev/shm/snap.makemkv, where the semaphore files are
    sem.<name>; they are mapped directly instead of via sem_open, which would
    look in the host's own namespace and find nothing.
    """
    suffix = "shm"
    FLAGS, ARGS, TEXT = 4, 16, 144
    START, EXIT, NOMEM = 0x01000000, 0x02000000, 0x04000000
    SIZE = 65536

    def __init__(self, executable):
        self._lib = None
        self._libc = None
        self._mapping = None
        self._semaphores = []
        super().__init__(executable)

    def _connect(self, answer):
        name = answer.strip("/")
        if not name or "/" in name:
            raise MakeMKVError("unexpected engine reply %r" % answer)
        directory = None
        for candidate in ("/dev/shm", "/dev/shm/snap.makemkv"):
            if os.path.exists(os.path.join(candidate, name)):
                directory = candidate
                break
        if directory is None:
            raise MakeMKVError("cannot find shared memory %r in /dev/shm" % name)
        path = os.path.join(directory, name)
        handle = os.open(path, os.O_RDWR)
        try:
            size = os.fstat(handle).st_size
            self._mapping = mmap.mmap(handle, size)
        finally:
            os.close(handle)
        try:
            os.unlink(path)
        except OSError:
            pass
        self._lib, self._libc = _posix_api()
        offsets = struct.unpack("<2Q", self._peek(self.ARGS, 16))
        blob = self._peek(self.ARGS, 256)
        self._semaphores = []
        for offset in offsets:
            end = blob.index(b"\x00", offset)
            sem_name = blob[offset:end].decode("ascii", "replace")
            sem_path = _sem_file(directory, sem_name)
            mapped = _open_semaphore(self._libc, sem_path)
            if mapped is None:
                raise MakeMKVError("cannot open semaphore %r" % sem_name)
            address, fd = mapped
            self._semaphores.append((address, fd))
            try:
                os.unlink(sem_path)
            except OSError:
                pass
        self._to_engine, self._from_engine = (entry[0] for entry in self._semaphores)
        self._set_flags(self.START)

    def _peek(self, offset, size):
        self._mapping.seek(offset)
        return self._mapping.read(size)

    def _poke(self, offset, data):
        self._mapping.seek(offset)
        self._mapping.write(data)

    def _set_flags(self, bits):
        flags = struct.unpack("<I", self._peek(self.FLAGS, 4))[0]
        self._poke(self.FLAGS, struct.pack("<I", flags | bits))

    def _wait(self, sem):
        """Block on a semaphore with a deadline; True if signalled."""
        deadline = time.monotonic() + READ_TIMEOUT
        while True:
            now = time.time()
            expiry = ctypes.create_string_buffer(struct.pack(
                "=ll", int(now + 0.1) if now + 0.1 > deadline else deadline, 0))
            result = self._lib.sem_timedwait(sem, expiry)
            if result == 0:
                return True
            if time.monotonic() > deadline:
                return False
            if self.process.poll() is not None:
                raise MakeMKVError("the engine exited%s" % self.exit_detail())

    def send(self, cmd, args=(), data=b""):
        if args:
            self._poke(self.ARGS, struct.pack("<%dI" % len(args), *args))
        if data:
            self._poke(self.TEXT, data)
        self._poke(0, struct.pack("<I", _header(cmd, args, data)))
        if self._lib.sem_post(self._to_engine) != 0:
            raise MakeMKVError("cannot signal the engine")

    def receive(self):
        if not self._wait(self._from_engine):
            raise MakeMKVError("timed out waiting for the engine%s" % self.exit_detail())
        header, flags = struct.unpack("<2I", self._peek(0, 8))
        if flags & self.NOMEM:
            raise MakeMKVError("the engine is out of memory")
        count, size = (header >> 16) & 0xFF, header & 0xFFFF
        args = list(struct.unpack("<%dI" % count, self._peek(self.ARGS, 4 * count)))
        return header >> 24, args, self._peek(self.TEXT, size)

    def close(self):
        if self._mapping:
            self._set_flags(self.EXIT | 1)
        super().close()
        if self._mapping:
            self._mapping.close()
            self._mapping = None
            for address, handle in self._semaphores:
                try:
                    self._libc.close(handle)
                except OSError:
                    pass
            self._semaphores = []


def connect(executable):
    """Pick the transport the engine can speak.

    Windows and Linux use shared memory; macOS only offers stdin/stdout.
    MAKEMKVCON_TRANSPORT overrides the choice (used by the stand-in engine).
    """
    forced = os.environ.get("MAKEMKVCON_TRANSPORT", "")
    if forced in ("std", "shm"):
        return {"std": PipeTransport, "shm": (SharedMemoryTransport if os.name == "nt"
                                              else PosixSharedMemoryTransport)}[forced](executable)
    if os.name == "nt":
        return SharedMemoryTransport(executable)
    if sys.platform == "darwin":
        return PipeTransport(executable)
    return PosixSharedMemoryTransport(executable)
