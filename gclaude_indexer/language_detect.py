# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Script and language of a text, in any language.

A single language for the whole project (`config.ocr_language`), guessed from
frequent Portuguese, Spanish and English words, is not enough. A collection
with a contract in German or a certificate in Russian would go through OCR in
Portuguese, and the classifier would summarize everything in Portuguese.

The two questions are answered here, with no network and no Tesseract:

- **script** (Latin, Cyrillic, Arabic, Han, kana, Hangul...), from the Unicode
  blocks of the letters: exact and free;
- **language**, from `py3langid` (BSD-3-Clause, a model of ~4.5 MB that ships
  in the package; loaded once, on the first question). The East Asian scripts
  decide on their own: with kana it is Japanese; Han without kana is Chinese;
  Hangul is Korean.

And the translation for Tesseract: the ISO code (what is shown and stored in
`file.language`) becomes the Tesseract model (`deu`, `rus`, `chi_sim`...)
through a single table (`TESSERACT_CODES`). A language with no Tesseract model
falls back to the model of its script (`script/Cyrillic`, `script/Latin`...),
which reads any language written in it.
"""

from __future__ import annotations

import bisect
import re
import threading
from collections import Counter

# --- scripts --------------------------------------------------------------------

# (start, end, script), in order. Only letters count (`str.isalpha`): digits
# and punctuation belong to every script.
_RANGES: list[tuple[int, int, str]] = sorted([
    (0x0041, 0x024F, "latin"), (0x0250, 0x02AF, "latin"), (0x1E00, 0x1EFF, "latin"),
    (0x2C60, 0x2C7F, "latin"), (0xA720, 0xA7FF, "latin"), (0xFF21, 0xFF5A, "latin"),
    (0x0370, 0x03FF, "greek"), (0x1F00, 0x1FFF, "greek"),
    (0x0400, 0x052F, "cyrillic"), (0x1C80, 0x1C8F, "cyrillic"), (0x2DE0, 0x2DFF, "cyrillic"),
    (0xA640, 0xA69F, "cyrillic"),
    (0x0530, 0x058F, "armenian"),
    (0x0590, 0x05FF, "hebrew"), (0xFB1D, 0xFB4F, "hebrew"),
    (0x0600, 0x06FF, "arabic"), (0x0750, 0x077F, "arabic"), (0x08A0, 0x08FF, "arabic"),
    (0xFB50, 0xFDFF, "arabic"), (0xFE70, 0xFEFF, "arabic"),
    (0x0700, 0x074F, "syriac"),
    (0x0780, 0x07BF, "thaana"),
    (0x0900, 0x097F, "devanagari"),
    (0x0980, 0x09FF, "bengali"),
    (0x0A00, 0x0A7F, "gurmukhi"),
    (0x0A80, 0x0AFF, "gujarati"),
    (0x0B00, 0x0B7F, "oriya"),
    (0x0B80, 0x0BFF, "tamil"),
    (0x0C00, 0x0C7F, "telugu"),
    (0x0C80, 0x0CFF, "kannada"),
    (0x0D00, 0x0D7F, "malayalam"),
    (0x0D80, 0x0DFF, "sinhala"),
    (0x0E00, 0x0E7F, "thai"),
    (0x0E80, 0x0EFF, "lao"),
    (0x0F00, 0x0FFF, "tibetan"),
    (0x1000, 0x109F, "myanmar"),
    (0x10A0, 0x10FF, "georgian"),
    (0x1100, 0x11FF, "hangul"), (0x3130, 0x318F, "hangul"), (0xA960, 0xA97F, "hangul"),
    (0xAC00, 0xD7AF, "hangul"), (0xFFA0, 0xFFDC, "hangul"),
    (0x1200, 0x139F, "ethiopic"),
    (0x13A0, 0x13FF, "cherokee"),
    (0x1400, 0x167F, "canadian_aboriginal"),
    (0x1780, 0x17FF, "khmer"),
    (0x3040, 0x309F, "kana"), (0x30A0, 0x30FF, "kana"), (0x31F0, 0x31FF, "kana"),
    (0xFF66, 0xFF9F, "kana"),
    (0x2E80, 0x2FDF, "han"), (0x3005, 0x3007, "han"), (0x3400, 0x4DBF, "han"),
    (0x4E00, 0x9FFF, "han"), (0xF900, 0xFAFF, "han"), (0x20000, 0x323AF, "han"),
])
_STARTS = [start for start, _end, _script in _RANGES]

# Scripts with no space between words: the word search (FTS5 `unicode61`)
# does not find them, so they also go to the `trigram` table (`fulltext.py`).
UNSPACED_SCRIPTS = frozenset({"han", "kana", "hangul", "thai", "lao", "khmer", "myanmar", "tibetan"})
# Scripts in which one character carries what a word carries in an alphabetic
# script: the limit of characters per page is lower (`auto_settings`).
CJK_SCRIPTS = frozenset({"han", "kana", "hangul"})


def _unspaced_ranges() -> list[tuple[int, int]]:
    """The `_RANGES` ranges of the unspaced scripts, contiguous ones merged."""
    merged: list[tuple[int, int]] = []
    for start, end, script in _RANGES:
        if script not in UNSPACED_SCRIPTS:
            continue
        if merged and merged[-1][1] + 1 >= start:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


# Character class of the unspaced scripts (`[...]` of a regular expression
# and of the SQLite `GLOB`, which read `a-b` the same way).
_UNSPACED_CLASS = "".join(f"{chr(start)}-{chr(end)}" for start, end in _unspaced_ranges())
_UNSPACED_CHAR = re.compile(f"[{_UNSPACED_CLASS}]")
# Any character of those scripts, in the SQLite `GLOB` (`fulltext.backfill_trigram`).
UNSPACED_GLOB = f"*[{_UNSPACED_CLASS}]*"
_SPACE_BETWEEN_UNSPACED = re.compile(f"(?<=[{_UNSPACED_CLASS}])[ \\t\u3000]+(?=[{_UNSPACED_CLASS}])")


def script_of(char: str) -> str | None:
    """The script of a letter, or `None` (digit, punctuation, symbol)."""
    if not char.isalpha():
        return None
    code = ord(char)
    index = bisect.bisect_right(_STARTS, code) - 1
    if index >= 0:
        start, end, script = _RANGES[index]
        if start <= code <= end:
            return script
    return None


def script_counts(text: str) -> Counter:
    """How many letters of each script the text has."""
    counts: Counter = Counter()
    for char in text:
        script = script_of(char)
        if script is not None:
            counts[script] += 1
    return counts


def dominant_script(text: str) -> str | None:
    """The script with the most letters, or `None` with no letter at all. Kana
    and Han together count as Japanese (`kana`): a Japanese text often has more
    kanji than kana, and it is still Japanese."""
    counts = script_counts(text)
    if not counts:
        return None
    if counts["kana"] and counts["kana"] * 20 >= counts["kana"] + counts["han"]:
        counts["kana"] += counts.pop("han", 0)
    return counts.most_common(1)[0][0]


def cjk_count(counts: Counter) -> int:
    """How many letters of `script_counts` belong to `CJK_SCRIPTS`."""
    return sum(counts[script] for script in CJK_SCRIPTS)


def is_unspaced(text: str) -> bool:
    """Whether most of the text is in a script with no space between words."""
    return dominant_script(text) in UNSPACED_SCRIPTS


def has_unspaced(text: str) -> bool:
    return _UNSPACED_CHAR.search(text or "") is not None


def collapse_unspaced_spaces(text: str) -> str:
    """Removes the space between two characters of an unspaced script. OCR
    (and the extraction of some PDFs) puts a space between ideograms, as in
    "东京 都", and a search for "东京都" would not find the passage."""
    return _SPACE_BETWEEN_UNSPACED.sub("", text)


# --- language -------------------------------------------------------------------

# Below this the guess of the model is noise: a signature, a stamp.
MIN_LETTERS = 40
MIN_CJK_CHARS = 12
# A language only enters the list with at least this share of the text.
_MIN_SHARE = 0.15
# The guess for a chunk below this probability is noise. A scanned timesheet
# (only times and strokes) comes out as Yoruba, Ligurian or Lingala with 0.02.
# Measured on a whole collection, every chunk with 0.5 or more is the right
# language and the exotic codes all stay below 0.3.
MIN_PROBABILITY = 0.5
_CHUNK_CHARS = 400
MAX_LANGUAGES = 3

_identifier = None
_identifier_lock = threading.Lock()
_identifier_failed = False


def _model():
    """The `py3langid` identifier, loaded once per process (~0.6 s). Without
    the library (incomplete installation), `None`: the East Asian scripts
    still decide, the rest gets no language and the project decides."""
    global _identifier, _identifier_failed
    if _identifier is not None or _identifier_failed:
        return _identifier
    with _identifier_lock:
        if _identifier is None and not _identifier_failed:
            try:
                from py3langid.langid import MODEL_FILE, LanguageIdentifier

                # An instance of our own, not the module's: its `set_languages`
                # is global state, and extraction reads pages in several threads.
                _identifier = LanguageIdentifier.from_model_file(MODEL_FILE, norm_probs=True)
            except Exception:
                _identifier_failed = True
    return _identifier


# Script of each language the model knows outside Latin: a guess that does
# not match the script of the chunk is discarded (the model sometimes calls
# a Latin paragraph full of acronyms "Mongolian").
_LANGUAGE_SCRIPT = {
    "ru": "cyrillic", "uk": "cyrillic", "bg": "cyrillic", "be": "cyrillic", "mk": "cyrillic",
    "sr": "cyrillic", "kk": "cyrillic", "ky": "cyrillic", "mn": "cyrillic", "tg": "cyrillic",
    "tt": "cyrillic", "ba": "cyrillic", "el": "greek", "grc": "greek", "ar": "arabic", "ary": "arabic",
    "arz": "arabic", "fa": "arabic", "ur": "arabic", "ps": "arabic", "ug": "arabic", "sd": "arabic",
    "he": "hebrew", "hbo": "hebrew", "yi": "hebrew", "hy": "armenian", "ka": "georgian",
    "hi": "devanagari", "mr": "devanagari", "ne": "devanagari", "sa": "devanagari", "gom": "devanagari",
    "bn": "bengali", "as": "bengali", "pa": "gurmukhi", "gu": "gujarati", "or": "oriya", "ta": "tamil",
    "te": "telugu", "kn": "kannada", "ml": "malayalam", "si": "sinhala", "th": "thai", "lo": "lao",
    "km": "khmer", "my": "myanmar", "bo": "tibetan", "dz": "tibetan", "am": "ethiopic",
    "ja": "kana", "zh": "han", "yue": "han", "wuu": "han", "ko": "hangul",
}


def _chunks(text: str) -> list[str]:
    """Chunks of ~400 characters, cut at a line end: a document with one
    paragraph in English and the rest in German has both languages."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines():
        current.append(line)
        size += len(line) + 1
        if size >= _CHUNK_CHARS:
            chunks.append("\n".join(current))
            current, size = [], 0
    if current:
        chunks.append("\n".join(current))
    return chunks


def _east_asian(counts: Counter) -> str | None:
    """Kana decides Japanese; Han without kana, Chinese; Hangul, Korean."""
    if counts["kana"] >= 3 or (counts["kana"] and counts["kana"] * 20 >= counts["han"]):
        return "ja"
    if counts["hangul"] and counts["hangul"] >= counts["han"]:
        return "ko"
    if counts["han"]:
        return "zh"
    if counts["hangul"]:
        return "ko"
    return None


def east_asian_language(text: str) -> str | None:
    """"ja", "ko" or "zh" from the script, without the `py3langid` model
    (which a pool process does not load)."""
    return _east_asian(script_counts(text))


# A chunk in which most of the "words" with a letter are a single letter.
# A form generated with a space between every character ("d e s c r e v e r")
# tells no language at all: `py3langid` answers Ligurian with 0.50.
_SPACED_LETTERS_SHARE = 0.6


def _spaced_letters(chunk: str) -> bool:
    words = [word for word in chunk.split() if any(char.isalpha() for char in word)]
    if len(words) < 10:
        return False
    single = sum(1 for word in words if len(word) == 1)
    return single / len(words) >= _SPACED_LETTERS_SHARE


def _chunk_language(chunk: str, counts: Counter) -> str | None:
    script = counts.most_common(1)[0][0]
    if script in CJK_SCRIPTS:
        return _east_asian(counts)
    if _spaced_letters(chunk):
        return None
    identifier = _model()
    if identifier is None:
        return None
    try:
        ranked = identifier.rank(chunk)
    except Exception:
        return None
    for code, score in ranked[:5]:
        expected = _LANGUAGE_SCRIPT.get(code, "latin")
        if expected == script:
            if score < MIN_PROBABILITY:
                return None
            return None if code == "zxx" else code
    return None


def detect_languages(text: str, max_languages: int = MAX_LANGUAGES) -> list[str]:
    """The languages of the text (ISO codes of `py3langid`: "pt", "de",
    "ja"...), from the most present to the least, up to `max_languages`. `[]`
    when the text is too short to tell."""
    text = text or ""
    total = script_counts(text)
    cjk = cjk_count(total)
    letters = sum(total.values())
    if letters < MIN_LETTERS and cjk < MIN_CJK_CHARS:
        return []
    weights: Counter = Counter()
    for chunk in _chunks(text):
        counts = script_counts(chunk)
        size = sum(counts.values())
        if size < 15:
            continue
        code = _chunk_language(chunk, counts)
        if code:
            weights[code] += size
    if not weights:
        # Chunks too short one by one (a list of names): the whole text.
        code = _chunk_language(text, total) if total else None
        return [code] if code else []
    whole = sum(weights.values())
    return [code for code, weight in weights.most_common() if weight / whole >= _MIN_SHARE][:max_languages]


def majority_language(texts: list[str]) -> tuple[list[str], str | None]:
    """`(languages, majority)` of several texts (the pages of a window),
    weighted by the size of each one. The majority language is the one the
    classifier uses to write the type and the summary."""
    weights: Counter = Counter()
    for text in texts:
        found = detect_languages(text, max_languages=1)
        if found:
            weights[found[0]] += max(1, sum(script_counts(text).values()))
    if not weights:
        return [], None
    ranked = [code for code, _ in weights.most_common()]
    return ranked, ranked[0]


# --- Tesseract ------------------------------------------------------------------

# ISO code (of `py3langid` and of whisper) → `tessdata_fast` model. Every
# value here is in the manifest.
TESSERACT_CODES = {
    "af": "afr", "am": "amh", "ar": "ara", "ary": "ara", "arz": "ara", "as": "asm", "az": "aze",
    "be": "bel", "bg": "bul", "bn": "ben", "bo": "bod", "br": "bre", "bs": "bos", "ca": "cat",
    "ceb": "ceb", "chr": "chr", "co": "cos", "cs": "ces", "cy": "cym", "da": "dan", "de": "deu",
    "dv": "div", "dz": "dzo", "el": "ell", "en": "eng", "eo": "epo", "es": "spa", "et": "est",
    "eu": "eus", "fa": "fas", "fi": "fin", "fil": "fil", "fo": "fao", "fr": "fra", "fy": "fry",
    "ga": "gle", "gd": "gla", "gl": "glg", "grc": "grc", "gu": "guj", "hbo": "heb", "he": "heb",
    "hi": "hin", "hr": "hrv", "ht": "hat", "hu": "hun", "hy": "hye", "id": "ind", "is": "isl",
    "it": "ita", "iu": "iku", "ja": "jpn", "jv": "jav", "jw": "jav", "ka": "kat", "kk": "kaz",
    "km": "khm", "kn": "kan", "ko": "kor", "ku": "kmr", "ky": "kir", "la": "lat", "lb": "ltz",
    "lo": "lao", "lt": "lit", "lv": "lav", "mi": "mri", "mk": "mkd", "ml": "mal", "mn": "mon",
    "mr": "mar", "ms": "msa", "mt": "mlt", "my": "mya", "ne": "nep", "nl": "nld", "nn": "nor",
    "no": "nor", "oc": "oci", "or": "ori", "pa": "pan", "pl": "pol", "ps": "pus", "pt": "por",
    "qu": "que", "ro": "ron", "ru": "rus", "sa": "san", "sd": "snd", "si": "sin", "sk": "slk",
    "sl": "slv", "sq": "sqi", "sr": "srp", "su": "sun", "sv": "swe", "sw": "swa", "syr": "syr",
    "ta": "tam", "te": "tel", "tg": "tgk", "th": "tha", "ti": "tir", "tl": "fil", "to": "ton",
    "tr": "tur", "tt": "tat", "ug": "uig", "uk": "ukr", "ur": "urd", "uz": "uzb", "vi": "vie",
    "wuu": "chi_sim", "yi": "yid", "yo": "yor", "yue": "chi_tra", "zh": "chi_sim",
}

# Script → script model of `tessdata_fast` (`script/<Name>`). Han goes to
# Simplified Chinese; Japanese has its own model (with kana).
SCRIPT_MODELS = {
    "latin": "Latin", "greek": "Greek", "cyrillic": "Cyrillic", "armenian": "Armenian",
    "hebrew": "Hebrew", "arabic": "Arabic", "syriac": "Syriac", "thaana": "Thaana",
    "devanagari": "Devanagari", "bengali": "Bengali", "gurmukhi": "Gurmukhi", "gujarati": "Gujarati",
    "oriya": "Oriya", "tamil": "Tamil", "telugu": "Telugu", "kannada": "Kannada",
    "malayalam": "Malayalam", "sinhala": "Sinhala", "thai": "Thai", "lao": "Lao", "tibetan": "Tibetan",
    "myanmar": "Myanmar", "georgian": "Georgian", "hangul": "Hangul", "ethiopic": "Ethiopic",
    "cherokee": "Cherokee", "canadian_aboriginal": "Canadian_Aboriginal", "khmer": "Khmer",
    "kana": "Japanese", "han": "HanS",
}

# Languages of each script whose model, when already present, can read a
# sample of it in place of the script model (`ocr_detection.sample_model`),
# from the preferred to the last. Each code is of a language of that script
# (`_LANGUAGE_SCRIPT`) and the model comes
# from `TESSERACT_CODES`.
_STAND_IN_LANGUAGES = {
    "latin": ("en", "pt", "es", "fr", "de", "it"),
    "cyrillic": ("ru", "uk", "bg", "sr"), "greek": ("el",), "arabic": ("ar", "fa", "ur"),
    "hebrew": ("he",), "kana": ("ja",), "han": ("zh", "yue"), "hangul": ("ko",),
    "devanagari": ("hi", "mr", "ne"), "thai": ("th",), "bengali": ("bn",), "tamil": ("ta",),
    "georgian": ("ka",), "armenian": ("hy",),
}


def stand_in_models(script: str) -> tuple[str, ...]:
    """The language models that read a sample of the script, from the
    preferred to the last (`_STAND_IN_LANGUAGES`)."""
    return tuple(dict.fromkeys(TESSERACT_CODES[code] for code in _STAND_IN_LANGUAGES.get(script, ())))


# Name the Tesseract OSD gives the script ("Script: Han") → ours.
_OSD_ALIASES = {
    "japanese": "kana", "katakana": "kana", "hiragana": "kana", "korean": "hangul", "han": "han",
    "fraktur": "latin", "canadian_aboriginal": "canadian_aboriginal",
}


def script_from_osd(name: str | None) -> str | None:
    if not name:
        return None
    key = name.strip().lower()
    key = _OSD_ALIASES.get(key, key)
    return key if key in SCRIPT_MODELS else None


def script_model(script: str | None) -> str | None:
    """The script model (`script/Latin`), or `None` for a script with no model."""
    name = SCRIPT_MODELS.get(script or "")
    return f"script/{name}" if name else None


# Frequent characters that exist in only one of the two forms of Chinese.
_SIMPLIFIED_ONLY = frozenset("这们国说时会为来个对学发经进过后实现关开门问长东书车见产业电动无应当头体机点样从么还没种话认让给号")
_TRADITIONAL_ONLY = frozenset("這們國說時會為來個對學發經進過後實現關開門問長東書車見產業電動無應當頭體機點樣從麼還沒種話認讓給號")


def chinese_models(text: str) -> list[str]:
    """`chi_sim`, `chi_tra`, or both when the text does not decide."""
    simplified = sum(1 for char in text if char in _SIMPLIFIED_ONLY)
    traditional = sum(1 for char in text if char in _TRADITIONAL_ONLY)
    if simplified >= 3 and simplified >= 2 * traditional:
        return ["chi_sim"]
    if traditional >= 3 and traditional >= 2 * simplified:
        return ["chi_tra"]
    return ["chi_sim", "chi_tra"]


def tesseract_languages(codes: list[str], text: str = "", limit: int = MAX_LANGUAGES) -> list[str]:
    """The Tesseract models for the languages `codes` (ISO), with no repeats,
    up to `limit`. A language with no model becomes the model of its script
    (or of the text's script); Chinese becomes `chi_sim`, `chi_tra` or both
    (`chinese_models`)."""
    models: list[str] = []
    for code in codes:
        if code == "zh":
            found = chinese_models(text)
        elif code in TESSERACT_CODES:
            found = [TESSERACT_CODES[code]]
        else:
            fallback = script_model(_LANGUAGE_SCRIPT.get(code) or dominant_script(text) or "latin")
            found = [fallback] if fallback else []
        for model in found:
            if model not in models:
                models.append(model)
    return models[:limit]


def model_script(model: str) -> str:
    """The script a Tesseract model reads ("rus" → Cyrillic,
    "script/HanS" → Han). What is not known counts as Latin."""
    if model.startswith("script/"):
        name = model.split("/", 1)[1]
        for script, value in SCRIPT_MODELS.items():
            if value == name or name.startswith(value):
                return script
        return "han" if name.startswith("Han") else "latin"
    if model.startswith("chi_"):
        return "han"
    code = iso_from_tesseract(model)
    return _LANGUAGE_SCRIPT.get(code or "", "latin")


def iso_from_tesseract(model: str) -> str | None:
    """The inverse of the table, for the language of an old project (`por` → `pt`)."""
    for code, value in TESSERACT_CODES.items():
        if value == model and code not in ("ary", "arz", "hbo", "jw", "nn", "tl", "wuu", "yue"):
            return code
    return None


# --- names, for the classifier ---------------------------------------------------

# The prompt of the local engine is in Portuguese on purpose
# (`engine_local._PAGE_PROMPT`); so is the language name. Outside this list
# the ISO code goes, which the model understands just the same.
_NAMES_PT = {
    "pt": "português", "en": "inglês", "es": "espanhol", "fr": "francês", "de": "alemão",
    "it": "italiano", "nl": "neerlandês", "ru": "russo", "uk": "ucraniano", "pl": "polonês",
    "cs": "tcheco", "sk": "eslovaco", "hu": "húngaro", "ro": "romeno", "bg": "búlgaro",
    "el": "grego", "tr": "turco", "ar": "árabe", "he": "hebraico", "fa": "persa", "ur": "urdu",
    "hi": "híndi", "bn": "bengali", "ja": "japonês", "zh": "chinês", "ko": "coreano", "th": "tailandês",
    "vi": "vietnamita", "id": "indonésio", "ms": "malaio", "sv": "sueco", "da": "dinamarquês",
    "no": "norueguês", "nn": "norueguês", "fi": "finlandês", "et": "estoniano", "lv": "letão",
    "lt": "lituano", "sr": "sérvio", "hr": "croata", "bs": "bósnio", "sl": "esloveno", "ca": "catalão",
    "gl": "galego", "eu": "basco", "la": "latim", "eo": "esperanto", "ga": "irlandês", "cy": "galês",
    "is": "islandês", "sq": "albanês", "mk": "macedônio", "be": "bielorrusso", "ka": "georgiano",
    "hy": "armênio", "az": "azerbaijano", "kk": "cazaque", "uz": "uzbeque", "sw": "suaíli",
    "af": "africâner", "ta": "tâmil", "te": "telugo", "mr": "marati", "ne": "nepalês", "km": "khmer",
    "my": "birmanês", "lo": "laosiano", "tl": "filipino", "am": "amárico",
}


def language_name(code: str) -> str:
    """"alemão (de)": the name in Portuguese and the code."""
    name = _NAMES_PT.get(code)
    return f"{name} ({code})" if name else code
