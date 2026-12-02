"""Locate the bundled guide or render the guide for a source checkout."""
from functools import lru_cache
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


@lru_cache(maxsize=1)
def _source_guide():
    from preview.build_preview import build_guide

    directory = TemporaryDirectory(prefix="aispacekit-guide-")
    build_guide(Path(directory.name))
    return directory


def guide_directory() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "desktop-guide"
    return Path(_source_guide().name)
