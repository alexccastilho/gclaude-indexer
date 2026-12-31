**Read this in your language:** **[Português (Brasil)](docs/README.pt-BR.md)** · **[Español](docs/README.es.md)** · English (you are here)

# GClaude Indexer

[![Checks](https://github.com/alexccastilho/gclaude-indexer/actions/workflows/checks.yml/badge.svg)](https://github.com/alexccastilho/gclaude-indexer/actions/workflows/checks.yml) [![CodeQL](https://github.com/alexccastilho/gclaude-indexer/actions/workflows/codeql.yml/badge.svg)](https://github.com/alexccastilho/gclaude-indexer/actions/workflows/codeql.yml)

GClaude Indexer reads a folder full of documents on your Windows PC (PDFs, scans, Word, Excel, e-mails) and builds a small index of everything in it: what each item is, its date, who it is from and which page it is on. You give Claude only that index. The reading happens on your computer and nothing leaves it, unless you turn on one of the cloud engines, which are optional.

![GClaude Indexer in use](docs/media/demo-en.gif)

*A short tour: a new project, the steps running, the result, the command palette (Ctrl+K) taking you to the search, the Cloud screen and the dark Studio theme.*

## Three people who use it

**A lawyer with a 3,000-page case file.** She asks Claude "when was the expert report filed?". Claude looks in the index, finds the item, the sheet and the file, and opens only that document. Without the index, she would have to send all 3,000 pages, and Claude does not accept that much at once.

**A clerk who handles administrative proceedings.** The folder grows every week. He opens the program, sees the notice "14 new, 3 changed, 1 removed", confirms, and only that part is reread. The index stays current and the old conversations with Claude remain valid, unless a document was added to or removed from the middle of the case file and changed the numbering of the sheets after it.

**An office with three collections.** Contracts, minutes and correspondence live in separate projects. On the Sets screen, the three become a single package, and one Claude Project answers "which collection has the 2019 amendment?" and goes straight to the right file.

## What you get

A few small text files in the output folder you chose:

- `index.md`: the summary, with one index per group of documents beside it (`index-<grupo>.md`). Each item with type, date, author, file and page.
- `timeline.md`: the items in date order.
- `normas-citadas.md`: the laws and other acts cited in the collection, with a link to the text of each one.
- `review.md`: what was read, what failed and what was removed from the folder.
- `project_instructions.md`: the instructions ready to paste into the Claude Project, the area of claude.ai that keeps instructions and files for every conversation about one subject.
- `buscar.bat`: the topic search for whoever uses Claude Code, the version of Claude that runs in a command window on your computer and reads files straight from disk.

And a `.zip` package with the index files, measured before you download: the program shows how many tokens the package will take in the Project and warns when a file would be too large. A token is Claude's unit of text: three or four letters, on average.

![Projects screen](docs/media/projects-en.png)

*Projects: every collection this computer knows.*

![New project form](docs/media/new-en.png)

*New project: usually the name and the source folder are enough. The output folder is suggested next to the source (`<source>-AI`), and the slicing, windows and OCR settings are chosen by the program after the scan.*

![Run screen](docs/media/run-en.png)

*Run: the steps with progress, the log in plain language and the CPU, memory and graphics card sensors.*

![Result screen](docs/media/result-en.png)

*Result: quality score, pending items, a preview of each file and the package for Claude with the token budget.*

![Search screen](docs/media/search-en.png)

*Search the collection: the term, the file, the page and the excerpt; the LexML query is optional.*

![Sets screen](docs/media/sets-en.png)

*Sets: several collections in a single Claude Project.*

![Cloud screen](docs/media/cloud-en.png)

*Cloud, optional: the scores of each model, the step-by-step guide to get each key and a test of the key when you save it.*

![Manual screen](docs/media/manual-en.png)

*Manual: every screen and every option explained inside the program.*

## What it reads

Besides PDFs, scans, Word, Excel and e-mails, it reads the newer Office variants, OpenDocument (`.odt`, `.ods`, `.odp`), RTF, old `.xls`, books and paged formats (EPUB, MOBI, FB2, XPS, SVG, CBZ), photos in HEIC and JPEG 2000, subtitles, mailboxes (MBOX and Outlook PST and OST), DXF drawings and documents signed under ICP-Brasil (`.p7s` and `.p7m`, with the signer and the date). Old formats (`.doc`, `.ppt`, `.wpd`, `.wps`, `.pub`, `.vsd` and others) go through LibreOffice, and audio and video are transcribed on your computer. Audio and video are opt-in: they come unchecked in New project.

Compressed files (`.zip`, `.rar` and the like) are never opened, and Google Docs shortcuts (`.gdoc`, `.gsheet` and the like) are ignored with a notice, because they are only a link to the cloud: export them to DOCX, XLSX or PDF. Everything the program leaves out is listed with the reason.

The language of each document is detected one by one, whatever it is, and the type and the summary of each item are written in the document's own language. The program does not need internet for any of this, with one exception: the optional components. Legacy formats (LibreOffice), audio and video transcription (FFmpeg and whisper.cpp) and extra OCR languages are not in the installer. The program downloads each one once, the first time a document needs it, from a pinned list with the SHA-256 of every file. Without internet, those documents are skipped with a clear reason and go back to the queue when the component arrives; everything else keeps working. HEIC photos depend on a video codec (HEVC) that is under patents in some countries; see [SECURITY.md](SECURITY.md).

## What you need to have

- Windows 10 or 11.
- A few gigabytes of free disk.
- Nothing to install beforehand. The installer brings Python, the OCR (Tesseract and Ghostscript, which read scanned pages), Ollama, the program that runs the local model, and the model itself; what is optional, it shows in a list before downloading. The internet is used only then, and later for the optional components described above.
- A graphics card with 6 GB or more makes the local model much faster. Without a card, it runs slowly in ordinary memory, and the rules engine does the job in seconds.
- The minimum and the recommended computer, item by item, are in [Minimum and recommended hardware](docs/TECHNICAL.md#minimum-and-recommended-hardware).

The program classifies the items in three ways. The rules engine recognizes each item by patterns in the text, such as the titles of the items, and finishes in seconds. The local model is an artificial intelligence program that reads each passage, gets the date and the author right more often, and takes longer. The cloud engine uses a larger model on another computer (Google Colab, Kaggle, Gemini, OpenRouter or NVIDIA), with your own key: it is meant for large collections and for computers without a graphics card, when the text may leave the machine. The default option, Automatic, uses the local model when the computer can handle it and the rules when it cannot; it never chooses the cloud.

To install, download `GClaude-Indexer-Setup-0.2.0.exe` from the [latest release](https://github.com/alexccastilho/gclaude-indexer/releases/latest) and double-click it. Windows will show a SmartScreen warning, because the installer has no paid digital signature: click "More info" and then "Run anyway". On the Dependencies page, the installer lists what it will download and install alongside; leave everything checked. The largest items are the two local models (fastest and best quality), about 10 GB together, downloaded once only. The CPU temperature reader item asks for Windows administrator permission; you can accept. When it finishes, the program opens a page in your browser, at `http://127.0.0.1:8000`, and the desktop shortcut does the same the next times. To update, install the new version on top; your projects stay where they are. To uninstall, use Settings > Apps: it asks what to remove and never deletes your projects.

Whoever cannot install programs on the machine, or wants to run from the source code, has the full path in [docs/TECHNICAL.md](docs/TECHNICAL.md).

## Ten minutes to try it

You do not need a collection of your own. The repository's `demo/acervo` folder is a small, entirely made-up collection: 72 pages and 41 items, with two volumes of a case file in PDF, a contract, a memo in Word, a spreadsheet, a scanned letter and an e-mail. The file `demo/gabarito.csv` says what each page is. The installer does not bring that folder: on the project's GitHub page, click the green **Code** button, then **Download ZIP**, and unpack the file into a folder of yours.

1. Open the program and click **New project**. Give it a name and point the source folder at `demo/acervo`. Under **Included extensions**, leave the categories as they come (all checked, audio and video unchecked). Click **Create project**.
2. On the Run screen, click **Run everything up to classification**. With the rules engine it takes seconds; with the local model, a few minutes.
3. When it finishes, click **Import and generate reports** and open the **Result** screen.
4. Click **Download package (.zip)**. In claude.ai, create a Project, paste the whole content of `project_instructions.md` into the instructions field and upload the other files as project knowledge. The `.zip` brings a step-by-step guide with these steps.
5. Ask Claude: "what is the contract amount and who signed it?". It finds the item in the index and asks for the original file only if it needs the exact text.

On every screen, the **Help** button summarizes the screen and the **?** next to each field explains the field.

## How accurate it is

The index is measured against the demo collection's answer key, and an automatic check on GitHub repeats the rules engine's measurement at every code change. In the last measurements, no page was lost with either engine. The rules engine found 36 of the 41 items in 4 seconds and got the type right for 94% of them, but the date for only half of them and the author for only one in five. With the local model, the Best quality profile (`ornith-1.5:9b`) found all 41 items with the right limits in 5 and a half minutes; the Fastest profile (`qwen3.5:4b`) reached 87.5% F1 in 2 and a half minutes. On a real 83-page case file with 16 documents, Best quality found the start of 15 of them.

What that means in practice: every page of the collection is in the index, even when the type or the date come out wrong, and Claude checks the text in the original document before answering; that is what the instructions tell it to do. The full numbers, what each one means and what they do not say are in [docs/QUALITY.md](docs/QUALITY.md).

## Privacy

- Unless you turn on a cloud engine, the documents are read, go through OCR and are classified only on your computer, and no document, page or file name is sent over the network. The local model talks only to the Ollama on the same machine.
- The cloud engines (Google Colab, Kaggle, Gemini, OpenRouter and Nemotron) are optional and off by default. With one of them, the text of the project's pages is sent to the service you chose, with your own key, and only after you tick the authorization in that project. Automatic mode never chooses the cloud. Kaggle allows only personal, non-commercial use. The free versions of Gemini and Nemotron may use the texts to improve their products, so they are not for confidential documents or personal data. The scores of each model are in [docs/QUALITY.md](docs/QUALITY.md).
- The language of each document is detected on your computer. When a document needs an OCR language or script model this computer does not have yet, the program downloads only that model, on demand, from a pinned list with the SHA-256 of every file (a file that does not match is refused); the request carries the name of the model, never document content. Without internet, the document is read with what is already here and redone once the model arrives. The same goes for the other optional components (LibreOffice for old formats, FFmpeg and whisper.cpp for audio and video): they come only from a pinned list with SHA-256, and a document that needs one that is missing is skipped with the reason.
- The program listens only on your own machine (`127.0.0.1`) and accepts requests only from its own screens: a website open in the browser cannot give it orders.
- The source folder is never changed. Everything the program produces goes to the output folder.
- The project database (`project.db`) holds the text of the pages. If the collection has personal data, protect the output folder as you would protect the documents, including on Google Drive.
- Content reaches Claude only when you send it: when you upload the index files to a Project, or when you send a document. The only query that carries anything you typed is the LexML search, which sends only the term: on the screen, only with the box checked; in `buscar.bat`, also when no act in the collection cites the term. The other network use is the one-time download of the optional components (LibreOffice, FFmpeg, whisper.cpp, OCR data), pinned by SHA-256, which sends nothing from your documents.

## Several collections in one Project

Each project is one collection. When the question spans several ("what do we have on supplier X in contracts and in minutes?"), the **Sets** screen joins two or more projects into a single package. Each collection gets a short alias, each file carries the alias in its name, and a single `project_instructions.md` tells Claude which collection to look in for each thing. The **Write to the folder** button does the same for Claude Code, with a `CLAUDE.md` that points to each collection. A collection whose folder is not reachable on this computer stays out, with the reason on screen, and comes back on its own when the folder returns.

## Legislation and search

Pages of laws, decrees and ordinances saved from the Planalto site are recognized by the page's own structure, with no model. Each norm cited in the collection becomes a line in `normas-citadas.md`, with the number, the date, the summary, where it appears and a link to the text on LexML, the Senate's legislation portal. Claude does not need the text of the law inside the Project: it opens the link when it needs it.

The **Search the collection** screen looks for a word or phrase in the text of every page and shows the file, the page and the excerpt. An optional box also queries LexML to list the norms that deal with the topic. Whoever uses Claude Code has the same search on the command line, through the `buscar.bat` that sits in the output folder.

## As a team

Put the output folder on Google Drive or on a network folder, and any computer with access opens the same project. On the Projects screen, point the **Shared catalog** at a Drive folder and every computer sees the same list. An open project is locked to that computer; the other one is told. When switching computers, close the program on the first one and wait for Drive to finish syncing before opening on the second.

## Manual and help

The **Manual** menu, at the top of any screen, covers every screen and every option, what is faster and what gives more quality, how to use the results with Claude and with Claude Code, team use and common problems. It is in Portuguese, English and Spanish.

For whoever installs and maintains: [docs/TECHNICAL.md](docs/TECHNICAL.md) has the requirements in detail, the installation without the installer, what each output file contains, the variables the installer writes for Ollama and the troubleshooting. What changed in each version is in [CHANGELOG.md](CHANGELOG.md). To contribute, read [CONTRIBUTING.md](CONTRIBUTING.md); to report a security flaw, [SECURITY.md](SECURITY.md).

## License

The code of GClaude Indexer is licensed under the **MIT License**; see [LICENSE](LICENSE). There is no warranty of any kind.

Some of the libraries it uses have licenses of their own, which MIT does not replace. Two of them matter to whoever redistributes the program together with its libraries, or offers it over a network: **PyMuPDF** (AGPL-3.0 or a commercial license from Artifex) and **extract-msg** (GPL-3.0). In that case, their terms apply to the whole. The installer downloads both from PyPI; this repository contains neither.
