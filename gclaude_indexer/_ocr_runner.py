# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""`ocrmypdf`'s command line, with console windows suppressed.

`conversion.py` runs OCR as `python -m gclaude_indexer._ocr_runner ...`
instead of `python -m ocrmypdf ...`. The arguments are identical and are
forwarded untouched; the only thing this module adds is a call to
`no_window.install()` **before** ocrmypdf imports anything, so that every
process ocrmypdf then starts — `tesseract.exe` once per page,
`gswin64c.exe` once or twice per file, plus `pngquant`/`jbig2` when
present — inherits `CREATE_NO_WINDOW` and never flashes a console over the
user's desktop.

Doing it here rather than inside the worker process is what makes it
complete: the flag has to be set in the interpreter that is the *direct
parent* of tesseract and Ghostscript, and that interpreter is this one.
See `no_window.py` for why a windowless parent is precisely what makes its
console children visible.
"""

from __future__ import annotations

import sys

# The project folder is synced by Google Drive — never write __pycache__
# into it (section 11.1). This process is started fresh for every OCR'd
# file, so it has to repeat what the server's entry point already does.
sys.dont_write_bytecode = True


# Ceiling for the resolution at which ocrmypdf rasterizes a page. It uses the
# highest resolution among the page's images, and a 700×600 px icon drawn in
# 11×10 points (every page of certain digitized case files) gives 4,500 DPI:
# the A4 sheet becomes 1.96 gigapixels, Pillow refuses it as a "decompression
# bomb" and the OCR of the whole file fails. Tesseract reads well from 300 DPI
# up.
MAX_RASTER_DPI = 400.0


def limit_raster_dpi() -> None:
    """Limits to `MAX_RASTER_DPI` the resolution ocrmypdf computes for the
    page. Every use of it (rasterizing, deskewing, the OCR) goes through
    `_pipeline.calculate_image_dpi`, and the pages run in threads of this
    process (`use_threads`, the default), so replacing the function here
    applies to all of them."""
    try:
        from ocrmypdf import _pipeline
        from ocrmypdf.helpers import Resolution

        original = _pipeline.calculate_image_dpi
    except (ImportError, AttributeError):
        # Internal function of ocrmypdf (present in the pinned 17.15.1). In a
        # version without it, the OCR goes on without the ceiling instead of
        # stopping.
        return
    if getattr(original, "_gclaude_limited", False):
        return

    def limited(page_context):
        dpi = original(page_context)
        return Resolution(min(dpi.x or 0.0, MAX_RASTER_DPI), min(dpi.y or 0.0, MAX_RASTER_DPI))

    limited._gclaude_limited = True
    _pipeline.calculate_image_dpi = limited


def main(argv: list[str] | None = None) -> int:
    from . import no_window

    no_window.install()
    limit_raster_dpi()

    arguments = sys.argv[1:] if argv is None else argv
    from ocrmypdf.__main__ import run

    # `run(args=...)` takes the argument list directly, so nothing depends
    # on `sys.argv` still holding this module's own name.
    return int(run(args=list(arguments)) or 0)


if __name__ == "__main__":
    sys.exit(main())
