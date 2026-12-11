# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Visual theme, selectable when accessing the system and
persisted in a cookie — no account or database needed.

Four options: two light (`light`, `sepia`) and two dark (`dark`,
`high_contrast`). Each is just a set of `--color-*` tokens in `style.css`;
no layout rule depends on the chosen theme.

The four codes are in English, although they are enum-like values
shared with `style.css` (`html[data-theme="..."]` selectors) and the i18n
keys (`theme.light`, `theme.dark`, ...). The "purely internal token" reading
is the wrong call for a project whose explicit goal is an English codebase
for outside contributors: this module's own first line is exactly the kind
of thing an outside contributor reads first. No stored state depends on the
old values: `valid_theme()` falls back to `DEFAULT_THEME` for anything
unrecognized, so an old `theme` cookie with `"claro"` just resets to the
default — nothing errors.
"""

from __future__ import annotations

# "studio" (warm neutrals, one teal accent) is the palette the
# workspace layout was designed with; it is the default for whoever never
# chose a theme. A theme someone chose stays.
DEFAULT_THEME = "studio"
AVAILABLE_THEMES: tuple[str, ...] = (
    "studio", "studio_dark",
    "light", "dark", "sepia", "high_contrast",
    # Themes with more depth and motion (see `motion.css`).
    "aurora", "toga", "graphite", "ocean",
    # Glass and an iOS/macOS look, each as a light/dark pair like
    # Studio. Appended at the end so the older positions stay put.
    "glass", "glass_dark", "apple", "apple_dark",
    # Light and translucent, GNOME/libadwaita style.
    "aqua",
)
THEME_COOKIE_NAME = "theme"


def valid_theme(theme: str | None) -> str:
    return theme if theme in AVAILABLE_THEMES else DEFAULT_THEME
