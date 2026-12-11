**Read this in your language:** **[Português (Brasil)](QUALITY.pt-BR.md)** · **[Español](QUALITY.es.md)** · English (you are here)

# Index quality: accuracy measured against an answer key

This document publishes the accuracy of the index GClaude Indexer produces,
measured against a hand-checked answer key, and says what each number means
and does not mean. The quality panel of the "Result" screen summarises the
**confidence** the engine declares; the number here is a different one:
**whether the piece is right**.

Updated by hand when the classifier changes.

## What was measured

- **Collection:** `demo/acervo`, entirely fictional: 72 pages, 41 pieces, 7
  files (two bound PDF volumes of an administrative process, a contract, a
  Word memo, a spreadsheet, a scanned letter as PNG and an e-mail). Thirteen
  types from the rules engine's vocabulary and seven pieces with no type.
- **Answer key:** `demo/gabarito.csv`: piece, type, date and author of every
  page.
- **Machine:** desktop with a Radeon RX 6000 (12 GB), Ollama 0.40.13 over
  Vulkan with flash attention off, Windows 11.
- **Command:** `tools/index_folder.py` followed by `tools/measure_accuracy.py`
  (the arithmetic is in `gclaude_indexer/answer_key.py`).

## Result

| Engine | Pages covered | Pieces (key / index) | Precision | Recall | F1 | Type | Date | Author | Time |
|---|---|---|---|---|---|---|---|---|---|
| Rules | 72/72 (100%) | 41 / 42 | 85.7% | 87.8% | 86.7% | 94.4% | 50.0% | 19.4% | 4 s |
| Local, `qwen3.5:9b` | 72/72 (100%) | 41 / 65 | 53.8% | 85.4% | 66.0% | 60.0% | 88.6% | 84.4% | 4 min 12 s |

**What each column means.** *Pages covered*: pages of the key that sit in
some piece of the index; no page was lost by either engine. *Piece found*:
the index has a piece in the same file sharing at least half of the pages
(Jaccard ≥ 0.5); a three-page piece returned as two plus one is a boundary
error, not an absence. *Precision*: found ÷ pieces in the index (drops when
the engine slices). *Recall*: found ÷ pieces in the key (drops when the
engine merges). *Type*, *date* and *author* are measured only among the
pieces found, so a boundary error is not charged twice; date and author only
where the key has them. Type is compared upper-cased, unaccented and exact;
author matches by surname or acronym.

## How to read it

- **The rules engine gets boundaries and types right** because the
  collection, like a real process, has most pieces with the type in the
  heading, and the rules vocabulary covers those headings. It gets **date**
  wrong (18 of 36 pieces found: it takes the first date in the text, often a
  date cited in the body rather than the piece's own) and barely finds the
  **author** (7 of 36: it only recognises a signature after markers such as
  "Atenciosamente"). Six "extra pieces" are pages where a vocabulary word
  opens a line in the middle of another piece ("PORTARIA nº 55/2026" inside
  the call for bids).
- **The local model gets date and author right** (31 of 35 and 27 of 32)
  and loses on boundaries: it mostly returns **one piece per page** (30
  extra pieces, hence 54% precision), and six long pieces (terms of
  reference, call for bids, minutes, appeal, two contracts) never reach half
  their pages in a single piece. The 60.0% **type** has three readings: 7 of
  the 14 mismatches are a more specific name of the right type ("PARECER
  JURÍDICO" for PARECER, "NFS-E" for NOTA FISCAL, "TERMO ADITIVO" for
  TERMO), which the exact comparison rejects; 4 are pieces the key leaves
  untyped and the model named ("PLANILHA", "EMAIL", "ATA DE REUNIÃO"); 3 are
  pieces with a clear type (TERMO) that the model returned without one.
- **Neither engine is "better"** in this table: each is right where the
  other is wrong.

## Profiles of the local model

The project picks one of two profiles by the graphics card. Same demo collection, with structured output:

| Profile | F1 | Pieces (41) | Time |
|---|---|---|---|
| Fastest (`qwen3.5:4b`) | 87.5% | 39 | 2 min 23 s |
| Best quality (`ornith-1.5:9b`) | 100% | 41 | 5 min 38 s |

Windows have 8 pages with an overlap of 2: of the combinations measured, an overlap of 1 was faster but split more pieces.

## What this does not say

- **Synthetic collection.** It was written with clean headings, legible
  digital text and a single good-quality scan. Real-world collections have stamps,
  skewed pages, poor OCR and types outside the vocabulary; accuracy there is
  lower, by an unknown amount.
- **One machine, one model, one run.** Another model, window size or GPU
  gives different numbers; the local model can vary with the Ollama or model version.
- **The type comparison is strict on purpose.** Accepting "PARECER
  JURÍDICO" as PARECER would lift the model's number to 80%, but hide
  that the index ships two names for one type.
- **The classifier was not tuned to the collection.**

## How to repeat

```
python tools/index_folder.py demo/acervo <folder> --engine rules
python tools/measure_accuracy.py <folder> demo/gabarito.csv --output-md acerto.md

python tools/index_folder.py demo/acervo <folder2> --engine local --model qwen3.5:9b
python tools/measure_accuracy.py <folder2> demo/gabarito.csv --output-md acerto2.md
```

CI performs the first run on every push and attaches `acerto.md` to the
workflow run; it enforces coverage (100%) only, not accuracy.
