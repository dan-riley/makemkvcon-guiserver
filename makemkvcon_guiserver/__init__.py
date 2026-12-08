"""Drive MakeMKV's guiserver mode: scan a disc once, rip any set of titles.

    from makemkvcon_guiserver import Session

    with Session() as mkv:
        titles = mkv.open("disc:0")
        for t in titles.values():
            print(t.number, t.duration, t.source_file, t.output_name)
        mkv.rip([2, 5, 7], "out")

Uses an unpublished MakeMKV interface; an update to MakeMKV can break it.
"""

__version__ = "0.3.0"

from .errors import MakeMKVError
from .session import Message, Progress, Session, Title, Track
from .transport import find_makemkvcon

__all__ = ["Session", "Title", "Track", "Message", "Progress", "MakeMKVError", "find_makemkvcon"]
