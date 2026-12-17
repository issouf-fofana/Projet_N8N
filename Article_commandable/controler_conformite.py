"""
Contrôle de conformité articles : Product × Asten (POS) × Assortiment
----------------------------------------------------------------------
Sources :
  - Product   : 030_products_*.csv  (SMB backup)
  - Asten     : commandable_pos4-*.csv  (export POS)
  - Assortiment : assortiment.json  {code_magasin: [refs...]}

Résultat : conformite_035_<timestamp>.csv + .json
"""

import csv
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

# Certains exports CEGID contiennent une donnée corrompue (champ anormalement
# long, retour chariot manquant fusionnant plusieurs lignes) qui dépasse la
# limite par défaut du module csv (131072 octets) et fait échouer tout
# l'import du fichier avec "field larger than field limit". Observé en
# production avec le cumul de tous les dossiers prdP2A (lire_products_fusionne) :
# plus de fichiers lus en parallèle augmente la probabilité d'en croiser un.
# On relève la limite au maximum supporté plutôt que de bloquer le contrôle.
csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

load_dotenv(Path(__file__).parent / ".env")

# ─── Chemins ────────────────────────────────────────────────────────────────

SMB_BACKUP = Path(os.getenv(
    "SMB_BACKUP_PATH",
    "/run/user/1000/gvfs/smb-share:server=10.0.70.104,share=d/"
    "Cegid/AstenProd/ReferentielPrecom/Backup"
))

OUTPUT_DIR = Path(os.getenv("EXPORT_DIR", Path(__file__).parent / "output"))
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

ASSORTIMENTS_JSON = Path(__file__).parent.parent / "assortiments_magasins.json"

# Construit dynamiquement {code_magasin → code_backup} depuis assortiments_magasins.json
def build_magasin_to_backup():
    if not ASSORTIMENTS_JSON.exists():
        return {}
    with open(ASSORTIMENTS_JSON, encoding="utf-8") as f:
        data = json.load(f)
    mapping = {}
    for backup_code, magasins in data.items():
        for m in magasins:
            mapping[m["code_magasin"]] = backup_code
    return mapping

MAGASIN_TO_BACKUP = build_magasin_to_backup()

# ─── Moteur de conformité ────────────────────────────────────────────────────

FOURNISSEUR_CENTRALE_CODE = "000000"


def controler_article(status_product, code_mak, present_asten, actif_asten, present_assortiment, deref=False, fournisseur_code=""):
    """
    Règles de commandabilité à la centrale (source: tableau référentiel Prosuma) :
      AC/CC  → commandable si actif dans l'assortiment (Asten = canal de commande, pas critère d'éligibilité)
      AC/CD  → commandable si actif dans l'assortiment
      AC/LD  → NON commandable à la centrale (uniquement chez fournisseur ASP)
      NA     → NON commandable (ni centrale ni fournisseur)
      ES     → NON commandable (ni centrale ni fournisseur)
      NC/CC  → commandable si actif dans l'assortiment
      NC/CD  → commandable si actif dans l'assortiment
      NC/LD  → NON commandable

    En plus : pour AC/CC et AC/CD, le fournisseur centrale (code 000000)
    doit obligatoirement être rattaché à l'article sur RPOS — CC = commandable
    UNIQUEMENT à la centrale, CD = commandable à la centrale ET ailleurs,
    mais dans les deux cas la centrale doit être rattachée.
    """
    def _centrale_rattachee():
        codes = [c.strip() for c in (fournisseur_code or "").split(",")]
        return FOURNISSEUR_CENTRALE_CODE in codes
    # Déréférencé dans CEGID : KO seulement si encore commandable dans Asten (anomalie)
    if deref:
        if present_asten:
            return "KO", "Déréférencé"
        return "OK", "Déréférencé (non cmdable Asten)"

    if status_product == "AC":
        # AC/LD : commandable si dans assortiment ET cmdable Asten (comme CC/CD)
        # AC/CC, AC/CD, AC/LD : même règle — commandable si dans assortiment ET dans Asten
        if not present_assortiment:
            if present_asten:
                return "KO", "Absent assortiment"
            return "OK", "Absent assortiment (non cmdable Asten)"
        if not present_asten:
            return "KO", "Non commandable Asten"
        if code_mak in ("CC", "CD") and not _centrale_rattachee():
            return "KO", "Fournisseur centrale non rattaché"
        return "OK", f"Commandable ({code_mak})"

    elif status_product == "ES":
        # ES = arrêt : KO seulement si encore commandable dans Asten (anomalie)
        if present_asten:
            return "KO", "Statut ES"
        return "OK", "Statut ES (non cmdable Asten)"

    elif status_product == "NA":
        # NA = non autorisé : KO seulement si encore commandable dans Asten (anomalie)
        if present_asten:
            return "KO", "Statut NA"
        return "OK", "Statut NA (non cmdable Asten)"

    elif status_product == "NC":
        if code_mak in ("CC", "CD"):
            if not present_assortiment:
                if present_asten:
                    return "KO", "Absent assortiment"
                return "OK", "Absent assortiment (non cmdable Asten)"
            if not present_asten:
                return "KO", "Non commandable Asten"
            return "OK", f"Commandable NC ({code_mak})"
        elif code_mak == "LD":
            if present_asten:
                return "KO", "NC/LD"
            return "OK", "NC/LD (non cmdable Asten)"
        else:
            return "KO", f"CODE MAK inconnu : {code_mak}"

    return "KO", f"Statut inconnu : {status_product}"

# ─── Lecture sources ─────────────────────────────────────────────────────────

def lire_products(backup_prefix, backup_dir):
    """
    Retourne {code_article: {label, status, code_mak, deref, date_statut}}
    depuis 030_products_*.csv
    col0 = flag déréférencé ('D' = déréférencé, espace = actif)
    col4 = code article POS (9 chiffres) — clé de jointure avec le CSV commandable
    col6 = libellé long
    col10 = statut (AC/NA/ES/NC)
    col15 = CODE MAK

    date_statut = date du dossier source (VG_VERIF_* ou prdP2A_JJ) où ce
    statut a été vu pour la dernière fois — affichée dans l'UI pour que l'on
    puisse vérifier à l'oeil, article par article, sans repasser par les
    fichiers CEGID bruts à chaque doute.
    """
    pattern = list(backup_dir.glob(f"{backup_prefix}_products_*.csv"))
    if not pattern:
        raise FileNotFoundError(f"Fichier {backup_prefix}_products_*.csv introuvable dans {backup_dir}")

    # Date affichée dans l'UI : pour un prdP2A_AAAA-MM-JJ_*, la date inscrite
    # dans le nom du dossier (plus fiable que son mtime, qui peut dériver
    # légèrement lors d'une resynchronisation SMB) ; pour un VG_VERIF_* (pas
    # de date dans le nom), la date de dépôt du fichier CSV lui-même.
    m_prdp2a = re.match(r'^prdP2A_(\d{4}-\d{2}-\d{2})_', backup_dir.name)
    date_dossier = m_prdp2a.group(1) if m_prdp2a else None

    # Un même dossier peut contenir plusieurs exports du même jour (plusieurs
    # fichiers 030_products_*.csv horodatés différemment) : on les fusionne tous,
    # du plus ancien au plus récent (par mtime), le plus récent écrasant les
    # références communes des précédents — au lieu de ne garder qu'un seul fichier
    # et de perdre silencieusement les mises à jour des autres.
    fichiers = sorted(pattern, key=lambda p: p.stat().st_mtime)
    result = {}
    for fichier in fichiers:
        print(f"  Product : {fichier.name}")
        date_statut = date_dossier or datetime.fromtimestamp(fichier.stat().st_mtime).strftime("%Y-%m-%d")
        with open(fichier, encoding="utf-8", errors="replace") as f:
            for row in csv.reader(f, delimiter=";"):
                if len(row) < 16:
                    continue
                deref    = row[0].strip() == "D"  # col0 : D = déréférencé
                code_art = row[4].strip()          # code article POS, 9 chiffres
                label    = row[6].strip()
                status   = row[10].strip()
                code_mak = row[15].strip()
                if code_art and status:            # ignorer les lignes sans code ou statut
                    result[code_art] = {
                        "label": label, "status": status, "code_mak": code_mak,
                        "deref": deref, "date_statut": date_statut,
                    }
    n_deref = sum(1 for v in result.values() if v["deref"])
    print(f"  → {len(result)} articles Product (clé=code_article col4, {len(fichiers)} fichier(s) fusionné(s)) dont {n_deref} déréférencés")
    return result


# Cache par process : plusieurs magasins partagent le même backup_prefix
# (ex: 420 → 15 magasins, 303 → 6, 290 → 5, voir assortiments_magasins.json).
# Sans ce cache, chaque magasin refusionnait indépendamment le même VG_VERIF
# (~220k lignes) + les mêmes dizaines/centaines de prdP2A cumulés — jusqu'à
# 15x le même travail et la même RAM gaspillée pour un seul backup_prefix.
_PRODUCTS_FUSIONNE_CACHE = {}

def lire_products_fusionne(backup_prefix):
    """
    Fusionne les sources CEGID pour ce backup_prefix :
      - VG_VERIF_* : référentiel GLOBAL (tous les articles de l'assortiment,
        généré manuellement, pas toujours présent)
      - prdP2A_*   : export PARTIEL quotidien automatique — chaque dossier
        prdP2A_AAAA-MM-JJ ne contient QUE les articles dont le statut a
        changé la VEILLE de cette date, pas un snapshot complet. Un article
        peut donc ne réapparaître dans aucun prdP2A après son dernier
        changement : prendre seulement le prdP2A le plus récent perdait ces
        changements dès qu'un jour plus récent ne contenait pas cet article
        (statut qui restait alors figé sur sa valeur VG_VERIF d'origine,
        même des jours après sa vraie mise à jour).

    VG_ sert de base complète (le VG_VERIF_PPROMO* le plus récent) ; seuls
    les prdP2A POSTÉRIEURS à ce VG sont ensuite appliqués par-dessus, du plus
    ancien au plus récent, chacun écrasant par référence les précédents.
    Les prdP2A antérieurs au VG ne sont jamais appliqués : le VG le plus
    récent est déjà à jour à sa propre date, et un vieux prdP2A appliqué
    par-dessus écraserait à tort une correction déjà intégrée dans ce VG
    avec un statut expiré depuis.
    """
    if backup_prefix in _PRODUCTS_FUSIONNE_CACHE:
        return _PRODUCTS_FUSIONNE_CACHE[backup_prefix]

    vg_dirs = sorted(SMB_BACKUP.glob("VG_VERIF_PPROMO*"),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    vg_dir = next((d for d in vg_dirs if list(d.glob(f"{backup_prefix}_products_*.csv"))), None)
    vg_mtime = vg_dir.stat().st_mtime if vg_dir else 0

    # Dossiers prdP2A_* contenant ce préfixe ET postérieurs au VG retenu,
    # du plus ancien au plus récent (le nom AAAA-MM-JJ_HHhMMmSSs trie déjà
    # chronologiquement).
    prd_dirs_tous = sorted(
        (
            d for d in SMB_BACKUP.glob("prdP2A_*")
            if d.stat().st_mtime > vg_mtime and list(d.glob(f"{backup_prefix}_products_*.csv"))
        ),
        key=lambda p: p.name,
    )
    prd_dir_plus_recent = prd_dirs_tous[-1] if prd_dirs_tous else None

    def _signature_fichier(dossier):
        """Nom+mtime de TOUS les fichiers CSV réellement lus dans ce dossier (il peut
        y en avoir plusieurs, voir lire_products) — identifie précisément leur version."""
        fichiers = sorted(dossier.glob(f"{backup_prefix}_products_*.csv"), key=lambda p: p.name)
        if not fichiers:
            return ""
        parts = [f"{dossier.name}/{f.name}@{int(f.stat().st_mtime)}" for f in fichiers]
        return "|".join(parts)

    if vg_dir or prd_dirs_tous:
        base = lire_products(backup_prefix, vg_dir) if vg_dir else {}
        nb_base_avant = len(base)
        nb_maj_cumulees = 0
        for prd_dir in prd_dirs_tous:  # du plus ancien au plus récent : le plus récent gagne
            maj = lire_products(backup_prefix, prd_dir)
            base.update(maj)
            nb_maj_cumulees += len(maj)
        if vg_dir and prd_dirs_tous:
            print(f"  Fusion   : VG={vg_dir.name} ({nb_base_avant} base) "
                  f"+ {len(prd_dirs_tous)} prdP2A cumulé(s) (dernier={prd_dir_plus_recent.name}, "
                  f"{nb_maj_cumulees} maj au total) → {len(base)} articles au total")
        signature_parts = []
        if vg_dir:
            signature_parts.append(_signature_fichier(vg_dir))
        signature_parts.extend(_signature_fichier(d) for d in prd_dirs_tous)
        signature_complete = "|".join(p for p in signature_parts if p)
        # Hachée plutôt que gardée en clair : désormais potentiellement des
        # centaines de dossiers prdP2A cumulés (voir ci-dessus), le texte
        # complet dépasse largement signature_source (varchar 500) et faisait
        # échouer la sauvegarde en base. Le hash conserve le même rôle
        # (détecter si quelque chose a changé depuis le dernier contrôle)
        # sur une longueur fixe courte.
        signature = hashlib.sha256(signature_complete.encode('utf-8')).hexdigest()
        resultat = (base, (prd_dir_plus_recent or vg_dir), signature)
        _PRODUCTS_FUSIONNE_CACHE[backup_prefix] = resultat
        return resultat

    raise FileNotFoundError(
        f"Fichier {backup_prefix}_products_*.csv introuvable dans prdP2A_* ni VG_VERIF_PPROMO*"
    )


def lire_asten(magasin_code):
    """
    Retourne (present, fournisseurs) pour ce magasin dans les CSV commandables :
      present      = set des codes articles (ean) présents
      fournisseurs = {ean: {"nom": "...", "code": "..."}} (colonnes "nom
                     fournisseur" / "code fournisseur" du CSV ; peuvent
                     contenir plusieurs valeurs séparées par ", ")
    Cherche dans tous les fichiers commandable_pos*.csv (tous les POS).
    """
    import re as _re
    # Tous les fichiers courants (sans horodatage) en priorité, sinon les horodatés
    tous = list(OUTPUT_DIR.glob("commandable_pos*.csv"))
    if not tous:
        raise FileNotFoundError(f"Aucun fichier commandable_pos*.csv dans {OUTPUT_DIR}")

    # Regrouper par "base" (nom sans horodatage) → garder le plus récent par mtime
    bases = {}
    for p in tous:
        base = _re.sub(r'_\d{8}_\d{6}$', '', p.stem)
        if base not in bases or p.stat().st_mtime > bases[base].stat().st_mtime:
            bases[base] = p

    fichiers = sorted(bases.values(), key=lambda p: p.name)
    present = set()
    fournisseurs = {}
    for fichier in fichiers:
        with open(fichier, encoding="utf-8-sig", errors="replace") as f:
            for row in csv.DictReader(f, delimiter=";"):
                if row.get("magasin", "").strip() != magasin_code:
                    continue
                ref = row.get("ean", "").strip()
                if ref:
                    present.add(ref)
                    fournisseurs[ref] = {
                        "nom":  row.get("nom fournisseur", "").strip(),
                        "code": row.get("code fournisseur", "").strip(),
                    }
    if present:
        print(f"  Asten   : {len(fichiers)} fichiers POS — {len(present)} articles pour magasin {magasin_code}")
    else:
        print(f"  Asten   : magasin {magasin_code} introuvable dans {len(fichiers)} fichiers POS")
    return present, fournisseurs


def lire_assortiment(backup_prefix, backup_dir):
    """
    L'assortiment = tous les codes articles (col4) du fichier 030_products_*.csv.
    """
    pattern = list(backup_dir.glob(f"{backup_prefix}_products_*.csv"))
    if not pattern:
        print(f"  ⚠️  Fichier assortiment {backup_prefix}_products_*.csv introuvable")
        return None
    fichier = sorted(pattern)[-1]
    refs = set()
    with open(fichier, encoding="utf-8", errors="replace") as f:
        for row in csv.reader(f, delimiter=";"):
            if len(row) >= 5:
                code_art = row[4].strip()
                if code_art:
                    refs.add(code_art)
    print(f"  Assortiment : {len(refs)} codes articles ({fichier.name})")
    return refs

# Cache global — chargé une seule fois par process
_VG_REFS_CACHE = None

def lire_vg_refs():
    """
    Retourne le set de TOUS les codes articles présents dans VG_VERIF_PPROMO2.
    Utilisé pour distinguer un vrai "Absent CEGID" d'un article d'un autre groupe.
    Résultat mis en cache pour ne lire qu'une fois par process.
    """
    global _VG_REFS_CACHE
    if _VG_REFS_CACHE is not None:
        return _VG_REFS_CACHE
    # Prendre le dossier VG_VERIF_PPROMO* le plus récent
    vg_candidates = sorted(SMB_BACKUP.glob("VG_VERIF_PPROMO*"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
    vg_dir = vg_candidates[0] if vg_candidates else None
    if not vg_dir or not vg_dir.exists():
        print(f"  ⚠️  Aucun dossier VG_VERIF_PPROMO* trouvé — Absent CEGID non filtré")
        _VG_REFS_CACHE = set()
        return _VG_REFS_CACHE
    print(f"  VG dir  : {vg_dir.name}")
    refs = set()
    for fichier in sorted(vg_dir.glob("*_products_*.csv")):
        with open(fichier, encoding="utf-8", errors="replace") as f:
            for row in csv.reader(f, delimiter=";"):
                if len(row) >= 5:
                    code_art = row[4].strip()
                    if code_art:
                        refs.add(code_art)
    print(f"  VG      : {len(refs)} références connues dans VG_VERIF_PPROMO2")
    _VG_REFS_CACHE = refs
    return refs


# ─── Contrôle principal ──────────────────────────────────────────────────────

_MODE_MERGE = False        # True = upsert au lieu de delete+recreate


def _signature_asten(magasin_code):
    """Signature (hash des fichiers + mtime) des commandable_pos*.csv utilisés par
    lire_asten() — permet de détecter qu'Asten a changé même si CEGID n'a pas bougé
    (ex: une correction RPOS qui doit être prise en compte au prochain contrôle).
    Hashée (pas de concaténation brute) car avec 18 POS la liste complète dépasse
    largement la taille d'une colonne DB raisonnable."""
    import re as _re
    import hashlib as _hashlib
    tous = list(OUTPUT_DIR.glob("commandable_pos*.csv"))
    bases = {}
    for p in tous:
        base = _re.sub(r'_\d{8}_\d{6}$', '', p.stem)
        if base not in bases or p.stat().st_mtime > bases[base].stat().st_mtime:
            bases[base] = p
    parts = sorted(f"{p.name}@{int(p.stat().st_mtime)}" for p in bases.values())
    raw = "|".join(parts)
    return _hashlib.sha256(raw.encode("utf-8")).hexdigest()


def controler_magasin(magasin_code, mode_merge=None, force=False):
    # Résolu dès l'entrée (et plus seulement dans _sauvegarder_en_base) :
    # le check de skip "fichier déjà traité" ci-dessous doit lui aussi tenir
    # compte de --merge passé en CLI (_MODE_MERGE), sinon il resynchronisait
    # systématiquement le contrôle "déjà traité" et ignorait le retraitement
    # même en mode merge, laissant les champs ajoutés depuis (ex: date_statut)
    # jamais mis à jour en base pour les magasins non modifiés depuis.
    mode_merge = _MODE_MERGE if mode_merge is None else mode_merge

    backup_prefix = MAGASIN_TO_BACKUP.get(magasin_code)
    if not backup_prefix:
        print(f"⛔ Pas de mapping backup pour magasin {magasin_code}")
        return

    try:
        products, backup_dir, signature_cegid = lire_products_fusionne(backup_prefix)
    except FileNotFoundError as e:
        print(f"⛔ {e}")
        return
    print(f"\n[{magasin_code}] Dossier backup : {backup_dir.name}")

    signature = signature_cegid + "||ASTEN:" + _signature_asten(magasin_code)

    # Si ni les fichiers CEGID ni les fichiers Asten (POS) n'ont changé depuis le dernier
    # contrôle de ce magasin, inutile de retraiter (gain de temps + évite d'accumuler des
    # ControleConformite inutiles). Une correction RPOS modifie le fichier Asten, donc elle
    # change la signature et force bien un recalcul au prochain contrôle.
    if not force and not mode_merge:
        from entree_journal.models import ControleConformite
        dernier = ControleConformite.objects.filter(magasin=magasin_code).order_by('-date_controle').first()
        if dernier and dernier.signature_source and dernier.signature_source == signature:
            print(f"  ⏭  Fichier(s) déjà traité(s) pour {magasin_code} (identique au contrôle du {dernier.date_controle:%Y-%m-%d %H:%M}) — skip")
            return

    asten_refs, asten_fournisseurs = lire_asten(magasin_code)
    assort_refs  = set(products.keys())  # l'assortiment = tous les articles connus (VG_ fusionné + prdP2A)

    rows = []
    stats = {"OK": 0, "KO": 0}

    for ref, info in products.items():
        status      = info["status"]
        code_mak    = info["code_mak"]
        deref       = info.get("deref", False)
        date_statut = info.get("date_statut", "")

        present_asten      = ref in asten_refs
        actif_asten        = present_asten
        present_assortiment = (ref in assort_refs) if assort_refs is not None else None
        fournisseur        = asten_fournisseurs.get(ref, {})

        if not deref and present_assortiment is None:
            resultat = "INCOMPLET"
            motif    = "Assortiment non disponible"
        else:
            resultat, motif = controler_article(
                status, code_mak,
                present_asten, actif_asten,
                present_assortiment,
                deref=deref,
                fournisseur_code=fournisseur.get("code", ""),
            )

        stats[resultat] = stats.get(resultat, 0) + 1
        rows.append({
            "reference":           ref,
            "libelle":             info["label"],
            "status_product":      status,
            "code_mak":            code_mak,
            "num_assortiment":     backup_prefix,
            "deref":               "Oui" if deref else "Non",
            "present_asten":       "Oui" if present_asten else "Non",
            "actif_asten":         "Oui" if actif_asten else "Non",
            "present_assortiment": "Oui" if present_assortiment else ("Non" if present_assortiment is not None else "N/A"),
            "resultat":            resultat,
            "motif":               motif,
            "absent_cegid":        "Non",
            "fournisseur_nom":     fournisseur.get("nom", ""),
            "fournisseur_code":    fournisseur.get("code", ""),
            "date_statut":         date_statut,
        })

    # Articles présents dans Asten mais absents du fichier CEGID products
    # On exclut ceux qui existent dans VG_VERIF_PPROMO2 (autre groupe) — pas de faux positifs
    vg_refs   = lire_vg_refs()
    asten_only_raw = asten_refs - set(products.keys())
    # Absent CEGID = absent du groupe ET absent de VG (vraiment inconnu de CEGID)
    asten_only = asten_only_raw - vg_refs
    n_asten_only = len(asten_only)
    n_autre_groupe = len(asten_only_raw) - n_asten_only
    if n_autre_groupe:
        print(f"  → {n_autre_groupe} articles Asten d'un autre groupe CEGID (ignorés)")
    if n_asten_only:
        print(f"  → {n_asten_only} articles Asten absents du fichier CEGID (absent_cegid)")
    for ref in sorted(asten_only):
        fournisseur = asten_fournisseurs.get(ref, {})
        stats["INFO"] = stats.get("INFO", 0) + 1
        rows.append({
            "reference":           ref,
            "libelle":             "",
            "status_product":      "",
            "code_mak":            "",
            "num_assortiment":     backup_prefix,
            "deref":               "Non",
            "present_asten":       "Oui",
            "actif_asten":         "Oui",
            "present_assortiment": "N/A",
            "resultat":            "INFO",
            "motif":               "Absent CEGID",
            "absent_cegid":        "Oui",
            "fournisseur_nom":     fournisseur.get("nom", ""),
            "fournisseur_code":    fournisseur.get("code", ""),
        })

    info  = stats.get("INFO", 0)   # Absent CEGID — hors conformité
    total = len(rows) - info       # on ne compte que les articles CEGID connus
    ok    = stats.get("OK", 0)
    ko    = stats.get("KO", 0)
    taux  = round(ok / total * 100, 1) if total else 0

    print(f"\n  Résultats : Total={total}  OK={ok}  KO={ko}  Conformité={taux}%  (+ {info} Absent CEGID hors calcul)")

    if not rows:
        print(f"  ⚠️  Aucun article trouvé pour magasin {magasin_code} — fichier ignoré")
        return None

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path  = OUTPUT_DIR / f"conformite_{magasin_code}_{ts}.csv"
    json_path = OUTPUT_DIR / f"conformite_{magasin_code}_{ts}.json"

    # CSV
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()), delimiter=";")
        writer.writeheader()
        writer.writerows(rows)
    print(f"  CSV  : {csv_path}")

    # JSON résumé
    rapport = {
        "magasin": magasin_code, "date": ts,
        "total": total, "ok": ok, "ko": ko, "taux_conformite": taux,
        "all_rows": rows,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(rapport, f, ensure_ascii=False, indent=2)
    print(f"  JSON : {json_path}")

    # Sauvegarde en base Django
    merge = _MODE_MERGE if mode_merge is None else mode_merge
    _sauvegarder_en_base(magasin_code, backup_prefix, ts, total, ok, ko, taux, json_path.name, rows, mode_merge=merge, signature_source=signature)

    return rapport


def _sauvegarder_en_base(magasin_code, backup_prefix, ts, total, ok, ko, taux, source_fichier, rows, mode_merge=False, signature_source=""):
    """Insère ou remplace le dernier rapport de conformité en base Django.

    Si mode_merge=True : met à jour les articles existants (upsert par référence)
    au lieu de supprimer et recréer — permet de fusionner VG_VERIF + prdP2A.
    """
    try:
        import django
        import django.apps
        import os as _os
        _os.environ.setdefault("DJANGO_SETTINGS_MODULE", "verification_commande.settings")
        if not django.apps.apps.ready:
            django.setup()
        from entree_journal.models import ControleConformite, ArticleConformite
        from datetime import datetime as _dt

        from django.utils import timezone as _tz
        date_controle = _tz.make_aware(_dt.strptime(ts, "%Y%m%d_%H%M%S"))

        if mode_merge:
            # Mode fusion : récupérer ou créer le contrôle existant, puis upsert articles
            controle = ControleConformite.objects.filter(magasin=magasin_code).order_by('-date_controle').first()
            if controle is None:
                controle = ControleConformite.objects.create(
                    magasin=magasin_code,
                    num_assortiment=backup_prefix,
                    date_controle=date_controle,
                    total=total, ok=ok, ko=ko,
                    taux_conformite=taux,
                    source_fichier=source_fichier,
                    signature_source=signature_source,
                )
            else:
                # Mettre à jour les stats avec les nouvelles données fusionnées
                controle.date_controle = date_controle
                controle.source_fichier = source_fichier
                controle.signature_source = signature_source
                controle.save(update_fields=["date_controle", "source_fichier", "signature_source"])

            # Upsert articles : mettre à jour si la référence existe, sinon créer
            refs_nouvelles = {r.get("reference", "") for r in rows if r.get("reference")}
            existantes = {
                a.reference: a
                for a in ArticleConformite.objects.filter(controle=controle, reference__in=refs_nouvelles)
            }
            a_creer = []
            a_mettre_a_jour = []
            for r in rows:
                ref = r.get("reference", "")
                if not ref:
                    continue
                fields = dict(
                    libelle=r.get("libelle", "")[:255],
                    status_product=r.get("status_product", ""),
                    code_mak=r.get("code_mak", ""),
                    num_assortiment=r.get("num_assortiment", ""),
                    deref=r.get("deref") == "Oui",
                    present_asten=r.get("present_asten") == "Oui",
                    present_assortiment=None if r.get("present_assortiment") == "N/A"
                                        else r.get("present_assortiment") == "Oui",
                    resultat=r.get("resultat", ""),
                    motif=r.get("motif", ""),
                    absent_cegid=r.get("absent_cegid") == "Oui",
                    fournisseur_nom=r.get("fournisseur_nom", "")[:255],
                    fournisseur_code=r.get("fournisseur_code", "")[:100],
                    date_statut=r.get("date_statut") or None,
                )
                if ref in existantes:
                    art = existantes[ref]
                    for k, v in fields.items():
                        setattr(art, k, v)
                    a_mettre_a_jour.append(art)
                else:
                    a_creer.append(ArticleConformite(controle=controle, reference=ref, **fields))
            if a_creer:
                ArticleConformite.objects.bulk_create(a_creer, batch_size=500)
            if a_mettre_a_jour:
                ArticleConformite.objects.bulk_update(
                    a_mettre_a_jour,
                    ["libelle", "status_product", "code_mak", "num_assortiment",
                     "deref", "present_asten", "present_assortiment",
                     "resultat", "motif", "absent_cegid",
                     "fournisseur_nom", "fournisseur_code", "date_statut"],
                    batch_size=500,
                )
            # Recalculer les stats globales du contrôle (hors résultat INFO = "Absent CEGID")
            from django.db.models import Count, Q as _Q
            stats = ArticleConformite.objects.filter(controle=controle).exclude(resultat='INFO').aggregate(
                total=Count('id'),
                ok=Count('id', filter=_Q(resultat='OK')),
                ko=Count('id', filter=_Q(resultat='KO')),
            )
            t = stats['total'] or 0
            o = stats['ok'] or 0
            k = stats['ko'] or 0
            controle.total = t
            controle.ok = o
            controle.ko = k
            controle.taux_conformite = round(o / t * 100, 1) if t else 0
            controle.save(update_fields=["total", "ok", "ko", "taux_conformite"])
            print(f"  DB   : {len(a_creer)} créés + {len(a_mettre_a_jour)} mis à jour (merge, magasin {magasin_code})")
        else:
            # Mode normal : supprimer et recréer
            ControleConformite.objects.filter(magasin=magasin_code).delete()

            controle = ControleConformite.objects.create(
                magasin=magasin_code,
                num_assortiment=backup_prefix,
                date_controle=date_controle,
                total=total, ok=ok, ko=ko,
                taux_conformite=taux,
                source_fichier=source_fichier,
                signature_source=signature_source,
            )

            articles = []
            for r in rows:
                articles.append(ArticleConformite(
                    controle=controle,
                    reference=r.get("reference", ""),
                    libelle=r.get("libelle", "")[:255],
                    status_product=r.get("status_product", ""),
                    code_mak=r.get("code_mak", ""),
                    num_assortiment=r.get("num_assortiment", ""),
                    deref=r.get("deref") == "Oui",
                    present_asten=r.get("present_asten") == "Oui",
                    present_assortiment=None if r.get("present_assortiment") == "N/A"
                                        else r.get("present_assortiment") == "Oui",
                    resultat=r.get("resultat", ""),
                    motif=r.get("motif", ""),
                    absent_cegid=r.get("absent_cegid") == "Oui",
                    fournisseur_nom=r.get("fournisseur_nom", "")[:255],
                    fournisseur_code=r.get("fournisseur_code", "")[:100],
                    date_statut=r.get("date_statut") or None,
                ))
            ArticleConformite.objects.bulk_create(articles, batch_size=500)
            print(f"  DB   : {len(articles)} articles insérés en base (magasin {magasin_code})")

        # Les compteurs KPI de /article-commandable/ sont cachés 15 min côté vue
        # (entree_journal.views.rapport_controle_db) : invalider ici, après
        # chaque écriture en base, qu'elle vienne de l'interface web, du cron
        # ou d'un lancement manuel du script.
        from django.core.cache import cache as _cache
        _cache.delete("article_commandable_kpi_TOUS")
        _cache.delete(f"article_commandable_kpi_{magasin_code}")
        _cache.delete("article_commandable_kpi_filtres_TOUS")
        _cache.delete(f"article_commandable_kpi_filtres_{magasin_code}")
    except Exception as e:
        # Ne pas avaler l'erreur : un échec de sauvegarde DB silencieux ici a déjà
        # laissé un magasin non mis à jour en base sans que cron_controle_tous.py
        # (qui ne lit que le code retour du sous-processus) ne le détecte comme une
        # erreur — c'est ce qui avait masqué le bug signature_source varchar(500)
        # (le script continuait, rapportait "OK", mais rien n'était sauvegardé).
        print(f"  ⚠️  Erreur sauvegarde base : {e}")
        raise

# ─── Main ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse as _ap
    parser = _ap.ArgumentParser()
    parser.add_argument("magasins", nargs="*", default=["035"])
    parser.add_argument("--vg-cache", default="", help="Fichier cache VG refs précalculé")
    parser.add_argument("--backup-dir", default="", help=_ap.SUPPRESS)  # gardé pour compat (ignoré : lire_products_fusionne cumule toujours tous les prdP2A disponibles)
    parser.add_argument("--merge", action="store_true", help="Fusionner avec les données existantes (upsert) au lieu de remplacer")
    parser.add_argument("--force", action="store_true", help="Retraiter même si le(s) fichier(s) CEGID n'ont pas changé depuis le dernier contrôle")
    args = parser.parse_args()

    if args.merge:
        _MODE_MERGE = True

    # Charger le cache VG si fourni (évite de relire VG_VERIF_PPROMO2 × 52)
    if args.vg_cache and Path(args.vg_cache).exists():
        content = Path(args.vg_cache).read_text(encoding="utf-8").strip()
        _VG_REFS_CACHE = set(content.splitlines()) if content else set()

    # Initialiser Django
    import django
    _root = Path(__file__).resolve().parent.parent
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "verification_commande.settings")
    django.setup()

    _un_echec = False
    for mag in args.magasins:
        try:
            controler_magasin(mag, force=args.force)
        except Exception as e:
            # Remonter l'échec (code retour non-zéro) plutôt que de le laisser
            # invisible : cron_controle_tous.py ne détecte une erreur que via le
            # code retour du sous-processus, pas via le contenu des logs.
            print(f"⛔ Magasin {mag} — échec : {e}")
            _un_echec = True
            if len(args.magasins) == 1:
                raise

    if _un_echec:
        sys.exit(1)
