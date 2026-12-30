"""Compact InlineKeyboard builders strictly obeying Telegram's 64-byte callback_data limit."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse, urlunparse

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

_ARTIFACT_RE = re.compile(r"^a:(\d+):(tr|ts|fa|kp|ex|si):(txt|md|srt|pdf)$")
_CANCEL_RE = re.compile(r"^c:(\d+)$")
_RETRY_LLM_RE = re.compile(r"^r:(\d+):llm$")
_STUDY_JOB_RE = re.compile(r"^study:(quiz|cheat|chat):(\d{1,12})$")
_EXPORT_RE = re.compile(r"^export:(docx|anki):(\d{1,12})$")


@dataclass(frozen=True)
class StudyRoute:
    action: str
    job_id: int | None = None


@dataclass(frozen=True)
class ExportRoute:
    fmt: str
    job_id: int


def _cb(data: str) -> str:
    if len(data.encode("utf-8")) > 64:
        raise ValueError(f"callback_data exceeds 64 bytes: {data}")
    return data


def build_cancel_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="لغو عملیات 🚫", callback_data=_cb(f"c:{job_id}"))]
        ]
    )


def _webapp_deeplink(base_url: str, job_id: int) -> str:
    parsed = urlparse(base_url.strip())
    param = urlencode({"job": job_id})
    new_query = f"{parsed.query}&{param}" if parsed.query else param
    return urlunparse(parsed._replace(query=new_query))


def build_result_keyboard(
    job_id: int,
    detected_lang: str,
    has_llm_artifacts: bool,
    webapp_url: str = "",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if webapp_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📱 اپلیکیشن مطالعه (Study Hub)",
                    web_app=WebAppInfo(url=_webapp_deeplink(webapp_url, job_id)),
                )
            ]
        )
    pdf_cb = f"a:{job_id}:kp:pdf" if has_llm_artifacts else f"a:{job_id}:tr:pdf"
    rows.append(
        [
            InlineKeyboardButton(text="📄 جزوه PDF", callback_data=_cb(pdf_cb)),
            InlineKeyboardButton(text="📝 فایل Word", callback_data=_cb(f"export:docx:{job_id}")),
        ]
    )
    if has_llm_artifacts:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚡ تقلب‌نامه شب امتحان", callback_data=_cb(f"study:cheat:{job_id}")
                ),
                InlineKeyboardButton(text="🧠 آزمون تستی", callback_data=_cb(f"study:quiz:{job_id}")),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🗂 فلش‌کارت Anki", callback_data=_cb(f"export:anki:{job_id}")
            ),
            InlineKeyboardButton(
                text="💬 سوال از این جلسه", callback_data=_cb(f"study:chat:{job_id}")
            ),
        ]
    )
    if has_llm_artifacts:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎯 نکات امتحانی (PDF)", callback_data=_cb(f"a:{job_id}:ex:pdf")
                ),
                InlineKeyboardButton(
                    text="📘 جزوه SI (PDF)", callback_data=_cb(f"a:{job_id}:si:pdf")
                ),
            ]
        )
        if not detected_lang.lower().startswith("fa"):
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🌍 ترجمه فارسی (PDF)", callback_data=_cb(f"a:{job_id}:fa:pdf")
                    )
                ]
            )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔄 تلاش مجدد برای خلاصه‌سازی", callback_data=_cb(f"r:{job_id}:llm")
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="📃 متن کامل (TXT)", callback_data=_cb(f"a:{job_id}:tr:txt")),
            InlineKeyboardButton(text="⏱ زیرنویس (SRT)", callback_data=_cb(f"a:{job_id}:ts:srt")),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_export_callback(data: str | None) -> ExportRoute | None:
    if not data or len(data.encode("utf-8")) > 64:
        return None
    m = _EXPORT_RE.match(data)
    if not m:
        return None
    return ExportRoute(fmt=m.group(1), job_id=int(m.group(2)))


def build_chat_exit_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔙 بازگشت / پایان پرسش", callback_data=_cb("study:chat_exit"))]
        ]
    )


def build_study_back_keyboard(job_id: int, page: int = 0) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔙 بازگشت به جزوه", callback_data=_cb(f"menu:job:{job_id}:{page}")),
                InlineKeyboardButton(text="🏠 منوی اصلی", callback_data=_cb("menu:home")),
            ]
        ]
    )


def parse_study_callback(data: str | None) -> StudyRoute | None:
    if not data or len(data.encode("utf-8")) > 64:
        return None
    if data == "study:chat_exit":
        return StudyRoute(action="chat_exit")
    m = _STUDY_JOB_RE.match(data)
    if not m:
        return None
    return StudyRoute(action=m.group(1), job_id=int(m.group(2)))


def parse_artifact_callback(data: str | None) -> tuple[int, str, str] | None:
    if not data:
        return None
    m = _ARTIFACT_RE.match(data)
    if not m:
        return None
    return int(m.group(1)), m.group(2), m.group(3)


def parse_cancel_callback(data: str | None) -> int | None:
    if not data:
        return None
    m = _CANCEL_RE.match(data)
    return int(m.group(1)) if m else None


def parse_retry_llm_callback(data: str | None) -> int | None:
    if not data:
        return None
    m = _RETRY_LLM_RE.match(data)
    return int(m.group(1)) if m else None
