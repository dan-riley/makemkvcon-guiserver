# Technical notes and next steps

Handoff notes. See README.md for usage.

## Goal

DiscPilot is a Windows-first GUI with its own title analysis and naming workflow. This separate project provides access to MakeMKV's guiserver mode, including ripping
selected titles from **one disc scan**.

Agreed direction:

- A Python library, importable by other apps, with a thin command line tool.
- The tool is a drop-in for `makemkvcon`: pass through everything it can, and
  handle only what the real one cannot.
- Cross-platform. An importable package rather than a copy-this-file script.
- No third-party dependencies so far.

## Layout

| File | Role |
|---|---|
| `makemkvcon_guiserver/transport.py` | Find the engine; shared memory (Windows and Linux) and pipe (macOS) |
| `makemkvcon_guiserver/session.py` | Protocol commands and callbacks, titles, selection, names, flags, rip |
| `makemkvcon_guiserver/cli.py` | Pass-through, plus title lists, `--title`, `--name` |
| `tests/` | Stand-in engine and simulated Windows calls |

## What has been verified

On Windows 11 PC with **MakeMKV 1.18.3**:

- Shared memory connection, disc scan, and three titles saved in one job
  (prototype script).
- The packaged build ripping title lists.
- Setting the title Name field (`--title`).
- Setting the output filename (`--name`), through the DiscPilot GUI, which
  drives the same `Session` API; the CLI flag itself has not been re-run
  against a real engine separately.
- `iso:` scans, on machines with and without an optical drive (see "Why file
  sources need a drive scan").

On Linux with the **MakeMKV 1.18.3 snap** (Ubuntu):

- The Linux engine refuses the `std` transport (banner answer `-`); it accepts
  `shm`. The POSIX shared-memory transport connects, completes the drive scan
  and disc opens (`disc:`, `iso:`, `file:`), and cleans up its `/dev/shm`
  objects. Note: a snap needs `sudo snap connect makemkv:removable-media` to
  read media mounts such as `/media/...`; without it the engine cannot see the
  files and answers "Failed to open disc" regardless of transport.

On Linux with the **native 1.18.4 install**:

- MKV flags (attribute 38): reading the flags a disc carries, writing `d`/`f`
  letters, unknown letters rejected before the engine is asked, and a rip
  whose files carry them (mkvinfo shows the Forced and Default track flags).
  The rip-level `track_flags` map writes the letters before SAVE_SELECTED: a
  rip carrying `{"forced"}` for one subtitle track landed the Forced display
  flag on that track's rows in the file, mkvinfo-verified.

Only against the stand-in engine, or not at all:

- macOS (stdin/stdout). Not run against a real engine.
- `dev:` sources through the guiserver, on a real engine. (`file:` folders of
  disc files are now verified on Linux; see above. The real makemkvcon handles
  `file:` fine via pass-through, so use `scan` to exercise our path.)
- `--minlength`, robot (`-r`) output compared with the real thing, Ctrl+C.
- Track data and the cover-art unticking.

The Windows shared memory test is simulated, and the stand-in engine accepts
what we believe the protocol is. Passing tests do not confirm the protocol.

## Protocol

`makemkvcon guiserver A0001+shm` or `A0001+std`. `A0001` is the ABI tag
(`AP_ABI_VER`). The tool checks that tag, not the MakeMKV version number: it was
built from 2.0.0 and 1.18.4 references and works with 1.18.3. A matching tag does
not guarantee that nothing else changed.

The engine replies on stdout `A0001:<answer>$`. `-` means the transport was
refused (the Linux snap build does this for `std`; it accepts `shm`).

### Windows shared memory (worked out by experiment)

- `<answer>` is a handle value in hex written with `a`..`p` for 0..15
  (`eie` = 0x484).
- The engine has already placed that section handle, and two semaphore handles,
  **into the parent process**. Nothing is opened by name.
- Section size 65536. Layout: `u32 cmd; u32 flags; u32 pad[2]; u32 args[32];
  u8 strbuf[65008]`, so args are at offset 16 and text at 144.
- At connect, the two u64 values at offset 16 are the semaphores: first signals
  the engine, second is signaled by it.
- Set flag `0x01000000` (start) after mapping. On exit set `0x02000000 | 1`.
  `0x04000000` means out of memory.
- Because the handles go to the parent, the process that launches the engine must
  be the one that uses them. Beware launcher shims between the two.

### Linux shared memory (verified against the 1.18.3 snap)

Same `AP_SHMEM` layout as Windows, over POSIX primitives (from makemkv-oss
`makemkvgui/src/clt_shm.cpp`, `api_posix_shm.cpp`, `sem_posix.cpp`):

- `<answer>` is the name of a shared memory object the engine created; the
  snap build puts it in its private `/dev/shm/snap.makemkv` instead of
  `/dev/shm`, so both locations are checked.
- The two u64 values at offset 16 are byte offsets into the args area where
  the semaphore **names** live, as NUL-terminated strings. `sem_open` cannot
  see the snap's namespace, so the backing files (`sem.<name>`) are opened
  and `mmap`ed directly; the files are unlinked after mapping.
- Signalling is `sem_post` (to the engine) and `sem_timedwait` (from it).
- The same start/exit/NOMEM flags apply.

### stdin/stdout (from source; the Linux engine refuses it)

Engine sends `0xAA`, client answers `0xBB`. Frames are little-endian:
`u32 header`, then the u32 args, then data. A command below 16 with no args or
data is the single byte `0xF0 | cmd`. macOS uses this transport.

### Commands

Header: `cmd << 24 | arg_count << 16 | data_length`. Strings are NUL-terminated
UTF-8. The client sends a call, then answers each engine callback with
`ClientDone` (2) until the engine sends `Return` (1).

| Call | # | Args / data |
|---|---|---|
| SignalExit / OnIdle / CancelAllJobs | 3 / 4 / 5 | none |
| SetOutputFolder | 16 | data: path |
| UpdateAvailableDrives | 17 | flags |
| OpenFile | 18 | flags; data: path |
| OpenCdDisk | 19 | drive, flags |
| OpenTitleCollection | 20 | flags; data: `dev:...` |
| CloseDisk / EjectDisk | 21 / 22 | not implemented here |
| SaveAllSelectedTitlesToMkv | 23 | none |
| GetUiItemState / Set | 24 / 25 | handle lo, hi (, state); bit 0 = selected |
| GetUiItemInfo | 26 | handle lo, hi, attribute |
| SetSettingInt | 29 | setting, value (1 = minimum title length) |
| AppGetString | 32 | id, 0, 0 (`0x10000 + code` = text of a message code) |
| BackupDisc | 33 | not implemented |
| SetUiItemInfo | 35 | handle lo, hi, attribute, 1; data: value |
| SetProfile | 36 | not implemented |

SetUiItemInfo flag 0 clears the value and 2 reverts it (from source, unused).

Callbacks: 192/193 enter/leave job, 194 drive (args: index, name mask, state,
disk flags; state 2 = disc inserted), 195/196 current/total progress (of 65536),
197 the progress layout (args: current-name code, name subindex, flags, row
count, then the row name codes; flag bit 0 = NoTime, the stage carries no
meaningful time), 198 the total name code, 199 one layout row's value (args: row
index, data: utf8 value; an index of 65280 or more is the OS-notification name,
not a row), 200 message (answer with one arg, 0), 201 exit, 202 title
collection, 203 title (number, handle lo, hi, ...), 204 track (title, track,
handle lo, hi), 205 chapter, 206 question (answered "no answer", so the engine
takes its default), 224/225 fatal. The library folds the layout and its values
into each progress event as `info` rows plus the `no_time` flag.

Attributes used (`AP_ItemAttributeId` in `apdefs.h`): 1 type, 2 name, 8 chapters,
9 duration, 10 size, 16 source file, 27 output filename, 38 MKV flags. A reply to
GetUiItemInfo with args[0] nonzero is a message code to look up; otherwise
args[1] says whether the data holds a string.

Rules that matter:

- Disc open and save run as jobs: poll OnIdle until the leave-job callback.
- Do not call the engine from inside a callback. Events are queued and delivered
  between calls (`_flush`).
- Setting Name (2) makes the engine rebuild the output filename, so set Name
  before any filename override.
- MKV flags (38), the stock GUI's "MKV Flags" field, take the letters `d` and
  `f`: each write replaces the whole set, the parser silently drops letters it
  does not know, and empty text clears.
- SaveSettings is deliberately never called.

## Known gaps and risks

Found by reading the code; none reproduced on real hardware.

- **Ctrl+C:** the engine shares the console / process group, so it may receive
  the interrupt itself and die before CancelAllJobs. Consider
  `CREATE_NEW_PROCESS_GROUP` and `start_new_session=True`.
- **Success check:** a save passes if the engine returns nonzero and each file
  exists and is not empty. A partly written file could pass. Error messages from
  the engine should be examined too.
- **Job boundaries:** `_job` counts any leave-job callback as its job ending, so
  it cannot tell two overlapping jobs apart. This caused the `iso:` failure
  described in "Why file sources need a drive scan"; `_open_drives` avoids the
  overlap rather than fixing the counting, which would need a job id from the
  engine. `_job` also gives up if no job is entered within 30 s and carries on.
- **Engine stderr** now goes to a temporary file and its tail is appended to every
  transport error. Set `MAKEMKVCON_LOG=path` to keep the whole file for reporting.
- **Reused sessions:** names set on a title persist until the disc is reopened.
- **Threads:** `Session` is not thread-safe. Only `cancel()` is meant to be
  called from elsewhere.
- **Pass-through:** if the tool is itself installed as `makemkvcon`, set
  `MAKEMKVCON` so it cannot find and launch itself.
- **Title-list parity:** only some options are supported; robot output has no
  CINFO/TINFO/SINFO/TCOUNT/DRV lines, and MSG lines have no format parameters.

## Why file sources need a drive scan

`iso:` used to fail in two different ways, and both came from the same thing: the
engine expects the drive list to be settled before anything is opened, which is
the ordering the stock GUI has by scanning at startup (`mainwnd.cpp` calls
`UpdateAvailableDrives(0)` before any file can be opened).

- With no `UpdateAvailableDrives` beforehand the engine took the physical-disc
  path and **crashed**: exit `3221225477` = `0xC0000005` =
  `STATUS_ACCESS_VIOLATION`, last message "Using direct disc access mode". A
  crashed engine cannot explain itself, which is why the old code could only
  report "the engine exited".
- With a scan started but **not waited for**, `OpenFile` landed mid-scan, the
  scan's leave-job was mistaken for the open job finishing (see
  "Job start" under Known gaps), and the title list was read empty:
  `could not open iso:...`.

`_open_drives` now runs the scan and waits for it to leave the job before
`_open_file` sends `OpenFile`, for both `iso:` and `file:`. Verified on Windows
11 with MakeMKV 1.18.4 on a machine with **no optical drive at all**, scanning a
BD ISO over a UNC path (`\\HOMER\Media\Rips\...`): the engine still prints "The
program can't find any usable optical drives." and then lists the titles.

## Reading a failure

- **`makemkvcon-guiserver info ...` is pass-through.** It runs the real
  makemkvcon and never starts guiserver, so it shows nothing about this library
  and writes no log. `makemkvcon-guiserver scan SOURCE` is the command that goes
  through guiserver.
- **In PowerShell `set` does not set an environment variable** (it is an alias
  for `Set-Variable`), so `set MAKEMKVCON_LOG=...` never reaches the child
  process. PowerShell needs `$env:MAKEMKVCON_LOG = "C:\mkv.log"`.

Neither is usually needed: every failure now ends with `full transcript: <path>`,
naming a log that is kept instead of deleted, containing every call sent to the
engine, its reply, and the engine's stderr. Errors also name the failed command,
the engine's recent messages and any prompt it sent, and known Windows abort
codes by name. `--version` prints the library version and the file it was loaded
from, which tells the GUI's copy and a packaged `.exe` apart.

## Next steps, in suggested order

1. Verify on real MakeMKV: a `--name` run straight from the CLI (the GUI path
   is verified), filenames containing `:` through `--title`, Ctrl+C, a failed
   or cancelled save.
2. Public API remainder: close and eject (commands 21/22, identified but not
   implemented), and typed values (seconds, bytes) beside the text ones.
   Disc info, track selection and the drive list are exposed.
3. Command line parity, only if needed: compare with a real
   `makemkvcon -r --progress=-same mkv ...` log.
4. Test macOS, if anyone can.

## Before publishing

- Project-authored code is MIT-licensed; see `LICENSE`.
- Users install MakeMKV themselves; bundle none of it. Check its license terms
  and consider telling the developer, since the interface is unpublished.
- Keep the credit to MakeMKVKit (Apache-2.0) and check what its license requires.
  Parts of makemkv-oss are not openly licensed (`aproxy.h` is marked public
  domain); do not copy code from the other files.

## References

- MakeMKVKit: https://github.com/project-smd/MakeMKVKit (`Sources/MakeMKV/Engine`)
- makemkv-oss `makemkvgui`: `inc/lgpl/aproxy.h`, `inc/lgpl/apdefs.h`,
  `src/client.cpp`, `src/clt_shm.cpp`, `src/clt_pipe.cpp`, `src/clt_std.cpp`,
  `src/api_posix.cpp`, `src/api_posix_shm.cpp`, `src/sem_posix.cpp`,
  `src/margui.cpp`
- The 2.0.0 copy consulted: https://github.com/abanta1/makemkv-gui (third-party
  mirror; prefer the official download)
