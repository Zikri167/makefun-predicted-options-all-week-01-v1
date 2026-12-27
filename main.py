#!/usr/bin/env python3
"""Offline sandbox entrypoint.

Copies the PREDICTED.json bind file that sits next to this script into
/output/PREDICTED.json, byte for byte. Deterministic, standard library
only, no network access and no secrets involved.
"""

import os
import shutil
import sys


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "PREDICTED.json")
    out_dir = os.environ.get("OUTPUT_DIR", "/output")
    dst = os.path.join(out_dir, "PREDICTED.json")

    os.makedirs(out_dir, exist_ok=True)
    try:
        os.chmod(out_dir, 0o755)
    except OSError:
        pass

    with open(src, "rb") as fh:
        data = fh.read()
    with open(dst, "wb") as fh:
        fh.write(data)
    # The grader must be able to read the output; a 0600 file is rejected.
    os.chmod(dst, 0o644)
    print(f"wrote {dst} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
