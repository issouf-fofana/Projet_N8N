"""
run_auto.py — Surveillance continue des dossiers SMB → copie dans media/

Lance ce script une fois, il tourne en boucle et copie dès qu'un nouveau
fichier apparaît dans les dossiers source. Intervalle par défaut : 2 minutes.

Usage :
    python run_auto.py           # intervalle 2 min
    python run_auto.py --once    # une seule passe puis quitte
    python run_auto.py --interval 5  # toutes les 5 minutes
"""

import os
import sys
import shutil
import re
import json
import argparse
import time
from datetime import datetime
from collections import defaultdict
from pathlib import Path
from decouple import Config, RepositoryEnv

# Fenêtre de rétention : copier les fichiers des N derniers jours (0 = aujourd'hui seulement,
# 7 = 7 jours glissants). Augmenter si des fichiers déposés la veille ou le week-end
# ne sont pas récupérés au démarrage du lendemain.
JOURS_MAX = 7  # 7 jours glissants

_script_dir = os.path.dirname(os.path.abspath(__file__))
DEST_BASE = os.path.join(_script_dir, "media")

# Chemins SOURCE lus depuis config.env (configurables via l'UI "Configuration système")
_config_env_path = os.path.join(_script_dir, "config.env")
_cfg = Config(RepositoryEnv(_config_env_path)) if os.path.exists(_config_env_path) else None
_SOURCE_BASE_DEFAULT = "/mnt/partage-share"


def _src(key, default):
    if _cfg is not None:
        try:
            return _cfg(key, default=default)
        except Exception:
            return default
    return default


SOURCES = {
    _src('SOURCE_SMB_COMMANDES_ASTEN', f"{_SOURCE_BASE_DEFAULT}/FOFANA/Etats Natacha/Commande/PRESENTATION_COMMANDE/ASTEN"): "commande_asten",
    _src('SOURCE_SMB_COMMANDES_CYRUS', f"{_SOURCE_BASE_DEFAULT}/FOFANA/Etats Natacha/Commande/PRESENTATION_COMMANDE/CMD CYRUS"): "commande_cyrus",
    _src('SOURCE_SMB_COMMANDES_GPV', f"{_SOURCE_BASE_DEFAULT}/FOFANA/Etats Natacha/Commande/PRESENTATION_COMMANDE/GPV"): "commande_gpv",
    _src('SOURCE_SMB_COMMANDES_LEGEND', f"{_SOURCE_BASE_DEFAULT}/FOFANA/Etats Natacha/Commande/PRESENTATION_COMMANDE/LEGEND"): "commande_legend",
    _src('SOURCE_SMB_BR_IC', f"{_SOURCE_BASE_DEFAULT}/ASTEN/SALAMI/Mdme_Natacha/Vérification_BRS/BRS/BRS_IC"): "br_ic",
    _src('SOURCE_SMB_BR_ASTEN', f"{_SOURCE_BASE_DEFAULT}/ASTEN/SALAMI/Mdme_Natacha/Vérification_BRS/BRS/ASTEN/Receptions"): "br_asten",
    _src('SOURCE_SMB_ANOMALIE_BR', f"{_SOURCE_BASE_DEFAULT}/ASTEN/SALAMI/Mdme_Natacha/Vérification_BRS/Anomalies_BR_ASTEN"): "anomalie_br",
    _src('SOURCE_SMB_FACTURE_ASTEN', f"{_SOURCE_BASE_DEFAULT}/ASTEN/SALAMI/Mdme_Natacha/Verification_Factures_ASTEN/Fact_ASTEN"): "facture_asten",
    _src('SOURCE_SMB_FACTURE_CYRUS', f"{_SOURCE_BASE_DEFAULT}/ASTEN/SALAMI/Mme_Jeannette/Vérification_Factures_GPV/Fact-CYRUS"): "facture_cyrus",
}

EXTENSIONS = {
    "br_ic": (".csv", ".xlsx"),
}

# Ces dossiers sont toujours recopiés (pas de filtre par nouveauté/date)
# br_ic / br_asten : fichiers mis à jour régulièrement, toujours recopier si modifié
COPY_ALWAYS = {"anomalie_br", "facture_asten", "facture_cyrus", "br_ic", "br_asten"}

DEDUP_PATTERNS = {
    "commande_asten":  re.compile(r'^export_commande_reassort_(\d+)_(\d{8})_(\d{6})'),
    "commande_cyrus":  None,
    "commande_gpv":    None,
    "commande_legend": None,
    "br_ic":           re.compile(r'^(.+?)_(\d{8})_(\d{6})'),
    "br_asten":        re.compile(r'^(.+?)_(\d{8})_(\d{6})'),
    "facture_asten":   re.compile(r'^(.+?)_(\d{8})_(\d{6})'),
    "facture_cyrus":   None,
    "anomalie_br":     None,
}


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ── Log structuré des copies, consultable depuis l'UI (page "Récupération fichiers") ──
COPY_LOG_PATH = os.path.join(_script_dir, "logs", "run_auto_copies.jsonl")
COPY_LOG_MAX_LINES = 2000  # rotation simple : on retronque au-delà


def log_copie(folder_name, filename, source_dir):
    """Ajoute une entrée JSON lines pour une copie réussie (source → media/)."""
    try:
        os.makedirs(os.path.dirname(COPY_LOG_PATH), exist_ok=True)
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "source": folder_name,
            "fichier": filename,
            "dossier_source": source_dir,
        }
        with open(COPY_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"  [LOG] Impossible d'écrire {COPY_LOG_PATH} : {e}")


def _rotation_log_copies():
    """Si le fichier dépasse COPY_LOG_MAX_LINES, ne garde que les plus récentes."""
    try:
        if not os.path.exists(COPY_LOG_PATH):
            return
        with open(COPY_LOG_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > COPY_LOG_MAX_LINES:
            with open(COPY_LOG_PATH, "w", encoding="utf-8") as f:
                f.writelines(lines[-COPY_LOG_MAX_LINES:])
    except Exception as e:
        log(f"  [LOG] Rotation impossible : {e}")


def get_known_files(dest_dir, extensions):
    """Retourne l'ensemble des noms de fichiers déjà présents dans dest."""
    if not os.path.isdir(dest_dir):
        return set()
    return {
        f for f in os.listdir(dest_dir)
        if f.lower().endswith(extensions)
    }


DATE_IN_NAME = re.compile(r'(\d{8})_\d{6}')


def get_file_date(filename, mtime):
    """
    Extrait la date depuis le nom du fichier (ex: _20260518_141111).
    Si absente, utilise le mtime. Le SMB peut fausser le mtime — le nom est fiable.
    """
    m = DATE_IN_NAME.search(filename)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y%m%d")
        except ValueError:
            pass
    return datetime.fromtimestamp(mtime)


def scan_source(source_dir, dest_dir, folder_name, known_files):
    """
    Parcourt source_dir et copie dans dest_dir tout fichier
    - dont la date (dans le nom ou mtime) est dans les JOURS_MAX derniers jours
    - pas encore présent dans known_files (ou COPY_ALWAYS)
    Retourne le nombre de fichiers copiés.
    """
    if not os.path.isdir(source_dir):
        return 0

    from datetime import timedelta
    extensions = EXTENSIONS.get(folder_name, (".csv",))
    always = folder_name in COPY_ALWAYS
    cutoff = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=JOURS_MAX)
    copied = 0

    for root, _, files in os.walk(source_dir):
        for file in files:
            if not file.lower().endswith(extensions):
                continue

            source_file = os.path.join(root, file)

            try:
                mtime = os.path.getmtime(source_file)

                if always:
                    dest_file = os.path.join(dest_dir, file)
                    if not os.path.exists(dest_file) or mtime > os.path.getmtime(dest_file):
                        shutil.copy2(source_file, dest_file)
                        log(f"  [COPY] {folder_name}/{file}")
                        log_copie(folder_name, file, source_dir)
                        copied += 1
                    continue

                # Date fiable = depuis le nom du fichier
                file_date = get_file_date(file, mtime)

                # Ignorer les fichiers trop anciens
                if file_date < cutoff:
                    continue

                # Nom destination = nom original (la date est déjà dedans)
                # Si pas de date dans le nom, ajouter le mtime
                if DATE_IN_NAME.search(file):
                    dest_name = file
                else:
                    date_str = datetime.fromtimestamp(mtime).strftime("%Y%m%d_%H%M%S")
                    name, ext = os.path.splitext(file)
                    dest_name = f"{name}_{date_str}{ext}"

                if dest_name in known_files:
                    continue  # déjà copié

                dest_file = os.path.join(dest_dir, dest_name)
                shutil.copy2(source_file, dest_file)
                known_files.add(dest_name)
                log(f"  [NOUVEAU] {folder_name}/{dest_name}")
                log_copie(folder_name, dest_name, source_dir)
                copied += 1

            except Exception as e:
                log(f"  [ERREUR] {source_file} : {e}")

    return copied


def deduplicate(dest_dir, folder_name):
    pattern = DEDUP_PATTERNS.get(folder_name)
    if pattern is None:
        return

    extensions = EXTENSIONS.get(folder_name, (".csv",))
    groups = defaultdict(list)

    for f in os.listdir(dest_dir):
        if not f.lower().endswith(extensions):
            continue
        m = pattern.match(f)
        if m:
            key   = (m.group(1), m.group(2))
            heure = m.group(3)
            groups[key].append((heure, f))

    deleted = 0
    for key, files in groups.items():
        files.sort(reverse=True)
        for _, f in files[1:]:
            try:
                os.remove(os.path.join(dest_dir, f))
                deleted += 1
            except Exception:
                pass

    if deleted:
        log(f"  [{folder_name}] {deleted} doublon(s) supprimé(s)")


def run_once(known_files_cache):
    """Une passe de scan sur tous les dossiers source."""
    total_new = 0

    for source_path, folder_name in SOURCES.items():
        dest_path = os.path.join(DEST_BASE, folder_name)
        os.makedirs(dest_path, exist_ok=True)

        extensions = EXTENSIONS.get(folder_name, (".csv",))

        # Initialiser le cache pour ce dossier si première passe
        if folder_name not in known_files_cache:
            known_files_cache[folder_name] = get_known_files(dest_path, extensions)

        copied = scan_source(
            source_path, dest_path, folder_name,
            known_files_cache[folder_name]
        )
        if copied:
            deduplicate(dest_path, folder_name)
            total_new += copied

    if total_new:
        _rotation_log_copies()

    return total_new


def main():
    interval_default = int(_src('INTERVALLE_RUN_AUTO_MINUTES', '2'))
    parser = argparse.ArgumentParser(description="Surveillance continue SMB → media/")
    parser.add_argument('--once', action='store_true', help='Une seule passe puis quitter')
    parser.add_argument('--interval', type=int, default=interval_default, help=f'Intervalle en minutes (défaut: {interval_default}, lu depuis config.env)')
    args = parser.parse_args()

    interval_sec = args.interval * 60

    log("=" * 55)
    log("  Surveillance démarrée")
    log(f"  Sources    : {len(SOURCES)} dossier(s) (voir config.env — SOURCE_SMB_*)")
    log(f"  Destination: {DEST_BASE}")
    if not args.once:
        log(f"  Intervalle : toutes les {args.interval} minute(s)")
    log("=" * 55)

    # Cache des fichiers connus par dossier (évite de relire le disque à chaque passe)
    known_files_cache = {}

    if args.once:
        total = run_once(known_files_cache)
        log(f"Terminé — {total} nouveau(x) fichier(s) copié(s).")
        return

    # Boucle infinie
    try:
        while True:
            total = run_once(known_files_cache)
            if total:
                log(f"✓ {total} nouveau(x) fichier(s) copié(s)")
            else:
                log("Aucun nouveau fichier.")
            time.sleep(interval_sec)
    except KeyboardInterrupt:
        log("Arrêt demandé (Ctrl+C).")


if __name__ == "__main__":
    main()
