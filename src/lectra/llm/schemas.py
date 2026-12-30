"""Pydantic schemas for structured LLM outputs."""

from __future__ import annotations

import json
import types
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel, Field, field_validator, model_validator


def _unwrap_union_args(annotation: Any) -> tuple[Any, ...]:
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        return tuple(a for a in get_args(annotation) if a is not type(None))
    return (annotation,)


def _expects_model_or_dict(annotation: Any) -> bool:
    for arg in _unwrap_union_args(annotation):
        origin = get_origin(arg)
        if origin is dict or arg is dict:
            return True
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return True
    return False


def _expects_list(annotation: Any) -> bool:
    return any(get_origin(arg) is list or arg is list for arg in _unwrap_union_args(annotation))


def _expects_nested_model_items(annotation: Any) -> bool:
    for arg in _unwrap_union_args(annotation):
        if get_origin(arg) is list:
            item_args = get_args(arg)
            if item_args and _expects_model_or_dict(item_args[0]):
                return True
    return False


def _maybe_parse_json_object(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return value
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return value
    return parsed if isinstance(parsed, dict) else value


def _maybe_parse_json_array(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return value
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return value
    return parsed if isinstance(parsed, list) else value


def _coerce_list_field(value: Any, expect_object_items: bool) -> Any:
    coerced = _maybe_parse_json_array(value)
    if expect_object_items and isinstance(coerced, list):
        cleaned: list[Any] = []
        for item in coerced:
            if item is None:
                continue
            if isinstance(item, str) and not item.strip():
                continue
            unwrapped = _maybe_parse_json_object(item)
            if unwrapped is None or (isinstance(unwrapped, str) and not unwrapped.strip()):
                continue
            cleaned.append(unwrapped)
        return cleaned
    return coerced


class _CoercingBaseModel(BaseModel):
    """Unwraps double-encoded JSON object/array strings emitted by some LLM providers."""

    @model_validator(mode="before")
    @classmethod
    def _unwrap_stringified_json(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for field_name, field_info in cls.model_fields.items():
            if field_name not in out:
                continue
            val = out[field_name]
            ann = field_info.annotation
            if _expects_list(ann):
                out[field_name] = _coerce_list_field(val, _expects_nested_model_items(ann))
            elif _expects_model_or_dict(ann):
                out[field_name] = _maybe_parse_json_object(val)
        return out


def _clamp_poll_text(value: str, max_len: int) -> str:
    """Normalizes whitespace/control chars and clamps strictly to Telegram send_poll limits."""
    cleaned = "".join(
        ch if (ch.isprintable() or ch == "\u200c") and ch not in "\r\n\t" else " "
        for ch in (value or "")
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip() + "…"


class KeyComparison(_CoercingBaseModel):
    topic: str
    items: list[str] = Field(default_factory=list)


class SummarySection(_CoercingBaseModel):
    timestamp: str = ""
    heading: str
    body: str = ""
    bullets: list[str] = Field(default_factory=list)
    example: str = ""
    code_or_formula: str = ""


class TechnicalTerm(_CoercingBaseModel):
    term: str
    fa: str
    note: str = ""


class KeyPointsOutput(_CoercingBaseModel):
    title_fa: str
    executive_summary_fa: str
    learning_objectives: list[str] = Field(default_factory=list)
    sections: list[SummarySection] = Field(default_factory=list)
    comparisons: list[KeyComparison] = Field(default_factory=list)
    key_takeaways: list[str] = Field(default_factory=list)
    technical_terms: list[TechnicalTerm] = Field(default_factory=list)


class ExamQuestion(_CoercingBaseModel):
    question: str
    answer_hint: str = ""
    timestamp: str = ""


class ExamPointsOutput(_CoercingBaseModel):
    title_fa: str
    high_yield_topics: list[str] = Field(default_factory=list)
    high_yield_questions: list[ExamQuestion] = Field(default_factory=list)
    formulas_or_definitions: list[str] = Field(default_factory=list)


class SIDigestOutput(_CoercingBaseModel):
    title_fa: str
    core_idea_fa: str
    prerequisites: list[str] = Field(default_factory=list)
    worked_steps: list[SummarySection] = Field(default_factory=list)
    common_pitfalls: list[str] = Field(default_factory=list)
    self_check: list[str] = Field(default_factory=list)


class TranslatedParagraph(_CoercingBaseModel):
    start_sec: float = 0.0
    end_sec: float = 0.0
    text_fa: str


class TranslationChunkOutput(_CoercingBaseModel):
    paragraphs: list[TranslatedParagraph] = Field(default_factory=list)


class TranslationOutput(_CoercingBaseModel):
    title_fa: str
    paragraphs: list[TranslatedParagraph] = Field(default_factory=list)


class CleanedTranscriptChunkOutput(_CoercingBaseModel):
    cleaned_text: str


class ChunkDigestOutput(_CoercingBaseModel):
    summary_fa: str
    concepts: list[str] = Field(default_factory=list)
    key_points: list[str] = Field(default_factory=list)
    examples_or_commands: list[str] = Field(default_factory=list)
    comparisons: list[str] = Field(default_factory=list)
    exam_hints: list[str] = Field(default_factory=list)
    technical_terms: list[TechnicalTerm] = Field(default_factory=list)


class QuizQuestionOutput(_CoercingBaseModel):
    question: str
    options: list[str]
    correct_option_id: int = Field(ge=0, le=3)
    explanation: str = ""

    @field_validator("question")
    @classmethod
    def _validate_question(cls, val: str) -> str:
        clamped = _clamp_poll_text(val, 255)
        if not clamped:
            raise ValueError("Quiz question must not be empty")
        return clamped

    @field_validator("options")
    @classmethod
    def _validate_options(cls, val: list[str]) -> list[str]:
        if len(val) != 4:
            raise ValueError("Quiz question must contain exactly 4 options")
        cleaned = [_clamp_poll_text(opt, 95) for opt in val]
        if any(not opt for opt in cleaned):
            raise ValueError("Quiz options must not be empty")
        return cleaned

    @field_validator("explanation")
    @classmethod
    def _validate_explanation(cls, val: str) -> str:
        return _clamp_poll_text(val, 190)


class QuizOutput(_CoercingBaseModel):
    title_fa: str = "آزمون جلسه"
    questions: list[QuizQuestionOutput]

    @field_validator("questions")
    @classmethod
    def _validate_questions(cls, val: list[QuizQuestionOutput]) -> list[QuizQuestionOutput]:
        if not val:
            raise ValueError("Quiz must contain at least 1 question")
        return val[:5]


class CheatSheetComparison(_CoercingBaseModel):
    topic: str
    points: list[str] = Field(default_factory=list)


class CheatSheetOutput(_CoercingBaseModel):
    title_fa: str = "تقلب‌نامه شب امتحان"
    key_definitions: list[str] = Field(default_factory=list)
    formulas: list[str] = Field(default_factory=list)
    exam_traps: list[str] = Field(default_factory=list)
    comparisons: list[CheatSheetComparison] = Field(default_factory=list)


class LectureAnswerOutput(_CoercingBaseModel):
    answer_fa: str
    covered_in_lecture: bool = True
    related_timestamps: list[str] = Field(default_factory=list)


class AnkiCard(_CoercingBaseModel):
    front: str
    back: str
    tags: list[str] = Field(default_factory=list)

    @field_validator("front", "back")
    @classmethod
    def _clean_side(cls, val: str) -> str:
        cleaned = _clamp_poll_text(val, 600)
        if not cleaned:
            raise ValueError("Anki card front/back must not be empty")
        return cleaned


class AnkiDeckOutput(_CoercingBaseModel):
    title_fa: str = "فلش‌کارت‌های جلسه"
    cards: list[AnkiCard]

    @field_validator("cards")
    @classmethod
    def _validate_cards(cls, val: list[AnkiCard]) -> list[AnkiCard]:
        if not val:
            raise ValueError("Anki deck must contain at least 1 card")
        return val[:15]
