"""Pydantic schemas for structured LLM outputs."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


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


class SummarySection(BaseModel):
    timestamp: str = ""
    heading: str
    bullets: list[str] = Field(default_factory=list)


class TechnicalTerm(BaseModel):
    term: str
    fa: str
    note: str = ""


class KeyPointsOutput(BaseModel):
    title_fa: str
    executive_summary_fa: str
    sections: list[SummarySection] = Field(default_factory=list)
    technical_terms: list[TechnicalTerm] = Field(default_factory=list)


class ExamQuestion(BaseModel):
    question: str
    answer_hint: str = ""
    timestamp: str = ""


class ExamPointsOutput(BaseModel):
    title_fa: str
    high_yield_topics: list[str] = Field(default_factory=list)
    high_yield_questions: list[ExamQuestion] = Field(default_factory=list)
    formulas_or_definitions: list[str] = Field(default_factory=list)


class SIDigestOutput(BaseModel):
    title_fa: str
    core_idea_fa: str
    prerequisites: list[str] = Field(default_factory=list)
    worked_steps: list[SummarySection] = Field(default_factory=list)
    common_pitfalls: list[str] = Field(default_factory=list)
    self_check: list[str] = Field(default_factory=list)


class TranslatedParagraph(BaseModel):
    start_sec: float = 0.0
    end_sec: float = 0.0
    text_fa: str


class TranslationChunkOutput(BaseModel):
    paragraphs: list[TranslatedParagraph] = Field(default_factory=list)


class TranslationOutput(BaseModel):
    title_fa: str
    paragraphs: list[TranslatedParagraph] = Field(default_factory=list)


class CleanedTranscriptChunkOutput(BaseModel):
    cleaned_text: str


class ChunkDigestOutput(BaseModel):
    summary_fa: str
    key_points: list[str] = Field(default_factory=list)
    exam_hints: list[str] = Field(default_factory=list)
    technical_terms: list[TechnicalTerm] = Field(default_factory=list)


class QuizQuestionOutput(BaseModel):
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


class QuizOutput(BaseModel):
    title_fa: str = "آزمون جلسه"
    questions: list[QuizQuestionOutput]

    @field_validator("questions")
    @classmethod
    def _validate_questions(cls, val: list[QuizQuestionOutput]) -> list[QuizQuestionOutput]:
        if not val:
            raise ValueError("Quiz must contain at least 1 question")
        return val[:5]


class CheatSheetComparison(BaseModel):
    topic: str
    points: list[str] = Field(default_factory=list)


class CheatSheetOutput(BaseModel):
    title_fa: str = "تقلب‌نامه شب امتحان"
    key_definitions: list[str] = Field(default_factory=list)
    formulas: list[str] = Field(default_factory=list)
    exam_traps: list[str] = Field(default_factory=list)
    comparisons: list[CheatSheetComparison] = Field(default_factory=list)


class LectureAnswerOutput(BaseModel):
    answer_fa: str
    covered_in_lecture: bool = True
    related_timestamps: list[str] = Field(default_factory=list)


class AnkiCard(BaseModel):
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


class AnkiDeckOutput(BaseModel):
    title_fa: str = "فلش‌کارت‌های جلسه"
    cards: list[AnkiCard]

    @field_validator("cards")
    @classmethod
    def _validate_cards(cls, val: list[AnkiCard]) -> list[AnkiCard]:
        if not val:
            raise ValueError("Anki deck must contain at least 1 card")
        return val[:15]
