import os
import shutil
import re
import sys
from datetime import datetime
from collections import defaultdict
from decouple import Config, RepositoryEnv

# Détection automatique du chemin selon la machine
_script_dir = os.path.dirname(os.path.abspath(__file__))
DEST_BASE = os.path.join(_script_dir, "media")

# Chemins SOURCE lus depuis config.env (configurables via l'UI "Configuration système")
_config_env_path = os.path.join(_script_dir, "config.env")
_cfg = Config(RepositoryEnv(_config_env_path)) if os.path.exists(_config_env_path) else None
SOURCE_BASE = "/mnt/partage-share"


def _src(key, default):
    if _cfg is not None:
        try:
            return _cfg(key, default=default)
        except Exception:
            return default
    return default


SOURCES = {
    _src('SOURCE_SMB_COMMANDES_ASTEN', f"{SOURCE_BASE}/FOFANA/Etats Natacha/Commande/PRESENTATION_COMMANDE/ASTEN"): "commande_asten",
    _src('SOURCE_SMB_COMMANDES_CYRUS', f"{SOURCE_BASE}/FOFANA/Etats Natacha/Commande/PRESENTATION_COMMANDE/CMD CYRUS"): "commande_cyrus",
    _src('SOURCE_SMB_COMMANDES_GPV', f"{SOURCE_BASE}/FOFANA/Etats Natacha/Commande/PRESENTATION_COMMANDE/GPV"): "commande_gpv",
    _src('SOURCE_SMB_COMMANDES_LEGEND', f"{SOURCE_BASE}/FOFANA/Etats Natacha/Commande/PRESENTATION_COMMANDE/LEGEND"): "commande_legend",

    _src('SOURCE_SMB_BR_IC', f"{SOURCE_BASE}/ASTEN/SALAMI/Mdme_Natacha/Vérification_BRS/BRS/BRS_IC"): "br_ic",
    _src('SOURCE_SMB_BR_ASTEN', f"{SOURCE_BASE}/ASTEN/SALAMI/Mdme_Natacha/Vérification_BRS/BRS/ASTEN/Receptions"): "br_asten",
    _src('SOURCE_SMB_ANOMALIE_BR', f"{SOURCE_BASE}/ASTEN/SALAMI/Mdme_Natacha/Vérification_BRS/Anomalies_BR_ASTEN"): "anomalie_br",

    _src('SOURCE_SMB_FACTURE_ASTEN', f"{SOURCE_BASE}/ASTEN/SALAMI/Mdme_Natacha/Verification_Factures_ASTEN/Fact_ASTEN"): "facture_asten",
    _src('SOURCE_SMB_FACTURE_CYRUS', f"{SOURCE_BASE}/ASTEN/SALAMI/Mme_Jeannette/Vérification_Factures_GPV/Fact-CYRUS"): "facture_cyrus",
}

# Extensions acceptées par dossier (par défaut : csv uniquement)
EXTENSIONS = {
    "br_ic": (".csv", ".xlsx"),
}

# Dossiers dont le fichier doit être copié sans filtre de date (toujours à jour)
COPY_ALWAYS = {"anomalie_br"}

# Patterns pour extraire (magasin, date, heure) selon le dossier
# Chaque entrée : (regex, groupe_cle, groupe_date, groupe_heure)
# groupe_cle = identifiant unique (magasin ou autre), None = pas de dédup
DEDUP_PATTERNS = {
    "commande_asten":  re.compile(r'^export_commande_reassort_(\d+)_(\d{8})_(\d{6})'),
    "commande_cyrus":  None,  # noms uniques (RUN...)
    "commande_gpv":    None,
    "commande_legend": None,
    "br_ic":           re.compile(r'^(.+?)_(\d{8})_(\d{6})'),
    "br_asten":        re.compile(r'^(.+?)_(\d{8})_(\d{6})'),
    "facture_asten":   re.compile(r'^(.+?)_(\d{8})_(\d{6})'),
    "facture_cyrus":   None,
    "anomalie_br":     None,
}


def parse_date(date_str):
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(date_str.strip(), fmt)
        except ValueError:
            continue
    raise ValueError(f"Format non reconnu : '{date_str}' (attendu : jj/mm/aaaa)")


def format_date(timestamp):
    return datetime.fromtimestamp(timestamp).strftime("%Y%m%d_%H%M%S")


def extract_date_from_filename(filename):
    match = re.search(r'(\d{8}_\d{6})', filename)
    if match:
        return datetime.strptime(match.group(1), "%Y%m%d_%H%M%S")
    return None


def is_in_range(file_time, start, end):
    if start and file_time < start:
        return False
    if end and file_time > end:
        return False
    return True


def copy_csv_files(source_dir, dest_dir, start_date, end_date, folder_name=""):
    if not os.path.exists(source_dir):
        print(f"  [ERREUR] chemin introuvable: {source_dir}")
        return

    extensions = EXTENSIONS.get(folder_name, (".csv",))
    always = folder_name in COPY_ALWAYS

    copied = 0
    skipped = 0
    for root, _, files in os.walk(source_dir):
        for file in files:
            if not file.lower().endswith(extensions):
                continue
            source_file = os.path.join(root, file)
            try:
                if always:
                    # Copier directement sans filtre de date, écraser si déjà présent
                    dest_file = os.path.join(dest_dir, file)
                    shutil.copy2(source_file, dest_file)
                    copied += 1
                    continue

                file_date = extract_date_from_filename(file)
                if file_date:
                    mtime = file_date.timestamp()
                else:
                    mtime = os.path.getmtime(source_file)
                    file_date = datetime.fromtimestamp(mtime)

                if not is_in_range(file_date, start_date, end_date):
                    continue

                date_str = format_date(mtime)
                name, ext = os.path.splitext(file)
                new_name = f"{name}_{date_str}{ext}"
                dest_file = os.path.join(dest_dir, new_name)

                if os.path.exists(dest_file):
                    skipped += 1
                    continue

                shutil.copy2(source_file, dest_file)
                copied += 1

            except Exception as e:
                print(f"  [ERREUR] {source_file} : {e}")

    print(f"  → {copied} copié(s), {skipped} ignoré(s)")


def deduplicate(dest_dir, folder_name):
    """
    Pour chaque dossier, garde uniquement le fichier le plus récent
    par (identifiant, date). Supprime les anciens.
    """
    pattern = DEDUP_PATTERNS.get(folder_name)
    if pattern is None:
        return  # pas de dédup pour ce dossier

    extensions = EXTENSIONS.get(folder_name, (".csv",))
    groups = defaultdict(list)
    for f in os.listdir(dest_dir):
        if not f.lower().endswith(extensions):
            continue
        m = pattern.match(f)
        if m:
            key   = (m.group(1), m.group(2))  # (identifiant, date_jour)
            heure = m.group(3)
            groups[key].append((heure, f))

    deleted = 0
    for key, files in groups.items():
        files.sort(reverse=True)  # plus récent en premier
        for _, f in files[1:]:
            os.remove(os.path.join(dest_dir, f))
            deleted += 1

    if deleted:
        print(f"  → {deleted} doublon(s) supprimé(s) (1 fichier/magasin/jour conservé)")


def ask_date(label, required=True):
    while True:
        val = input(f"  {label} (jj/mm/aaaa) : ").strip()
        if not val:
            if required:
                print("  Date obligatoire, veuillez réessayer.")
                continue
            return None
        try:
            return parse_date(val)
        except ValueError as e:
            print(f"  {e}")


# Groupes de dossiers sélectionnables via --only (ex: --only factures)
GROUPES = {
    "factures": {"facture_asten", "facture_cyrus"},
    "commandes": {"commande_asten", "commande_cyrus", "commande_gpv", "commande_legend"},
    "br": {"br_ic", "br_asten", "anomalie_br"},
}


def main():
    # --only <groupe> : ne copie que les dossiers de ce groupe (ex: --only factures)
    only_group = None
    if "--only" in sys.argv:
        idx = sys.argv.index("--only")
        if idx + 1 < len(sys.argv):
            only_group = sys.argv[idx + 1]
            if only_group not in GROUPES:
                print(f"Groupe inconnu : '{only_group}'. Groupes disponibles : {', '.join(GROUPES)}")
                return
        else:
            print("Usage : --only <groupe> (groupes disponibles : " + ', '.join(GROUPES) + ")")
            return

    print("=" * 50)
    print("   Copie des fichiers CSV — Filtre par date")
    if only_group:
        print(f"   (uniquement : {only_group})")
    print("=" * 50)
    print()

    start_date = ask_date("Date de début", required=True)
    end_date   = ask_date("Date de fin   (Entrée = même jour)", required=False)
    if end_date is None:
        end_date = start_date
    end_date = end_date.replace(hour=23, minute=59, second=59)

    print()
    print(f"  Période    : {start_date.strftime('%d/%m/%Y')} → {end_date.strftime('%d/%m/%Y')}")
    print(f"  Destination: {DEST_BASE}")
    print()

    dossiers_cibles = GROUPES[only_group] if only_group else None

    for source_path, dest_folder in SOURCES.items():
        if dossiers_cibles is not None and dest_folder not in dossiers_cibles:
            continue
        dest_path = os.path.join(DEST_BASE, dest_folder)
        os.makedirs(dest_path, exist_ok=True)
        print(f"=== {dest_folder} ===")
        copy_csv_files(source_path, dest_path, start_date, end_date, dest_folder)
        deduplicate(dest_path, dest_folder)
        print()

    print("Terminé.")


if __name__ == "__main__":
    main()
