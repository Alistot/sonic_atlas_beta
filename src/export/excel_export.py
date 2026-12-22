"""Excel 导出：三张表（专辑总表 / 评价明细 / 统计），带样式与冻结表头。"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from albumdb import store as db
from .. import config
from ..knowledge_base.knowledge_base import KnowledgeBase

HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
ALT_FILL = PatternFill("solid", fgColor="F2F7FB")


def _style_header(ws, ncol: int) -> None:
    for c in range(1, ncol + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"
    ws.row_dimensions[1].height = 22


def _autofit(ws, widths: dict[str, int]) -> None:
    for idx, w in widths.items():
        ws.column_dimensions[idx].width = w


def _zebra(ws, ncol: int) -> None:
    for r in range(2, ws.max_row + 1):
        if r % 2 == 0:
            for c in range(1, ncol + 1):
                ws.cell(row=r, column=c).fill = ALT_FILL
        for c in range(1, ncol + 1):
            ws.cell(row=r, column=c).border = BORDER
            ws.cell(row=r, column=c).alignment = Alignment(vertical="top", wrap_text=(c >= 5))


def export_reviews(kb: KnowledgeBase, out_dir: Path | None = None) -> str:
    out_dir = out_dir or config.EXPORT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = kb.conn

    wb = Workbook()

    # ---- Sheet 1：专辑总表 ----
    ws = wb.active
    ws.title = "专辑总表"
    headers = ["#", "专辑", "艺人", "年份", "类型", "流派", "国家或地区", "语言",
               "MB 评分", "MB 票数", "我的评分", "评价条数", "最近评价"]
    ws.append(headers)
    rows = db.export_album_rows(conn)
    for i, r in enumerate(rows, 1):
        ws.append([i, r["title"], r["artist_display"], r["release_year"], r["primary_type"],
                   r["genres"], r["primary_country"], r["primary_language"],
                   r["mb"], r["v"], r["stars"], r["cnt"],
                   (r["last_at"] or "")[:10]])
    _style_header(ws, len(headers))
    _autofit(ws, {"A": 5, "B": 30, "C": 20, "D": 8, "E": 12, "F": 26, "G": 8, "H": 8,
                  "I": 10, "J": 9, "K": 10, "L": 10, "M": 12})
    _zebra(ws, len(headers))

    # ---- Sheet 2：评价明细 ----
    ws2 = wb.create_sheet("评价明细")
    h2 = ["评价日期", "专辑", "艺人", "我的评分", "评价原文", "维度信号", "情绪",
          "愿意再听", "最正面原话", "最负面原话", "是否改口"]
    ws2.append(h2)
    reviews = db.export_review_rows(conn)
    for r in reviews:
        ws2.append([
            (r["created_at"] or "")[:10], r["title"], r["artist_display"], r["rating"],
            r["body"], r["dims"], r["sentiment"],
            ("是" if r["would_relisten"] == 1 else ("否" if r["would_relisten"] == 0 else "")),
            r["highlight_quote"], r["complaint_quote"],
            "是" if r["supersedes_id"] else "",
        ])
    _style_header(ws2, len(h2))
    _autofit(ws2, {"A": 12, "B": 26, "C": 18, "D": 9, "E": 60, "F": 22, "G": 8,
                   "H": 9, "I": 28, "J": 28, "K": 9})
    _zebra(ws2, len(h2))

    # ---- Sheet 3：统计 ----
    ws3 = wb.create_sheet("统计")
    p = kb.analyzer.analyze()
    ws3.append(["指标", "值"])
    stat_rows = [
        ("专辑数", p.albums), ("评价数", p.reviews), ("平均星级（5 分制）", p.avg_stars),
        ("愿意再听比例", f"{int(p.would_relisten_rate * 100)}%" if p.would_relisten_rate is not None else ""),
        ("导出时间", datetime.now().astimezone().isoformat(timespec="seconds")),
        ("", ""), ("主力流派", "张数 / 均分"),
    ]
    for g in p.decisive_genres:
        stat_rows.append((f"　{g.genre}", f"{g.albums} / {g.avg_stars}"))
    stat_rows.append(("", ""))
    stat_rows.append(("最常评价的维度", "提及次数 / 平均倾向(-2..2)"))
    for d in p.dims:
        stat_rows.append((f"　{d.dim_zh}", f"{d.mentions} / {d.avg_polarity}"))
    for row in stat_rows:
        ws3.append(list(row))
    _style_header(ws3, 2)
    _autofit(ws3, {"A": 32, "B": 46})
    ws3.cell(row=1, column=1).font = HEADER_FONT

    fname = f"我评价过的专辑_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    path = out_dir / fname
    wb.save(path)
    return str(path)
