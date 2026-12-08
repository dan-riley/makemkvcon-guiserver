"""makemkvcon with two additions: `mkv <source> 2,5,7 <folder>`,
`--title=2:Name` to set a title's Name field (and so its filename), and
`--name=2:Filename` to set just the filename.

Anything else is handed unchanged to the real makemkvcon.
"""
import os
import signal
import subprocess
import sys

from . import __version__
from .errors import MakeMKVError
from .session import Session
from .transport import find_makemkvcon


def parse_scan(argv):
    """Return the source for `scan SOURCE`, else None."""
    words = [a for a in argv if not a.startswith("-")]
    return words[1] if len(words) == 2 and words[0] == "scan" else None


def parse_multi(argv):
    """Return (options, source, titles, folder) if we must handle it, else None."""
    options = [a for a in argv if a.startswith("-")]
    words = [a for a in argv if not a.startswith("-")]
    named = any(a.startswith(("--name=", "--title=")) for a in options)
    if len(words) != 4 or words[0] != "mkv" or not ("," in words[2] or named):
        if named:
            raise MakeMKVError("--name and --title need: mkv <source> <title numbers> <folder>")
        return None
    parts = words[2].split(",")
    if not all(p.isdigit() for p in parts):
        raise MakeMKVError("bad title list %r; use numbers such as 2,5,7" % words[2])
    return options, words[1], [int(p) for p in parts], words[3]


def parse_options(options):
    robot, min_length, names, titles = False, None, {}, {}
    for option in options:
        if option in ("-r", "--robot"):
            robot = True
        elif option.startswith("--minlength=") and option[12:].isdigit():
            min_length = int(option[12:])
        elif option.startswith(("--name=", "--title=")):
            flag, _, value = option.partition("=")
            target = names if flag == "--name" else titles
            number, colon, name = value.partition(":")
            if not colon or not number.isdigit() or int(number) in target:
                raise MakeMKVError("use %s=NUMBER:TEXT once per title, not %s" % (flag, option))
            target[int(number)] = name
        elif option in ("--progress=-same", "--progress=-stdout", "--messages=-stdout"):
            pass
        else:
            raise MakeMKVError("option %s is not supported with a title list" % option)
    return robot, min_length, names, titles


def quote(text):
    return '"%s"' % text.replace("\\", "\\\\").replace('"', '\\"')


class Printer:
    def __init__(self, robot):
        self.robot = robot
        self.names = (None, None)
        self.percent = None

    def message(self, m):
        if self.robot:
            # The engine gives finished text only, so there are no format parameters.
            print("MSG:%d,%d,0,%s,%s" % (m.code, m.flags, quote(m.text), quote(m.text)), flush=True)
        elif m.text.strip():
            # Remove empty messages the engine likes to use
            print(m.text, flush=True)

    def progress(self, p):
        names = (p.current_code, p.total_code)
        if names != self.names:
            if self.robot:
                print("PRGC:%d,0,%s" % (p.current_code, quote(p.current_name)))
                print("PRGT:%d,0,%s" % (p.total_code, quote(p.total_name)))
            elif p.total_name.strip() or p.current_name.strip():
                print("%s / %s" % (p.total_name, p.current_name))
            self.names = names
        if self.robot:
            print("PRGV:%d,%d,%d" % (p.current, p.total, p.maximum), flush=True)
        else:
            percent = (p.current * 100 // p.maximum, p.total * 100 // p.maximum)
            if percent != self.percent:
                print("  current %3d%%  total %3d%%" % percent, flush=True)
                self.percent = percent


def run_scan(source):
    """Scan through the guiserver and report each title, so iso:/file:/dev: opens
    can be tested without the GUI."""
    printer = Printer(False)
    with Session(on_message=printer.message, on_progress=printer.progress) as session:
        found = session.open(source)
        print("makemkvcon-guiserver %s, engine %s: %d title(s) in %s"
              % (__version__, session.version, len(found), source))
        for title in found.values():
            print("TINFO:%d,%s,%s,%s,%s" % (title.number, title.duration, title.size,
                                            title.source_file, title.output_name))
    return 0


def run_multi(options, source, numbers, folder):
    robot, min_length, names, titles = parse_options(options)
    printer = Printer(robot)
    with Session(on_message=printer.message, on_progress=printer.progress) as session:
        previous = signal.signal(signal.SIGINT, lambda *_: session.cancel())
        try:
            session.open(source, min_length)
            paths = session.rip(numbers, folder, names, titles)
        finally:
            signal.signal(signal.SIGINT, previous)
    if not robot:
        print("Saved %d titles:" % len(paths))
        for path in paths:
            print("  " + path)
    return 0


def print_version():
    """Say which version of this library is running"""
    print("makemkvcon-guiserver %s, library %s" % (__version__, os.path.abspath(__file__)))
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("--version", "-V"):
        return print_version()
    try:
        scanned = parse_scan(argv)
        if scanned is not None:
            return run_scan(scanned)
        multi = parse_multi(argv)
        if multi:
            return run_multi(*multi)
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)  # the child handles Ctrl+C
        try:
            return subprocess.call([find_makemkvcon()] + argv,
                                   preexec_fn=None if sys.platform == "win32" else
                                   lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        finally:
            signal.signal(signal.SIGINT, previous)
    except (MakeMKVError, OSError) as error:
        print("makemkvcon-guiserver: %s" % error, file=sys.stderr)
        return 1
