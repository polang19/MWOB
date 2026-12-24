"""PyInstaller entry point: python launcher -> mwob GUI."""

import multiprocessing
import sys

from mwob.gui import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
