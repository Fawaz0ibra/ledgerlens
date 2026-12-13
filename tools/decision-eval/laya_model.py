"""Laya (Convai Innovations, Apache-2.0) behind the DecisionModel interface (ADR 0013).

Laya is an encoder: it reads the text and the question together once and gives every option a probability.
It runs in-process on the GPU (or CPU), so it is loaded once when a service starts and kept, never per call.

It needs PyTorch, so it lives in its own dependency group: `uv run --group decisions ...`. Not in CI or the
API image.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from decisions import Choice, Score, YesNo  # this folder's decisions.py: Python looks next to the script first

REPO = "convaiinnovations/laya"
# The repo's commit, so the weights can't change under us (read 2026-12-11; last modified 2026-12-02).
REVISION = "ed6524f5ce8961e6b8dbd25004fa9b8ac8e80ec5"
# The three checkpoints, all in one Hugging Face repo: the name we use, and its subfolder there.
CHECKPOINTS: dict[str, str | None] = {
    "english": None,  # ModernBERT-large, 421M parameters, reads 512 tokens
    "multilingual": "multilingual",  # mmBERT-base, 322M, 1,024 tokens by default
    "typed-decisions": "typed-decisions",  # the English one, fine-tuned by its authors on four workflows
}


class Agent(Protocol):
    """The part of Laya's Agent we use."""

    def predict(self, state: str, questions: dict[str, dict[str, Any]]) -> dict[str, Any]: ...


class LayaDecisions:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    @classmethod
    def load(cls, checkpoint: str = "english", device: str | None = None, revision: str = REVISION) -> "LayaDecisions":
        """Download (the first time) and load a checkpoint. device None lets Laya pick: CUDA, then CPU."""
        import laya  # imported here, not at the top, so importing this module doesn't need PyTorch

        return cls(laya.load(REPO, subfolder=CHECKPOINTS[checkpoint], device=device, revision=revision))

    def choice(self, text: str, question: str, options: Mapping[str, str]) -> Choice:
        answer, truncated = self._ask(text, {"type": "choice", "instructions": question, "criteria": dict(options)})
        return Choice(label=answer["choice"], probabilities=answer["probabilities"], truncated=truncated)

    def score(self, text: str, question: str, levels: Sequence[str]) -> Score:
        answer, truncated = self._ask(text, {"type": "score", "instructions": question, "criteria": list(levels)})
        # Laya keys the levels "0", "1", ...; we give them back by their text.
        probabilities = {levels[int(n)]: p for n, p in answer["probabilities"].items()}
        return Score(value=answer["score"], probabilities=probabilities, truncated=truncated)

    def yes_no(self, text: str, question: str, yes: str, no: str) -> YesNo:
        # Asked as a two-option choice, not Laya's own yes/no type ("noul"): its card reports that noul can
        # follow its labels instead of the text, and that with no descriptions the English checkpoint always
        # answers no. A choice between two described options is the card's own suggestion.
        answer = self.choice(text, question, {"yes": yes, "no": no})
        return YesNo(p_yes=answer.probabilities["yes"], truncated=answer.truncated)

    def _ask(self, text: str, question: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """One question's answer, and whether the text was cut to fit."""
        out = self._agent.predict(text, {"q": question})
        answer: dict[str, Any] = out["answers"]["q"]
        return answer, bool(out["usage"]["truncated"])
