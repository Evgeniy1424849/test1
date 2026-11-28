"""Медицинский PDF-отчёт для врача: приём лекарств, давление/пульс, жалобы и тон за 7/30 дней."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from fpdf import FPDF
from fpdf.enums import XPos, YPos
from fpdf.fonts import FontFace

from .ai import TONES, AIService
from .db import Database, parse_dt

FONT_DIR = Path(__file__).parent / "assets" / "fonts"
DISCLAIMER = "Информация носит справочный характер и не заменяет очную консультацию врача."

ACCENT = (31, 122, 92)
INK = (24, 35, 31)
MUTED = (93, 107, 102)
LINE = (213, 221, 217)
WARN = (181, 72, 31)


@dataclass
class ReportData:
    patient: str
    family: str
    start: date
    end: date
    meds: list[dict[str, Any]]
    logs: list[dict[str, Any]]
    vitals: list[dict[str, Any]]
    checkins: list[dict[str, Any]]
    events: list[dict[str, Any]]
    sos: list[dict[str, Any]]

    def adherence(self) -> list[dict[str, Any]]:
        rows: dict[int, dict[str, Any]] = {}
        for l in self.logs:
            r = rows.setdefault(l["medication_id"], {"name": l["med_name"], "dosage": l["dosage"],
                                                     "taken": 0, "missed": 0, "late": 0})
            if l["status"] == "taken":
                r["taken"] += 1
                if l["responded_at"] and parse_dt(l["responded_at"]) - parse_dt(l["scheduled_time"]) > timedelta(minutes=45):
                    r["late"] += 1
            elif l["status"] == "missed":
                r["missed"] += 1
        for r in rows.values():
            total = r["taken"] + r["missed"]
            r["pct"] = round(100 * r["taken"] / total) if total else None
        return sorted(rows.values(), key=lambda r: r["name"])

    def totals(self) -> tuple[int, int]:
        taken = sum(1 for l in self.logs if l["status"] == "taken")
        missed = sum(1 for l in self.logs if l["status"] == "missed")
        return taken, missed

    def bp_stats(self) -> dict[str, Any] | None:
        bp = [(v["systolic"], v["diastolic"]) for v in self.vitals if v["systolic"]]
        if not bp:
            return None
        s = [x for x, _ in bp]
        d = [y for _, y in bp]
        return {"n": len(bp), "avg": (round(sum(s) / len(s)), round(sum(d) / len(d))),
                "max": (max(s), max(d)), "min": (min(s), min(d)),
                "high": sum(1 for x, y in bp if x >= 140 or y >= 90)}

    def as_text(self) -> str:
        """Плоское описание для ИИ-резюме."""
        taken, missed = self.totals()
        lines = [f"Пациент: {self.patient}. Период: {self.start:%d.%m.%Y}–{self.end:%d.%m.%Y}.",
                 f"Приёмов: принято {taken}, пропущено {missed}."]
        for a in self.adherence():
            lines.append(f"- {a['name']}: принято {a['taken']}, пропущено {a['missed']}, с опозданием {a['late']}")
        bp = self.bp_stats()
        if bp:
            lines.append(f"Давление: {bp['n']} измерений, среднее {bp['avg'][0]}/{bp['avg'][1]}, "
                         f"макс {bp['max'][0]}/{bp['max'][1]}, ≥140/90: {bp['high']} раз.")
        for c in self.checkins:
            lines.append(f"- {c['created_at'][:16]}: {c['transcript_or_text'][:200]} (тон: {c['tone'] or '—'})")
        if self.sos:
            lines.append(f"Экстренных вызовов: {len(self.sos)}.")
        return "\n".join(lines)


async def collect(db: Database, family_id: int, end: date, days: int) -> ReportData:
    start = end - timedelta(days=days - 1)
    family = await db.get_family(family_id)
    parents = await db.family_members(family_id, "parent")
    return ReportData(
        patient=", ".join(p["full_name"] for p in parents) or "—",
        family=family["name"] if family else "",
        start=start, end=end,
        meds=await db.list_medications(family_id),
        logs=await db.logs_between(family_id, start, end),
        vitals=await db.vitals_between(family_id, start, end),
        checkins=await db.checkins_between(family_id, start, end),
        events=await db.events_between(family_id, start, end + timedelta(days=30)),
        sos=await db.sos_between(family_id, start, end),
    )


class _PDF(FPDF):
    footer_text = ""

    def footer(self) -> None:
        self.set_y(-14)
        self.set_font("DejaVu", size=7.5)
        self.set_text_color(*MUTED)
        self.cell(0, 5, f"{self.footer_text}   ·   стр. {self.page_no()}/{{nb}}", align="C")


def _vitals_str(v: dict[str, Any]) -> tuple[str, str, str]:
    bp = f"{v['systolic']}/{v['diastolic']}" if v["systolic"] else "—"
    pulse = str(v["pulse"]) if v["pulse"] else "—"
    other = []
    if v["sugar"] is not None:
        other.append(f"сахар {v['sugar']}")
    if v["temperature"] is not None:
        other.append(f"t {v['temperature']}°")
    return bp, pulse, ", ".join(other) or "—"


def render_pdf(data: ReportData, summary: str | None, generated: datetime) -> bytes:
    pdf = _PDF(format="A4")
    pdf.add_font("DejaVu", "", str(FONT_DIR / "DejaVuSans.ttf"))
    pdf.add_font("DejaVu", "B", str(FONT_DIR / "DejaVuSans-Bold.ttf"))
    pdf.footer_text = f"Сформировано {generated:%d.%m.%Y %H:%M} · Семейный ИИ-координатор"
    pdf.set_auto_page_break(True, margin=18)
    pdf.set_margins(16, 16, 16)
    pdf.alias_nb_pages()
    pdf.add_page()
    W = pdf.epw

    def h1(text: str) -> None:
        pdf.set_font("DejaVu", "B", 17)
        pdf.set_text_color(*INK)
        pdf.multi_cell(W, 8, text, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def h2(text: str) -> None:
        pdf.ln(4)
        pdf.set_font("DejaVu", "B", 11.5)
        pdf.set_text_color(*ACCENT)
        pdf.cell(W, 7, text.upper(), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_draw_color(*ACCENT)
        pdf.set_line_width(0.4)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + W, pdf.get_y())
        pdf.ln(2)

    def para(text: str, size: float = 9.5, color: tuple = INK) -> None:
        pdf.set_font("DejaVu", "", size)
        pdf.set_text_color(*color)
        pdf.multi_cell(W, 5, text, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def table(headers: list[str], rows: list[list[str]], widths: list[float], highlight: set[int] | None = None) -> None:
        pdf.set_font("DejaVu", "", 8.5)
        pdf.set_text_color(*INK)
        pdf.set_draw_color(*LINE)
        pdf.set_line_width(0.2)
        head = FontFace(emphasis="BOLD", fill_color=(228, 239, 233), color=INK)
        warn = FontFace(color=WARN)
        with pdf.table(col_widths=[w * W for w in widths], text_align="LEFT", line_height=5,
                       borders_layout="HORIZONTAL_LINES", first_row_as_headings=False) as t:
            r = t.row()
            for h in headers:
                r.cell(h, style=head)
            for i, row in enumerate(rows):
                r = t.row()
                for c in row:
                    r.cell(c, style=warn if highlight and i in highlight else None)
        pdf.ln(1)

    # --- Шапка
    h1("Дневник пациента для врача")
    para(f"Пациент: {data.patient}", 10.5)
    para(f"Период наблюдения: {data.start:%d.%m.%Y} — {data.end:%d.%m.%Y} "
         f"({(data.end - data.start).days + 1} дн.)", 10.5)
    para("Данные собраны Telegram-ботом: отметки о приёме лекарств, сообщения и голосовые "
         "о самочувствии с расшифровкой. " + DISCLAIMER, 8.5, MUTED)

    taken, missed = data.totals()
    total = taken + missed
    bp = data.bp_stats()

    # --- Сводка
    h2("Сводка")
    facts = [f"Приверженность лечению: {round(100 * taken / total)}% ({taken} из {total} приёмов)" if total
             else "Приёмы лекарств за период не зафиксированы"]
    if bp:
        facts.append(f"Давление: {bp['n']} измер., среднее {bp['avg'][0]}/{bp['avg'][1]}, "
                     f"максимум {bp['max'][0]}/{bp['max'][1]}, ≥140/90 — {bp['high']} раз")
    pulses = [v["pulse"] for v in data.vitals if v["pulse"]]
    if pulses:
        facts.append(f"Пульс: среднее {round(sum(pulses) / len(pulses))}, диапазон {min(pulses)}–{max(pulses)}")
    symptoms = Counter(s for c in data.checkins for s in c["symptoms"])
    if symptoms:
        facts.append("Частые жалобы: " + ", ".join(f"{s} ({n})" for s, n in symptoms.most_common(5)))
    if data.sos:
        facts.append(f"Экстренные вызовы («Срочно детям»): {len(data.sos)}")
    for f in facts:
        para("•  " + f)
    if summary:
        pdf.ln(1)
        para("Резюме (сгенерировано ИИ по данным дневника):", 8.5, MUTED)
        para(summary)

    # --- Назначения
    h2("Текущие назначения")
    if data.meds:
        table(["Препарат", "Дозировка", "Время приёма", "Указания"],
              [[m["name"], m["dosage"] or "—", ", ".join(m["schedule_times"]), m["instructions"] or "—"] for m in data.meds],
              [0.28, 0.17, 0.22, 0.33])
    else:
        para("Назначений нет.")

    # --- Приём лекарств
    h2("Приём лекарств")
    adh = data.adherence()
    if adh:
        table(["Препарат", "Принято", "Пропущено", "С опозданием", "Выполнение"],
              [[a["name"], str(a["taken"]), str(a["missed"]), str(a["late"]),
                f"{a['pct']}%" if a["pct"] is not None else "—"] for a in adh],
              [0.34, 0.14, 0.16, 0.18, 0.18],
              highlight={i for i, a in enumerate(adh) if a["pct"] is not None and a["pct"] < 80})
        misses = [l for l in data.logs if l["status"] == "missed"]
        if misses:
            pdf.ln(2)
            para("Пропущенные приёмы: " + "; ".join(
                f"{parse_dt(l['scheduled_time']):%d.%m %H:%M} {l['med_name']}" for l in misses[:40]), 8.5, MUTED)
    else:
        para("Нет данных.")

    # --- Показатели
    h2("Давление, пульс и другие показатели")
    if data.vitals:
        rows, hi = [], set()
        for i, v in enumerate(data.vitals):
            b, p, o = _vitals_str(v)
            rows.append([f"{parse_dt(v['measured_at']):%d.%m.%Y %H:%M}", b, p, o])
            if v["systolic"] and (v["systolic"] >= 140 or v["diastolic"] >= 90):
                hi.add(i)
        table(["Дата и время", "АД, мм рт. ст.", "Пульс", "Прочее"], rows, [0.3, 0.22, 0.16, 0.32], hi)
        para("Красным выделены значения АД ≥ 140/90.", 7.5, MUTED)
    else:
        para("Показатели за период не сообщались.")

    # --- Самочувствие
    h2("Самочувствие и жалобы")
    if data.checkins:
        rows = []
        for c in data.checkins:
            tone = TONES.get(c["tone"], ("—", ""))[0] if c["tone"] else "—"
            src = "голос" if c["is_voice"] else "текст"
            rows.append([f"{parse_dt(c['created_at']):%d.%m %H:%M}", f"{c['transcript_or_text']} ({src})",
                         ", ".join(c["symptoms"]) or "—", tone])
        table(["Дата", "Сообщение", "Симптомы", "Тон"], rows, [0.13, 0.5, 0.22, 0.15])
        para("Тон оценивается ИИ по словам сообщения и носит вспомогательный характер.", 7.5, MUTED)
    else:
        para("Сообщений о самочувствии не было.")

    upcoming = [e for e in data.events]
    if upcoming:
        h2("Визиты и события")
        for e in upcoming:
            para(f"•  {parse_dt(e['event_time']):%d.%m.%Y %H:%M} — {e['title']}")

    return bytes(pdf.output())


async def build_doctor_report(
    db: Database, ai: AIService, family_id: int, days: int, now: datetime
) -> tuple[bytes, str, ReportData]:
    data = await collect(db, family_id, now.date(), days)
    summary = await ai.doctor_summary(data.as_text()) if (data.logs or data.checkins) else None
    pdf = render_pdf(data, summary, now)
    filename = f"dnevnik_{data.start:%Y%m%d}-{data.end:%Y%m%d}.pdf"
    return pdf, filename, data
