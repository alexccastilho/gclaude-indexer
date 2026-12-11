# `tools/`: operations the product does not offer

Maintenance scripts, run by hand against the output folder of a project
that is already indexed. They are not part of the application: the installer
does not ship them and the interface does not call them.

A script only comes in here when it solves something the interface does not,
and leaves when the interface starts solving it.

The options also have a Portuguese spelling (`--aplicar`, `--motor`,
`--saida-md` and others), an alias of the English one.

## `requeue_failed_windows.py`

Returns to `status = 'pending'` only the windows that recorded a failure in a
run of step 6, so that a new classification tries only those again, without
reindexing the whole collection.

It exists because the only window state transition in the code is
`pending -> done`, and the incremental update reacts to changes in the
*source files*: with the PDFs intact, it invalidates nothing.

```
python tools/requeue_failed_windows.py "<output folder>"
python tools/requeue_failed_windows.py "<output folder>" --apply
```

Without `--apply` it writes nothing: it lists what it would do and stops.
With `--apply`, it copies `project.db` and `raw_items.jsonl` with the suffix
`.bak-<date>` before touching either of them. `--since YYYY-MM-DD` only
considers failures recorded from that date on. The output folder is the one
of the project (by default `<source>-AI`, next to the source folder).

After running it, run step 6 in the interface and let the import and the
reports run afterwards. Otherwise the index keeps showing the old result.

Two deliberate refusals:

- **a window that no longer exists** is not reopened: a later update may have
  discarded it, and bringing it back would create a position the current
  collection does not have;
- **a rejection that repeating does not solve** does not count as a failure.
  From `window_rejection`, only the case in which the model left pages
  unanswered comes in; a reference the collection does not recognise will
  still not be recognised on the second attempt.

## `index_folder.py`

Indexes a folder from start to finish without the interface: the five steps
in the order of `pipeline.STEP_ORDER` and through the same chain
(`pipeline.run_step`, which writes one row per step in the `run` table of
`project.db`), the import of the pieces and the artifacts (`index.md` and one
`index-<group>.md` per group). It writes next to `project.db` a
`run_info.json` with engine, model, version, machine, start, duration, and the
number of windows and of pieces.

```
python tools/index_folder.py demo/acervo <output folder> --engine rules
python tools/index_folder.py demo/acervo <output folder> --engine local --model qwen3.5:9b
```

It exists because CI has to index the demo collection on a machine with
nobody in front of it, and because the accuracy measurement has to know which
engine and model made the index. It does not touch `projects.json`: the
project does not show up in the interface. The file types are fixed at PDF,
Word, Excel, images and e-mail, which is what the demo collection has. Window,
overlap and OCR language are not settings of the application
(they are chosen after the scan); the script uses the default (16 pages,
overlap 2) or the values given in `--window` and `--overlap`, so that the
measurement can be repeated. `--language` (`pt`, `en`, `es`) is the language
of the texts of the index and of the log.

## `measure_accuracy.py`

Compares the `project.db` of an output folder with an answer key in CSV
(format of `demo/gabarito.csv`) and writes the report in Markdown: page
coverage, pieces found (precision, recall, F1) and, among the ones found,
accuracy of type, date and author, per group and in total, with the list of
the divergences. The computation is in `gclaude_indexer/answer_key.py`.

```
python tools/measure_accuracy.py <output folder> demo/gabarito.csv --output-md accuracy.md
python tools/measure_accuracy.py <output folder> demo/gabarito.csv --require-coverage 1.0
```

`--require-coverage` makes the script exit with code 1 when the page coverage
is below the value; it is what CI demands of the demo collection. The type
accuracy is not demanded: it is published in `docs/QUALITY.md`. `--machine`
sets the text of the Machine column of the report.

## `search.py`

Search by subject in the output folder of a project, with the output in
Markdown. It is the same `gclaude_indexer.search_cli` that the `buscar.bat`
written in each output folder calls; this wrapper is for whoever runs from the
repository.

```
python tools/search.py "<output folder>" saneamento
python tools/search.py "<output folder>" "segurança alimentar" --legislation-only --limit 30
python tools/search.py "<output folder>" saneamento --lexml
```

It uses the full-text search of the project (FTS5, the same as the "Search the
collection" screen). For each excerpt: file, locator (sheet, page or article),
group, path and the excerpt with the term in bold; for a page of a norm, the
link of the norm. `--group` limits the search to one group. With no norm of
the collection citing the term, or with `--lexml`, it also queries LexML and
lists the federal norms found as "outside the collection". Since the end of
2026 LexML answers programs with the security check of the Senate: in that
case the output says so and gives the link to open in the browser.

The `buscar.bat` of the output folders and the instructions written there
keep the Portuguese spellings (`--grupo`, `--so-legislacao`, `--limite`,
`--idioma`), which this command accepts as well.

## `generate_tessdata_manifest.py`

Generates `gclaude_indexer/manifests/tessdata_fast.json`, the manifest of all
the languages and scripts (`script/<Script>`) of `tessdata_fast` at the pinned
commit, which the component manager (`gclaude_indexer/components.py`) uses to
download the OCR language that is missing. It is the only place that reaches
the network for this: it downloads each file, checks the size and the git
SHA-1 against the tree of the commit and writes the SHA-256. It refuses the
result if `por`, `eng`, `spa` or `osd` change their hash.

```
python tools/generate_tessdata_manifest.py
```

It downloads about 700 MB (nothing stays on disk besides the manifest and the
progress, which stays in the temporary folder and allows resuming; `--progress`
names another file and `--parallel` sets the number of simultaneous
downloads). It only has to run again if the pinned commit changes.
