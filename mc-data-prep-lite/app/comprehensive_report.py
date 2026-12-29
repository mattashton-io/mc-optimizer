from collections import Counter
import datetime
import io
import json
import math
import os
import re
import textwrap
import time
from typing import Any

import google.auth
import google.auth.transport.requests
import numpy as np
import pandas as pd
import requests
from google.adk.tools import ToolContext
from google.cloud import migrationcenter_v1
from google.genai import types

from .app_utils.gcs_utils import get_bucket_name, write_gcs_bytes
from .app_utils.project_utils import get_project_id
from .assign_groups import USE_CASE_GROUP_METADATA, classify_asset_use_cases
from .export_data import (
    VMRecord,
    _asset_to_vm_record,
    _pdf_escape,
    compute_specs_metrics,
)

# Palette (Google Cloud / Executive Navy aesthetic)
_NAVY = (0.08, 0.19, 0.36)
_BLUE = (0.13, 0.44, 0.82)
_TEAL = (0.09, 0.58, 0.52)
_AMBER = (0.85, 0.55, 0.10)
_CORAL = (0.80, 0.24, 0.22)
_PURPLE = (0.43, 0.30, 0.72)
_GREEN = (0.16, 0.55, 0.32)
_SLATE = (0.42, 0.47, 0.54)
_LIGHT_BG = (0.95, 0.97, 1.00)
_SOFT_GRAY = (0.93, 0.95, 0.97)
_BORDER = (0.80, 0.85, 0.92)
_DARK_TXT = (0.11, 0.14, 0.19)
_MUTED_TXT = (0.34, 0.39, 0.46)


class _ExecutiveVectorPDF:
    """Pure-Python multi-page vector PDF builder with donut charts, bar/grouped/stacked charts,
    2D bubble/scatter plots, KPI cards, tables, and wrapped discovery cards."""

    def __init__(self, width: int = 612, height: int = 792) -> None:
        self.width = width
        self.height = height
        self.pages: list[list[str]] = [[]]

    @property
    def cmds(self) -> list[str]:
        return self.pages[-1]

    def new_page(self) -> None:
        self.pages.append([])

    def _y(self, y_top: float) -> float:
        return self.height - y_top

    def rect(
        self,
        x: float,
        y_top: float,
        w: float,
        h: float,
        fill_rgb: tuple[float, float, float] | None = None,
        stroke_rgb: tuple[float, float, float] | None = None,
        line_w: float = 0.5,
    ) -> None:
        y = self.height - y_top - h
        self.cmds.append("q")
        if fill_rgb:
            self.cmds.append(f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg")
        if stroke_rgb:
            self.cmds.append(
                f"{stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG {line_w:.2f} w"
            )
        op = "B" if (fill_rgb and stroke_rgb) else ("f" if fill_rgb else "S")
        self.cmds.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re {op}")
        self.cmds.append("Q")

    def line(
        self,
        x1: float,
        y1_top: float,
        x2: float,
        y2_top: float,
        rgb: tuple[float, float, float] = _BORDER,
        line_w: float = 0.6,
        dashed: bool = False,
    ) -> None:
        self.cmds.append("q")
        self.cmds.append(f"{rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} RG {line_w:.2f} w")
        if dashed:
            self.cmds.append("[3 2] 0 d")
        self.cmds.append(
            f"{x1:.2f} {self._y(y1_top):.2f} m {x2:.2f} {self._y(y2_top):.2f} l S"
        )
        self.cmds.append("Q")

    def polygon(
        self,
        points: list[tuple[float, float]],
        fill_rgb: tuple[float, float, float] | None = None,
        stroke_rgb: tuple[float, float, float] | None = None,
        line_w: float = 0.5,
    ) -> None:
        if len(points) < 3:
            return
        self.cmds.append("q")
        if fill_rgb:
            self.cmds.append(f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg")
        if stroke_rgb:
            self.cmds.append(
                f"{stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG {line_w:.2f} w"
            )
        p0 = points[0]
        path_parts = [f"{p0[0]:.2f} {self._y(p0[1]):.2f} m"]
        for px, py in points[1:]:
            path_parts.append(f"{px:.2f} {self._y(py):.2f} l")
        path_parts.append("h")
        op = "B" if (fill_rgb and stroke_rgb) else ("f" if fill_rgb else "S")
        self.cmds.append(" ".join(path_parts) + f" {op}")
        self.cmds.append("Q")

    def circle(
        self,
        cx: float,
        cy_top: float,
        r: float,
        fill_rgb: tuple[float, float, float] | None = None,
        stroke_rgb: tuple[float, float, float] | None = None,
        line_w: float = 0.6,
        segments: int = 28,
    ) -> None:
        pts = [
            (
                cx + r * math.cos(2 * math.pi * i / segments),
                cy_top + r * math.sin(2 * math.pi * i / segments),
            )
            for i in range(segments)
        ]
        self.polygon(pts, fill_rgb=fill_rgb, stroke_rgb=stroke_rgb, line_w=line_w)

    def text(
        self,
        x: float,
        y_top: float,
        content: str,
        size: float = 8.5,
        bold: bool = False,
        rgb: tuple[float, float, float] = _DARK_TXT,
    ) -> None:
        y = self._y(y_top)
        font_tag = "/F2" if bold else "/F1"
        self.cmds.append("q")
        self.cmds.append(f"{rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg")
        self.cmds.append(
            f"BT {font_tag} {size:.1f} Tf {x:.2f} {y:.2f} Td ({_pdf_escape(content)}) Tj ET"
        )
        self.cmds.append("Q")

    def wrapped_text(
        self,
        x: float,
        y_top: float,
        content: str,
        max_chars: int,
        size: float = 8.0,
        leading: float = 10.5,
        bold: bool = False,
        rgb: tuple[float, float, float] = _DARK_TXT,
        max_lines: int | None = None,
    ) -> float:
        lines = textwrap.wrap(content, width=max_chars) or [""]
        if max_lines and len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = lines[-1][: max(0, max_chars - 3)].rstrip() + "..."
        curr = y_top
        for ln in lines:
            self.text(x, curr, ln, size=size, bold=bold, rgb=rgb)
            curr += leading
        return curr

    def draw_page_header(
        self, title: str, subtitle: str, height: float = 48.0
    ) -> None:
        self.rect(0, 0, self.width, height, fill_rgb=_NAVY)
        self.rect(0, height - 3, self.width, 3, fill_rgb=_BLUE)
        self.text(28, 22, title, size=12.5, bold=True, rgb=(1.0, 1.0, 1.0))
        self.text(28, 37, subtitle, size=8.0, rgb=(0.82, 0.90, 0.98))

    def draw_donut_chart(
        self,
        cx: float,
        cy_top: float,
        outer_r: float,
        inner_r: float,
        slices: list[tuple[str, float, tuple[float, float, float]]],
        center_val: str,
        center_sub: str,
        legend_x: float,
        legend_y_top: float,
    ) -> None:
        total = sum(v for _, v, _ in slices if v > 0)
        if total <= 0:
            self.circle(cx, cy_top, outer_r, fill_rgb=_SOFT_GRAY)
            self.circle(cx, cy_top, inner_r, fill_rgb=(1.0, 1.0, 1.0))
            return

        start_angle = -math.pi / 2.0
        for _, val, color in slices:
            if val <= 0:
                continue
            sweep = (val / total) * 2.0 * math.pi
            steps = max(4, int(math.ceil(abs(sweep) / (math.pi / 24.0))))
            pts = [(cx, cy_top)]
            for s in range(steps + 1):
                ang = start_angle + sweep * (s / steps)
                pts.append(
                    (cx + outer_r * math.cos(ang), cy_top + outer_r * math.sin(ang))
                )
            self.polygon(pts, fill_rgb=color, stroke_rgb=(1.0, 1.0, 1.0), line_w=0.8)
            start_angle += sweep

        # Inner cutout
        self.circle(cx, cy_top, inner_r, fill_rgb=(1.0, 1.0, 1.0))
        self.text(
            cx - len(center_val) * 3.1,
            cy_top + 1,
            center_val,
            size=10.5,
            bold=True,
            rgb=_NAVY,
        )
        self.text(
            cx - len(center_sub) * 2.1,
            cy_top + 12,
            center_sub,
            size=7.0,
            rgb=_MUTED_TXT,
        )

        # Legend
        ly = legend_y_top
        for label, val, color in slices:
            pct = (val / total * 100.0) if total > 0 else 0.0
            self.rect(legend_x, ly - 7, 8, 8, fill_rgb=color)
            self.text(
                legend_x + 12,
                ly,
                f"{label[:22]}: {int(round(val)):,} ({pct:.1f}%)",
                size=7.6,
                rgb=_DARK_TXT,
            )
            ly += 14.5

    def draw_horizontal_bar_chart(
        self,
        x: float,
        y_top: float,
        w: float,
        title: str,
        items: list[tuple[str, float, tuple[float, float, float]]],
        total_for_pct: float | None = None,
        label_w: float = 148.0,
        row_h: float = 15.0,
        value_suffix: str = "",
        decimals: int = 0,
    ) -> float:
        if title:
            self.text(x, y_top + 10, title, size=10.0, bold=True, rgb=_NAVY)
            curr_y = y_top + 18
        else:
            curr_y = y_top + 6
        max_v = max((v for _, v, _ in items), default=1.0)
        if max_v <= 0:
            max_v = 1.0
        bar_max_w = max(40.0, w - label_w - 102.0)
        max_label_chars = max(18, int((label_w - 8) / 4.2))

        for label, val, color in items:
            lbl_txt = (
                label
                if len(label) <= max_label_chars
                else label[: max_label_chars - 3].rstrip() + "..."
            )
            self.text(x + 2, curr_y + 9.5, lbl_txt, size=7.8, rgb=_DARK_TXT)
            self.rect(x + label_w, curr_y + 1.5, bar_max_w, 9.5, fill_rgb=_SOFT_GRAY)
            fill_w = max(2.0, (val / max_v) * bar_max_w) if val > 0 else 0.0
            if fill_w > 0:
                self.rect(x + label_w, curr_y + 1.5, fill_w, 9.5, fill_rgb=color)

            val_str = (
                f"{int(round(val)):,}{value_suffix}"
                if decimals == 0
                else f"{val:,.{decimals}f}{value_suffix}"
            )
            if total_for_pct and total_for_pct > 0:
                val_str += f" ({val / total_for_pct * 100.0:.1f}%)"
            self.text(
                x + label_w + bar_max_w + 6,
                curr_y + 9.5,
                val_str,
                size=7.6,
                bold=True,
                rgb=_NAVY,
            )
            curr_y += row_h
        return curr_y + 6

    def draw_grouped_bar_chart(
        self,
        x: float,
        y_top: float,
        w: float,
        title: str,
        groups: list[tuple[str, float, float]],
        legend_a: str,
        color_a: tuple[float, float, float],
        legend_b: str,
        color_b: tuple[float, float, float],
        label_w: float = 148.0,
        unit: str = "",
        decimals: int = 0,
        pct_mode: str = "share",
    ) -> float:
        self.text(x, y_top + 10, title, size=10.0, bold=True, rgb=_NAVY)
        # Legend on its own sub-row so it never overlaps long titles
        lx = x + 2
        ly = y_top + 23
        self.rect(lx, ly - 7, 8, 8, fill_rgb=color_a)
        self.text(lx + 11, ly, legend_a, size=7.5, bold=True, rgb=_DARK_TXT)
        lx2 = lx + max(72.0, len(legend_a) * 4.8 + 24.0)
        self.rect(lx2, ly - 7, 8, 8, fill_rgb=color_b)
        self.text(lx2 + 11, ly, legend_b, size=7.5, bold=True, rgb=_DARK_TXT)

        curr_y = y_top + 32
        max_v = max((max(a, b) for _, a, b in groups), default=1.0)
        if max_v <= 0:
            max_v = 1.0
        max_a = max((a for _, a, _ in groups), default=1.0) or 1.0
        bar_max_w = max(40.0, w - label_w - 134.0)
        max_label_chars = max(18, int((label_w - 8) / 4.3))

        for label, va, vb in groups:
            lbl_txt = (
                label
                if len(label) <= max_label_chars
                else label[: max_label_chars - 3].rstrip() + "..."
            )
            self.text(x + 2, curr_y + 11, lbl_txt, size=7.8, bold=True, rgb=_DARK_TXT)
            # Bar A
            self.rect(x + label_w, curr_y + 1, bar_max_w, 6.5, fill_rgb=_SOFT_GRAY)
            wa = max(1.5, (va / max_v) * bar_max_w) if va > 0 else 0.0
            if wa > 0:
                self.rect(x + label_w, curr_y + 1, wa, 6.5, fill_rgb=color_a)
            # Bar B
            self.rect(x + label_w, curr_y + 9, bar_max_w, 6.5, fill_rgb=_SOFT_GRAY)
            wb = max(1.5, (vb / max_v) * bar_max_w) if vb > 0 else 0.0
            if wb > 0:
                self.rect(x + label_w, curr_y + 9, wb, 6.5, fill_rgb=color_b)

            fmt = (
                (lambda v: f"{int(round(v)):,}{unit}")
                if decimals == 0
                else (lambda v: f"{v:,.{decimals}f}{unit}")
            )
            self.text(
                x + label_w + bar_max_w + 6,
                curr_y + 7,
                f"{fmt(va)} / {fmt(vb)}",
                size=7.3,
                rgb=_NAVY,
            )
            if pct_mode == "utilization":
                fleet_pct = (va / max_a * 100.0) if max_a > 0 else 0.0
                if vb > 0 and va > 0:
                    used_pct = vb / va * 100.0
                    sub_txt = f"({fleet_pct:.1f}% Fleet | {used_pct:.0f}% Used)"
                else:
                    sub_txt = f"({fleet_pct:.1f}% of Fleet | N/A Used)"
            else:
                tot = va + vb
                pct_a = (va / tot * 100.0) if tot > 0 else 0.0
                sub_txt = f"({pct_a:.0f}% {legend_a.strip()[:8]})"
            self.text(
                x + label_w + bar_max_w + 6,
                curr_y + 15.5,
                sub_txt,
                size=6.8,
                rgb=_MUTED_TXT,
            )
            curr_y += 21.0
        return curr_y + 4

    def draw_stacked_100_chart(
        self,
        x: float,
        y_top: float,
        w: float,
        title: str,
        rows: list[tuple[str, list[float]]],
        series_names: list[str],
        series_colors: list[tuple[float, float, float]],
        label_w: float = 110.0,
    ) -> float:
        self.text(x, y_top + 10, title, size=10.0, bold=True, rgb=_NAVY)
        # Legend row
        lx = x + 2
        ly = y_top + 23
        for sname, scol in zip(series_names, series_colors):
            self.rect(lx, ly - 7, 8, 8, fill_rgb=scol)
            self.text(lx + 11, ly, sname, size=7.3, rgb=_DARK_TXT)
            lx += max(72.0, len(sname) * 4.7 + 18.0)

        curr_y = y_top + 33
        bar_w = w - label_w - 6
        for row_label, vals in rows:
            tot = sum(vals)
            self.text(x + 2, curr_y + 10.5, row_label, size=7.9, bold=True, rgb=_DARK_TXT)
            cx = x + label_w
            if tot <= 0:
                self.rect(cx, curr_y + 1, bar_w, 13, fill_rgb=_SOFT_GRAY)
                self.text(
                    cx + 6,
                    curr_y + 10,
                    "No telemetry reported (0.0)",
                    size=7.0,
                    rgb=_MUTED_TXT,
                )
            else:
                for val, scol in zip(vals, series_colors):
                    if val <= 0:
                        continue
                    seg_w = (val / tot) * bar_w
                    self.rect(cx, curr_y + 1, seg_w, 13, fill_rgb=scol)
                    pct = val / tot * 100.0
                    if seg_w >= 26:
                        self.text(
                            cx + 3,
                            curr_y + 10,
                            f"{pct:.0f}%",
                            size=7.0,
                            bold=True,
                            rgb=(1.0, 1.0, 1.0),
                        )
                    cx += seg_w
            curr_y += 19.0
        return curr_y + 4

    def draw_bubble_scatter_plot(
        self,
        x: float,
        y_top: float,
        w: float,
        h: float,
        title: str,
        points: list[dict[str, Any]],
        legend_items: list[tuple[str, tuple[float, float, float]]],
    ) -> None:
        self.text(x, y_top + 10, title, size=10.0, bold=True, rgb=_NAVY)
        # Wrapped legend rows so items never clip off the right page edge
        lx = x + 2
        ly = y_top + 23
        max_lx = x + w - 4
        for lname, lcol in legend_items:
            item_w = max(84.0, len(lname) * 4.4 + 22.0)
            if lx + item_w > max_lx and lx > x + 2:
                lx = x + 2
                ly += 12.5
            self.circle(lx + 4, ly - 3, 3.6, fill_rgb=lcol)
            self.text(lx + 11, ly, lname, size=7.2, rgb=_DARK_TXT)
            lx += item_w

        plot_x = x + 46
        plot_y = ly + 13
        plot_w = w - 62
        plot_h = max(120.0, (y_top + h) - plot_y - 28)

        # Plot background
        self.rect(plot_x, plot_y, plot_w, plot_h, fill_rgb=(0.985, 0.99, 1.0), stroke_rgb=_BORDER)

        max_cores = max((p["cores"] for p in points), default=32.0)
        max_x = max(34.0, float(math.ceil((max_cores + 4.0) / 8.0) * 8.0))
        max_ram = max((p["mem_gib"] for p in points), default=256.0)
        max_y_log = math.log2(max(280.0, max_ram * 1.15))

        def map_x(vcpu: float) -> float:
            return plot_x + (min(max_x, max(0.0, vcpu)) / max_x) * plot_w

        def map_y(ram_gib: float) -> float:
            val = max(1.0, ram_gib)
            frac = math.log2(val) / max_y_log
            return plot_y + plot_h - (min(1.0, max(0.0, frac)) * plot_h)

        # Horizontal gridlines (RAM log2 ticks)
        ram_ticks = [2, 4, 8, 16, 32, 64, 128, 256]
        if max_ram > 280:
            ram_ticks.append(512)
        for ram_tick in ram_ticks:
            gy = map_y(float(ram_tick))
            self.line(plot_x, gy, plot_x + plot_w, gy, rgb=(0.86, 0.90, 0.94), dashed=True)
            self.text(x + 6, gy + 2.5, f"{ram_tick:>3}G", size=7.0, rgb=_MUTED_TXT)

        # Vertical gridlines (vCPU ticks)
        cpu_ticks = [0, 4, 8, 12, 16, 24, 32]
        t = 40
        while t <= max_x:
            cpu_ticks.append(t)
            t += 8
        for cpu_tick in cpu_ticks:
            gx = map_x(float(cpu_tick))
            self.line(gx, plot_y, gx, plot_y + plot_h, rgb=(0.86, 0.90, 0.94), dashed=True)
            self.text(gx - 5, plot_y + plot_h + 11, f"{cpu_tick}", size=7.0, rgb=_MUTED_TXT)

        self.text(
            plot_x + plot_w / 2 - 42,
            plot_y + plot_h + 23,
            "Allocated vCPUs per VM",
            size=7.5,
            bold=True,
            rgb=_NAVY,
        )
        self.text(x + 2, plot_y - 3, "RAM (log2)", size=6.8, bold=True, rgb=_NAVY)

        # Draw bubbles (largest first so smaller outliers remain visible on top)
        placed_labels: list[tuple[float, float, float, float]] = []
        for pt in sorted(points, key=lambda p: -p["count"]):
            px = map_x(pt["cores"])
            py = map_y(pt["mem_gib"])
            radius = min(18.0, max(3.0, 2.2 + math.sqrt(pt["count"]) * 0.55))
            self.circle(
                px,
                py,
                radius,
                fill_rgb=pt["color"],
                stroke_rgb=(1.0, 1.0, 1.0),
                line_w=0.8,
            )
            if pt.get("label"):
                est_w = len(pt["label"]) * 3.9 + 4.0
                lbl_x = px + radius + 3
                if lbl_x + est_w > plot_x + plot_w - 2:
                    lbl_x = max(plot_x + 2, px - radius - est_w - 3)
                lbl_y = py + 2.5
                # Avoid vertical/horizontal overlap with previously placed labels
                for _ in range(5):
                    collides = any(
                        not (
                            lbl_x + est_w < ox1
                            or lbl_x > ox2
                            or lbl_y + 4 < oy1
                            or lbl_y - 7 > oy2
                        )
                        for ox1, oy1, ox2, oy2 in placed_labels
                    )
                    if not collides:
                        break
                    lbl_y += 10.0
                    if lbl_y > plot_y + plot_h - 4:
                        lbl_y = max(plot_y + 9, py - 10.0)
                placed_labels.append((lbl_x, lbl_y - 7, lbl_x + est_w, lbl_y + 3))
                self.text(lbl_x, lbl_y, pt["label"], size=6.6, bold=True, rgb=_NAVY)

    def add_footers(self, project_id: str, generated_at: str) -> None:
        total_pages = len(self.pages)
        for idx, page_cmds in enumerate(self.pages, start=1):
            # Temporarily target this page
            footer_line_y = self.height - 764
            footer_txt_y = self.height - 777
            page_cmds.append(
                f"q 0.800 0.850 0.920 RG 0.50 w 28.00 {footer_line_y:.2f} m 584.00 {footer_line_y:.2f} l S Q"
            )
            left_txt = _pdf_escape(
                f"GCP Migration Center Assessment  |  Project: {project_id}  |  Generated: {generated_at}"
            )
            right_txt = _pdf_escape(f"Page {idx} of {total_pages}")
            page_cmds.append(
                f"q 0.420 0.470 0.540 rg BT /F1 7.2 Tf 28.00 {footer_txt_y:.2f} Td ({left_txt}) Tj ET Q"
            )
            page_cmds.append(
                f"q 0.080 0.190 0.360 rg BT /F2 7.5 Tf 536.00 {footer_txt_y:.2f} Td ({right_txt}) Tj ET Q"
            )

    def to_bytes(self) -> bytes:
        objects: list[bytes] = []

        def add_obj(data: bytes) -> int:
            objects.append(data)
            return len(objects)

        font_regular_id = add_obj(
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
        )
        font_bold_id = add_obj(
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"
        )

        pages_placeholder_id = add_obj(b"")
        page_ids: list[int] = []

        for page_cmds in self.pages:
            stream_bytes = "\n".join(page_cmds).encode("ascii", errors="replace")
            content_id = add_obj(
                f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
                + stream_bytes
                + b"\nendstream"
            )
            page_dict = (
                f"<< /Type /Page /Parent {pages_placeholder_id} 0 R "
                f"/MediaBox [0 0 {self.width} {self.height}] "
                f"/Resources << /Font << /F1 {font_regular_id} 0 R /F2 {font_bold_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode("ascii")
            page_ids.append(add_obj(page_dict))

        kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
        objects[pages_placeholder_id - 1] = (
            f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>"
        ).encode("ascii")

        catalog_id = add_obj(
            f"<< /Type /Catalog /Pages {pages_placeholder_id} 0 R >>".encode("ascii")
        )

        out = io.BytesIO()
        out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = []
        for idx, obj_bytes in enumerate(objects, start=1):
            offsets.append(out.tell())
            out.write(f"{idx} 0 obj\n".encode("ascii"))
            out.write(obj_bytes)
            out.write(b"\nendobj\n")

        xref_pos = out.tell()
        out.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        out.write(b"0000000000 65535 f \n")
        for off in offsets:
            out.write(f"{off:010d} 00000 n \n".encode("ascii"))

        out.write(
            f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return out.getvalue()


def _analyze_fleet_for_report(
    records: list[VMRecord],
    raw_assets: list[Any],
    df_disks_raw: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Computes all metrics, use-case group slices, host topology, disk types, and top-10 discovery questions."""
    base = compute_specs_metrics(records)
    total_vms = len(records)

    # Classify each asset/record into groups
    group_records: dict[str, list[VMRecord]] = {
        "all-servers": list(records),
        **{gid: [] for gid in USE_CASE_GROUP_METADATA},
    }
    primary_category: dict[str, list[VMRecord]] = {
        "Workstations / VDI": [],
        "Standard Windows": [],
        "Branch / Edge Site": [],
        "Mega-Storage (>10 TiB)": [],
        "Linux / Appliances": [],
        "DB / Enterprise Apps": [],
    }

    asset_by_id = {
        str(getattr(a, "name", "")).split("/")[-1]: a for a in raw_assets
    }

    for rec in records:
        asset_obj = asset_by_id.get(rec.asset_id)
        if asset_obj is not None:
            gids = classify_asset_use_cases(asset_obj)
        else:
            # Fallback classification directly from VMRecord
            fake = type("_A", (), {})()
            md = type("_MD", (), {})()
            md.core_count = rec.cores
            md.memory_mb = rec.memory_mib
            disks_o = type("_D", (), {})()
            disks_o.total_capacity_bytes = int(rec.total_disk_allocated_gib * (1024**3))
            md.disks = disks_o
            gos = type("_OS", (), {})()
            gos.os_name = rec.os_name
            gos.family = rec.os_family
            md.guest_os = gos
            md.power_state = (
                "ACTIVE" if rec.power_state_rvtools == "poweredOn" else "SUSPENDED"
            )
            fake.machine_details = md
            gids = classify_asset_use_cases(fake)

        for gid in gids:
            group_records.setdefault(gid, []).append(rec)

        # Mutually-exclusive primary category for pie/stacked share visualizations
        if "workstations-vdi" in gids:
            primary_category["Workstations / VDI"].append(rec)
        elif "mega-storage-media-nvr" in gids:
            primary_category["Mega-Storage (>10 TiB)"].append(rec)
        elif "branch-edge-site-servers" in gids:
            primary_category["Branch / Edge Site"].append(rec)
        elif "databases-enterprise-apps" in gids:
            primary_category["DB / Enterprise Apps"].append(rec)
        elif "linux-and-appliances" in gids:
            primary_category["Linux / Appliances"].append(rec)
        else:
            primary_category["Standard Windows"].append(rec)

    def _summarize_recs(recs: list[VMRecord]) -> dict[str, Any]:
        cnt = len(recs)
        active = sum(1 for r in recs if r.power_state_rvtools == "poweredOn")
        stopped = cnt - active
        cpus = sum(r.cores for r in recs)
        mem_gib = sum(r.memory_gib for r in recs)
        alloc_gib = sum(r.total_disk_allocated_gib for r in recs)
        used_gib = sum(r.total_disk_used_gib for r in recs)
        return {
            "count": cnt,
            "active": active,
            "stopped": stopped,
            "cpus": cpus,
            "mem_gib": mem_gib,
            "mem_tib": mem_gib / 1024.0,
            "alloc_gib": alloc_gib,
            "alloc_tib": alloc_gib / 1024.0,
            "used_gib": used_gib,
            "used_tib": used_gib / 1024.0,
        }

    group_summaries = {gid: _summarize_recs(recs) for gid, recs in group_records.items()}
    primary_summaries = {
        cat: _summarize_recs(recs) for cat, recs in primary_category.items()
    }

    # Storage tiers & mega vs rest
    mega_recs = group_records["mega-storage-media-nvr"]
    rest_recs = [r for r in records if r.total_disk_allocated_gib <= 10240.0]
    zero_disk_recs = [r for r in records if r.total_disk_allocated_gib <= 0.0]

    # Disk provisioning types (from raw diskInfo.csv if available, else Migration Center disk storage_type)
    disk_type_counts: Counter[str] = Counter()
    vms_differencing: set[str] = set()
    vms_fixed: set[str] = set()
    zero_used_disks = 0
    zero_size_disks = 0

    if df_disks_raw is not None and not df_disks_raw.empty:
        for _, drow in df_disks_raw.iterrows():
            st = str(drow.get("StorageTypeLabel", "Standard") or "Standard").strip()
            mid = str(drow.get("MachineId", "")).strip()
            sz = float(drow.get("SizeInGib", 0.0) or 0.0)
            us = float(drow.get("UsedInGib", 0.0) or 0.0)
            disk_type_counts[st] += 1
            if "diff" in st.lower():
                vms_differencing.add(mid)
            if "fixed" in st.lower():
                vms_fixed.add(mid)
            if sz == 0:
                zero_size_disks += 1
            elif us == 0:
                zero_used_disks += 1
    else:
        for r in records:
            for d in r.disks:
                st = str(d.get("storage_type", "Standard") or "Standard").strip()
                sz = float(d.get("size_gib", 0.0) or 0.0)
                us = float(d.get("used_gib", 0.0) or 0.0)
                disk_type_counts[st] += 1
                if "diff" in st.lower():
                    vms_differencing.add(r.machine_id)
                if "fixed" in st.lower():
                    vms_fixed.add(r.machine_id)
                if sz == 0:
                    zero_size_disks += 1
                elif us == 0:
                    zero_used_disks += 1

    # Detect source platform dynamically from asset labels or cluster names
    platform_counts: Counter[str] = Counter()
    for a in raw_assets:
        lbls = dict(getattr(a, "labels", {}) or {})
        sp = str(lbls.get("source_platform", "")).strip().lower()
        if sp:
            platform_counts[sp] += 1
    if platform_counts:
        top_sp = platform_counts.most_common(1)[0][0]
        if "vmware" in top_sp or "vsphere" in top_sp or "avs" in top_sp:
            source_platform = "VMware"
        elif "hyper" in top_sp or "scvmm" in top_sp:
            source_platform = "Hyper-V (SCVMM)"
        else:
            source_platform = top_sp.upper()
    elif any("avs" in (r.cluster or "").lower() or "gcve" in (r.cluster or "").lower() for r in records):
        source_platform = "VMware"
    else:
        source_platform = "On-Premises"

    # Host / cluster topology
    host_counts = Counter(r.cluster or r.host for r in records)
    core_hosts = {h: c for h, c in host_counts.items() if c >= 10}
    mid_hosts = {h: c for h, c in host_counts.items() if 4 <= c < 10}
    edge_hosts = {h: c for h, c in host_counts.items() if c <= 3}

    # OS lifecycle specifics
    win10_recs = [r for r in records if "windows 10" in r.os_name.lower()]
    win11_recs = [r for r in records if "windows 11" in r.os_name.lower()]
    win10_stopped = sum(1 for r in win10_recs if r.power_state_rvtools != "poweredOn")
    bit32_recs = [r for r in records if "32-bit" in r.os_name.lower()]
    unknown_linux_recs = [
        r
        for r in records
        if r.os_family == "Linux"
        and (
            "unknown" in r.os_name.strip().lower()
            or r.os_name.strip().lower() in ("other", "other (64 bit)", "other linux (64 bit)")
        )
    ]
    eol_server_recs = [
        r
        for r in group_records["eol-legacy-os"]
        if "windows 10" not in r.os_name.lower()
    ]
    high_mem_64 = sorted(
        [r for r in records if r.memory_gib >= 64.0],
        key=lambda r: (-r.memory_gib, -r.cores),
    )
    appliances_84g = [
        r for r in records if r.memory_gib >= 80.0 and r.total_disk_allocated_gib <= 10.0
    ]

    # Scatter/bubble archetypes (cores, rounded mem_gib, primary category)
    bubble_groups: dict[tuple[int, int, str], int] = Counter()
    for cat, recs in primary_category.items():
        for r in recs:
            bubble_groups[(r.cores, int(round(r.memory_gib)), cat)] += 1

    cat_colors = {
        "Workstations / VDI": _BLUE,
        "Standard Windows": _TEAL,
        "Branch / Edge Site": _PURPLE,
        "Mega-Storage (>10 TiB)": _CORAL,
        "Linux / Appliances": _SLATE,
        "DB / Enterprise Apps": _AMBER,
    }
    scatter_points: list[dict[str, Any]] = []
    for (c_val, m_val, cat), cnt in bubble_groups.items():
        lbl = ""
        if cnt >= 120:
            lbl = f"{c_val}c/{m_val}G ({cnt})"
        elif m_val >= 128:
            lbl = f"{c_val}c/{m_val}G ({cnt})"
        elif m_val == 84 and c_val == 10:
            lbl = f"Appliance {c_val}c/{m_val}G ({cnt})"
        scatter_points.append(
            {
                "cores": float(c_val),
                "mem_gib": float(max(1, m_val)),
                "count": cnt,
                "category": cat,
                "color": cat_colors.get(cat, _BLUE),
                "label": lbl,
            }
        )

    # Storage distribution buckets matching real fleet
    storage_dist = [
        ("0 GiB (Ghost VMs)", sum(1 for r in records if r.total_disk_allocated_gib <= 0), _CORAL),
        ("1 - 100 GiB", sum(1 for r in records if 0 < r.total_disk_allocated_gib <= 100), _BLUE),
        ("101 - 1,000 GiB", sum(1 for r in records if 100 < r.total_disk_allocated_gib <= 1000), _TEAL),
        ("1 - 2 TiB", sum(1 for r in records if 1000 < r.total_disk_allocated_gib <= 2048), _PURPLE),
        ("2 - 10 TiB", sum(1 for r in records if 2048 < r.total_disk_allocated_gib <= 10240), _AMBER),
        (">10 TiB (Mega)", sum(1 for r in records if r.total_disk_allocated_gib > 10240), _CORAL),
    ]

    mem_dist = [
        ("<=4 GiB", sum(1 for r in records if r.memory_gib <= 4), _SLATE),
        ("5 - 8 GiB", sum(1 for r in records if 4 < r.memory_gib <= 8), _BLUE),
        ("9 - 16 GiB", sum(1 for r in records if 8 < r.memory_gib <= 16), _TEAL),
        ("17 - 32 GiB", sum(1 for r in records if 16 < r.memory_gib <= 32), _PURPLE),
        ("33 - 64 GiB", sum(1 for r in records if 32 < r.memory_gib <= 64), _AMBER),
        (">64 GiB", sum(1 for r in records if r.memory_gib > 64), _CORAL),
    ]

    # Build Top 10 Data-Backed Discovery Questions
    mega_sum = _summarize_recs(mega_recs)
    rest_sum = _summarize_recs(rest_recs)
    off_sum = group_summaries["powered-off-decommission-candidates"]
    ws_sum = group_summaries["workstations-vdi"]
    branch_sum = group_summaries["branch-edge-site-servers"]
    db_sum = group_summaries["databases-enterprise-apps"]
    himem_sum = group_summaries["high-memory-workloads"]
    win2016_sum = group_summaries["near-eol-win2016"]
    mega_pct_storage = (
        (mega_sum["alloc_tib"] / base["alloc_tib"]["total"] * 100.0)
        if base["alloc_tib"]["total"] > 0
        else 0.0
    )
    mega_used_pct = (
        (mega_sum["used_tib"] / mega_sum["alloc_tib"] * 100.0)
        if mega_sum["alloc_tib"] > 0
        else 0.0
    )
    rest_used_pct = (
        (rest_sum["used_tib"] / rest_sum["alloc_tib"] * 100.0)
        if rest_sum["alloc_tib"] > 0
        else 0.0
    )
    has_used_telemetry = base["used_tib"]["total"] > 0
    top_hm = high_mem_64[0] if high_mem_64 else None
    top_hm_desc = (
        f"peaking at {top_hm.memory_gib:.0f} GiB on {top_hm.machine_id}"
        if top_hm
        else "no VMs >=64 GiB"
    )
    off_cpu_pct = (off_sum["cpus"] / max(1, base["cpu"]["total"]) * 100.0)
    off_vm_pct = (off_sum["count"] / max(1, total_vms) * 100.0)
    ws_vm_pct = (ws_sum["count"] / max(1, total_vms) * 100.0)
    edge_host_pct = (len(edge_hosts) / max(1, len(host_counts)) * 100.0)
    sample_id_range = (
        f"{records[0].machine_id}..{records[-1].machine_id}" if records else "N/A"
    )

    discovery_questions = [
        {
            "num": 1,
            "priority": "P0 - TCO CRITICAL",
            "color": _CORAL,
            "title": f"Mega-Storage VMs (>10 TiB) & Object Storage Offload ({mega_sum['count']:,} VMs)",
            "evidence": (
                f"{mega_sum['count']:,} VMs ({mega_sum['count']/max(1,total_vms)*100:.1f}% of fleet) account for "
                f"{mega_sum['alloc_tib']:,.1f} TiB ({mega_pct_storage:.1f}% of all provisioned storage)"
                + (
                    f", with {mega_sum['used_tib']:,.1f} TiB ({mega_used_pct:.1f}%) used."
                    if has_used_telemetry
                    else "; no used-storage telemetry is currently populated (0.0 TiB reported)."
                )
            ),
            "question": (
                f"What workloads run on these {mega_sum['count']:,} high-storage VMs (e.g., file shares, backups, media/archives, or databases), "
                "what is their actual used capacity, and can cold data tier to Cloud Storage or NetApp Volumes?"
            ),
            "impact": (
                f"Lift-and-shifting {mega_sum['alloc_tib']:,.1f} TiB of provisioned block storage significantly impacts TCO. "
                "Right-sizing to actual used capacity or offloading cold data to Cloud Storage can cut storage spend by 50-80%."
            ),
        },
        {
            "num": 2,
            "priority": "P0 - SCOPE & LICENSING",
            "color": _CORAL,
            "title": "Desktop Workstations / VDI Scope (Windows 10 & Windows 11)",
            "evidence": (
                f"{ws_sum['count']:,} VMs ({ws_vm_pct:.1f}% of fleet) run client OS: "
                f"{len(win11_recs):,} Windows 11 ({sum(1 for r in win11_recs if r.power_state_rvtools=='poweredOn'):,} Running) and "
                f"{len(win10_recs):,} Windows 10 ({win10_stopped:,} Stopped)."
            ),
            "question": (
                (
                    f"Should these {ws_sum['count']:,} Windows 10/11 workstations be excluded from GCE server scope, retired, "
                    "or transitioned to VDI (Citrix/Omnissa on GCP or Sole-Tenant Windows client licensing)?"
                )
                if ws_sum["count"] > 0
                else (
                    "Are any VDI or desktop workloads hosted outside this inventory (e.g., separate Horizon/Citrix pools) "
                    "that should be evaluated separately from this server migration scope?"
                )
            ),
            "impact": (
                "Windows client OS requires dedicated VDI/Sole-Tenant licensing on public cloud. Confirming whether VDI is "
                "in or out of scope prevents unexpected Microsoft licensing and architecture rework."
            ),
        },
        {
            "num": 3,
            "priority": "P0 - QUICK-WIN SAVINGS",
            "color": _CORAL,
            "title": f"Decommissioning Stopped VMs ({off_sum['count']:,}) & Storage Hygiene",
            "evidence": (
                f"{off_sum['count']:,} VMs ({off_vm_pct:.1f}% of fleet) are Stopped/Suspended "
                f"({off_sum['cpus']:,} vCPUs, {off_sum['mem_tib']:.2f} TiB RAM, {off_sum['alloc_tib']:,.1f} TiB disk), "
                f"plus {len(zero_disk_recs)} zero-disk VMs and {zero_used_disks:,} disks reporting 0 GiB used."
            ),
            "question": (
                (
                    f"Which of the {off_sum['count']:,} powered-off VMs are DR standby or archival versus abandoned servers "
                    "that can be permanently decommissioned prior to cloud migration?"
                )
                if off_sum["count"] > 0
                else (
                    "All 100% of imported VMs show ACTIVE power state -- are there idle, test/dev, or decommissionable "
                    "servers in this fleet that can be retired before Wave 1?"
                )
            ),
            "impact": (
                f"Retiring inactive or redundant VMs before Wave 1 eliminates unnecessary migration effort, licensing, "
                f"and ongoing cloud spend (currently {off_vm_pct:.1f}% stopped / {off_cpu_pct:.1f}% vCPUs)."
            ),
        },
        {
            "num": 4,
            "priority": "P0 - ARCHITECTURE & WAN",
            "color": _AMBER,
            "title": f"{source_platform} Host / Cluster Density & Target Landing Topology",
            "evidence": (
                f"Inventory spans {len(host_counts):,} {source_platform} hosts/clusters: {len(core_hosts)} core (>=10 VMs, "
                f"{sum(core_hosts.values()):,} VMs), {len(mid_hosts)} mid-density (4-9 VMs, {sum(mid_hosts.values()):,} VMs), "
                f"and {len(edge_hosts)} low-density (1-3 VMs, {sum(edge_hosts.values()):,} VMs)."
            ),
            "question": (
                f"Do these {len(host_counts):,} clusters represent distinct security zones, applications, or physical sites, "
                "and which workloads require GCVE (VMware Engine) lift-and-shift versus native GCE modernization?"
            ),
            "impact": (
                "Determines Cloud Interconnect bandwidth sizing, VPC/Shared VPC segmentation, and optimal split between "
                "GCVE rapid exit and native GCE / Sole-Tenant landing zones."
            ),
        },
        {
            "num": 5,
            "priority": "P0 - LICENSING & TCO",
            "color": _AMBER,
            "title": "Database Engines, SQL Server BYOL & High-Memory Workloads",
            "evidence": (
                f"{db_sum['count']:,} high-spec DB/enterprise candidates ({db_sum['active']:,} Running), {himem_sum['count']:,} High-Memory VMs "
                f"(>=32 GiB; {len(high_mem_64):,} >=64 GiB, {top_hm_desc}), and {len(vms_fixed):,} VMs using FixedSize disks."
            ),
            "question": (
                "Which high-memory VMs run Microsoft SQL Server (Standard vs. Enterprise), Oracle, or ERP databases, "
                "do you hold Software Assurance for BYOL, and which can modernize to Cloud SQL or AlloyDB?"
            ),
            "impact": (
                "SQL Server & Oracle licensing often exceeds raw compute cost on GCP. Confirming edition, SA/BYOL eligibility, "
                "Sole-Tenant density, or managed Cloud SQL migration drives major TCO and ops savings."
            ),
        },
        {
            "num": 6,
            "priority": "P1 - RISK & SECURITY",
            "color": _AMBER,
            "title": f"End-of-Life (EOL) OS ({len(eol_server_recs):,}), 32-Bit Servers & Jan 2027 Win 2016 Cliff",
            "evidence": (
                f"{len(eol_server_recs):,} EOL Server VMs (incl. {len(bit32_recs):,} 32-bit OS VMs"
                + (
                    f": {', '.join(r.machine_id for r in bit32_recs[:4])}"
                    if bit32_recs
                    else ""
                )
                + f"), {len(win10_recs):,} EOL Win10 VMs, and {win2016_sum['count']:,} Win Server 2016 VMs hitting Ext. Support end Jan 12, 2027."
            ),
            "question": (
                f"What applications depend on the {len(eol_server_recs):,} EOL servers (incl. {len(bit32_recs):,} 32-bit VMs) "
                f"and {win2016_sum['count']:,} Server 2016 VMs, and is the preference in-place upgrade, replatforming, or GCVE/ESU?"
            ),
            "impact": (
                "32-bit Windows Server 2008 cannot run natively on standard 64-bit GCE without modernization or GCVE. "
                "Planning OS upgrades ahead of Jan 2027 avoids security exposure and ESU surcharges."
            ),
        },
        {
            "num": 7,
            "priority": "P1 - COMPATIBILITY",
            "color": _BLUE,
            "title": f"Unidentified 'Unknown' Linux/UNIX VMs ({len(unknown_linux_recs):,}) & Virtual Appliances",
            "evidence": (
                f"{len(unknown_linux_recs):,} of {group_summaries['linux-and-appliances']['count']:,} Linux/UNIX VMs report "
                f"unknown/generic OS names"
                + (
                    f", including {len(appliances_84g)} high-RAM/low-disk appliances ({', '.join(r.machine_id for r in appliances_84g[:3])})."
                    if appliances_84g
                    else ", plus Photon OS / appliance workloads requiring OS verification."
                )
            ),
            "question": (
                f"What specific Linux distributions/kernel versions and third-party virtual appliances (firewalls, load balancers, "
                f"monitoring) make up these {len(unknown_linux_recs):,} Unknown Linux VMs, and do vendors offer GCP Marketplace images?"
            ),
            "impact": (
                "Unknown guest OS distributions block automated Migrate to VMs (M4CE) driver injection and RHEL/SLES "
                "subscription pricing; appliances are often better replaced with native GCP services."
            ),
        },
        {
            "num": 8,
            "priority": "P1 - MIGRATION BLOCKER",
            "color": _BLUE,
            "title": "Virtual Disk Provisioning, Snapshots & Pre-Migration Hygiene",
            "evidence": (
                f"{disk_type_counts.get('Differencing', 0):,} Differencing disks across {len(vms_differencing):,} VMs, "
                f"{zero_size_disks:,} zero-size disks, and {zero_used_disks:,} of {sum(disk_type_counts.values()):,} disks lacking used-space telemetry."
            ),
            "question": (
                "Are any VMs running active VMware/Hyper-V snapshots, RDMs, shared VMDKs (e.g., WSFC/Oracle RAC), "
                "or thin-provisioned disks whose actual used capacity can be exported prior to cutover?"
            ),
            "impact": (
                "Active snapshot chains and shared disks block or degrade replication during migration; capturing actual "
                "used disk space prevents over-allocating GCP Persistent Disk / Hyperdisk capacity."
            ),
        },
        {
            "num": 9,
            "priority": "P1 - TCO ACCURACY",
            "color": _TEAL,
            "title": "Zero Performance Telemetry & Agentless Utilization Collection",
            "evidence": (
                f"Export contains 0 performance telemetry rows (perfInfo.csv empty); all sizing currently relies solely on "
                f"static allocated vCPUs ({int(base['cpu']['total']):,}) and RAM ({base['mem_tib']['total']:,.2f} TiB)."
            ),
            "question": (
                f"Can we deploy the agentless Google Cloud Migration Center Discovery Client (or collect {source_platform} performance "
                "metrics) for 14-30 days to capture P95 CPU, memory, IOPS, and network throughput?"
            ),
            "impact": (
                "On-prem VMs are typically over-provisioned by 30-50%. Adding P95 utilization data unlocks accurate rightsizing, "
                "Hyperdisk IOPS/throughput tuning, and confident 1-yr / 3-yr CUD commitments."
            ),
        },
        {
            "num": 10,
            "priority": "P1 - WAVE PLANNING",
            "color": _TEAL,
            "title": "Application Mapping, Dependencies & Cutover Blackout Windows",
            "evidence": (
                f"Anonymized/standardized IDs ({sample_id_range}) and missing network dependency telemetry limit automated "
                "application grouping, east-west traffic mapping, and Tier-0 criticality tagging."
            ),
            "question": (
                "Can you share a CMDB/application-to-VM mapping (ERP, Identity, DBs, Citizen/Core Apps) along with RTO/RPO "
                "requirements and organizational blackout windows (fiscal close, peak events)?"
            ),
            "impact": (
                "Enables accurate move-group wave sequencing so tightly coupled app/DB tiers migrate together with minimal "
                "cross-cloud latency and zero unplanned operational disruption."
            ),
        },
    ]

    return {
        "base": base,
        "source_platform": source_platform,
        "group_summaries": group_summaries,
        "primary_summaries": primary_summaries,
        "mega_sum": mega_sum,
        "rest_sum": rest_sum,
        "mega_pct_storage": mega_pct_storage,
        "mega_used_pct": mega_used_pct,
        "rest_used_pct": rest_used_pct,
        "has_used_telemetry": has_used_telemetry,
        "edge_host_pct": edge_host_pct,
        "zero_disk_count": len(zero_disk_recs),
        "zero_used_disks": zero_used_disks,
        "zero_size_disks": zero_size_disks,
        "disk_type_counts": dict(disk_type_counts),
        "vms_differencing_count": len(vms_differencing),
        "vms_fixed_count": len(vms_fixed),
        "total_hosts": len(host_counts),
        "core_hosts_count": len(core_hosts),
        "core_hosts_vms": sum(core_hosts.values()),
        "mid_hosts_count": len(mid_hosts),
        "mid_hosts_vms": sum(mid_hosts.values()),
        "edge_hosts_count": len(edge_hosts),
        "edge_hosts_vms": sum(edge_hosts.values()),
        "win10_count": len(win10_recs),
        "win10_stopped": win10_stopped,
        "win11_count": len(win11_recs),
        "bit32_recs": bit32_recs,
        "eol_server_count": len(eol_server_recs),
        "unknown_linux_count": len(unknown_linux_recs),
        "high_mem_64": high_mem_64,
        "scatter_points": scatter_points,
        "cat_colors": cat_colors,
        "storage_dist": storage_dist,
        "mem_dist": mem_dist,
        "discovery_questions": discovery_questions,
    }


def _os_lifecycle_color(os_name: str) -> tuple[float, float, float]:
    low = os_name.lower()
    if any(k in low for k in ("2008", "2012", "windows 10", "centos linux 8", "centos 8", "centos 7", "rhel 7", "red hat enterprise linux 7")):
        return _CORAL
    if "2016" in low:
        return _AMBER
    if "unknown" in low or low in ("other", "other (64 bit)", "other linux (64 bit)"):
        return _SLATE
    if "windows 11" in low:
        return _PURPLE
    return _BLUE


def build_comprehensive_assessment_pdf(
    records: list[VMRecord],
    raw_assets: list[Any],
    project_id: str,
    location: str,
    df_disks_raw: pd.DataFrame | None = None,
) -> bytes:
    """Generates an all-encompassing 7-page executive PDF with vector charts, tables, and Top 10 Discovery Questions."""
    data = _analyze_fleet_for_report(records, raw_assets, df_disks_raw=df_disks_raw)
    base = data["base"]
    gs = data["group_summaries"]
    ps = data["primary_summaries"]
    total_vms = base["total_vms"]
    cpu = base["cpu"]
    mg = base["mem_gib"]
    mt = base["mem_tib"]
    ag = base["alloc_gib"]
    at = base["alloc_tib"]
    ug = base["used_gib"]
    ut = base["used_tib"]
    now_str = datetime.datetime.now(tz=datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    pdf = _ExecutiveVectorPDF()

    # =========================================================================
    # PAGE 1: EXECUTIVE COVER, KPI DASHBOARD, KEY FINDINGS & DONUT CHARTS
    # =========================================================================
    src_plat = data["source_platform"]
    pdf.rect(0, 0, 612, 68, fill_rgb=_NAVY)
    pdf.rect(0, 65, 612, 3, fill_rgb=_BLUE)
    pdf.text(
        28,
        26,
        "GCP Migration Center - Comprehensive Assessment & Discovery Report",
        size=14.0,
        bold=True,
        rgb=(1.0, 1.0, 1.0),
    )
    pdf.text(
        28,
        44,
        f"Project: {project_id}  |  Location: {location}  |  Source: {src_plat}  |  Generated: {now_str}",
        size=8.3,
        rgb=(0.82, 0.90, 0.98),
    )
    pdf.text(
        28,
        57,
        f"Scope: All Imported Servers ({total_vms:,} VMs, {data['total_hosts']:,} Hosts/Clusters, 13 Use-Case Groups)",
        size=7.8,
        rgb=(0.68, 0.82, 0.96),
    )

    # 6 Executive KPI Cards (2 rows x 3 cols)
    used_pct = (ut["total"] / at["total"] * 100.0) if at["total"] > 0 else 0.0
    used_str = f"Used: {ut['total']:,.1f} TiB ({used_pct:.1f}%)" if data["has_used_telemetry"] else "Used: N/A (0.0)"
    kpi_cards = [
        (
            "TOTAL SERVERS / VMS",
            f"{total_vms:,} VMs",
            f"Active: {gs['powered-on-servers']['count']:,} ({gs['powered-on-servers']['count']/max(1,total_vms)*100:.1f}%) | Off: {gs['powered-off-decommission-candidates']['count']:,}",
            _BLUE,
        ),
        (
            "COMPUTE CAPACITY (vCPUs)",
            f"{int(cpu['total']):,} vCPUs",
            f"Avg: {cpu['mean']:.2f} | Med: {cpu['median']:.1f} | Skew: {cpu['skew']:+.2f}",
            _TEAL,
        ),
        (
            "MEMORY FOOTPRINT",
            f"{mt['total']:,.2f} TiB",
            f"{mg['total']:,.0f} GiB | Avg {mg['mean']:.1f}G | Max {mg['max']:.0f}G",
            _PURPLE,
        ),
        (
            "PROVISIONED STORAGE",
            f"{at['total']:,.1f} TiB",
            f"{at['total']/1024:.2f} PiB | {used_str}",
            _CORAL,
        ),
        (
            "OS & LIFECYCLE RISK",
            f"{gs['eol-legacy-os']['count']:,} EOL VMs",
            f"{data['eol_server_count']} EOL ({len(data['bit32_recs'])}x 32-bit) | {gs['near-eol-win2016']['count']} Win16",
            _AMBER,
        ),
        (
            f"{src_plat.upper()} CLUSTER FOOTPRINT",
            f"{data['total_hosts']:,} Clusters",
            f"{data['core_hosts_count']} Core ({data['core_hosts_vms']:,} VMs) | {data['edge_hosts_count']} Low-Density",
            _GREEN,
        ),
    ]
    for idx, (ktitle, kval, ksub, accent) in enumerate(kpi_cards):
        row = idx // 3
        col = idx % 3
        cx = 28 + col * 189
        cy = 78 + row * 62
        pdf.rect(cx, cy, 178, 54, fill_rgb=_LIGHT_BG, stroke_rgb=_BORDER)
        pdf.rect(cx, cy, 4, 54, fill_rgb=accent)
        pdf.text(cx + 10, cy + 14, ktitle[:30], size=7.0, bold=True, rgb=_MUTED_TXT)
        pdf.text(cx + 10, cy + 32, kval, size=13.0, bold=True, rgb=_NAVY)
        pdf.text(cx + 10, cy + 46, ksub[:46], size=6.7, rgb=_DARK_TXT)

    # Executive Key Findings Box
    pdf.rect(28, 206, 556, 176, fill_rgb=(0.985, 0.992, 1.0), stroke_rgb=_BORDER)
    pdf.rect(28, 206, 556, 20, fill_rgb=_NAVY)
    pdf.text(
        36,
        219,
        "Executive Highlights & Critical Architecture Findings",
        size=9.5,
        bold=True,
        rgb=(1.0, 1.0, 1.0),
    )

    mega_s = data["mega_sum"]
    off_s = gs["powered-off-decommission-candidates"]
    ws_s = gs["workstations-vdi"]
    mega_pct_s = data["mega_pct_storage"]
    ws_pct_s = ws_s["count"] / max(1, total_vms) * 100.0
    off_pct_s = off_s["count"] / max(1, total_vms) * 100.0
    win10_stop_pct = data["win10_stopped"] / max(1, data["win10_count"]) * 100.0
    findings = [
        (
            f"1. Storage Concentration ({mega_pct_s:.1f}%): ",
            f"{mega_s['count']:,} Mega-Storage VMs (>10 TiB) hold {mega_s['alloc_tib']:,.1f} TiB allocated"
            + (
                f" ({mega_s['used_tib']:,.1f} TiB / {data['mega_used_pct']:.1f}% used)."
                if data["has_used_telemetry"]
                else " (no used-storage telemetry reported; validate actual utilization)."
            ),
        ),
        (
            f"2. Desktop / VDI Mix ({ws_pct_s:.1f}%): ",
            (
                f"{ws_s['count']:,} VMs run Win11 ({data['win11_count']:,}) or Win10 ({data['win10_count']:,}, {win10_stop_pct:.0f}% stopped) -- separate VDI scope."
                if ws_s["count"] > 0
                else "0 client OS VMs detected in this export -- fleet is 100% server/appliance workloads."
            ),
        ),
        (
            f"3. Powered-Off Inventory ({off_pct_s:.1f}%): ",
            (
                f"{off_s['count']:,} VMs are Stopped ({off_s['cpus']:,} vCPUs, {off_s['mem_tib']:.2f} TiB RAM) plus {data['zero_disk_count']} zero-disk ghost VMs."
                if off_s["count"] > 0
                else f"All {total_vms:,} VMs report ACTIVE state (0 stopped, {data['zero_disk_count']} zero-disk) -- capture 14-30d telemetry to find idle VMs."
            ),
        ),
        (
            "4. OS Modernization & Hygiene: ",
            f"{data['eol_server_count']} EOL servers ({len(data['bit32_recs'])}x 32-bit), {gs['near-eol-win2016']['count']} Win2016 (EOS Jan 2027), "
            f"{data['unknown_linux_count']} Unknown Linux, {data['vms_differencing_count']} Differencing-disk VMs.",
        ),
        (
            f"5. {src_plat} Cluster Topology: ",
            f"{data['core_hosts_count']} of {data['total_hosts']:,} clusters host >=10 VMs ({data['core_hosts_vms']:,} VMs); "
            f"{data['mid_hosts_count']} mid-density ({data['mid_hosts_vms']:,} VMs); {data['edge_hosts_count']} low-density ({data['edge_hosts_vms']:,} VMs).",
        ),
    ]
    fy = 238
    for lead, body in findings:
        pdf.text(36, fy, lead, size=7.7, bold=True, rgb=_NAVY)
        lead_w = len(lead) * 4.15 + 4
        avail_w = 576 - (36 + lead_w)
        max_c = max(44, int(avail_w / 3.95))
        next_y = pdf.wrapped_text(
            36 + lead_w,
            fy,
            body,
            max_chars=max_c,
            size=7.5,
            leading=10.0,
            rgb=_DARK_TXT,
            max_lines=2,
        )
        fy = max(fy + 27.5, next_y + 5.5)

    # 2 Side-by-Side Vector Donut Charts
    pdf.rect(28, 394, 272, 212, fill_rgb=(1.0, 1.0, 1.0), stroke_rgb=_BORDER)
    pdf.text(38, 410, "Power State Breakdown", size=9.5, bold=True, rgb=_NAVY)
    pdf.draw_donut_chart(
        cx=102,
        cy_top=492,
        outer_r=56,
        inner_r=31,
        slices=[
            ("Active / Running", gs["powered-on-servers"]["count"], _TEAL),
            ("Stopped / Off", off_s["count"], _CORAL),
        ],
        center_val=f"{total_vms:,}",
        center_sub="Total VMs",
        legend_x=168,
        legend_y_top=472,
    )
    pdf.text(
        38,
        575,
        f"Active Footprint: {gs['powered-on-servers']['cpus']:,} vCPUs | {gs['powered-on-servers']['mem_tib']:.1f} TiB RAM",
        size=7.3,
        rgb=_MUTED_TXT,
    )
    pdf.text(
        38,
        590,
        f"Stopped Savings:  {off_s['cpus']:,} vCPUs | {off_s['mem_tib']:.1f} TiB RAM | {off_s['alloc_tib']:,.0f} TiB",
        size=7.3,
        rgb=_CORAL,
    )

    pdf.rect(312, 394, 272, 212, fill_rgb=(1.0, 1.0, 1.0), stroke_rgb=_BORDER)
    pdf.text(322, 410, "Primary Use-Case Composition", size=9.5, bold=True, rgb=_NAVY)
    cat_slices = [
        (cat, ps[cat]["count"], data["cat_colors"][cat])
        for cat in [
            "Workstations / VDI",
            "Standard Windows",
            "Branch / Edge Site",
            "Mega-Storage (>10 TiB)",
            "Linux / Appliances",
            "DB / Enterprise Apps",
        ]
    ]
    pdf.draw_donut_chart(
        cx=382,
        cy_top=496,
        outer_r=54,
        inner_r=29,
        slices=cat_slices,
        center_val="6 Tiers",
        center_sub="Use Cases",
        legend_x=444,
        legend_y_top=444,
    )

    # Bottom Summary Table: Active vs Stopped vs Total
    y = 620
    pdf.text(
        28,
        y,
        "Active Cloud Scope vs. Decommissionable Stopped Inventory",
        size=9.5,
        bold=True,
        rgb=_NAVY,
    )
    y += 8
    pdf.rect(28, y, 556, 16, fill_rgb=_NAVY)
    cols1 = [34, 178, 240, 305, 385, 470]
    for cx, htxt in zip(
        cols1,
        ["Inventory Slice", "VMs (%)", "vCPUs", "RAM (TiB)", "Alloc Disk (TiB)", "Used Disk (TiB)"],
    ):
        pdf.text(cx, y + 11, htxt, size=7.8, bold=True, rgb=(1.0, 1.0, 1.0))
    y += 16
    on_s = gs["powered-on-servers"]
    all_s = gs["all-servers"]
    for idx_r, (rname, rdat) in enumerate(
        [
            ("Powered-On (Active Scope)", on_s),
            ("Powered-Off (Review / Retire)", off_s),
            ("Total Imported Fleet", all_s),
        ]
    ):
        bg = _LIGHT_BG if idx_r % 2 == 0 else (1.0, 1.0, 1.0)
        if idx_r == 2:
            bg = (0.90, 0.94, 0.99)
        pdf.rect(28, y, 556, 16, fill_rgb=bg, stroke_rgb=_BORDER)
        vals = [
            rname,
            f"{rdat['count']:,} ({rdat['count']/max(1,total_vms)*100:.1f}%)",
            f"{rdat['cpus']:,}",
            f"{rdat['mem_tib']:,.2f} TiB",
            f"{rdat['alloc_tib']:,.2f} TiB",
            f"{rdat['used_tib']:,.2f} TiB",
        ]
        for ci, (cx, vt) in enumerate(zip(cols1, vals)):
            pdf.text(cx, y + 11, vt, size=7.8, bold=(ci == 0 or idx_r == 2))
        y += 16

    # =========================================================================
    # PAGE 2: STATISTICAL CAPACITY ANALYSIS & RESOURCE DISTRIBUTIONS
    # =========================================================================
    pdf.new_page()
    pdf.draw_page_header(
        "1. Statistical Capacity Analysis & Resource Distributions",
        f"Dispersion, Percentiles, Skewness & Fleet Histograms  |  {total_vms:,} Servers in {project_id}",
    )

    y = 62
    pdf.text(
        28,
        y,
        "Full Statistical Dispersion Table (CPU, Memory & Storage in GiB / TiB)",
        size=10.0,
        bold=True,
        rgb=_NAVY,
    )
    y += 8
    pdf.rect(28, y, 556, 16, fill_rgb=_NAVY)
    col_x2 = [32, 148, 212, 260, 306, 348, 392, 434, 476, 524]
    hdrs2 = ["Metric", "Total", "Mean", "Median", "Skew", "StdDev", "P25", "P75", "P95", "Max"]
    for cx, ht in zip(col_x2, hdrs2):
        pdf.text(cx, y + 11, ht, size=7.6, bold=True, rgb=(1.0, 1.0, 1.0))
    y += 16

    stat_rows = [
        ("vCPUs / VM", f"{int(cpu['total']):,}", f"{cpu['mean']:.2f}", f"{cpu['median']:.1f}", f"{cpu['skew']:+.2f}", f"{cpu['std']:.2f}", f"{cpu['p25']:.0f}", f"{cpu['p75']:.0f}", f"{cpu['p95']:.0f}", f"{cpu['max']:.0f}"),
        ("Memory (GiB)", f"{mg['total']:,.1f}", f"{mg['mean']:.2f}", f"{mg['median']:.1f}", f"{mg['skew']:+.2f}", f"{mg['std']:.1f}", f"{mg['p25']:.1f}", f"{mg['p75']:.1f}", f"{mg['p95']:.1f}", f"{mg['max']:.0f}"),
        ("Memory (TiB)", f"{mt['total']:,.2f}", f"{mt['mean']:.4f}", f"{mt['median']:.4f}", f"{mt['skew']:+.2f}", f"{mt['std']:.4f}", f"{mt['p25']:.4f}", f"{mt['p75']:.4f}", f"{mt['p95']:.4f}", f"{mt['max']:.3f}"),
        ("Alloc Storage (GiB)", f"{ag['total']:,.0f}", f"{ag['mean']:,.1f}", f"{ag['median']:,.1f}", f"{ag['skew']:+.2f}", f"{ag['std']:,.0f}", f"{ag['p25']:,.0f}", f"{ag['p75']:,.0f}", f"{ag['p95']:,.0f}", f"{ag['max']:,.0f}"),
        ("Alloc Storage (TiB)", f"{at['total']:,.1f}", f"{at['mean']:.2f}", f"{at['median']:.3f}", f"{at['skew']:+.2f}", f"{at['std']:.2f}", f"{at['p25']:.3f}", f"{at['p75']:.3f}", f"{at['p95']:.2f}", f"{at['max']:.2f}"),
        ("Used Storage (GiB)", f"{ug['total']:,.0f}", f"{ug['mean']:,.1f}", f"{ug['median']:,.1f}", f"{ug['skew']:+.2f}", f"{ug['std']:,.0f}", f"{ug['p25']:,.1f}", f"{ug['p75']:,.1f}", f"{ug['p95']:,.0f}", f"{ug['max']:,.0f}"),
        ("Used Storage (TiB)", f"{ut['total']:,.1f}", f"{ut['mean']:.2f}", f"{ut['median']:.3f}", f"{ut['skew']:+.2f}", f"{ut['std']:.2f}", f"{ut['p25']:.4f}", f"{ut['p75']:.3f}", f"{ut['p95']:.2f}", f"{ut['max']:.2f}"),
    ]
    for ri, rvals in enumerate(stat_rows):
        bg = _LIGHT_BG if ri % 2 == 0 else (1.0, 1.0, 1.0)
        pdf.rect(28, y, 556, 15.5, fill_rgb=bg, stroke_rgb=_BORDER)
        for ci, (cx, vs) in enumerate(zip(col_x2, rvals)):
            pdf.text(cx, y + 10.5, vs, size=7.4, bold=(ci == 0))
        y += 15.5

    # Skewness Callout Box
    y += 10
    pdf.rect(28, y, 556, 38, fill_rgb=(1.0, 0.97, 0.91), stroke_rgb=_AMBER, line_w=0.8)
    pdf.rect(28, y, 4, 38, fill_rgb=_AMBER)
    pdf.text(38, y + 13, "Distribution Skewness Insight:", size=8.2, bold=True, rgb=_NAVY)
    pdf.wrapped_text(
        38,
        y + 24,
        f"All resource dimensions are strongly right-skewed: Memory skew = {mg['skew']:+.2f} (max {mg['max']:.0f} GiB vs median {mg['median']:.0f} GiB) and "
        f"Allocated Storage mean ({ag['mean']:,.0f} GiB) is {ag['mean']/max(1.0, ag['median']):.1f}x higher than median ({ag['median']:,.0f} GiB) due to the {mega_s['count']} mega-storage VMs.",
        max_chars=112,
        size=7.4,
        leading=9.8,
        rgb=_DARK_TXT,
        max_lines=2,
    )

    y += 50
    cpu_items = [(k, float(v), _BLUE) for k, v in base["cpu_buckets"].items()]
    y = pdf.draw_horizontal_bar_chart(
        28, y, 556, "vCPUs per VM Distribution Histogram", cpu_items, total_for_pct=total_vms, label_w=132, row_h=15.5
    )
    y += 6
    y = pdf.draw_horizontal_bar_chart(
        28, y, 556, "Memory (GiB) per VM Distribution Histogram", data["mem_dist"], total_for_pct=total_vms, label_w=132, row_h=15.5
    )
    y += 6
    pdf.draw_horizontal_bar_chart(
        28, y, 556, "Allocated Storage per VM Distribution Histogram", data["storage_dist"], total_for_pct=total_vms, label_w=132, row_h=15.5
    )

    # =========================================================================
    # PAGE 3: MIGRATION CENTER USE-CASE GROUPINGS & SEGMENTATION
    # =========================================================================
    pdf.new_page()
    pdf.draw_page_header(
        "2. Migration Center Use-Case Groupings & Workload Segmentation",
        "13 Live Migration Center Groups Populated for Wave Planning, Rightsizing & Targeted TCO Modeling",
    )

    y = 60
    pdf.text(28, y, "Complete Migration Center Group Inventory Summary", size=10.0, bold=True, rgb=_NAVY)
    y += 8
    pdf.rect(28, y, 556, 16, fill_rgb=_NAVY)
    gcols = [32, 198, 240, 284, 330, 382, 444, 506]
    ghdrs = ["Group ID", "VMs", "Active", "Stopped", "vCPUs", "RAM TiB", "Alloc TiB", "Used TiB"]
    for cx, ht in zip(gcols, ghdrs):
        pdf.text(cx, y + 11, ht, size=7.5, bold=True, rgb=(1.0, 1.0, 1.0))
    y += 16

    ordered_gids = ["all-servers", *list(USE_CASE_GROUP_METADATA.keys())]
    for ri, gid in enumerate(ordered_gids):
        gdat = gs.get(gid, {"count": 0, "active": 0, "stopped": 0, "cpus": 0, "mem_tib": 0.0, "alloc_tib": 0.0, "used_tib": 0.0})
        bg = (0.90, 0.94, 0.99) if ri == 0 else (_LIGHT_BG if ri % 2 == 1 else (1.0, 1.0, 1.0))
        pdf.rect(28, y, 556, 15.0, fill_rgb=bg, stroke_rgb=_BORDER)
        vals = [
            gid[:38],
            f"{gdat['count']:,}",
            f"{gdat['active']:,}",
            f"{gdat['stopped']:,}",
            f"{gdat['cpus']:,}",
            f"{gdat['mem_tib']:,.2f}",
            f"{gdat['alloc_tib']:,.1f}",
            f"{gdat['used_tib']:,.1f}",
        ]
        for ci, (cx, vt) in enumerate(zip(gcols, vals)):
            pdf.text(cx, y + 10.5, vt, size=7.3, bold=(ci == 0 or ri == 0))
        y += 15.0

    # Grouped Bar Chart: Active vs Stopped by Use Case
    y += 14
    grouped_data = [
        ("Workstations / VDI", gs["workstations-vdi"]["active"], gs["workstations-vdi"]["stopped"]),
        ("Standard Windows", gs["standard-windows-servers"]["active"], gs["standard-windows-servers"]["stopped"]),
        ("Branch / Edge Site", gs["branch-edge-site-servers"]["active"], gs["branch-edge-site-servers"]["stopped"]),
        ("Mega-Storage (>10T)", gs["mega-storage-media-nvr"]["active"], gs["mega-storage-media-nvr"]["stopped"]),
        ("Linux / Appliances", gs["linux-and-appliances"]["active"], gs["linux-and-appliances"]["stopped"]),
        ("DB / Enterprise", gs["databases-enterprise-apps"]["active"], gs["databases-enterprise-apps"]["stopped"]),
        ("EOL Legacy OS", gs["eol-legacy-os"]["active"], gs["eol-legacy-os"]["stopped"]),
        ("High-Memory >=32G", gs["high-memory-workloads"]["active"], gs["high-memory-workloads"]["stopped"]),
    ]
    y = pdf.draw_grouped_bar_chart(
        28,
        y,
        556,
        "Active vs. Stopped VMs by Use-Case Group (Decommissioning Visibility)",
        grouped_data,
        legend_a="Active",
        color_a=_TEAL,
        legend_b="Stopped",
        color_b=_CORAL,
        label_w=130,
    )

    # Stacked 100% Proportional Share Chart across Primary Categories
    y += 8
    cat_order = [
        "Mega-Storage (>10 TiB)",
        "Workstations / VDI",
        "Branch / Edge Site",
        "Standard Windows",
        "DB / Enterprise Apps",
        "Linux / Appliances",
    ]
    short_names = ["Mega-Stor", "Workstations", "Branch-Edge", "Std Win", "DB/Ent", "Linux"]
    s_colors = [data["cat_colors"][c] for c in cat_order]
    stacked_rows = [
        ("VM Count", [float(ps[c]["count"]) for c in cat_order]),
        ("Total vCPUs", [float(ps[c]["cpus"]) for c in cat_order]),
        ("Total Memory", [float(ps[c]["mem_tib"]) for c in cat_order]),
        ("Allocated Storage", [float(ps[c]["alloc_tib"]) for c in cat_order]),
        ("Used Storage", [float(ps[c]["used_tib"]) for c in cat_order]),
    ]
    pdf.draw_stacked_100_chart(
        28,
        y,
        556,
        "Resource Share Comparison Across Primary Workload Tiers (% of Fleet Total)",
        stacked_rows,
        short_names,
        s_colors,
        label_w=105,
    )

    # =========================================================================
    # PAGE 4: STORAGE ANOMALY, DISK HYGIENE & COMPUTE-VS-MEMORY SCATTER PLOT
    # =========================================================================
    pdf.new_page()
    pdf.draw_page_header(
        "3. Storage Concentration, Disk Hygiene & Compute-vs-Memory Topology",
        f"Provisioned Storage Concentration ({at['total']:,.1f} TiB), Disk Hygiene & Hardware Archetype Clusters",
    )

    y = 60
    rest_s = data["rest_sum"]
    y = pdf.draw_grouped_bar_chart(
        28,
        y,
        556,
        f"Storage Concentration: Mega-Storage ({mega_s['count']:,} VMs) vs. Rest of Fleet ({rest_s['count']:,} VMs) in TiB",
        [
            (f"Mega-Storage ({mega_s['count']:,} VMs)", mega_s["alloc_tib"], mega_s["used_tib"]),
            (f"Rest of Fleet ({rest_s['count']:,} VMs)", rest_s["alloc_tib"], rest_s["used_tib"]),
            (f"Total Fleet ({total_vms:,} VMs)", at["total"], ut["total"]),
        ],
        legend_a="Alloc TiB",
        color_a=_CORAL,
        legend_b="Used TiB",
        color_b=_BLUE,
        label_w=148,
        unit=" TiB",
        decimals=1,
        pct_mode="utilization",
    )

    # Storage TCO Highlight Box
    pdf.rect(28, y + 2, 556, 42, fill_rgb=(0.99, 0.94, 0.94), stroke_rgb=_CORAL, line_w=0.8)
    pdf.rect(28, y + 2, 4, 42, fill_rgb=_CORAL)
    pdf.text(38, y + 14, "Critical Storage Finding:", size=8.3, bold=True, rgb=_CORAL)
    if data["has_used_telemetry"]:
        stor_finding = (
            f"{mega_s['count']:,} Mega-Storage VMs represent {data['mega_pct_storage']:.1f}% of provisioned storage ({mega_s['alloc_tib']:,.1f} TiB) "
            f"at {data['mega_used_pct']:.1f}% utilization ({mega_s['used_tib']:,.1f} TiB used). The other {rest_s['count']:,} VMs total "
            f"{rest_s['alloc_tib']:,.1f} TiB allocated ({rest_s['used_tib']:,.1f} TiB / {data['rest_used_pct']:.1f}% used)."
        )
    else:
        stor_finding = (
            f"{mega_s['count']:,} Mega-Storage VMs (>10 TiB) hold {mega_s['alloc_tib']:,.1f} TiB ({data['mega_pct_storage']:.1f}% of provisioned storage); "
            f"remaining {rest_s['count']:,} VMs hold {rest_s['alloc_tib']:,.1f} TiB ({100.0 - data['mega_pct_storage']:.1f}%). "
            "Used-space telemetry is 0.0 TiB -- validate actual usage before sizing disks."
        )
    pdf.wrapped_text(
        38,
        y + 25,
        stor_finding,
        max_chars=112,
        size=7.3,
        leading=9.5,
        rgb=_DARK_TXT,
        max_lines=2,
    )

    # Disk Provisioning Types & Hygiene
    y += 54
    dtc = data["disk_type_counts"]
    tot_disks = max(1, sum(dtc.values()))
    disk_bars = [
        ("DynamicallyExpanding", float(dtc.get("DynamicallyExpanding", 0)), _BLUE),
        (f"FixedSize ({data['vms_fixed_count']} VMs - DB/Perf)", float(dtc.get("FixedSize", 0)), _TEAL),
        (f"Differencing ({data['vms_differencing_count']} VMs - Checkpoints)", float(dtc.get("Differencing", 0)), _AMBER),
    ]
    # Add any other storage type if present
    for k, v in dtc.items():
        if k not in ("DynamicallyExpanding", "FixedSize", "Differencing"):
            disk_bars.append((k, float(v), _SLATE))
    y = pdf.draw_horizontal_bar_chart(
        28,
        y,
        556,
        f"Virtual Disk Provisioning Types ({tot_disks:,} Total Disks) & Pre-Migration Hygiene",
        disk_bars,
        total_for_pct=float(tot_disks),
        label_w=192,
        row_h=15.5,
    )
    pdf.rect(28, y + 2, 556, 26, fill_rgb=_LIGHT_BG, stroke_rgb=_BORDER)
    anomalies_txt = (
        f"Storage Anomalies: {data['zero_disk_count']} Zero-Disk VMs | "
        f"{data['zero_size_disks']} Zero-Size Disk(s) | "
        f"{data['zero_used_disks']:,} Disks Reporting 0 GiB Used | "
        f"{data['vms_differencing_count']} VMs w/ Checkpoints"
    )
    pdf.wrapped_text(
        36,
        y + 13,
        anomalies_txt,
        max_chars=106,
        size=7.2,
        leading=9.2,
        bold=True,
        rgb=_NAVY,
        max_lines=2,
    )

    # 2D Compute vs Memory Bubble/Scatter Plot
    y += 38
    legend_scatter = [(c, data["cat_colors"][c]) for c in cat_order]
    pdf.draw_bubble_scatter_plot(
        28,
        y,
        556,
        326,
        "Compute vs. Memory Workload Archetype Map (Bubble Size = VM Count; RAM on Log2 Scale)",
        data["scatter_points"],
        legend_scatter,
    )

    # =========================================================================
    # PAGE 5: OS LIFECYCLE RISK, HIGH-SPEC WORKLOADS & HOST TOPOLOGY
    # =========================================================================
    pdf.new_page()
    pdf.draw_page_header(
        "4. OS Support Lifecycle, Enterprise High-Spec Workloads & Host Topology",
        f"End-of-Life Remediation Scope, 32-Bit Blockers, High-Memory DB Candidates & {data['total_hosts']:,}-Cluster Density Profile",
    )

    y = 60
    os_items = [
        (os_n, float(cnt), _os_lifecycle_color(os_n))
        for os_n, cnt in base["top_os"][:10]
    ]
    # Legend for OS lifecycle colors
    pdf.text(28, y + 10, "Top 10 Operating Systems (Color-Coded by Support Lifecycle)", size=10.0, bold=True, rgb=_NAVY)
    lx = 342
    for lname, lcol in [("Supported", _BLUE), ("Win11 VDI", _PURPLE), ("Near-EOL 2016", _AMBER), ("EOL", _CORAL), ("Unknown", _SLATE)]:
        pdf.rect(lx, y + 2, 7, 7, fill_rgb=lcol)
        pdf.text(lx + 9, y + 9, lname, size=6.8, rgb=_DARK_TXT)
        lx += len(lname) * 3.8 + 16
    y = pdf.draw_horizontal_bar_chart(
        28, y + 12, 556, "", os_items, total_for_pct=total_vms, label_w=192, row_h=15.0
    )

    # Two Side-by-Side Tables: Left = OS Lifecycle Risk + 32-bit; Right = Top High-Memory Enterprise VMs
    y += 6
    # Left table (x=28, w=266)
    pdf.text(28, y, "OS Lifecycle Risk Summary & 32-Bit Blockers", size=9.2, bold=True, rgb=_NAVY)
    pdf.rect(28, y + 7, 266, 15, fill_rgb=_NAVY)
    pdf.text(33, y + 17.5, "Lifecycle Tier", size=7.4, bold=True, rgb=(1.0, 1.0, 1.0))
    pdf.text(196, y + 17.5, "VMs", size=7.4, bold=True, rgb=(1.0, 1.0, 1.0))
    pdf.text(236, y + 17.5, "Action", size=7.4, bold=True, rgb=(1.0, 1.0, 1.0))

    ly = y + 22
    supported_srv = max(
        0,
        total_vms
        - gs["eol-legacy-os"]["count"]
        - gs["near-eol-win2016"]["count"]
        - data["win11_count"]
        - data["unknown_linux_count"],
    )
    eol_rows = [
        ("EOL Server OS (2008/2012/CentOS/RHEL7)", f"{data['eol_server_count']:,}", "Upgrade/ESU", _CORAL),
        ("  incl. 32-Bit OS Servers", f"{len(data['bit32_recs'])}", "Replatform!", _CORAL),
        ("EOL Desktop OS (Windows 10)", f"{data['win10_count']:,}", "Retire/VDI", _CORAL),
        ("Near-EOL Win2016 (Jan 12, 2027)", f"{gs['near-eol-win2016']['count']:,}", "Upgrade Wave", _AMBER),
        ("Unidentified Linux ('Unknown')", f"{data['unknown_linux_count']:,}", "OS Discovery", _SLATE),
        ("Supported Server (2019/2022/RHEL8+)", f"{supported_srv:,}", "Lift & Shift", _TEAL),
        ("Windows 11 Desktops (VDI)", f"{data['win11_count']:,}", "VDI Scope", _PURPLE),
    ]
    for ri, (lt, lc, la, lcol) in enumerate(eol_rows):
        bg = _LIGHT_BG if ri % 2 == 0 else (1.0, 1.0, 1.0)
        pdf.rect(28, ly, 266, 15.5, fill_rgb=bg, stroke_rgb=_BORDER)
        pdf.rect(28, ly, 3, 15.5, fill_rgb=lcol)
        pdf.text(35, ly + 10.5, lt, size=7.0, bold=(ri in (0, 1, 3)))
        pdf.text(196, ly + 10.5, lc, size=7.2, bold=True, rgb=lcol)
        pdf.text(234, ly + 10.5, la, size=6.9, rgb=_DARK_TXT)
        ly += 15.5

    # 32-bit callout below left table (wrapped cleanly inside 266pt box)
    pdf.rect(28, ly + 6, 266, 38, fill_rgb=(0.99, 0.94, 0.94), stroke_rgb=_CORAL)
    pdf.text(
        34,
        ly + 17,
        f"{len(data['bit32_recs'])} 32-Bit OS VMs (Replatform / GCVE):",
        size=7.3,
        bold=True,
        rgb=_CORAL,
    )
    bit32_list = ", ".join(r.machine_id for r in data["bit32_recs"][:10])
    if len(data["bit32_recs"]) > 10:
        bit32_list += f" (+{len(data['bit32_recs']) - 10} more)"
    pdf.wrapped_text(
        34,
        ly + 28,
        bit32_list or "None",
        max_chars=52,
        size=6.9,
        leading=9.2,
        rgb=_DARK_TXT,
        max_lines=2,
    )

    # Right table (x=306, w=278): Top 9 High-Memory Enterprise VMs
    pdf.text(306, y, "Top High-Memory Enterprise / DB Candidates (>=64 GiB)", size=9.2, bold=True, rgb=_NAVY)
    pdf.rect(306, y + 7, 278, 15, fill_rgb=_NAVY)
    rcols = [310, 360, 386, 420, 464, 554]
    for cx, ht in zip(rcols, ["VM ID", "CPU", "RAM", "Disk", "OS", "State"]):
        pdf.text(cx, y + 17.5, ht, size=7.3, bold=True, rgb=(1.0, 1.0, 1.0))

    ry = y + 22
    for ri, hm in enumerate(data["high_mem_64"][:9]):
        bg = _LIGHT_BG if ri % 2 == 0 else (1.0, 1.0, 1.0)
        pdf.rect(306, ry, 278, 15.5, fill_rgb=bg, stroke_rgb=_BORDER)
        os_short = (
            hm.os_name.replace("Microsoft ", "")
            .replace("Windows Server ", "Win ")
            .replace("Red Hat Enterprise Linux ", "RHEL ")
            .replace("Oracle Linux ", "Oracle ")
            .replace(" (64-bit)", "")
            .replace(" (32-bit)", " 32b")
            .replace("Datacenter", "DC")
            .replace("Standard", "Std")[:21]
        )
        disk_str = (
            f"{hm.total_disk_allocated_gib/1024:.1f}T"
            if hm.total_disk_allocated_gib >= 1024
            else f"{hm.total_disk_allocated_gib:.0f}G"
        )
        st_str = "Run" if hm.power_state_rvtools == "poweredOn" else "Off"
        vals = [hm.machine_id[:12], str(hm.cores), f"{hm.memory_gib:.0f}G", disk_str, os_short, st_str]
        for ci, (cx, vt) in enumerate(zip(rcols, vals)):
            pdf.text(cx, ry + 10.5, vt, size=7.0, bold=(ci in (0, 2)))
        ry += 15.5

    # Section 10: Host / Cluster Density Topology
    y_host = max(ly + 54, ry + 18)
    host_bars = [
        (f"Core Clusters (>=10 VMs: {data['core_hosts_count']} clusters)", float(data["core_hosts_vms"]), _BLUE),
        (f"Mid-Density (4-9 VMs: {data['mid_hosts_count']} clusters)", float(data["mid_hosts_vms"]), _TEAL),
        (f"Low-Density (1-3 VMs: {data['edge_hosts_count']} clusters)", float(data["edge_hosts_vms"]), _PURPLE),
    ]
    y_host = pdf.draw_horizontal_bar_chart(
        28,
        y_host,
        556,
        f"{src_plat} Host / Cluster Density Topology ({data['total_hosts']:,} Unique Hosts/Clusters -> {total_vms:,} VMs)",
        host_bars,
        total_for_pct=total_vms,
        label_w=218,
        row_h=17.5,
    )
    pdf.rect(28, y_host + 4, 556, 46, fill_rgb=_LIGHT_BG, stroke_rgb=_BORDER)
    pdf.rect(28, y_host + 4, 4, 46, fill_rgb=_PURPLE)
    pdf.text(38, y_host + 17, "Topology & Consolidation Takeaway:", size=8.2, bold=True, rgb=_NAVY)
    core_pct = data["core_hosts_vms"] / max(1, total_vms) * 100.0
    pdf.wrapped_text(
        38,
        y_host + 29,
        f"{data['core_hosts_count']:,} of {data['total_hosts']:,} {src_plat} hosts/clusters run >=10 VMs each, concentrating "
        f"{data['core_hosts_vms']:,} VMs ({core_pct:.1f}% of fleet). {data['mid_hosts_count']} mid-density clusters hold "
        f"{data['mid_hosts_vms']:,} VMs and {data['edge_hosts_count']} low-density clusters hold {data['edge_hosts_vms']:,} VMs.",
        max_chars=112,
        size=7.4,
        leading=9.8,
        rgb=_DARK_TXT,
        max_lines=2,
    )

    # =========================================================================
    # PAGES 6 & 7: TOP 10 CUSTOMER DISCOVERY QUESTIONS
    # =========================================================================
    def _render_question_card(q: dict[str, Any], y_pos: float, card_h: float) -> None:
        accent = q["color"]
        pdf.rect(28, y_pos, 556, card_h, fill_rgb=(1.0, 1.0, 1.0), stroke_rgb=_BORDER)
        pdf.rect(28, y_pos, 5, card_h, fill_rgb=accent)
        # Card header strip
        pdf.rect(33, y_pos, 551, 20, fill_rgb=_LIGHT_BG)
        # Number circle / badge
        pdf.rect(38, y_pos + 3, 24, 14, fill_rgb=_NAVY)
        pdf.text(42, y_pos + 13, f"Q{q['num']:02d}", size=8.0, bold=True, rgb=(1.0, 1.0, 1.0))
        pdf.text(68, y_pos + 13.5, q["title"], size=9.0, bold=True, rgb=_NAVY)
        # Priority pill
        pill_w = len(q["priority"]) * 4.5 + 12
        pdf.rect(578 - pill_w, y_pos + 3.5, pill_w, 13, fill_rgb=accent)
        pdf.text(
            584 - pill_w,
            y_pos + 12.5,
            q["priority"],
            size=6.8,
            bold=True,
            rgb=(1.0, 1.0, 1.0),
        )

        # Evidence
        cy = y_pos + 32
        pdf.text(38, cy, "Evidence:", size=7.5, bold=True, rgb=_MUTED_TXT)
        cy = pdf.wrapped_text(
            82, cy, q["evidence"], max_chars=104, size=7.4, leading=9.6, rgb=_DARK_TXT, max_lines=2
        )
        # Question
        cy += 3
        pdf.text(38, cy, "Ask:", size=7.6, bold=True, rgb=_BLUE)
        cy = pdf.wrapped_text(
            82, cy, q["question"], max_chars=102, size=7.6, leading=9.8, bold=True, rgb=_NAVY, max_lines=2
        )
        # Why it matters
        cy += 3
        pdf.text(38, cy, "Impact:", size=7.5, bold=True, rgb=_TEAL)
        pdf.wrapped_text(
            82, cy, q["impact"], max_chars=104, size=7.3, leading=9.5, rgb=_MUTED_TXT, max_lines=2
        )

    # Page 6: Questions 1 - 5
    pdf.new_page()
    pdf.draw_page_header(
        "5. Top 10 Customer Discovery Questions (Questions 1 - 5)",
        "Data-Backed Technical, Licensing, Storage & Architecture Questions Prioritized by GCP TCO Impact",
    )
    qy = 62
    for q in data["discovery_questions"][:5]:
        _render_question_card(q, qy, card_h=128)
        qy += 136

    # Page 7: Questions 6 - 10 + 30-Day Next Steps Strip
    pdf.new_page()
    pdf.draw_page_header(
        "6. Top 10 Customer Discovery Questions (Questions 6 - 10) & Next Steps",
        "OS Modernization, Compatibility, Migration Blockers, Utilization Rightsizing & Wave Planning",
    )
    qy = 58
    for q in data["discovery_questions"][5:10]:
        _render_question_card(q, qy, card_h=118)
        qy += 124

    # Recommended 30-Day Next Steps Box
    ny = qy + 4
    pdf.rect(28, ny, 556, 68, fill_rgb=_LIGHT_BG, stroke_rgb=_NAVY, line_w=0.8)
    pdf.rect(28, ny, 556, 17, fill_rgb=_NAVY)
    pdf.text(
        36,
        ny + 11.5,
        "Recommended 30-Day Discovery & TCO Refinement Action Plan",
        size=8.5,
        bold=True,
        rgb=(1.0, 1.0, 1.0),
    )
    steps = [
        f"Week 1: Review Q1-Q5 ({mega_s['count']:,} Mega-Storage VMs, GCVE vs. GCE landing zones, DB/SQL BYOL) and refine TCO.",
        f"Week 2: Deploy Discovery Client (14-30d perf capture) + identify {data['unknown_linux_count']:,} Unknown Linux VMs and used disk space.",
        f"Week 3-4: Plan OS remediation ({data['eol_server_count']} EOL + {gs['near-eol-win2016']['count']} Win2016), map app dependencies, and lock Wave 1 Pilot.",
    ]
    sy = ny + 29
    for st in steps:
        pdf.text(36, sy, f"- {st}", size=7.0, rgb=_DARK_TXT)
        sy += 13.0

    pdf.add_footers(project_id=project_id, generated_at=now_str)
    return pdf.to_bytes()


def build_comprehensive_assessment_markdown(
    records: list[VMRecord],
    raw_assets: list[Any],
    project_id: str,
    location: str,
    df_disks_raw: pd.DataFrame | None = None,
) -> str:
    """Builds the companion Markdown version of the all-encompassing assessment & Top 10 Discovery Questions."""
    data = _analyze_fleet_for_report(records, raw_assets, df_disks_raw=df_disks_raw)
    base = data["base"]
    gs = data["group_summaries"]
    now_str = datetime.datetime.now(tz=datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    lines = [
        "# GCP Migration Center — Comprehensive Infrastructure Assessment & Discovery Report",
        "",
        f"- **Project**: `{project_id}` (`{location}`)",
        f"- **Generated At**: `{now_str}`",
        f"- **Total Servers / VMs**: **{base['total_vms']:,}** ({gs['powered-on-servers']['count']:,} Active / {gs['powered-off-decommission-candidates']['count']:,} Stopped)",
        f"- **{data['source_platform']} Hosts / Clusters**: **{data['total_hosts']:,}** ({data['core_hosts_count']} Core / {data['mid_hosts_count']} Mid / {data['edge_hosts_count']} Low-Density)",
        f"- **Compute / Memory / Storage**: **{int(base['cpu']['total']):,} vCPUs** | **{base['mem_tib']['total']:,.2f} TiB RAM** | **{base['alloc_tib']['total']:,.2f} TiB Allocated** ({base['used_tib']['total']:,.2f} TiB Used)",
        "",
        "---",
        "",
        "## 1. Migration Center Use-Case Groupings",
        "",
        "| Group ID | VMs | Active | Stopped | vCPUs | RAM (TiB) | Alloc Disk (TiB) | Used Disk (TiB) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for gid in ["all-servers", *list(USE_CASE_GROUP_METADATA.keys())]:
        g = gs.get(gid, {})
        lines.append(
            f"| `{gid}` | {g.get('count',0):,} | {g.get('active',0):,} | {g.get('stopped',0):,} | "
            f"{g.get('cpus',0):,} | {g.get('mem_tib',0.0):,.2f} | {g.get('alloc_tib',0.0):,.2f} | {g.get('used_tib',0.0):,.2f} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. Top 10 Customer Discovery Questions",
            "",
        ]
    )
    for q in data["discovery_questions"]:
        lines.extend(
            [
                f"### Q{q['num']}. {q['title']} (`{q['priority']}`)",
                f"- **Data Evidence**: {q['evidence']}",
                f"- **Customer Question**: *{q['question']}*",
                f"- **GCP Architecture & TCO Impact**: {q['impact']}",
                "",
            ]
        )

    return "\n".join(lines)


def try_upload_to_google_drive(
    data_bytes: bytes,
    filename: str,
    mime_type: str = "application/pdf",
    folder_id: str | None = None,
) -> tuple[bool, str]:
    """Attempts to upload a file to the user's Google Drive using ADC if Drive OAuth scope is authorized."""
    try:
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/drive.file"]
        )
        auth_req = google.auth.transport.requests.Request()
        creds.refresh(auth_req)
        token = creds.token
    except Exception as e:
        return (
            False,
            f"Google Drive OAuth scope not authorized in current ADC ({e}). "
            "Run `gcloud auth application-default login --scopes=https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file` to enable direct Drive uploads.",
        )

    metadata: dict[str, Any] = {"name": filename}
    if folder_id:
        metadata["parents"] = [folder_id]

    boundary = "-------mc_data_prep_drive_boundary"
    body = (
        f"--{boundary}\r\n"
        f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8") + data_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    project_id = get_project_id()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": f"multipart/related; boundary={boundary}",
    }
    if project_id:
        headers["X-Goog-User-Project"] = project_id

    try:
        resp = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,name,webViewLink",
            headers=headers,
            data=body,
            timeout=30,
        )
        if resp.status_code in (200, 201):
            info = resp.json()
            link = info.get("webViewLink") or f"https://drive.google.com/file/d/{info.get('id')}/view"
            return True, link
        return (
            False,
            f"Google Drive API returned HTTP {resp.status_code} (insufficient Drive OAuth scope in current ADC). "
            "Re-authenticate with `--scopes=https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file` to enable direct Drive uploads.",
        )
    except Exception as e:
        return False, f"Google Drive upload failed: {e}"


async def export_comprehensive_assessment_pdf(
    export_prefix: str | None = None,
    upload_to_drive: bool = False,
    tool_context: ToolContext | None = None,
) -> str:
    """Generates and exports an all-encompassing multi-page executive PDF (`comprehensive_assessment_report.pdf`) and companion Markdown (`comprehensive_assessment_report.md`) to Cloud Storage.

    Includes KPI dashboard, donut charts, resource distribution histograms, all 13 Migration Center use-case
    group breakdowns, active-vs-stopped grouped chart, 100% stacked resource share chart, storage anomaly
    analysis, disk provisioning hygiene, 2D compute-vs-memory bubble scatter plot, OS lifecycle risk chart,
    host density topology, and Top 10 data-backed customer discovery questions.

    Args:
        export_prefix: Optional GCS folder prefix inside the project bucket. Reuses the last export prefix from session state if omitted.
        upload_to_drive: If True, also attempts to upload the generated PDF to Google Drive via Drive API v3 (requires Drive OAuth scope on ADC).
        tool_context: The ADK tool context.

    Returns:
        Summary with GCS URIs (and Drive link/status if requested) and key executive findings.
    """
    project_id = get_project_id()
    location = (
        os.environ.get("GCP_LOCATION")
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or "us-central1"
    )
    if location == "global":
        location = "us-central1"

    if not project_id:
        return "Error: GCP Project ID could not be determined."

    parent = f"projects/{project_id}/locations/{location}"

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        raw_assets = list(
            client.list_assets(
                request=migrationcenter_v1.ListAssetsRequest(
                    parent=parent,
                    page_size=1000,
                    view=migrationcenter_v1.AssetView.ASSET_VIEW_FULL,
                )
            )
        )
    except Exception as e:
        return f"Error querying Migration Center assets in {parent}: {e}"

    if not raw_assets:
        return f"Error: No assets found in Migration Center ({parent}). Import servers first."

    records = [_asset_to_vm_record(a, i + 1) for i, a in enumerate(raw_assets)]

    # Optional: load raw diskInfo.csv from session artifacts for exact Hyper-V StorageTypeLabel breakdown
    df_disks_raw: pd.DataFrame | None = None
    if tool_context:
        for cand in ("diskInfo.csv", "diskInfo_nov2026.csv"):
            try:
                part = await tool_context.load_artifact(cand)
                if part:
                    txt = part.text or (
                        part.inline_data.data.decode("utf-8")
                        if part.inline_data
                        else ""
                    )
                    if txt:
                        df_disks_raw = pd.read_csv(io.StringIO(txt))
                        break
            except Exception:
                pass

    pdf_bytes = build_comprehensive_assessment_pdf(
        records=records,
        raw_assets=raw_assets,
        project_id=project_id,
        location=location,
        df_disks_raw=df_disks_raw,
    )
    md_text = build_comprehensive_assessment_markdown(
        records=records,
        raw_assets=raw_assets,
        project_id=project_id,
        location=location,
        df_disks_raw=df_disks_raw,
    )

    # Resolve export prefix
    gcs_prefix = ""
    if export_prefix and str(export_prefix).strip():
        gcs_prefix = re.sub(
            r"[^a-zA-Z0-9_/-]", "_", str(export_prefix).strip().strip("/")
        ).replace("..", "_")
    elif tool_context is not None and getattr(tool_context, "state", None) is not None:
        try:
            gcs_prefix = str(tool_context.state.get("last_export_prefix") or "")
        except Exception:
            gcs_prefix = ""
    if not gcs_prefix:
        gcs_prefix = f"exports/assessment-{time.strftime('%Y%m%d-%H%M%S')}"

    try:
        if tool_context:
            await tool_context.save_artifact(
                "comprehensive_assessment_report.pdf",
                types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            )
            await tool_context.save_artifact(
                "comprehensive_assessment_report.md",
                types.Part(text=md_text),
            )

        pdf_uri = write_gcs_bytes(
            f"{gcs_prefix}/comprehensive_assessment_report.pdf",
            pdf_bytes,
            content_type="application/pdf",
        )
        md_uri = write_gcs_bytes(
            f"{gcs_prefix}/comprehensive_assessment_report.md",
            md_text.encode("utf-8"),
            content_type="text/markdown",
        )
    except Exception as e:
        return f"Error uploading comprehensive assessment report to Cloud Storage: {e}"

    drive_note = ""
    if upload_to_drive:
        ok, info = try_upload_to_google_drive(
            pdf_bytes,
            f"{project_id}_comprehensive_assessment_report.pdf",
            mime_type="application/pdf",
        )
        if ok:
            drive_note = f"- **Google Drive Link**: {info}\n"
        else:
            drive_note = f"- **Google Drive Status**: Skipped — {info}\n"

    bucket_name = get_bucket_name()
    return (
        f"### Comprehensive Executive Assessment & Discovery Report Exported\n"
        f"- **Project**: `{project_id}` (`{location}`) | **Fleet**: **{len(records):,} VMs**\n"
        f"- **GCS Folder**: `gs://{bucket_name}/{gcs_prefix}/`\n"
        f"- **Comprehensive PDF Report (7 pages, vector charts & Top 10 Discovery Questions)**: `{pdf_uri}` ({len(pdf_bytes):,} bytes)\n"
        f"- **Companion Markdown Report**: `{md_uri}`\n"
        f"{drive_note}"
    )
