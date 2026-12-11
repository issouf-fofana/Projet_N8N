#!/usr/bin/env python3
"""
Purge les anciens fichiers de Article_commandable/output/ (conformite_*.json,
conformite_*.csv, commandable_*.csv) : ce dossier accumule un fichier par
contrôle depuis des mois sans jamais être nettoyé, ce qui a fini par rendre
/article-commandable/ extrêmement lent (voir entree_journal/views.py,
_list_controle_rapports, qui ne lit plus ces fichiers mais la base
ControleConformite — ce script ne fait donc que du ménage disque, aucune
donnée affichée dans l'application n'en dépend).

Usage :
    python purge_output.py              # dry-run : liste ce qui serait supprimé
    python purge_output.py --apply       # supprime réellement
    python purge_output.py --jours 60 --apply   # garde 60 jours au lieu de 30

Sécurité :
    - Dry-run par défaut : il faut passer --apply explicitement pour supprimer.
    - Garde toujours le fichier le plus récent par magasin, même s'il est
      plus vieux que le seuil, pour ne jamais vider complètement un magasin.
    - Ne touche à rien hors de Article_commandable/output/.
"""
import argparse
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

OUTPUT_DIR = Path(__file__).parent / "output"

# Extrait (type, magasin) du nom de fichier pour le regroupement par magasin.
PATTERN_CONFORMITE = re.compile(r'^conformite_(\w+)_\d{8}_\d{6}\.(json|csv)$')


def extraire_magasin(nom_fichier):
    m = PATTERN_CONFORMITE.match(nom_fichier)
    return m.group(1) if m else None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--jours', type=int, default=30, help="Nombre de jours à conserver (défaut: 30)")
    parser.add_argument('--apply', action='store_true', help="Supprime réellement (sinon dry-run)")
    args = parser.parse_args()

    if not OUTPUT_DIR.exists():
        print(f"Dossier introuvable : {OUTPUT_DIR}")
        sys.exit(1)

    seuil = datetime.now() - timedelta(days=args.jours)

    # Le fichier le plus récent par magasin est toujours gardé, même ancien.
    plus_recent_par_magasin = {}
    tous_fichiers = list(OUTPUT_DIR.iterdir())
    for p in tous_fichiers:
        if not p.is_file():
            continue
        mag = extraire_magasin(p.name)
        if mag is None:
            continue
        mtime = p.stat().st_mtime
        if mag not in plus_recent_par_magasin or mtime > plus_recent_par_magasin[mag][1]:
            plus_recent_par_magasin[mag] = (p, mtime)
    fichiers_proteges = {p for p, _ in plus_recent_par_magasin.values()}

    a_supprimer = []
    total_octets = 0
    for p in tous_fichiers:
        if not p.is_file():
            continue
        if p in fichiers_proteges:
            continue
        mtime = datetime.fromtimestamp(p.stat().st_mtime)
        if mtime < seuil:
            a_supprimer.append(p)
            total_octets += p.stat().st_size

    print(f"Dossier       : {OUTPUT_DIR}")
    print(f"Fichiers total: {len(tous_fichiers)}")
    print(f"Seuil         : fichiers modifiés avant le {seuil:%Y-%m-%d %H:%M}")
    print(f"Protégés      : {len(fichiers_proteges)} (le plus récent par magasin)")
    print(f"À supprimer   : {len(a_supprimer)} fichier(s), {total_octets / 1024 / 1024:.1f} Mo")
    print()

    if not args.apply:
        print("Dry-run (rien supprimé). Relancez avec --apply pour supprimer réellement.")
        if a_supprimer:
            print("\nExemples (5 premiers) :")
            for p in a_supprimer[:5]:
                print(f"  {p.name}")
        return

    supprimes = 0
    for p in a_supprimer:
        try:
            p.unlink()
            supprimes += 1
        except OSError as e:
            print(f"  [ERREUR] {p.name} : {e}")

    print(f"{supprimes} fichier(s) supprimé(s).")


if __name__ == "__main__":
    main()
