"""Keep the existing operator CLI and saved Xorg replay using the packaged implementation."""
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tests.qualification.r0.r0_desktop_geometry import (  # noqa: E402,F401
    ALIGN, OUTPUT, QUERY, TARGET, VideoError, commands, geometry, main, marker, prepare, verify,
)

if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, TypeError, VideoError) as exc:
        sys.exit(f"Desktop profile blocked: {exc}")
