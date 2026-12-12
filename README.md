# makemkvcon-guiserver

A Python client and command-line tool for MakeMKV's guiserver mode. It can rip
selected titles from one disc scan, and its command-line wrapper passes other
commands through to your installed `makemkvcon`.

Requires Python 3.8+ and an installed copy of MakeMKV. This project is not
affiliated with MakeMKV.

## Install

From this folder:

    pip install .

You can also run the tool directly without installing it:

    python -m makemkvcon_guiserver mkv disc:0 2,5,7 D:\rips

After installation, use `makemkvcon-guiserver` in place of `makemkvcon`.
Set `MAKEMKVCON` if the wrapper cannot find your MakeMKV command.

## Rip selected titles

Pass the source, comma-separated title numbers, and output folder:

    makemkvcon-guiserver mkv disc:0 2,5 D:\rips

Use `--name` to choose an output filename for a title (`.mkv` is added if
missing):

    makemkvcon-guiserver mkv disc:0 2,5 D:\rips "--name=2:Deleted Scenes" "--name=5:Making Of"

Use `--title` to set the title's Name field in MakeMKV; MakeMKV derives the
filename from that value. If both are given, `--name` takes priority:

    makemkvcon-guiserver mkv disc:0 2 D:\rips "--title=2:Alien: Origins"

Title-list runs support `-r`, `--minlength=N`, `--progress=-same`,
`--progress=-stdout`, and `--messages=-stdout`. Use the same `--minlength` as
the `info` run used to get the title numbers. Other options are not supported
for title-list runs. For details on command behavior and current limitations,
see [TECHNICAL.md](TECHNICAL.md).

## Python library

    from makemkvcon_guiserver import Session

    with Session() as mkv:
        titles = mkv.open("disc:0")
        for title in titles.values():
            print(title.number, title.duration, title.source_file, title.output_name)
            for number, track in title.tracks.items():
                print(number, track.info(1), track.name, track.selected)
        mkv.rip([2, 5, 7], "out", titles={2: "Alien: Origins"},
                track_selections={(2, 0): True},
                track_names={(2, 0): "English audio"})

Track `selected` values returned by `open()` reflect MakeMKV's current
selection, including its configured defaults. Rip-time track overrides use
`(title_number, track_number)` keys; unspecified tracks retain their current
selection.

## Credits and license

### Third-Party Code and Protocols

This client uses protocol details and command numbers from:

- **MakeMKVKit** (https://github.com/project-smd/MakeMKVKit)
  - Copyright (c) project-smd authors
  - Licensed under Apache License 2.0
  - Used for: Protocol command numbers and structure
  - No code is directly copied; protocol details are implemented independently

- **makemkv-oss** (https://makemkv.com)
  - Copyright (c) 2007-2025 GuinpinSoft inc
  - Mixed licensing: distributed binaries are under GuinpinSoft's EULA; some
    source components are under open-source licenses
  - Used as: Behavioral reference for command numbers and names (no code copied)

For full license texts and usage notes, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

### External Tool Requirement

MakeMKV is a product of GuinpinSoft inc, distributed to end users as binaries
under its own EULA, and is NOT included in this project. Users must:
- Install MakeMKV separately from https://makemkv.com
- Agree to MakeMKV's own EULA when installing
- Obtain their own MakeMKV license/registration key

This client communicates with MakeMKV via its public command-line interface
(`makemkvcon`) and the guiserver protocol. No code from makemkv-oss is linked
or included.

See [TECHNICAL.md](TECHNICAL.md) for protocol details and references.

Developed with the assistance of Claude Sonnet 5.5 and Qwen 3.8/4.0.

Project-authored code is licensed under the MIT License; see `LICENSE`. MakeMKV
is a separate product and is not included or relicensed by this project.
Third-party code and materials remain subject to their own license terms.
