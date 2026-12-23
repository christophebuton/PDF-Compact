#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""
PDF Compact : petite interface graphique (Tkinter) pour compresser un PDF
avec Ghostscript. Version pour Windows 10 et 11.

Auteur  : Christophe Buton
Licence : MIT
Version : 0.30

Principe :
  1. L'utilisateur choisit un PDF source, un fichier de sortie et une qualité.
  2. Un thread de travail lance Ghostscript et lit sa sortie ligne par ligne
     (nombre total de pages, puis page en cours).
  3. Le thread ne touche jamais à l'interface : il dépose des messages dans
     une file (queue), que la fenêtre consulte régulièrement.
  4. Le PDF est d'abord écrit dans un dossier temporaire, et n'est mis à sa
     place définitive que si Ghostscript a réussi.

Prérequis : Python 3.8 ou plus récent, et dans le même dossier que ce script :
  - gswin64c.exe et gsdll64.dll (Ghostscript 64 bits, sous-dossier "bin") ;
  - pdf-compact.png (icône, facultative) ;
  - LICENSE-Ghostscript.txt (texte de la licence AGPL v3).
Aucune installation de Ghostscript ni modification du PATH n'est nécessaire.
"""

import ctypes
import os
import queue
import re
import subprocess
import tempfile
import threading
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, ttk


# =============================================================================
# Informations sur le logiciel et constantes
# =============================================================================
APP_NAME = "PDF Compact"
APP_VERSION = "0.30"
APP_AUTHOR = "Christophe Buton"
APP_LICENSE = "MIT"
APP_URL = "https://github.com/christophebuton/PDF-Compact"
APP_DESCRIPTION = ("Petite application pour réduire la taille des fichiers PDF "
                   "à l'aide de Ghostscript, avec trois niveaux de qualité.")

# Ghostscript et l'icône sont cherchés à côté du script, quel que soit le
# dossier de lancement
APP_DIR = os.path.dirname(os.path.realpath(__file__))
ICON_PATH = os.path.join(APP_DIR, "pdf-compact.png")

# Ghostscript est un logiciel distinct, sous sa propre licence
GS_LICENSE_PATH = os.path.join(APP_DIR, "LICENSE-Ghostscript.txt")
GS_SOURCE_URL = "https://github.com/ArtifexSoftware/ghostpdl-downloads/releases"

# Versions « console » de Ghostscript (64 bits de préférence, sinon 32 bits)
GS_NAMES = ("gswin64c.exe", "gswin32c.exe")

# Police standard de Windows
FONT = ("Segoe UI", 11)
FONT_BOLD = ("Segoe UI", 11, "bold")
FONT_TITLE = ("Segoe UI", 16, "bold")
FONT_SMALL = ("Segoe UI", 10, "italic")
FONT_LINK = ("Segoe UI", 11, "underline")

# (préréglage Ghostscript, texte affiché)
QUALITIES = (
    ("/screen", "Écran (Basse résolution - 72 DPI)"),
    ("/ebook", "Ebook (Moyenne résolution - 150 DPI)"),
    ("/printer", "Impression (Haute résolution - 300 DPI)"),
)

# Lignes intéressantes de la sortie de Ghostscript
RE_TOTAL = re.compile(r"Processing pages (\d+) through (\d+)")
RE_PAGE = re.compile(r"^Page (\d+)")

POLL_MS = 100      # Fréquence de lecture de la file de messages (millisecondes)
ICON_SIZE = 96     # Taille maximale de l'icône dans « À propos » (pixels)


# =============================================================================
# Fonctions indépendantes de l'interface
# =============================================================================
def human_size(size):
    """Convertit un nombre d'octets en texte lisible (o, Ko, Mo, Go)."""
    for unit in ("o", "Ko", "Mo"):
        if size < 1024:
            return f"{size:.1f} {unit}".replace(".", ",")
        size /= 1024
    return f"{size:.1f} Go".replace(".", ",")


def prepare_windows():
    """Réglages Windows, à appeler avant de créer la fenêtre."""
    try:
        # Affichage net sur les écrans à mise à l'échelle (125 %, 150 %...)
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        # Affiche l'icône de l'application (et non celle de Python)
        # dans la barre des tâches
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "ChristopheButon.PDFCompact")
    except (AttributeError, OSError):
        pass    # Réglages de confort : leur absence n'est pas bloquante


def find_ghostscript():
    """Renvoie le chemin de Ghostscript dans le dossier du script, ou None."""
    for name in GS_NAMES:
        path = os.path.join(APP_DIR, name)
        if os.path.isfile(path):
            return path
    return None


def ghostscript_version():
    """Renvoie le numéro de version de Ghostscript, ou "" s'il est inconnu."""
    gs = find_ghostscript()
    if gs is None:
        return ""
    try:
        return subprocess.run(
            [gs, "--version"], capture_output=True, text=True, timeout=5,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def build_command(source, target, quality):
    """Construit la commande Ghostscript (liste d'arguments, sans shell)."""
    return [
        find_ghostscript(),
        "-sDEVICE=pdfwrite",            # Sortie au format PDF
        "-dCompatibilityLevel=1.4",     # PDF 1.4 : large compatibilité
        f"-dPDFSETTINGS={quality}",     # Préréglage de compression
        "-dNOPAUSE", "-dBATCH",         # Aucune interaction
        # « % » a un sens spécial pour gs dans le nom de sortie : on le double
        "-sOutputFile=" + target.replace("%", "%%"),
        # Chemin absolu : un nom commençant par « - » n'est pas pris pour une option
        os.path.abspath(source),
    ]


# =============================================================================
# Application
# =============================================================================
class PdfCompactApp:
    """Fenêtre principale et pilotage de la compression."""

    def __init__(self, root):
        self.root = root
        # Facteur d'échelle de l'écran (1.0 à 100 %, 1.5 à 150 %)
        self.scale = root.winfo_fpixels("1i") / 96
        self.messages = queue.Queue()   # Thread de travail -> interface
        self.process = None             # Processus Ghostscript en cours
        self.worker = None              # Thread de travail en cours
        self.cancelled = False          # Vrai si l'on quitte pendant un travail
        self.suggested_output = ""      # Dernier nom de sortie proposé
        self.about_window = None        # Fenêtre « À propos » (une seule)
        self.icon = self._load_icon()

        self.var_input = tk.StringVar()
        self.var_output = tk.StringVar()
        self.var_quality = tk.StringVar(value="/ebook")
        self.var_status = tk.StringVar(value="Sélectionner un fichier source")

        self._configure_window()
        self._build_menu()
        self._build_widgets()

    # --- Construction de l'interface -----------------------------------------
    def _load_icon(self):
        """Charge l'icône ; renvoie None si elle est absente ou illisible."""
        try:
            return tk.PhotoImage(file=ICON_PATH)
        except tk.TclError:
            return None

    def _px(self, value):
        """Adapte une dimension en pixels à l'échelle de l'écran."""
        return round(value * self.scale)

    def _configure_window(self):
        """Titre, taille, icône, police et styles."""
        self.root.title(APP_NAME)
        width, height = self._px(640), self._px(500)
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(self._px(440), height)
        if self.icon:
            # True : l'icône s'applique aussi aux fenêtres secondaires
            self.root.iconphoto(True, self.icon)
        self.root.option_add("*Font", FONT)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)

        style = ttk.Style(self.root)
        style.configure("Run.TButton", font=FONT_BOLD)
        style.configure("TRadiobutton", font=FONT)

    def _build_menu(self):
        """Barre de menus : Fichier et Aide."""
        menubar = tk.Menu(self.root)

        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(label="Quitter", accelerator="Ctrl+Q",
                              command=self.quit)
        menubar.add_cascade(label="Fichier", menu=file_menu)

        help_menu = tk.Menu(menubar, tearoff=False)
        help_menu.add_command(label="À propos...", command=self.show_about)
        menubar.add_cascade(label="Aide", menu=help_menu)

        self.root.config(menu=menubar)
        self.root.bind_all("<Control-q>", lambda _event: self.quit())

    def _file_row(self, title, variable, button_text, command):
        """Crée une ligne « titre + champ de saisie + bouton »."""
        ttk.Label(self.root, text=title, font=FONT_BOLD).pack(
            anchor="w", padx=20, pady=(15, 0))
        frame = ttk.Frame(self.root)
        frame.pack(fill="x", padx=20, pady=5)
        ttk.Entry(frame, textvariable=variable).pack(
            side="left", fill="x", expand=True, padx=(0, 5))
        ttk.Button(frame, text=button_text, command=command).pack(side="right")

    def _build_widgets(self):
        """Place tous les éléments de la fenêtre principale."""
        self._file_row("Fichier source :", self.var_input,
                       "Chercher", self.select_input)
        self._file_row("Fichier de sortie :", self.var_output,
                       "Modifier", self.select_output)

        ttk.Label(self.root, text="Qualité de compression :",
                  font=FONT_BOLD).pack(anchor="w", padx=20, pady=(20, 5))
        radios = ttk.Frame(self.root)
        radios.pack(anchor="w", padx=40)
        for value, text in QUALITIES:
            ttk.Radiobutton(radios, text=text, value=value,
                            variable=self.var_quality).pack(anchor="w", pady=2)

        ttk.Label(self.root, text="Progression :", font=FONT_SMALL).pack(
            anchor="w", padx=20, pady=(25, 0))
        self.progress = ttk.Progressbar(self.root)
        self.progress.pack(fill="x", padx=20, pady=5)

        ttk.Label(self.root, textvariable=self.var_status,
                  foreground="#2c3e50").pack(pady=5)

        self.btn_run = ttk.Button(self.root, text="Lancer la compression",
                                  style="Run.TButton", command=self.start)
        self.btn_run.pack(pady=20, ipadx=10, ipady=5)

    # --- Fenêtre « À propos » ------------------------------------------------
    def show_about(self):
        """Affiche (ou ramène au premier plan) la fenêtre « À propos »."""
        if self.about_window and self.about_window.winfo_exists():
            self.about_window.lift()
            self.about_window.focus_set()
            return

        win = self.about_window = tk.Toplevel(self.root)
        win.title("À propos de " + APP_NAME)
        win.resizable(False, False)
        win.transient(self.root)        # Reste au-dessus de la fenêtre principale

        body = ttk.Frame(win, padding=20)
        body.pack(fill="both", expand=True)

        if self.icon:
            # Réduction par un facteur entier (arrondi supérieur) si nécessaire
            largest = max(self.icon.width(), self.icon.height())
            factor = max(1, -(-largest // self._px(ICON_SIZE)))
            small = self.icon.subsample(factor)
            label = ttk.Label(body, image=small)
            label.image = small         # Référence conservée, sinon image effacée
            label.pack(pady=(0, 10))

        ttk.Label(body, text=APP_NAME, font=FONT_TITLE).pack()
        ttk.Label(body, text="Version " + APP_VERSION).pack(pady=(0, 10))
        ttk.Label(body, text=APP_DESCRIPTION, wraplength=self._px(360),
                  justify="center").pack(pady=(0, 10))
        ttk.Label(body, text="Auteur : " + APP_AUTHOR).pack()
        ttk.Label(body, text="Licence : " + APP_LICENSE).pack()

        # Lien cliquable vers la page du projet
        link = ttk.Label(body, text=APP_URL, font=FONT_LINK,
                         foreground="#0563c1", cursor="hand2")
        link.pack(pady=(8, 0))
        link.bind("<Button-1>", lambda _event: webbrowser.open(APP_URL))

        self._add_ghostscript_notice(body)

        close = ttk.Button(body, text="Fermer", command=win.destroy)
        close.pack(pady=(15, 0))
        close.focus_set()
        win.bind("<Escape>", lambda _event: win.destroy())
        win.bind("<Return>", lambda _event: win.destroy())

    def _add_ghostscript_notice(self, body):
        """Mentions relatives à Ghostscript dans la fenêtre « À propos »."""
        ttk.Separator(body).pack(fill="x", pady=12)
        name = f"Ghostscript {ghostscript_version()}".strip()
        ttk.Label(
            body, wraplength=self._px(360), justify="center",
            text=(f"Ce logiciel utilise {name}, © Artifex Software, Inc., "
                  "distribué sous licence GNU AGPL v3, sans aucune garantie. "
                  "La licence MIT ci-dessus ne s'applique pas à Ghostscript.")
        ).pack()
        buttons = ttk.Frame(body)
        buttons.pack(pady=(8, 0))
        ttk.Button(buttons, text="Licence AGPL",
                   command=self.show_gs_license).pack(side="left", padx=4)
        ttk.Button(buttons, text="Code source",
                   command=lambda: webbrowser.open(GS_SOURCE_URL)
                   ).pack(side="left", padx=4)

    def show_gs_license(self):
        """Ouvre le texte de la licence, ou sa page officielle à défaut."""
        if os.path.isfile(GS_LICENSE_PATH) and hasattr(os, "startfile"):
            os.startfile(GS_LICENSE_PATH)   # Bloc-notes, sous Windows
        else:
            webbrowser.open("https://www.gnu.org/licenses/agpl-3.0.html")

    # --- Choix des fichiers --------------------------------------------------
    def select_input(self):
        """Choisit le PDF source et propose un nom de sortie."""
        current = self.var_input.get()
        filename = filedialog.askopenfilename(
            parent=self.root,
            initialdir=os.path.dirname(current) or os.path.expanduser("~"),
            filetypes=[("Fichiers PDF", "*.pdf")])
        if not filename:
            return
        filename = os.path.normpath(filename)      # Chemin avec des « \\ »
        self.var_input.set(filename)
        # La proposition suit la source, sauf si l'utilisateur a saisi son nom
        if self.var_output.get() in ("", self.suggested_output):
            self.suggested_output = os.path.splitext(filename)[0] + "_compressed.pdf"
            self.var_output.set(self.suggested_output)

    def select_output(self):
        """Choisit le fichier de sortie (« Enregistrer sous »)."""
        current = self.var_output.get()
        filename = filedialog.asksaveasfilename(
            parent=self.root,
            initialdir=os.path.dirname(current) or os.path.expanduser("~"),
            initialfile=os.path.basename(current),
            defaultextension=".pdf",
            filetypes=[("Fichiers PDF", "*.pdf")])
        if filename:
            self.var_output.set(os.path.normpath(filename))

    # --- Compression ---------------------------------------------------------
    def _check_fields(self, source, target):
        """Renvoie un message d'erreur, ou None si tout est correct."""
        if not os.path.isfile(source):
            return "Fichier source invalide."
        if not target or os.path.isdir(target):
            return "Indiquez un nom de fichier de sortie."
        if not os.path.isdir(os.path.dirname(os.path.abspath(target))):
            return "Le dossier de sortie n'existe pas."
        if os.path.exists(target) and os.path.samefile(source, target):
            return "Le fichier de sortie doit être différent de la source."
        gs = find_ghostscript()
        if gs is None:
            return ("Ghostscript est introuvable. Copiez gswin64c.exe et "
                    f"gsdll64.dll dans ce dossier :\n{APP_DIR}")
        return None

    def start(self):
        """Vérifie les champs puis lance le thread de travail."""
        source, target = self.var_input.get(), self.var_output.get()
        error = self._check_fields(source, target)
        if error:
            messagebox.showwarning("Erreur", error, parent=self.root)
            return

        self.btn_run.config(state="disabled")
        self.var_status.set("Compression en cours...")
        # Barre animée tant que le nombre de pages n'est pas connu
        self.progress.config(mode="indeterminate", value=0)
        self.progress.start()

        # Les variables Tkinter sont lues ici, jamais depuis le thread
        self.worker = threading.Thread(
            target=self._compress,
            args=(source, os.path.abspath(target), self.var_quality.get()),
            daemon=True)
        self.worker.start()
        self.root.after(POLL_MS, self._poll)

    def _compress(self, source, target, quality):
        """Thread de travail : exécute gs et poste des messages dans la file."""
        try:
            # Dossier temporaire à côté de la sortie (même disque), supprimé
            # automatiquement, y compris en cas d'erreur
            with tempfile.TemporaryDirectory(dir=os.path.dirname(target)) as tmp:
                partial = os.path.join(tmp, "sortie.pdf")
                last_line = ""
                with subprocess.Popen(
                        build_command(source, partial, quality),
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        text=True, errors="replace",
                        # Pas de fenêtre noire pendant la compression
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        ) as process:
                    self.process = process
                    if self.cancelled:      # Fermeture demandée entre-temps
                        process.terminate()
                    total = 0
                    for line in process.stdout:
                        # La dernière ligne non vide sert au message d'erreur
                        last_line = line.strip() or last_line
                        if match := RE_PAGE.match(line):
                            self.messages.put(("page", int(match[1]), total))
                        elif match := RE_TOTAL.search(line):
                            first, last = int(match[1]), int(match[2])
                            total = last - first + 1
                            self.messages.put(("total", total))

                # total == 0 : aucune page lue (PDF protégé par mot de passe,
                # par exemple), même si gs ne signale pas toujours d'erreur
                if process.returncode != 0 or not total:
                    raise RuntimeError(
                        "Ghostscript n'a pas pu traiter ce PDF. Il est peut-être "
                        "endommagé ou protégé par un mot de passe.\n\n"
                        f"Détail (code {process.returncode}) : {last_line[:200]}")

                before = os.path.getsize(source)
                after = os.path.getsize(partial)
                os.replace(partial, target)     # Mise en place en une opération
            self.messages.put(("done", before, after))
        except PermissionError:
            self.messages.put(("error",
                "Écriture impossible. Fermez le PDF de sortie s'il est ouvert "
                "dans un lecteur, ou choisissez un autre dossier."))
        except Exception as error:      # Toute erreur doit remonter à l'interface
            self.messages.put(("error", str(error)))

    def _poll(self):
        """Traite les messages du thread (s'exécute dans le thread principal)."""
        while not self.messages.empty():
            kind, *data = self.messages.get()
            if kind == "total":
                self.progress.stop()
                self.progress.config(mode="determinate", maximum=data[0], value=0)
            elif kind == "page":
                page, total = data
                if total:
                    self.progress["value"] = page
                    self.var_status.set(
                        f"Traitement : page {page} / {total} ({page * 100 // total} %)")
            elif kind == "done":
                self._finish()
                self._show_result(*data)
                return
            else:
                self._finish()
                messagebox.showerror("Erreur", data[0], parent=self.root)
                return
        self.root.after(POLL_MS, self._poll)

    def _finish(self):
        """Remet l'interface dans son état initial."""
        self.progress.stop()
        self.progress.config(mode="determinate", value=0)
        self.btn_run.config(state="normal")
        self.var_status.set("Prêt pour un nouveau fichier.")
        self.process = None

    def _show_result(self, before, after):
        """Affiche les tailles avant et après compression."""
        text = f"Avant : {human_size(before)}\nAprès : {human_size(after)}\n\n"
        if after < before:
            text += f"Gain : {(before - after) * 100 // before} %"
        else:
            text += ("Le fichier n'a pas été réduit. Il est déjà bien optimisé : "
                     "conservez plutôt l'original.")
        messagebox.showinfo("Compression terminée", text, parent=self.root)

    # --- Fermeture -----------------------------------------------------------
    def quit(self):
        """Quitte, après confirmation si une compression est en cours."""
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(
                    "Quitter", "Une compression est en cours. L'interrompre ?",
                    parent=self.root):
                return
            self.cancelled = True
            process = self.process
            if process and process.poll() is None:
                process.terminate()
            self.worker.join(timeout=5)     # Laisse le temps de nettoyer
        self.root.destroy()


def main():
    """Point d'entrée du programme."""
    prepare_windows()
    root = tk.Tk()
    PdfCompactApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
