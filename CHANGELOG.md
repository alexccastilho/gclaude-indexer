# Changelog

All notable changes to this project are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows [Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-31

### Added

- **Cloud engines, optional and off by default.** Google Colab (Ornith 9B, Muse 30B or Ornith 35B on an A100, L4 or G4), Kaggle (experimental, not yet measured; the same models, about 30 free hours a week, personal use only), Gemini with the free AI Studio key, the free GLM 5.3 of OpenRouter, and Nemotron 3 Ultra with an NVIDIA key. For large collections and for computers without a graphics card. Automatic mode never chooses them, and each project needs its own authorization.
- **Cloud screen**, with the step-by-step guide to get each key, a test of the key when saving it and the table of scores.

### Changed

- **The local model is chosen by the graphics card**: `ornith-1.5:9b` with 8 GB or more, `qwen3.5:4b` otherwise. The form no longer offers other models; a project saved with one keeps it.

## [0.1.4] - 2026-12-18

### Fixed

- **The instructions for Claude say where the items are.** The generated `CLAUDE.md` and `project_instructions.md` told Claude to look for items in `index.md`, which only lists the groups; they now point to each group's `index-<group>.md`.
- **The rule about the original file states its exception.** In a large document read in parts, amounts and dates may come from the part's text, with the notice "extracted text, not checked"; tables still only once checked in the original. To get the new texts, generate the reports again and paste `project_instructions.md` into the Project.

## [0.1.3] - 2026-12-15

### Added

- The log lists, in every scan, the files that were ignored, with the reason and the full path (up to 500 for each reason).
- The "Scan" step on the Run screen shows how many files were ignored for each reason.

### Fixed

- Installer: on a Windows account whose name has spaces, the steps that need administrator failed without running. The CPU sensor reader was never installed, and neither was what else depended on those steps (the OCR language in `Program Files` and the fallback installation of Ghostscript). Installing this version on top fixes it.
- With the sensor reader missing, the Run screen says it is not installed, instead of asking for a click that could not help.
- The scan's summary counts the files ignored by earlier scans as ignored, no longer as unchanged.

## [0.1.2] - 2026-12-14

### Fixed

- Word, PowerPoint and Visio files in the old formats (`.doc`, `.ppt`, `.vsd`) signed as `.p7m` are now read, when LibreOffice is installed. A `.p7m` already skipped by an earlier version only comes back when the file changes.
- An instructions file whose generated block lost its end mark is copied to `.bak` before being written again, and deleting the project leaves that file as it is.
- A local model that is already downloaded no longer counts as missing disk space.
- When the language detection of the scanned files gives up, the project log says how many files were left without it.
- A cleanup that failed because a file was in use is finished later, instead of leaving old items in the import.
- When moving the project folder fails half way, the log lists the items left in both places.
- A project folder that was moved or went away is no longer created again holding only the lock file.
- A project no longer stays marked as busy when an operation cannot start.
- "N. A.", with a space, is read as "not available", and laws without a date are no longer merged when their summaries differ.
- Installer: the silent installation of Ghostscript waits for the installer to finish.
- Uninstaller: only removes the Ollama settings that still hold the value the installer wrote.

## [0.1.1] - 2026-12-11

### Fixed

- Error messages about files that could not be read now appear in the language of the interface, including those recorded by earlier runs.
- The help of the search command, `buscar.bat` and the "project not found" and "set not found" messages come out in Portuguese, English or Spanish, no longer only in Portuguese.

## [0.1.0] - 2026-12-10

First release. While the major version is zero, anything may change between versions.

### Added

- Indexing of a folder of documents, all on the computer: an index, a timeline, instructions for a Claude Project and the whole text in parts.
- Reading of PDF, Office and OpenDocument files, RTF, e-mail and Outlook mailboxes, books, images, HEIC photos, DXF drawings and documents signed under ICP-Brasil; audio and video by local transcription.
- OCR of scanned pages, with the language picked for each collection.
- Two classification engines: deterministic rules and a local model through Ollama, in two profiles.
- Incremental update of a collection, full-text search, sets of projects and a project list that follows Google Drive.
- Login with a single account; the server only listens on the computer itself.
- Interface and manual in Portuguese, English and Spanish.
- Windows installer and uninstaller.
