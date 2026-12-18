"""What a Parliament check runs with, for the audit log (owner, 2026-12-18).

A check's setup is built where the check is (checker.py `check_setup`).

Every claims step and every check writes a row to `parliament_processing_log`
(store.py `log`) saying what ran: the provider's name for the model and ours,
the model of the small calls (the claims step, a verdict's review), the
provider, its address and prices, the code's version, and the prompts by their
sha256, whose texts `llm_prompts` keeps once.

A `Setup`'s `key` is what a claim's `checked_with` keeps: the model, the
provider and the prompts. A run that re-checks takes the claims whose verdict
came from another key, so a new prompt or model is enough to queue them again.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field

from src.assistant import local_models

#: The deployed version (templates/_app_env.tpl APP_VERSION): which code ran.
VERSION_ENV = "APP_VERSION"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Setup:  # pylint: disable=too-many-instance-attributes
    """What a step runs with: the models, where, and with which prompts."""

    model: str
    model_id: str
    helper_model: str
    provider: str
    base_url: str
    prices: tuple[float, ...]
    code_version: str
    #: name -> the prompt's text, as sent.
    texts: dict[str, str] = field(default_factory=dict)

    @property
    def prompts(self) -> dict[str, str]:
        """name -> sha256 of the prompt."""
        return {name: sha256(body) for name, body in sorted(self.texts.items())}

    @property
    def key(self) -> str:
        """What decides whether a verdict is checked again: the models, the
        provider and the prompts, not the code's version or the prices."""
        what = {"model": self.model, "helper_model": self.helper_model,
                "provider": self.provider, "prompts": self.prompts}
        return sha256(json.dumps(what, sort_keys=True))[:16]

    def row(self) -> dict:
        """The log row's columns that say what ran."""
        return {"model": self.model, "model_id": self.model_id,
                "helper_model": self.helper_model, "provider": self.provider,
                "base_url": self.base_url, "prices": list(self.prices),
                "prompts": self.prompts, "code_version": self.code_version,
                "setup": self.key}


def served(model_id: str) -> tuple[str, tuple[float, ...]]:
    """The provider's name for one of our model ids, and its prices."""
    name, prices = local_models.hosted_served_models().get(model_id, (model_id, ()))
    return name, tuple(prices)


def claims_setup(model: str, base_url: str, system_prompt: str) -> Setup:
    """A claims step's: its model and the system prompt it sent."""
    return Setup(model=model, model_id="", helper_model=model,
                 provider=local_models.hosted_provider_name(), base_url=base_url, prices=(),
                 code_version=os.environ.get(VERSION_ENV, ""),
                 texts={"claims_system": system_prompt})
