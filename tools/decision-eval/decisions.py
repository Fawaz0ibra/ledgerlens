"""Fast typed decisions behind one interface (lesson 2.6, ADR 0013).

A decision model answers a question about a text by scoring a fixed set of answers in one pass, without
generating text: which option, which level, or the probability of yes.

Only the evaluation uses this. ADR 0013 keeps decision models out of the LedgerLens pipeline until a decision
needs one: every decision it makes today (amounts, duplicates) is exact in code. If one is adopted later, this
interface is the starting point, so callers never depend on a vendor's answer format.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Choice:
    label: str  # the chosen option's key
    probabilities: dict[str, float]  # every option's key and its probability; they sum to 1
    truncated: bool  # the text was cut to fit the model, so the answer saw only part of it

    @property
    def confidence(self) -> float:
        """The probability of the chosen option."""
        return self.probabilities[self.label]


@dataclass(frozen=True)
class Score:
    value: float  # the expected level: 0 is the first level, len(levels) - 1 the last
    probabilities: dict[str, float]  # every level's text and its probability
    truncated: bool


@dataclass(frozen=True)
class YesNo:
    p_yes: float  # the probability that the answer is yes
    truncated: bool


class DecisionModel(Protocol):
    # A Protocol lists the methods a class must have; any class with them counts, without inheriting from it.
    def choice(self, text: str, question: str, options: Mapping[str, str]) -> Choice:
        """Pick one option. options maps each key to a description of when it applies."""

    def score(self, text: str, question: str, levels: Sequence[str]) -> Score:
        """Place the text on an ordered scale, lowest level first."""

    def yes_no(self, text: str, question: str, yes: str, no: str) -> YesNo:
        """The probability of yes. yes and no describe what each answer means."""


__all__ = ["Choice", "DecisionModel", "Score", "YesNo"]
