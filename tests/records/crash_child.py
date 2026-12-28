"""Records a firing until it is killed. Prints how much of the file is safely on the disk.

usage: python -m tests.records.crash_child <folder> <seconds>"""

import os
import sys
import time
from pathlib import Path

from . import firing


def main(folder: Path, seconds: int) -> None:
    rec = firing.recorder(folder, threaded=True)

    def fsync(fd: int) -> None:
        os.fsync(fd)
        os.write(1, b"%d\n" % os.fstat(fd).st_size)

    rec.disk.fsync = fsync
    os.write(1, b"go\n")
    firing.drive(rec, seconds, on=lambda t: time.sleep(0.0005) if t % 20 == 0 else None)
    rec.close(firing.MONO0 + seconds, timeout=30)


if __name__ == "__main__":
    main(Path(sys.argv[1]), int(sys.argv[2]))
