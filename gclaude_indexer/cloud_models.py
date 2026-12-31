# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The models and graphics cards the cloud engines offer.

A base module: only names and measured settings, no network. The settings of
Colab were measured on a little over 2,000 pages (servers sharing the card, requests at a
time); more than that made the card run out of memory or did not go faster.
"""

from __future__ import annotations

from dataclasses import dataclass

from .engine_names import ENGINE_COLAB, ENGINE_GEMINI, ENGINE_KAGGLE, ENGINE_NVIDIA, ENGINE_OPENROUTER

AUTOMATIC = "automatic"

# Only the Gemini models whose free quota is large enough for a collection
# (500 requests a day); the other free ones stop at 20 a day.
CLOUD_MODELS: dict[str, tuple[str, ...]] = {
    ENGINE_COLAB: ("ornith-1.5:9b", "muse-glimmer-1.5:30b", "ornith-1.5:35b"),
    ENGINE_GEMINI: ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite"),
    ENGINE_KAGGLE: ("ornith-1.5:9b", "muse-glimmer-1.5:30b", "ornith-1.5:35b"),
    ENGINE_OPENROUTER: ("z-ai/glm-5.3:free",),
    ENGINE_NVIDIA: ("nvidia/nemotron-3-ultra-550b-a55b",),
}

CARD_L4, CARD_A100, CARD_G4 = "L4", "A100", "G4"
COLAB_CARDS = (CARD_A100, CARD_L4, CARD_G4)


@dataclass(frozen=True)
class CardLayout:
    """How many Ollama servers run and how many requests at a time over all
    of them. `one_card_each`: a server per card, instead of all of them on
    the same one (or one model spread over the cards)."""

    servers: int
    workers: int
    one_card_each: bool = False


# A pair that is not here does not fit the card (the 35B needs 23 GB, all
# the L4 has). The G4 was never available to be measured: its numbers are the
# ones of the A100, which has less than half of its memory.
COLAB_LAYOUTS: dict[tuple[str, str], CardLayout] = {
    (CARD_L4, "ornith-1.5:9b"): CardLayout(2, 10),
    (CARD_L4, "muse-glimmer-1.5:30b"): CardLayout(1, 2),
    (CARD_A100, "ornith-1.5:9b"): CardLayout(3, 15),
    (CARD_A100, "muse-glimmer-1.5:30b"): CardLayout(1, 6),
    (CARD_A100, "ornith-1.5:35b"): CardLayout(1, 8),
    (CARD_G4, "ornith-1.5:9b"): CardLayout(3, 15),
    (CARD_G4, "muse-glimmer-1.5:30b"): CardLayout(1, 6),
    (CARD_G4, "ornith-1.5:35b"): CardLayout(1, 8),
}

# Kaggle gives two T4 of 16 GB: the small model runs once on each, the large
# ones only fit spread over both.
KAGGLE_LAYOUTS: dict[str, CardLayout] = {
    "ornith-1.5:9b": CardLayout(2, 6, one_card_each=True),
    "muse-glimmer-1.5:30b": CardLayout(1, 2),
    "ornith-1.5:35b": CardLayout(1, 2),
}


def cloud_model(engine: str, chosen: str) -> str:
    """The model of a run: the chosen one, or the engine's first when the
    project leaves it automatic or names a model of another engine."""
    models = CLOUD_MODELS[engine]
    return chosen if chosen in models else models[0]


def fits_card(card: str, model: str) -> bool:
    return (card, model) in COLAB_LAYOUTS
