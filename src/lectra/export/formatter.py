"""Formatters for Telegram HTML (<=4096 UTF-16), RTL polish, .txt, .md, and .srt."""

from __future__ import annotations

import html
from typing import Any

from lectra.llm.chunker import format_hhmmss

RLM = "\u200f"
TELEGRAM_MAX_UTF16 = 4096


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _srt_timestamp(seconds: float) -> str:
    ms_total = max(0, round(seconds * 1000))
    h, rem = divmod(ms_total, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=False)


def format_duration_fa(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h} ساعت و {m} دقیقه"
    if m > 0:
        return f"{m} دقیقه و {s} ثانیه"
    return f"{s} ثانیه"


def split_html_message(text: str, max_utf16: int = TELEGRAM_MAX_UTF16) -> list[str]:
    """Splits text safely into chunks <= max_utf16 code units along line boundaries."""
    if utf16_len(text) <= max_utf16:
        return [text]
    parts: list[str] = []
    cur_lines: list[str] = []
    cur_len = 0
    for line in text.split("\n"):
        line_len = utf16_len(line) + 1
        if cur_lines and cur_len + line_len > max_utf16:
            parts.append("\n".join(cur_lines))
            cur_lines = []
            cur_len = 0
        if utf16_len(line) > max_utf16:
            # Hard wrap ultra-long single line cleanly by code point
            chunk = ""
            for ch in line:
                if utf16_len(chunk + ch) > max_utf16:
                    parts.append(chunk)
                    chunk = ch
                else:
                    chunk += ch
            if chunk:
                cur_lines.append(chunk)
                cur_len = utf16_len(chunk) + 1
        else:
            cur_lines.append(line)
            cur_len += line_len
    if cur_lines:
        parts.append("\n".join(cur_lines))
    return parts


def format_html_summary(
    key_points_json: dict[str, Any],
    *,
    detected_lang: str,
    duration_sec: float,
    cache_hit_level: int = 0,
    max_utf16: int = TELEGRAM_MAX_UTF16,
) -> str:
    """Renders compact, HTML-escaped Persian RTL summary strictly within Telegram's 4096 limit."""
    title = _esc(key_points_json.get("title_fa", "گزارش جلسه"))
    summary = _esc(key_points_json.get("executive_summary_fa", ""))
    lang_label = "فارسی" if detected_lang.startswith("fa") else _esc(detected_lang)
    cache_tag = " · از حافظه" if cache_hit_level > 0 else ""

    header = (
        f"{RLM}🎓 <b>{title}</b>\n"
        f"{RLM}⏱ مدت: {format_duration_fa(duration_sec)} · زبان: {lang_label}{cache_tag}\n\n"
    )
    parts = [header]
    if summary:
        parts.append(f"{RLM}📝 <b>خلاصه اجرایی:</b>\n{RLM}{summary}\n\n")

    sections = key_points_json.get("sections") or []
    if sections:
        parts.append(f"{RLM}🔑 <b>نکات کلیدی:</b>\n")
        for sec in sections[:8]:
            ts = _esc(sec.get("timestamp", ""))
            heading = _esc(sec.get("heading", ""))
            ts_prefix = f"<code>[{ts}]</code> " if ts else ""
            block = f"{RLM}• {ts_prefix}<b>{heading}</b>\n"
            for b in (sec.get("bullets") or [])[:4]:
                block += f"{RLM}  – {_esc(b)}\n"
            parts.append(block)

    terms = key_points_json.get("technical_terms") or []
    if terms:
        term_str = "، ".join(
            f"{_esc(t.get('fa', ''))} (<code>{_esc(t.get('term', ''))}</code>)"
            for t in terms[:6]
            if t.get("term") or t.get("fa")
        )
        if term_str:
            parts.append(f"\n{RLM}📚 <b>اصطلاحات مهم:</b> {term_str}\n")

    footer = f"\n{RLM}⬇️ برای دریافت متن کامل، SRT، ترجمه، نکات امتحانی و جزوه SI از دکمه‌های زیر استفاده کنید."

    # Assemble safely under max_utf16
    body = ""
    budget = max_utf16 - utf16_len(footer) - 16
    for chunk in parts:
        if utf16_len(body) + utf16_len(chunk) <= budget:
            body += chunk
        else:
            remaining = budget - utf16_len(body)
            if remaining > 40:
                clipped = ""
                for ch in chunk:
                    if utf16_len(clipped + ch) >= remaining - 3:
                        break
                    clipped += ch
                body += clipped.rstrip() + "…"
            break
    return body.rstrip() + "\n" + footer


def artifact_to_markdown(task_mode: str, data: dict[str, Any]) -> str:
    title = data.get("title_fa", "خروجی جلسه")
    lines = [f"# {title}", ""]
    if task_mode == "key_points":
        if data.get("executive_summary_fa"):
            lines += ["## خلاصه اجرایی", data["executive_summary_fa"], ""]
        for sec in data.get("sections") or []:
            ts = f"[{sec['timestamp']}] " if sec.get("timestamp") else ""
            lines.append(f"## {ts}{sec.get('heading', '')}")
            for b in sec.get("bullets") or []:
                lines.append(f"- {b}")
            lines.append("")
        if data.get("technical_terms"):
            lines.append("## واژه‌نامه اصطلاحات")
            for t in data["technical_terms"]:
                lines.append(f"- **{t.get('term', '')}** ({t.get('fa', '')}): {t.get('note', '')}")
    elif task_mode == "exam_points":
        if data.get("high_yield_topics"):
            lines.append("## مباحث پرتکرار امتحان")
            lines += [f"- {x}" for x in data["high_yield_topics"]] + [""]
        if data.get("formulas_or_definitions"):
            lines.append("## تعاریف و فرمول‌های مهم")
            lines += [f"- {x}" for x in data["formulas_or_definitions"]] + [""]
        if data.get("high_yield_questions"):
            lines.append("## سوالات احتمالی")
            for q in data["high_yield_questions"]:
                ts = f" [{q['timestamp']}]" if q.get("timestamp") else ""
                lines.append(f"- **سوال{ts}:** {q.get('question', '')}")
                if q.get("answer_hint"):
                    lines.append(f"  - *راهنمای پاسخ:* {q['answer_hint']}")
    elif task_mode == "si_digest":
        if data.get("core_idea_fa"):
            lines += ["## ایده مرکزی", data["core_idea_fa"], ""]
        if data.get("prerequisites"):
            lines.append("## پیش‌نیازها")
            lines += [f"- {x}" for x in data["prerequisites"]] + [""]
        for sec in data.get("worked_steps") or []:
            ts = f"[{sec['timestamp']}] " if sec.get("timestamp") else ""
            lines.append(f"## {ts}{sec.get('heading', '')}")
            lines += [f"- {b}" for b in sec.get("bullets") or []] + [""]
        if data.get("common_pitfalls"):
            lines.append("## اشتباهات رایج")
            lines += [f"- {x}" for x in data["common_pitfalls"]] + [""]
        if data.get("self_check"):
            lines.append("## خودارزیابی")
            lines += [f"- {x}" for x in data["self_check"]]
    elif task_mode == "translation_fa":
        for p in data.get("paragraphs") or []:
            ts = format_hhmmss(float(p.get("start_sec", 0.0)))
            lines.append(f"[{ts}] {p.get('text_fa', '')}")
            lines.append("")
    return "\n".join(lines).strip() + "\n"


def export_txt(text: str) -> bytes:
    return text.encode("utf-8")


def export_md(title: str, text: str) -> bytes:
    return f"# {title}\n\n{text.strip()}\n".encode()


def export_srt(segments: list[dict[str, Any]]) -> bytes:
    blocks: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        start = _srt_timestamp(float(seg.get("start_sec", 0.0)))
        end = _srt_timestamp(float(seg.get("end_sec", 0.0)))
        txt = str(seg.get("text", "")).strip()
        if txt:
            blocks.append(f"{idx}\n{start} --> {end}\n{txt}")
    return ("\n\n".join(blocks) + "\n").encode("utf-8")


def export_timestamped_txt(segments: list[dict[str, Any]]) -> bytes:
    lines = [
        f"[{format_hhmmss(float(seg.get('start_sec', 0.0)))}] {str(seg.get('text', '')).strip()}"
        for seg in segments
        if str(seg.get("text", "")).strip()
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")
