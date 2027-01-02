"""Run the tool against a stand-in engine (Linux/macOS), and the shared memory
transport against simulated Windows calls. Neither proves real MakeMKV behavior.

    python -m unittest discover tests
"""
import contextlib
import ctypes
from importlib import import_module
import io
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
transport = import_module("makemkvcon_guiserver.transport")
Session = import_module("makemkvcon_guiserver.session").Session


def fake_engine_env(extra=None, engine=None):
    engine = engine or os.path.join(HERE, "fake_engine.py")
    os.chmod(engine, 0o755)
    env = dict(os.environ, MAKEMKVCON=engine, PYTHONPATH=ROOT)
    # The stand-in engines only speak stdin/stdout; real makemkvcon on Linux
    # refuses that transport, so force the choice here.
    env.setdefault("MAKEMKVCON_TRANSPORT", "std")
    env.update(extra or {})
    return env


@unittest.skipIf(os.name == "nt", "the stand-in engine only speaks stdin/stdout")
class CommandLine(unittest.TestCase):
    def run_tool(self, titles, *options):
        folder = tempfile.mkdtemp()
        env = fake_engine_env()
        result = subprocess.run(
            [sys.executable, "-m", "makemkvcon_guiserver", "mkv", "disc:0", titles, folder] + list(options),
            env=env, capture_output=True, text=True, timeout=60)
        return result.returncode, sorted(os.listdir(folder))

    def test_title_list(self):
        self.assertEqual(self.run_tool("0,2"), (0, ["t10.mkv", "t12.mkv"]))

    def test_title_and_name(self):
        self.assertEqual(self.run_tool("0,2", "--title=0:A: B", "--name=2:C"), (0, ["A- B.mkv", "C.mkv"]))

    def test_rejected_input(self):
        for options in (["--name=0:A", "--name=2:a"], ["--name=0:What?"], ["--name=1:X"], ["--cache=1"]):
            self.assertEqual(self.run_tool("0,2", *options), (1, []), options)

    def test_title_and_track_edits_are_applied_before_saving(self):
        folder = tempfile.mkdtemp()
        env = fake_engine_env({"CHECK_TRACK_EDITS": "1"})
        with mock.patch.dict(os.environ, env):
            with Session() as session:
                session.open("disc:0")
                session.titles[0].tracks[0].mkv_flags = {"forced"}
                paths = session.rip(
                    [0],
                    folder,
                    titles={0: "Renamed title"},
                    names={0: "Renamed title.mkv"},
                    track_selections={(0, 2): False},
                    track_names={(0, 2): "Main audio"},
                )
                self.assertEqual(session.titles[0].name, "Renamed title")
                self.assertEqual(session.titles[0].output_name, "Renamed title.mkv")
                self.assertEqual(session.titles[0].tracks[2].name, "Main audio")
                self.assertFalse(session.titles[0].tracks[2].selected)
                self.assertTrue(session.titles[0].tracks[0].selected)
                self.assertEqual(session.titles[0].tracks[0].mkv_flags, {"forced"})
        self.assertEqual(paths, [os.path.join(folder, "Renamed title.mkv")])
        self.assertEqual(sorted(os.listdir(folder)), ["Renamed title.mkv"])


@unittest.skipIf(os.name == "nt", "the stand-in engine only speaks stdin/stdout")
class MkvFlags(unittest.TestCase):
    """Track.mkv_flags reads and writes ap_iaMkvFlags (38), the letters field
    behind the stock GUI's MKV Flags box. The fake disc flags title 0 track 0
    default, like a real disc flags its default audio."""

    @contextlib.contextmanager
    def fake_disc(self, extra=None):
        with mock.patch.dict(os.environ, fake_engine_env(extra)):
            with Session() as session:
                session.open("disc:0")
                yield session

    def test_reads_the_flags_the_disc_set(self):
        with self.fake_disc() as session:
            self.assertEqual(session.titles[0].tracks[0].mkv_flags, {"default"})
            self.assertEqual(session.titles[0].tracks[2].mkv_flags, set())

    def test_assigning_replaces_the_whole_set(self):
        with self.fake_disc() as session:
            track = session.titles[0].tracks[2]
            track.mkv_flags = {"forced"}
            self.assertEqual(track.mkv_flags, {"forced"})
            track.mkv_flags = {"default", "forced"}
            self.assertEqual(track.mkv_flags, {"default", "forced"})
            track.mkv_flags = set()
            self.assertEqual(track.mkv_flags, set())

    def test_unknown_flag_name_is_rejected_and_never_reaches_the_engine(self):
        sequence = tempfile.mktemp()
        with self.fake_disc({"SEQUENCE": sequence}) as session:
            track = session.titles[0].tracks[2]
            with self.assertRaisesRegex(Exception, "unknown MKV flags"):
                track.mkv_flags = {"laced"}
            self.assertEqual(track.mkv_flags, set())
        with open(sequence) as handle:
            sets = [line.split("\t") for line in handle if line.startswith("35\t")]
        self.assertEqual([parts for parts in sets if ", 38, 1]" in parts[1]], [])

    def test_sends_letters_not_names(self):
        sequence = tempfile.mktemp()
        with self.fake_disc({"SEQUENCE": sequence}) as session:
            session.titles[0].tracks[2].mkv_flags = {"default", "forced"}
        with open(sequence) as handle:
            sets = [line.rstrip("\n").split("\t") for line in handle if line.startswith("35\t")]
        self.assertEqual([parts[2] for parts in sets if ", 38, 1]" in parts[1]], ["df"])

    def test_rip_applies_track_flags_before_saving(self):
        """The rip's track_flags map writes the letters before SAVE_SELECTED, so the
        saved file carries them; handle 40 is title 0 track 2."""
        sequence = tempfile.mktemp()
        folder = tempfile.mkdtemp()
        with self.fake_disc({"SEQUENCE": sequence}) as session:
            session.rip([0], folder, track_flags={(0, 2): {"forced"}})
        with open(sequence) as handle:
            lines = [line.rstrip("\n").split("\t") for line in handle]
        flag_writes = [index for index, parts in enumerate(lines)
                       if parts[0] == "35" and "[40, 0, 38, 1]" in parts[1]]
        saves = [index for index, parts in enumerate(lines) if parts[0] == "23"]
        self.assertEqual(len(flag_writes), 1)
        self.assertEqual(lines[flag_writes[0]][2], "f")
        self.assertLess(flag_writes[0], saves[0])


@unittest.skipIf(os.name == "nt", "the stand-in engine only speaks stdin/stdout")
class ProgressEvents(unittest.TestCase):
    """The rip's progress stream: the layout's info rows and their values ride
    along with the bars — that is where the stock GUI's Read rate speed comes
    from — and the rows survive a re-sent layout whose name codes did not move."""

    def events_for_rip(self):
        folder = tempfile.mkdtemp()
        events = []
        with mock.patch.dict(os.environ, fake_engine_env()):
            with Session(on_progress=events.append) as session:
                session.open("disc:0")
                session.rip([0], folder)
        return events

    def test_open_ends_with_full_bars_and_no_layout(self):
        events = self.events_for_rip()
        opened = events[0]
        self.assertEqual((opened.current, opened.total), (65536, 65536))
        self.assertEqual(opened.current_name, "")
        self.assertEqual(opened.info, ())
        self.assertFalse(opened.no_time)

    def test_rip_progress_carries_the_layout_rows_and_values(self):
        rip = self.events_for_rip()[-1]
        self.assertEqual((rip.current, rip.total), (65536, 65536))
        self.assertEqual(rip.current_name, "fake")
        self.assertEqual(rip.total_name, "fake")
        self.assertEqual(rip.info, ((5026, "fake", "/fake/source"), (5029, "fake", "12.3 M/s [4.2X]")))
        self.assertFalse(rip.no_time)


@unittest.skipIf(os.name == "nt", "the stand-in engine only speaks stdin/stdout")
class SourceKinds(unittest.TestCase):
    """What each source kind actually sends to the engine, and what a failure says."""

    def open_flags(self, source):
        flags = tempfile.mktemp()
        with mock.patch.dict(os.environ, fake_engine_env({"OPEN_FLAGS": flags})):
            with Session() as session:
                self.assertEqual(len(session.open(source)), 3)
        with open(flags) as handle:
            # Split on the tab, not whitespace: a path with a space in it must
            # arrive intact, and splitting would hide that.
            return handle.read().rstrip("\n").split("\t")

    def open_calls(self, source, extra=None):
        """The source-related commands the engine was sent, in order. Polling,
        attribute reads and selection writes are left out: what matters is which
        open command was used, and what the engine was told first."""
        sequence = tempfile.mktemp()
        env = fake_engine_env(dict({"SEQUENCE": sequence}, **(extra or {})))
        with mock.patch.dict(os.environ, env):
            with Session() as session:
                session.open(source)
        with open(sequence) as handle:
            return [int(line.split("\t")[0]) for line in handle
                    if int(line.split("\t")[0]) in (17, 18, 19, 20, 37, 38)]

    def test_list_drives_reports_names_states_and_skips_empty_slots(self):
        """The fake engine announces drive 0 (inserted, Blu-ray, with disk and
        device names) and drive 1 as a NoDrive slot, which must be skipped.
        The label field carries the disc's volume name the engine reported."""
        with mock.patch.dict(os.environ, fake_engine_env()):
            with Session() as session:
                drives = session.list_drives()
        self.assertEqual(
            [(d.number, d.description, d.state, d.has_disc, d.disk_type, d.label) for d in drives],
            [(0, "FAKE DRIVE — Blu-ray (MOVIE)", 2, True, 1, "MOVIE")],
        )

    def test_iso_source_uses_the_dvd_image_open_flag(self):
        iso = tempfile.mktemp(suffix=".iso")
        open(iso, "wb").close()
        self.assertEqual(self.open_flags("iso:" + iso), ["1", iso])

    def test_file_sources_refresh_drives_before_opening(self):
        """The engine needs a completed drive scan before any file open, even one
        with nothing to do with a drive; without it the open races the scan."""
        iso = tempfile.mktemp(suffix=".iso")
        open(iso, "wb").close()
        self.assertEqual(self.open_calls("iso:" + iso), [17, 18])
        movie = tempfile.mktemp(suffix=".mkv")
        open(movie, "wb").close()
        self.assertEqual(self.open_calls("file:" + movie), [17, 18])

    def test_log_records_the_exact_path_the_engine_is_given(self):
        """MAKEMKVCON_LOG shows what the GUI actually handed the engine, so a
        path that survives the text box but not the library is visible."""
        iso = tempfile.mktemp(suffix=".iso")
        open(iso, "wb").close()
        log = tempfile.mktemp()
        env = fake_engine_env({"MAKEMKVCON_LOG": log})
        with mock.patch.dict(os.environ, env):
            with Session() as session:
                session.open("iso:" + iso)
        with open(log) as handle:
            written = handle.read()
        self.assertIn("call OpenFile args=[1] text=%r" % os.path.abspath(iso), written)

    def test_file_source_may_be_a_folder_of_disc_files(self):
        """file: means a folder on a hard drive, not a single file; a directory
        must not be turned away by the existence check."""
        folder = os.path.join(tempfile.mkdtemp(), "EX MACHINA")
        os.mkdir(folder)
        self.assertEqual(self.open_flags("file:" + folder), ["0", folder])

    def test_missing_file_source_is_reported_as_file_or_folder(self):
        with mock.patch.dict(os.environ, fake_engine_env()):
            with Session() as session:
                with self.assertRaisesRegex(Exception, "no such file or folder"):
                    session.open("file:/nope/not/here")

    def test_missing_iso_is_rejected_before_the_engine_is_asked(self):
        flags = tempfile.mktemp()
        with mock.patch.dict(os.environ, fake_engine_env({"OPEN_FLAGS": flags})):
            with Session() as session:
                with self.assertRaisesRegex(Exception, "no such file"):
                    session.open("iso:/nope/missing.iso")
        self.assertFalse(os.path.exists(flags), "the engine was asked to open a missing file")

    def test_engine_stderr_and_last_command_reach_the_error(self):
        engine = os.path.join(HERE, "engine_that_dies.py")
        with mock.patch.dict(os.environ, fake_engine_env(engine=engine)):
            with self.assertRaises(Exception) as caught:
                Session().open("disc:0")
        message = str(caught.exception)
        self.assertIn("OpenCdDisk", message)
        self.assertIn("engine stderr", message)
        self.assertIn("cannot open the ISO", message)
        self.assertIn("engine said: disc open failed", message)


@unittest.skipIf(os.name == "nt", "the stand-in engine only speaks stdin/stdout")
class DriveScanRace(unittest.TestCase):
    """A drive scan that outlives the call that started it: the engine reports
    "no usable optical drives" while still scanning, which is what a machine
    with no optical drive does."""

    def setUp(self):
        self.iso = tempfile.mktemp(suffix=".iso")
        open(self.iso, "wb").close()

    def test_image_is_not_opened_while_the_drive_scan_is_running(self):
        """If the wait around the drive scan is ever removed, the engine records
        that the scan was still in flight when the open arrived and this fails."""
        engine = os.path.join(HERE, "engine_slow_drive_scan.py")
        order = tempfile.mktemp()
        env = fake_engine_env({"ORDER_LOG": order, "SCAN_SECONDS": "0.4"}, engine=engine)
        with mock.patch.dict(os.environ, env):
            with Session() as session:
                titles = session.open("iso:" + self.iso)
        with open(order) as handle:
            recorded = [line.strip() for line in handle]
        self.assertEqual(recorded, ["scan_still_running=False"],
                         "the open raced the drive scan")
        self.assertEqual(len(titles), 3)


class PrinterOutput(unittest.TestCase):
    """The engine sends empty messages and nameless progress updates, which
    showed up in the log as long runs of blank lines."""

    def out(self, calls):
        cli = import_module("makemkvcon_guiserver.cli")
        printer = cli.Printer(False)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            for call in calls:
                call(printer)
        return buffer.getvalue()

    def test_blank_engine_messages_are_not_printed(self):
        message = type("M", (), {"code": 1, "flags": 0, "text": "  "})
        real = type("M", (), {"code": 1, "flags": 0, "text": "Opening disc"})
        out = self.out([lambda p: p.message(message()), lambda p: p.message(real())])
        self.assertEqual(out, "Opening disc\n")

    def test_progress_with_no_names_is_not_printed(self):
        blank = type("P", (), {"current_code": 0, "total_code": 1, "current": 0,
                               "total": 0, "maximum": 65536, "current_name": "",
                               "total_name": ""})()
        self.assertNotIn(" / ", self.out([lambda p: p.progress(blank)]))


class CrashReporting(unittest.TestCase):
    def test_windows_crash_codes_are_named(self):
        # The exit code reported from the real failure: 0xC0000005.
        self.assertEqual(
            transport.describe_exit(0xC0000005),
            " (exit code 3221225477: access violation - the engine crashed)",
        )

    def test_unknown_exit_code_is_reported_bare(self):
        self.assertEqual(transport.describe_exit(42), " (exit code 42)")
        self.assertEqual(transport.describe_exit(None), "")


class SharedMemory(unittest.TestCase):
    def test_windows_engine_launch_does_not_create_console(self):
        with mock.patch.object(transport.os, "name", "nt"), \
                mock.patch.object(transport.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True):
            self.assertEqual(
                transport._console_options(),
                {"creationflags": 0x08000000},
            )

    def test_non_windows_engine_launch_does_not_set_creation_flags(self):
        with mock.patch.object(transport.os, "name", "posix"):
            self.assertEqual(transport._console_options(), {})

    def test_exchange(self):
        memory = ctypes.create_string_buffer(65536)
        struct.pack_into("<2Q", memory, 16, 0x488, 0x424)

        class Api:
            def MapViewOfFile(self, handle, *a):
                return ctypes.addressof(memory) if handle == 0x484 else 0

            def ReleaseSemaphore(self, handle, *a):
                struct.pack_into("<I", memory, 0, (1 << 24) | (1 << 16))
                struct.pack_into("<I", memory, 16, 42)
                return 1

            def WaitForSingleObject(self, handle, ms):
                return 0

            def UnmapViewOfFile(self, view):
                pass

            def CloseHandle(self, handle):
                pass

        real = subprocess.Popen

        def engine(command, **options):
            return real([sys.executable, "-c", "import sys;sys.stdout.write('A0001:eie$')"], **options)

        with mock.patch.object(transport, "_windows_api", Api), \
                mock.patch.object(transport.subprocess, "Popen", engine):
            link = transport.SharedMemoryTransport("unused")
            link.send(4)
            self.assertEqual(link.receive(), (1, [42], b""))
            link.close()
        self.assertEqual(struct.unpack_from("<I", memory, 4)[0], 0x03000001)


if __name__ == "__main__":
    unittest.main()
