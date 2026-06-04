#!/usr/bin/env python3
"""
3D Print Cost Calculator — Interface Graphique
===============================================
GUI tkinter pour le calculateur de coût d'impression 3D.
Affiche les résultats en XAF (Franc CFA) et dans la devise de base.

Taux de référence :
  1 EUR = 655,957 XAF  (taux fixe, FCFA arrimé à l'euro)
  1 USD ≈ 600 XAF      (taux indicatif, modifiable)
"""

import importlib.util
import math
import os
import re
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk
from typing import Optional

# ---------------------------------------------------------------------------
# Import du module de calcul (gestion du nom commençant par un chiffre)
# ---------------------------------------------------------------------------
_HERE = Path(__file__).parent
_CALC_FILE = _HERE / "3dprint_cost_calculator.py"

if _CALC_FILE.exists():
    _spec = importlib.util.spec_from_file_location("calc", _CALC_FILE)
    _calc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_calc)
    PrintStats = _calc.PrintStats
    PrinterProfile = _calc.PrinterProfile
    CostInputs = _calc.CostInputs
    CostResult = _calc.CostResult
    parse_gcode = _calc.parse_gcode
    parse_3mf = _calc.parse_3mf
    calculate_cost = _calc.calculate_cost
    filament_weight_grams = _calc.filament_weight_grams
    format_time = _calc.format_time
else:
    # Fallback : définitions minimales si le fichier source est absent
    raise FileNotFoundError(
        f"Fichier de calcul introuvable : {_CALC_FILE}\n"
        "Placez '3dprint_cost_calculator.py' dans le même dossier."
    )


# ---------------------------------------------------------------------------
# Constantes XAF
# ---------------------------------------------------------------------------
EUR_TO_XAF_FIXED = 655.957   # taux fixe officiel

# Devises disponibles  (code, symbole, taux_vers_XAF, hint)
CURRENCIES = [
    ("EUR", "€",  EUR_TO_XAF_FIXED, "1 EUR = 655,957 XAF (taux fixe officiel)"),
    ("USD", "$",  600.0,            "Taux indicatif — mettez à jour selon le cours"),
    ("GBP", "£",  830.0,            "Taux indicatif — mettez à jour selon le cours"),
    ("CAD", "CA$",440.0,            "Taux indicatif — mettez à jour selon le cours"),
    ("CHF", "Fr", 720.0,            "Taux indicatif — mettez à jour selon le cours"),
    ("XAF", "XAF",1.0,              "Prix déjà en XAF — pas de conversion nécessaire"),
    ("AUTRE", "?", None,            "Entrez le taux manuellement"),
]


# ---------------------------------------------------------------------------
# Palette de couleurs
# ---------------------------------------------------------------------------
C_BG       = "#1A1F2F"   # fond principal (noir bleuté profond, plus doux)
C_SURFACE  = "#25333f"   # panneaux / cartes (bleu-gris foncé élégant)
C_BORDER   = "#3A4A5f"   # bordures (gris bleuté subtil)
C_ACCENT   = "#5B8C7f"   # vert sarcelle (plus soft que le violet)
C_ACCENT2  = "#7EB8AF"   # vert-menthe pastel (plus doux)
C_TEXT     = "#E8ECE0"   # texte principal (blanc cassé, lisible)
C_MUTED    = "#949BBF"   # texte secondaire (gris bleuté)
C_ERROR    = "#E5737F"   # erreur (rouge doux plutôt que rose néon)
C_SUCCESS  = "#81C99F"   # succès (vert doux conservé)
C_ENTRY_BG = "#12151F"   # fond des champs (plus sombre que le BG)


# ---------------------------------------------------------------------------
# Widget utilitaire : LabelEntry (label + champ + unité sur une ligne)
# ---------------------------------------------------------------------------
class LabelEntry(tk.Frame):
    def __init__(self, parent, label: str, default, unit: str = "",
                 width: int = 12, **kw):
        super().__init__(parent, bg=C_SURFACE, **kw)
        tk.Label(self, text=label, bg=C_SURFACE, fg=C_TEXT,
                 font=("Segoe UI", 9), anchor="w", width=30).pack(side="left")
        self.var = tk.StringVar(value=str(default))
        tk.Entry(self, textvariable=self.var, width=width,
                 bg=C_ENTRY_BG, fg=C_TEXT, insertbackground=C_TEXT,
                 relief="flat", font=("Segoe UI", 9),
                 highlightthickness=1, highlightbackground=C_BORDER,
                 highlightcolor=C_ACCENT).pack(side="left", padx=(4, 0))
        if unit:
            tk.Label(self, text=unit, bg=C_SURFACE, fg=C_MUTED,
                     font=("Segoe UI", 8)).pack(side="left", padx=(4, 0))

    def get_float(self, default=0.0) -> float:
        try:
            return float(self.var.get().replace(",", "."))
        except ValueError:
            return default

    def get_str(self) -> str:
        return self.var.get().strip()


# ---------------------------------------------------------------------------
# Section dépliable (Expander)
# ---------------------------------------------------------------------------
class Section(tk.Frame):
    def __init__(self, parent, title: str, **kw):
        super().__init__(parent, bg=C_BG, **kw)
        self._open = tk.BooleanVar(value=True)
        hdr = tk.Frame(self, bg=C_ACCENT, cursor="hand2")
        hdr.pack(fill="x", pady=(0, 1))
        self._arrow = tk.Label(hdr, text="▾", bg=C_ACCENT, fg="white",
                               font=("Segoe UI", 10, "bold"), width=2)
        self._arrow.pack(side="left", padx=4)
        tk.Label(hdr, text=title, bg=C_ACCENT, fg="white",
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        hdr.bind("<Button-1>", self._toggle)
        self._arrow.bind("<Button-1>", self._toggle)
        self.body = tk.Frame(self, bg=C_SURFACE, padx=12, pady=8)
        self.body.pack(fill="x")

    def _toggle(self, _=None):
        if self._open.get():
            self.body.pack_forget()
            self._arrow.config(text="▸")
            self._open.set(False)
        else:
            self.body.pack(fill="x")
            self._arrow.config(text="▾")
            self._open.set(True)


# ---------------------------------------------------------------------------
# Bouton sélecteur de devise (style "language picker" web)
# ---------------------------------------------------------------------------
class CurrencyPicker(tk.Frame):
    """Bouton-badge qui ouvre un panneau flottant pour choisir la devise."""

    def __init__(self, parent, on_change=None, **kw):
        super().__init__(parent, bg=C_SURFACE, **kw)
        self._on_change = on_change
        self._popup = None

        # Bouton principal
        self._btn = tk.Button(
            self, text="", command=self._toggle,
            bg=C_ACCENT, fg="white", activebackground=C_ACCENT2,
            relief="flat", cursor="hand2",
            font=("Segoe UI", 10, "bold"), padx=14, pady=5,
            borderwidth=0,
        )
        self._btn.pack(side="left")
        tk.Label(self, text="\u25be", bg=C_SURFACE, fg=C_MUTED,
                 font=("Segoe UI", 9)).pack(side="left", padx=(4, 0))

        # Variables publiques
        self.code = tk.StringVar(value="EUR")
        self.symbol = tk.StringVar(value="\u20ac")
        self.rate = tk.DoubleVar(value=EUR_TO_XAF_FIXED)
        self.hint = tk.StringVar(value=CURRENCIES[0][3])
        self._select(CURRENCIES[0])

    # ------------------------------------------------------------------
    def _select(self, entry):
        code, sym, rate, hint = entry
        self.code.set(code)
        self.symbol.set(sym)
        self.hint.set(hint)
        if rate is not None:
            self.rate.set(rate)
        self._btn.config(text=f"{code}  {sym}")
        if self._on_change:
            self._on_change(code, rate)

    # ------------------------------------------------------------------
    def _toggle(self):
        if self._popup and self._popup.winfo_exists():
            self._popup.destroy()
            self._popup = None
            return
        self._open_popup()

    # ------------------------------------------------------------------
    def _open_popup(self):
        pop = tk.Toplevel(self)
        pop.overrideredirect(True)
        pop.configure(bg=C_BORDER)
        self._popup = pop

        # Position sous le bouton
        self.update_idletasks()
        bx = self._btn.winfo_rootx()
        by = self._btn.winfo_rooty() + self._btn.winfo_height() + 4
        pop.geometry(f"+{bx}+{by}")

        inner = tk.Frame(pop, bg=C_SURFACE, padx=2, pady=2)
        inner.pack(fill="both", expand=True)

        current = self.code.get()
        for entry in CURRENCIES:
            code, sym, rate, hint = entry
            is_sel = code == current
            row = tk.Frame(inner,
                           bg=C_ACCENT if is_sel else C_SURFACE,
                           cursor="hand2")
            row.pack(fill="x", pady=1)
            _check = "\u2713" if is_sel else " "
            lbl = tk.Label(row,
                text=f"  {code:<6}  {sym:<4}  {_check}",
                bg=C_ACCENT if is_sel else C_SURFACE,
                fg="white" if is_sel else C_TEXT,
                font=("Segoe UI", 10), anchor="w", padx=8, pady=5,
                cursor="hand2", width=22)
            lbl.pack(fill="x")
            # Hover effect
            def _enter(e, r=row, l=lbl, sel=is_sel):
                if not sel:
                    r.config(bg=C_BORDER); l.config(bg=C_BORDER)
            def _leave(e, r=row, l=lbl, sel=is_sel):
                if not sel:
                    r.config(bg=C_SURFACE); l.config(bg=C_SURFACE)
            row.bind("<Enter>", _enter); lbl.bind("<Enter>", _enter)
            row.bind("<Leave>", _leave); lbl.bind("<Leave>", _leave)
            def _click(e, ent=entry):
                self._select(ent)
                pop.destroy()
                self._popup = None
            row.bind("<Button-1>", _click); lbl.bind("<Button-1>", _click)

        # Fermer si clic en dehors
        pop.bind("<FocusOut>", lambda e: self._close_if_outside())
        pop.focus_set()

    # ------------------------------------------------------------------
    def _close_if_outside(self):
        if self._popup and self._popup.winfo_exists():
            try:
                self._popup.destroy()
            except Exception:
                pass
            self._popup = None


# ---------------------------------------------------------------------------
# Fenêtre principale
# ---------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Calculateur de Coût d'Impression 3D")
        self.configure(bg=C_BG)
        self.resizable(True, True)
        self.minsize(620, 700)
        self._build_ui()
        self._center()

    # ------------------------------------------------------------------
    def _center(self):
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"+{(sw-w)//2}+{(sh-h)//2}")

    # ------------------------------------------------------------------
    def _build_ui(self):
        # ---- Titre ----
        tk.Label(self, text="🖨  Calculateur de Coût d'Impression 3D",
                 bg=C_BG, fg=C_ACCENT, font=("Segoe UI", 14, "bold"),
                 pady=12).pack(fill="x", padx=16)

        # ---- Scrollable canvas ----
        outer = tk.Frame(self, bg=C_BG)
        outer.pack(fill="both", expand=True, padx=8)

        canvas = tk.Canvas(outer, bg=C_BG, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        self._scroll_frame = tk.Frame(canvas, bg=C_BG)
        _win = canvas.create_window((0, 0), window=self._scroll_frame, anchor="nw")

        def _on_frame_config(e):
            canvas.configure(scrollregion=canvas.bbox("all"))
        def _on_canvas_config(e):
            canvas.itemconfig(_win, width=e.width)
        self._scroll_frame.bind("<Configure>", _on_frame_config)
        canvas.bind("<Configure>", _on_canvas_config)

        # Molette souris
        def _on_mousewheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        canvas.bind_all("<MouseWheel>", _on_mousewheel)
        canvas.bind_all("<Button-4>", lambda e: canvas.yview_scroll(-1, "units"))
        canvas.bind_all("<Button-5>", lambda e: canvas.yview_scroll(1, "units"))

        f = self._scroll_frame   # alias

        # ---- Fichier ----
        self._build_file_section(f)

        # ---- Imprimante ----
        s1 = Section(f, "Profil de l'imprimante")
        s1.pack(fill="x", padx=8, pady=4)
        self.e_printer_name  = LabelEntry(s1.body, "Nom / modèle", "Elegoo Centauri Carbon 2 Combo", width=30)
        self.e_printer_price = LabelEntry(s1.body, "Prix d'achat", 400.0, "€/$")
        self.e_printer_life  = LabelEntry(s1.body, "Durée de vie estimée", 2000.0, "heures")
        self.e_printer_watts = LabelEntry(s1.body, "Consommation moyenne", 200.0, "W")
        for w in (self.e_printer_name, self.e_printer_price,
                  self.e_printer_life, self.e_printer_watts):
            w.pack(fill="x", pady=2)

        # ---- Filament ----
        s2 = Section(f, "Filament")
        s2.pack(fill="x", padx=8, pady=4)
        self.e_fil_price   = LabelEntry(s2.body, "Prix du filament", 20.0, "€/$/kg")
        self.e_fil_diam    = LabelEntry(s2.body, "Diamètre", 1.75, "mm")
        self.e_fil_density = LabelEntry(s2.body, "Densité  (PLA=1.24 · PETG=1.27 · ABS=1.05)", 1.24, "g/cm³")
        for w in (self.e_fil_price, self.e_fil_diam, self.e_fil_density):
            w.pack(fill="x", pady=2)

        # ---- Électricité ----
        s3 = Section(f, "Électricité, Frais & Marge")
        s3.pack(fill="x", padx=8, pady=4)
        self.e_elec   = LabelEntry(s3.body, "Prix de l'électricité",
                                   round(50 / EUR_TO_XAF_FIXED, 6), "€/$/kWh")
        self.e_elec.pack(fill="x", pady=2)
        self._lbl_elec_xaf = tk.Label(s3.body, text="",
                 bg=C_SURFACE, fg=C_ACCENT2, font=("Segoe UI", 8, "italic"), anchor="w")
        self._lbl_elec_xaf.pack(fill="x", padx=(200, 0))
        self.e_markup = LabelEntry(s3.body, "Marge / frais généraux", 0.0, "%")
        tk.Frame(s3.body, bg=C_BORDER, height=1).pack(fill="x", pady=6)
        tk.Label(s3.body, text="Frais supplémentaires (montants fixes)",
                 bg=C_SURFACE, fg=C_MUTED, font=("Segoe UI", 8, "italic"),
                 anchor="w").pack(fill="x")
        self.e_design_fee      = LabelEntry(s3.body, "Frais de conception / design", 0.0, "€/$")
        self.e_postprocess_fee = LabelEntry(s3.body, "Frais de post-traitement", 0.0, "€/$")
        for w in (self.e_markup, self.e_design_fee, self.e_postprocess_fee):
            w.pack(fill="x", pady=2)

        # ---- Devise ----
        s4 = Section(f, "Devise & Conversion XAF")
        s4.pack(fill="x", padx=8, pady=4)
        self._build_currency_section(s4.body)
        # ---- Bouton Calculer ----
        tk.Button(f, text="  ▶  Calculer le coût",
                  command=self._calculate,
                  bg=C_ACCENT, fg="white", activebackground=C_ACCENT2,
                  font=("Segoe UI", 11, "bold"), relief="flat",
                  cursor="hand2", pady=8).pack(fill="x", padx=8, pady=10)

        # ---- Résultats ----
        self._build_results_section(f)

        # Trace hint kWh → XAF (activé après création de e_rate)
        self.e_elec.var.trace_add("write", lambda *_: self._update_elec_hint())
        self.e_rate.var.trace_add("write", lambda *_: self._update_elec_hint())
        self._update_elec_hint()

    # ------------------------------------------------------------------
    def _update_elec_hint(self):
        try:
            rate = float(self.e_rate.var.get())
            elec = float(self.e_elec.var.get().replace(",", "."))
            xaf = elec * rate
            self._lbl_elec_xaf.config(text=f"→ {xaf:.2f} XAF/kWh")
        except (ValueError, AttributeError):
            self._lbl_elec_xaf.config(text="")

    # ------------------------------------------------------------------
    def _build_file_section(self, parent):
        frm = tk.Frame(parent, bg=C_SURFACE, padx=12, pady=8)
        frm.pack(fill="x", padx=8, pady=(8, 4))

        tk.Label(frm, text="Fichier .gcode / .3mf",
                 bg=C_SURFACE, fg=C_TEXT, font=("Segoe UI", 9, "bold"),
                 anchor="w").pack(fill="x")

        row = tk.Frame(frm, bg=C_SURFACE)
        row.pack(fill="x", pady=(4, 0))

        self._file_var = tk.StringVar(value="(aucun fichier sélectionné)")
        tk.Entry(row, textvariable=self._file_var, state="readonly",
                 readonlybackground=C_ENTRY_BG, fg=C_MUTED,
                 font=("Segoe UI", 9), relief="flat",
                 highlightthickness=1, highlightbackground=C_BORDER,
                 highlightcolor=C_ACCENT).pack(side="left", fill="x", expand=True)

        tk.Button(row, text="Parcourir…", command=self._browse,
                  bg=C_ACCENT, fg="white", relief="flat", cursor="hand2",
                  font=("Segoe UI", 9), padx=8).pack(side="left", padx=(6, 0))

        # Badges de statut détection
        status_frm = tk.Frame(frm, bg=C_SURFACE)
        status_frm.pack(fill="x", pady=(8, 2))
        tk.Label(status_frm, text="Détection dans le fichier :",
                 bg=C_SURFACE, fg=C_MUTED, font=("Segoe UI", 8, "italic"),
                 anchor="w").pack(side="left")
        self._badge_time = tk.Label(status_frm, text="⬜ Temps",
                 bg=C_SURFACE, fg=C_MUTED, font=("Segoe UI", 9, "bold"), padx=6)
        self._badge_time.pack(side="left", padx=(8, 4))
        self._badge_fil = tk.Label(status_frm, text="⬜ Filament",
                 bg=C_SURFACE, fg=C_MUTED, font=("Segoe UI", 9, "bold"), padx=6)
        self._badge_fil.pack(side="left")

        # Override manuels si données absentes du fichier
        sub = tk.Frame(frm, bg=C_SURFACE)
        sub.pack(fill="x", pady=(2, 0))
        tk.Label(sub, text="Valeurs manuelles si non détectées :",
                 bg=C_SURFACE, fg=C_MUTED, font=("Segoe UI", 8, "italic"),
                 anchor="w").pack(fill="x")
        self.e_manual_time = LabelEntry(sub, "Temps d'impression manuel", "", "min")
        self.e_manual_g    = LabelEntry(sub, "Filament utilisé manuel", "", "g")
        self.e_manual_time.pack(fill="x", pady=2)
        self.e_manual_g.pack(fill="x", pady=2)

    # ------------------------------------------------------------------
    def _build_currency_section(self, parent):
        # e_rate créé EN PREMIER — le callback du picker en a besoin
        self.e_rate = LabelEntry(parent, "Taux de conversion \u2192 XAF",
                                 EUR_TO_XAF_FIXED, "XAF par unit\u00e9")
        self._rate_hint = tk.Label(parent, text="",
            bg=C_SURFACE, fg=C_MUTED, font=("Segoe UI", 8, "italic"), anchor="w")

        # Ligne 1 : label + bouton picker
        row1 = tk.Frame(parent, bg=C_SURFACE)
        row1.pack(fill="x", pady=(2, 6))
        tk.Label(row1, text="Devise de base des prix saisis",
                 bg=C_SURFACE, fg=C_TEXT, font=("Segoe UI", 9),
                 anchor="w").pack(side="left", padx=(0, 12))
        # on_change=None au constructeur : e_rate existe mais _rate_hint pas encore pack
        self._currency_picker = CurrencyPicker(row1, on_change=None)
        self._currency_picker._on_change = self._on_currency_change
        self._currency_picker.pack(side="left")

        # Pack dans l'ordre visuel
        self.e_rate.pack(fill="x", pady=2)
        self._rate_hint.pack(fill="x")

        # Synchroniser le champ taux quand le picker change
        self._currency_picker.rate.trace_add(
            "write", lambda *_: self._sync_rate_field())

        # Appel initial : maintenant que tout est créé
        self._on_currency_change("EUR", EUR_TO_XAF_FIXED)

    # ------------------------------------------------------------------
    def _sync_rate_field(self):
        if self._currency_picker.code.get() != "AUTRE":
            self.e_rate.var.set(f"{self._currency_picker.rate.get():.3f}")

    # ------------------------------------------------------------------
    def _on_currency_change(self, code, rate):
        """Appelé par CurrencyPicker lors d'un changement de devise."""
        entry = next((e for e in CURRENCIES if e[0] == code), None)
        if entry:
            _, _, r, hint = entry
            if r is not None:
                self.e_rate.var.set(f"{r:.3f}")
            self._rate_hint.config(text=f"ℹ  {hint}")
        self._update_elec_hint()

    # ------------------------------------------------------------------
    def _build_results_section(self, parent):
        sec = Section(parent, "Résultats")
        sec.pack(fill="x", padx=8, pady=4)
        body = sec.body

        # Tableau de résultats
        cols = ("Poste", "Montant (devise)", "Montant (XAF)")
        self._tree = ttk.Treeview(body, columns=cols, show="headings",
                                  height=7, selectmode="none")
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview",
                        background=C_ENTRY_BG, fieldbackground=C_ENTRY_BG,
                        foreground=C_TEXT, rowheight=26,
                        font=("Segoe UI", 9))
        style.configure("Treeview.Heading",
                        background=C_SURFACE, foreground=C_ACCENT,
                        font=("Segoe UI", 9, "bold"), relief="flat")
        style.map("Treeview", background=[("selected", C_ACCENT)])

        for col in cols:
            anchor = "e" if col != "Poste" else "w"
            self._tree.heading(col, text=col, anchor=anchor)
            self._tree.column(col, anchor=anchor,
                              width=180 if col == "Poste" else 150)
        self._tree.pack(fill="x", pady=(4, 0))

        # Total mis en avant
        tot_frm = tk.Frame(body, bg=C_SURFACE, pady=6)
        tot_frm.pack(fill="x")
        tk.Label(tot_frm, text="TOTAL", bg=C_SURFACE, fg=C_MUTED,
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        self._lbl_total_dev = tk.Label(tot_frm, text="—",
            bg=C_SURFACE, fg=C_ACCENT2, font=("Segoe UI", 13, "bold"))
        self._lbl_total_dev.pack(side="right", padx=(0, 16))
        self._lbl_total_xaf = tk.Label(tot_frm, text="—",
            bg=C_SURFACE, fg=C_SUCCESS, font=("Segoe UI", 15, "bold"))
        self._lbl_total_xaf.pack(side="right", padx=(0, 16))

        # Infos supplémentaires
        self._lbl_info = tk.Label(body, text="",
            bg=C_SURFACE, fg=C_MUTED, font=("Segoe UI", 8, "italic"),
            justify="left", anchor="w", wraplength=560)
        self._lbl_info.pack(fill="x", pady=(4, 0))

    # ------------------------------------------------------------------
    def _browse(self):
        path = filedialog.askopenfilename(
            title="Sélectionner un fichier de tranche",
            filetypes=[
                ("Fichiers slicer", "*.gcode *.gco *.bgcode *.3mf"),
                ("G-code", "*.gcode *.gco *.bgcode"),
                ("3MF", "*.3mf"),
                ("Tous", "*.*"),
            ]
        )
        if path:
            self._file_var.set(path)
            self._parse_file(path)

    # ------------------------------------------------------------------
    def _parse_file(self, file_path: str):
        """Parse le fichier dès la sélection et pré-remplit les champs."""
        self._cached_stats = None
        try:
            ext = Path(file_path).suffix.lower()
            if ext in (".gcode", ".gco", ".bgcode"):
                with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
                stats = parse_gcode(text, source=file_path)
            elif ext == ".3mf":
                stats = parse_3mf(file_path)
            else:
                return
        except Exception:
            return

        self._cached_stats = stats

        # Pré-remplir le temps (converti en minutes, arrondi à 2 déc.)
        if stats.print_time_seconds is not None:
            minutes = stats.print_time_seconds / 60
            self.e_manual_time.var.set(f"{minutes:.2f}")
        else:
            self.e_manual_time.var.set("")

        # Pré-remplir le filament (grammes)
        # On a besoin d'un inputs minimal pour la conversion mm→g
        try:
            inputs_tmp = CostInputs(
                filament_diameter_mm=self.e_fil_diam.get_float(1.75),
                filament_density_g_cm3=self.e_fil_density.get_float(1.24),
            )
            weight = filament_weight_grams(stats, inputs_tmp)
        except Exception:
            weight = stats.filament_used_g or 0.0
        if weight > 0:
            self.e_manual_g.var.set(f"{weight:.2f}")
        else:
            self.e_manual_g.var.set("")

        # Badges immédiats
        if stats.print_time_seconds is not None:
            self._badge_time.config(text="✅ Temps", fg=C_SUCCESS)
        else:
            self._badge_time.config(text="❌ Temps manquant", fg=C_ERROR)
        if weight > 0:
            self._badge_fil.config(text="✅ Filament", fg=C_SUCCESS)
        else:
            self._badge_fil.config(text="❌ Filament manquant", fg=C_ERROR)

    # ------------------------------------------------------------------
    def _calculate(self):
        file_path = self._file_var.get()
        if not file_path or file_path == "(aucun fichier sélectionné)":
            messagebox.showerror("Erreur", "Veuillez sélectionner un fichier.")
            return
        if not os.path.isfile(file_path):
            messagebox.showerror("Erreur", f"Fichier introuvable :\n{file_path}")
            return

        # Construire les objets de paramètres
        try:
            printer = PrinterProfile(
                name=self.e_printer_name.get_str() or "Elegoo Centauri Carbon 2 Combo",
                purchase_price=self.e_printer_price.get_float(400.0),
                expected_lifespan_hours=self.e_printer_life.get_float(2000.0),
                power_consumption_watts=self.e_printer_watts.get_float(200.0),
            )
            inputs = CostInputs(
                filament_price_per_kg=self.e_fil_price.get_float(20.0),
                filament_diameter_mm=self.e_fil_diam.get_float(1.75),
                filament_density_g_cm3=self.e_fil_density.get_float(1.24),
                electricity_price_per_kwh=self.e_elec.get_float(0.30),
                markup_percent=self.e_markup.get_float(0.0),
                printer=printer,
            )
            rate = self.e_rate.get_float(EUR_TO_XAF_FIXED)
            design_fee      = self.e_design_fee.get_float(0.0)
            postprocess_fee = self.e_postprocess_fee.get_float(0.0)
            if rate <= 0:
                messagebox.showerror("Erreur", "Le taux de conversion doit être > 0.")
                return
        except Exception as exc:
            messagebox.showerror("Erreur de paramètres", str(exc))
            return

        # Utiliser le stats mis en cache (parsé lors de la sélection), ou re-parser si nécessaire
        stats = getattr(self, "_cached_stats", None)
        if stats is None or stats.source_file != file_path:
            try:
                ext = Path(file_path).suffix.lower()
                if ext in (".gcode", ".gco", ".bgcode"):
                    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                        text = f.read()
                    stats = parse_gcode(text, source=file_path)
                elif ext == ".3mf":
                    stats = parse_3mf(file_path)
                else:
                    messagebox.showerror("Erreur",
                        f"Extension '{ext}' non supportée.\nFormats acceptés : .gcode, .gco, .bgcode, .3mf")
                    return
            except Exception as exc:
                messagebox.showerror("Erreur de lecture", str(exc))
                return

        # Overrides manuels + mise à jour des badges
        warnings = []
        t_str = self.e_manual_time.get_str()
        g_str = self.e_manual_g.get_str()

        # Les champs manuels contiennent déjà les valeurs détectées (ou saisies par l'utilisateur).
        # On applique toujours leur contenu pour permettre la correction manuelle.
        time_from_file = stats.print_time_seconds is not None
        if t_str:
            try:
                stats.print_time_seconds = float(t_str.replace(",", ".")) * 60
            except ValueError:
                pass
        if stats.print_time_seconds is None:
            warnings.append("⚠ Temps d'impression non détecté → coût énergie et usure = 0")

        fil_from_file = filament_weight_grams(stats, inputs) > 0.0
        if g_str:
            try:
                stats.filament_used_g = float(g_str.replace(",", "."))
            except ValueError:
                pass
        if filament_weight_grams(stats, inputs) == 0.0:
            warnings.append("⚠ Consommation de filament non détectée → coût filament = 0")

        # Badges : ✅ vert = détecté dans le fichier, 🟡 jaune = override manuel, ❌ rouge = absent
        if time_from_file:
            self._badge_time.config(text="✅ Temps", fg=C_SUCCESS)
        elif stats.print_time_seconds is not None:
            self._badge_time.config(text="🟡 Temps (manuel)", fg="#F0C040")
        else:
            self._badge_time.config(text="❌ Temps manquant", fg=C_ERROR)

        if fil_from_file:
            self._badge_fil.config(text="✅ Filament", fg=C_SUCCESS)
        elif filament_weight_grams(stats, inputs) > 0.0:
            self._badge_fil.config(text="🟡 Filament (manuel)", fg="#F0C040")
        else:
            self._badge_fil.config(text="❌ Filament manquant", fg=C_ERROR)

        # Calculer
        result = calculate_cost(stats, inputs)

        # Devise de base
        cur  = self._currency_picker.code.get()
        sym  = self._currency_picker.symbol.get()
        if cur == "XAF":
            sym = ""

        def fmt_dev(v: float) -> str:
            return f"{sym}{v:,.4f}"

        def fmt_xaf(v: float) -> str:
            return f"{v * rate:,.0f} XAF"

        # Peupler le tableau
        for row in self._tree.get_children():
            self._tree.delete(row)

        rows = [
            ("Coût filament",
             fmt_dev(result.filament_cost), fmt_xaf(result.filament_cost)),
            ("Coût énergie",
             fmt_dev(result.energy_cost), fmt_xaf(result.energy_cost)),
            ("Usure imprimante",
             fmt_dev(result.printer_wear_cost), fmt_xaf(result.printer_wear_cost)),
        ]
        if result.markup_cost > 0:
            rows.append((
                f"Marge ({inputs.markup_percent:.0f}%)",
                fmt_dev(result.markup_cost), fmt_xaf(result.markup_cost),
            ))
        if design_fee > 0:
            rows.append(("Frais de conception",
                         fmt_dev(design_fee), fmt_xaf(design_fee)))
        if postprocess_fee > 0:
            rows.append(("Post-traitement",
                         fmt_dev(postprocess_fee), fmt_xaf(postprocess_fee)))
        for i, r in enumerate(rows):
            tag = "odd" if i % 2 else "even"
            self._tree.insert("", "end", values=r, tags=(tag,))

        self._tree.tag_configure("odd",  background="#1A1A2E")
        self._tree.tag_configure("even", background=C_ENTRY_BG)

        # Total (frais fixes inclus)
        grand_total = result.total_cost + design_fee + postprocess_fee
        self._lbl_total_dev.config(
            text=f"{sym}{grand_total:,.4f}")
        xaf_total = grand_total * rate
        self._lbl_total_xaf.config(
            text=f"{xaf_total:,.0f} XAF")

        # Info
        info_parts = []
        if stats.print_time_seconds:
            info_parts.append(f"Durée : {format_time(stats.print_time_seconds)}")
        if result.filament_weight_g > 0:
            info_parts.append(f"Filament : {result.filament_weight_g:.2f} g")
        info_parts.append(f"Slicer détecté : {stats.slicer_hint}")
        info_parts.append(f"Taux utilisé : 1 {cur} = {rate:,.3f} XAF")
        if warnings:
            info_parts.extend(warnings)
        self._lbl_info.config(
            text="   |   ".join(info_parts[:3]) +
            ("\n" + "\n".join(warnings) if warnings else ""))


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------
def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
