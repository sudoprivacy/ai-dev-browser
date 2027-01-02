"""Set up Chromium's inherited descriptors in the new process, never in the worker."""

import os
import sys

if __name__ == "__main__":
    os.dup2(0, 3)
    os.dup2(0, 4)
    os.close(0)
    os.open(os.devnull, os.O_RDONLY)
    os.execv(sys.argv[1], sys.argv[1:])
