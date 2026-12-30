"""Interactive menu InlineKeyboard builders and strict namespaced callback_data parser."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from lectra.bot.keyboards import _cb, build_home_row, build_result_keyboard
from lectra.bot.messages_fa import format_short_date, safe_job_title

HISTORY_PAGE_SIZE = 5
GUIDE_MIN_STEP = 1
GUIDE_MAX_STEP = 3

_NEW_SUB_RE = re.compile(r"^menu:new:(bbb|video|upload)$")
_HISTORY_RE = re.compile(r"^menu:history:(\d{1,6})$")
_JOB_RE = re.compile(r"^menu:job:(\d{1,12}):(\d{1,6})$")
_SUM_RE = re.compile(r"^menu:sum:(\d{1,12}):(\d{1,6})$")
_GUIDE_RE = re.compile(r"^menu:guide:([1-3])$")


@dataclass(frozen=True)
class MenuRoute:
    action: str
    job_id: int | None = None
    page: int | None = None
    kind: str | None = None
    step: int | None = None


def parse_menu_callback(data: str | None) -> MenuRoute | None:
    """Strictly parses namespaced menu:* callbacks, rejecting malformed/tampered inputs."""
    if not data or len(data.encode("utf-8")) > 64:
        return None
    if data == "menu:home":
        return MenuRoute(action="home")
    if data == "menu:new":
        return MenuRoute(action="new")
    if data == "menu:quota":
        return MenuRoute(action="quota")
    if data == "menu:about":
        return MenuRoute(action="about")
    if data == "menu:search":
        return MenuRoute(action="search")
    if m := _NEW_SUB_RE.match(data):
        return MenuRoute(action="new_kind", kind=m.group(1))
    if m := _HISTORY_RE.match(data):
        return MenuRoute(action="history", page=int(m.group(1)))
    if m := _JOB_RE.match(data):
        return MenuRoute(action="job", job_id=int(m.group(1)), page=int(m.group(2)))
    if m := _SUM_RE.match(data):
        return MenuRoute(action="sum", job_id=int(m.group(1)), page=int(m.group(2)))
    if m := _GUIDE_RE.match(data):
        return MenuRoute(action="guide", step=int(m.group(1)))
    return None


def build_lecture_webapp_url(base_url: str, job_id: int) -> str:
    """Safely appends ?job=<job_id> to a validated HTTPS Mini App URL."""
    parsed = urlparse(base_url.strip())
    query = parsed.query
    job_param = urlencode({"job": job_id})
    new_query = f"{query}&{job_param}" if query else job_param
    return urlunparse(parsed._replace(query=new_query))


def build_main_menu_keyboard(
    webapp_url: str = "",
    *,
    is_admin: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if webapp_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📱 اپلیکیشن مطالعه (Study Hub)",
                    web_app=WebAppInfo(url=webapp_url),
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(text="🎙 پردازش جدید", callback_data=_cb("menu:new")),
                InlineKeyboardButton(text="📊 سهمیه من", callback_data=_cb("menu:quota")),
            ],
            [
                InlineKeyboardButton(text="📚 تاریخچه جزوه‌ها", callback_data=_cb("menu:history:0")),
                InlineKeyboardButton(text="📖 راهنما و پلتفرم‌ها", callback_data=_cb("menu:guide:1")),
            ],
            [
                InlineKeyboardButton(text="🔍 جستجو در جزوه‌ها", callback_data=_cb("menu:search")),
                InlineKeyboardButton(text="ℹ️ درباره Lectra", callback_data=_cb("menu:about")),
            ],
            [
                InlineKeyboardButton(text="🧹 پاک‌سازی چت", callback_data=_cb("chat:clean")),
                InlineKeyboardButton(text="⚙️ تنظیمات", callback_data=_cb("chat:settings")),
            ],
        ]
    )
    if is_admin:
        rows.append([InlineKeyboardButton(text="🛡 پنل ادمین", callback_data=_cb("adm:home"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_chat_settings_keyboard(current_mode: str) -> InlineKeyboardMarkup:
    options = (
        ("smart", "خودکار هوشمند (پیش‌فرض)"),
        ("auto_1m", "حذف بعد از ۱ دقیقه"),
        ("auto_5m", "حذف بعد از ۵ دقیقه"),
        ("manual", "دستی (فقط با دکمه بستن)"),
    )
    rows: list[list[InlineKeyboardButton]] = []
    for mode_key, label in options:
        prefix = "✅ " if mode_key == current_mode else "▫️ "
        rows.append(
            [InlineKeyboardButton(text=f"{prefix}{label}", callback_data=_cb(f"chat:mode:{mode_key}"))]
        )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data=_cb("menu:home"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_new_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎓 لینک کلاس دانشگاه (BBB)", callback_data=_cb("menu:new:bbb"))],
            [InlineKeyboardButton(text="🎬 لینک آپارات / رسانه مستقیم", callback_data=_cb("menu:new:video"))],
            [InlineKeyboardButton(text="🎧 ارسال ویس یا فایل", callback_data=_cb("menu:new:upload"))],
            [InlineKeyboardButton(text="🏠 منوی اصلی", callback_data=_cb("menu:home"))],
        ]
    )


def build_new_step2_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⬅️ مرحله قبل", callback_data=_cb("menu:new")),
                InlineKeyboardButton(text="🏠 منوی اصلی", callback_data=_cb("menu:home")),
            ]
        ]
    )


def build_quota_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 بروزرسانی", callback_data=_cb("menu:quota")),
                InlineKeyboardButton(text="🔙 بازگشت", callback_data=_cb("menu:home")),
            ]
        ]
    )


def build_history_keyboard(
    items: list[dict[str, Any]],
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for item in items:
        job_id = int(item["id"])
        short_title = safe_job_title(
            item.get("title"), item.get("source_label"), job_id, max_len=28
        )
        date_str = format_short_date(item.get("finished_at") or item.get("created_at"))
        label = f"📄 {short_title} · {date_str}"
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=_cb(f"menu:job:{job_id}:{page}"))]
        )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(text="⬅️ قبلی", callback_data=_cb(f"menu:history:{page - 1}"))
            )
        nav_row.append(
            InlineKeyboardButton(
                text=f"{page + 1} / {total_pages}",
                callback_data=_cb(f"menu:history:{page}"),
            )
        )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(text="➡️ بعدی", callback_data=_cb(f"menu:history:{page + 1}"))
            )
        rows.append(nav_row)

    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data=_cb("menu:home"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_job_detail_keyboard(
    job_id: int,
    page: int,
    detected_lang: str,
    has_llm: bool,
    webapp_url: str = "",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if webapp_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📱 باز کردن در اپلیکیشن",
                    web_app=WebAppInfo(url=build_lecture_webapp_url(webapp_url, job_id)),
                )
            ]
        )
    pdf_cb = f"a:{job_id}:kp:pdf" if has_llm else f"a:{job_id}:tr:pdf"
    rows.append(
        [
            InlineKeyboardButton(text="📄 جزوه PDF", callback_data=_cb(pdf_cb)),
            InlineKeyboardButton(text="📝 فایل Word", callback_data=_cb(f"export:docx:{job_id}")),
        ]
    )
    if has_llm:
        rows.append(
            [InlineKeyboardButton(text="📋 باز کردن خلاصه", callback_data=_cb(f"menu:sum:{job_id}:{page}"))]
        )
        rows.append(
            [
                InlineKeyboardButton(text="⚡ تقلب‌نامه شب امتحان", callback_data=_cb(f"study:cheat:{job_id}")),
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
            InlineKeyboardButton(text="💬 سوال از این جلسه", callback_data=_cb(f"study:chat:{job_id}")),
        ]
    )
    if has_llm:
        rows.append(
            [
                InlineKeyboardButton(text="🎯 نکات امتحانی (PDF)", callback_data=_cb(f"a:{job_id}:ex:pdf")),
                InlineKeyboardButton(text="📘 جزوه SI (PDF)", callback_data=_cb(f"a:{job_id}:si:pdf")),
            ]
        )
        if not detected_lang.lower().startswith("fa"):
            rows.append(
                [InlineKeyboardButton(text="🌍 ترجمه فارسی (PDF)", callback_data=_cb(f"a:{job_id}:fa:pdf"))]
            )
    else:
        rows.append(
            [InlineKeyboardButton(text="🔄 تلاش مجدد برای خلاصه‌سازی", callback_data=_cb(f"r:{job_id}:llm"))]
        )

    rows.append(
        [
            InlineKeyboardButton(text="📃 متن کامل (TXT)", callback_data=_cb(f"a:{job_id}:tr:txt")),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="⬅️ بازگشت به تاریخچه", callback_data=_cb(f"menu:history:{page}")),
        ]
    )
    rows.append(build_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_summary_back_keyboard(
    job_id: int,
    page: int,
    detected_lang: str,
    has_llm: bool,
) -> InlineKeyboardMarkup:
    base = build_result_keyboard(job_id, detected_lang, has_llm)
    # Strip trailing home row so it stays once at the very bottom.
    rows = [list(row) for row in base.inline_keyboard[:-1]]
    rows.append(
        [InlineKeyboardButton(text="⬅️ بازگشت به تاریخچه", callback_data=_cb(f"menu:history:{page}"))]
    )
    rows.append(build_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_guide_keyboard(step: int) -> InlineKeyboardMarkup:
    clamped = max(GUIDE_MIN_STEP, min(GUIDE_MAX_STEP, step))
    nav_row: list[InlineKeyboardButton] = []
    if clamped > GUIDE_MIN_STEP:
        nav_row.append(
            InlineKeyboardButton(text="⬅️ مرحله قبل", callback_data=_cb(f"menu:guide:{clamped - 1}"))
        )
    if clamped < GUIDE_MAX_STEP:
        nav_row.append(
            InlineKeyboardButton(text="➡️ مرحله بعد", callback_data=_cb(f"menu:guide:{clamped + 1}"))
        )
    rows: list[list[InlineKeyboardButton]] = []
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton(text="🏠 منوی اصلی", callback_data=_cb("menu:home"))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_back_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data=_cb("menu:home"))]]
    )


def build_search_results_keyboard(results: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for row in results:
        job_id = int(row["job_id"])
        short_title = safe_job_title(
            row.get("title"), row.get("source_label"), job_id, max_len=28
        )
        date_str = format_short_date(row.get("finished_at") or row.get("created_at"))
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"📄 {short_title} · {date_str}",
                    callback_data=_cb(f"menu:job:{job_id}:1"),
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="🔍 جستجوی جدید", callback_data=_cb("menu:search")),
            InlineKeyboardButton(text="🏠 منوی اصلی", callback_data=_cb("menu:home")),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
