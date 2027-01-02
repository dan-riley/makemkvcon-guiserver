"""One engine process holding one open disc.

Command numbers follow MakeMKVKit (github.com/project-smd/MakeMKVKit, Apache-2.0)
and aproxy.h from makemkv-oss.
"""
import os
import time
from collections import namedtuple

from . import transport
from .errors import MakeMKVError

Message = namedtuple("Message", "code flags text")
# info: the layout's rows as (name code, label, value) triples; no_time: the layout's NoTime flag.
Progress = namedtuple("Progress", "current total maximum current_code current_name total_code total_name info no_time")
DriveInfo = namedtuple("DriveInfo", "number description state has_disc disk_type label")

CLIENT_DONE, SIGNAL_EXIT, ON_IDLE, CANCEL = 2, 3, 4, 5
SET_OUTPUT_FOLDER, UPDATE_DRIVES, OPEN_FILE, OPEN_CD_DISK, OPEN_COLLECTION = 16, 17, 18, 19, 20
SAVE_SELECTED, GET_STATE, SET_STATE, GET_INFO = 23, 24, 25, 26
SET_SETTING_INT, APP_GET_STRING, SET_INFO = 29, 32, 35
# apdefs.h: a full drive scan, what the stock GUI runs at startup before it will open anything.
UPDATE_DRIVES_SCAN = 0
DRIVE_SCAN_TIMEOUT = 30
# OpenFile flags follow the GUI's two Open File filters (mainwnd.cpp SlotOpenFiles): 0 for plain media files, 1 for DVD/ISO images.
OPEN_FILE_MEDIA, OPEN_FILE_IMAGE = 0, 1
RETURN = 1
ENTER_JOB, LEAVE_JOB, DRIVE, CURRENT_BAR, TOTAL_BAR, LAYOUT, TOTAL_NAME = 192, 193, 194, 195, 196, 197, 198
CURRENT_INFO = 199
MESSAGE, EXIT, COLLECTION_INFO, TITLE_INFO, TRACK_INFO, DIALOG = 200, 201, 202, 203, 204, 206
FATAL = (EXIT, 224, 225)
# apdefs.h: the layout's row count cap and its flag that tells the GUI time is meaningless here.
MAX_LAYOUT_ITEMS, LAYOUT_NO_TIME = 10, 1

CALL_NAMES = {
    SIGNAL_EXIT: "SignalExit", ON_IDLE: "OnIdle", CANCEL: "CancelAllJobs",
    SET_OUTPUT_FOLDER: "SetOutputFolder", UPDATE_DRIVES: "UpdateAvailableDrives",
    OPEN_FILE: "OpenFile", OPEN_CD_DISK: "OpenCdDisk", OPEN_COLLECTION: "OpenTitleCollection",
    SAVE_SELECTED: "SaveAllSelectedTitlesToMkv", GET_STATE: "GetUiItemState",
    SET_STATE: "SetUiItemState", GET_INFO: "GetUiItemInfo",
    SET_SETTING_INT: "SetSettingInt", APP_GET_STRING: "AppGetString", SET_INFO: "SetUiItemInfo",
}

ATTR_TYPE, ATTR_NAME, ATTR_CHAPTERS, ATTR_DURATION, ATTR_SIZE, ATTR_SOURCE, ATTR_OUTPUT = 1, 2, 8, 9, 10, 16, 27
# apdefs.h ap_iaMkvFlags: a writable field of flag letters; the engine's parser silently
# drops letters it does not know, so only these two are usable.
ATTR_MKV_FLAGS = 38
MKV_FLAG_LETTERS = {"default": "d", "forced": "f"}
ATTACHMENT_TYPE_CODE = 6214
SETTING_MIN_LENGTH = 1
# apdefs.h drive states: EmptyClosed=0, EmptyOpen=1, Inserted=2, Loading=3, Unmounting=257, NoDrive=256
DRIVE_INSERTED = 2
DRIVE_HAS_DISC_STATES = (2, 3)
DRIVE_NO_DRIVE = 256
DISK_TYPE_NAMES = {1: "Blu-ray", 2: "HD-DVD", 3: "DVD"}


def _text(data):
    return data.split(b"\0")[0].decode("utf-8", "replace")


def clean_name(name):
    """Check a requested filename and add .mkv if it is missing."""
    name = name.strip()
    if name.lower().endswith(".mkv"):
        name = name[:-4]
    if not name.strip(" .") or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name):
        raise MakeMKVError('bad filename %r: it cannot be empty or contain < > : " / \\ | ? *' % name)
    return name + ".mkv"


def _words(handle):
    return [handle & 0xFFFFFFFF, handle >> 32]


class _Item:
    def __init__(self, session, handle):
        self._session, self._handle, self._cache = session, handle, {}

    def info(self, attribute):
        """An attribute by its AP_ItemAttributeId number (see apdefs.h), as text."""
        if attribute not in self._cache:
            self._cache[attribute] = self._session._info(self._handle, attribute)
        return self._cache[attribute][1]

    def _code(self, attribute):
        self.info(attribute)
        return self._cache[attribute][0]

    @property
    def selected(self):
        return bool(self._session._state(self._handle) & 1)

    @selected.setter
    def selected(self, value):
        self._session._set_selected(self._handle, value)


class Track(_Item):
    @property
    def name(self):
        return self.info(ATTR_NAME)

    @name.setter
    def name(self, value):
        if not value.strip() or any(ord(c) < 32 for c in value):
            raise MakeMKVError("bad track name %r" % value)
        self._session._set_info(self._handle, ATTR_NAME, value)
        self._cache.pop(ATTR_NAME, None)
        if self.name != value:
            raise MakeMKVError("the engine did not accept track name %r (it reports %r)"
                               % (value, self.name))

    @property
    def mkv_flags(self):
        """The MKV flags written into the file, as names: "default", "forced".

        Assigning replaces the whole set; the empty set clears the flags.
        """
        text = self.info(ATTR_MKV_FLAGS)
        return {name for name, letter in MKV_FLAG_LETTERS.items() if letter in text}

    @mkv_flags.setter
    def mkv_flags(self, value):
        names = set(value)
        unknown = names - set(MKV_FLAG_LETTERS)
        if unknown:
            raise MakeMKVError("unknown MKV flags %s (the engine knows %s)"
                               % (sorted(unknown), ", ".join(sorted(MKV_FLAG_LETTERS))))
        letters = "".join(MKV_FLAG_LETTERS[name] for name in sorted(names))
        self._session._set_info(self._handle, ATTR_MKV_FLAGS, letters)
        self._cache.pop(ATTR_MKV_FLAGS, None)
        if self.mkv_flags != names:
            raise MakeMKVError("the engine did not accept the MKV flags %s (it reports %s)"
                               % (sorted(names), sorted(self.mkv_flags)))


class Title(_Item):
    def __init__(self, session, number, handle):
        super().__init__(session, handle)
        self.number = number
        self.tracks = {}

    chapters = property(lambda self: self.info(ATTR_CHAPTERS))
    duration = property(lambda self: self.info(ATTR_DURATION))
    size = property(lambda self: self.info(ATTR_SIZE))
    source_file = property(lambda self: self.info(ATTR_SOURCE))

    @property
    def name(self):
        """The title's Name field, written into the MKV. Any characters are allowed.

        Assigning it also makes MakeMKV rebuild output_name from it, so set
        output_name afterwards if you want a different filename.
        """
        return self.info(ATTR_NAME)

    @name.setter
    def name(self, value):
        if not value.strip() or any(ord(c) < 32 for c in value):
            raise MakeMKVError("bad title name %r" % value)
        self._session._set_info(self._handle, ATTR_NAME, value)
        self._cache.pop(ATTR_NAME, None)
        self._cache.pop(ATTR_OUTPUT, None)
        if self.name != value:
            raise MakeMKVError("the engine did not accept the name %r for title %d (it reports %r)"
                               % (value, self.number, self.name))

    @property
    def output_name(self):
        """The file this title will be saved as. Assign to change it."""
        return self.info(ATTR_OUTPUT)

    @output_name.setter
    def output_name(self, value):
        value = clean_name(value)
        self._session._set_info(self._handle, ATTR_OUTPUT, value)
        self._cache.pop(ATTR_OUTPUT, None)
        if self.output_name != value:
            raise MakeMKVError("the engine did not accept the name %r for title %d (it reports %r)"
                               % (value, self.number, self.output_name))


class Session:
    """Settings changed here last only for this session and are never saved."""

    def __init__(self, executable=None, on_message=None, on_progress=None):
        self.on_message, self.on_progress = on_message, on_progress
        self.titles = {}
        self.drives = {}
        self.drive_info = {}
        self._cancel = False
        self._events = []
        self._diag = []
        self._message_log = []
        self._last_call = None
        self._job_call = None
        self._progress_changed = False
        self._bars = [0, 0]
        self._codes = [0, 0]
        self._names = {0: ""}
        # The latest LAYOUT callback: row name codes, the current name's subindex, the flags,
        # and the row values the engine sent through CURRENT_INFO by row index.
        self._layout = ()
        self._layout_subindex = 0
        self._layout_flags = 0
        self._info_values = {}
        self._jobs_done = 0
        self._in_job = False
        self._link = transport.connect(executable or transport.find_makemkvcon())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._link:
            try:
                self._call(SIGNAL_EXIT)
            except MakeMKVError:
                pass
            self._link.close()
            self._link = None

    def cancel(self):
        """Stop the running job. Safe to call from a signal handler or another thread."""
        self._cancel = True

    @property
    def version(self):
        return self._app_string(1)

    def open(self, source, min_length=None):
        """Open disc:N, iso:PATH, file:PATH or dev:DEVICE. Returns {number: Title}."""
        kind, _, rest = source.partition(":")
        if kind not in ("disc", "iso", "file", "dev") or not rest or (kind == "disc" and not rest.isdigit()):
            raise MakeMKVError("unsupported source %r" % source)
        if kind == "iso" and not os.path.isfile(rest):
            raise MakeMKVError("no such file: %s" % os.path.abspath(rest))
        if kind == "file" and not os.path.exists(rest):
            # file: means a folder of disc files on a hard drive, not one file,
            # so a directory here is normal and must not be rejected.
            raise MakeMKVError("no such file or folder: %s" % os.path.abspath(rest))
        if min_length is not None:
            self._call(SET_SETTING_INT, [SETTING_MIN_LENGTH, min_length])
        self._cancel = False
        self.titles = {}
        self._events = []
        self._diag = []
        self._message_log = []
        if kind == "disc":
            self._wait_for_drive(int(rest))
            result = self._job(OPEN_CD_DISK, [int(rest), 0])
        elif kind == "dev":
            result = self._job(OPEN_COLLECTION, [0], source)
        else:
            flags = OPEN_FILE_MEDIA if kind == "file" else OPEN_FILE_IMAGE
            result = self._open_file(flags, os.path.abspath(rest))
        if self._cancel:
            raise MakeMKVError("cancelled")
        if not result or not result[0] or not self.titles:
            self._diag.append("%s answered %r and the engine reported %d title(s); drives seen: %s"
                              % (self._job_call, result[0] if result else None,
                                 len(self.titles), self.drives))
            raise MakeMKVError("could not open %s%s" % (source, self._why()))
        # For some source kinds (e.g. a plain media file) the engine stops reporting at 99% and
        # never sends the final "done" update. The engine's own bar events are unreliable at the
        # end of an open, so the completion event is based on the fixed scale: always report 65536/65536.
        self._bars = [65536, 65536]
        self._codes = [0, 0]
        self._layout = ()
        self._layout_subindex = 0
        self._layout_flags = 0
        self._info_values = {}
        self._progress_changed = True
        self._flush()
        # The command line tool never saves cover art as a track, so neither do we.
        for title in self.titles.values():
            for number, track in list(title.tracks.items()):
                if track._code(ATTR_TYPE) == ATTACHMENT_TYPE_CODE:
                    track.selected = False
                    del title.tracks[number]
        return self.titles

    def _open_file(self, flags, path):
        """Open a file source: an ISO image (flag 1) or a folder of disc files /
        media file on a hard drive (flag 0), matching the stock GUI's two Open
        File filters.
        """
        self._open_drives()
        return self._job(OPEN_FILE, [flags], path)

    def _open_drives(self, flags=UPDATE_DRIVES_SCAN):
        """Refresh the drive list, waiting for the scan to finish."""
        self._call(UPDATE_DRIVES, [flags])
        deadline = time.monotonic() + DRIVE_SCAN_TIMEOUT
        while self._in_job and time.monotonic() < deadline:
            self._idle()
            time.sleep(0.025)
        if self._in_job:
            self._diag.append("drive scan still running after %ds" % DRIVE_SCAN_TIMEOUT)

    def list_drives(self):
        """Return the detected drives sorted by number, as DriveInfo records.

        description combines the drive name with the disc it holds (e.g. "Pioneer BD-R — Blu-ray (MOVIE)");
        has_disc is True for drives in the Inserted or Loading state,
        so callers can offer disc sources only where media is actually present.
        label is the volume label the engine reported for the disc, or "" when it reported none
        (an empty drive, or a disc without one).
        """
        self._open_drives()
        drives = []
        for number in sorted(self.drives):
            state = self.drives[number]
            if state == DRIVE_NO_DRIVE:
                continue
            info = self.drive_info.get(number) or {}
            drives.append(
                DriveInfo(
                    number=number,
                    description=self._drive_description(number, state, info),
                    state=state,
                    has_disc=state in DRIVE_HAS_DISC_STATES,
                    disk_type=info.get("disk_type"),
                    label=info.get("label") or "",
                )
            )
        return drives

    def _drive_description(self, number, state, info):
        name = info.get("name") or "Drive %d" % number
        if state in DRIVE_HAS_DISC_STATES:
            disk = DISK_TYPE_NAMES.get(info.get("disk_type"))
            label = info.get("label")
            if disk and label:
                return "%s — %s (%s)" % (name, disk, label)
            if disk:
                return "%s — %s" % (name, disk)
        return name

    def rip(self, numbers, folder, names=None, titles=None, track_selections=None,
            track_names=None, track_flags=None):
        """Save the given titles in one job. Returns the paths of the files written.

        titles optionally maps title numbers to Name fields, from which MakeMKV
        also derives the filename. names maps title numbers to filenames and
        takes priority, e.g. titles={2: "Alien: Origins"}. track_selections,
        track_names and track_flags map (title number, track number) pairs to
        their reviewed values — track_flags to the MKV flag names to write, e.g.
        {(0, 2): {"forced"}}; tracks not specified retain the engine's current state.
        """
        numbers = sorted(set(numbers))
        missing = [n for n in numbers if n not in self.titles]
        if missing or not numbers:
            raise MakeMKVError("no such title(s): %s (disc has %s)" % (missing, sorted(self.titles)))
        names, titles = names or {}, titles or {}
        track_selections, track_names = track_selections or {}, track_names or {}
        track_flags = track_flags or {}
        unused = sorted((set(names) | set(titles)) - set(numbers))
        if unused:
            raise MakeMKVError("names given for titles that are not being saved: %s" % unused)
        for title_number, track_number in set(track_selections) | set(track_names) | set(track_flags):
            if title_number not in numbers or track_number not in self.titles[title_number].tracks:
                raise MakeMKVError("no such selected track: %s:%s" % (title_number, track_number))
        for number, title in self.titles.items():
            title.selected = number in numbers
        for number, name in titles.items():
            self.titles[number].name = name
        for number, name in names.items():
            self.titles[number].output_name = name
        for (title_number, track_number), name in track_names.items():
            self.titles[title_number].tracks[track_number].name = name
        for (title_number, track_number), flags in track_flags.items():
            self.titles[title_number].tracks[track_number].mkv_flags = flags
        for (title_number, track_number), selected in track_selections.items():
            self.titles[title_number].tracks[track_number].selected = selected
        lowered = [self.titles[n].output_name.lower() for n in numbers]
        if len(set(lowered)) != len(lowered):
            raise MakeMKVError("two titles would be saved with the same filename")
        folder = os.path.abspath(folder)
        paths = [os.path.join(folder, self.titles[n].output_name) for n in numbers]
        existing = [p for p in paths if os.path.exists(p)]
        if existing:
            raise MakeMKVError("output already exists: %s" % ", ".join(existing))
        os.makedirs(folder, exist_ok=True)
        self._call(SET_OUTPUT_FOLDER, text=folder)
        self._cancel = False
        result = self._job(SAVE_SELECTED)
        if self._cancel:
            raise MakeMKVError("cancelled; files in the output folder may be incomplete")
        failed = [p for p in paths if not os.path.isfile(p) or not os.path.getsize(p)]
        if not result or not result[0] or failed:
            raise MakeMKVError("save failed" + (": missing %s" % ", ".join(failed) if failed else ""))
        return paths

    # -- protocol -----------------------------------------------------------

    def _call(self, cmd, args=(), text=None):
        self._last_call = (CALL_NAMES.get(cmd, cmd), list(args), text)
        data = b"" if text is None else text.encode("utf-8") + b"\0"
        # MAKEMKVCON_LOG records every call, which is how a source string that
        # survives the GUI but not the library gets caught.
        self._link.log("call %s args=%s text=%r" % (CALL_NAMES.get(cmd, cmd), list(args), text))
        self._link.send(cmd, args, data)
        while True:
            try:
                reply, rargs, rdata = self._link.receive()
            except MakeMKVError as error:
                raise MakeMKVError("%s: %s%s" % (self._last_call[0], error, self._why()))
            if reply == RETURN:
                self._link.log("return %s args=%s" % (CALL_NAMES.get(cmd, cmd), rargs))
                return rargs, rdata
            if reply in FATAL:
                raise MakeMKVError("the engine exited or reported a fatal error during "
                                   "%s%s" % (self._last_call[0], self._why()))
            self._callback(reply, rargs, rdata)

    def _why(self):
        """Everything the engine volunteered about the command that just failed."""
        details = []
        if self._job_call:
            details.append("failed command %s" % self._job_call)
        elif self._last_call:
            details.append("last command %s" % self._last_call[0])
        details.extend("engine said: %s" % text for text in self._message_log)
        details.extend(self._diag)
        if self._link is not None:
            tail = getattr(self._link, "stderr_tail", lambda: "")()
            if tail:
                details.append("engine stderr: %s" % tail)
            # Point at the transcript instead of deleting it, so a failure is
            # explainable without having remembered to set MAKEMKVCON_LOG first.
            kept = getattr(self._link, "retain_log", lambda: None)()
            if kept:
                details.append("full transcript: %s" % kept)
        return " (" + "; ".join(details) + ")" if details else ""

    def _callback(self, cmd, args, data):
        # No calls to the engine from here: events are delivered later by _flush.
        answer, extra = [], b""
        if cmd == ENTER_JOB:
            self._in_job = True
        elif cmd == LEAVE_JOB:
            self._in_job = False
            self._jobs_done += 1
        elif cmd == DRIVE:
            index, flags, state, disk_flags = args[0], args[1], args[2], args[3]
            self.drives[index] = state
            # apBackUpdateDrive packs NUL-terminated drive/disk/device names into
            # the data block, each present only when its flag bit is set
            names = data.split(b"\0") if isinstance(data, bytes) else (data.split("\0") if data else [])
            position = 0

            def take():
                nonlocal position
                value = "" if position >= len(names) else names[position]
                position += 1
                if isinstance(value, bytes):
                    value = value.decode("utf-8", "replace")
                return value

            self.drive_info[index] = {
                "name": take() if flags & 1 else "",
                "label": take() if flags & 2 else "",
                "device": take() if flags & 4 else "",
                "disk_type": (disk_flags & 0xFF) or None,
            }
        elif cmd in (CURRENT_BAR, TOTAL_BAR):
            self._bars[cmd - CURRENT_BAR] = args[0]
            self._progress_changed = True
        elif cmd == LAYOUT:
            # args: current-name code, name subindex, flags, row count, then the row name codes.
            self._codes[0] = args[0]
            self._layout_subindex = args[1]
            self._layout_flags = args[2]
            names = tuple(args[4:4 + min(args[3], MAX_LAYOUT_ITEMS)])
            # A row's value drops when its name code changes or the layout shrinks, the way
            # the stock GUI rewrites only the rows whose names moved.
            self._info_values = {
                i: value for i, value in self._info_values.items()
                if i < len(names) and (i >= len(self._layout) or self._layout[i] == names[i])
            }
            self._layout = names
            self._progress_changed = True
        elif cmd == TOTAL_NAME:
            self._codes[1] = args[0]
            self._progress_changed = True
        elif cmd == CURRENT_INFO:
            # args: the row index, data: the row's utf8 value. Indexes past the row count
            # carry other meanings (65280 is the OS-notification name) and are not rows.
            if args[0] < MAX_LAYOUT_ITEMS:
                self._info_values[args[0]] = _text(data)
                self._progress_changed = True
        elif cmd == MESSAGE:
            self._events.append(Message(args[0], args[1], _text(data)))
            if _text(data).strip():
                # Keep a short history: _flush hands events to the callbacks and
                # drops them, but they are the engine's explanation of a failure.
                self._message_log.append(_text(data))
                del self._message_log[:-8]
            answer = [0]
        elif cmd == DIALOG:
            question = data.replace(b"\0", b" ").decode("utf-8", "replace").strip()
            # The engine is asking the user something; answering "no answer" makes
            # it take its own default, so record that it happened.
            self._diag.append("engine asked (code %d flags %d count %d): %s"
                              % (args[0], args[1], args[2] if len(args) > 2 else 0, question))
            self._events.append(Message(args[0], args[1], question))
            answer, extra = [0xFFFFFFFF], b"\0"  # no answer: engine takes its default
        elif cmd == COLLECTION_INFO:
            self.titles = {}
        elif cmd == TITLE_INFO:
            self.titles[args[0]] = Title(self, args[0], args[1] | (args[2] << 32))
        elif cmd == TRACK_INFO:
            self.titles[args[0]].tracks[args[1]] = Track(self, args[2] | (args[3] << 32))
        elif cmd not in (0, 205):
            answer = [0]
        self._link.send(CLIENT_DONE, answer, extra)

    def _flush(self):
        events, self._events = self._events, []
        for message in events:
            if self.on_message:
                self.on_message(message)
        if self._progress_changed and self.on_progress:
            self._progress_changed = False
            current, total = self._codes
            info = tuple((code, self._name(code), self._info_values.get(i, ""))
                         for i, code in enumerate(self._layout))
            self.on_progress(Progress(self._bars[0], self._bars[1], 65536,
                                      current, self._layout_name(current), total, self._name(total),
                                      info, bool(self._layout_flags & LAYOUT_NO_TIME)))

    def _name(self, code):
        if code not in self._names:
            self._names[code] = self._app_string(0x10000 + code)
        return self._names[code]

    def _layout_name(self, code):
        """The current name with its subindex filled in, the way the stock GUI formats it."""
        name = self._name(code)
        if "%" in name:
            name = name.replace("%1", str(self._layout_subindex), 1)
        return name

    def _idle(self):
        self._call(ON_IDLE)
        self._flush()

    def _job(self, cmd, args=(), text=None):
        # Polling calls OnIdle, which would otherwise replace the interesting
        # command at the front of every error message.
        self._job_call = CALL_NAMES.get(cmd, cmd)
        before = self._jobs_done
        result = self._call(cmd, args, text)[0]
        started, cancel_sent = time.monotonic(), False
        self._flush()
        while self._jobs_done == before:
            if self._cancel and not cancel_sent:
                self._call(CANCEL)
                cancel_sent = True
            self._idle()
            if not self._in_job and self._jobs_done == before and time.monotonic() - started > 30:
                break
            time.sleep(0.025)
        self._idle()
        return result

    def _wait_for_drive(self, number):
        self._call(UPDATE_DRIVES, [0])
        deadline = time.monotonic() + 30
        while self.drives.get(number) != DRIVE_INSERTED:
            if time.monotonic() > deadline or self._cancel:
                raise MakeMKVError("no disc ready in drive %d" % number)
            self._idle()
            time.sleep(0.1)

    def _app_string(self, code):
        args, data = self._call(APP_GET_STRING, [code, 0, 0])
        return _text(data) if args and args[0] else ""

    def _info(self, handle, attribute):
        args, data = self._call(GET_INFO, _words(handle) + [attribute])
        if args and args[0]:
            return args[0], self._app_string(0x10000 + args[0])
        return 0, _text(data) if len(args) > 1 and args[1] else ""

    def _set_info(self, handle, attribute, value):
        self._call(SET_INFO, _words(handle) + [attribute, 1], value)

    def _state(self, handle):
        return self._call(GET_STATE, _words(handle))[0][0]

    def _set_selected(self, handle, value):
        state = self._state(handle)
        wanted = state | 1 if value else state & ~1
        if wanted != state:
            self._call(SET_STATE, _words(handle) + [wanted])
