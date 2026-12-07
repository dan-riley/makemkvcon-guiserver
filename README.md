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

This client builds on protocol research and command definitions from
[MakeMKVKit](https://github.com/project-smd/MakeMKVKit) (Apache-2.0) and the
MakeMKV open-source package (`makemkv-oss`); see [TECHNICAL.md](TECHNICAL.md)
for references.

Developed with the assistance of Claude Sonnet 5.5 and Qwen 3.8/4.0.

Project-authored code is licensed under the MIT License; see `LICENSE`. MakeMKV
is a separate product and is not included or relicensed by this project.
Third-party code and materials remain subject to their own license terms.
