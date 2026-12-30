"""Unit tests for resilient structured LLM output parsing (double-encoded JSON strings)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from lectra.llm.prompts import build_key_points_prompt
from lectra.llm.schemas import (
    AnkiDeckOutput,
    CheatSheetOutput,
    ChunkDigestOutput,
    ExamPointsOutput,
    KeyPointsOutput,
    QuizOutput,
    SIDigestOutput,
)


def test_chunk_digest_unwraps_double_encoded_technical_terms():
    raw = json.dumps(
        {
            "summary_fa": "خلاصه جلسه درباره سیستم‌عامل‌ها",
            "key_points": ["نکته ۱"],
            "exam_hints": ["سوال امتحانی"],
            "technical_terms": [
                {"term": "Linux", "fa": "لینوکس", "note": "هسته"},
                json.dumps({"term": "Android", "fa": "اندروید", "note": "موبایل"}, ensure_ascii=False),
            ],
        },
        ensure_ascii=False,
    )
    parsed = ChunkDigestOutput.model_validate_json(raw)
    assert len(parsed.technical_terms) == 2
    assert parsed.technical_terms[0].term == "Linux"
    assert parsed.technical_terms[1].term == "Android"
    assert parsed.technical_terms[1].fa == "اندروید"


def test_key_points_and_nested_stringified_arrays_and_objects():
    raw = json.dumps(
        {
            "title_fa": "درس",
            "executive_summary_fa": "خلاصه",
            "sections": json.dumps(
                [
                    json.dumps(
                        {
                            "timestamp": "00:01:00",
                            "heading": "بخش اول",
                            "bullets": json.dumps(["مورد ۱", "مورد ۲"], ensure_ascii=False),
                        },
                        ensure_ascii=False,
                    )
                ],
                ensure_ascii=False,
            ),
            "technical_terms": json.dumps(
                [{"term": "API", "fa": "رابط برنامه‌نویسی"}],
                ensure_ascii=False,
            ),
        },
        ensure_ascii=False,
    )
    kp = KeyPointsOutput.model_validate_json(raw)
    assert len(kp.sections) == 1
    assert kp.sections[0].bullets == ["مورد ۱", "مورد ۲"]
    assert kp.technical_terms[0].term == "API"


def test_study_and_exam_schemas_unwrap_double_encoded_items():
    quiz = QuizOutput.model_validate(
        {
            "title_fa": "آزمون",
            "questions": [
                json.dumps(
                    {
                        "question": "کدام صحیح است؟",
                        "options": json.dumps(["الف", "ب", "ج", "د"], ensure_ascii=False),
                        "correct_option_id": 1,
                        "explanation": "توضیح",
                    },
                    ensure_ascii=False,
                )
            ],
        }
    )
    assert quiz.questions[0].options == ["الف", "ب", "ج", "د"]
    assert quiz.questions[0].correct_option_id == 1

    anki = AnkiDeckOutput.model_validate(
        {
            "title_fa": "کارت‌ها",
            "cards": [
                json.dumps(
                    {"front": "سوال", "back": "پاسخ", "tags": json.dumps(["os", "exam"])},
                    ensure_ascii=False,
                )
            ],
        }
    )
    assert anki.cards[0].front == "سوال"
    assert anki.cards[0].tags == ["os", "exam"]

    cheat = CheatSheetOutput.model_validate(
        {
            "title_fa": "تقلب‌نامه",
            "comparisons": [
                json.dumps({"topic": "A vs B", "points": ["سریع", "دقیق"]}, ensure_ascii=False)
            ],
        }
    )
    assert cheat.comparisons[0].topic == "A vs B"

    exam = ExamPointsOutput.model_validate(
        {
            "title_fa": "امتحانی",
            "high_yield_questions": [
                json.dumps({"question": "سوال؟", "answer_hint": "راهنما"}, ensure_ascii=False)
            ],
        }
    )
    assert exam.high_yield_questions[0].question == "سوال؟"

    si = SIDigestOutput.model_validate(
        {
            "title_fa": "SI",
            "core_idea_fa": "ایده",
            "worked_steps": [
                json.dumps({"heading": "گام", "bullets": ["اول"]}, ensure_ascii=False)
            ],
        }
    )
    assert si.worked_steps[0].heading == "گام"


def test_non_json_and_malformed_strings_still_fail_validation():
    with pytest.raises(ValidationError):
        ChunkDigestOutput.model_validate(
            {
                "summary_fa": "خلاصه",
                "technical_terms": ["Android is not a JSON object"],
            }
        )

    with pytest.raises(ValidationError):
        ChunkDigestOutput.model_validate(
            {
                "summary_fa": "خلاصه",
                "technical_terms": ['{"term": "Android", broken'],
            }
        )

    # Strings in list[str] fields that look like JSON objects must remain untouched.
    cd = ChunkDigestOutput.model_validate(
        {
            "summary_fa": "خلاصه",
            "key_points": ['{"literal": "keep_as_string"}'],
        }
    )
    assert cd.key_points == ['{"literal": "keep_as_string"}']


def test_prompt_reminds_array_elements_must_be_raw_objects():
    sys_p, _usr_p = build_key_points_prompt("sample", "en", KeyPointsOutput)
    assert "raw JSON objects" in sys_p
    assert "never quoted JSON strings" in sys_p
