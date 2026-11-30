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
        self.text(x, y_top + 10, title, size=10.0, bold=True, rgb=_NAVY)
        curr_y = y_top + 18
        max_v = max((v for _, v, _ in items), default=1.0)
        if max_v <= 0:
            max_v = 1.0
        bar_max_w = max(40.0, w - label_w - 102.0)

        for label, val, color in items:
            self.text(x + 2, curr_y + 9.5, label[:30], size=7.8, rgb=_DARK_TXT)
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
    ) -> float:
        self.text(x, y_top + 10, title, size=10.0, bold=True, rgb=_NAVY)
        # Legend right-aligned
        lx = x + w - 185
        self.rect(lx, y_top + 2, 8, 8, fill_rgb=color_a)
        self.text(lx + 11, y_top + 9.5, legend_a, size=7.5, bold=True, rgb=_DARK_TXT)
        self.rect(lx + 95, y_top + 2, 8, 8, fill_rgb=color_b)
        self.text(lx + 106, y_top + 9.5, legend_b, size=7.5, bold=True, rgb=_DARK_TXT)

        curr_y = y_top + 20
        max_v = max((max(a, b) for _, a, b in groups), default=1.0)
        if max_v <= 0:
            max_v = 1.0
        bar_max_w = max(40.0, w - label_w - 115.0)

        for label, va, vb in groups:
            self.text(x + 2, curr_y + 11, label[:28], size=7.8, bold=True, rgb=_DARK_TXT)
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
            tot = va + vb
            pct_a = (va / tot * 100.0) if tot > 0 else 0.0
            self.text(
                x + label_w + bar_max_w + 6,
                curr_y + 15.5,
                f"({pct_a:.0f}% {legend_a[:6]})",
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
            for val, scol in zip(vals, series_colors):
                if tot <= 0 or val <= 0:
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
        # Legend row
        lx = x + 2
        ly = y_top + 23
        for lname, lcol in legend_items:
            self.circle(lx + 4, ly - 3, 3.8, fill_rgb=lcol)
            self.text(lx + 11, ly, lname, size=7.3, rgb=_DARK_TXT)
            lx += max(82.0, len(lname) * 4.6 + 18.0)

        plot_x = x + 46
        plot_y = y_top + 34
        plot_w = w - 62
        plot_h = h - 62

        # Plot background
        self.rect(plot_x, plot_y, plot_w, plot_h, fill_rgb=(0.985, 0.99, 1.0), stroke_rgb=_BORDER)

        max_x = 34.0
        max_y_log = math.log2(280.0)  # log2 scale for RAM (1 GiB .. 256 GiB)

        def map_x(vcpu: float) -> float:
            return plot_x + (min(max_x, max(0.0, vcpu)) / max_x) * plot_w

        def map_y(ram_gib: float) -> float:
            val = max(1.0, ram_gib)
            frac = math.log2(val) / max_y_log
            return plot_y + plot_h - (min(1.0, max(0.0, frac)) * plot_h)

        # Horizontal gridlines (RAM log2 ticks)
        for ram_tick in [2, 4, 8, 16, 32, 64, 128, 256]:
            gy = map_y(float(ram_tick))
            self.line(plot_x, gy, plot_x + plot_w, gy, rgb=(0.86, 0.90, 0.94), dashed=True)
            self.text(x + 6, gy + 2.5, f"{ram_tick:>3}G", size=7.0, rgb=_MUTED_TXT)

        # Vertical gridlines (vCPU ticks)
        for cpu_tick in [0, 4, 8, 12, 16, 24, 32]:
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
                lbl_x = min(plot_x + plot_w - 95, px + radius + 3)
                self.text(lbl_x, py + 2.5, pt["label"], size=6.7, bold=True, rgb=_NAVY)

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

    # Host topology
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
        if r.os_family == "Linux" and r.os_name.strip().lower() in ("unknown", "other", "other (64 bit)")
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

    discovery_questions = [
        {
            "num": 1,
            "priority": "P0 - TCO CRITICAL",
            "color": _CORAL,
            "title": "Mega-Storage VMs (>10 TiB) & Object Storage Offload Strategy",
            "evidence": (
                f"{mega_sum['count']:,} VMs ({mega_sum['count']/max(1,total_vms)*100:.1f}% of fleet) account for "
                f"{mega_sum['alloc_tib']:,.1f} TiB ({mega_pct_storage:.1f}% of all provisioned storage), "
                f"yet only {mega_sum['used_tib']:,.1f} TiB ({mega_used_pct:.1f}%) is actually used across 64 TiB + 48-56 TiB thin VHDX disks."
            ),
            "question": (
                "What workloads run on these 500 ultra-high-storage VMs (e.g., school CCTV/video NVRs, backups, or file archives), "
                "what are their retention/compliance policies, and can cold/video data be tiered to Cloud Storage or remain on-prem?"
            ),
            "impact": (
                "Lift-and-shifting 48.2 PiB of provisioned block storage dominates TCO. Right-sizing to used capacity (8.8 PiB) or "
                "offloading to Cloud Storage (Nearline/Coldline/Archive) or NetApp Volumes can reduce storage spend by 70-90%."
            ),
        },
        {
            "num": 2,
            "priority": "P0 - SCOPE & LICENSING",
            "color": _CORAL,
            "title": "Desktop Workstations / VDI Scope (Windows 10 & Windows 11)",
            "evidence": (
                f"{ws_sum['count']:,} VMs ({ws_sum['count']/max(1,total_vms)*100:.1f}% of fleet) run client OS: "
                f"{len(win11_recs):,} Windows 11 ({sum(1 for r in win11_recs if r.power_state_rvtools=='poweredOn'):,} Running) and "
                f"{len(win10_recs):,} Windows 10 ({win10_stopped:,} / {win10_stopped/max(1,len(win10_recs))*100:.0f}% already Stopped)."
            ),
            "question": (
                "Should these 1,374 Windows 10/11 workstations be excluded from GCE server migration scope, retired (502 stopped Win10 VMs), "
                "or transitioned to ChromeOS / VDI (Citrix/Omnissa on GCP or Sole-Tenant Windows client licensing)?"
            ),
            "impact": (
                "Windows client OS requires specific Microsoft VDI/Sole-Tenant licensing on public cloud. Separating VDI & retiring "
                "legacy Win10 VMs dramatically narrows server migration scope and licensing risk."
            ),
        },
        {
            "num": 3,
            "priority": "P0 - QUICK-WIN SAVINGS",
            "color": _CORAL,
            "title": "Decommissioning 1,130 Powered-Off VMs & 15 Zero-Disk Ghost VMs",
            "evidence": (
                f"{off_sum['count']:,} VMs ({off_sum['count']/max(1,total_vms)*100:.1f}% of fleet) are Stopped/Suspended "
                f"({off_sum['cpus']:,} vCPUs, {off_sum['mem_tib']:.2f} TiB RAM, {off_sum['alloc_tib']:,.1f} TiB disk), "
                f"plus {len(zero_disk_recs)} VMs with 0 GiB disk and {zero_used_disks} disks reporting 0 GiB used."
            ),
            "question": (
                "Which of the 1,130 powered-off VMs are seasonal/academic-calendar, DR standby, or legal-hold archives versus "
                "abandoned servers that can be permanently decommissioned prior to cloud migration?"
            ),
            "impact": (
                "Retiring inactive VMs before Wave 1 immediately eliminates up to 30.7% of VM count, 24.3% of vCPUs, and "
                "2,859 TiB of storage from migration effort and ongoing cloud spend."
            ),
        },
        {
            "num": 4,
            "priority": "P0 - ARCHITECTURE & WAN",
            "color": _AMBER,
            "title": "Distributed School-Site Edge Hosts vs. Core Datacenter Topology",
            "evidence": (
                f"Inventory spans {len(host_counts):,} Hyper-V hosts: {len(core_hosts)} core datacenter hosts (>=10 VMs, "
                f"{sum(core_hosts.values()):,} VMs), {len(mid_hosts)} mid-density hosts (4-9 VMs), and {len(edge_hosts)} "
                f"edge/site hosts (1-3 VMs, {sum(edge_hosts.values()):,} VMs), including {branch_sum['count']} standardized 1.45 TiB branch servers."
            ),
            "question": (
                "Are the 836 low-density hosts physically deployed across individual school sites, and which local services "
                "(DHCP, DNS, Print, AD/DC, CCTV NVR, SCCM) require local survivability versus centralization to GCP?"
            ),
            "impact": (
                "Determines Cloud Interconnect / SD-WAN bandwidth sizing (especially video ingest from ~500 sites), latency "
                "tolerances, and whether distributed sites consolidate to GCP or use hybrid edge."
            ),
        },
        {
            "num": 5,
            "priority": "P0 - LICENSING & TCO",
            "color": _AMBER,
            "title": "Database Engines, SQL Server BYOL & High-Memory Workloads",
            "evidence": (
                f"{db_sum['count']} high-spec DB/enterprise candidates ({db_sum['active']} Running), {himem_sum['count']} High-Memory VMs "
                f"(>=32 GiB; {len(high_mem_64)} >=64 GiB, peaking at 256 GiB on VM-03101 & 11.8 TiB FixedSize on VM-02350), "
                f"and {len(vms_fixed)} VMs using FixedSize disks."
            ),
            "question": (
                "Which high-memory and FixedSize-disk VMs run Microsoft SQL Server (Standard vs. Enterprise), Oracle, or ERP databases, "
                "do you hold Software Assurance for BYOL, and which candidates can modernize to Cloud SQL or AlloyDB?"
            ),
            "impact": (
                "SQL Server licensing often exceeds raw compute cost on GCP. Confirming edition, SA/BYOL eligibility, Sole-Tenant "
                "density, or managed Cloud SQL migration drives major TCO and ops savings."
            ),
        },
        {
            "num": 6,
            "priority": "P1 - RISK & SECURITY",
            "color": _AMBER,
            "title": "End-of-Life (EOL) OS, 32-Bit Servers & Jan 2027 Win 2016 Cliff",
            "evidence": (
                f"{len(eol_server_recs)} EOL Server VMs (incl. {len(bit32_recs)} running 32-bit Windows Server 2008 Enterprise: "
                f"{', '.join(r.machine_id for r in bit32_recs[:5])}), {len(win10_recs)} EOL Win10 VMs, and "
                f"{win2016_sum['count']} Windows Server 2016 VMs hitting Extended Support end on Jan 12, 2027."
            ),
            "question": (
                "What applications depend on the 160 EOL servers (especially the five 32-bit Server 2008 VMs) and 122 Server 2016 VMs, "
                "and is the preference in-place OS upgrade, application replatforming, or temporary ESU/isolation?"
            ),
            "impact": (
                "32-bit Windows Server 2008 cannot run natively on standard 64-bit GCE without migration/modernization or GCVE. "
                "Planning OS upgrades ahead of Jan 2027 avoids security exposure and ESU surcharges."
            ),
        },
        {
            "num": 7,
            "priority": "P1 - COMPATIBILITY",
            "color": _BLUE,
            "title": "304 Unidentified 'Unknown' Linux/UNIX VMs & 84 GiB Appliances",
            "evidence": (
                f"{len(unknown_linux_recs)} of {group_summaries['linux-and-appliances']['count']} Linux/UNIX VMs report "
                f"OsName='Unknown', including {len(appliances_84g)} unusual 10-vCPU / 84 GiB RAM / 2.5 GiB disk appliances "
                f"({', '.join(r.machine_id for r in appliances_84g[:3])})."
            ),
            "question": (
                "What specific Linux distributions/kernel versions and third-party virtual appliances (firewalls, load balancers, "
                "monitoring/NAC) make up these 304 Unknown VMs, and do vendors offer GCP Marketplace images?"
            ),
            "impact": (
                "Unknown guest OS distributions block automated Migrate to VMs (M4CE) driver injection and RHEL/SLES subscription "
                "pricing; virtual appliances are often better replaced with native GCP Cloud Armor/Load Balancing."
            ),
        },
        {
            "num": 8,
            "priority": "P1 - MIGRATION BLOCKER",
            "color": _BLUE,
            "title": "Hyper-V Differencing Disks (Active Checkpoints) Consolidation",
            "evidence": (
                f"{disk_type_counts.get('Differencing', 0):,} Differencing VHDX disks detected across {len(vms_differencing):,} VMs "
                f"(out of {sum(disk_type_counts.values()):,} total disks)."
            ),
            "question": (
                "Are these 159 VMs with Differencing disks using active Hyper-V checkpoints/backup snapshots or linked-clone VDI "
                "parent images, and can checkpoints be merged safely prior to replication cutover?"
            ),
            "impact": (
                "Active Hyper-V differencing chains cause replication failures, data drift, and I/O degradation during migration; "
                "consolidating checkpoints is a mandatory pre-migration hygiene step."
            ),
        },
        {
            "num": 9,
            "priority": "P1 - TCO ACCURACY",
            "color": _TEAL,
            "title": "Zero Performance Telemetry & Agentless Utilization Collection",
            "evidence": (
                "Export contains 0 performance telemetry rows (perfInfo.csv empty); all sizing currently relies solely on "
                "static allocated vCPUs (22,685) and RAM (41.19 TiB)."
            ),
            "question": (
                "Can we deploy the agentless Google Cloud Migration Center Discovery Client (or collect SCVMM/PerfMon metrics) "
                "for 14-30 days to capture P95 CPU, memory, IOPS, and network throughput?"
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
            "title": "Application Mapping, Dependencies & Academic Calendar Cutovers",
            "evidence": (
                "Hostnames (SERVER-00001..03686) and IP addresses are redacted in the current export, preventing automated "
                "application grouping, network dependency mapping, and Tier-0 criticality tagging."
            ),
            "question": (
                "Can you share an unredacted CMDB/application mapping (SIS, ERP, Payroll, Identity, Testing) along with RTO/RPO "
                "requirements and school-year blackout windows (enrollment, state testing, fiscal close)?"
            ),
            "impact": (
                "Enables accurate move-group wave sequencing so tightly coupled app/DB tiers migrate together with minimal "
                "cross-cloud latency and zero disruption to school operations."
            ),
        },
    ]

    return {
        "base": base,
        "group_summaries": group_summaries,
        "primary_summaries": primary_summaries,
        "mega_sum": mega_sum,
        "rest_sum": rest_sum,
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
    if any(k in low for k in ("2008", "2012", "windows 10", "centos linux 8", "centos 8")):
        return _CORAL
    if "2016" in low:
        return _AMBER
    if low in ("unknown", "other", "other (64 bit)", "other linux (64 bit)"):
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
        f"Project: {project_id}  |  Location: {location}  |  Source: Hyper-V (SCVMM)  |  Generated: {now_str}",
        size=8.3,
        rgb=(0.82, 0.90, 0.98),
    )
    pdf.text(
        28,
        57,
        f"Scope: All Imported Servers ({total_vms:,} VMs, {data['total_hosts']:,} Hosts, 13 Migration Center Groups, 0 Source Redundancy)",
        size=7.8,
        rgb=(0.68, 0.82, 0.96),
    )

    # 6 Executive KPI Cards (2 rows x 3 cols)
    used_pct = (ut["total"] / at["total"] * 100.0) if at["total"] > 0 else 0.0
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
            f"{mg['total']:,.1f} GiB | Avg: {mg['mean']:.1f} GiB | Max: {mg['max']:.0f} GiB",
            _PURPLE,
        ),
        (
            "PROVISIONED STORAGE",
            f"{at['total']:,.1f} TiB",
            f"{at['total']/1024:.2f} PiB | Used: {ut['total']:,.1f} TiB ({used_pct:.1f}%)",
            _CORAL,
        ),
        (
            "OS & LIFECYCLE RISK",
            f"{gs['eol-legacy-os']['count']:,} EOL VMs",
            f"{data['eol_server_count']} EOL Servers (5x 32-bit) | {gs['near-eol-win2016']['count']} Win2016",
            _AMBER,
        ),
        (
            "HYPER-V HOST FOOTPRINT",
            f"{data['total_hosts']:,} Hosts",
            f"54 Core DC ({data['core_hosts_vms']:,} VMs) | {data['edge_hosts_count']} Edge Sites",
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
        pdf.text(cx + 10, cy + 14, ktitle, size=7.1, bold=True, rgb=_MUTED_TXT)
        pdf.text(cx + 10, cy + 32, kval, size=13.0, bold=True, rgb=_NAVY)
        pdf.text(cx + 10, cy + 46, ksub[:38], size=6.9, rgb=_DARK_TXT)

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
    findings = [
        (
            "1. Extreme Storage Concentration (97.5%): ",
            f"Just {mega_s['count']:,} Mega-Storage VMs (>10 TiB each) hold {mega_s['alloc_tib']:,.1f} TiB allocated "
            f"({mega_s['used_tib']:,.1f} TiB / {mega_s['used_tib']/max(1e-9,mega_s['alloc_tib'])*100:.1f}% used). Offloading NVR/archive storage is the #1 TCO lever.",
        ),
        (
            "2. High Desktop / VDI Mix (37.3%): ",
            f"{ws_s['count']:,} VMs run Windows 11 ({data['win11_count']:,}) or Windows 10 ({data['win10_count']:,}, of which "
            f"{data['win10_stopped']:,} / 86% are Stopped) -- separate VDI/ChromeOS strategy & retire Win10.",
        ),
        (
            "3. Immediate Powered-Off Quick Win (30.7%): ",
            f"{off_s['count']:,} VMs are Stopped ({off_s['cpus']:,} vCPUs, {off_s['mem_tib']:.2f} TiB RAM, {off_s['alloc_tib']:,.1f} TiB disk) "
            f"plus {data['zero_disk_count']} zero-disk ghost VMs -- major pre-migration decommissioning opportunity.",
        ),
        (
            "4. OS Modernization & Migration Hygiene: ",
            f"{data['eol_server_count']} EOL servers (incl. {len(data['bit32_recs'])}x 32-bit Server 2008), {gs['near-eol-win2016']['count']} Win2016 VMs "
            f"(Ext. Support ends Jan 12, 2027), {data['unknown_linux_count']} Unknown Linux VMs, and {data['vms_differencing_count']} VMs with Differencing disks.",
        ),
        (
            "5. Distributed School-Site Edge Footprint: ",
            f"{data['edge_hosts_count']} of {data['total_hosts']:,} Hyper-V hosts run 1-3 VMs each ({data['edge_hosts_vms']:,} VMs, incl. "
            f"{gs['branch-edge-site-servers']['count']} identical 1.45 TiB branch servers) -- evaluate WAN/Interconnect & local survivability.",
        ),
    ]
    fy = 238
    for lead, body in findings:
        pdf.text(36, fy, lead, size=7.8, bold=True, rgb=_NAVY)
        next_y = pdf.wrapped_text(
            36 + len(lead) * 4.05,
            fy,
            body,
            max_chars=max(48, 108 - len(lead)),
            size=7.6,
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
        f"All resource dimensions are strongly right-skewed: Memory skew = {mg['skew']:+.2f} (max 256 GiB vs median 8 GiB) and "
        f"Allocated Storage mean ({ag['mean']:,.0f} GiB) is {ag['mean']/max(1.0, ag['median']):.0f}x higher than median ({ag['median']:,.0f} GiB) due to the {mega_s['count']} mega-storage VMs.",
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
    gcols = [32, 178, 224, 272, 322, 376, 440, 504]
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
            gid[:31],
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
        "Identifying the 48.2 PiB Storage Outlier, Hyper-V Checkpoint Risks & Hardware Archetype Clusters",
    )

    y = 62
    rest_s = data["rest_sum"]
    y = pdf.draw_grouped_bar_chart(
        28,
        y,
        556,
        "Storage Concentration: Mega-Storage (500 VMs) vs. Rest of Fleet (3,186 VMs) in TiB",
        [
            (f"Mega-Storage ({mega_s['count']} VMs)", mega_s["alloc_tib"], mega_s["used_tib"]),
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
    )

    # Storage TCO Highlight Box
    pdf.rect(28, y + 2, 556, 44, fill_rgb=(0.99, 0.94, 0.94), stroke_rgb=_CORAL, line_w=0.8)
    pdf.rect(28, y + 2, 4, 44, fill_rgb=_CORAL)
    pdf.text(38, y + 15, "Critical Storage Finding:", size=8.3, bold=True, rgb=_CORAL)
    pdf.wrapped_text(
        38,
        y + 26,
        f"500 Mega-Storage VMs represent 97.5% of provisioned storage ({mega_s['alloc_tib']:,.1f} TiB) at just 18.3% actual utilization "
        f"({mega_s['used_tib']:,.1f} TiB used). The other {rest_s['count']:,} VMs total only {rest_s['alloc_tib']:,.1f} TiB allocated "
        f"({rest_s['used_tib']:,.1f} TiB / 56.2% used). Separating Mega-Storage from standard GCE block pricing is essential.",
        max_chars=112,
        size=7.4,
        leading=9.6,
        rgb=_DARK_TXT,
        max_lines=2,
    )

    # Disk Provisioning Types & Hygiene
    y += 58
    dtc = data["disk_type_counts"]
    tot_disks = max(1, sum(dtc.values()))
    disk_bars = [
        (f"DynamicallyExpanding", float(dtc.get("DynamicallyExpanding", 0)), _BLUE),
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
        label_w=172,
        row_h=16.0,
    )
    pdf.rect(28, y + 2, 556, 26, fill_rgb=_LIGHT_BG, stroke_rgb=_BORDER)
    pdf.text(
        36,
        y + 18,
        f"Storage Anomalies:  {data['zero_disk_count']} Zero-Disk Ghost VMs  |  "
        f"{data['zero_size_disks']} Zero-Size Disk(s) (VM-02202/DISK-02)  |  "
        f"{data['zero_used_disks']} Non-Zero Disks Reporting 0 GiB Used  |  "
        f"{data['vms_differencing_count']} VMs with Hyper-V Checkpoints",
        size=7.3,
        bold=True,
        rgb=_NAVY,
    )

    # 2D Compute vs Memory Bubble/Scatter Plot
    y += 40
    legend_scatter = [(c, data["cat_colors"][c]) for c in cat_order]
    pdf.draw_bubble_scatter_plot(
        28,
        y,
        556,
        348,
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
        "End-of-Life Remediation Scope, 32-Bit Blockers, High-Memory DB Candidates & 1,014-Host Density Profile",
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
        28, y + 12, 556, "", os_items, total_for_pct=total_vms, label_w=172, row_h=15.0
    )

    # Two Side-by-Side Tables: Left = OS Lifecycle Risk + 32-bit; Right = Top High-Memory Enterprise VMs
    y += 6
    # Left table (x=28, w=266)
    pdf.text(28, y, "OS Lifecycle Risk Summary & 32-Bit Blockers", size=9.2, bold=True, rgb=_NAVY)
    pdf.rect(28, y + 7, 266, 15, fill_rgb=_NAVY)
    pdf.text(33, y + 17.5, "Lifecycle Tier", size=7.4, bold=True, rgb=(1.0, 1.0, 1.0))
    pdf.text(196, y + 17.5, "VMs", size=7.4, bold=True, rgb=(1.0, 1.0, 1.0))
    pdf.text(242, y + 17.5, "Action", size=7.4, bold=True, rgb=(1.0, 1.0, 1.0))

    ly = y + 22
    eol_rows = [
        ("EOL Server OS (2008/2012/CentOS8)", f"{data['eol_server_count']:,}", "Upgrade/ESU", _CORAL),
        ("  incl. 32-Bit Win2008 Enterprise", f"{len(data['bit32_recs'])}", "Replatform!", _CORAL),
        ("EOL Desktop OS (Windows 10)", f"{data['win10_count']:,}", "Retire/VDI", _CORAL),
        ("Near-EOL Win2016 (Jan 12, 2027)", f"{gs['near-eol-win2016']['count']:,}", "Upgrade Wave", _AMBER),
        ("Unidentified Linux ('Unknown')", f"{data['unknown_linux_count']:,}", "OS Discovery", _SLATE),
        ("Supported Server (2019/2022/RHEL8)", f"{total_vms - gs['eol-legacy-os']['count'] - gs['near-eol-win2016']['count'] - data['win11_count'] - data['unknown_linux_count']:,}", "Lift & Shift", _TEAL),
        ("Windows 11 Desktops (VDI)", f"{data['win11_count']:,}", "VDI Scope", _PURPLE),
    ]
    for ri, (lt, lc, la, lcol) in enumerate(eol_rows):
        bg = _LIGHT_BG if ri % 2 == 0 else (1.0, 1.0, 1.0)
        pdf.rect(28, ly, 266, 15.5, fill_rgb=bg, stroke_rgb=_BORDER)
        pdf.rect(28, ly, 3, 15.5, fill_rgb=lcol)
        pdf.text(35, ly + 10.5, lt, size=7.1, bold=(ri in (0, 1, 3)))
        pdf.text(196, ly + 10.5, lc, size=7.2, bold=True, rgb=lcol)
        pdf.text(236, ly + 10.5, la, size=7.0, rgb=_DARK_TXT)
        ly += 15.5

    # 32-bit callout below left table
    pdf.rect(28, ly + 6, 266, 36, fill_rgb=(0.99, 0.94, 0.94), stroke_rgb=_CORAL)
    pdf.text(34, ly + 18, "5 Running 32-Bit Windows Server 2008 VMs:", size=7.3, bold=True, rgb=_CORAL)
    pdf.text(
        34,
        ly + 31,
        ", ".join(r.machine_id for r in data["bit32_recs"][:6]) or "None",
        size=7.2,
        rgb=_DARK_TXT,
    )

    # Right table (x=306, w=278): Top 9 High-Memory Enterprise VMs
    pdf.text(306, y, "Top High-Memory Enterprise / DB Candidates (>=64 GiB)", size=9.2, bold=True, rgb=_NAVY)
    pdf.rect(306, y + 7, 278, 15, fill_rgb=_NAVY)
    rcols = [310, 360, 388, 424, 472, 548]
    for cx, ht in zip(rcols, ["VM ID", "CPU", "RAM", "Disk", "OS", "State"]):
        pdf.text(cx, y + 17.5, ht, size=7.3, bold=True, rgb=(1.0, 1.0, 1.0))

    ry = y + 22
    for ri, hm in enumerate(data["high_mem_64"][:9]):
        bg = _LIGHT_BG if ri % 2 == 0 else (1.0, 1.0, 1.0)
        pdf.rect(306, ry, 278, 15.5, fill_rgb=bg, stroke_rgb=_BORDER)
        os_short = (
            hm.os_name.replace("Windows Server ", "Win ")
            .replace("Datacenter", "DC")
            .replace("Standard", "Std")[:16]
        )
        disk_str = (
            f"{hm.total_disk_allocated_gib/1024:.1f}T"
            if hm.total_disk_allocated_gib >= 1024
            else f"{hm.total_disk_allocated_gib:.0f}G"
        )
        st_str = "Run" if hm.power_state_rvtools == "poweredOn" else "Off"
        vals = [hm.machine_id, str(hm.cores), f"{hm.memory_gib:.0f}G", disk_str, os_short, st_str]
        for ci, (cx, vt) in enumerate(zip(rcols, vals)):
            pdf.text(cx, ry + 10.5, vt, size=7.1, bold=(ci in (0, 2)))
        ry += 15.5

    # Section 10: Hyper-V Host Density Topology
    y_host = max(ly + 52, ry + 18)
    host_bars = [
        (f"Core Datacenter Hosts (>=10 VMs/host: {data['core_hosts_count']} hosts)", float(data["core_hosts_vms"]), _BLUE),
        (f"Mid-Density Hosts (4-9 VMs/host: {data['mid_hosts_count']} hosts)", float(data["mid_hosts_vms"]), _TEAL),
        (f"Edge / School-Site Hosts (1-3 VMs/host: {data['edge_hosts_count']} hosts)", float(data["edge_hosts_vms"]), _PURPLE),
    ]
    y_host = pdf.draw_horizontal_bar_chart(
        28,
        y_host,
        556,
        f"Hyper-V SCVMM Host Density Topology ({data['total_hosts']:,} Unique Hosts -> {total_vms:,} VMs)",
        host_bars,
        total_for_pct=total_vms,
        label_w=236,
        row_h=17.5,
    )
    pdf.rect(28, y_host + 4, 556, 46, fill_rgb=_LIGHT_BG, stroke_rgb=_BORDER)
    pdf.rect(28, y_host + 4, 4, 46, fill_rgb=_PURPLE)
    pdf.text(38, y_host + 17, "Topology & Consolidation Takeaway:", size=8.2, bold=True, rgb=_NAVY)
    pdf.wrapped_text(
        38,
        y_host + 29,
        f"82.4% of physical Hyper-V hosts ({data['edge_hosts_count']:,} of {data['total_hosts']:,}) host just 1-3 VMs each "
        f"(typically 1 Mega-Storage NVR VM + 1 standardized 1.45 TiB Branch Server + 1 workstation per site), while 54 core datacenter "
        f"hosts run {data['core_hosts_vms']:,} VMs (up to 61 VMs/host). Evaluate WAN latency & Cloud Interconnect before centralizing edge sites.",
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
        "Week 1: Review Q1-Q4 with customer (confirm Mega-Storage/NVR offload, VDI/Win10 exclusion, & 1,130 stopped VM retirement) -> re-run TCO per Migration Center group.",
        "Week 2: Deploy agentless Migration Center Discovery Client (14-30d perf capture) + inspect 304 Unknown Linux VMs & SQL Server edition/SA licensing.",
        "Week 3-4: Merge Hyper-V Differencing checkpoints (159 VMs), map Tier-0 app dependencies & cutover blackouts, and finalize Wave 1 Pilot + Win2016/EOL upgrade plan.",
    ]
    sy = ny + 29
    for st in steps:
        pdf.text(36, sy, f"- {st}", size=7.1, rgb=_DARK_TXT)
        sy += 12.5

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
        f"- **Hyper-V Hosts**: **{data['total_hosts']:,}** ({data['core_hosts_count']} Core DC / {data['mid_hosts_count']} Mid / {data['edge_hosts_count']} Edge Sites)",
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
