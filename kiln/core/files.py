"""Writing files so that a power cut leaves the old one or the new one. No Klipper."""

import os
from pathlib import Path


def write_synced(path: str | Path, data: bytes) -> None:
    """Returns once the bytes are on the card. The file's name may not be: see `sync_folder`"""
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def replace(path: Path, data: bytes) -> None:
    """In one step, so a reader never sees half of it"""
    temporary = path.with_name(path.name + ".tmp")
    write_synced(temporary, data)
    os.replace(temporary, path)


def sync_folder(folder: str | Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
