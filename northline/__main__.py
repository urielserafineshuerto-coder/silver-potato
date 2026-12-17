"""Allow execution via `python -m northline`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
