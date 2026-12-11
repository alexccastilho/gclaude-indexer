# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Search by subject in an output folder, from the source code.

    python tools/search.py "<output folder>" saneamento
    python tools/search.py "<output folder>" "segurança alimentar" --legislation-only --lexml

It is the same `gclaude_indexer.search_cli` that the `buscar.bat` of each
output folder calls; this wrapper is only for whoever runs from the repository.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gclaude_indexer.search_cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
