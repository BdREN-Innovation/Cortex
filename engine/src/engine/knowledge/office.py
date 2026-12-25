"""Old Office formats (.doc, .xls, .ppt) -> today's, through LibreOffice."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LEGACY_OFFICE = {".doc": "docx", ".xls": "xlsx", ".ppt": "pptx"}

_INSTALLED_AT = (
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    r"C:\Program Files\LibreOffice\program\soffice.exe",
)


def find_soffice() -> str:
    found = shutil.which("soffice") or shutil.which("libreoffice")
    found = found or next((p for p in _INSTALLED_AT if Path(p).exists()), None)
    if not found:
        raise RuntimeError("LibreOffice is needed to read .doc, .xls and .ppt files")
    return found


@contextmanager
def converted(path: str | Path) -> Iterator[Path]:
    """A modern copy of the file, deleted when the block ends."""
    path = Path(path)
    target = LEGACY_OFFICE[path.suffix.lower()]
    with tempfile.TemporaryDirectory() as tmp:
        command = [find_soffice(), "--headless", "--convert-to", target, "--outdir", tmp, str(path)]
        subprocess.run(command, check=True, capture_output=True, timeout=180)
        out = Path(tmp) / f"{path.stem}.{target}"
        if not out.exists():
            raise RuntimeError(f"LibreOffice could not convert {path.name}")
        yield out
