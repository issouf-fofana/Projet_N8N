"""
Purge des anciens fichiers dans output/ — gardé les derniers jours (défaut 3).
Lancé par cron après le contrôle de conformité.

Rétention réduite de 30 à 3 jours : avec 2 contrôles/jour (04h00 + 08h30) plus
les relances manuelles, 30 jours représentait des centaines de fichiers par
magasin et avait fait grossir Article_commandable/output/ à plusieurs dizaines
de Go sans que la ligne de purge (absente de la crontab installée) ne tourne
jamais — voir l'incident du déplacement /opt -> /data pour manque d'espace
disque. L'historique réel reste consultable dans ControleConformite (base),
ces fichiers ne servent que de traçabilité brute à très court terme.
"""
import os
import sys
from pathlib import Path
from datetime import datetime, timedelta

BASE      = Path(__file__).parent
OUTPUT    = Path(os.getenv("EXPORT_DIR", BASE / "output"))
ARCHIVE   = OUTPUT / "archive"
RETENTION = int(os.getenv("PURGE_RETENTION_DAYS", "3"))

import re as _re
_PATTERN_MAGASIN = _re.compile(r'^conformite_(\w+)_\d{8}_\d{6}\.(json|csv)$')


def purger(dossier, pattern, label):
    """
    Supprime les fichiers plus vieux que RETENTION jours, sauf le plus récent
    par magasin (même protection que purge_output.py) : un magasin peu actif
    ne doit jamais se retrouver sans aucun rapport récent.
    """
    if not dossier.exists():
        return
    limite = datetime.now() - timedelta(days=RETENTION)

    tous = list(dossier.glob(pattern))
    plus_recent_par_magasin = {}
    for f in tous:
        m = _PATTERN_MAGASIN.match(f.name)
        mag = m.group(1) if m else None
        if mag is None:
            continue
        mtime = f.stat().st_mtime
        if mag not in plus_recent_par_magasin or mtime > plus_recent_par_magasin[mag][1]:
            plus_recent_par_magasin[mag] = (f, mtime)
    proteges = {f for f, _ in plus_recent_par_magasin.values()}

    supprimes = 0
    for f in tous:
        if f in proteges:
            continue
        if datetime.fromtimestamp(f.stat().st_mtime) < limite:
            f.unlink()
            supprimes += 1
    print(f"  {label} : {supprimes} fichiers supprimés (>{RETENTION}j, {len(proteges)} protégés : dernier par magasin)")

def purger_db():
    """Supprime en base les anciens ControleConformite (garde le dernier par magasin + rétention).

    Chaque contrôle crée un nouveau ControleConformite avec ses ArticleConformite (CASCADE).
    Sans purge, ils s'accumulent indéfiniment et gonflent la base/l'UI.
    """
    sys.path.insert(0, str(BASE.parent))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "verification_commande.settings")
    import django
    django.setup()

    from django.db.models import Max
    from entree_journal.models import ControleConformite

    # Le dernier contrôle de chaque magasin est toujours conservé, quelle que soit sa date.
    derniers_ids = set(
        ControleConformite.objects
            .values('magasin')
            .annotate(last_id=Max('id'))
            .values_list('last_id', flat=True)
    )

    limite = datetime.now() - timedelta(days=RETENTION)
    a_supprimer = ControleConformite.objects.filter(date_controle__lt=limite).exclude(id__in=derniers_ids)
    nb = a_supprimer.count()
    a_supprimer.delete()
    print(f"  Base de données : {nb} contrôles (+ articles liés) supprimés (>{RETENTION}j, hors dernier par magasin)")


def main():
    print(f"[{datetime.now():%Y-%m-%d %H:%M}] Purge — rétention {RETENTION} jours")

    # Rapports de conformité horodatés (conformite_035_20261111_111709.json/.csv)
    purger(OUTPUT,  "conformite_*.json", "rapports JSON")
    purger(OUTPUT,  "conformite_*.csv",  "rapports CSV")

    # Archives des exports POS
    purger(ARCHIVE, "commandable_*.csv", "archives export")

    # Anciens contrôles en base (ControleConformite + ArticleConformite liés)
    try:
        purger_db()
    except Exception as e:
        print(f"  Erreur purge DB : {e}")

    print(f"[{datetime.now():%Y-%m-%d %H:%M}] Purge terminée")

if __name__ == "__main__":
    main()
