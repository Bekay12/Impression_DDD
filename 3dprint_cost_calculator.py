#!/usr/bin/env python3
"""
3D Print Cost Calculator
========================
Calculates the total cost of a 3D print from a .gcode or .3mf file.

Factors:
  - Filament cost     (based on weight used)
  - Energy cost       (based on print time × printer wattage × electricity rate)
  - Printer wear cost (based on print time × printer depreciation per hour)
"""

import re
import sys
import os
import zipfile
import argparse
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class PrintStats:
    """Data extracted from a slicer file."""
    print_time_seconds: Optional[float] = None   # seconds
    filament_used_mm: Optional[float] = None      # millimetres
    filament_used_g: Optional[float] = None       # grams
    filament_used_cm3: Optional[float] = None     # cm³ (volume)
    source_file: str = ""
    slicer_hint: str = "unknown"

    # Complexity signals (best-effort, extracted from slicer comments)
    layer_count: Optional[int] = None
    color_changes: int = 0
    has_supports: bool = False
    complexity_score: float = 0.0     # 0-100 heuristic score
    complexity_level: str = "simple"  # "simple" | "medium" | "complex"

    @property
    def print_time_hours(self) -> Optional[float]:
        if self.print_time_seconds is not None:
            return self.print_time_seconds / 3600
        return None


@dataclass
class PrinterProfile:
    """User-supplied printer information."""
    name: str = "My Printer"
    purchase_price: float = 0.0          # €/$
    expected_lifespan_hours: float = 2000.0  # total useful hours before retirement
    power_consumption_watts: float = 200.0   # average watts during a print

    @property
    def depreciation_per_hour(self) -> float:
        """Printer cost spread over its expected lifespan."""
        if self.expected_lifespan_hours > 0:
            return self.purchase_price / self.expected_lifespan_hours
        return 0.0


@dataclass
class DesignPricing:
    """Design/conception time allocated per detected complexity level, and its hourly rate."""
    hourly_rate: float = 15.0       # €/$ per hour of design work
    minutes_simple: float = 10.0    # minutes allocated for a "simple" print
    minutes_medium: float = 30.0    # minutes allocated for a "medium" print
    minutes_complex: float = 75.0   # minutes allocated for a "complex" print

    def minutes_for(self, level: str) -> float:
        return {
            "simple": self.minutes_simple,
            "medium": self.minutes_medium,
            "complex": self.minutes_complex,
        }.get(level, self.minutes_simple)


@dataclass
class CostInputs:
    """All user-supplied pricing inputs."""
    filament_price_per_kg: float = 20.0       # €/$ per kg
    filament_density_g_cm3: float = 1.24      # g/cm³ (PLA default)
    filament_diameter_mm: float = 1.75        # mm
    electricity_price_per_kwh: float = 0.30   # €/$ per kWh
    markup_percent: float = 0.0               # profit/overhead margin (%)
    printer: PrinterProfile = field(default_factory=PrinterProfile)
    design: DesignPricing = field(default_factory=DesignPricing)
    design_minutes_override: Optional[float] = None  # manual override, bypasses complexity detection


@dataclass
class CostResult:
    filament_cost: float = 0.0
    energy_cost: float = 0.0
    printer_wear_cost: float = 0.0
    production_cost: float = 0.0   # filament + energy + wear only (no design, no markup)
    design_cost: float = 0.0
    design_minutes: float = 0.0
    markup_cost: float = 0.0
    total_cost: float = 0.0
    filament_weight_g: float = 0.0
    print_time_hours: float = 0.0


# ---------------------------------------------------------------------------
# GCODE parser
# ---------------------------------------------------------------------------

# Time patterns (in order of priority)
_GCODE_TIME_PATTERNS = [
    # PrusaSlicer / SuperSlicer  →  ";estimated printing time (normal mode) = 1h 2m 3s"
    (r";\s*estimated printing time.*?=\s*(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?", "prusaslicer"),
    # Cura  →  ";TIME:3600"
    (r";\s*TIME\s*:\s*(\d+)", "cura"),
    # Bambu Studio  →  "; total estimated time: 1h 2m"
    (r";\s*total estimated time\s*[=:]\s*(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?", "bambu"),
    # Generic seconds fallback  →  ";Print time: 3600"
    (r";\s*[Pp]rint\s*[Tt]ime\s*[=:]\s*(\d+)", "generic_s"),
    # KISSlicer  →  "; Estimated Build Time: 2.50 minutes"
    (r";\s*Estimated Build Time\s*[=:]\s*([\d.]+)\s*minutes?", "kisslicer"),
]

# Filament patterns
_GCODE_FILAMENT_PATTERNS = [
    # PrusaSlicer  →  "; filament used [g] = 15.23"
    (r";\s*filament used \[g\]\s*=\s*([\d.]+)", "g"),
    # PrusaSlicer  →  "; filament used [mm] = 5032.10"
    (r";\s*filament used \[mm\]\s*=\s*([\d.]+)", "mm"),
    # PrusaSlicer  →  "; filament used [cm3] = 12.10"
    (r";\s*filament used \[cm3\]\s*=\s*([\d.]+)", "cm3"),
    # Cura  →  ";Filament used: 5.03m"
    (r";\s*Filament used\s*:\s*([\d.]+)m\b", "m"),
    # Cura  →  ";Filament used: 15.2g"
    (r";\s*Filament used\s*:\s*([\d.]+)g\b", "g"),
    # Bambu  →  "; filament used = 5.03 m"  or  "; filament used = 15.2 g"
    (r";\s*filament used\s*=\s*([\d.]+)\s*m\b", "m"),
    (r";\s*filament used\s*=\s*([\d.]+)\s*g\b", "g"),
]


# ---------------------------------------------------------------------------
# Complexity heuristics
# ---------------------------------------------------------------------------
# These weights/thresholds are a starting-point heuristic, not a hard science —
# tune them once you have real-world design-time data to compare against.
_COMPLEXITY_WEIGHTS = {
    "layer_max_points": 40.0,     # points awarded once layer_reference is reached
    "layer_reference": 500,       # layer count considered "maximally tall/complex"
    "color_change_points": 15.0,  # points per color/tool change (M600 or T changes)
    "color_change_cap": 30.0,
    "support_points": 20.0,       # flat bonus when supports are detected
    "time_max_points": 10.0,      # points awarded once time_reference_hours is reached
    "time_reference_hours": 10.0,
}
_COMPLEXITY_THRESHOLDS = {"medium": 25.0, "complex": 55.0}


def _extract_layer_count(text: str) -> Optional[int]:
    m = re.search(r';\s*total layer(?:s)?\s*count\s*=\s*(\d+)', text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    counts = [
        len(re.findall(r'^;\s*LAYER_CHANGE', text, re.IGNORECASE | re.MULTILINE)),  # PrusaSlicer/SuperSlicer
        len(re.findall(r'^;LAYER:\d+', text, re.IGNORECASE | re.MULTILINE)),        # Cura
        len(re.findall(r'^;\s*CHANGE_LAYER', text, re.IGNORECASE | re.MULTILINE)),  # Bambu/Orca
    ]
    best = max(counts)
    return best if best > 0 else None


def _extract_color_changes(text: str) -> int:
    manual_changes = len(re.findall(r'^\s*M600\b', text, re.IGNORECASE | re.MULTILINE))
    tool_indices = set(re.findall(r'^\s*T(\d+)\b', text, re.MULTILINE))
    tool_changes = max(0, len(tool_indices) - 1)  # the first tool selection isn't a "change"
    return manual_changes + tool_changes


def _extract_has_supports(text: str) -> bool:
    return bool(
        re.search(r';\s*TYPE:\s*SUPPORT', text, re.IGNORECASE)
        or re.search(r'support_material\s*=\s*1\b', text, re.IGNORECASE)
        or re.search(r';\s*SUPPORT_(?:MATERIAL|INTERFACE)', text, re.IGNORECASE)
    )


def score_complexity(layer_count: Optional[int], color_changes: int,
                      has_supports: bool, print_time_hours: Optional[float]) -> tuple:
    """Return (score 0-100, level) from a handful of file-derived complexity signals."""
    w = _COMPLEXITY_WEIGHTS
    layer_pts = min((layer_count or 0) / w["layer_reference"] * w["layer_max_points"], w["layer_max_points"])
    color_pts = min(color_changes * w["color_change_points"], w["color_change_cap"])
    support_pts = w["support_points"] if has_supports else 0.0
    time_pts = min((print_time_hours or 0) / w["time_reference_hours"] * w["time_max_points"], w["time_max_points"])
    score = round(layer_pts + color_pts + support_pts + time_pts, 1)
    if score >= _COMPLEXITY_THRESHOLDS["complex"]:
        level = "complex"
    elif score >= _COMPLEXITY_THRESHOLDS["medium"]:
        level = "medium"
    else:
        level = "simple"
    return score, level


def _parse_prusaslicer_time(match) -> float:
    """Convert PrusaSlicer time groups (d, h, m, s) to seconds."""
    days    = float(match.group(1) or 0)
    hours   = float(match.group(2) or 0)
    minutes = float(match.group(3) or 0)
    seconds = float(match.group(4) or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _parse_bambu_time(match) -> float:
    hours   = float(match.group(1) or 0)
    minutes = float(match.group(2) or 0)
    seconds = float(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def parse_gcode(gcode_text: str, source: str = "") -> PrintStats:
    stats = PrintStats(source_file=source)
    m = re.search(
    r'estimated printing time normal mode\s+((?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?)',
    gcode_text,
    re.IGNORECASE
    )
    if m:
        days = float(m.group(2) or 0)
        hours = float(m.group(3) or 0)
        minutes = float(m.group(4) or 0)
        seconds = float(m.group(5) or 0)
        stats.print_time_seconds = days * 86400 + hours * 3600 + minutes * 60 + seconds
        stats.slicer_hint = "ElegooSlicer"

    # --- Print time ---
    # Guard: don't let the generic loop clobber a slicer-specific match found above.
    if stats.print_time_seconds is None:
        for pattern, slicer in _GCODE_TIME_PATTERNS:
            m = re.search(pattern, gcode_text, re.IGNORECASE)
            if not m:
                continue
            try:
                if slicer == "prusaslicer":
                    stats.print_time_seconds = _parse_prusaslicer_time(m)
                elif slicer == "cura":
                    stats.print_time_seconds = float(m.group(1))
                elif slicer == "bambu":
                    stats.print_time_seconds = _parse_bambu_time(m)
                elif slicer == "generic_s":
                    stats.print_time_seconds = float(m.group(1))
                elif slicer == "kisslicer":
                    stats.print_time_seconds = float(m.group(1)) * 60
                stats.slicer_hint = slicer
            except (IndexError, ValueError):
                continue
            if stats.print_time_seconds is not None:
                break

    # --- Filament ---
    # 1) Priorité au total explicite si présent
    m = re.search(r';\s*total filament used \[g\]\s*=\s*([0-9]+(?:[.,][0-9]+)?)',
                  gcode_text, re.IGNORECASE)
    if m:
        stats.filament_used_g = float(m.group(1).replace(',', '.'))
    else:
        # 2) Sinon, récupérer les valeurs multi-extrudeur "207.67, 251.82"
        m = re.search(r';\s*filament used \[g\]\s*=\s*([0-9.,\s]+)',
                      gcode_text, re.IGNORECASE)
        if m:
            vals = re.findall(r'[0-9]+(?:[.,][0-9]+)?', m.group(1))
            if vals:
                stats.filament_used_g = sum(float(v.replace(',', '.')) for v in vals)
        else:
            m = re.search(r';\s*filament used \[mm\]\s*=\s*([0-9.,\s]+)',
                          gcode_text, re.IGNORECASE)
            if m:
                vals = re.findall(r'[0-9]+(?:[.,][0-9]+)?', m.group(1))
                if vals:
                    stats.filament_used_mm = sum(float(v.replace(',', '.')) for v in vals)
            else:
                m = re.search(r';\s*filament used \[cm3\]\s*=\s*([0-9.,\s]+)',
                              gcode_text, re.IGNORECASE)
                if m:
                    vals = re.findall(r'[0-9]+(?:[.,][0-9]+)?', m.group(1))
                    if vals:
                        stats.filament_used_cm3 = sum(float(v.replace(',', '.')) for v in vals)
                else:
                    # 3) Formats Cura / Bambu ("Filament used: 5.03m" / "15.2g" / "= 5.03 m" / "= 15.2 g")
                    for pattern, unit in _GCODE_FILAMENT_PATTERNS:
                        fm = re.search(pattern, gcode_text, re.IGNORECASE)
                        if not fm:
                            continue
                        try:
                            value = float(fm.group(1))
                        except (IndexError, ValueError):
                            continue
                        if unit == "g":
                            stats.filament_used_g = value
                        elif unit == "mm":
                            stats.filament_used_mm = value
                        elif unit == "cm3":
                            stats.filament_used_cm3 = value
                        elif unit == "m":
                            stats.filament_used_mm = value * 1000
                        break

    # --- Complexity signals ---
    stats.layer_count = _extract_layer_count(gcode_text)
    stats.color_changes = _extract_color_changes(gcode_text)
    stats.has_supports = _extract_has_supports(gcode_text)
    stats.complexity_score, stats.complexity_level = score_complexity(
        stats.layer_count, stats.color_changes, stats.has_supports, stats.print_time_hours
    )

    return stats
# ---------------------------------------------------------------------------
# 3MF parser
# ---------------------------------------------------------------------------

def parse_3mf(path: str) -> PrintStats:
    """
    A .3mf file is a ZIP archive. Slicers often embed a .gcode file or
    metadata XML files inside it. We search all text entries for slicer
    comments.
    """
    stats = PrintStats(source_file=path, slicer_hint="3mf")

    if not zipfile.is_zipfile(path):
        raise ValueError(f"'{path}' is not a valid .3mf (ZIP) file.")

    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()

        # Priority 1: look for an embedded .gcode or .bgcode file
        gcode_entries = [n for n in names if n.lower().endswith((".gcode", ".bgcode", ".gco"))]
        for entry in gcode_entries:
            try:
                text = zf.read(entry).decode("utf-8", errors="replace")
                result = parse_gcode(text, source=f"{path}::{entry}")
                if result.print_time_seconds is not None or result.filament_used_g is not None:
                    return result
            except Exception:
                continue

        # Priority 2: scan ALL text files for slicer comment patterns
        combined_text = []
        for entry in names:
            try:
                data = zf.read(entry)
                text = data.decode("utf-8", errors="replace")
                combined_text.append(text)
            except Exception:
                continue

        if combined_text:
            full_text = "\n".join(combined_text)
            result = parse_gcode(full_text, source=path)
            result.slicer_hint = "3mf"
            return result

    return stats


def load_stats(file_path: str) -> PrintStats:
    """Parse a .gcode/.gco/.bgcode or .3mf file into PrintStats.

    Raises ValueError for unsupported extensions.
    """
    ext = Path(file_path).suffix.lower()
    if ext in (".gcode", ".gco", ".bgcode"):
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        return parse_gcode(text, source=file_path)
    if ext == ".3mf":
        return parse_3mf(file_path)
    raise ValueError(f"Unsupported file extension '{ext}'. Supported: .gcode, .gco, .bgcode, .3mf")


# ---------------------------------------------------------------------------
# Weight / volume conversion
# ---------------------------------------------------------------------------

def filament_weight_grams(stats: PrintStats, inputs: CostInputs) -> float:
    """Return filament weight in grams using the best available data."""
    if stats.filament_used_g is not None:
        return stats.filament_used_g

    if stats.filament_used_cm3 is not None:
        return stats.filament_used_cm3 * inputs.filament_density_g_cm3

    if stats.filament_used_mm is not None:
        # Volume of a cylinder: π × r² × length
        import math
        radius_mm = inputs.filament_diameter_mm / 2
        volume_mm3 = math.pi * radius_mm ** 2 * stats.filament_used_mm
        volume_cm3 = volume_mm3 / 1000
        return volume_cm3 * inputs.filament_density_g_cm3

    return 0.0


# ---------------------------------------------------------------------------
# Cost calculation
# ---------------------------------------------------------------------------

def calculate_cost(stats: PrintStats, inputs: CostInputs) -> CostResult:
    result = CostResult()

    # Filament
    weight_g = filament_weight_grams(stats, inputs)
    result.filament_weight_g = weight_g
    result.filament_cost = (weight_g / 1000) * inputs.filament_price_per_kg

    # Energy
    hours = stats.print_time_hours or 0.0
    result.print_time_hours = hours
    energy_kwh = (inputs.printer.power_consumption_watts * hours) / 1000
    result.energy_cost = energy_kwh * inputs.electricity_price_per_kwh

    # Printer depreciation
    result.printer_wear_cost = inputs.printer.depreciation_per_hour * hours

    # "Production cost": filament + energy + wear only — the price the calculator
    # used to output before design time and markup were added.
    result.production_cost = result.filament_cost + result.energy_cost + result.printer_wear_cost

    # Design / conception time, deduced from detected complexity unless overridden
    minutes = inputs.design_minutes_override
    if minutes is None:
        minutes = inputs.design.minutes_for(stats.complexity_level)
    result.design_minutes = minutes
    result.design_cost = inputs.design.hourly_rate * (minutes / 60)

    # Sub-total before markup
    subtotal = (result.filament_cost + result.energy_cost
                + result.printer_wear_cost + result.design_cost)

    # Markup / overhead
    result.markup_cost = subtotal * (inputs.markup_percent / 100)

    result.total_cost = subtotal + result.markup_cost
    return result


# ---------------------------------------------------------------------------
# Intelligent margin suggestion
# ---------------------------------------------------------------------------
# Classic pricing heuristic: cheaper items carry a higher margin %, and more
# complex/design-heavy prints justify a bonus on top of that. Purely a starting
# suggestion — always meant to be reviewed/edited, never applied silently.
_MARGIN_COST_TIERS = [
    (5.0, 100.0),
    (15.0, 70.0),
    (40.0, 45.0),
    (float("inf"), 25.0),
]
_MARGIN_COMPLEXITY_BONUS = {"simple": 0.0, "medium": 10.0, "complex": 20.0}
_MARGIN_MIN, _MARGIN_MAX = 15.0, 150.0


def suggest_margin_percent(base_cost: float, complexity_level: str) -> float:
    """Suggest a markup % from the pre-margin cost and detected complexity level."""
    tier_margin = next(margin for threshold, margin in _MARGIN_COST_TIERS if base_cost < threshold)
    bonus = _MARGIN_COMPLEXITY_BONUS.get(complexity_level, 0.0)
    return max(_MARGIN_MIN, min(_MARGIN_MAX, tier_margin + bonus))


# ---------------------------------------------------------------------------
# Pretty report
# ---------------------------------------------------------------------------

def format_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s or not parts:
        parts.append(f"{s}s")
    return " ".join(parts)


def print_report(stats: PrintStats, inputs: CostInputs, result: CostResult,
                 currency: str = "€") -> None:
    sep = "─" * 52
    print(f"\n{'3D PRINT COST ESTIMATE':^52}")
    print(sep)
    print(f"  File        : {Path(stats.source_file).name}")
    print(f"  Slicer      : {stats.slicer_hint}")
    print(f"  Printer     : {inputs.printer.name}")
    print(sep)
    print("  EXTRACTED DATA")
    if stats.print_time_seconds is not None:
        print(f"    Print time      : {format_time(stats.print_time_seconds)}")
    else:
        print("    Print time      : not found in file")
    if result.filament_weight_g > 0:
        print(f"    Filament used   : {result.filament_weight_g:.2f} g")
    else:
        print("    Filament used   : not found in file")
    complexity_icon = {"simple": "🟢", "medium": "🟡", "complex": "🔴"}.get(stats.complexity_level, "⬜")
    print(f"    Complexity      : {complexity_icon} {stats.complexity_level} "
          f"(score {stats.complexity_score:.0f}/100)")
    print(sep)
    print("  COST BREAKDOWN")
    print(f"    Filament cost   : {currency}{result.filament_cost:>8.4f}  "
          f"({result.filament_weight_g:.2f}g × {currency}{inputs.filament_price_per_kg}/kg)")
    print(f"    Energy cost     : {currency}{result.energy_cost:>8.4f}  "
          f"({result.print_time_hours:.3f}h × {inputs.printer.power_consumption_watts}W × "
          f"{currency}{inputs.electricity_price_per_kwh}/kWh)")
    print(f"    Printer wear    : {currency}{result.printer_wear_cost:>8.4f}  "
          f"({currency}{inputs.printer.purchase_price} / {inputs.printer.expected_lifespan_hours:.0f}h "
          f"× {result.print_time_hours:.3f}h)")
    if result.design_cost > 0:
        print(f"    Design/concept. : {currency}{result.design_cost:>8.4f}  "
              f"({result.design_minutes:.0f} min × {currency}{inputs.design.hourly_rate}/h)")
    if result.markup_cost > 0:
        print(f"    Markup ({inputs.markup_percent:.0f}%)     : {currency}{result.markup_cost:>8.4f}")
    print(sep)
    print(f"  Production cost : {currency}{result.production_cost:>8.4f}  (filament + energy + wear only, "
          f"no design/markup)")
    print(f"  TOTAL COST      : {currency}{result.total_cost:>8.4f}")
    print(sep + "\n")


# ---------------------------------------------------------------------------
# Interactive mode (no arguments given)
# ---------------------------------------------------------------------------

def ask(prompt: str, default, cast=float):
    """Ask user for a value, using default if they just press Enter."""
    try:
        raw = input(f"  {prompt} [{default}]: ").strip()
        return cast(raw) if raw else default
    except (ValueError, EOFError):
        return default


def ask_str(prompt: str, default: str) -> str:
    try:
        raw = input(f"  {prompt} [{default}]: ").strip()
        return raw if raw else default
    except EOFError:
        return default


def interactive_mode(file_path: str) -> None:
    print("\n=== 3D Print Cost Calculator ===\n")
    print("Press Enter to accept default values shown in [brackets].\n")

    # Parse the file first: complexity signals feed the design-time and
    # margin suggestions asked further below.
    try:
        stats = load_stats(file_path)
    except ValueError as exc:
        print(exc)
        sys.exit(1)

    icon = {"simple": "🟢", "medium": "🟡", "complex": "🔴"}.get(stats.complexity_level, "⬜")
    print(f"  Detected complexity: {icon} {stats.complexity_level} (score {stats.complexity_score:.0f}/100 — "
          f"layers={stats.layer_count or '?'}, color changes={stats.color_changes}, "
          f"supports={'yes' if stats.has_supports else 'no'})\n")

    # Manual overrides if data not found
    if stats.print_time_seconds is None:
        print("  WARNING: Print time not found in file.")
        t = ask("  Enter print time manually (minutes)", 0.0)
        stats.print_time_seconds = t * 60

    # Printer profile
    printer_name    = ask_str("Printer name/model", "My Printer")
    printer_price   = ask("Printer purchase price (€/$)", 300.0)
    printer_life_h  = ask("Printer expected lifespan (hours)", 2000.0)
    printer_watts   = ask("Printer average power draw (watts)", 200.0)

    # Filament
    filament_kg     = ask("Filament price per kg (€/$)", 20.0)
    filament_diam   = ask("Filament diameter (mm)", 1.75)
    filament_dens   = ask("Filament density (g/cm³, PLA=1.24, PETG=1.27, ABS=1.05)", 1.24)

    if filament_weight_grams(stats, CostInputs(filament_diameter_mm=filament_diam,
                                                filament_density_g_cm3=filament_dens)) == 0.0:
        print("  WARNING: Filament usage not found in file.")
        g = ask("  Enter filament used manually (grams)", 0.0)
        stats.filament_used_g = g

    # Electricity
    elec_price      = ask("Electricity price per kWh (€/$)", 0.30)

    # Design / conception time, defaulted from the detected complexity level
    design_rate     = ask("Design/conception hourly rate (€/$/h)", 15.0)
    suggested_minutes = DesignPricing(hourly_rate=design_rate).minutes_for(stats.complexity_level)
    design_minutes  = ask("Design time for this print, minutes (suggested from complexity)",
                          suggested_minutes)

    printer = PrinterProfile(
        name=printer_name,
        purchase_price=printer_price,
        expected_lifespan_hours=printer_life_h,
        power_consumption_watts=printer_watts,
    )

    inputs = CostInputs(
        filament_price_per_kg=filament_kg,
        filament_diameter_mm=filament_diam,
        filament_density_g_cm3=filament_dens,
        electricity_price_per_kwh=elec_price,
        printer=printer,
        design=DesignPricing(hourly_rate=design_rate),
        design_minutes_override=design_minutes,
    )

    # Intelligent margin suggestion, based on the cost computed so far (markup still at 0%)
    base_cost = calculate_cost(stats, inputs).total_cost
    suggested_margin = suggest_margin_percent(base_cost, stats.complexity_level)
    markup = ask("Overhead / profit markup (%) (suggested from cost & complexity)", suggested_margin)
    inputs.markup_percent = markup

    # Currency symbol
    currency = ask_str("Currency symbol", "€")

    result = calculate_cost(stats, inputs)
    print_report(stats, inputs, result, currency=currency)


# ---------------------------------------------------------------------------
# CLI / argument parser mode
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Calculate the cost of a 3D print from a .gcode or .3mf file.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("file", help="Path to the .gcode, .bgcode, or .3mf file")

    # Printer
    pg = p.add_argument_group("Printer")
    pg.add_argument("--printer-name",    default="My Printer",  help="Printer name / model")
    pg.add_argument("--printer-price",   type=float, default=300.0,  help="Printer purchase price (€/$)")
    pg.add_argument("--printer-life",    type=float, default=2000.0, help="Printer expected lifespan (hours)")
    pg.add_argument("--printer-watts",   type=float, default=200.0,  help="Printer average power draw (watts)")

    # Filament
    fg = p.add_argument_group("Filament")
    fg.add_argument("--filament-price",   type=float, default=20.0,  help="Filament price per kg (€/$)")
    fg.add_argument("--filament-diam",    type=float, default=1.75,  help="Filament diameter (mm)")
    fg.add_argument("--filament-density", type=float, default=1.24,  help="Filament density (g/cm³)")

    # Electricity
    p.add_argument("--electricity-price", type=float, default=0.30,  help="Electricity price per kWh (€/$)")

    # Design / conception
    dg = p.add_argument_group("Design / conception")
    dg.add_argument("--design-rate", type=float, default=15.0,
                     help="Design/conception hourly rate (€/$/h)")
    dg.add_argument("--design-minutes-simple",  type=float, default=10.0,
                     help="Design minutes allocated to a 'simple' print")
    dg.add_argument("--design-minutes-medium",  type=float, default=30.0,
                     help="Design minutes allocated to a 'medium' print")
    dg.add_argument("--design-minutes-complex", type=float, default=75.0,
                     help="Design minutes allocated to a 'complex' print")
    dg.add_argument("--design-minutes", type=float, default=None,
                     help="Force the design time (minutes), bypassing complexity detection")

    # Misc
    p.add_argument("--markup", type=float, default=None,
                    help="Overhead / profit markup (%%). If omitted, a margin is suggested "
                         "automatically from cost & detected complexity")
    p.add_argument("--currency",   default="€",              help="Currency symbol for display")
    p.add_argument("--interactive", action="store_true",
                   help="Prompt for all values interactively (ignores other flags)")
    return p


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = build_arg_parser()

    # If no arguments at all, show help then ask for file interactively
    if len(sys.argv) == 1:
        parser.print_help()
        print()
        file_path = input("Enter path to your .gcode or .3mf file: ").strip()
        if not file_path:
            print("No file provided. Exiting.")
            sys.exit(0)
        if not os.path.isfile(file_path):
            print(f"File not found: {file_path}")
            sys.exit(1)
        interactive_mode(file_path)
        return

    args = parser.parse_args()

    if not os.path.isfile(args.file):
        print(f"Error: file not found: {args.file}")
        sys.exit(1)

    if args.interactive:
        interactive_mode(args.file)
        return

    # Non-interactive (all args on command line)
    printer = PrinterProfile(
        name=args.printer_name,
        purchase_price=args.printer_price,
        expected_lifespan_hours=args.printer_life,
        power_consumption_watts=args.printer_watts,
    )
    inputs = CostInputs(
        filament_price_per_kg=args.filament_price,
        filament_diameter_mm=args.filament_diam,
        filament_density_g_cm3=args.filament_density,
        electricity_price_per_kwh=args.electricity_price,
        printer=printer,
        design=DesignPricing(
            hourly_rate=args.design_rate,
            minutes_simple=args.design_minutes_simple,
            minutes_medium=args.design_minutes_medium,
            minutes_complex=args.design_minutes_complex,
        ),
        design_minutes_override=args.design_minutes,
    )

    try:
        stats = load_stats(args.file)
    except ValueError as exc:
        print(exc)
        sys.exit(1)

    # Margin: explicit value wins, otherwise suggest one from cost & complexity
    base_cost = calculate_cost(stats, inputs).total_cost  # markup_percent still at its 0.0 default
    if args.markup is not None:
        inputs.markup_percent = args.markup
    else:
        inputs.markup_percent = suggest_margin_percent(base_cost, stats.complexity_level)
        print(f"  ℹ Auto-suggested markup: {inputs.markup_percent:.0f}% "
              f"(base cost {args.currency}{base_cost:.2f}, complexity {stats.complexity_level})")

    result = calculate_cost(stats, inputs)
    print_report(stats, inputs, result, currency=args.currency)

    if stats.print_time_seconds is None:
        print("  WARNING: Print time not found. Energy & wear costs are 0. Use --interactive to enter manually.\n")
    if result.filament_weight_g == 0.0:
        print("  WARNING: Filament usage not found. Filament cost is 0. Use --interactive to enter manually.\n")


if __name__ == "__main__":
    main()
