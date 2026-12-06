"""
Validation layer between raw LLM/deterministic output and memory.facts.merge_fact.
Malformed entries are dropped (with a returned warning) rather than raising -
one bad fact from a noisy LLM response shouldn't abort the whole session's merge.

V2.1 change (spec Part 6-7): provenance fields (session_id, message_id,
source_text, source_role, source_type) are now carried through from the raw
dict into the built ExtractedFact instead of being dropped here. The LLM
extractor is expected to tag each fact with the message_id it came from
(see extraction/llm_extractor.py); deterministic facts already carry these
fields when constructed (see extraction/deterministic.py).
"""

from pralay.memory.facts import ExtractedFact

REQUIRED_FIELDS = ("subject_name", "subject_type", "predicate")
_PROVENANCE_FIELDS = ("session_id", "message_id", "source_text", "source_role", "source_type")


def validate_and_build(raw_facts: list[dict]) -> tuple[list[ExtractedFact], list[str]]:
    valid: list[ExtractedFact] = []
    warnings: list[str] = []

    for i, f in enumerate(raw_facts):
        missing = [field for field in REQUIRED_FIELDS if not f.get(field)]
        if missing:
            warnings.append(f"fact[{i}] missing required fields {missing}, dropped: {f}")
            continue

        has_object = f.get("object_name") or f.get("object_literal")
        if not has_object:
            warnings.append(f"fact[{i}] has no object_name or object_literal, dropped: {f}")
            continue

        confidence = f.get("confidence", 1.0)
        try:
            confidence = float(confidence)
            confidence = max(0.0, min(1.0, confidence))
        except (TypeError, ValueError):
            confidence = 1.0

        if not f.get("message_id"):
            warnings.append(
                f"fact[{i}] has no message_id - provenance will be incomplete "
                f"(spec Part 4/7 expects every fact traceable to an exact message): {f}"
            )

        provenance = {k: f.get(k) for k in _PROVENANCE_FIELDS}

        valid.append(ExtractedFact(
            subject_name=str(f["subject_name"]).strip(),
            subject_type=str(f["subject_type"]).strip(),
            predicate=str(f["predicate"]).strip().lower().replace(" ", "_"),
            object_name=f.get("object_name"),
            object_type=f.get("object_type"),
            object_literal=f.get("object_literal"),
            confidence=confidence,
            category_paths=f.get("category_paths") or [],
            **provenance,
        ))

    return valid, warnings
