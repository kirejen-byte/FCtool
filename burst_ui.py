"""Shared Tk command-burst rendering helpers for FCTool and FCToolPilot.

Pure Tk helper module: depends only on stdlib, ``tkinter``, ``app_path``, and
``command_bursts`` — deliberately does NOT import ``info_tiles`` or ``fc_gui``
so FCToolPilot stays lightweight.
"""
from __future__ import annotations

import os
import tkinter as tk
from typing import Any, Callable, Mapping, Sequence

import command_bursts
from app_path import bundle_dir

_BURST_ICON_STEMS: dict[str, str] = {
    command_bursts.SHIELD: "shield",
    command_bursts.ARMOR: "armor",
    command_bursts.SKIRMISH: "skirmish",
    command_bursts.INFORMATION: "info",
}


def load_burst_icons(master: tk.Misc | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load full (~64px) and small (~21px) command-burst PhotoImages.

    Returns ``(icons_full, icons_small)`` keyed by discipline. Missing or
    unreadable images degrade gracefully to ``None`` so callers fall back to
    the two-letter discipline abbreviation.
    """
    icons_full: dict[str, Any] = {}
    icons_small: dict[str, Any] = {}
    base = os.path.join(bundle_dir(), "assets", "bursts")
    photo_kw = {"master": master} if master is not None else {}
    for disc, stem in _BURST_ICON_STEMS.items():
        try:
            full = tk.PhotoImage(file=os.path.join(base, f"{stem}.png"), **photo_kw)
            icons_full[disc] = full
            small_path = os.path.join(base, f"{stem}_21.png")
            if os.path.exists(small_path):
                icons_small[disc] = tk.PhotoImage(file=small_path, **photo_kw)
            else:
                icons_small[disc] = full.subsample(3, 3)
        except Exception:
            icons_full[disc] = None
            icons_small[disc] = None
    return icons_full, icons_small


def build_pilot_breakdown(
    snapshot: Sequence[tuple[str, set[tuple[str, str]]]],
) -> dict[str, list[tuple[str, list[str]]]]:
    """Group a ``ChargeTracker.snapshot()`` by discipline -> sorted pilot list."""
    by_disc: dict[str, dict[str, list[str]]] = {}
    for pilot_name, charges in snapshot:
        for disc, charge in charges:
            by_disc.setdefault(disc, {}).setdefault(pilot_name, []).append(charge)
    out: dict[str, list[tuple[str, list[str]]]] = {}
    for disc in command_bursts.DISCIPLINES:
        pilots = by_disc.get(disc)
        if not pilots:
            continue
        out[disc] = [
            (name, sorted(ch_list))
            for name, ch_list in sorted(pilots.items(), key=lambda kv: kv[0].casefold())
        ]
    return out


def build_coverage_tooltip(
    disc: str,
    status: Any,
    pilot_breakdown: Mapping[str, Sequence[tuple[str, Sequence[str]]]] | None = None,
) -> str:
    """Tooltip text for a coverage-strip discipline cell."""
    label = command_bursts.DISCIPLINE_LABEL[disc]
    tip = command_bursts.coverage_tip(status, label)
    if pilot_breakdown:
        entries = pilot_breakdown.get(disc) or ()
        if entries:
            lines = [f"  {pilot}: {', '.join(str(c) for c in charges)}" for pilot, charges in entries]
            tip = tip + "\n" + "\n".join(lines)
    return tip


def render_coverage_strip(
    parent: tk.Misc,
    coverage: Mapping[str, Any],
    icons_small: Mapping[str, Any],
    *,
    show_tooltip: Callable[[Any, str], None],
    hide_tooltip: Callable[[], None],
    bg: str,
    fg_text: str,
    fg_green: str,
    fg_red: str,
    fg_accent: str,
    fg_dim: str | None = None,
    pilot_breakdown: Mapping[str, Sequence[tuple[str, Sequence[str]]]] | None = None,
    empty_text: str | None = None,
) -> dict[str, str]:
    """Clear and rebuild a horizontal fleet-wide burst coverage strip.

    Returns ``{discipline: tooltip_text}`` for easy inspection/testing.
    """
    hide_tooltip()
    for w in parent.winfo_children():
        w.destroy()

    if empty_text is not None:
        any_present = any(
            bool(getattr(coverage.get(d), "present", ()))
            for d in command_bursts.DISCIPLINES
        )
        if not any_present:
            tk.Label(
                parent,
                text=empty_text,
                bg=bg,
                fg=fg_dim or fg_text,
                font=("Consolas", 9),
                anchor=tk.W,
            ).pack(side=tk.LEFT)
            return {}

    tips: dict[str, str] = {}
    for disc in command_bursts.DISCIPLINES:
        status = coverage[disc]
        cell = tk.Frame(parent, bg=bg)
        cell.pack(side=tk.LEFT, padx=(0, 10))
        icon = icons_small.get(disc) if icons_small else None
        if icon is not None:
            lbl = tk.Label(cell, image=icon, bg=bg)
        else:
            lbl = tk.Label(
                cell,
                text=command_bursts.DISCIPLINE_LABEL[disc][:2],
                bg=bg,
                fg=fg_text,
                font=("Consolas", 9, "bold"),
            )
        lbl.pack(side=tk.LEFT)
        glyph = "✓" if status.full else "✗"
        color = fg_green if status.full else fg_red
        mark = tk.Label(
            cell, text=glyph, bg=bg, fg=color, font=("Consolas", 10, "bold")
        )
        mark.pack(side=tk.LEFT)
        bind_widgets: list[tk.Widget] = [lbl, mark]
        if status.full and status.redundancy >= 2:
            rx = tk.Label(
                cell,
                text=f"{status.redundancy}x",
                bg=bg,
                fg=fg_accent,
                font=("Consolas", 8, "bold"),
            )
            rx.pack(side=tk.LEFT)
            bind_widgets.append(rx)
        tip = build_coverage_tooltip(disc, status, pilot_breakdown=pilot_breakdown)
        tips[disc] = tip
        for wdg in bind_widgets:
            wdg.bind("<Enter>", lambda e, t=tip: show_tooltip(e, t))
            wdg.bind("<Leave>", lambda _e: hide_tooltip())
    return tips


def render_pilot_burst_cells(
    parent_frame: tk.Misc,
    prow: command_bursts.PilotRow,
    icons_small: Mapping[str, Any],
    *,
    show_tooltip: Callable[[Any, str], None],
    hide_tooltip: Callable[[], None],
    bg: str,
    fg_text: str,
    fg_yellow: str,
    verdict_colors: Mapping[command_bursts.Verdict, str] | None = None,
    ship_name: str | None = None,
    show_verdict: bool = True,
) -> list[str]:
    """Append over-limit warning + inline burst cells for one pilot row.

    When ``show_verdict`` is False (e.g. FCPilot, where non-boss clients do not
    know other pilots' hulls), the hull verdict glyph is omitted so no ``?`` is
    shown and tooltips list just ``"<Discipline>: <charges>"``.
    Returns the list of generated tooltips for testing.
    """
    if prow is None or not prow.cells:
        return []
    tips: list[str] = []
    if prow.over_limit:
        warn = tk.Label(
            parent_frame, text=" ⚠", bg=bg, fg=fg_yellow, font=("Consolas", 8, "bold")
        )
        warn.pack(side=tk.LEFT)
        wt = command_bursts.over_limit_tip(prow.charge_count)
        tips.append(wt)
        warn.bind("<Enter>", lambda e, t=wt: show_tooltip(e, t))
        warn.bind("<Leave>", lambda _e: hide_tooltip())

    for cell in prow.cells:
        cf = tk.Frame(parent_frame, bg=bg)
        cf.pack(side=tk.LEFT, padx=(8, 0))
        icon = icons_small.get(cell.discipline) if icons_small else None
        if icon is not None:
            di = tk.Label(cf, image=icon, bg=bg)
        else:
            di = tk.Label(
                cf,
                text=command_bursts.DISCIPLINE_LABEL[cell.discipline][:2],
                bg=bg,
                fg=fg_text,
                font=("Consolas", 8),
            )
        di.pack(side=tk.LEFT)
        bind_widgets: list[tk.Widget] = [di]
        label = command_bursts.DISCIPLINE_LABEL[cell.discipline]
        if show_verdict:
            vcol = (
                verdict_colors.get(cell.verdict, fg_text)
                if verdict_colors is not None
                else fg_text
            )
            gl = tk.Label(
                cf,
                text=command_bursts.VERDICT_GLYPH[cell.verdict],
                bg=bg,
                fg=vcol,
                font=("Consolas", 9, "bold"),
            )
            gl.pack(side=tk.LEFT)
            bind_widgets.append(gl)
            tip = command_bursts.verdict_text(
                cell.verdict, label, cell.charges, ship_name
            )
        else:
            tip = f"{label}: {', '.join(cell.charges)}"
        tips.append(tip)
        for wdg in bind_widgets:
            wdg.bind("<Enter>", lambda e, t=tip: show_tooltip(e, t))
            wdg.bind("<Leave>", lambda _e: hide_tooltip())
    return tips
