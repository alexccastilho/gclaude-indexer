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

## Cloud models (30 December 2026)

Same collection and answer key, 16-page windows with an overlap of 2 (6 windows). Every model covered 72 of 72 pages.

In every column, 10 is the best result and 0 is the worst. The reason for each score is below it.

| Model | Final score | Quality | Speed | Cost | Reliability | Privacy |
|---|---|---|---|---|---|---|
| Gemini 3.1 Flash-Lite | **8.1** | **8.6** 41 of 41 pieces; type 66%, date 85%, author 80% | **7.4** 12 min (estimate) | **10** free | **10** no failure | **2** the provider may use the texts |
| Nemotron 3 Ultra | **8.0** | **8.9** 41 of 41 pieces; type 61%, date 100%, author 90% | **7.0** 13 min (estimate) | **10** free | **8.6** 2 failures in 14 requests, repeated with success | **2** the provider may use the texts |
| Ornith 35B, Colab A100 | **7.8** | **8.7** 41 of 41 pieces; type 51%, date 100%, author 95% | **5.5** 21 min (estimate) | **7.1** 3.3 units | **10** no failure | **7** temporary machine in your account |
| Ornith 9B, Colab A100 | **7.8** | **7.8** 40 of 41 pieces; type 43%, date 80%, author 78% | **6.8** 14 min | **8.0** 2.2 units | **10** no failure | **7** temporary machine in your account |
| Gemini 3.5 Flash-Lite | **7.7** | **8.6** 41 of 41 pieces; type 68%, date 81%, author 83% | **7.4** 12 min (estimate) | **10** free | **7.1** 5 failures in 17 requests, repeated with success | **2** the provider may use the texts |
| Muse 30B, Colab A100 | **7.7** | **8.6** 41 of 41 pieces; type 66%, date 88%, author 82% | **5.3** 22 min | **6.9** 3.5 units | **10** no failure | **7** temporary machine in your account |
| Ornith 9B, Colab L4 | **7.0** | **7.8** 40 of 41 pieces; type 43%, date 80%, author 78% | **2.8** 49 min | **8.0** 2.2 units | **10** no failure | **7** temporary machine in your account |
| Muse 30B, Colab L4 | **6.9** | **8.6** 41 of 41 pieces; type 66%, date 88%, author 82% | **1.4** 76 min | **7.0** 3.5 units | **10** no failure | **7** temporary machine in your account |
| Qwen 4B, PC with a 6 GB card | **6.5** | **6.7** 34 of 41 pieces; type 47%, date 65%, author 56% | **0** 123 min | **10** free | **10** no failure | **10** nothing leaves the PC |
| GLM 5.3, OpenRouter | **6.0** | **8.4** 41 of 41 pieces; type 52%, date 87%, author 86% | **0** 4 days: only 50 free requests a day | **10** free | **3.5** 22 failures in 34 requests, repeated with success | **4** goes through two companies, which state they do not train on the texts |

- **Final score**: average of the other five: quality counts 45%, speed 20%, cost 15%, reliability 10% and privacy 10%.
- **Quality**: how much the index got right on the demo collection, checked against an answer key of 41 pieces. 10 is everything right. The type only counts when identical to the key: "legal opinion" instead of "opinion" is an error. A difference of up to half a point is a tie.
- **Speed**: time to classify a little over 2,000 pages, machine preparation included. 10 is up to 5 minutes; 0 is 2 hours or more.
- **Cost**: 10 spends nothing. On Colab, the score falls with the computing units spent on those pages.
- **Reliability**: 10 means no failure; the lower the score, the more requests the service refused at the first attempt. The program repeats the request by itself, and no page was lost.
- **Privacy**: 10 is nothing leaving the computer; 7 is the text going to a temporary machine of your own account; 4 is the text going through companies that state they do not train on it; 2 is the provider being allowed to use the texts to improve its products.

The formulas: quality = 10 × (0.4 × F1 + 0.2 × type + 0.2 × date + 0.2 × author); speed on a log scale between 5 and 120 min; cost = 10 − 2 × units per thousand pages; reliability = 10 × requests answered ÷ requests sent.

What to keep in mind:

- The collection has 41 pieces, so one piece is worth about 2.4 points of F1. Quality scores from 8.6 to 8.9 are a tie.
- The Gemini and Nemotron speeds are projections (about 12 and 13 min) from the demo run and the request limits, not a run of that size. The Colab ones and the 123 min of Qwen 4B come from complete runs of a little over 2,000 pages: 14 min for Ornith 9B and 22 for Muse on the A100; 49 and 76 min on the L4. The 21 min of Ornith 35B are projected from part of a run.
- The local Ornith 9B was not timed in this round. The G4 was never available on Colab, so it has no measurement. Neither has Kaggle yet: it does not let a recently created account run notebooks. Still to be confirmed there: a complete reading, and whether Muse 30B and Ornith 35B fit. Ornith 35B does not fit the L4.
- For confidential documents, the choice is the local model, or Colab if the rules of your work allow it.
- The free GLM 5.3 was measured on 31 December 2026, in two runs of the demo (quality 8.3 and 8.4). The free server was full in 22 of the 34 requests; the program waits and repeats, and those refusals did not spend the day's quota. The demo took 1 min 44 s and 2 min 55 s.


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
