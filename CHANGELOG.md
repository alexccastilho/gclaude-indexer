# Changelog

All notable changes to this project are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows [Semantic Versioning](https://semver.org/).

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
