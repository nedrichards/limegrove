"""Launch the GTK interface or run the headless diagnostics."""

import sys


def main():
    if sys.argv[1:2] == ["inspect"]:
        from .diagnostic import main as inspect_main

        return inspect_main(sys.argv[2:])

    from .ui import run

    return run()


if __name__ == "__main__":
    raise SystemExit(main())
