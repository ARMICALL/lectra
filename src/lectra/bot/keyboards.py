"""Compact InlineKeyboard builders strictly obeying Telegram's 64-byte callback_data limit."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse, urlunparse

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

_ARTIFACT_RE = re.compile(r"^a:(\d+):(tr|fa|kp|ex|si):(txt|md|pdf)$")
_CANCEL_RE = re.compile(r"^c:(\d+)$")
_RETRY_LLM_RE = re.compile(r"^r:(\d+):llm$")
_STUDY_JOB_RE = re.compile(r"^study:(quiz|cheat|chat|spoiler):(\d{1,12})$")
_EXPORT_RE = re.compile(r"^export:(docx):(\d{1,12})$")
_FC_SIMPLE_RE = re.compile(r"^fc:(open|reset):(\d{1,12})$")
_FC_CARD_RE = re.compile(r"^fc:(nav|show|hide|know):(\d{1,12}):(\d{1,3})$")
_MSG_CLOSE_RE = re.compile(r"^msg:close(?::(\d{1,15}))?$")
_CHAT_MODE_RE = re.compile(r"^chat:mode:(smart|auto_1m|auto_5m|manual)$")


@dataclass(frozen=True)
class ChatRoute:
    action: str
    mode: str | None = None
    message_id: int | None = None


@dataclass(frozen=True)
class StudyRoute:
    action: str
    job_id: int | None = None


@dataclass(frozen=True)
class ExportRoute:
    fmt: str
    job_id: int


@dataclass(frozen=True)
class FlashcardRoute:
    action: str
    job_id: int
    index: int = 0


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


HOME_BUTTON_TEXT = "🏠 برگشت به صفحه اصلی"


def build_home_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text=HOME_BUTTON_TEXT, callback_data=_cb("menu:home"))]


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
            InlineKeyboardButton(text="🗂 فلش‌کارت", callback_data=_cb(f"fc:open:{job_id}")),
            InlineKeyboardButton(text="👁 مرور سریع", callback_data=_cb(f"study:spoiler:{job_id}")),
        ]
    )
    rows.append(
        [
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
        ]
    )
    rows.append(build_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_flashcard_keyboard(
    job_id: int,
    index: int,
    total: int,
    *,
    revealed: bool,
    is_known: bool,
    all_done: bool = False,
) -> InlineKeyboardMarkup:
    if all_done:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🔄 مرور دوباره", callback_data=_cb(f"fc:reset:{job_id}")),
                    InlineKeyboardButton(
                        text="👁 مرور سریع", callback_data=_cb(f"study:spoiler:{job_id}")
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="🔙 بازگشت به جزوه", callback_data=_cb(f"menu:job:{job_id}:0")
                    ),
                ],
                build_home_row(),
            ]
        )

    toggle_btn = (
        InlineKeyboardButton(text="🙈 پنهان کردن پاسخ", callback_data=_cb(f"fc:hide:{job_id}:{index}"))
        if revealed
        else InlineKeyboardButton(text="👁 نمایش پاسخ", callback_data=_cb(f"fc:show:{job_id}:{index}"))
    )
    know_label = "☑️ بلدم (ثبت‌شده)" if is_known else "✅ بلدم"
    rows: list[list[InlineKeyboardButton]] = [
        [toggle_btn, InlineKeyboardButton(text=know_label, callback_data=_cb(f"fc:know:{job_id}:{index}"))]
    ]

    nav_row: list[InlineKeyboardButton] = []
    if index > 0:
        nav_row.append(
            InlineKeyboardButton(text="➡️ قبلی", callback_data=_cb(f"fc:nav:{job_id}:{index - 1}"))
        )
    if index < total - 1:
        nav_row.append(
            InlineKeyboardButton(text="⬅️ بعدی", callback_data=_cb(f"fc:nav:{job_id}:{index + 1}"))
        )
    if nav_row:
        rows.append(nav_row)

    rows.append(
        [InlineKeyboardButton(text="🔙 بازگشت به جزوه", callback_data=_cb(f"menu:job:{job_id}:0"))]
    )
    rows.append(build_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_flashcard_callback(data: str | None) -> FlashcardRoute | None:
    if not data or len(data.encode("utf-8")) > 64:
        return None
    m1 = _FC_SIMPLE_RE.match(data)
    if m1:
        return FlashcardRoute(action=m1.group(1), job_id=int(m1.group(2)), index=0)
    m2 = _FC_CARD_RE.match(data)
    if m2:
        return FlashcardRoute(action=m2.group(1), job_id=int(m2.group(2)), index=int(m2.group(3)))
    return None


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
            [InlineKeyboardButton(text="🔙 بازگشت / پایان پرسش", callback_data=_cb("study:chat_exit"))],
            build_home_row(),
        ]
    )


def build_study_back_keyboard(job_id: int, page: int = 0) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔙 بازگشت به جزوه", callback_data=_cb(f"menu:job:{job_id}:{page}"))],
            build_home_row(),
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


def build_close_keyboard(message_id: int | None = None) -> InlineKeyboardMarkup:
    cb = f"msg:close:{message_id}" if message_id is not None else "msg:close"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✖️ بستن از چت", callback_data=_cb(cb))]]
    )


def append_close_button(
    markup: InlineKeyboardMarkup | None,
    *,
    message_id: int | None = None,
) -> InlineKeyboardMarkup:
    cb = f"msg:close:{message_id}" if message_id is not None else "msg:close"
    close_row = [InlineKeyboardButton(text="✖️ بستن از چت", callback_data=_cb(cb))]
    if markup is None:
        return InlineKeyboardMarkup(inline_keyboard=[close_row])
    rows = [list(r) for r in markup.inline_keyboard]
    rows.append(close_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_chat_callback(data: str | None) -> ChatRoute | None:
    if not data or len(data.encode("utf-8")) > 64:
        return None
    if data == "chat:clean":
        return ChatRoute(action="clean")
    if data == "chat:settings":
        return ChatRoute(action="settings")
    if m := _CHAT_MODE_RE.match(data):
        return ChatRoute(action="mode", mode=m.group(1))
    if m := _MSG_CLOSE_RE.match(data):
        mid = int(m.group(1)) if m.group(1) else None
        return ChatRoute(action="close", message_id=mid)
    return None


def parse_retry_llm_callback(data: str | None) -> int | None:
    if not data:
        return None
    m = _RETRY_LLM_RE.match(data)
    return int(m.group(1)) if m else None
