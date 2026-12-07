"""``python -m cmw`` runs the same front door as the installed ``cmw`` launcher."""

# The package initializer, which runpy imports first, disables bytecode writes
# for every later import; use `python -B -m cmw` to cover the initializer too.
from cmw.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
