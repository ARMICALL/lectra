"""Strict admin-only control hub, audit views, and per-user quota overrides."""

from __future__ import annotations

import contextlib
import html
import logging
import re
from dataclasses import dataclass

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from lectra.bot.chat_cleaner import replace_panel, track_message
from lectra.bot.keyboards import _cb, build_home_row
from lectra.bot.messages_fa import format_short_date, render_usage_report_html
from lectra.config import Settings
from lectra.db.repository import Repository
from lectra.export.formatter import RLM

logger = logging.getLogger(__name__)
router = Router(name="admin")

_DENIED_TEXT = f"{RLM}⛔ دسترسی مجاز نیست."
_ADM_USER_RE = re.compile(r"^adm:user:(\d{1,15})$")
_ADM_LIM_RE = re.compile(r"^adm:lim:(\d{1,15}):(unl|rst)$")
_ADM_BLK_RE = re.compile(r"^adm:blk:(\d{1,15}):(0|1)$")


@dataclass(frozen=True)
class AdminRoute:
    action: str
    user_id: int | None = None
    value: str | None = None


def parse_admin_callback(data: str | None) -> AdminRoute | None:
    if not data or len(data.encode("utf-8")) > 64:
        return None
    if data in {"adm:home", "adm:users", "adm:jobs", "adm:usage", "adm:limits"}:
        return AdminRoute(action=data.split(":", 1)[1])
    if m := _ADM_USER_RE.match(data):
        return AdminRoute(action="user", user_id=int(m.group(1)))
    if m := _ADM_LIM_RE.match(data):
        return AdminRoute(action="lim", user_id=int(m.group(1)), value=m.group(2))
    if m := _ADM_BLK_RE.match(data):
        return AdminRoute(action="blk", user_id=int(m.group(1)), value=m.group(2))
    return None


def build_admin_hub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👥 کاربران اخیر", callback_data=_cb("adm:users")),
                InlineKeyboardButton(text="🔗 لینک‌های ارسالی", callback_data=_cb("adm:jobs")),
            ],
            [
                InlineKeyboardButton(text="📈 مصرف توکن", callback_data=_cb("adm:usage")),
                InlineKeyboardButton(text="⚙️ مدیریت لیمیت", callback_data=_cb("adm:limits")),
            ],
            build_home_row(),
        ]
    )


def build_admin_sub_keyboard(refresh_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 بروزرسانی", callback_data=_cb(refresh_cb)),
                InlineKeyboardButton(text="🛡 پنل ادمین", callback_data=_cb("adm:home")),
            ],
            build_home_row(),
        ]
    )


def build_admin_user_keyboard(user_id: int, *, is_blocked: bool) -> InlineKeyboardMarkup:
    blk_btn = (
        InlineKeyboardButton(text="✅ رفع مسدودیت", callback_data=_cb(f"adm:blk:{user_id}:0"))
        if is_blocked
        else InlineKeyboardButton(text="🚫 مسدود کردن", callback_data=_cb(f"adm:blk:{user_id}:1"))
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="♾ نامحدود", callback_data=_cb(f"adm:lim:{user_id}:unl")),
                InlineKeyboardButton(text="🔄 بازنشانی لیمیت", callback_data=_cb(f"adm:lim:{user_id}:rst")),
            ],
            [blk_btn],
            [InlineKeyboardButton(text="🛡 پنل ادمین", callback_data=_cb("adm:home"))],
            build_home_row(),
        ]
    )


def _fmt_limit_badge(override: int | None, is_blocked: bool) -> str:
    if is_blocked:
        return "🚫 مسدود"
    if override is None:
        return "پیش‌فرض هفتگی"
    if override < 0:
        return "♾ نامحدود"
    return f"روزانه {override}"


def _render_admin_home() -> str:
    return (
        f"{RLM}🛡 <b>پنل مدیریت Lectra</b>\n\n"
        f"{RLM}از دکمه‌های زیر برای مشاهده کاربران اخیر، لینک‌ها و فایل‌های ارسالی، "
        f"مصرف توکن/هزینه و مدیریت لیمیت کاربران استفاده کنید.\n\n"
        f"{RLM}• بازرسی کاربر: <code>/user &lt;id&gt;</code>\n"
        f"{RLM}• تغییر لیمیت: <code>/setlimit &lt;id&gt; &lt;n|unlimited|reset&gt;</code>"
    )


def _render_recent_users(rows: list[dict]) -> str:
    if not rows:
        return f"{RLM}👥 <b>کاربران اخیر</b>\n\n{RLM}هنوز کاربری ثبت نشده است."
    lines = [f"{RLM}👥 <b>کاربران اخیر</b> ({len(rows)} مورد)\n"]
    for r in rows:
        uid = int(r["telegram_id"])
        name = html.escape(str(r.get("first_name") or "—")[:24], quote=True)
        uname = f"@{html.escape(str(r['username']), quote=True)}" if r.get("username") else "—"
        jobs = int(r.get("job_count") or 0)
        seen = format_short_date(r.get("last_seen_at"))
        badge = _fmt_limit_badge(r.get("daily_limit_override"), bool(r.get("is_blocked") or r.get("is_banned")))
        lines.append(
            f"{RLM}• <code>{uid}</code> | <b>{name}</b> ({uname})\n"
            f"{RLM}    پردازش: <b>{jobs}</b> · آخرین بازدید: {seen} · {badge}"
        )
    return "\n".join(lines)


def _render_recent_jobs(rows: list[dict]) -> str:
    if not rows:
        return f"{RLM}🔗 <b>لینک‌ها و فایل‌های اخیر</b>\n\n{RLM}موردی ثبت نشده است."
    lines = [f"{RLM}🔗 <b>لینک‌ها و فایل‌های اخیر</b> ({len(rows)} مورد)\n"]
    for r in rows:
        jid = int(r["id"])
        uid = int(r["user_id"])
        label = html.escape(str(r.get("source_label") or r.get("source_type") or "—")[:48], quote=True)
        state = html.escape(str(r.get("state") or "—"), quote=True)
        dt = format_short_date(r.get("created_at"))
        in_t = int(r.get("in_tok") or 0)
        out_t = int(r.get("out_tok") or 0)
        cost = float(r.get("est_cost_usd") or 0.0)
        tok_str = f" · {in_t:,}→{out_t:,} tok (${cost:.5f})" if (in_t or out_t) else ""
        lines.append(
            f"{RLM}• #{jid} | <code>{uid}</code> | <b>{state}</b> | {dt}{tok_str}\n"
            f"{RLM}    <code>{label}</code>"
        )
    return "\n".join(lines)


def _render_admin_usage(report: dict, per_user: list[dict]) -> str:
    base = render_usage_report_html(report, scope_label="کل سیستم")
    if not per_user:
        return base
    lines = [base, f"\n{RLM}<b>مصرف کاربران برتر:</b>"]
    for u in per_user[:8]:
        uid = int(u["user_id"])
        name = html.escape(str(u.get("first_name") or u.get("username") or "—")[:20], quote=True)
        calls = int(u.get("calls") or 0)
        in_t = int(u.get("in_tok") or 0)
        out_t = int(u.get("out_tok") or 0)
        cost = float(u.get("cost_usd") or 0.0)
        lines.append(
            f"{RLM}• <code>{uid}</code> ({name}) — {calls}× | {in_t:,}→{out_t:,} | ${cost:.5f}"
        )
    return "\n".join(lines)


def _render_limits_guide() -> str:
    return (
        f"{RLM}⚙️ <b>مدیریت لیمیت و بازرسی کاربران</b>\n\n"
        f"{RLM}• تنظیم سقف روزانه مشخص:\n"
        f"{RLM}  <code>/setlimit 123456789 5</code>\n"
        f"{RLM}• نامحدود کردن یک کاربر:\n"
        f"{RLM}  <code>/setlimit 123456789 unlimited</code>\n"
        f"{RLM}• بازگشت به سهمیه هفتگی پیش‌فرض:\n"
        f"{RLM}  <code>/setlimit 123456789 reset</code>\n"
        f"{RLM}• مشاهده کامل وضعیت و لینک‌های کاربر:\n"
        f"{RLM}  <code>/user 123456789</code>"
    )


def _render_user_inspection(info: dict) -> str:
    u = info["user"]
    qo = info.get("override")
    uid = int(u["telegram_id"])
    name = html.escape(str(u.get("first_name") or "—"), quote=True)
    uname = f"@{html.escape(str(u['username']), quote=True)}" if u.get("username") else "—"
    override_val = qo.get("daily_limit_override") if qo else None
    blocked = bool(u.get("is_banned")) or bool(qo and qo.get("is_blocked"))
    badge = _fmt_limit_badge(override_val, blocked)
    usage = info["usage"]
    lines = [
        f"{RLM}👤 <b>بازرسی کاربر</b> <code>{uid}</code>\n",
        f"{RLM}• نام: <b>{name}</b> ({uname})",
        f"{RLM}• وضعیت سهمیه: <b>{badge}</b>",
        f"{RLM}• پردازش امروز / کل: <b>{info['jobs_today']}</b> / <b>{info['total_jobs']}</b>",
        f"{RLM}• مصرف کل: <b>{usage['total_in']:,}</b>→<b>{usage['total_out']:,}</b> tok (${usage['total_cost_usd']:.5f})",
        f"{RLM}• آخرین فعالیت: {format_short_date(u.get('last_seen_at'))}",
    ]
    recent = info.get("recent_jobs") or []
    if recent:
        lines.append(f"\n{RLM}<b>آخرین ارسال‌ها:</b>")
        for r in recent:
            lbl = html.escape(str(r.get("source_label") or r.get("source_type") or "—")[:42], quote=True)
            lines.append(
                f"{RLM}• #{r['id']} [{html.escape(str(r['state']), quote=True)}] — <code>{lbl}</code>"
            )
    return "\n".join(lines)


async def _safe_edit(cb: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    msg = cb.message
    if not isinstance(msg, Message):
        return
    try:
        await msg.edit_text(
            text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _safe_cb_answer(cb: CallbackQuery, text: str | None = None, *, alert: bool = False) -> None:
    with contextlib.suppress(TelegramBadRequest):
        if text is None:
            await cb.answer()
        else:
            await cb.answer(text, show_alert=alert)


@router.message(Command("admin"))
async def cmd_admin(
    message: Message,
    repo: Repository,
    settings: Settings,
    bot: Bot | None = None,
) -> None:
    if message.from_user is None or not settings.is_admin(message.from_user.id):
        await message.answer(_DENIED_TEXT, parse_mode="HTML")
        return
    text = _render_admin_home()
    kb = build_admin_hub_keyboard()
    if bot is not None:
        await replace_panel(bot, repo, int(message.from_user.id), message.chat.id, text, kb)
        return
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.message(Command("setlimit"))
async def cmd_setlimit(
    message: Message,
    repo: Repository,
    settings: Settings,
) -> None:
    if message.from_user is None or not settings.is_admin(message.from_user.id):
        await message.answer(_DENIED_TEXT, parse_mode="HTML")
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit():
        await message.answer(
            f"{RLM}⚠️ فرمت صحیح: <code>/setlimit &lt;user_id&gt; &lt;n|unlimited|reset&gt;</code>",
            parse_mode="HTML",
        )
        return
    target_uid = int(parts[1])
    raw_val = parts[2].strip().lower()
    if raw_val == "unlimited":
        override: int | None = -1
        label = "♾ نامحدود"
    elif raw_val == "reset":
        override = None
        label = "پیش‌فرض هفتگی"
    elif raw_val.isdigit():
        override = int(raw_val)
        label = f"روزانه {override}"
    else:
        await message.answer(
            f"{RLM}⚠️ مقدار نامعتبر. فقط عدد غیرمنفی، <code>unlimited</code> یا <code>reset</code> مجاز است.",
            parse_mode="HTML",
        )
        return

    if await repo.get_user(target_uid) is None:
        await repo.upsert_user(target_uid, None, None, default_quota=settings.weekly_quota_default)
    await repo.set_user_limit_override(target_uid, override)
    await message.answer(
        f"{RLM}✅ لیمیت کاربر <code>{target_uid}</code> روی <b>{label}</b> تنظیم شد.",
        parse_mode="HTML",
    )


@router.message(Command("user"))
async def cmd_user(
    message: Message,
    repo: Repository,
    settings: Settings,
    bot: Bot | None = None,
) -> None:
    if message.from_user is None or not settings.is_admin(message.from_user.id):
        await message.answer(_DENIED_TEXT, parse_mode="HTML")
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer(
            f"{RLM}⚠️ فرمت صحیح: <code>/user &lt;user_id&gt;</code>",
            parse_mode="HTML",
        )
        return
    target_uid = int(parts[1])
    info = await repo.get_admin_user_inspection(target_uid)
    if info is None:
        await message.answer(f"{RLM}ℹ️ کاربری با شناسه <code>{target_uid}</code> یافت نشد.", parse_mode="HTML")
        return
    qo = info.get("override")
    blocked = bool(info["user"].get("is_banned")) or bool(qo and qo.get("is_blocked"))
    text = _render_user_inspection(info)
    kb = build_admin_user_keyboard(target_uid, is_blocked=blocked)
    if bot is not None:
        await replace_panel(bot, repo, int(message.from_user.id), message.chat.id, text, kb)
        return
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(lambda c: parse_admin_callback(c.data) is not None)
async def handle_admin_callback(
    callback: CallbackQuery,
    repo: Repository,
    settings: Settings,
) -> None:
    if callback.from_user is None or not settings.is_admin(callback.from_user.id):
        await _safe_cb_answer(callback, "دسترسی مجاز نیست.", alert=True)
        return
    route = parse_admin_callback(callback.data)
    if route is None or not isinstance(callback.message, Message):
        await _safe_cb_answer(callback)
        return

    admin_uid = int(callback.from_user.id)
    if isinstance(getattr(callback.message, "message_id", None), int):
        await track_message(repo, admin_uid, callback.message.chat.id, callback.message.message_id, "panel")

    if route.action == "home":
        await _safe_edit(callback, _render_admin_home(), build_admin_hub_keyboard())
        await _safe_cb_answer(callback)
        return

    if route.action == "users":
        rows = await repo.list_recent_users(10)
        await _safe_edit(callback, _render_recent_users(rows), build_admin_sub_keyboard("adm:users"))
        await _safe_cb_answer(callback)
        return

    if route.action == "jobs":
        rows = await repo.list_recent_jobs_admin(12)
        await _safe_edit(callback, _render_recent_jobs(rows), build_admin_sub_keyboard("adm:jobs"))
        await _safe_cb_answer(callback)
        return

    if route.action == "usage":
        report = await repo.get_usage_report(user_id=None)
        per_user = await repo.get_usage_by_user(10)
        await _safe_edit(
            callback,
            _render_admin_usage(report, per_user),
            build_admin_sub_keyboard("adm:usage"),
        )
        await _safe_cb_answer(callback)
        return

    if route.action == "limits":
        await _safe_edit(callback, _render_limits_guide(), build_admin_sub_keyboard("adm:limits"))
        await _safe_cb_answer(callback)
        return

    if route.action == "user" and route.user_id is not None:
        info = await repo.get_admin_user_inspection(route.user_id)
        if info is None:
            await _safe_cb_answer(callback, "کاربر یافت نشد.", alert=True)
            return
        qo = info.get("override")
        blocked = bool(info["user"].get("is_banned")) or bool(qo and qo.get("is_blocked"))
        await _safe_edit(
            callback,
            _render_user_inspection(info),
            build_admin_user_keyboard(route.user_id, is_blocked=blocked),
        )
        await _safe_cb_answer(callback)
        return

    if route.action == "lim" and route.user_id is not None:
        override = -1 if route.value == "unl" else None
        await repo.set_user_limit_override(route.user_id, override)
        info = await repo.get_admin_user_inspection(route.user_id)
        if info is not None:
            qo = info.get("override")
            blocked = bool(info["user"].get("is_banned")) or bool(qo and qo.get("is_blocked"))
            await _safe_edit(
                callback,
                _render_user_inspection(info),
                build_admin_user_keyboard(route.user_id, is_blocked=blocked),
            )
        await _safe_cb_answer(callback, "✅ لیمیت بروزرسانی شد.")
        return

    if route.action == "blk" and route.user_id is not None:
        if settings.is_admin(route.user_id):
            await _safe_cb_answer(callback, "امکان مسدود کردن ادمین وجود ندارد.", alert=True)
            return
        blocked_flag = route.value == "1"
        await repo.set_user_blocked(route.user_id, blocked_flag)
        info = await repo.get_admin_user_inspection(route.user_id)
        if info is not None:
            await _safe_edit(
                callback,
                _render_user_inspection(info),
                build_admin_user_keyboard(route.user_id, is_blocked=blocked_flag),
            )
        await _safe_cb_answer(callback, "وضعیت کاربر بروزرسانی شد.")
        return

    await _safe_cb_answer(callback)
