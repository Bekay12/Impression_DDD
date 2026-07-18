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
class CostInputs:
    """All user-supplied pricing inputs."""
    filament_price_per_kg: float = 20.0       # €/$ per kg
    filament_density_g_cm3: float = 1.24      # g/cm³ (PLA default)
    filament_diameter_mm: float = 1.75        # mm
    electricity_price_per_kwh: float = 0.30   # €/$ per kWh
    markup_percent: float = 0.0               # optional profit/overhead margin (%)
    printer: PrinterProfile = field(default_factory=PrinterProfile)


@dataclass
class CostResult:
    filament_cost: float = 0.0
    energy_cost: float = 0.0
    printer_wear_cost: float = 0.0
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

    # Sub-total before markup
    subtotal = result.filament_cost + result.energy_cost + result.printer_wear_cost

    # Markup / overhead
    result.markup_cost = subtotal * (inputs.markup_percent / 100)

    result.total_cost = subtotal + result.markup_cost
    return result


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
    if result.markup_cost > 0:
        print(f"    Markup ({inputs.markup_percent:.0f}%)     : {currency}{result.markup_cost:>8.4f}")
    print(sep)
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

    # Printer profile
    printer_name    = ask_str("Printer name/model", "My Printer")
    printer_price   = ask("Printer purchase price (€/$)", 300.0)
    printer_life_h  = ask("Printer expected lifespan (hours)", 2000.0)
    printer_watts   = ask("Printer average power draw (watts)", 200.0)

    # Filament
    filament_kg     = ask("Filament price per kg (€/$)", 20.0)
    filament_diam   = ask("Filament diameter (mm)", 1.75)
    filament_dens   = ask("Filament density (g/cm³, PLA=1.24, PETG=1.27, ABS=1.05)", 1.24)

    # Electricity
    elec_price      = ask("Electricity price per kWh (€/$)", 0.30)

    # Markup
    markup          = ask("Overhead / profit markup (%)", 0.0)

    # Currency symbol
    currency        = ask_str("Currency symbol", "€")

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
        markup_percent=markup,
        printer=printer,
    )

    # Parse file
    ext = Path(file_path).suffix.lower()
    if ext in (".gcode", ".gco", ".bgcode"):
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        stats = parse_gcode(text, source=file_path)
    elif ext == ".3mf":
        stats = parse_3mf(file_path)
    else:
        print(f"Unsupported file extension '{ext}'. Supported: .gcode, .gco, .bgcode, .3mf")
        sys.exit(1)

    # Manual overrides if data not found
    if stats.print_time_seconds is None:
        print("\n  WARNING: Print time not found in file.")
        t = ask("  Enter print time manually (minutes)", 0.0)
        stats.print_time_seconds = t * 60

    if filament_weight_grams(stats, inputs) == 0.0:
        print("  WARNING: Filament usage not found in file.")
        g = ask("  Enter filament used manually (grams)", 0.0)
        stats.filament_used_g = g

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

    # Misc
    p.add_argument("--markup",     type=float, default=0.0,  help="Overhead / profit markup (%%)")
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
        markup_percent=args.markup,
        printer=printer,
    )

    ext = Path(args.file).suffix.lower()
    if ext in (".gcode", ".gco", ".bgcode"):
        with open(args.file, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        stats = parse_gcode(text, source=args.file)
    elif ext == ".3mf":
        stats = parse_3mf(args.file)
    else:
        print(f"Unsupported file extension '{ext}'. Supported: .gcode, .gco, .bgcode, .3mf")
        sys.exit(1)

    result = calculate_cost(stats, inputs)
    print_report(stats, inputs, result, currency=args.currency)

    if stats.print_time_seconds is None:
        print("  WARNING: Print time not found. Energy & wear costs are 0. Use --interactive to enter manually.\n")
    if result.filament_weight_g == 0.0:
        print("  WARNING: Filament usage not found. Filament cost is 0. Use --interactive to enter manually.\n")


if __name__ == "__main__":
    main()
