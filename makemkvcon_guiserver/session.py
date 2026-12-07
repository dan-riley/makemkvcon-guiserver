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
Progress = namedtuple("Progress", "current total maximum current_code current_name total_code total_name")

CLIENT_DONE, SIGNAL_EXIT, ON_IDLE, CANCEL = 2, 3, 4, 5
SET_OUTPUT_FOLDER, UPDATE_DRIVES, OPEN_FILE, OPEN_CD_DISK, OPEN_COLLECTION = 16, 17, 18, 19, 20
SAVE_SELECTED, GET_STATE, SET_STATE, GET_INFO = 23, 24, 25, 26
SET_SETTING_INT, APP_GET_STRING, SET_INFO = 29, 32, 35
RETURN = 1
ENTER_JOB, LEAVE_JOB, DRIVE, CURRENT_BAR, TOTAL_BAR, LAYOUT, TOTAL_NAME = 192, 193, 194, 195, 196, 197, 198
MESSAGE, EXIT, COLLECTION_INFO, TITLE_INFO, TRACK_INFO, DIALOG = 200, 201, 202, 203, 204, 206
FATAL = (EXIT, 224, 225)

ATTR_TYPE, ATTR_NAME, ATTR_CHAPTERS, ATTR_DURATION, ATTR_SIZE, ATTR_SOURCE, ATTR_OUTPUT = 1, 2, 8, 9, 10, 16, 27
ATTACHMENT_TYPE_CODE = 6214
SETTING_MIN_LENGTH = 1
DRIVE_INSERTED = 2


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
        self._cancel = False
        self._events = []
        self._progress_changed = False
        self._bars = [0, 0]
        self._codes = [0, 0]
        self._names = {0: ""}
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
        if min_length is not None:
            self._call(SET_SETTING_INT, [SETTING_MIN_LENGTH, min_length])
        self._cancel = False
        self.titles = {}
        if kind == "disc":
            self._wait_for_drive(int(rest))
            result = self._job(OPEN_CD_DISK, [int(rest), 0])
        elif kind == "dev":
            result = self._job(OPEN_COLLECTION, [0], source)
        else:
            result = self._job(OPEN_FILE, [0], os.path.abspath(rest))
        if self._cancel:
            raise MakeMKVError("cancelled")
        if not result or not result[0] or not self.titles:
            raise MakeMKVError("could not open %s" % source)
        # The command line tool never saves cover art as a track, so neither do we.
        for title in self.titles.values():
            for number, track in list(title.tracks.items()):
                if track._code(ATTR_TYPE) == ATTACHMENT_TYPE_CODE:
                    track.selected = False
                    del title.tracks[number]
        return self.titles

    def rip(self, numbers, folder, names=None, titles=None, track_selections=None,
            track_names=None):
        """Save the given titles in one job. Returns the paths of the files written.

        titles optionally maps title numbers to Name fields, from which MakeMKV
        also derives the filename. names maps title numbers to filenames and
        takes priority, e.g. titles={2: "Alien: Origins"}. track_selections and
        track_names map (title number, track number) pairs to their reviewed
        values; tracks not specified retain the engine's current state.
        """
        numbers = sorted(set(numbers))
        missing = [n for n in numbers if n not in self.titles]
        if missing or not numbers:
            raise MakeMKVError("no such title(s): %s (disc has %s)" % (missing, sorted(self.titles)))
        names, titles = names or {}, titles or {}
        track_selections, track_names = track_selections or {}, track_names or {}
        unused = sorted((set(names) | set(titles)) - set(numbers))
        if unused:
            raise MakeMKVError("names given for titles that are not being saved: %s" % unused)
        for title_number, track_number in set(track_selections) | set(track_names):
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
        data = b"" if text is None else text.encode("utf-8") + b"\0"
        self._link.send(cmd, args, data)
        while True:
            reply, rargs, rdata = self._link.receive()
            if reply == RETURN:
                return rargs, rdata
            if reply in FATAL:
                raise MakeMKVError("the engine exited or reported a fatal error")
            self._callback(reply, rargs, rdata)

    def _callback(self, cmd, args, data):
        # No calls to the engine from here: events are delivered later by _flush.
        answer, extra = [], b""
        if cmd == ENTER_JOB:
            self._in_job = True
        elif cmd == LEAVE_JOB:
            self._in_job = False
            self._jobs_done += 1
        elif cmd == DRIVE:
            self.drives[args[0]] = args[2]
        elif cmd in (CURRENT_BAR, TOTAL_BAR):
            self._bars[cmd - CURRENT_BAR] = args[0]
            self._progress_changed = True
        elif cmd in (LAYOUT, TOTAL_NAME):
            self._codes[cmd - LAYOUT] = args[0]
        elif cmd == MESSAGE:
            self._events.append(Message(args[0], args[1], _text(data)))
            answer = [0]
        elif cmd == DIALOG:
            self._events.append(Message(args[0], args[1],
                                        data.replace(b"\0", b" ").decode("utf-8", "replace")))
            answer, extra = [0xFFFFFFFF], b"\0"  # no answer: engine takes its default
        elif cmd == COLLECTION_INFO:
            self.titles = {}
        elif cmd == TITLE_INFO:
            self.titles[args[0]] = Title(self, args[0], args[1] | (args[2] << 32))
        elif cmd == TRACK_INFO:
            self.titles[args[0]].tracks[args[1]] = Track(self, args[2] | (args[3] << 32))
        elif cmd not in (0, 199, 205):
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
            self.on_progress(Progress(self._bars[0], self._bars[1], 65536,
                                      current, self._name(current), total, self._name(total)))

    def _name(self, code):
        if code not in self._names:
            self._names[code] = self._app_string(0x10000 + code)
        return self._names[code]

    def _idle(self):
        self._call(ON_IDLE)
        self._flush()

    def _job(self, cmd, args=(), text=None):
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
