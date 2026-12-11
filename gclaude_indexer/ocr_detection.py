# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Which language the OCR should read in each scanned file.

The pass runs before the heavy OCR queue (`conversion.convert`), file by
file, for PDFs and images:

1. A PDF with native-text pages and scanned pages: the native text tells
   the language, with no OCR at all.
2. No native text: Tesseract's OSD (`osd.traineddata`, which is downloaded
   anyway) looks at up to 3 pages and tells the script (Latin, Cyrillic,
   Han…) and the rotation of each one.
3. A sample OCR of those pages with the model of the script
   (`script/Cyrillic`…) gives enough text for the language detector
   (`language_detect`). For the Latin script the English that Tesseract
   already brings is enough: `script/Latin` is 89 MB and reads the sample
   just the same.
4. The final OCR uses the languages found (up to 3). A PDF whose sampled
   pages have different scripts goes through the OSD on every scanned page,
   and `ocrmypdf` runs once per group of pages (`--pages`).

This module does only the heavy work (opening, OSD, sample) and returns
texts; the language is decided in the main process, where the `py3langid`
model is loaded once (each process of the pool would pay ~100 MB for it).

The plan of a file is a text (`file.ocr_lang`): `"deu+eng"` applies to the
whole file; `"1-3,7:chi_sim+eng|4-6:deu"` gives the languages of each group
of pages.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import language_detect
from .file_types import PDF_CATEGORY, category_of_extension

# Below this many characters of text a PDF page needs OCR (section 5,
# step 2). The conversion decides with it and the settings proposal
# predicts with it: the two must agree.
MIN_AVG_CHARS_PER_PAGE = 100

SAMPLE_PAGES = 3
SAMPLE_DPI = 200
# A PDF with different scripts on the sampled pages: the OSD goes through
# all the scanned ones up to this number; the rest inherit the script of the
# neighbouring page.
MAX_OSD_PAGES = 200
TESSERACT_TIMEOUT = 60
# An image that is too large is reduced before the OSD and the sample: the
# OSD reads the orientation and the script, it does not need 40 megapixels.
_MAX_SAMPLE_SIDE = 2400
# Enough native text to tell the language without OCR.
_NATIVE_SAMPLE_CHARS = 12000


def page_needs_ocr(page, stripped_text: str) -> bool:
    """Whether a PDF page (`fitz`) needs OCR, given its text already
    stripped of leading and trailing whitespace: little text and something
    drawn. The conversion (`conversion._pdf_pages_needing_ocr`) and the
    language detection (`scan_pdf`) decide with this rule.

    A page with little text and nothing drawn, neither an image nor a
    vector drawing (text converted to curves is a drawing), has nothing for
    the OCR to find: the blank back of a sheet, the "Capítulo 2" title page
    of a book. It does not count, or a whole native book would go through
    OCR because of it.

    An image drawn in less than `MIN_IMAGE_AREA_PT2` does not count either.
    The empty pages of digitized case files may have only the footer and an
    11×10 point icon, and thousands of them would go to OCR."""
    if len(stripped_text) >= MIN_AVG_CHARS_PER_PAGE:
        return False
    return _has_page_sized_image(page) or _has_visible_drawing(page)


def _is_white(color) -> bool:
    return bool(color) and all(component >= 0.95 for component in color)


def _has_visible_drawing(page) -> bool:
    """A vector drawing in which the OCR may find text: text converted to
    curves, visible on paper.

    Rectangles and straight lines do not count. Table borders, grey bars
    and white backgrounds are not letters, and letters always have curves.
    The empty form pages of digitized case files (only bars, lines and the
    footer) would go to OCR by the thousands."""
    try:
        drawings = page.get_drawings()
    except Exception:
        return True
    for drawing in drawings:
        if not any(item and item[0] == "c" for item in drawing.get("items") or ()):
            continue
        stroke, fill = drawing.get("color"), drawing.get("fill")
        if (stroke is not None and not _is_white(stroke)) or (fill is not None and not _is_white(fill)):
            return True
    return False


# 1 square inch. An icon or a seal stays far below (the one of those case
# files has 110 pt²); a scanned signature of 2 × 1 inch stays above.
MIN_IMAGE_AREA_PT2 = 72.0 * 72.0


def _has_page_sized_image(page) -> bool:
    import fitz

    if not page.get_images():
        return False
    try:
        placements = page.get_image_info()
    except Exception:
        return True
    if not placements:
        # An image fitz cannot place on the page: it counts.
        return True
    for placement in placements:
        try:
            box = fitz.Rect(placement["bbox"])
        except Exception:
            return True
        if box.is_infinite or abs(box.width * box.height) >= MIN_IMAGE_AREA_PT2:
            return True
    return False


_heif_registered = False


def register_heif() -> None:
    """Teaches Pillow to open `.heic`/`.heif` (`pi-heif`), once per
    process. Without the library, the file fails to open, like any
    corrupted image."""
    global _heif_registered
    if _heif_registered:
        return
    try:
        from pi_heif import register_heif_opener
    except ImportError:
        return
    register_heif_opener()
    _heif_registered = True


# --- plan -----------------------------------------------------------------------


def _pages_text(pages: list[int]) -> str:
    """`[1, 2, 3, 7]` → `"1-3,7"`."""
    parts: list[str] = []
    ordered = sorted(set(pages))
    start = previous = None
    for number in ordered:
        if start is None:
            start = previous = number
        elif number == previous + 1:
            previous = number
        else:
            parts.append(str(start) if start == previous else f"{start}-{previous}")
            start = previous = number
    if start is not None:
        parts.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(parts)


def _parse_pages(text: str) -> list[int]:
    pages: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            first, _, last = part.partition("-")
            pages.extend(range(int(first), int(last) + 1))
        else:
            pages.append(int(part))
    return pages


def format_plan(groups: list[tuple[list[int] | None, list[str]]]) -> str:
    """The plan as text. A single group (or one without pages) becomes just the languages."""
    if len(groups) == 1 or all(pages is None for pages, _ in groups):
        return "+".join(groups[0][1]) if groups else ""
    return "|".join(f"{_pages_text(pages or [])}:{'+'.join(models)}" for pages, models in groups)


def parse_plan(text: str | None) -> list[tuple[list[int] | None, list[str]]]:
    """`[(pages or None = all, [models])]`. Invalid text: `[]`."""
    groups: list[tuple[list[int] | None, list[str]]] = []
    for part in (text or "").split("|"):
        part = part.strip()
        if not part:
            continue
        pages: list[int] | None = None
        if ":" in part:
            pages_text, _, part = part.partition(":")
            try:
                pages = _parse_pages(pages_text)
            except ValueError:
                return []
        models = [model.strip() for model in part.split("+") if model.strip()]
        groups.append((pages, models))
    return groups


def plan_models(text: str | None) -> list[str]:
    """All the models of a plan, without repeats."""
    models: list[str] = []
    for _pages, group in parse_plan(text):
        for model in group:
            if model not in models:
                models.append(model)
    return models


def restrict_plan(text: str | None, usable: set[str]) -> tuple[str, bool]:
    """The plan with only the models in `usable`, and whether any was left
    out (the file goes back to the queue when the rest is downloaded). A
    group with no model at all stays in the plan, empty: its pages go
    without OCR for now."""
    groups = parse_plan(text)
    short = False
    kept: list[tuple[list[int] | None, list[str]]] = []
    for pages, models in groups:
        allowed = [model for model in models if model in usable]
        short = short or len(allowed) < len(models)
        kept.append((pages, allowed))
    if len(kept) == 1:
        return "+".join(kept[0][1]), short
    return "|".join(f"{_pages_text(pages or [])}:{'+'.join(models)}" for pages, models in kept), short


# --- Tesseract --------------------------------------------------------------------


_OSD_LINE = re.compile(r"^(Rotate|Script):\s*(\S+)", re.MULTILINE)


def osd_image(image) -> tuple[str | None, int] | None:
    """`(script, degrees to straighten)` from the OSD, or `None` when it
    cannot tell (blank page: "Too few characters"; Tesseract missing)."""
    try:
        import pytesseract

        output = pytesseract.image_to_osd(image, config="--psm 0", timeout=TESSERACT_TIMEOUT)
    except Exception:
        return None
    found = dict(_OSD_LINE.findall(output or ""))
    try:
        rotate = int(found.get("Rotate", "0")) % 360
    except ValueError:
        rotate = 0
    return language_detect.script_from_osd(found.get("Script")), rotate


def _word_confidence(image, model: str) -> float:
    """Mean confidence (0–100) of the words Tesseract read; 0 if it fails."""
    try:
        import pytesseract

        data = pytesseract.image_to_data(
            image, lang=model, output_type=pytesseract.Output.DICT, timeout=TESSERACT_TIMEOUT
        )
    except Exception:
        return 0.0
    confidences = []
    for text, confidence in zip(data.get("text", []), data.get("conf", [])):
        try:
            value = float(confidence)
        except (TypeError, ValueError):
            continue
        if str(text).strip() and value >= 0:
            confidences.append(value)
    return sum(confidences) / len(confidences) if confidences else 0.0


def confirm_rotation(image, degrees: int, model: str) -> int:
    """The degrees from the OSD, checked by reading the image as it is and
    rotated. The OSD gets the orientation of photos of upright paper wrong
    (it rotates 180° with low confidence) and the OCR would then store text
    upside down; the orientation in which the words come out with more
    confidence wins. With no better reading unrotated (a tie, Tesseract
    failed), the degrees from the OSD stand."""
    if not degrees:
        return 0
    as_is = _word_confidence(image, model)
    if as_is > _word_confidence(image.rotate(-degrees, expand=True, fillcolor=255), model):
        return 0
    return degrees


def ocr_sample(image, model: str) -> str:
    """The text of the sample read with `model`; `""` if Tesseract fails."""
    try:
        import pytesseract

        return pytesseract.image_to_string(image, lang=model, timeout=TESSERACT_TIMEOUT) or ""
    except Exception:
        return ""


def sample_model(script: str, present: frozenset[str]) -> str | None:
    """The model that reads the sample of a script, among the ones present
    here: the model of the script (for Latin, a Latin-script language
    already present comes first), otherwise a language of that script.
    `None`: the model of the script has to be downloaded."""
    stand_ins = [model for model in language_detect.stand_in_models(script) if model in present]
    if script == "latin" and stand_ins:
        return stand_ins[0]
    model = language_detect.script_model(script)
    if model and model in present:
        return model
    return stand_ins[0] if stand_ins else None


def _prepared(image):
    """Greyscale and at most `_MAX_SAMPLE_SIDE` pixels on a side."""
    image = image.convert("L")
    largest = max(image.size)
    if largest > _MAX_SAMPLE_SIDE:
        scale = _MAX_SAMPLE_SIDE / largest
        image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
    return image


def _render(document, number: int):
    from PIL import Image

    page = document[number - 1]
    pixmap = page.get_pixmap(dpi=SAMPLE_DPI, colorspace="gray")
    return Image.frombytes("L", (pixmap.width, pixmap.height), pixmap.samples)


def _spread(pages: list[int], count: int) -> list[int]:
    """Up to `count` pages spread out: the first, the middle one, the last."""
    if len(pages) <= count:
        return list(pages)
    step = (len(pages) - 1) / (count - 1)
    return sorted({pages[round(index * step)] for index in range(count)})


def scan_pdf(path: Path) -> tuple[list[int], int, str]:
    """`(pages that need OCR, total, sample of the native text)`."""
    import fitz

    document = fitz.open(path)
    try:
        pages: list[int] = []
        sample: list[str] = []
        size = 0
        for number, page in enumerate(document, start=1):
            text = page.get_text()
            stripped = text.strip()
            if page_needs_ocr(page, stripped):
                pages.append(number)
            elif size < _NATIVE_SAMPLE_CHARS and stripped:
                sample.append(stripped)
                size += len(stripped)
        return pages, document.page_count, "\n".join(sample)[:_NATIVE_SAMPLE_CHARS]
    finally:
        document.close()


def _probe_images(images: dict[int, object], present: frozenset[str], sample: bool = True) -> dict:
    """OSD and sample of pages already open. Returns `scripts` (page →
    script), `rotate` (page → degrees), `samples` (script → text) and
    `needs` (script models to download). `sample=False`: only OSD and
    rotation (checked with the models present), no sample."""
    scripts: dict[int, str] = {}
    rotate: dict[int, int] = {}
    for number, image in images.items():
        found = osd_image(image)
        if found is None:
            continue
        script, degrees = found
        if degrees and script is not None:
            model = sample_model(script, present)
            if model is not None:
                degrees = confirm_rotation(image, degrees, model)
        rotate[number] = degrees
        if script is not None:
            scripts[number] = script
    samples: dict[str, str] = {}
    needs: list[str] = []
    if not sample:
        return {"scripts": scripts, "rotate": rotate, "samples": samples, "needs": needs}
    for script in sorted(set(scripts.values())):
        model = sample_model(script, present)
        if model is None:
            wanted = language_detect.script_model(script)
            if wanted and wanted not in needs:
                needs.append(wanted)
            continue
        texts = []
        for number, image in images.items():
            if scripts.get(number) != script:
                continue
            if rotate.get(number):
                # The OSD tells how many degrees to rotate clockwise; PIL
                # rotates counterclockwise.
                image = image.rotate(-rotate[number], expand=True, fillcolor=255)
            texts.append(ocr_sample(image, model))
        samples[script] = "\n".join(texts)
    return {"scripts": scripts, "rotate": rotate, "samples": samples, "needs": needs}


def probe_pdf(path: Path, ocr_pages: list[int], present: frozenset[str]) -> dict:
    """OSD and sample of the scanned pages of a PDF. With different scripts
    on the sampled pages, the OSD goes through all of them (up to
    `MAX_OSD_PAGES`) and `scripts` covers each scanned page."""
    import fitz

    document = fitz.open(path)
    try:
        chosen = _spread(ocr_pages, SAMPLE_PAGES)
        images = {number: _prepared(_render(document, number)) for number in chosen}
        result = _probe_images(images, present)
        if len(set(result["scripts"].values())) > 1:
            for number in ocr_pages[:MAX_OSD_PAGES]:
                if number in result["scripts"]:
                    continue
                found = osd_image(_prepared(_render(document, number)))
                if found is not None and found[0] is not None:
                    result["scripts"][number] = found[0]
        return result
    finally:
        document.close()


def probe_image(path: Path, present: frozenset[str], sample: bool = True) -> dict:
    from PIL import Image

    register_heif()
    with Image.open(path) as image:
        image.load()
        prepared = _prepared(image)
    return _probe_images({1: prepared}, present, sample=sample)


def group_pages(ocr_pages: list[int], scripts: dict[int, str]) -> dict[str, list[int]]:
    """Each scanned page under its script; a page the OSD could not read
    takes the script of the nearest neighbour already known."""
    if not scripts:
        return {}
    known = sorted(scripts)
    groups: dict[str, list[int]] = {}
    for number in ocr_pages:
        script = scripts.get(number)
        if script is None:
            nearest = min(known, key=lambda page: (abs(page - number), page))
            script = scripts[nearest]
        groups.setdefault(script, []).append(number)
    return groups


# Native text from which the language is taken, with no sample OCR.
_NATIVE_ENOUGH_LETTERS = 200
_NATIVE_ENOUGH_CJK = 60


def native_is_enough(text: str) -> bool:
    counts = language_detect.script_counts(text)
    return sum(counts.values()) >= _NATIVE_ENOUGH_LETTERS or language_detect.cjk_count(counts) >= _NATIVE_ENOUGH_CJK


def detect_file(row: dict, source_folder: str, present: frozenset[str], osd_ready: bool) -> dict:
    """The heavy work of the detection for a PDF or an image, in a process
    of the pool (only serializable arguments; never touches the database).
    Returns texts and scripts; the language is decided by the caller.

    Keys: `ocr_pages`/`page_count` (PDF), `native` (native text),
    `scripts`, `rotate`, `samples` and `needs` (script models to download)."""
    path = Path(source_folder) / row["relative_path"]
    category = category_of_extension("." + row["extension"])
    result: dict = {
        "id": row["id"], "category": category, "ocr_pages": None, "page_count": None, "native": "",
        "scripts": {}, "rotate": {}, "samples": {}, "needs": [],
    }
    stored = bool(row.get("ocr_lang"))
    if category == PDF_CATEGORY:
        if stored:
            return result  # the plan already exists; `_process_file` counts the pages
        ocr_pages, page_count, native = scan_pdf(path)
        result.update(ocr_pages=ocr_pages, page_count=page_count, native=native)
        if not ocr_pages or native_is_enough(native) or not osd_ready:
            return result
        result.update(probe_pdf(path, ocr_pages, present))
        return result
    if not osd_ready:
        return result
    # An image with a stored plan (being redone): only the rotation, no sample.
    result.update(probe_image(path, present, sample=not stored))
    return result
