"""python -m analysts [--instance NAME] [--home DIR] COMMAND"""
import sys

from analysts.cli import main

if __name__ == "__main__":
    sys.exit(main())
