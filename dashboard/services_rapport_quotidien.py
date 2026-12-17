"""
Construction des données et du HTML du rapport quotidien (commandes
Asten/GPV/Legend/BR, factures Asten/Sage, version Asten), détaillé par
magasin. Partagé entre la commande cron (rapport_quotidien_email) et la
vue web (rapport_quotidien / api_envoyer_rapport_quotidien) pour n'avoir
qu'une seule logique de calcul.
"""
import json
import os
from datetime import date as _date

from django.conf import settings
from django.db.models import Count, Q
from django.template.loader import render_to_string

_JOURS_FR = ['Lundi', 'Mardi', 'Mercredi', 'Jeudi', 'Vendredi', 'Samedi', 'Dimanche']


def _date_fr(d):
    """Formate une date en français (jour de semaine), indépendamment de la
    locale système (qui peut rendre 'Thursday' au lieu de 'Jeudi')."""
    return f"{_JOURS_FR[d.weekday()]} {d.strftime('%d/%m/%Y')}"


def _par_magasin_commande(commande_model, ecart_model, ecart_fk, periode, champ_date='date_commande'):
    """
    Regroupe par magasin (code_magasin -> Magasin.nom) le total de commandes
    sur la période et le nombre non intégré (écart statut='ouvert'), pour un
    modèle de commande qui a un FK code_magasin direct (Asten, GPV) — pas
    Legend, qui n'a pas de code_magasin (voir _par_depot_legend).

    Inclut aussi, par magasin, le détail des commandes non intégrées
    (numéro, date de commande, date/heure de validation) pour investigation
    rapide sans devoir aller chercher ailleurs.
    """
    debut, fin = periode
    filtre = {f'{champ_date}__range': (debut, fin)}
    totaux = dict(
        commande_model.objects.filter(**filtre)
        .values('code_magasin', 'code_magasin__nom')
        .annotate(n=Count('id'))
        .values_list('code_magasin', 'n')
    )
    noms = dict(
        commande_model.objects.filter(**filtre)
        .values_list('code_magasin', 'code_magasin__nom')
        .distinct()
    )
    ecarts_ouverts = ecart_model.objects.filter(
        statut='ouvert', **{f'{ecart_fk}__{champ_date}__range': (debut, fin)}
    ).select_related(ecart_fk)

    non_integrees = {}
    detail_non_integrees = {}
    for ecart in ecarts_ouverts:
        commande = getattr(ecart, ecart_fk)
        code = commande.code_magasin_id
        non_integrees[code] = non_integrees.get(code, 0) + 1
        detail_non_integrees.setdefault(code, []).append({
            'numero': commande.numero_commande,
            'date_commande': getattr(commande, champ_date.split('__')[0], None),
            'date_validation': getattr(commande, 'date_validation', None),
            'heure_validation': getattr(commande, 'heure_validation', None),
        })

    lignes = []
    for code, total in sorted(totaux.items(), key=lambda x: -x[1]):
        ni = non_integrees.get(code, 0)
        lignes.append({
            'nom': noms.get(code) or code,
            'total': total,
            'non_integrees': ni,
            'integrees': max(0, total - ni),
            'detail_non_integrees': detail_non_integrees.get(code, []),
        })
    return lignes


def _par_depot_legend(periode):
    """Legend n'a pas de code_magasin (voir legend/models.py) : regroupé par
    depot_origine à la place."""
    from legend.models import CommandeLegend
    from ecarts.models import EcartLegend

    debut, fin = periode
    totaux = dict(
        CommandeLegend.objects.filter(date_commande__range=(debut, fin), exportee=True)
        .values('depot_origine').annotate(n=Count('id')).values_list('depot_origine', 'n')
    )
    non_integrees = dict(
        EcartLegend.objects.filter(statut='ouvert', commande_legend__date_commande__range=(debut, fin))
        .values('commande_legend__depot_origine').annotate(n=Count('id'))
        .values_list('commande_legend__depot_origine', 'n')
    )
    lignes = []
    for depot, total in sorted(totaux.items(), key=lambda x: -x[1]):
        ni = non_integrees.get(depot, 0)
        lignes.append({
            'nom': depot or '(dépôt inconnu)',
            'total': total,
            'non_integrees': ni,
            'integrees': max(0, total - ni),
        })
    return lignes


def _par_magasin_br(periode):
    from br.models import BRAsten

    debut, fin = periode
    q0 = Q(statut_ic__icontains='Quantité 0') | Q(statut_ic__icontains='quantite_0') | Q(statut_ic__icontains='Quantite 0')
    qs = BRAsten.objects.filter(date_br__range=(debut, fin)).exclude(q0)
    totaux = dict(
        qs.values('code_magasin', 'code_magasin__nom').annotate(n=Count('id')).values_list('code_magasin', 'n')
    )
    noms = dict(qs.values_list('code_magasin', 'code_magasin__nom').distinct())
    non_integrees = dict(
        qs.filter(ic_integre=False).values('code_magasin').annotate(n=Count('id')).values_list('code_magasin', 'n')
    )

    detail_non_integrees = {}
    for br in qs.filter(ic_integre=False):
        detail_non_integrees.setdefault(br.code_magasin_id, []).append({
            'numero': br.numero_br,
            'date_commande': br.date_br,
            'date_validation': br.date_validation,
            'heure_validation': None,
        })

    lignes = []
    for code, total in sorted(totaux.items(), key=lambda x: -x[1]):
        ni = non_integrees.get(code, 0)
        lignes.append({
            'nom': noms.get(code) or code,
            'total': total,
            'non_integrees': ni,
            'integrees': max(0, total - ni),
            'detail_non_integrees': detail_non_integrees.get(code, []),
        })
    return lignes


def _par_magasin_factures_asten(periode):
    """mv_factures_joined (vue matérialisée) : cidc = code magasin,
    statut_effectif in (integre, integre_vide, non_integre)."""
    from django.db import connection
    from core.models import Magasin

    debut, fin = periode
    noms_magasins = dict(Magasin.objects.values_list('code', 'nom'))
    lignes = []
    with connection.cursor() as cur:
        cur.execute("""
            SELECT cidc,
                   COUNT(*) AS total,
                   SUM(CASE WHEN statut_effectif IN ('integre', 'integre_vide') THEN 1 ELSE 0 END) AS integrees,
                   SUM(CASE WHEN statut_effectif = 'non_integre' THEN 1 ELSE 0 END) AS non_integrees
            FROM mv_factures_joined
            WHERE dfac_date BETWEEN %s AND %s
            GROUP BY cidc
            ORDER BY total DESC
        """, [debut, fin])
        for code, total, integrees, non_integrees in cur.fetchall():
            lignes.append({
                'nom': noms_magasins.get(code, code) or 'Magasin inconnu',
                'total': total or 0,
                'integrees': integrees or 0,
                'non_integrees': non_integrees or 0,
            })
    return lignes


def _svg(path_content, viewbox="0 0 24 24"):
    """Icône SVG inline monochrome (style stroke), pour remplacer les emoji
    dans le mail — rendu incohérent des emoji selon le client mail
    (Gmail/Outlook/mobile), contrairement à un SVG inline qui s'affiche à
    l'identique partout."""
    return (
        f'<svg width="20" height="20" viewBox="{viewbox}" fill="none">'
        f'{path_content}'
        f'</svg>'
    )


_ICONE_COMMUN = 'stroke="#1a1a1a" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"'

ICONES = {
    'asten': _svg(f'<path d="M3 6h18l-2 10H5L3 6z" {_ICONE_COMMUN}/><path d="M3 6L2 3H1" {_ICONE_COMMUN}/>'
                  f'<circle cx="8" cy="20" r="1.5" {_ICONE_COMMUN}/><circle cx="17" cy="20" r="1.5" {_ICONE_COMMUN}/>'),
    'gpv': _svg(f'<path d="M3 7l9-4 9 4-9 4-9-4z" {_ICONE_COMMUN}/><path d="M3 7v10l9 4 9-4V7" {_ICONE_COMMUN}/>'
                f'<path d="M12 11v10" {_ICONE_COMMUN}/>'),
    'legend': _svg(f'<rect x="2" y="9" width="13" height="8" rx="1" {_ICONE_COMMUN}/>'
                   f'<path d="M15 12h4l3 3v2h-7v-5z" {_ICONE_COMMUN}/>'
                   f'<circle cx="6.5" cy="19" r="1.6" {_ICONE_COMMUN}/><circle cx="17.5" cy="19" r="1.6" {_ICONE_COMMUN}/>'),
    'br': _svg(f'<path d="M7 3h7l4 4v14H7V3z" {_ICONE_COMMUN}/><path d="M14 3v4h4" {_ICONE_COMMUN}/>'
               f'<path d="M9.5 12l2 2 4-4" {_ICONE_COMMUN}/>'),
    'factures': _svg(f'<path d="M6 3h9l4 4v14H6V3z" {_ICONE_COMMUN}/><path d="M15 3v4h4" {_ICONE_COMMUN}/>'
                     f'<path d="M9 13h6M9 17h6" {_ICONE_COMMUN}/>'),
    'version': _svg(f'<path d="M20 11A8 8 0 1 0 18.5 16" {_ICONE_COMMUN}/><path d="M20 5v6h-6" {_ICONE_COMMUN}/>'),
    'statut_articles': _svg(f'<path d="M9 3h6v4H9z" {_ICONE_COMMUN}/><path d="M6 7h12v14H6V7z" {_ICONE_COMMUN}/>'
                            f'<path d="M9.5 13.5l2 2 4-4.5" {_ICONE_COMMUN}/>'),
    'points_fidelite': _svg(f'<path d="M12 3l2.6 5.3 5.9.9-4.2 4.1 1 5.8L12 16.3 6.7 19l1-5.8-4.2-4.1 5.9-.9L12 3z" {_ICONE_COMMUN}/>'),
}

# Toutes les sections possibles du récap, avec un identifiant stable utilisé
# pour la sélection activé/désactivé depuis l'UI (RapportQuotidienConfig).
SECTIONS_DISPONIBLES = [
    ('asten', 'Commandes Asten'),
    ('gpv', 'Commandes GPV'),
    ('legend', 'Commandes Legend (par dépôt)'),
    ('br', 'Bons de Réception (BR)'),
    ('factures_asten', 'Factures Asten'),
    ('factures_sage', 'Factures Sage'),
    ('version', 'Version Asten'),
    ('statut_articles', 'Statut Articles Asten'),
    ('points_fidelite', 'Points Fidélité'),
]

# Texte explicatif affiché sous le titre de chaque section dans le mail, pour
# qu'une personne qui ne connaît pas le système comprenne ce que représentent
# les chiffres (demande explicite : le mail doit être compréhensible seul).
DESCRIPTIONS_SECTIONS = {
    'asten': "Commandes passées via Asten pour les magasins ci-dessous. « Intégrée » = commande bien remontée dans le système (arrivée à l'entrepôt) — elle peut ne pas être encore traitée derrière ; « non intégrée » = pas encore remontée ou en anomalie, à vérifier.",
    'gpv': "Commandes passées via le système GPV. Mêmes notions qu'Asten : intégrée = bien remontée (pas forcément traitée), non intégrée = à vérifier.",
    'legend': "Commandes passées via Legend, regroupées par dépôt d'origine (ce système ne rattache pas directement à un magasin).",
    'br': "Bons de Réception Asten : confirmation de réception de marchandise en magasin. Non intégré = le BR n'a pas encore été rapproché de la commande correspondante.",
    'factures_asten': "Factures fournisseurs Asten rapprochées avec les commandes. Non intégrée = facture reçue mais pas encore validée/rapprochée. L'intégration des factures se fait à heures fixes, deux fois par jour (12h et 17h) : ce récap étant envoyé à 16h30, une facture déposée entre 12h et 16h30 peut donc apparaître en \"non intégrée\" jusqu'au passage de 17h.",
    'factures_sage': "Nombre de fichiers de factures déposés dans Sage (comptabilité) sur la période.",
    'version': "Suivi de l'export quotidien de versions Asten (généré chaque soir à 23h, donc toujours celui de la veille au plus tôt). Intégrée = export réussi, non intégrée = export en erreur.",
    'statut_articles': "Contrôle de conformité entre le référentiel articles CEGID et ce qui est réellement commandable dans Asten, magasin par magasin. Une ligne « non intégrée » (KO) signale un article mal configuré à corriger.",
    'points_fidelite': "Dernière vérification des points de fidélité clients sur la période : total de points contrôlés, combien sont corrects (OK) et combien présentent un écart à régulariser.",
}


_STATUTS_PRODUCT = ['AC', 'NC', 'NA', 'ES']  # Actif / Non conforme / Non autorisé / Arrêt (cf. article_commandable.html)


def _statut_articles_resume(periode):
    """Dernier contrôle de conformité par magasin sur la période (table
    ControleConformite — alimentée par cron_controle_tous.py), pas un scan
    du dossier de rapports sur disque (cf. _list_controle_rapports dans
    entree_journal/views.py, qui a le même souci de volume). Chaque ligne
    inclut aussi la répartition par status_product (AC/NC/NA/ES) des seuls
    articles en anomalie (resultat='KO') — status_product est un attribut
    CEGID indépendant du verdict OK/KO (cf. règles dans
    Article_commandable/controler_conformite.py::_calculer_resultat : un
    article NA/ES peut très bien être OK), donc compter tous les articles
    mélangerait des statuts sans rapport avec les anomalies réelles."""
    from entree_journal.models import ControleConformite, ArticleConformite
    from core.models import Magasin

    debut, fin = periode
    qs = ControleConformite.objects.filter(date_controle__date__range=(debut, fin))
    noms_magasins = dict(Magasin.objects.values_list('code', 'nom'))

    derniers = _derniers_par_magasin(qs)
    controle_ids = [c.id for c in derniers]

    # (controle_id, status_product) -> nombre d'articles KO, en une seule requête
    repartition_ko = {}
    for controle_id, statut, n in (
        ArticleConformite.objects.filter(controle_id__in=controle_ids, resultat='KO')
        .values('controle_id', 'status_product').annotate(n=Count('id'))
        .values_list('controle_id', 'status_product', 'n')
    ):
        repartition_ko.setdefault(controle_id, {})[statut] = n

    lignes = []
    for c in derniers:
        ko_controle = repartition_ko.get(c.id, {})
        lignes.append({
            'nom': noms_magasins.get(c.magasin, c.magasin),
            'total': c.total,
            'integrees': c.ok,
            'non_integrees': c.ko,
            'statuts_ko': {s: ko_controle.get(s, 0) for s in _STATUTS_PRODUCT},
        })
    lignes.sort(key=lambda l: -l['total'])
    return lignes


def _derniers_par_magasin(qs):
    """Un seul contrôle (le plus récent) par magasin dans le queryset donné
    — distinct('magasin') nécessite Postgres avec le bon ordering, on évite
    la dépendance et on le fait en Python (volume faible : ~30 magasins)."""
    vus = set()
    derniers = []
    for c in qs.order_by('magasin', '-date_controle'):
        if c.magasin not in vus:
            vus.add(c.magasin)
            derniers.append(c)
    return derniers


def _points_fidelite_resume(periode):
    """Dernier rapport verif_points (fichier JSON, cf. entree_journal/views.py
    _list_rapports) dont la date de lancement tombe dans la période."""
    from entree_journal.views import LOGS_DIR

    debut, fin = periode
    if not LOGS_DIR.exists():
        return {'total': 0, 'ok': 0, 'erreurs': 0, 'date': None}
    try:
        with os.scandir(LOGS_DIR) as it:
            noms = sorted(
                (e.name for e in it if e.is_file() and e.name.startswith('verif_points_') and e.name.endswith('.json')),
                reverse=True,
            )
    except FileNotFoundError:
        noms = []

    for nom in noms:
        try:
            with open(LOGS_DIR / nom, encoding='utf-8') as f:
                data = json.load(f)
            started_at = data.get('started_at', '')
            jour_rapport = _date.fromisoformat(started_at[:10]) if started_at else None
        except Exception:
            continue
        if jour_rapport and debut <= jour_rapport <= fin:
            return {
                'total': data.get('total', 0),
                'ok': data.get('ok', 0),
                'erreurs': data.get('ecart', 0) + data.get('absent', 0),
                'date': started_at,
            }
    return {'total': 0, 'ok': 0, 'erreurs': 0, 'date': None}


def _total_ni_int(lignes):
    total = sum(l['total'] for l in lignes)
    ni = sum(l['non_integrees'] for l in lignes)
    return total, max(0, total - ni), ni


def sections_actives():
    """Identifiants des sections à inclure dans le récap (RapportQuotidienConfig
    en base, modifiable depuis l'UI). Si aucune config n'existe encore, toutes
    les sections sont actives par défaut (comportement historique)."""
    from dashboard.models import RapportQuotidienConfig

    config = RapportQuotidienConfig.objects.order_by('-date_modification').first()
    if config and config.sections:
        return set(s.strip() for s in config.sections.split(',') if s.strip())
    return {sid for sid, _ in SECTIONS_DISPONIBLES}


def construire_sections(date_debut, date_fin=None, actives=None):
    """Calcule les sections actives (Commandes/Factures/Suivi) sur la période
    [date_debut, date_fin] (date_fin=None -> un seul jour). `actives` est
    l'ensemble des identifiants de SECTIONS_DISPONIBLES à inclure (défaut :
    sections_actives(), la config sauvegardée depuis l'UI). Retourne la
    liste `sections` utilisée par le template email et par la page web de
    prévisualisation."""
    date_fin = date_fin or date_debut
    periode = (date_debut, date_fin)
    actives = sections_actives() if actives is None else actives

    toutes = {}

    if 'asten' in actives:
        from asten.models import CommandeAsten
        from ecarts.models import EcartCommande
        par_mag = _par_magasin_commande(CommandeAsten, EcartCommande, 'commande_asten', periode)
        t, i, ni = _total_ni_int(par_mag)
        toutes['asten'] = {
            'titre': 'Commandes Asten', 'groupe': 'Commandes', 'icone': ICONES['asten'], 'bg': '#f0f7f0',
            'total': t, 'integrees': i, 'non_integrees': ni, 'par_magasin': par_mag,
        }

    if 'gpv' in actives:
        from gpv.models import CommandeGPV
        from ecarts.models import EcartGPV
        par_mag = _par_magasin_commande(CommandeGPV, EcartGPV, 'commande_gpv', periode, champ_date='date_creation__date')
        t, i, ni = _total_ni_int(par_mag)
        toutes['gpv'] = {
            'titre': 'Commandes GPV', 'groupe': 'Commandes', 'icone': ICONES['gpv'], 'bg': '#f0f4fa',
            'total': t, 'integrees': i, 'non_integrees': ni, 'par_magasin': par_mag,
        }

    if 'legend' in actives:
        par_depot = _par_depot_legend(periode)
        t, i, ni = _total_ni_int(par_depot)
        toutes['legend'] = {
            'titre': 'Commandes Legend (par dépôt)', 'groupe': 'Commandes', 'icone': ICONES['legend'], 'bg': '#faf5ec',
            'total': t, 'integrees': i, 'non_integrees': ni, 'par_magasin': par_depot,
        }

    if 'br' in actives:
        par_mag = _par_magasin_br(periode)
        t, i, ni = _total_ni_int(par_mag)
        toutes['br'] = {
            'titre': 'Bons de Réception (BR)', 'groupe': 'Commandes', 'icone': ICONES['br'], 'bg': '#f5f0fa',
            'total': t, 'integrees': i, 'non_integrees': ni, 'par_magasin': par_mag,
        }

    if 'factures_asten' in actives:
        par_mag = _par_magasin_factures_asten(periode)
        t, i, ni = _total_ni_int(par_mag)
        toutes['factures_asten'] = {
            'titre': 'Factures Asten', 'groupe': 'Factures', 'icone': ICONES['factures'], 'bg': '#fcefe9',
            'total': t, 'integrees': i, 'non_integrees': ni, 'par_magasin': par_mag,
            'info_derniere': (
                "Intégration automatique à heures fixes : 12h00 et 17h00. "
                "Ce récap est envoyé à 16h30, donc les factures déposées entre 12h et 16h30 "
                "peuvent apparaître ici comme \"non intégrées\" alors qu'elles seront traitées "
                "au passage de 17h."
            ),
        }

    if 'factures_sage' in actives:
        from imports.models import FactureSage
        nb = FactureSage.objects.filter(date_depot__range=(date_debut, date_fin)).count()
        toutes['factures_sage'] = {
            'titre': 'Factures Sage', 'groupe': 'Factures', 'icone': ICONES['factures'], 'bg': '#fcefe9',
            'total': nb, 'integrees': nb, 'non_integrees': 0, 'par_magasin': [],
        }

    if 'version' in actives:
        # L'export Asten est généré chaque soir à 23h : au moment de l'envoi
        # du récap (16h30), celui du jour même n'existe jamais encore. On
        # affiche donc toujours la dernière version disponible (peu importe
        # la période du récap), pas un filtre strict sur date_debut/date_fin.
        try:
            from imports.services import get_versions_asten
            resultat_versions = get_versions_asten(filtre_jours=7) or {}
            stats_versions = resultat_versions.get('stats', {}) or {}
            versions_liste = resultat_versions.get('versions', []) or []
        except Exception:
            stats_versions = {}
            versions_liste = []

        derniere = versions_liste[0] if versions_liste else None
        toutes['version'] = {
            'titre': 'Version Asten', 'groupe': 'Suivi', 'icone': ICONES['version'], 'bg': '#eef6fb',
            'total': 1 if derniere else 0,
            'integrees': 1 if derniere and derniere.get('statut') == 'ok' else 0,
            'non_integrees': 1 if derniere and derniere.get('statut') != 'ok' else 0,
            'par_magasin': [],
            'info_derniere': (
                f"Dernière version : {stats_versions.get('derniere').strftime('%d/%m/%Y')} à {derniere.get('heure')} — statut {derniere.get('statut', '?').upper()}"
                if derniere and stats_versions.get('derniere') else "Aucune version récente trouvée (7 derniers jours)."
            ),
        }

    if 'statut_articles' in actives:
        par_mag = _statut_articles_resume(periode)
        t, i, ni = _total_ni_int(par_mag)
        statuts_total = {s: sum(l['statuts_ko'][s] for l in par_mag) for s in _STATUTS_PRODUCT}
        toutes['statut_articles'] = {
            'titre': 'Statut Articles Asten', 'groupe': 'Suivi', 'icone': ICONES['statut_articles'], 'bg': '#eef6fb',
            'total': t, 'integrees': i, 'non_integrees': ni, 'par_magasin': par_mag,
            'statuts_total': statuts_total, 'avec_statuts': True,
        }

    if 'points_fidelite' in actives:
        pf = _points_fidelite_resume(periode)
        toutes['points_fidelite'] = {
            'titre': 'Points Fidélité', 'groupe': 'Suivi', 'icone': ICONES['points_fidelite'], 'bg': '#eef6fb',
            'total': pf['total'], 'integrees': pf['ok'], 'non_integrees': pf['erreurs'], 'par_magasin': [],
        }

    # Ordre stable, celui de SECTIONS_DISPONIBLES, parmi celles effectivement actives
    for sid, section in toutes.items():
        section['description'] = DESCRIPTIONS_SECTIONS.get(sid, '')

    return [toutes[sid] for sid, _ in SECTIONS_DISPONIBLES if sid in toutes]


SEUIL_ALERTE_NON_INTEGREES_PCT = 10


def calculer_resume_executif(sections):
    """Repère les sections où le taux de non-intégration dépasse le seuil
    d'alerte (10% par défaut) — permet un résumé en tête du mail indiquant
    en un coup d'œil s'il y a un point d'attention urgent ou si tout va
    bien, sans avoir à lire tout le détail."""
    points_attention = []
    for s in sections:
        total = s.get('total', 0)
        ni = s.get('non_integrees', 0)
        if total <= 0:
            continue
        taux_pct = (ni / total) * 100
        if taux_pct > SEUIL_ALERTE_NON_INTEGREES_PCT:
            points_attention.append({
                'titre': s['titre'],
                'non_integrees': ni,
                'total': total,
                'taux_pct': round(taux_pct, 1),
            })
    points_attention.sort(key=lambda p: -p['taux_pct'])
    return points_attention


def calculer_synthese_globale(sections):
    """Tableau de synthèse une-ligne-par-section (total / intégré / non
    intégré / %), affiché systématiquement en tête du mail — pas seulement
    les sections en alerte — pour voir d'un coup d'œil l'état de chaque
    système (Asten, GPV, Legend, BR, Factures...), même quand tout va bien."""
    lignes = []
    for s in sections:
        total = s.get('total', 0)
        ni = s.get('non_integrees', 0)
        integrees = s.get('integrees', 0)
        taux_pct = round((ni / total) * 100, 1) if total > 0 else 0
        lignes.append({
            'titre': s['titre'],
            'total': total,
            'integrees': integrees,
            'non_integrees': ni,
            'taux_pct': taux_pct,
        })
    return lignes


def construire_html(date_debut, date_fin=None, actives=None):
    """Rend le template email pour cette période — réutilisé par la commande
    cron (un seul jour) et par la page de prévisualisation web (jour ou
    plage). `actives` : voir construire_sections (défaut : config UI)."""
    date_fin = date_fin or date_debut
    sections = construire_sections(date_debut, date_fin, actives=actives)
    if date_debut == date_fin:
        periode_affichee = _date_fr(date_debut)
    else:
        periode_affichee = f"du {date_debut.strftime('%d/%m/%Y')} au {date_fin.strftime('%d/%m/%Y')}"
    contexte = {
        'jour_affiche': periode_affichee,
        'sections': sections,
        'dashboard_url': settings.SITE_URL,
        'points_attention': calculer_resume_executif(sections),
        'synthese_globale': calculer_synthese_globale(sections),
    }
    return render_to_string('dashboard/emails/rapport_quotidien.html', contexte), sections


def construire_texte(jour_str, sections):
    lignes_txt = [f"Récap — {jour_str}", "=" * 50, ""]
    for s in sections:
        lignes_txt.append(f"{s['titre']} : {s['total']} total | {s['integrees']} intégrée(s) | {s['non_integrees']} non intégrée(s)")
        for m in s['par_magasin']:
            lignes_txt.append(f"    {m['nom']:<30} : {m['total']} total | {m['integrees']} OK | {m['non_integrees']} écart(s)")
    lignes_txt.append("")
    lignes_txt.append(f"Dashboard : {settings.SITE_URL}")
    return "\n".join(lignes_txt)


def destinataires_configures():
    """Liste des destinataires actifs : la config en base si elle existe et
    n'est pas vide, sinon RAPPORT_QUOTIDIEN_DESTINATAIRES (.env)."""
    from dashboard.models import RapportQuotidienConfig

    config = RapportQuotidienConfig.objects.order_by('-date_modification').first()
    if config and config.liste_destinataires():
        return config.liste_destinataires()
    return list(settings.RAPPORT_QUOTIDIEN_DESTINATAIRES)


# Sections qui n'ont pas de détail par magasin exploitable pour un filtrage
# par code magasin (Legend est regroupé par dépôt, Factures Sage n'a aucun
# détail par magasin) — exclues automatiquement du récap par magasin.
_SECTIONS_SANS_FILTRE_MAGASIN = {'legend', 'factures_sage'}


def filtrer_sections_par_magasin(sections, codes_magasins):
    """Restreint chaque section à ces codes magasin (filtre sur 'par_magasin'
    par nom résolu via core.models.Magasin, donc on matche sur le nom) et
    recalcule les totaux. Les sections sans détail par magasin exploitable
    (Legend, Factures Sage) sont retirées plutôt que montrées non filtrées,
    pour ne pas donner une fausse impression de filtrage."""
    from core.models import Magasin

    noms_voulus = set(
        Magasin.objects.filter(code__in=codes_magasins).values_list('nom', flat=True)
    )

    resultat = []
    for section in sections:
        if not section['par_magasin']:
            continue
        lignes_filtrees = [m for m in section['par_magasin'] if m['nom'] in noms_voulus]
        if not lignes_filtrees:
            continue
        nouvelle = dict(section)
        nouvelle['par_magasin'] = lignes_filtrees
        nouvelle['total'] = sum(m['total'] for m in lignes_filtrees)
        nouvelle['integrees'] = sum(m['integrees'] for m in lignes_filtrees)
        nouvelle['non_integrees'] = sum(m['non_integrees'] for m in lignes_filtrees)
        if section.get('avec_statuts'):
            nouvelle['statuts_total'] = {
                s: sum(m['statuts_ko'][s] for m in lignes_filtrees) for s in _STATUTS_PRODUCT
            }
        resultat.append(nouvelle)
    return resultat


def construire_html_magasin(date_debut, date_fin, codes_magasins, actives=None):
    """Variante filtrée par magasin du récap — même template/style, mais
    seules les lignes des magasins demandés apparaissent, et les sections
    sans détail exploitable par magasin (Legend, Factures Sage) sont
    retirées plutôt que montrées non filtrées."""
    sections_completes = construire_sections(date_debut, date_fin, actives=actives)
    tous_magasins = codes_magasins == ['*']

    if tous_magasins:
        sections = sections_completes
    else:
        sections = filtrer_sections_par_magasin(sections_completes, codes_magasins)

    if date_debut == date_fin:
        periode_affichee = _date_fr(date_debut)
    else:
        periode_affichee = f"du {date_debut.strftime('%d/%m/%Y')} au {date_fin.strftime('%d/%m/%Y')}"

    if tous_magasins:
        noms_magasins = "tous les magasins"
    else:
        from core.models import Magasin
        noms_magasins = ', '.join(
            Magasin.objects.filter(code__in=codes_magasins).values_list('nom', flat=True)
        ) or ', '.join(codes_magasins)

    contexte = {
        'jour_affiche': periode_affichee,
        'sections': sections,
        'dashboard_url': settings.SITE_URL,
        'noms_magasins': noms_magasins,
        'points_attention': calculer_resume_executif(sections),
        'synthese_globale': calculer_synthese_globale(sections),
    }
    return render_to_string('dashboard/emails/rapport_magasin.html', contexte), sections


def envoyer_rapport_magasin(date_debut, date_fin, codes_magasins, destinataire, actives=None):
    """Construit et envoie le mail filtré par magasin à un seul destinataire.
    Lève une exception si l'envoi échoue (laissée à l'appelant de gérer)."""
    from django.core.mail import EmailMultiAlternatives

    periode_str = date_debut.isoformat() if date_debut == date_fin else f"{date_debut.isoformat()}_au_{date_fin.isoformat()}"
    sujet = f"[Vérification des Flux Asten] Récap magasin {periode_str}"
    html, sections = construire_html_magasin(date_debut, date_fin, codes_magasins, actives=actives)
    texte = construire_texte(periode_str, sections)

    email = EmailMultiAlternatives(
        subject=sujet,
        body=texte,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[destinataire],
    )
    email.attach_alternative(html, "text/html")
    email.send(fail_silently=False)

    from dashboard.models import HistoriqueRapportEnvoye
    HistoriqueRapportEnvoye.objects.create(
        type_rapport='magasin', date_debut=date_debut, date_fin=date_fin,
        destinataires=destinataire, magasins=', '.join(codes_magasins),
        sujet=sujet, html=html,
    )


def envoyer_rapport(date_debut, destinataires, date_fin=None, actives=None):
    """Construit et envoie le mail pour ce jour (ou cette période si
    date_fin est donné) à ces destinataires. `actives` : voir
    construire_sections (défaut : config UI). Lève une exception si l'envoi
    échoue (laissée à l'appelant de gérer)."""
    from django.core.mail import EmailMultiAlternatives

    date_fin = date_fin or date_debut
    periode_str = date_debut.isoformat() if date_debut == date_fin else f"{date_debut.isoformat()}_au_{date_fin.isoformat()}"
    sujet = f"[Vérification des Flux Asten] Récap {periode_str}"
    html, sections = construire_html(date_debut, date_fin, actives=actives)
    texte = construire_texte(periode_str, sections)

    email = EmailMultiAlternatives(
        subject=sujet,
        body=texte,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=destinataires,
    )
    email.attach_alternative(html, "text/html")
    email.send(fail_silently=False)

    from dashboard.models import HistoriqueRapportEnvoye
    HistoriqueRapportEnvoye.objects.create(
        type_rapport='global', date_debut=date_debut, date_fin=date_fin,
        destinataires=', '.join(destinataires), sujet=sujet, html=html,
    )
