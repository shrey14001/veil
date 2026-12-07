"""Pluggable person-name models (policy `ner.backend`).

    spacy   spaCy NER (default; `python -m spacy download en_core_web_sm`)
    gliner  GLiNER zero-shot NER (`pip install gliner`); stronger on Indian names, larger download
    none    rules + dictionaries only

Register your own:

    from veil.ner import NerBackend, register_ner_backend

    class MyNer(NerBackend):
        def people(self, text): return [(start, end, text[start:end], 0.8), ...]

    register_ner_backend("mine", lambda cfg: MyNer())
"""
from __future__ import annotations

import logging
from typing import Callable

log = logging.getLogger("veil.ner")


class NerBackend:
    name = "none"

    @property
    def available(self) -> bool:
        return False

    def people(self, text: str) -> list[tuple[int, int, str, float | None]]:
        """Person spans: (start, end, text, score or None when the model gives no score)."""
        return []


class SpacyBackend(NerBackend):
    name = "spacy"

    def __init__(self, cfg: dict):
        self.model = cfg.get("model") or "en_core_web_sm"
        self._nlp = None
        self._failed = False

    def _load(self):
        if self._nlp is None and not self._failed:
            try:
                import spacy

                self._nlp = spacy.load(self.model, disable=["lemmatizer", "tagger", "attribute_ruler"])
            except Exception as e:  # model not installed: fall back to rules + dictionaries
                log.warning("spaCy model %s unavailable (%s); names use rules + dictionaries only", self.model, e)
                self._failed = True
        return self._nlp

    @property
    def available(self) -> bool:
        return self._load() is not None

    def people(self, text):
        nlp = self._load()
        if nlp is None:
            return []
        return [(e.start_char, e.end_char, e.text, None) for e in nlp(text).ents if e.label_ == "PERSON"]


class GlinerBackend(NerBackend):
    name = "gliner"

    def __init__(self, cfg: dict):
        self.model = cfg.get("model") or "urchade/gliner_multi_pii-v1"
        self.threshold = float(cfg.get("min_confidence", 0.5))
        self._m = None
        self._failed = False

    def _load(self):
        if self._m is None and not self._failed:
            try:
                from gliner import GLiNER

                self._m = GLiNER.from_pretrained(self.model)
            except Exception as e:
                log.warning("GLiNER unavailable (%s); names use rules + dictionaries only", e)
                self._failed = True
        return self._m

    @property
    def available(self) -> bool:
        return self._load() is not None

    def people(self, text):
        m = self._load()
        if m is None:
            return []
        ents = m.predict_entities(text, ["person"], threshold=self.threshold)
        return [(e["start"], e["end"], e["text"], float(e["score"])) for e in ents]


NER_BACKENDS: dict[str, Callable[[dict], NerBackend]] = {
    "spacy": SpacyBackend,
    "gliner": GlinerBackend,
    "none": lambda cfg: NerBackend(),
}
_cache: dict[tuple, NerBackend] = {}


def register_ner_backend(name: str, factory: Callable[[dict], NerBackend]) -> None:
    NER_BACKENDS[name] = factory


def get_backend(cfg: dict) -> NerBackend:
    key = (cfg.get("backend", "spacy"), cfg.get("model"), cfg.get("min_confidence"))
    if key not in _cache:
        _cache[key] = NER_BACKENDS[key[0]](cfg)
    return _cache[key]
