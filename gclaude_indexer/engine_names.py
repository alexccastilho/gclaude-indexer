"""The names of the classification engines.

A base module, with no dependencies: `config` (which validates the form
field) cannot import `classification` (the cycle `classification →
windows_prep → config`), and both need the same names. The whole package
reads them from here.

The values are a stored contract: they appear in `config_json`
(`classification_engine`), in `run.engine`, in `item.engine` and in the lines
of `raw_items.jsonl`. Changing a value here leaves old projects with an
engine nobody recognizes.
"""

from __future__ import annotations

ENGINE_RULES = "rules"
ENGINE_LOCAL = "local"
# Planalto acts read by their structure (`planalto.py`), in any engine.
ENGINE_STRUCTURED = "structured"
# No longer an engine. Still valid only to import old lines of
# `raw_items.jsonl`; `project.load_project` converts a project saved with it.
ENGINE_CLAUDE_CODE = "claude_code"
# Sentinel of the form (`config.classification_engine`), resolved in
# `orchestrator`; it is never written to `item.engine`.
ENGINE_AUTOMATIC = "automatic"
