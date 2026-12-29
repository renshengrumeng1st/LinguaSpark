"""Portable card presentation and the separate, upload-safe card projection."""

from collections.abc import Mapping
import re

from learning_assistant.domain.models import LearningItem


def card_fields(item: LearningItem, *, include_pdf: bool) -> dict:
    dictionary = item.payload.get("dictionary")
    dictionary = dictionary if isinstance(dictionary, Mapping) else {}
    note = item.payload.get("ai_note")
    note = note if isinstance(note, Mapping) else {}
    values = dictionary.get("translations") or dictionary.get("definitions") or []
    meanings = [str(value) for value in values[:6]] if isinstance(values, list) else []
    source = item.payload.get("pdf_source")
    if not include_pdf and (isinstance(source, Mapping) or item.context
                            or item.payload.get("ai_note_scope") != "word_only"):
        # Legacy AI notes may contain context even when the original context was not retained.
        return dict(word=item.source_text, meanings=meanings, explanation="", sentence="", translation="")
    examples = note.get("examples")
    first = examples[0] if isinstance(examples, list) and examples else {}
    example = first if isinstance(first, Mapping) else {}
    sentence = str(example.get("sentence", "")).strip()
    translation = str(example.get("translation", "")).strip()
    if isinstance(source, Mapping):
        selected = source.get("selected_text")
        if isinstance(selected, str) and selected.strip():
            sentence = selected.strip()
            translation = str(source.get("translation", translation)).strip()
    return dict(word=item.source_text, meanings=meanings,
                explanation=str(note.get("plain_explanation", "")).strip(),
                sentence=sentence, translation=translation)


def card_content(fields: Mapping, streak: int) -> tuple[str, str, bool]:
    word = fields["word"]
    meanings = "\n".join(f"• {line}" for line in fields["meanings"])
    sentence, translation = fields["sentence"], fields["translation"]
    if streak % 2 == 1 and sentence:
        pattern = re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE)
        cloze = pattern.sub("____", sentence)
        if cloze != sentence:
            return cloze, "\n\n".join(filter(None, (word, meanings, translation))), True
    parts = [meanings or "暂无本地释义"]
    if fields["explanation"]:
        parts.append(fields["explanation"])
    if sentence:
        parts.append(f"{sentence}\n{translation}" if translation else sentence)
    return word, "\n\n".join(parts), False
