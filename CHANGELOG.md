# Changelog

All notable changes to this project are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows [Semantic Versioning](https://semver.org/).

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
