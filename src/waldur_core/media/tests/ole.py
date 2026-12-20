"""Minimal OLE compound files (MS-CFB, version 3), built in tests rather than
kept as binary fixtures: what an upload check reads is the root entries."""

import struct

FREE = 0xFFFFFFFF
END_OF_CHAIN = 0xFFFFFFFE
FAT_SECTOR = 0xFFFFFFFD
NO_STREAM = 0xFFFFFFFF
STORAGE, STREAM, ROOT = 1, 2, 5


def _entry(name, kind, child=NO_STREAM):
    raw = name.encode("utf-16-le") + b"\0\0" if name else b""
    return (
        raw.ljust(64, b"\0")
        + struct.pack("<HBBIII", len(raw), kind, 1, NO_STREAM, NO_STREAM, child)
        + b"\0" * 36  # CLSID, state bits, creation and modification times
        + struct.pack("<IQ", END_OF_CHAIN, 0)
    )


def compound_file(stream_name="WordDocument", kind=STREAM, next_directory=None):
    """A compound file whose root storage holds one entry, ``stream_name``.
    Sector 0 is the FAT and sector 1 the directory; ``next_directory``
    overrides the FAT's link after the directory sector, for a broken chain."""
    header = (
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        + b"\0" * 16
        + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6)
        + b"\0" * 6
        # directory sectors, FAT sectors, first directory sector, transaction,
        # mini stream cutoff, first mini FAT sector, mini FAT sectors,
        # first DIFAT sector, DIFAT sectors
        # A Word file always has a mini FAT; one sector is claimed here so that
        # reading the header one field off would follow it as a DIFAT chain.
        + struct.pack("<9I", 0, 1, 1, 0, 4096, END_OF_CHAIN, 1, END_OF_CHAIN, 0)
        + struct.pack("<I", 0)
        + struct.pack("<I", FREE) * 108
    )
    directory_link = END_OF_CHAIN if next_directory is None else next_directory
    fat = struct.pack("<II", FAT_SECTOR, directory_link) + struct.pack("<I", FREE) * 126
    directory = (
        _entry("Root Entry", ROOT, child=1)
        + _entry(stream_name, kind)
        + _entry("", 0)
        + _entry("", 0)
    )
    return header + fat + directory
