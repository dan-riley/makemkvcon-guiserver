"""Run the tool against a stand-in engine (Linux/macOS), and the shared memory
transport against simulated Windows calls. Neither proves real MakeMKV behavior.

    python -m unittest discover tests
"""
import ctypes
from importlib import import_module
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


@unittest.skipIf(os.name == "nt", "the stand-in engine only speaks stdin/stdout")
class CommandLine(unittest.TestCase):
    def run_tool(self, titles, *options):
        folder = tempfile.mkdtemp()
        fake = os.path.join(HERE, "fake_engine.py")
        os.chmod(fake, 0o755)
        env = dict(os.environ, MAKEMKVCON=fake, PYTHONPATH=ROOT)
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
        fake = os.path.join(HERE, "fake_engine.py")
        os.chmod(fake, 0o755)
        env = dict(os.environ, MAKEMKVCON=fake, PYTHONPATH=ROOT, CHECK_TRACK_EDITS="1")
        with mock.patch.dict(os.environ, env):
            with Session() as session:
                session.open("disc:0")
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
        self.assertEqual(paths, [os.path.join(folder, "Renamed title.mkv")])
        self.assertEqual(sorted(os.listdir(folder)), ["Renamed title.mkv"])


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
