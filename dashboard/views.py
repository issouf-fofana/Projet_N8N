from django.shortcuts import render, redirect
from django.templatetags.static import static
from django.contrib import messages
from django.http import JsonResponse, HttpResponse
from django.views.decorators.http import require_http_methods
from django.utils.dateparse import parse_date
from django.urls import reverse
from django.core.paginator import Paginator
from datetime import datetime, timedelta
from django.utils import timezone
from django.db.models import Q, Prefetch, Exists, OuterRef, Count, Sum
from django.db import IntegrityError
from django.db.models.deletion import ProtectedError
import threading

# ── État global de l'import asynchrone ────────────────────────────────────────
_import_lock = threading.Lock()
_import_state = {
    'running': False,
    'started_at': None,
    'finished_at': None,
    'imported': 0,
    'ecarts_crees': 0,
    'ecarts_resolus': 0,
    'error': None,
}

def _run_import_background():
    """Lance scanner_et_importer_fichiers + recalculer_ecarts dans un thread."""
    global _import_state
    import time as _time
    with _import_lock:
        if _import_state['running']:
            return  # déjà en cours, ne pas relancer
        _import_state.update({'running': True, 'started_at': _time.time(),
                               'finished_at': None, 'imported': 0,
                               'ecarts_crees': 0, 'ecarts_resolus': 0, 'error': None})

    try:
        from imports.services import scanner_et_importer_fichiers as _scan
        from ecarts.services import recalculer_ecarts as _recalc
        fichiers = _scan()
        crees = resolus = 0
        if fichiers:
            res = _recalc()
            crees   = res.get('ecarts_crees', 0)   if isinstance(res, dict) else (res or 0)
            resolus = res.get('ecarts_resolus', 0) if isinstance(res, dict) else 0
            from django.core.cache import cache as _cache
            _cache.clear()
        with _import_lock:
            _import_state.update({'running': False, 'finished_at': _time.time(),
                                   'imported': len(fichiers),
                                   'ecarts_crees': crees, 'ecarts_resolus': resolus})
    except Exception as _e:
        with _import_lock:
            _import_state.update({'running': False, 'finished_at': _time.time(),
                                   'error': str(_e)})
# ───────────────────────────────────────────────────────────────────────────────
from imports.services import (
    scanner_et_importer_fichiers,
    scanner_factures_sage,
    get_factures_sage_prefixes,
    scanner_factures_backup,
)
from imports.models import ImportFichier, FactureSage, FactureBackupCyrus
from ecarts.services import recalculer_ecarts
from asten.models import CommandeAsten
from cyrus.models import CommandeCyrus
from gpv.models import CommandeGPV
from legend.models import CommandeLegend
from br.models import BRAsten
from ecarts.models import EcartCommande, EcartGPV, EcartLegend
from core.models import Magasin
from django.conf import settings
from pathlib import Path
from tickets.models import Ticket


def _magasins_commande_counts(source, date_debut=None, date_fin=None):
    """
    Retourne (nb_avec, nb_sans) magasins ayant/n'ayant pas passé de commande
    sur la période pour la source donnée ('commandes_asten' / 'commandes_gpv' / 'commandes_legend').
    Pour 'commandes_legend', retourne le nb de dépôts distincts ayant commandé (nb_sans = None).
    """
    if source == 'commandes_asten':
        filtres = {}
        if date_debut:
            filtres['date_commande__gte'] = date_debut
        if date_fin:
            filtres['date_commande__lte'] = date_fin
        codes = set(CommandeAsten.objects.filter(**filtres).values_list('code_magasin', flat=True).distinct())
        total = Magasin.objects.filter(magasin_asten=True).count()
        nb_avec = len(codes & set(Magasin.objects.filter(magasin_asten=True).values_list('code', flat=True)))
        return nb_avec, total - nb_avec

    if source == 'commandes_gpv':
        filtres = {}
        if date_debut:
            filtres['date_creation__date__gte'] = date_debut
        if date_fin:
            filtres['date_creation__date__lte'] = date_fin
        codes = set(CommandeGPV.objects.filter(**filtres).values_list('code_magasin', flat=True).distinct())
        # Exclure les magasins "Asten" (ne sont pas censés passer de commande GPV)
        magasins_gpv = Magasin.objects.exclude(magasin_asten=True)
        total = magasins_gpv.count()
        nb_avec = len(codes & set(magasins_gpv.values_list('code', flat=True)))
        return nb_avec, total - nb_avec

    if source == 'commandes_legend':
        filtres = {}
        if date_debut:
            filtres['date_commande__gte'] = date_debut
        if date_fin:
            filtres['date_commande__lte'] = date_fin
        depots = set(
            CommandeLegend.objects.filter(**filtres)
            .exclude(depot_destination__isnull=True).exclude(depot_destination='')
            .values_list('depot_destination', flat=True).distinct()
        )
        return len(depots), None

    return 0, 0


def _magasins_commande_listes(source, date_debut=None, date_fin=None):
    """
    Retourne (liste_avec, liste_sans) pour la page de détail.
    Pour 'commandes_legend' : liste_avec = noms de dépôts, liste_sans = [].
    Pour asten/gpv : liste_avec/liste_sans = objets Magasin.
    """
    if source == 'commandes_asten':
        filtres = {}
        if date_debut:
            filtres['date_commande__gte'] = date_debut
        if date_fin:
            filtres['date_commande__lte'] = date_fin
        counts = dict(
            CommandeAsten.objects.filter(**filtres)
            .values('code_magasin').annotate(n=Count('id')).values_list('code_magasin', 'n')
        )
    elif source == 'commandes_gpv':
        filtres = {}
        if date_debut:
            filtres['date_creation__date__gte'] = date_debut
        if date_fin:
            filtres['date_creation__date__lte'] = date_fin
        counts = dict(
            CommandeGPV.objects.filter(**filtres)
            .values('code_magasin').annotate(n=Count('id')).values_list('code_magasin', 'n')
        )
        # Exclure les magasins "Asten" (ne sont pas censés passer de commande GPV)
        tous_magasins = list(Magasin.objects.exclude(magasin_asten=True).order_by('nom'))
        avec = [{'magasin': m, 'nb_commandes': counts[m.code]} for m in tous_magasins if m.code in counts]
        avec.sort(key=lambda x: x['nb_commandes'], reverse=True)
        sans = [{'magasin': m, 'nb_commandes': 0} for m in tous_magasins if m.code not in counts]
        return avec, sans
    elif source == 'commandes_legend':
        filtres = {}
        if date_debut:
            filtres['date_commande__gte'] = date_debut
        if date_fin:
            filtres['date_commande__lte'] = date_fin
        depot_counts = (
            CommandeLegend.objects.filter(**filtres)
            .exclude(depot_destination__isnull=True).exclude(depot_destination='')
            .values('depot_destination').annotate(n=Count('id')).order_by('depot_destination')
        )
        depots = [{'nom': d['depot_destination'], 'nb_commandes': d['n']} for d in depot_counts]
        depots.sort(key=lambda x: x['nb_commandes'], reverse=True)
        return depots, []
    else:
        return [], []

    # Pour Asten : ne comparer que les magasins marqués "Magasin Asten"
    tous_magasins = list(Magasin.objects.filter(magasin_asten=True).order_by('nom'))
    avec = [{'magasin': m, 'nb_commandes': counts[m.code]} for m in tous_magasins if m.code in counts]
    avec.sort(key=lambda x: x['nb_commandes'], reverse=True)
    sans = [{'magasin': m, 'nb_commandes': 0} for m in tous_magasins if m.code not in counts]
    return avec, sans


def _get_semaine_comparison(periode='semaine'):
    """Retourne les stats comparées période courante vs période précédente pour tous les types."""
    from django.core.cache import cache as _cache
    _key = f'semaine_comparison_{periode}'
    _cached = _cache.get(_key)
    if _cached is not None:
        return _cached
    from datetime import date, timedelta
    from django.db.models import Q

    today = date.today()

    nb = {'semaine': 7, 'mois': 30, '3mois': 90, '6mois': 180, 'annee': 365}.get(periode, 7)

    fin_s  = today
    debut_s  = today - timedelta(days=nb - 1)
    fin_sp   = debut_s - timedelta(days=1)
    debut_sp = fin_sp - timedelta(days=nb - 1)

    q0_br = Q(statut_ic__icontains='Quantité 0') | Q(statut_ic__icontains='quantite_0') | Q(statut_ic__icontains='Quantite 0')

    def _asten(d1, d2):
        try:
            total = CommandeAsten.objects.filter(date_commande__gte=d1, date_commande__lte=d2).count()
            q0 = EcartCommande.objects.filter(commande_asten__date_commande__gte=d1, commande_asten__date_commande__lte=d2, statut='quantite_0').count()
            ni = EcartCommande.objects.filter(commande_asten__date_commande__gte=d1, commande_asten__date_commande__lte=d2, statut='ouvert').count()
            t = max(0, total - q0)
            i = max(0, t - ni)
            return {'total': t, 'integres': i, 'non_integres': ni}
        except Exception:
            return {'total': 0, 'integres': 0, 'non_integres': 0}

    def _br(d1, d2):
        try:
            total = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2).count()
            q0 = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2).filter(q0_br).count()
            t = max(0, total - q0)
            i = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2, ic_integre=True).exclude(q0_br).count()
            ni = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2, ic_integre=False).exclude(q0_br).count()
            return {'total': t, 'integres': i, 'non_integres': ni}
        except Exception:
            return {'total': 0, 'integres': 0, 'non_integres': 0}

    def _tickets(d1, d2):
        try:
            total = Ticket.objects.filter(date_creation__date__gte=d1, date_creation__date__lte=d2).count()
            resolus = Ticket.objects.filter(date_creation__date__gte=d1, date_creation__date__lte=d2, statut__in=['resolu', 'ferme']).count()
            return {'total': total, 'integres': resolus, 'non_integres': total - resolus}
        except Exception:
            return {'total': 0, 'integres': 0, 'non_integres': 0}

    def _gpv(d1, d2):
        try:
            total = CommandeGPV.objects.filter(date_creation__date__gte=d1, date_creation__date__lte=d2, statut__iexact='Transmise').count()
            ni = EcartGPV.objects.filter(commande_gpv__date_creation__date__gte=d1, commande_gpv__date_creation__date__lte=d2, statut='ouvert').count()
            q0 = EcartGPV.objects.filter(commande_gpv__date_creation__date__gte=d1, commande_gpv__date_creation__date__lte=d2, statut='quantite_0').count()
            t = max(0, total - q0)
            i = max(0, t - ni)
            return {'total': t, 'integres': i, 'non_integres': ni}
        except Exception:
            return {'total': 0, 'integres': 0, 'non_integres': 0}

    def _legend(d1, d2):
        try:
            total = CommandeLegend.objects.filter(date_commande__gte=d1, date_commande__lte=d2, exportee=True).count()
            ni = EcartLegend.objects.filter(commande_legend__date_commande__gte=d1, commande_legend__date_commande__lte=d2, statut='ouvert').count()
            q0 = EcartLegend.objects.filter(commande_legend__date_commande__gte=d1, commande_legend__date_commande__lte=d2, statut='quantite_0').count()
            t = max(0, total - q0)
            i = max(0, t - ni)
            return {'total': t, 'integres': i, 'non_integres': ni}
        except Exception:
            return {'total': 0, 'integres': 0, 'non_integres': 0}

    def _row(curr, prev):
        di = curr['integres'] - prev['integres']
        dn = curr['non_integres'] - prev['non_integres']
        dt = curr['total'] - prev['total']
        return {'current': curr, 'previous': prev, 'delta_total': dt, 'delta_integres': di, 'delta_non': dn}

    _result = {
        'debut_s': debut_s, 'fin_s': fin_s,
        'debut_sp': debut_sp, 'fin_sp': fin_sp,
        'periode': periode,
        'asten':    _row(_asten(debut_s, fin_s),    _asten(debut_sp, fin_sp)),
        'gpv':      _row(_gpv(debut_s, fin_s),      _gpv(debut_sp, fin_sp)),
        'legend':   _row(_legend(debut_s, fin_s),   _legend(debut_sp, fin_sp)),
        'br':       _row(_br(debut_s, fin_s),        _br(debut_sp, fin_sp)),
        'remontees':_row(_tickets(debut_s, fin_s),   _tickets(debut_sp, fin_sp)),
    }
    _cache.set(_key, _result, timeout=300)  # cache 5 minutes
    return _result


def _get_top5_magasins(debut=None, fin=None, n=5, source=None):
    """Retourne le top N magasins par source sur la période donnée (défaut : 30 derniers jours)."""
    from datetime import date, timedelta
    from django.db.models import Count, Q
    today = date.today()
    if debut is None:
        debut = today - timedelta(days=29)
    if fin is None:
        fin = today
    n = max(1, min(int(n), 100))

    # Mapping source → flags
    ALL = (None, '')
    want_asten       = source in ALL or source == 'commandes_asten'
    want_gpv         = source in ALL or source == 'commandes_gpv'
    want_legend      = source in ALL or source == 'commandes_legend'
    want_br          = source in ALL or source == 'br'
    want_sage        = source in ALL or source == 'facture_sage'
    want_backup      = source in ALL or source == 'facture_backup'
    want_remontees   = source == 'remontees'
    # Sources qui désactivent commandes
    if source in ('remontees', 'factures', 'versions', 'facture_sage', 'facture_backup'):
        want_asten = want_gpv = want_legend = want_br = False
    if source not in (None, '', 'facture_sage', 'facture_backup'):
        want_sage = want_backup = False

    try:
        asten = list(
            CommandeAsten.objects.filter(date_commande__gte=debut, date_commande__lte=fin)
            .values('code_magasin__code', 'code_magasin__nom')
            .annotate(total=Count('id')).order_by('-total')[:n]
        ) if want_asten else []
    except Exception:
        asten = []

    try:
        gpv = list(
            CommandeGPV.objects.filter(date_creation__date__gte=debut, date_creation__date__lte=fin, statut__iexact='Transmise')
            .values('code_magasin__code', 'code_magasin__nom')
            .annotate(total=Count('id')).order_by('-total')[:n]
        ) if want_gpv else []
    except Exception:
        gpv = []

    try:
        legend = list(
            CommandeLegend.objects.filter(date_commande__gte=debut, date_commande__lte=fin)
            .values('depot_destination')
            .annotate(total=Count('id')).order_by('-total')[:n]
        ) if want_legend else []
    except Exception:
        legend = []

    try:
        br = list(
            BRAsten.objects.filter(date_br__gte=debut, date_br__lte=fin)
            .values('code_magasin__code', 'code_magasin__nom')
            .annotate(
                total=Count('id'),
                integrees=Count('id', filter=Q(ic_integre=True)),
            ).order_by('-total')[:n]
        ) if want_br else []
    except Exception:
        br = []

    # Top remontées par magasin
    remontees = []
    if want_remontees:
        try:
            from tickets.models import Ticket
            remontees = list(
                Ticket.objects.filter(date_creation__date__gte=debut, date_creation__date__lte=fin)
                .values('magasin__code', 'magasin__nom')
                .annotate(total=Count('id')).order_by('-total')[:n]
            )
        except Exception:
            remontees = []

    # Top Facture Sage par prefix (pas de magasin FK)
    sage = []
    if want_sage:
        try:
            from django.db.models import F as _F
            from imports.models import FactureSage
            sage = list(
                FactureSage.objects.filter(date_depot__gte=debut, date_depot__lte=fin)
                .annotate(prefix=_F('nom_fichier'))
                .values('prefix')
                .annotate(total=Count('id')).order_by('-total')[:n]
            )
        except Exception:
            sage = []

    # Top Facture Backup par magasin (nom_fichier prefix ou magasin_code si dispo)
    backup = []
    if want_backup:
        try:
            from django.db.models import F as _F
            from imports.models import FactureBackupCyrus
            backup = list(
                FactureBackupCyrus.objects.filter(date_modif__date__gte=debut, date_modif__date__lte=fin)
                .annotate(magasin_code=_F('code_magasin'))
                .values('magasin_code')
                .annotate(total=Count('id')).order_by('-total')[:n]
            )
        except Exception:
            backup = []

    return {'asten': asten, 'gpv': gpv, 'legend': legend, 'br': br,
            'remontees': remontees, 'sage': sage, 'backup': backup,
            'debut': debut, 'fin': fin, 'n': n}


def dashboard(request):
    """Vue principale du dashboard"""
    # Les données existantes en base sont TOUJOURS chargées et affichées
    # Vérifier s'il y a de nouveaux fichiers à importer (même si déjà actualisé dans la session)
    # Les données restent en base de données donc elles persistent même si on change de type
    # Le scanner d'import est déclenché uniquement lors de l'upload de fichiers,
    # pas à chaque visite du dashboard (trop lent à cause du fichier BR IC Excel).
    # Recalculer les écarts seulement si explicitement demandé (?recalculer=1).
    if request.GET.get('recalculer') == '1':
        try:
            scanner_et_importer_fichiers()
            recalculer_ecarts()
        except Exception:
            pass
    
    # Récupérer les filtres (gérer les valeurs "None" en string et la sélection multiple)
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    code_magasin = request.GET.getlist('magasin')  # Récupérer plusieurs valeurs pour la sélection multiple
    type_donnees = request.GET.get('type_donnees', 'commandes_asten')  # Par défaut: commandes Asten
    _default_periode = 'semaine' if type_donnees == 'article_commandable' else 'aujourdhui'
    periode = request.GET.get('periode', _default_periode)
    theme_promo_dash = request.GET.get('theme_promo', '')
    # Pour GPV sans filtre de date : défaut = non_integres (évite de charger les 61k résolus)
    # Avec un filtre de date actif : afficher tout (sinon les nouvelles commandes sans écart calculé sont invisibles)
    _has_date_filter = bool(date_debut or date_fin or periode)
    _default_show = 'non_integres' if (type_donnees == 'commandes_gpv' and not _has_date_filter) else ''
    show = request.GET.get('show', _default_show)
    
    # Nettoyer les valeurs "None" en string
    if date_debut == 'None' or date_debut == '':
        date_debut = None
    if date_fin == 'None' or date_fin == '':
        date_fin = None
    # Nettoyer la liste des magasins
    if code_magasin:
        code_magasin = [m for m in code_magasin if m and m != 'None' and m != '']
        if not code_magasin:
            code_magasin = None
        elif len(code_magasin) == 1:
            # Si un seul magasin est sélectionné, garder comme liste pour cohérence
            pass
    
    # Convertir les dates
    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    # Appliquer la période si aucune date explicite fournie
    if not date_debut_parsed and not date_fin_parsed and periode:
        from django.utils import timezone as _tz
        from datetime import timedelta as _td
        _today = _tz.now().date()
        if periode == 'aujourdhui':
            date_debut_parsed = date_fin_parsed = _today
        elif periode == 'hier':
            date_debut_parsed = date_fin_parsed = _today - _td(days=1)
        elif periode == 'semaine':
            date_debut_parsed = _today - _td(days=7)
            date_fin_parsed = _today
        elif periode == 'mois':
            date_debut_parsed = _today - _td(days=30)
            date_fin_parsed = _today
        elif periode == '3mois':
            date_debut_parsed = _today - _td(days=90)
            date_fin_parsed = _today
        elif periode == 'annee':
            date_debut_parsed = _today.replace(month=1, day=1)
            date_fin_parsed = _today

    # Liste des magasins pour le filtre
    magasins = Magasin.objects.all().order_by('code')
    
    # Initialiser les variables avec des valeurs par défaut
    # IMPORTANT: Les données doivent TOUJOURS être chargées depuis la base, même sans actualisation
    stats = {
        'total_source': 0,
        'total_target': 0,
        'integres': 0,
        'non_integres': 0,
        'taux_integration': 0,
        'taux_non_integration': 0,
    }
    commandes_data = []
    titre_tableau = "Comparaison Asten vs Cyrus"
    sage_files = None
    sage_days = None
    sage_error = None
    backup_files = None
    backup_error = None
    br_trouvees = BRAsten.objects.none()
    br_non_trouvees = BRAsten.objects.none()
    statut_ic = ''
    from django.core.paginator import Paginator as _Pag
    from django.db.models import Case, When, IntegerField as _IntField
    _dashboard_page_obj = None
    _dashboard_per_page = int(request.GET.get('per_page', 30))
    if _dashboard_per_page not in [30, 50, 100, 200]:
        _dashboard_per_page = 30


    from django.core.cache import cache as _dash_cache

    # Traiter selon le type de données sélectionné
    if type_donnees == 'commandes_asten':
        filtres_asten = {}
        filtres_cyrus = {}
        if date_debut_parsed:
            filtres_asten['date_commande__gte'] = date_debut_parsed
            filtres_cyrus['date_commande__gte'] = date_debut_parsed
        if date_fin_parsed:
            filtres_asten['date_commande__lte'] = date_fin_parsed
            filtres_cyrus['date_commande__lte'] = date_fin_parsed
        if code_magasin:
            filtres_asten['code_magasin__code__in'] = code_magasin
            filtres_cyrus['code_magasin__code__in'] = code_magasin
        if theme_promo_dash == 'oui':
            filtres_asten['theme_promo'] = True
        elif theme_promo_dash == 'non':
            filtres_asten['theme_promo'] = False

        _ck_asten_stats = f'dash_asten_stats_{date_debut_parsed}_{date_fin_parsed}_{"_".join(code_magasin or [])}_{theme_promo_dash}'
        _asten_stats_cached = _dash_cache.get(_ck_asten_stats)
        if _asten_stats_cached is not None:
            total_asten, total_cyrus = _asten_stats_cached
        else:
            total_asten = CommandeAsten.objects.filter(**filtres_asten).count()
            total_cyrus = CommandeCyrus.objects.filter(**filtres_cyrus).count()
            _dash_cache.set(_ck_asten_stats, (total_asten, total_cyrus), 60)
        
        # Compter les écarts avec les filtres
        filtres_ecarts = {}
        if date_debut_parsed:
            filtres_ecarts['commande_asten__date_commande__gte'] = date_debut_parsed
        if date_fin_parsed:
            filtres_ecarts['commande_asten__date_commande__lte'] = date_fin_parsed
        if code_magasin:
            filtres_ecarts['commande_asten__code_magasin__code__in'] = code_magasin
        if theme_promo_dash == 'oui':
            filtres_ecarts['commande_asten__theme_promo'] = True
        elif theme_promo_dash == 'non':
            filtres_ecarts['commande_asten__theme_promo'] = False
        
        # Compter les écarts par statut
        total_ecarts_ouverts = EcartCommande.objects.filter(**filtres_ecarts).filter(statut='ouvert').count()
        total_ecarts_resolus = EcartCommande.objects.filter(**filtres_ecarts).filter(statut='resolu').count()
        total_ecarts_ignores = EcartCommande.objects.filter(**filtres_ecarts).filter(statut='ignore').count()
        total_ecarts_quantite_0 = EcartCommande.objects.filter(**filtres_ecarts).filter(statut='quantite_0').count()

        # Les commandes en "Validation automatique" ne remontent jamais dans
        # Cyrus (ce n'est pas un oubli d'intégration) : elles ne doivent donc
        # jamais compter comme "non intégrées", exactement comme quantite_0.
        total_ecarts_ouverts_auto = EcartCommande.objects.filter(
            **filtres_ecarts, statut='ouvert', commande_asten__validee_par='Validation automatique'
        ).count()
        total_ecarts_ouverts -= total_ecarts_ouverts_auto

        # Logique de calcul :
        # - Les écarts "ouverts" = commandes non intégrées
        # - Les écarts "résolus" = commandes considérées comme intégrées (même si pas encore dans Cyrus)
        # - Les écarts "ignorés" = commandes considérées comme intégrées
        # - Les écarts "quantite_0" = NE COMPTENT PAS dans les statistiques (exclus du total)
        # - Les commandes "Validation automatique" = NE COMPTENT PAS non plus (exclues du total)
        #
        # Total pour les statistiques = total_asten - total_ecarts_quantite_0 - total_ecarts_ouverts_auto
        # Commandes intégrées = total_asten - total_ecarts_ouverts - total_ecarts_quantite_0 - total_ecarts_ouverts_auto
        # (les écarts résolus et ignorés sont déjà comptés comme intégrés dans cette formule)

        # Exclure les commandes avec écart "quantite_0" ou "Validation automatique" du total affiché
        total_asten_pour_stats = total_asten - total_ecarts_quantite_0 - total_ecarts_ouverts_auto

        # Commandes intégrées = total - écarts ouverts - écarts quantite_0 - validation auto
        # (les écarts résolus et ignorés sont déjà dans le total, donc ils sont comptés comme intégrés)
        commandes_integres = total_asten - total_ecarts_ouverts - total_ecarts_quantite_0 - total_ecarts_ouverts_auto
        commandes_non_integres = total_ecarts_ouverts
        
        # Calculer les taux basés sur le total sans les quantite_0
        taux_integration = round((commandes_integres / total_asten_pour_stats * 100) if total_asten_pour_stats > 0 else 0, 2)
        taux_non_integration = round((commandes_non_integres / total_asten_pour_stats * 100) if total_asten_pour_stats > 0 else 0, 2)
        
        # Normaliser les statistiques pour correspondre au template
        # Utiliser total_asten_pour_stats pour exclure les quantite_0 du total affiché
        _magasins_avec_asten, _magasins_sans_asten = _magasins_commande_counts(
            'commandes_asten', date_debut_parsed, date_fin_parsed
        )
        stats = {
            'total_source': total_asten_pour_stats,  # Total sans les quantite_0
            'total_target': total_cyrus,
            'integres': commandes_integres,
            'non_integres': commandes_non_integres,  # Utiliser le calcul réel, pas les écarts
            'taux_integration': taux_integration,
            'taux_non_integration': taux_non_integration,
            'magasins_avec': _magasins_avec_asten,
            'magasins_sans': _magasins_sans_asten,
        }
        
        # Queryset ordonné : non-intégrés (écart ouvert) d'abord, puis intégrés
        from django.db.models import Case, When, IntegerField as _IntField
        commandes_asten_qs = CommandeAsten.objects.filter(**filtres_asten)\
            .select_related('code_magasin')\
            .prefetch_related(Prefetch('ecart', queryset=EcartCommande.objects.all()))\
            .exclude(ecart__statut='quantite_0')\
            .exclude(ecart__statut='ouvert', validee_par='Validation automatique')\
            .annotate(_prio=Case(
                When(ecart__statut='ouvert', then=0),
                default=1, output_field=_IntField()
            ))\
            .order_by('_prio', '-date_commande', 'numero_commande')

        if show == 'non_integres':
            commandes_asten_qs = commandes_asten_qs.filter(ecart__statut='ouvert')

        # Paginer le queryset directement
        from django.core.paginator import Paginator as _Pag
        _per_page_asten = int(request.GET.get('per_page', 30))
        if _per_page_asten not in [30, 50, 100, 200]:
            _per_page_asten = 30
        _pag_asten = _Pag(commandes_asten_qs, _per_page_asten)
        _page_asten = _pag_asten.get_page(request.GET.get('page', 1))

        # Lookup Cyrus uniquement sur la page courante
        cyrus_lookup = {}
        page_cmds = list(_page_asten)
        if page_cmds:
            asten_keys = [(cmd.date_commande, cmd.numero_commande, cmd.code_magasin.code) for cmd in page_cmds]
            cyrus_commands_list = []
            for i in range(0, len(asten_keys), 50):
                batch = asten_keys[i:i+50]
                q_objects = Q()
                for date, numero, code in batch:
                    q_objects |= Q(date_commande=date, numero_commande=numero, code_magasin__code=code)
                cyrus_commands_list.extend(CommandeCyrus.objects.filter(q_objects).select_related('code_magasin'))
            for cyrus_cmd in cyrus_commands_list:
                key = (cyrus_cmd.date_commande, cyrus_cmd.numero_commande, cyrus_cmd.code_magasin.code)
                cyrus_lookup[key] = cyrus_cmd

        commandes_data = []
        for cmd_asten in page_cmds:
            key = (cmd_asten.date_commande, cmd_asten.numero_commande, cmd_asten.code_magasin.code)
            cmd_cyrus = cyrus_lookup.get(key)
            try:
                ecart = cmd_asten.ecart
            except Exception:
                ecart = None
            is_integre = False
            if ecart:
                if ecart.statut in ('resolu', 'ignore'):
                    is_integre = True
                elif ecart.statut == 'ouvert':
                    is_integre = cmd_cyrus is not None
            else:
                is_integre = cmd_cyrus is not None
            commandes_data.append({'asten': cmd_asten, 'cyrus': cmd_cyrus, 'integre': is_integre, 'ecart': ecart})

        # Stocker la page pour la pagination dans le contexte
        _dashboard_page_obj = _page_asten
        _dashboard_per_page = _per_page_asten
        titre_tableau = "Comparaison Asten vs Cyrus"
        
    elif type_donnees == 'commandes_gpv':
        # Récupérer les commandes GPV avec leurs statuts d'intégration
        # IMPORTANT: Seules les commandes avec statut "Transmise" doivent être dans Cyrus
        filtres_gpv = {}
        filtres_cyrus = {}
        if date_debut_parsed:
            filtres_gpv['date_creation__date__gte'] = date_debut_parsed
            filtres_cyrus['date_commande__gte'] = date_debut_parsed
        if date_fin_parsed:
            filtres_gpv['date_creation__date__lte'] = date_fin_parsed
            filtres_cyrus['date_commande__lte'] = date_fin_parsed
        if code_magasin:
            # Gérer la sélection multiple de magasins
            filtres_gpv['code_magasin__code__in'] = code_magasin
            filtres_cyrus['code_magasin__code__in'] = code_magasin
        
        # Filtrer uniquement les commandes "Transmise" pour les statistiques
        # (car seules celles-ci doivent être dans Cyrus)
        filtres_gpv_transmise = filtres_gpv.copy()
        filtres_gpv_transmise['statut__iexact'] = 'Transmise'
        
        # Calculer les statistiques avec les filtres appliqués
        # Total GPV "Transmise" = seules celles qui doivent être dans Cyrus
        total_gpv_transmise = CommandeGPV.objects.filter(**filtres_gpv_transmise).count()
        total_cyrus = CommandeCyrus.objects.filter(**filtres_cyrus).count()
        
        # Compter les écarts avec les filtres (seulement pour les "Transmise")
        filtres_ecarts = {}
        if date_debut_parsed:
            filtres_ecarts['commande_gpv__date_creation__date__gte'] = date_debut_parsed
        if date_fin_parsed:
            filtres_ecarts['commande_gpv__date_creation__date__lte'] = date_fin_parsed
        if code_magasin:
            filtres_ecarts['commande_gpv__code_magasin__code__in'] = code_magasin

        # Compter les écarts par statut
        total_ecarts_ouverts = EcartGPV.objects.filter(**filtres_ecarts).filter(statut='ouvert').count()
        total_ecarts_resolus = EcartGPV.objects.filter(**filtres_ecarts).filter(statut='resolu').count()
        total_ecarts_ignores = EcartGPV.objects.filter(**filtres_ecarts).filter(statut='ignore').count()
        total_ecarts_quantite_0 = EcartGPV.objects.filter(**filtres_ecarts).filter(statut='quantite_0').count()
        
        # Logique de calcul :
        # - Les écarts "ouverts" = commandes non intégrées
        # - Les écarts "résolus" = commandes considérées comme intégrées (même si pas encore dans Cyrus)
        # - Les écarts "ignorés" = commandes considérées comme intégrées
        # - Les écarts "quantite_0" = NE COMPTENT PAS dans les statistiques (exclus du total)
        # 
        # Total pour les statistiques = total_gpv_transmise - total_ecarts_quantite_0 (exclure les quantite_0)
        # Commandes intégrées = total_gpv_transmise - total_ecarts_ouverts - total_ecarts_quantite_0
        # (les écarts résolus et ignorés sont déjà comptés comme intégrés dans cette formule)
        
        # Exclure les commandes avec écart "quantite_0" du total affiché
        total_gpv_pour_stats = total_gpv_transmise - total_ecarts_quantite_0
        
        # Commandes intégrées = total - écarts ouverts - écarts quantite_0
        # (les écarts résolus et ignorés sont déjà dans le total, donc ils sont comptés comme intégrés)
        commandes_integres = total_gpv_transmise - total_ecarts_ouverts - total_ecarts_quantite_0
        commandes_non_integres = total_ecarts_ouverts
        
        # Calculer les taux basés sur le total sans les quantite_0
        taux_integration = round((commandes_integres / total_gpv_pour_stats * 100) if total_gpv_pour_stats > 0 else 0, 2)
        taux_non_integration = round((commandes_non_integres / total_gpv_pour_stats * 100) if total_gpv_pour_stats > 0 else 0, 2)
        
        # Normaliser les statistiques pour correspondre au template
        # Utiliser total_gpv_pour_stats pour exclure les quantite_0 du total affiché
        _magasins_avec_gpv, _magasins_sans_gpv = _magasins_commande_counts(
            'commandes_gpv', date_debut_parsed, date_fin_parsed
        )
        stats = {
            'total_source': total_gpv_pour_stats,  # Total sans les quantite_0
            'total_target': total_cyrus,
            'integres': commandes_integres,  # Seulement les "Transmise" intégrées
            'non_integres': commandes_non_integres,  # Calcul réel : total - intégrées
            'taux_integration': taux_integration,
            'taux_non_integration': taux_non_integration,
            'magasins_avec': _magasins_avec_gpv,
            'magasins_sans': _magasins_sans_gpv,
        }
        
        # Queryset GPV ordonné : non-intégrés (écart ouvert) d'abord
        commandes_gpv_qs = CommandeGPV.objects.filter(**filtres_gpv)\
            .select_related('code_magasin')\
            .prefetch_related(Prefetch('ecart', queryset=EcartGPV.objects.all()))\
            .exclude(ecart__statut='quantite_0')\
            .annotate(_prio=Case(
                When(ecart__statut='ouvert', then=0),
                default=1, output_field=_IntField()
            ))\
            .order_by('_prio', '-date_creation', 'numero_commande')

        if show == 'non_integres':
            commandes_gpv_qs = commandes_gpv_qs.filter(ecart__statut='ouvert')

        _per_page_gpv = int(request.GET.get('per_page', 30))
        if _per_page_gpv not in [30, 50, 100, 200]:
            _per_page_gpv = 30
        _pag_gpv = _Pag(commandes_gpv_qs, _per_page_gpv)
        _page_gpv = _pag_gpv.get_page(request.GET.get('page', 1))

        cyrus_lookup = {}
        cyrus_pair_lookup = set()
        page_gpv_cmds = list(_page_gpv)
        commandes_transmise = [cmd for cmd in page_gpv_cmds if (cmd.statut or '').strip().upper() in ('TRANSMISE', 'TRANSMIS')]
        if commandes_transmise:
            gpv_keys = [(cmd.date_creation, cmd.numero_commande, cmd.code_magasin.code) for cmd in commandes_transmise]
            gpv_pairs = list({(cmd.numero_commande, cmd.code_magasin.code) for cmd in commandes_transmise})
            cyrus_commands_list = []
            for i in range(0, len(gpv_keys), 50):
                batch = gpv_keys[i:i+50]
                q_objects = Q()
                for date, numero, code in batch:
                    q_objects |= Q(date_commande=date, numero_commande=numero, code_magasin__code=code)
                cyrus_commands_list.extend(CommandeCyrus.objects.filter(q_objects).select_related('code_magasin'))
            for cyrus_cmd in cyrus_commands_list:
                key = (cyrus_cmd.date_commande, cyrus_cmd.numero_commande, cyrus_cmd.code_magasin.code)
                cyrus_lookup[key] = cyrus_cmd
            for i in range(0, len(gpv_pairs), 50):
                batch_pairs = gpv_pairs[i:i+50]
                q_objects = Q()
                for numero, code in batch_pairs:
                    q_objects |= Q(numero_commande=numero, code_magasin__code=code)
                for cyrus_cmd in CommandeCyrus.objects.filter(q_objects).select_related('code_magasin'):
                    cyrus_pair_lookup.add((cyrus_cmd.numero_commande, cyrus_cmd.code_magasin.code))

        commandes_data = []
        for cmd_gpv in page_gpv_cmds:
            statut_gpv = (cmd_gpv.statut or '').strip().upper()
            doit_etre_dans_cyrus = statut_gpv in ('TRANSMISE', 'TRANSMIS')
            cmd_cyrus = None
            if doit_etre_dans_cyrus:
                key = (cmd_gpv.date_creation, cmd_gpv.numero_commande, cmd_gpv.code_magasin.code)
                cmd_cyrus = cyrus_lookup.get(key)
                if cmd_cyrus is None and (cmd_gpv.numero_commande, cmd_gpv.code_magasin.code) in cyrus_pair_lookup:
                    cmd_cyrus = True
            try:
                ecart = cmd_gpv.ecart if doit_etre_dans_cyrus else None
            except Exception:
                ecart = None
            if doit_etre_dans_cyrus:
                if ecart:
                    if ecart.statut in ('resolu', 'ignore'):
                        is_integre = True
                    else:
                        is_integre = cmd_cyrus is not None
                else:
                    is_integre = cmd_cyrus is not None
            else:
                is_integre = True
            commandes_data.append({'gpv': cmd_gpv, 'cyrus': cmd_cyrus, 'integre': is_integre, 'ecart': ecart, 'doit_etre_dans_cyrus': doit_etre_dans_cyrus})

        _dashboard_page_obj = _page_gpv
        _dashboard_per_page = _per_page_gpv
        titre_tableau = "Comparaison GPV vs Cyrus"
        
    elif type_donnees == 'commandes_legend':
        # Flux : Legend (exportée) → GPV → Cyrus
        # Stats basées sur EcartLegend (même source que la page écarts)
        filtres_legend = {}
        filtres_ecart_legend = {}
        if date_debut_parsed:
            filtres_legend['date_commande__gte'] = date_debut_parsed
            filtres_ecart_legend['commande_legend__date_commande__gte'] = date_debut_parsed
        if date_fin_parsed:
            filtres_legend['date_commande__lte'] = date_fin_parsed
            filtres_ecart_legend['commande_legend__date_commande__lte'] = date_fin_parsed

        total_legend_exportee = CommandeLegend.objects.filter(exportee=True, **filtres_legend).count()
        commandes_non_integres = EcartLegend.objects.filter(statut='ouvert', **filtres_ecart_legend).count()
        commandes_integres = total_legend_exportee - commandes_non_integres
        total_legend_pour_stats = total_legend_exportee
        taux_integration    = round(commandes_integres     / total_legend_pour_stats * 100, 2) if total_legend_pour_stats else 0
        taux_non_integration = round(commandes_non_integres / total_legend_pour_stats * 100, 2) if total_legend_pour_stats else 0

        _depots_avec_legend, _ = _magasins_commande_counts(
            'commandes_legend', date_debut_parsed, date_fin_parsed
        )
        stats = {
            'total_source': total_legend_pour_stats,
            'total_target': CommandeGPV.objects.count(),
            'integres': commandes_integres,
            'non_integres': commandes_non_integres,
            'taux_integration': taux_integration,
            'taux_non_integration': taux_non_integration,
            'depots_avec': _depots_avec_legend,
        }

        def normalize_numero(numero):
            if not numero:
                return ''
            digits = ''.join(ch for ch in str(numero).strip() if ch.isdigit())
            return digits.lstrip('0') or '0' if digits else str(numero).strip()

        # Queryset Legend ordonné : non-intégrés (écart ouvert) d'abord
        commandes_legend_qs = CommandeLegend.objects.filter(**filtres_legend)\
            .prefetch_related(Prefetch('ecart', queryset=EcartLegend.objects.all()))\
            .exclude(ecart__statut='quantite_0')\
            .annotate(_prio=Case(
                When(ecart__statut='ouvert', then=0),
                default=1, output_field=_IntField()
            ))\
            .order_by('_prio', '-date_commande', 'numero_commande')

        if show == 'non_integres':
            commandes_legend_qs = commandes_legend_qs.filter(ecart__statut='ouvert')

        _per_page_legend = int(request.GET.get('per_page', 30))
        if _per_page_legend not in [30, 50, 100, 200]:
            _per_page_legend = 30
        _pag_legend = _Pag(commandes_legend_qs, _per_page_legend)
        _page_legend = _pag_legend.get_page(request.GET.get('page', 1))

        # Lookup GPV uniquement sur les numéros de la page courante
        # Flux : Legend (exportée) → GPV → Cyrus
        gpv_numero_lookup = set()
        page_legend_cmds = list(_page_legend)
        if page_legend_cmds:
            numeros_page = [normalize_numero(cmd.numero_commande) for cmd in page_legend_cmds]
            for gpv_num in CommandeGPV.objects.filter(
                numero_commande__in=numeros_page
            ).values_list('numero_commande', flat=True):
                gpv_numero_lookup.add(normalize_numero(gpv_num))

        commandes_data = []
        for cmd_legend in page_legend_cmds:
            numero_normalise = normalize_numero(cmd_legend.numero_commande)
            gpv_present = numero_normalise in gpv_numero_lookup
            try:
                ecart = cmd_legend.ecart
            except Exception:
                ecart = None
            integre = True
            etape_blocage = None
            if cmd_legend.exportee:
                if ecart and ecart.statut in ('resolu', 'ignore'):
                    integre = True
                elif not gpv_present:
                    integre = False
                    etape_blocage = "Absente dans GPV"
            commandes_data.append({
                'legend': cmd_legend,
                'cyrus_present': gpv_present,  # conserve le nom pour le template
                'integre': integre,
                'etape_blocage': etape_blocage,
                'ecart': ecart,
            })

        _dashboard_page_obj = _page_legend
        _dashboard_per_page = _per_page_legend
        titre_tableau = "Comparaison Legend vs GPV"
        
    elif type_donnees == 'factures':
        sage_error = None
        try:
            if FactureSage.objects.count() == 0:
                scanner_factures_sage()
        except Exception as e:
            sage_error = f"Erreur scan Facture Sage: {e}"

        factures_qs = FactureSage.objects.all()
        prefixes = get_factures_sage_prefixes()
        if prefixes != ['']:
            prefix_filter = Q()
            for prefix in prefixes:
                prefix_filter |= Q(nom_fichier__startswith=prefix)
            factures_qs = factures_qs.filter(prefix_filter)
        if date_debut_parsed:
            factures_qs = factures_qs.filter(date_depot__gte=date_debut_parsed)
        if date_fin_parsed:
            factures_qs = factures_qs.filter(date_depot__lte=date_fin_parsed)

        sage_files = factures_qs.order_by('-date_depot', '-date_modif', 'nom_fichier')
        total_files = factures_qs.count()
        total_lines = factures_qs.aggregate(total=Sum('nombre_lignes'))['total'] or 0

        depots = {
            item['date_depot']: item['count']
            for item in factures_qs.values('date_depot').annotate(count=Count('id'))
        }

        if date_debut_parsed and date_fin_parsed:
            start_date = date_debut_parsed
            end_date = date_fin_parsed
        elif date_debut_parsed and not date_fin_parsed:
            start_date = date_debut_parsed
            end_date = date_debut_parsed
        elif date_fin_parsed and not date_debut_parsed:
            start_date = date_fin_parsed
            end_date = date_fin_parsed
        else:
            if depots:
                start_date = min(depots.keys())
                end_date = max(depots.keys())
            else:
                start_date = None
                end_date = None

        sage_days = []
        expected_days = 0
        days_with_depot = 0
        days_without_depot = 0
        if start_date and end_date:
            current = start_date
            while current <= end_date:
                attendu = current.weekday() in {1, 2, 3, 4, 5}  # Mardi à samedi
                count = depots.get(current, 0)
                has_files = count > 0
                if attendu:
                    expected_days += 1
                    if has_files:
                        days_with_depot += 1
                    else:
                        days_without_depot += 1
                sage_days.append({
                    'date': current,
                    'count': count,
                    'attendu': attendu,
                    'has_files': has_files,
                })
                current += timedelta(days=1)

        taux_integration = round((days_with_depot / expected_days * 100) if expected_days > 0 else 0, 2)
        taux_non_integration = round((days_without_depot / expected_days * 100) if expected_days > 0 else 0, 2)

        stats = {
            'total_source': total_files,
            'total_target': total_lines,
            'integres': days_with_depot,
            'non_integres': days_without_depot,
            'taux_integration': taux_integration,
            'taux_non_integration': taux_non_integration,
        }
        titre_tableau = "Fichiers Facture Sage"
        
    elif type_donnees == 'factures_backup':
        from django.db import connection as _conn
        from core.models import Magasin as _Magasin

        backup_error = None
        # Par défaut, cette vue ne montre que les magasins "Full Asten"
        # (seuls comparables de façon fiable) : désactivable via full_asten=0.
        filtre_full_asten = request.GET.get('full_asten', '1') != '0'
        filtre_statut     = request.GET.get('statut_fv', 'non_integre')
        full_asten_codes  = list(_Magasin.objects.filter(full_asten=True).values_list('code', flat=True))

        try:
            from imports.services import get_factures_stats_sql
            fv_sql = get_factures_stats_sql()
        except Exception:
            fv_sql = {}

        # ── Conditions WHERE communes ──────────────────────────────────────
        _where = ["m.statut_effectif != 'ignore'", "COALESCE(fa.exclure_factures, false) = false"]
        _params = []
        if filtre_full_asten and full_asten_codes:
            _where.append("m.cidc = ANY(%s)")
            _params.append(full_asten_codes)
        if code_magasin:
            _where.append("m.cidc = ANY(%s)")
            _params.append(list(code_magasin))
        if date_debut_parsed:
            _where.append("m.dfac_date >= %s")
            _params.append(date_debut_parsed)
        if date_fin_parsed:
            _where.append("m.dfac_date <= %s")
            _params.append(date_fin_parsed)
        _where_sql = "WHERE " + " AND ".join(_where)

        backup_files = None

        try:
            with _conn.cursor() as _cur:
                # ── Agrégats globaux (1 requête) ───────────────────────────
                _cur.execute(f"""
                    SELECT
                        COUNT(*)                                                          AS nb_tot,
                        SUM(CASE WHEN m.statut_effectif = 'integre'       THEN 1 ELSE 0 END) AS nb_int,
                        SUM(CASE WHEN m.statut_effectif = 'integre_vide'  THEN 1 ELSE 0 END) AS nb_vide,
                        SUM(CASE WHEN m.statut_effectif = 'non_integre'   THEN 1 ELSE 0 END) AS nb_eca,
                        SUM(CASE WHEN m.statut_effectif = 'non_full_asten' THEN 1 ELSE 0 END) AS nb_nfa
                    FROM mv_factures_joined m
                    LEFT JOIN core_magasin fa ON fa.code = m.cidc
                    {_where_sql}
                """, _params)
                _r = _cur.fetchone()
                nb_tot, nb_int, nb_vide, nb_eca, nb_nfa = (int(v or 0) for v in _r)

                # ── Stats par magasin (1 requête) ──────────────────────────
                _cur.execute(f"""
                    SELECT
                        m.cidc,
                        COALESCE(fa.full_asten, false)                                    AS full_asten,
                        COUNT(*)                                                          AS total,
                        SUM(CASE WHEN m.statut_effectif = 'integre'        THEN 1 ELSE 0 END) AS integrees,
                        SUM(CASE WHEN m.statut_effectif = 'integre_vide'   THEN 1 ELSE 0 END) AS integrees_vide,
                        SUM(CASE WHEN m.statut_effectif = 'non_integre'    THEN 1 ELSE 0 END) AS ecarts,
                        SUM(CASE WHEN m.statut_effectif = 'non_full_asten' THEN 1 ELSE 0 END) AS non_full_asten,
                        SUM(CASE WHEN m.has_ecart_valo                     THEN 1 ELSE 0 END) AS ecarts_valo
                    FROM mv_factures_joined m
                    LEFT JOIN core_magasin fa ON fa.code = m.cidc
                    {_where_sql}
                    GROUP BY m.cidc, fa.full_asten
                    ORDER BY m.cidc
                """, _params)
                stats_par_magasin = {
                    row[0]: {
                        'full_asten': bool(row[1]),
                        'total': int(row[2] or 0),
                        'integrees': int(row[3] or 0),
                        'integrees_vide': int(row[4] or 0),
                        'ecarts': int(row[5] or 0),
                        'non_full_asten': int(row[6] or 0),
                        'ecarts_valo': int(row[7] or 0),
                    }
                    for row in _cur.fetchall()
                }

                # ── Filtre statut pour le tableau (LIMIT/OFFSET) ───────────
                _statut_where = _where_sql
                _statut_params = list(_params)
                if filtre_statut == 'integre':
                    _statut_where += " AND m.statut_effectif = 'integre'"
                elif filtre_statut == 'integre_vide':
                    _statut_where += " AND m.statut_effectif = 'integre_vide'"
                elif filtre_statut == 'non_integre':
                    _statut_where += " AND m.statut_effectif = 'non_integre'"
                elif filtre_statut == 'ecart_valo':
                    _statut_where += " AND m.has_ecart_valo = true"

                _cur.execute(f"SELECT COUNT(*) FROM mv_factures_joined m LEFT JOIN core_magasin fa ON fa.code = m.cidc {_statut_where}", _statut_params)
                _total_filtre = _cur.fetchone()[0]

                _dpp = _dashboard_per_page
                _pnum = max(1, int(request.GET.get('page', 1)))
                _npages = max(1, (_total_filtre + _dpp - 1) // _dpp)
                _pnum = min(_pnum, _npages)
                _offset = (_pnum - 1) * _dpp

                _cur.execute(f"""
                    SELECT
                        m.cle_facture, m.nfac, m.nsee, m.dfac_str, m.dfac_date,
                        m.cidc, m.pfth_total AS pfth_cyrus, m.valo_ttc AS valo_asten,
                        m.qt_asten, m.nb_articles, m.ecart_valo, m.has_ecart_valo,
                        m.statut_effectif, m.statut_manuel, m.integree AS integree_csv
                    FROM mv_factures_joined m
                    LEFT JOIN core_magasin fa ON fa.code = m.cidc
                    {_statut_where}
                    ORDER BY
                        CASE m.statut_effectif
                            WHEN 'non_integre'    THEN 0
                            WHEN 'non_full_asten' THEN 1
                            WHEN 'integre_vide'   THEN 2
                            ELSE 3
                        END,
                        m.dfac_date DESC
                    LIMIT %s OFFSET %s
                """, _statut_params + [_dpp, _offset])
                _cols = [d[0] for d in _cur.description]
                _joined_page = [dict(zip(_cols, row)) for row in _cur.fetchall()]

        except Exception as _e:
            backup_error = f"Erreur lecture vue matérialisée : {_e}"
            nb_tot = nb_int = nb_vide = nb_eca = nb_nfa = 0
            stats_par_magasin = {}
            _joined_page = []
            _total_filtre = 0
            _pnum = 1
            _npages = 1

        taux = round((nb_int + nb_vide) / nb_tot * 100, 1) if nb_tot else 0
        stats = {
            'total_source':         nb_tot,
            'total_target':         nb_tot,
            'integres':             nb_int,
            'integres_vide':        nb_vide,
            'non_integres':         nb_eca,
            'taux_integration':     taux,
            'taux_non_integration': round(100 - taux, 1) if nb_tot else 0,
            'par_magasin':          stats_par_magasin,
        }

        # Paginator-like object pour compatibilité template
        from django.core.paginator import Page, Paginator as _Pag
        _dummy_pag = _Pag(_joined_page, _dpp)
        _dashboard_page_obj = _dummy_pag.page(1)
        # On remplace object_list par les vraies données de la page
        _dashboard_page_obj.object_list     = _joined_page
        _dashboard_page_obj.number          = _pnum
        _dashboard_page_obj.paginator.count = _total_filtre
        _dashboard_page_obj.paginator.num_pages = _npages

        titre_tableau = "Factures Backup (Cyrus)"
        
    elif type_donnees == 'br':
        # BR ASTEN (statut IC fourni dans le fichier)
        from django.core.cache import cache as _cache
        from django.db.models import Count as _Count

        filtres_br_global = {}
        if code_magasin:
            filtres_br_global['code_magasin__code__in'] = code_magasin
        if date_debut_parsed:
            filtres_br_global['date_br__gte'] = date_debut_parsed
        if date_fin_parsed:
            filtres_br_global['date_br__lte'] = date_fin_parsed

        _cache_key = 'br_stats_' + '_'.join(sorted(str(v) for v in filtres_br_global.values()))
        _br_stats = _cache.get(_cache_key)
        if _br_stats is None:
            _q0 = (
                Q(statut_ic__icontains='Quantité 0') |
                Q(statut_ic__icontains='quantite_0') |
                Q(statut_ic__icontains='Quantite 0')
            )
            _agg = (
                BRAsten.objects.filter(**filtres_br_global)
                .filter(code_magasin__magasin_br=True)
                .aggregate(
                    total=_Count('id'),
                    quantite_0=_Count('id', filter=_q0),
                    trouvees=_Count('id', filter=Q(ic_integre=True) & ~_q0),
                    non_trouvees=_Count('id', filter=Q(ic_integre=False) & ~_q0),
                )
            )
            _br_stats = _agg
            _cache.set(_cache_key, _br_stats, 60)  # 1 min

        total_asten_pour_stats_global = _br_stats['total'] - _br_stats['quantite_0']
        br_trouvees_count_global = _br_stats['trouvees']
        br_non_trouvees_count_global = _br_stats['non_trouvees']
        taux_integration_global = round((br_trouvees_count_global / total_asten_pour_stats_global * 100) if total_asten_pour_stats_global > 0 else 0, 2)
        taux_non_integration_global = round((br_non_trouvees_count_global / total_asten_pour_stats_global * 100) if total_asten_pour_stats_global > 0 else 0, 2)

        stats = {
            'total_source': total_asten_pour_stats_global,
            'total_target': br_trouvees_count_global,
            'integres': br_trouvees_count_global,
            'non_integres': br_non_trouvees_count_global,
            'trouvees': br_trouvees_count_global,
            'non_trouvees': br_non_trouvees_count_global,
            'taux_integration': taux_integration_global,
            'taux_non_integration': taux_non_integration_global,
        }

        # Pour les tableaux : non intégrés toujours en premier (sans filtre de période),
        # intégrés selon la période sélectionnée.
        filtres_br_base = {}
        if code_magasin:
            filtres_br_base['code_magasin__code__in'] = code_magasin

        filtres_br_date = dict(filtres_br_base)
        if date_debut_parsed:
            filtres_br_date['date_br__gte'] = date_debut_parsed
        if date_fin_parsed:
            filtres_br_date['date_br__lte'] = date_fin_parsed

        statut_ic = request.GET.get('statut_ic')
        exclude_quantite_0 = (
            Q(statut_ic__icontains='Quantité 0') |
            Q(statut_ic__icontains='quantite_0') |
            Q(statut_ic__icontains='Quantite 0')
        )

        _per_page_br = int(request.GET.get('per_page', 30))
        if _per_page_br not in [30, 50, 100, 200]:
            _per_page_br = 30

        if statut_ic == 'integre':
            br_non_trouvees_qs = BRAsten.objects.none()
            br_trouvees_qs = BRAsten.objects.filter(ic_integre=True, **filtres_br_date).exclude(exclude_quantite_0).select_related('code_magasin').order_by('-date_br', 'numero_br')
        elif statut_ic == 'non_integre':
            br_trouvees_qs = BRAsten.objects.none()
            br_non_trouvees_qs = BRAsten.objects.filter(ic_integre=False, **filtres_br_date).exclude(exclude_quantite_0).select_related('code_magasin').order_by('-date_br', 'numero_br')
        else:
            br_non_trouvees_qs = BRAsten.objects.filter(ic_integre=False, **filtres_br_base).exclude(exclude_quantite_0).select_related('code_magasin').order_by('-date_br', 'numero_br')
            br_trouvees_qs = BRAsten.objects.filter(ic_integre=True, **filtres_br_date).exclude(exclude_quantite_0).select_related('code_magasin').order_by('-date_br', 'numero_br')

        br_non_trouvees = _Pag(br_non_trouvees_qs, _per_page_br).get_page(request.GET.get('page', 1))
        br_trouvees = _Pag(br_trouvees_qs, _per_page_br).get_page(request.GET.get('page', 1))
        _dashboard_page_obj = br_non_trouvees
        _dashboard_per_page = _per_page_br
        commandes_data = []
        titre_tableau = "BR ASTEN (Statut IC)"
    
    elif type_donnees == 'article_commandable':
        # Lecture depuis le cache pre-calculé
        from django.core.cache import cache as _cache
        _rapports_ac = _cache.get('conformite_rapports_ac')
        if _rapports_ac is None:
            from entree_journal.signals import _precalculer_cache
            _precalculer_cache()
            _rapports_ac = _cache.get('conformite_rapports_ac') or []
        # Filtre magasin si demandé
        if code_magasin:
            _rapports_ac = [r for r in _rapports_ac if r['magasin'] in code_magasin]
        _articles_ac_rows = []
        commandes_data = []
        _dashboard_page_obj = None
        _dashboard_per_page = 30
        titre_tableau = "Articles Commandables — Conformité"

    # ── Évolution journalière (dashboard) ────────────────────────────────
    # 4 requêtes GROUP BY par chargement de page, sans cache contrairement aux
    # autres sections de cette vue (ex. _ck_asten_acc) — mis en cache 60s par
    # plage de dates, même pattern que le reste de la vue.
    try:
        evo_fin   = date_fin_parsed   or timezone.now().date()
        evo_debut = date_debut_parsed or (evo_fin - timedelta(days=13))
        if (evo_fin - evo_debut).days > 29:
            evo_debut = evo_fin - timedelta(days=29)

        _ck_evo = 'dashboard_evolution_' + str(evo_debut) + '_' + str(evo_fin)
        evolution_journaliere = _dash_cache.get(_ck_evo)
        if evolution_journaliere is None:
            dates_evo  = [evo_debut + timedelta(days=i) for i in range((evo_fin - evo_debut).days + 1)]
            labels_evo = [d.strftime('%d/%m') for d in dates_evo]

            asten_d  = {i['date_commande']: i['count'] for i in CommandeAsten.objects.filter(date_commande__gte=evo_debut, date_commande__lte=evo_fin).values('date_commande').annotate(count=Count('id'))}
            gpv_d    = {i['date_creation__date']: i['count'] for i in CommandeGPV.objects.filter(date_creation__date__gte=evo_debut, date_creation__date__lte=evo_fin).values('date_creation__date').annotate(count=Count('id'))}
            legend_d = {i['date_commande']: i['count'] for i in CommandeLegend.objects.filter(date_commande__gte=evo_debut, date_commande__lte=evo_fin).values('date_commande').annotate(count=Count('id'))}
            br_d     = {i['date_br']: i['count'] for i in BRAsten.objects.filter(date_br__gte=evo_debut, date_br__lte=evo_fin).values('date_br').annotate(count=Count('id'))}

            evolution_journaliere = {
                'labels': labels_evo,
                'asten':  [asten_d.get(d, 0)  for d in dates_evo],
                'gpv':    [gpv_d.get(d, 0)    for d in dates_evo],
                'legend': [legend_d.get(d, 0) for d in dates_evo],
                'br':     [br_d.get(d, 0)     for d in dates_evo],
            }
            _dash_cache.set(_ck_evo, evolution_journaliere, 60)
    except Exception:
        evolution_journaliere = {'labels': [], 'asten': [], 'gpv': [], 'legend': [], 'br': []}

    context = {
        'stats': stats,
        'evolution_journaliere': evolution_journaliere,
        'commandes': commandes_data,
        'page_obj': _dashboard_page_obj,
        'per_page': _dashboard_per_page,
        'per_page_options': [30, 50, 100, 200],
        'br_trouvees': br_trouvees if type_donnees == 'br' else None,
        'br_non_trouvees': br_non_trouvees if type_donnees == 'br' else None,
        'sage_files': sage_files if type_donnees == 'factures' else None,
        'sage_days': sage_days if type_donnees == 'factures' else None,
        'sage_error': sage_error if type_donnees == 'factures' else None,
        'backup_files': backup_files if type_donnees == 'factures_backup' else None,
        'backup_error': backup_error if type_donnees == 'factures_backup' else None,
        'backup_stats_magasin_json': __import__('json').dumps(locals().get('stats_par_magasin', {})) if type_donnees == 'factures_backup' else '{}',
        'backup_top10_json': __import__('json').dumps(
            [{'cidc': c, **s} for c, s in locals().get('fv_sql', {}).get('top10_ecarts', [])]
            if type_donnees == 'factures_backup' else []
        ) if type_donnees == 'factures_backup' else '[]',
        'backup_semaines_json': __import__('json').dumps({
            'courante': locals().get('fv_sql', {}).get('semaine_courante', {}),
            'precedente': locals().get('fv_sql', {}).get('semaine_precedente', {}),
        }) if type_donnees == 'factures_backup' else '{}',
        'full_asten_codes': sorted(locals().get('full_asten_codes', [])),
        'rapports_ac': locals().get('_rapports_ac', []) if type_donnees == 'article_commandable' else [],
        'articles_ac_rows': locals().get('_articles_ac_rows', []) if type_donnees == 'article_commandable' else [],
        'magasins': magasins,
        'type_donnees': type_donnees,
        'titre_tableau': titre_tableau,
        'stats_label_source': 'Asten' if type_donnees in ['commandes_asten', 'br'] else 'Source',
        'stats_label_target': 'IC' if type_donnees == 'br' else 'Cyrus',
        'filtres': {
            'date_debut': date_debut or '',
            'date_fin': date_fin or '',
            'magasin': code_magasin if code_magasin else [],
            'type_donnees': type_donnees,
            'statut_ic': statut_ic if type_donnees == 'br' else '',
            'theme_promo': theme_promo_dash if type_donnees == 'commandes_asten' else '',
            'full_asten': (request.GET.get('full_asten', '1') != '0') and type_donnees == 'factures_backup',
            'statut_fv': request.GET.get('statut_fv', ''),
        },
        'periode': periode,
        'show': show,
        'semaine_comparison': _get_semaine_comparison(request.GET.get('periode_cmp', 'semaine')),
        'periode_cmp': request.GET.get('periode_cmp', 'semaine'),
        'top5': _get_top5_magasins(debut=date_debut_parsed, fin=date_fin_parsed, n=request.GET.get('top_n', 5), source=type_donnees) if type_donnees not in ('factures', 'factures_backup', 'version') else None,
        'top_url_base': f"?type_donnees={request.GET.get('type_donnees','commandes_asten')}&periode={periode}&date_debut={date_debut or ''}&date_fin={date_fin or ''}",
        'qs_sans_page': '&'.join(f"{k}={v}" for k, v in request.GET.items() if k != 'page'),
    }

    # Widget / données Version Asten
    from datetime import date as _date_cls, timedelta as _td
    _today_v = _date_cls.today()

    # ── Conformité articles commandables — depuis cache (pre-calculé) ────────
    try:
        from django.core.cache import cache as _cache
        _conf_stats = _cache.get('conformite_stats')
        if _conf_stats is None:
            # Cache froid : calcul synchrone unique puis mise en cache
            from entree_journal.signals import _precalculer_cache
            _precalculer_cache()
            _conf_stats = _cache.get('conformite_stats')
        context['conformite_stats'] = _conf_stats
    except Exception:
        context['conformite_stats'] = None

    if type_donnees == 'version':
        context['today'] = _today_v
        context['yesterday'] = _today_v - _td(days=1)
        context['week_ago'] = _today_v - _td(days=6)
        context['month_ago'] = _today_v - _td(days=29)

        # ── Backup (SMB) – indépendant du RPOS ───────────────────────────────
        # Une version n'est générée qu'une fois par nuit (23h) : le filtre de
        # période jour-par-jour de la page n'a pas de sens ici (il n'y a par
        # exemple jamais de version du jour même tant que 23h n'est pas passé).
        # On ignore donc le filtre de période pour ce widget et on affiche
        # toujours les 30 derniers jours.
        try:
            from imports.services import get_versions_asten
            va_data = get_versions_asten(filtre_jours=30)
            context['version_asten_data'] = va_data
            context['version_asten_widget'] = va_data['versions'][0] if va_data.get('versions') else None
            context['version_asten_disponible'] = va_data.get('disponible', False)
        except Exception:
            context['version_asten_widget'] = None
            context['version_asten_disponible'] = False
            context['version_asten_data'] = None

        # ── Intégration RPOS (base de données) – toujours chargé ─────────────
        # Cherche la nuit la plus récente avec données :
        # - dans la plage [date_debut, date_fin] si un filtre est actif
        # - sinon depuis aujourd'hui en remontant (max 4 jours)
        try:
            from entree_journal.services import get_integration_asten
            ia_data  = None
            _start   = date_fin_parsed or _today_v
            _stop    = date_debut_parsed  # None = pas de limite basse
            _max_days = (_start - _stop).days + 1 if _stop else 4
            _max_days = min(_max_days, 60)   # sécurité : ne pas boucler à l'infini
            for _delta in range(_max_days):
                _candidate = _start - _td(days=_delta)
                if _stop and _candidate < _stop:
                    break
                _result = get_integration_asten(run_date=_candidate)
                if _result.get('nb_entrees_total', 0) >= 200:
                    ia_data = _result
                    break
            if ia_data is None:
                ia_data = get_integration_asten(run_date=_start)
            context['integration_asten_data'] = ia_data
            # Calcul rapide stats par type pour le dashboard
            from entree_journal.services import TYPES_OBLIGATOIRES
            _ia_stats_type = {}
            for _tk in TYPES_OBLIGATOIRES:
                _ia_stats_type[_tk] = {'label': TYPES_OBLIGATOIRES[_tk], 'nb_ok': 0, 'nb_ok_erreurs': 0, 'nb_absent': 0, 'nb_total_errors': 0, 'shops_erreurs': []}
            for _pos in ia_data.get('pos', {}).values():
                for _shop_ref, _shop in _pos.get('shops', {}).items():
                    for _tk in TYPES_OBLIGATOIRES:
                        _t = _shop.get('types', {}).get(_tk, {})
                        _nb_err = _t.get('nb_erreurs', 0)
                        if _t.get('integre') and _nb_err == 0:
                            _ia_stats_type[_tk]['nb_ok'] += 1
                        elif _t.get('integre') and _nb_err > 0:
                            _ia_stats_type[_tk]['nb_ok_erreurs'] += 1
                            _ia_stats_type[_tk]['shops_erreurs'].append({'shop_ref': _shop_ref, 'nb_erreurs': _nb_err})
                        else:
                            _ia_stats_type[_tk]['nb_absent'] += 1
                        _ia_stats_type[_tk]['nb_total_errors'] += _nb_err
            # Inclure aussi les erreurs des types optionnels (supplier_pre_order) + extra (delivery...)
            _ia_nb_extra_erreurs = sum(
                1
                for _pos in ia_data.get('pos', {}).values()
                for _shop in _pos.get('shops', {}).values()
                if _shop.get('nb_erreurs_articles', 0) > sum(
                    _shop.get('types', {}).get(_tk, {}).get('nb_erreurs', 0)
                    for _tk in TYPES_OBLIGATOIRES
                )
            )
            context['ia_stats_type'] = _ia_stats_type
            context['ia_nb_fichiers_ok']      = sum(v['nb_ok']          for v in _ia_stats_type.values())
            context['ia_nb_fichiers_erreurs'] = sum(v['nb_ok_erreurs']  for v in _ia_stats_type.values()) + _ia_nb_extra_erreurs
            context['ia_nb_fichiers_absents'] = sum(v['nb_absent']      for v in _ia_stats_type.values())
        except Exception as _e:
            context['integration_asten_data'] = None
            context['integration_asten_error'] = str(_e)

        # ── Points fidélité — dernier rapport ────────────────────────────────
        try:
            from entree_journal.views import get_dernier_rapport
            context['points_fidelite_data'] = get_dernier_rapport()
        except Exception:
            context['points_fidelite_data'] = None

    else:
        try:
            from imports.services import get_versions_asten
            va_data = get_versions_asten(filtre_jours=7)
            context['version_asten_data'] = None
            if va_data['disponible'] and va_data['versions']:
                context['version_asten_widget'] = va_data['versions'][0]
                context['version_asten_disponible'] = True
            else:
                context['version_asten_widget'] = None
                context['version_asten_disponible'] = va_data.get('disponible', False)
        except Exception:
            context['version_asten_widget'] = None
            context['version_asten_disponible'] = False
            context['version_asten_data'] = None

    return render(request, 'dashboard/dashboard.html', context)


def accueil(request):
    """Vue d'accueil affichant toutes les statistiques en un coup d'œil"""
    from django.db.models import Q, Exists, OuterRef
    from datetime import datetime, timedelta
    from django.utils import timezone
    from django.core.cache import cache as _cache

    # Gérer les filtres de période
    periode = request.GET.get('periode', 'aujourdhui')
    date_debut = None
    date_fin = None
    
    if periode == 'aujourdhui':
        date_debut = timezone.now().date()
        date_fin = timezone.now().date()
    elif periode == 'hier':
        date_debut = timezone.now().date() - timedelta(days=1)
        date_fin = timezone.now().date() - timedelta(days=1)
    elif periode == 'semaine':
        date_fin = timezone.now().date()
        date_debut = date_fin - timedelta(days=7)
    elif periode == 'mois':
        date_fin = timezone.now().date()
        date_debut = date_fin - timedelta(days=30)
    elif periode == '3mois':
        date_fin = timezone.now().date()
        date_debut = date_fin - timedelta(days=90)
    elif periode == 'annee':
        date_fin = timezone.now().date()
        date_debut = date_fin.replace(month=1, day=1)  # 1er janvier de l'année en cours
    elif periode == 'personnalise':
        date_debut_str = request.GET.get('date_debut', '')
        date_fin_str = request.GET.get('date_fin', '')
        if date_debut_str:
            try:
                date_debut = parse_date(date_debut_str)
            except:
                date_debut = None
        if date_fin_str:
            try:
                date_fin = parse_date(date_fin_str)
            except:
                date_fin = None
    
    # Chaque bloc de stats ci-dessous est caché 60s par clé (date_debut, date_fin) :
    # assez court pour refléter un import récent sans recompter sur chaque
    # chargement de la page d'accueil.

    # Calculer les statistiques pour chaque type de données
    stats_asten = {}
    stats_gpv = {}
    stats_legend = {}
    stats_br = {}
    stats_factures = {}

    # ASTEN — basé sur EcartCommande (même source que dashboard et page écarts)
    try:
        from ecarts.models import EcartCommande as _EcartCommande, EcartGPV as _EcartGPV
        filtres_asten = {}
        filtres_ecart_asten = {}
        if date_debut:
            filtres_asten['date_commande__gte'] = date_debut
            filtres_ecart_asten['commande_asten__date_commande__gte'] = date_debut
        if date_fin:
            filtres_asten['date_commande__lte'] = date_fin
            filtres_ecart_asten['commande_asten__date_commande__lte'] = date_fin

        _ck_asten_acc = 'accueil_asten_' + str(date_debut) + '_' + str(date_fin)
        _asten_acc_counts = _cache.get(_ck_asten_acc)
        if _asten_acc_counts is None:
            total_asten = CommandeAsten.objects.filter(**filtres_asten).count()
            commandes_non_integres_asten = _EcartCommande.objects.filter(statut='ouvert', **filtres_ecart_asten).count()
            # Les commandes "Validation automatique" ne remontent jamais dans
            # Cyrus : à exclure du total et des non-intégrées (pas un oubli).
            commandes_auto_asten = _EcartCommande.objects.filter(
                statut='ouvert', commande_asten__validee_par='Validation automatique', **filtres_ecart_asten
            ).count()
            commandes_non_integres_asten -= commandes_auto_asten
            total_asten -= commandes_auto_asten
            _asten_acc_counts = (total_asten, commandes_non_integres_asten)
            _cache.set(_ck_asten_acc, _asten_acc_counts, 60)
        total_asten, commandes_non_integres_asten = _asten_acc_counts
        commandes_integres_asten = total_asten - commandes_non_integres_asten
        taux_integration_asten     = round(commandes_integres_asten  / total_asten * 100, 2) if total_asten else 0
        taux_non_integration_asten = round(commandes_non_integres_asten / total_asten * 100, 2) if total_asten else 0
        stats_asten = {
            'total': total_asten,
            'integres': commandes_integres_asten,
            'non_integres': commandes_non_integres_asten,
            'taux_integration': taux_integration_asten,
            'taux_non_integration': taux_non_integration_asten,
        }
    except:
        stats_asten = {'total': 0, 'integres': 0, 'non_integres': 0, 'taux_integration': 0, 'taux_non_integration': 0}

    # GPV — basé sur EcartGPV (même source que dashboard et page écarts)
    try:
        from ecarts.models import EcartGPV as _EcartGPV
        filtres_gpv = {}
        filtres_ecart_gpv = {}
        if date_debut:
            filtres_gpv['date_creation__date__gte'] = date_debut
            filtres_ecart_gpv['commande_gpv__date_creation__date__gte'] = date_debut
        if date_fin:
            filtres_gpv['date_creation__date__lte'] = date_fin
            filtres_ecart_gpv['commande_gpv__date_creation__date__lte'] = date_fin

        _ck_gpv_acc = 'accueil_gpv_' + str(date_debut) + '_' + str(date_fin)
        _gpv_acc_counts = _cache.get(_ck_gpv_acc)
        if _gpv_acc_counts is None:
            total_gpv_transmise = CommandeGPV.objects.filter(
                statut__iregex=r'^transmis[e]?$', **filtres_gpv
            ).count()
            commandes_non_integres_gpv = _EcartGPV.objects.filter(statut='ouvert', **filtres_ecart_gpv).count()
            _gpv_acc_counts = (total_gpv_transmise, commandes_non_integres_gpv)
            _cache.set(_ck_gpv_acc, _gpv_acc_counts, 60)
        total_gpv_transmise, commandes_non_integres_gpv = _gpv_acc_counts
        commandes_integres_gpv = total_gpv_transmise - commandes_non_integres_gpv
        taux_integration_gpv     = round(commandes_integres_gpv     / total_gpv_transmise * 100, 2) if total_gpv_transmise else 0
        taux_non_integration_gpv = round(commandes_non_integres_gpv / total_gpv_transmise * 100, 2) if total_gpv_transmise else 0
        stats_gpv = {
            'total': total_gpv_transmise,
            'integres': commandes_integres_gpv,
            'non_integres': commandes_non_integres_gpv,
            'taux_integration': taux_integration_gpv,
            'taux_non_integration': taux_non_integration_gpv,
        }
    except:
        stats_gpv = {'total': 0, 'integres': 0, 'non_integres': 0, 'taux_integration': 0, 'taux_non_integration': 0}

    # LEGEND — basé sur EcartLegend (même source que dashboard et page écarts)
    try:
        filtres_leg = {}
        filtres_ecart_leg = {}
        if date_debut:
            filtres_leg['date_commande__gte'] = date_debut
            filtres_ecart_leg['commande_legend__date_commande__gte'] = date_debut
        if date_fin:
            filtres_leg['date_commande__lte'] = date_fin
            filtres_ecart_leg['commande_legend__date_commande__lte'] = date_fin

        _ck_leg_acc = 'accueil_legend_' + str(date_debut) + '_' + str(date_fin)
        _leg_acc_counts = _cache.get(_ck_leg_acc)
        if _leg_acc_counts is None:
            total_legend_exportee         = CommandeLegend.objects.filter(exportee=True, **filtres_leg).count()
            commandes_non_integres_legend = EcartLegend.objects.filter(statut='ouvert', **filtres_ecart_leg).count()
            _leg_acc_counts = (total_legend_exportee, commandes_non_integres_legend)
            _cache.set(_ck_leg_acc, _leg_acc_counts, 60)
        total_legend_exportee, commandes_non_integres_legend = _leg_acc_counts
        commandes_integres_legend     = total_legend_exportee - commandes_non_integres_legend
        taux_integration_legend     = round(commandes_integres_legend     / total_legend_exportee * 100, 2) if total_legend_exportee else 0
        taux_non_integration_legend = round(commandes_non_integres_legend / total_legend_exportee * 100, 2) if total_legend_exportee else 0
        stats_legend = {
            'total': total_legend_exportee,
            'integres': commandes_integres_legend,
            'non_integres': commandes_non_integres_legend,
            'taux_integration': taux_integration_legend,
            'taux_non_integration': taux_non_integration_legend,
        }
    except:
        stats_legend = {'total': 0, 'integres': 0, 'non_integres': 0, 'taux_integration': 0, 'taux_non_integration': 0}
    
    # BR
    try:
        filtres_br = {}
        if date_debut:
            filtres_br['date_br__gte'] = date_debut
        if date_fin:
            filtres_br['date_br__lte'] = date_fin

        _ck_br = 'accueil_br_' + str(date_debut) + '_' + str(date_fin)
        br_agg = _cache.get(_ck_br)
        if br_agg is None:
            from django.db.models import Count, Q as _Q
            _q0 = _Q(statut_ic__icontains='Quantité 0') | _Q(statut_ic__icontains='quantite_0') | _Q(statut_ic__icontains='Quantite 0')
            br_agg = BRAsten.objects.filter(**filtres_br).filter(code_magasin__magasin_br=True).aggregate(
                total=Count('id'),
                quantite_0=Count('id', filter=_q0),
                trouvees=Count('id', filter=_Q(ic_integre=True) & ~_q0),
                non_trouvees=Count('id', filter=_Q(ic_integre=False) & ~_q0),
            )
            _cache.set(_ck_br, br_agg, 60)  # 1 min
        total_br = br_agg['total']
        br_quantite_0 = br_agg['quantite_0']
        total_br_pour_stats = total_br - br_quantite_0
        br_trouvees = br_agg['trouvees']
        br_non_trouvees = br_agg['non_trouvees']
        taux_integration_br = round((br_trouvees / total_br_pour_stats * 100) if total_br_pour_stats > 0 else 0, 2)
        taux_non_integration_br = round((br_non_trouvees / total_br_pour_stats * 100) if total_br_pour_stats > 0 else 0, 2)
        stats_br = {
            'total': total_br_pour_stats,
            'integres': br_trouvees,
            'non_integres': br_non_trouvees,
            'taux_integration': taux_integration_br,
            'taux_non_integration': taux_non_integration_br,
        }
    except:
        stats_br = {'total': 0, 'integres': 0, 'non_integres': 0, 'taux_integration': 0, 'taux_non_integration': 0}
    
    # FACTURES (Cyrus/Asten — filtrées sur la période sélectionnée, comme Asten/GPV/Legend/BR)
    try:
        from django.db import connection as _conn_fact
        _ck_fact = 'accueil_factures_' + str(date_debut) + '_' + str(date_fin)
        fact_agg = _cache.get(_ck_fact)
        if fact_agg is None:
            with _conn_fact.cursor() as _cur_fact:
                _sql = """
                    SELECT
                        COUNT(*) AS total,
                        COUNT(*) FILTER (WHERE m.statut_effectif IN ('integre', 'integre_vide')) AS integrees,
                        COUNT(*) FILTER (WHERE m.statut_effectif = 'non_integre') AS ecarts
                    FROM mv_factures_joined m
                    LEFT JOIN core_magasin fa ON fa.code = m.cidc
                    WHERE COALESCE(fa.exclure_factures, false) = false
                      AND COALESCE(fa.full_asten, false) = true
                """
                _params = []
                if date_debut:
                    _sql += " AND m.dfac_date >= %s"
                    _params.append(date_debut)
                if date_fin:
                    _sql += " AND m.dfac_date <= %s"
                    _params.append(date_fin)
                _cur_fact.execute(_sql, _params)
                _cols = [d[0] for d in _cur_fact.description]
                fact_agg = dict(zip(_cols, _cur_fact.fetchone()))
            _cache.set(_ck_fact, fact_agg, 60)  # 1 min

        nb_tot_acc = fact_agg['total'] or 0
        nb_int_acc = fact_agg['integrees'] or 0
        nb_eca_acc = fact_agg['ecarts'] or 0
        taux_int = round(nb_int_acc / nb_tot_acc * 100, 2) if nb_tot_acc else 0
        stats_factures = {
            'total':               nb_tot_acc,
            'integres':            nb_int_acc,
            'non_integres':        nb_eca_acc,
            'taux_integration':    taux_int,
            'taux_non_integration': round(100 - taux_int, 2),
        }
    except Exception:
        stats_factures = {'total': 0, 'integres': 0, 'non_integres': 0, 'taux_integration': 0, 'taux_non_integration': 0}
    
    # REMONTÉES (Tickets)
    try:
        filtres_remontees = {}
        if date_debut:
            filtres_remontees['date_creation__date__gte'] = date_debut
        if date_fin:
            filtres_remontees['date_creation__date__lte'] = date_fin
        
        from django.db.models import Count, Q as _Q
        ticket_agg = Ticket.objects.filter(**filtres_remontees).aggregate(
            total=Count('id'),
            resolu=Count('id', filter=_Q(statut=Ticket.STATUT_RESOLU)),
            en_cours=Count('id', filter=_Q(statut=Ticket.STATUT_EN_COURS)),
            en_attente=Count('id', filter=_Q(statut=Ticket.STATUT_EN_ATTENTE)),
            ferme=Count('id', filter=_Q(statut=Ticket.STATUT_FERME)),
        )
        total_remontees = ticket_agg['total']
        resolu_remontees = ticket_agg['resolu']
        en_cours_remontees = ticket_agg['en_cours']
        en_attente_remontees = ticket_agg['en_attente']
        ferme_remontees = ticket_agg['ferme']
        non_resolu_remontees = total_remontees - resolu_remontees - ferme_remontees
        taux_resolu_remontees = round((resolu_remontees / total_remontees * 100) if total_remontees > 0 else 0, 2)
        stats_remontees = {
            'total': total_remontees,
            'resolu': resolu_remontees,
            'en_cours': en_cours_remontees,
            'en_attente': en_attente_remontees,
            'ferme': ferme_remontees,
            'non_resolu': non_resolu_remontees,
            'taux_resolu': taux_resolu_remontees,
        }
    except:
        stats_remontees = {
            'total': 0, 
            'resolu': 0, 
            'en_cours': 0, 
            'en_attente': 0, 
            'ferme': 0, 
            'non_resolu': 0, 
            'taux_resolu': 0,
            'taux_non_resolu': 0
        }
    
    # ── Évolution journalière (tous champs DateField) ──────────────────────
    # 6 requêtes GROUP BY par chargement de page d'accueil (la plus visitée du
    # site), sans cache contrairement au reste de cette vue — mis en cache 60s
    # par plage de dates.
    try:
        evo_fin   = date_fin   or timezone.now().date()
        evo_debut = date_debut or (evo_fin - timedelta(days=13))
        if (evo_fin - evo_debut).days > 29:
            evo_debut = evo_fin - timedelta(days=29)

        _ck_evo_acc = 'accueil_evolution_' + str(evo_debut) + '_' + str(evo_fin)
        evolution_journaliere = _cache.get(_ck_evo_acc)
        if evolution_journaliere is None:
            dates_evo  = [evo_debut + timedelta(days=i) for i in range((evo_fin - evo_debut).days + 1)]
            labels_evo = [d.strftime('%d/%m') for d in dates_evo]

            asten_daily = {
                item['date_commande']: item['count']
                for item in CommandeAsten.objects
                .filter(date_commande__gte=evo_debut, date_commande__lte=evo_fin)
                .values('date_commande').annotate(count=Count('id'))
            }
            gpv_daily = {
                item['date_creation__date']: item['count']
                for item in CommandeGPV.objects
                .filter(date_creation__date__gte=evo_debut, date_creation__date__lte=evo_fin)
                .values('date_creation__date').annotate(count=Count('id'))
            }
            legend_daily = {
                item['date_commande']: item['count']
                for item in CommandeLegend.objects
                .filter(date_commande__gte=evo_debut, date_commande__lte=evo_fin)
                .values('date_commande').annotate(count=Count('id'))
            }
            br_daily = {
                item['date_br']: item['count']
                for item in BRAsten.objects
                .filter(date_br__gte=evo_debut, date_br__lte=evo_fin)
                .values('date_br').annotate(count=Count('id'))
            }
            try:
                from imports.models import FactureSage as _FS, FactureBackupCyrus as _FB
                sage_daily = {
                    item['date_depot']: item['count']
                    for item in _FS.objects
                    .filter(date_depot__gte=evo_debut, date_depot__lte=evo_fin)
                    .values('date_depot').annotate(count=Count('id'))
                }
                backup_daily = {
                    item['date_modif__date']: item['count']
                    for item in _FB.objects
                    .filter(date_modif__date__gte=evo_debut, date_modif__date__lte=evo_fin)
                    .values('date_modif__date').annotate(count=Count('id'))
                }
            except Exception:
                sage_daily = {}
                backup_daily = {}
            evolution_journaliere = {
                'labels':  labels_evo,
                'asten':   [asten_daily.get(d, 0)   for d in dates_evo],
                'gpv':     [gpv_daily.get(d, 0)      for d in dates_evo],
                'legend':  [legend_daily.get(d, 0)   for d in dates_evo],
                'br':      [br_daily.get(d, 0)        for d in dates_evo],
                'sage':    [sage_daily.get(d, 0)      for d in dates_evo],
                'backup':  [backup_daily.get(d, 0)    for d in dates_evo],
            }
            _cache.set(_ck_evo_acc, evolution_journaliere, 60)
    except Exception:
        evolution_journaliere = {'labels': [], 'asten': [], 'gpv': [], 'legend': [], 'br': [], 'sage': [], 'backup': []}

    # Stats intégration RPOS (nuit dernière)
    ia_rpos = None
    try:
        from entree_journal.services import get_integration_asten, TYPES_OBLIGATOIRES
        from datetime import date as _date, timedelta as _td
        _today = _date.today()
        for _d in range(5):
            _candidate = _today - _td(days=_d)
            _ia = get_integration_asten(run_date=_candidate)
            if _ia.get('nb_entrees_total', 0) >= 200:
                _s = _ia.get('summary', {})
                _types = {}
                for _tk, _tlbl in TYPES_OBLIGATOIRES.items():
                    _types[_tk] = {'label': _tlbl, 'nb_ok': 0, 'nb_ok_erreurs': 0, 'nb_absent': 0}
                for _pos in _ia.get('pos', {}).values():
                    for _shop in _pos.get('shops', {}).values():
                        for _tk in TYPES_OBLIGATOIRES:
                            _t = _shop.get('types', {}).get(_tk, {})
                            if _t.get('integre') and _t.get('nb_erreurs', 0) == 0:
                                _types[_tk]['nb_ok'] += 1
                            elif _t.get('integre'):
                                _types[_tk]['nb_ok_erreurs'] += 1
                            else:
                                _types[_tk]['nb_absent'] += 1
                ia_rpos = {
                    'run_date':    str(_candidate),
                    'date_nuit':   _ia.get('date_nuit', ''),
                    'fenetre':     _ia.get('fenetre', ''),
                    'total_shops': _s.get('total_shops', 0),
                    'nb_ok':       _s.get('ok', 0),
                    'nb_erreurs':  sum(v['nb_ok_erreurs'] for v in _types.values()),
                    'nb_absent':   sum(v['nb_absent'] for v in _types.values()),
                    'types':       _types,
                    'art_err':     sum(
                        shop.get('nb_erreurs_articles', 0)
                        for _pos in _ia.get('pos', {}).values()
                        for shop in _pos.get('shops', {}).values()
                    ),
                }
                break
    except Exception:
        ia_rpos = None

    # FACTURES SAGE (filtrées sur la période sélectionnée, comme les autres cartes)
    try:
        from imports.models import FactureSage
        _qs_sage = FactureSage.objects.all()
        if date_debut:
            _qs_sage = _qs_sage.filter(date_depot__gte=date_debut)
        if date_fin:
            _qs_sage = _qs_sage.filter(date_depot__lte=date_fin)
        nb_sage = _qs_sage.count()
        stats_facture_sage = {'total': nb_sage}
    except Exception:
        stats_facture_sage = {'total': 0}

    # VERSION ASTEN
    try:
        from imports.models import VersionAstenSnap
        derniere_version = VersionAstenSnap.objects.order_by('-date', '-heure').first()
        stats_version = {
            'derniere_import': derniere_version.synced_at if derniere_version else None,
            'nom_fichier': derniere_version.nom if derniere_version else None,
            'nb_ok': derniere_version.nb_ok if derniere_version else 0,
            'nb_incomplet': derniere_version.nb_incomplet if derniere_version else 0,
            'nb_absent': derniere_version.nb_absent if derniere_version else 0,
        }
    except Exception:
        stats_version = {
            'derniere_import': None, 'nom_fichier': None,
            'nb_ok': 0, 'nb_incomplet': 0, 'nb_absent': 0,
        }

    # MAGASINS AYANT/N'AYANT PAS PASSÉ COMMANDE GPV SUR LA PÉRIODE
    try:
        from core.models import Magasin

        filtres_periode = {}
        if date_debut:
            filtres_periode['date_creation__date__gte'] = date_debut
        if date_fin:
            filtres_periode['date_creation__date__lte'] = date_fin

        codes_avec_commande = set(
            CommandeGPV.objects.filter(**filtres_periode)
            .values_list('code_magasin', flat=True)
            .distinct()
        )
        tous_magasins = list(Magasin.objects.all().order_by('nom'))
        magasins_sans_commande = [m for m in tous_magasins if m.code not in codes_avec_commande]

        stats_magasins_gpv = {
            'nb_avec_commande': len(codes_avec_commande),
            'nb_sans_commande': len(magasins_sans_commande),
            'magasins_sans_commande': magasins_sans_commande,
            'nb_validees': CommandeGPV.objects.filter(statut='VALIDEE').count(),
        }
    except Exception:
        stats_magasins_gpv = {
            'nb_avec_commande': 0,
            'nb_sans_commande': 0,
            'magasins_sans_commande': [],
            'nb_validees': 0,
        }

    # ALERTES : BR non intégrées par magasin + raisons
    try:
        from django.utils import timezone
        from django.db.models import Count as _Count
        from br.models import BRAsten as _BRAsten
        _seuil_jours = 7  # alerte si aucun fichier IC depuis 7 jours

        # Dernier import BR IC
        dernier_br_ic = ImportFichier.objects.filter(type_fichier='br_ic', statut='termine').order_by('-date_import').first()
        # Dernier import Cyrus
        dernier_cyrus = ImportFichier.objects.filter(type_fichier='cyrus', statut='termine').order_by('-date_import').first()

        maintenant = timezone.now()
        alerte_br_ic_absent = dernier_br_ic is None or (maintenant - dernier_br_ic.date_import).days >= _seuil_jours
        alerte_cyrus_absent = dernier_cyrus is None or (maintenant - dernier_cyrus.date_import).days >= _seuil_jours

        # BR non intégrées par magasin (toutes dates, exclu quantité 0)
        _q0 = Q(statut_ic__icontains='Quantité 0') | Q(statut_ic__icontains='quantite_0') | Q(statut_ic__icontains='Quantite 0')
        br_non_integrees_par_magasin = (
            _BRAsten.objects
            .filter(ic_integre=False)
            .exclude(_q0)
            .values('code_magasin__code', 'code_magasin__nom')
            .annotate(nb=_Count('id'))
            .order_by('-nb')[:15]
        )

        alertes = {
            'br_non_integrees_par_magasin': list(br_non_integrees_par_magasin),
            'total_br_non_integrees': sum(x['nb'] for x in br_non_integrees_par_magasin),
            'alerte_br_ic_absent': alerte_br_ic_absent,
            'alerte_cyrus_absent': alerte_cyrus_absent,
            'dernier_br_ic': dernier_br_ic.date_import if dernier_br_ic else None,
            'dernier_cyrus': dernier_cyrus.date_import if dernier_cyrus else None,
            'seuil_jours': _seuil_jours,
        }
    except Exception:
        alertes = {
            'br_non_integrees_par_magasin': [],
            'total_br_non_integrees': 0,
            'alerte_br_ic_absent': False,
            'alerte_cyrus_absent': False,
            'dernier_br_ic': None,
            'dernier_cyrus': None,
            'seuil_jours': 7,
        }

    context = {
        'stats_asten': stats_asten,
        'stats_gpv': stats_gpv,
        'stats_legend': stats_legend,
        'stats_br': stats_br,
        'stats_factures': stats_factures,
        'stats_facture_sage': stats_facture_sage,
        'stats_version': stats_version,
        'stats_remontees': stats_remontees,
        'stats_magasins_gpv': stats_magasins_gpv,
        'alertes': alertes,
        'ia_rpos': ia_rpos,
        'evolution_journaliere': evolution_journaliere,
        'periode': periode,
        'date_debut': date_debut.strftime('%Y-%m-%d') if date_debut else '',
        'date_fin': date_fin.strftime('%Y-%m-%d') if date_fin else '',
        'semaine_comparison': _get_semaine_comparison(request.GET.get('periode_cmp', 'semaine')),
        'periode_cmp': request.GET.get('periode_cmp', 'semaine'),
        'top5': _get_top5_magasins(debut=date_debut, fin=date_fin, n=request.GET.get('top_n', 5), source=request.GET.get('top_source') or None),
        'top_source': request.GET.get('top_source', ''),
        'top_url_base': f"?periode={request.GET.get('periode','')}&date_debut={date_debut or ''}&date_fin={date_fin or ''}&periode_cmp={request.GET.get('periode_cmp','semaine')}",
    }
    # Mode partial : retourne uniquement le bloc top magasins (AJAX)
    if request.GET.get('partial') == 'top':
        from django.template.loader import render_to_string
        html = render_to_string('dashboard/_top_magasins.html', context, request=request)
        return HttpResponse(html)

    return render(request, 'dashboard/accueil.html', context)


@require_http_methods(["GET", "POST"])
def actualiser_stream(request):
    """
    Vue SSE : stream les logs d'import en temps réel vers le navigateur.
    Chaque message : data: {"msg": "...", "level": "..."}
    Dernier message : data: {"done": true, "ok": bool, "imported": N, ...}
    """
    from core.permissions import user_has_perm
    from django.http import StreamingHttpResponse
    import sys, io, json, traceback, threading

    if not user_has_perm(request.user, 'actualiser_importer'):
        def _denied():
            yield 'data: ' + json.dumps({'msg': 'Accès non autorisé.', 'level': 'error'}) + '\n\n'
            yield 'data: ' + json.dumps({'done': True, 'ok': False, 'imported': 0, 'crees': 0, 'resolus': 0}) + '\n\n'
        return StreamingHttpResponse(_denied(), content_type='text/event-stream')

    def _generate():
        def sse_line(msg, level='info'):
            return 'data: ' + json.dumps({'msg': msg, 'level': level}) + '\n\n'

        # Capturer les print() de services.py
        captured = []
        class PrintCapture(io.TextIOBase):
            def write(self, s):
                for line in s.splitlines():
                    line = line.strip()
                    if line:
                        captured.append(line)
                return len(s)
            def flush(self):
                pass

        def flush_captured():
            while captured:
                line = captured.pop(0)
                level = ('error' if any(w in line for w in ('Erreur', 'ERROR', 'ERREUR')) else
                         'warn'  if any(w in line for w in ('Attention', 'WARNING', 'warn')) else
                         'ok'    if any(w in line for w in ('→', 'importé', 'lignes en base', '[OK]', 'synced', 'Terminé')) else
                         'info')
                yield 'data: ' + json.dumps({'msg': line, 'level': level}) + '\n\n'

        old_stdout = sys.stdout
        sys.stdout = PrintCapture()

        try:
            yield sse_line('=== Scan des dossiers ===', 'section')
            dossiers = {
                'Asten':           settings.DOSSIER_COMMANDES_ASTEN_PATH,
                'Cyrus':           settings.DOSSIER_COMMANDES_CYRUS_PATH,
                'GPV':             settings.DOSSIER_COMMANDES_GPV_PATH,
                'Legend':          settings.DOSSIER_COMMANDES_LEGEND_PATH,
                'BR Asten':        settings.DOSSIER_BR_ASTEN_PATH,
                'BR IC':           settings.DOSSIER_BR_IC_PATH,
                'Anomalie BR':     settings.DOSSIER_ANOMALIE_BR_PATH,
                'Facture Asten':   settings.DOSSIER_FACTURES_ASTEN_CSV_PATH,
                'Facture Cyrus':   settings.DOSSIER_FACTURES_CYRUS_PATH,
            }
            total_fichiers = 0
            for nom, chemin_str in dossiers.items():
                chemin = Path(chemin_str)
                if chemin.exists():
                    nb = len(list(chemin.glob('*.csv')) + list(chemin.glob('*.CSV')) +
                             list(chemin.glob('*.xlsx')) + list(chemin.glob('*.XLSX')) +
                             list(chemin.glob('*.xls'))  + list(chemin.glob('*.XLS')))
                    total_fichiers += nb
                    yield sse_line(f'  {nom} : {nb} fichier(s)', 'ok' if nb > 0 else 'warn')
                else:
                    yield sse_line(f'  {nom} : dossier introuvable', 'error')
            yield sse_line(f'  Total : {total_fichiers} fichier(s) à traiter', 'info')
            yield sse_line('', 'info')

            yield sse_line('=== Import des fichiers ===', 'section')

            # Lancer l'import dans un thread pour pouvoir streamer les print() en temps réel
            fichiers_importes = []
            done_event = threading.Event()

            def run_import():
                nonlocal fichiers_importes
                try:
                    fichiers_importes = scanner_et_importer_fichiers()
                except Exception as _e:
                    captured.append(f'Erreur import : {_e}')
                finally:
                    done_event.set()

            t = threading.Thread(target=run_import, daemon=True)
            t.start()

            while not done_event.wait(timeout=0.15):
                chunks = list(flush_captured())
                if chunks:
                    yield from chunks
                else:
                    yield ': ping\n\n'  # SSE keepalive — force le flush TCP
            yield from flush_captured()  # vider ce qui reste après done

            if not fichiers_importes:
                yield sse_line('  Aucun nouveau fichier à importer.', 'warn')
            yield sse_line(f'  → {len(fichiers_importes)} fichier(s) importé(s)', 'info')
            yield sse_line('', 'info')

            yield sse_line('=== Recalcul des écarts ===', 'section')
            resultat_ecarts = recalculer_ecarts()
            yield from flush_captured()
            if isinstance(resultat_ecarts, dict):
                crees   = resultat_ecarts.get('ecarts_crees', 0)
                resolus = resultat_ecarts.get('ecarts_resolus', 0)
            else:
                crees, resolus = (resultat_ecarts if isinstance(resultat_ecarts, int) else 0), 0
            yield sse_line(f'  Nouveaux écarts : {crees}',  'warn' if crees > 0 else 'ok')
            yield sse_line(f'  Écarts résolus  : {resolus}', 'ok')
            yield sse_line('', 'info')
            yield sse_line('=== Actualisation terminée ✓ ===', 'ok')
            yield 'data: ' + json.dumps({'done': True, 'ok': True,
                'imported': len(fichiers_importes), 'crees': crees, 'resolus': resolus}) + '\n\n'

        except Exception as e:
            yield from flush_captured()
            yield sse_line(f'ERREUR : {e}', 'error')
            for line in traceback.format_exc().splitlines():
                yield sse_line(line, 'error')
            yield 'data: ' + json.dumps({'done': True, 'ok': False, 'imported': 0, 'crees': 0, 'resolus': 0}) + '\n\n'
        finally:
            sys.stdout = old_stdout

    resp = StreamingHttpResponse(_generate(), content_type='text/event-stream')
    resp['Cache-Control'] = 'no-cache'
    resp['X-Accel-Buffering'] = 'no'
    return resp


@require_http_methods(["POST"])
def actualiser_donnees(request):
    """Lance l'import en arrière-plan et redirige immédiatement sans bloquer."""
    from core.permissions import user_has_perm
    if not user_has_perm(request.user, 'actualiser_importer'):
        messages.error(request, "Action non autorisée.")
        return redirect('dashboard:dashboard')

    with _import_lock:
        already_running = _import_state['running']

    if already_running:
        messages.warning(request, "Un import est déjà en cours, patientez quelques secondes.")
    else:
        # Vider le cache de signature MD5 pour forcer le re-scan des fichiers déposés
        from django.core.cache import cache as _c
        _c.clear()
        t = threading.Thread(target=_run_import_background, daemon=True)
        t.start()
        messages.info(request, "Import lancé en arrière-plan — la page se met à jour automatiquement.")

    type_donnees = request.POST.get('type_donnees', 'commandes_asten')
    redirect_url = f"{reverse('dashboard:dashboard')}?type_donnees={type_donnees}"
    return redirect(redirect_url)


def detail_ecart(request, ecart_id):
    """Affiche le détail d'un écart et permet de modifier son statut"""
    from ecarts.models import EcartCommande
    from cyrus.models import CommandeCyrus
    
    try:
        ecart = EcartCommande.objects.select_related('commande_asten__code_magasin').get(pk=ecart_id)
        
        # Vérifier si la commande existe maintenant dans Cyrus
        existe_cyrus = CommandeCyrus.objects.filter(
            date_commande=ecart.commande_asten.date_commande,
            numero_commande=ecart.commande_asten.numero_commande,
            code_magasin=ecart.commande_asten.code_magasin
        ).first()
        
        # Gérer la modification du statut
        if request.method == 'POST':
            nouveau_statut = request.POST.get('statut')
            commentaire = request.POST.get('commentaire', '').strip()
            
            if nouveau_statut in ['ouvert', 'resolu', 'ignore', 'quantite_0']:
                # Ne PAS supprimer l'écart, mais le garder avec le statut modifié
                # Cela permet de préserver les modifications manuelles lors du recalcul
                ecart.statut = nouveau_statut
                if commentaire:
                    ecart.commentaire = commentaire
                ecart.save()
                
                if nouveau_statut == 'resolu':
                    messages.success(request, "L'écart a été marqué comme résolu. La commande sera comptée comme intégrée. Les pourcentages seront mis à jour sur le dashboard.")
                elif nouveau_statut == 'ignore':
                    messages.info(request, "L'écart a été marqué comme ignoré. Les pourcentages seront mis à jour sur le dashboard.")
                elif nouveau_statut == 'quantite_0':
                    messages.info(request, "L'écart a été marqué comme 'Quantité 0'. La commande ne sera comptée ni comme intégrée ni comme non intégrée. Les pourcentages seront mis à jour sur le dashboard.")
                else:
                    messages.info(request, "L'écart a été remis à ouvert. Les pourcentages seront mis à jour sur le dashboard.")
                
                # Rediriger vers le dashboard pour que les pourcentages soient recalculés
                type_donnees = request.GET.get('type_donnees', 'commandes_asten')
                return redirect(f"{reverse('dashboard:dashboard')}?type_donnees={type_donnees}")
        
        context = {
            'ecart': ecart,
            'existe_cyrus': existe_cyrus,
        }
        return render(request, 'dashboard/detail_ecart.html', context)
    except EcartCommande.DoesNotExist:
        messages.error(request, "Écart introuvable.")
        return redirect('dashboard:dashboard')


def liste_ecarts(request):
    """Affiche la liste des écarts (Asten, GPV et Legend)"""
    if request.method == 'POST':
        selected = request.POST.getlist('selected_ecarts')
        new_status = request.POST.get('bulk_status', '').strip()
        allowed_statuses = {'ouvert', 'resolu', 'ignore', 'quantite_0'}

        if not selected:
            messages.warning(request, "Aucun écart sélectionné.")
        elif new_status not in allowed_statuses:
            messages.error(request, "Statut invalide.")
        else:
            updated = 0
            for item in selected:
                try:
                    type_ecart, ecart_id = item.split(':', 1)
                except ValueError:
                    continue
                if type_ecart == 'asten':
                    updated += EcartCommande.objects.filter(id=ecart_id).update(statut=new_status)
                elif type_ecart == 'gpv':
                    updated += EcartGPV.objects.filter(id=ecart_id).update(statut=new_status)
                elif type_ecart == 'legend':
                    updated += EcartLegend.objects.filter(id=ecart_id).update(statut=new_status)
                elif type_ecart == 'factures':
                    # id synthétique "facture_<cle_facture>_<dfac_str>_<cidc>"
                    from imports.models import FactureEcartStatut
                    try:
                        _, cle_facture, dfac_str, cidc = ecart_id.split('_', 3)
                    except ValueError:
                        continue
                    statut_facture = 'integre' if new_status == 'resolu' else new_status
                    FactureEcartStatut.objects.update_or_create(
                        cle_facture=cle_facture, dfac_str=dfac_str, cidc=cidc,
                        defaults={'statut': statut_facture},
                    )
                    updated += 1

            if updated > 0:
                messages.success(request, f"{updated} écart(s) mis à jour.")
            else:
                messages.warning(request, "Aucun écart n'a été mis à jour.")

        # Préserver les filtres lors de la redirection
        params = []
        for key in ['date_debut', 'date_fin', 'magasin', 'statut', 'type_ecart', 'page']:
            value = request.POST.get(key, '').strip()
            if value:
                params.append(f"{key}={value}")
        query = ('?' + '&'.join(params)) if params else ''
        return redirect(f"{reverse('dashboard:liste_ecarts')}{query}")

    # Marquer la visite pour les notifications
    from django.utils import timezone as _tz
    request.session['ecarts_last_seen'] = _tz.now().isoformat()

    # Filtres
    date_debut  = request.GET.get('date_debut')
    date_fin    = request.GET.get('date_fin')
    code_magasin = request.GET.get('magasin')
    statut      = request.GET.get('statut', '')
    type_ecart  = request.GET.get('type_ecart', '')
    theme_promo_filtre = request.GET.get('theme_promo', '')

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed   = parse_date(date_fin)   if date_fin   else None

    # Par défaut : aujourd'hui seulement si aucun filtre date/statut/type
    if not date_debut_parsed and not date_fin_parsed and not statut and not type_ecart and not code_magasin:
        from datetime import date as _date
        date_debut_parsed = date_fin_parsed = _date.today()

    # Statuts affichés par défaut (hors 'resolu' et 'quantite_0')
    statuts_actifs = ['ouvert', 'ignore']

    from django.db import connection

    # ── Construction dynamique de la UNION ALL ──────────────────────────────
    unions = []
    params = []

    # ─ Asten ─
    if not type_ecart or type_ecart == 'asten':
        w_asten = ["1=1"]
        if statut:
            w_asten.append("ea.statut = %s"); params.append(statut)
        else:
            w_asten.append("ea.statut = ANY(%s)"); params.append(statuts_actifs)
        if date_debut_parsed:
            w_asten.append("ca.date_commande >= %s"); params.append(date_debut_parsed)
        if date_fin_parsed:
            w_asten.append("ca.date_commande <= %s"); params.append(date_fin_parsed)
        if code_magasin:
            w_asten.append("ca.code_magasin = %s"); params.append(code_magasin)
        if theme_promo_filtre == 'oui':
            w_asten.append("ca.theme_promo = TRUE")
        elif theme_promo_filtre == 'non':
            w_asten.append("ca.theme_promo = FALSE")
        # Les commandes "Validation automatique" ne remontent jamais dans
        # Cyrus : ce n'est pas un oubli d'intégration, elles ne doivent donc
        # jamais apparaître comme écart "ouvert" à traiter.
        w_asten.append("NOT (ea.statut = 'ouvert' AND ca.validee_par = 'Validation automatique')")
        unions.append(f"""
            SELECT ea.id::text AS id, 'asten' AS type_ecart,
                   ea.statut, ea.date_creation,
                   ca.date_commande, ca.numero_commande,
                   ca.code_magasin::text AS code_magasin,
                   COALESCE(m.nom, '') AS nom_magasin,
                   ca.montant::text AS montant,
                   NULL::text       AS depot_origine,
                   NULL::text       AS depot_destination,
                   CASE WHEN ca.heure_validation IS NOT NULL
                        THEN (ca.date_validation::timestamp + ca.heure_validation::interval)
                        ELSE ca.date_validation::timestamp
                   END AS date_validation,
                   ca.theme_promo
            FROM ecarts_ecartcommande ea
            JOIN asten_commandeasten ca ON ca.id = ea.commande_asten_id
            LEFT JOIN core_magasin m ON m.code = ca.code_magasin::text
            WHERE {' AND '.join(w_asten)}
        """)

    # ─ GPV ─
    if not type_ecart or type_ecart == 'gpv':
        w_gpv = ["1=1"]
        if statut:
            w_gpv.append("eg.statut = %s"); params.append(statut)
        else:
            w_gpv.append("eg.statut = ANY(%s)"); params.append(statuts_actifs)
        if date_debut_parsed:
            w_gpv.append("cg.date_creation::date >= %s"); params.append(date_debut_parsed)
        if date_fin_parsed:
            w_gpv.append("cg.date_creation::date <= %s"); params.append(date_fin_parsed)
        if code_magasin:
            w_gpv.append("cg.code_magasin = %s"); params.append(code_magasin)
        unions.append(f"""
            SELECT eg.id::text AS id, 'gpv' AS type_ecart,
                   eg.statut, eg.date_creation,
                   cg.date_creation::date AS date_commande,
                   cg.numero_commande,
                   cg.code_magasin::text AS code_magasin,
                   COALESCE(m.nom, '') AS nom_magasin,
                   NULL::text       AS montant,
                   NULL::text       AS depot_origine,
                   NULL::text       AS depot_destination,
                   cg.date_validation,
                   NULL::boolean    AS theme_promo
            FROM ecarts_ecartgpv eg
            JOIN gpv_commandegpv cg ON cg.id = eg.commande_gpv_id
            LEFT JOIN core_magasin m ON m.code = cg.code_magasin::text
            WHERE {' AND '.join(w_gpv)}
        """)

    # ─ Legend ─
    if (not type_ecart or type_ecart == 'legend') and not code_magasin:
        w_leg = ["1=1"]
        if statut:
            w_leg.append("el.statut = %s"); params.append(statut)
        else:
            w_leg.append("el.statut = ANY(%s)"); params.append(statuts_actifs)
        if date_debut_parsed:
            w_leg.append("cl.date_commande >= %s"); params.append(date_debut_parsed)
        if date_fin_parsed:
            w_leg.append("cl.date_commande <= %s"); params.append(date_fin_parsed)
        unions.append(f"""
            SELECT el.id::text AS id, 'legend' AS type_ecart,
                   el.statut, el.date_creation,
                   cl.date_commande, cl.numero_commande,
                   NULL::text AS code_magasin,
                   NULL::text AS nom_magasin,
                   NULL::text AS montant,
                   cl.depot_origine,
                   cl.depot_destination,
                   NULL::timestamp AS date_validation,
                   NULL::boolean   AS theme_promo
            FROM ecarts_ecartlegend el
            JOIN legend_commandelegend cl ON cl.id = el.commande_legend_id
            WHERE {' AND '.join(w_leg)}
        """)

    # Les factures ont leur propre page dédiée (Factures > Écarts Cyrus/Asten,
    # vue_factures_backup) : commandes et factures doivent rester indépendantes,
    # elles ne sont donc plus incluses dans cette page "Écarts de commandes".

    if not unions:
        rows = []
        total = 0
    else:
        union_sql = " UNION ALL ".join(unions)
        count_sql = f"SELECT COUNT(*) FROM ({union_sql}) sub"
        with connection.cursor() as cur:
            cur.execute(count_sql, params)
            total = cur.fetchone()[0]

        per_page    = int(request.GET.get('per_page', 30))
        if per_page not in [30, 50, 100, 200]:
            per_page = 30
        page_number = max(1, int(request.GET.get('page', 1)))
        num_pages   = max(1, (total + per_page - 1) // per_page)
        page_number = min(page_number, num_pages)
        offset      = (page_number - 1) * per_page

        data_sql = f"""
            SELECT * FROM ({union_sql}) sub
            ORDER BY
                CASE WHEN statut = 'ouvert' THEN 0 ELSE 1 END,
                date_creation DESC
            LIMIT %s OFFSET %s
        """
        with connection.cursor() as cur:
            cur.execute(data_sql, params + [per_page, offset])
            cols = [c[0] for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    if not rows:
        per_page    = int(request.GET.get('per_page', 30))
        if per_page not in [30, 50, 100, 200]:
            per_page = 30
        page_number = 1
        num_pages   = 1

    has_prev   = page_number > 1
    has_next   = page_number < num_pages
    page_range = list(range(max(1, page_number - 2), min(num_pages + 1, page_number + 3)))

    magasins = Magasin.objects.all().order_by('code')

    filtres = {
        'date_debut':  date_debut  or (date_debut_parsed.isoformat() if date_debut_parsed else ''),
        'date_fin':    date_fin    or (date_fin_parsed.isoformat() if date_fin_parsed else ''),
        'magasin':     code_magasin or '',
        'statut':      statut      or '',
        'type_ecart':  type_ecart  or '',
        'theme_promo': theme_promo_filtre or '',
    }
    # query_string pré-construit pour éviter request.GET dans les templates (RecursionError Django 6)
    qs_parts = [f"{k}={v}" for k, v in filtres.items() if v]
    query_string = '&'.join(qs_parts)

    context = {
        'ecarts': rows,
        'ecarts_count': total,
        'page_num':   page_number,
        'num_pages':  num_pages,
        'has_prev':   has_prev,
        'has_next':   has_next,
        'page_range': page_range,
        'titre': "Liste des Écarts",
        'magasins': magasins,
        'filtres': filtres,
        'query_string': query_string,
        'date_debut_val': filtres['date_debut'],
        'date_fin_val': filtres['date_fin'],
        'per_page': per_page,
        'per_page_options': [30, 50, 100, 200],
    }

    return render(request, 'dashboard/liste_ecarts.html', context)




def liste_commandes_asten(request):
    """Affiche la liste des commandes Asten"""
    from datetime import date, timedelta
    # Filtres
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    codes_magasins = request.GET.getlist('magasin')
    numero_commande = request.GET.get('numero_commande', '').strip()
    recherche_magasin = request.GET.get('recherche_magasin', '').strip()
    theme_promo = request.GET.get('theme_promo', '')

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    if not date_debut_parsed and not date_fin_parsed and not numero_commande and not codes_magasins:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_commande__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_commande__lte'] = date_fin_parsed
    if codes_magasins:
        filtres['code_magasin__code__in'] = codes_magasins
    if numero_commande:
        filtres['numero_commande__icontains'] = numero_commande
    if theme_promo == 'oui':
        filtres['theme_promo'] = True
    elif theme_promo == 'non':
        filtres['theme_promo'] = False

    commandes = CommandeAsten.objects.filter(**filtres).select_related(
        'code_magasin'
    ).order_by('-date_commande', 'numero_commande')
    
    # Pagination
    per_page = int(request.GET.get('per_page', 30))
    if per_page not in [30, 50, 100, 200]:
        per_page = 30
    paginator = Paginator(commandes, per_page)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    magasins = Magasin.objects.all().order_by('code')

    context = {
        'commandes': page_obj,
        'page_obj': page_obj,
        'magasins': magasins,
        'filtres': {
            'date_debut': date_debut,
            'date_fin': date_fin,
            'magasin': codes_magasins,
            'numero_commande': numero_commande,
            'recherche_magasin': recherche_magasin,
            'theme_promo': theme_promo,
        },
        'total': paginator.count,
        'per_page': per_page,
        'per_page_options': [30, 50, 100, 200],
    }

    context.setdefault('date_debut_val', (context.get('filtres') or {}).get('date_debut', ''))
    context.setdefault('date_fin_val', (context.get('filtres') or {}).get('date_fin', ''))
    return render(request, 'dashboard/liste_commandes_asten.html', context)


def liste_commandes_cyrus(request):
    """Affiche la liste des commandes Cyrus"""
    from datetime import date, timedelta
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    codes_magasins = request.GET.getlist('magasin')
    numero_commande = request.GET.get('numero_commande', '').strip()
    recherche_magasin = request.GET.get('recherche_magasin', '').strip()

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    if not date_debut_parsed and not date_fin_parsed and not numero_commande and not codes_magasins:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_commande__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_commande__lte'] = date_fin_parsed
    if codes_magasins:
        filtres['code_magasin__code__in'] = codes_magasins
    if numero_commande:
        filtres['numero_commande__icontains'] = numero_commande
    
    commandes = CommandeCyrus.objects.filter(**filtres).select_related(
        'code_magasin'
    ).order_by('-date_commande', 'numero_commande')

    per_page = int(request.GET.get('per_page', 30))
    if per_page not in [30, 50, 100, 200]:
        per_page = 30
    paginator = Paginator(commandes, per_page)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    magasins = Magasin.objects.all().order_by('code')

    context = {
        'commandes': page_obj,
        'page_obj': page_obj,
        'magasins': magasins,
        'filtres': {
            'date_debut': date_debut,
            'date_fin': date_fin,
            'magasin': codes_magasins,
            'numero_commande': numero_commande,
            'recherche_magasin': recherche_magasin,
        },
        'total': paginator.count,
        'per_page': per_page,
        'per_page_options': [30, 50, 100, 200],
    }
    
    context.setdefault('date_debut_val', (context.get('filtres') or {}).get('date_debut', ''))
    context.setdefault('date_fin_val', (context.get('filtres') or {}).get('date_fin', ''))
    return render(request, 'dashboard/liste_commandes_cyrus.html', context)


def liste_br_asten(request):
    """Affiche la liste des BR Asten"""
    from datetime import date, timedelta
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    codes_magasins = request.GET.getlist('magasin')
    numero_br = request.GET.get('numero_br', '').strip()
    statut_ic = request.GET.get('statut_ic', '')

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    if not date_debut_parsed and not date_fin_parsed and not numero_br and not codes_magasins:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_br__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_br__lte'] = date_fin_parsed
    if codes_magasins:
        filtres['code_magasin__code__in'] = codes_magasins
    if numero_br:
        filtres['numero_br__icontains'] = numero_br
    if statut_ic == 'integre':
        filtres['ic_integre'] = True
    elif statut_ic == 'non_integre':
        filtres['ic_integre'] = False

    brs = BRAsten.objects.filter(**filtres).filter(code_magasin__magasin_br=True).select_related('code_magasin').order_by('-date_br', 'numero_br')

    per_page = int(request.GET.get('per_page', 30))
    if per_page not in [30, 50, 100, 200]:
        per_page = 30
    paginator = Paginator(brs, per_page)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    magasins = Magasin.objects.all().order_by('code')

    context = {
        'brs': page_obj,
        'page_obj': page_obj,
        'magasins': magasins,
        'filtres': {
            'date_debut': date_debut,
            'date_fin': date_fin,
            'magasin': codes_magasins,
            'numero_br': numero_br,
            'statut_ic': statut_ic,
        },
        'total': paginator.count,
        'per_page': per_page,
        'per_page_options': [30, 50, 100, 200],
        'titre': "Liste BR",
    }

    context.setdefault('date_debut_val', (context.get('filtres') or {}).get('date_debut', ''))
    context.setdefault('date_fin_val', (context.get('filtres') or {}).get('date_fin', ''))
    return render(request, 'dashboard/liste_br_asten.html', context)


def liste_br_ecart(request):
    """Affiche les BR non trouvés (écarts)"""
    if request.method == 'POST':
        selected = request.POST.getlist('selected_brs')
        if not selected:
            messages.warning(request, "Aucun BR sélectionné.")
        else:
            updated = BRAsten.objects.filter(id__in=selected).update(
                ic_integre=True,
                statut_ic='Intégré',
                override_statut_ic=True
            )
            if updated > 0:
                messages.success(request, f"{updated} BR marqué(s) comme intégré(s).")
            else:
                messages.warning(request, "Aucun BR n'a été mis à jour.")

        params = []
        for key in ['date_debut', 'date_fin', 'numero_br', 'page']:
            value = request.POST.get(key, '').strip()
            if value:
                params.append(f"{key}={value}")
        for magasin in request.POST.getlist('magasin'):
            if magasin:
                params.append(f"magasin={magasin}")
        query = ('?' + '&'.join(params)) if params else ''
        return redirect(f"{reverse('dashboard:liste_br_ecart')}{query}")

    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    codes_magasins = request.GET.getlist('magasin')
    numero_br = request.GET.get('numero_br', '').strip()

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    # Par défaut : 30 derniers jours si aucun filtre
    if not date_debut_parsed and not date_fin_parsed and not numero_br and not codes_magasins:
        from datetime import date as _date, timedelta as _td
        date_fin_parsed = _date.today()
        date_debut_parsed = date_fin_parsed - _td(days=30)

    filtres = {'ic_integre': False}
    if date_debut_parsed:
        filtres['date_br__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_br__lte'] = date_fin_parsed
    if codes_magasins:
        filtres['code_magasin__code__in'] = codes_magasins
    if numero_br:
        filtres['numero_br__icontains'] = numero_br

    brs = BRAsten.objects.filter(**filtres).filter(code_magasin__magasin_br=True).select_related('code_magasin').order_by('-date_br', 'numero_br')
    per_page = int(request.GET.get('per_page', 30))
    if per_page not in [30, 50, 100, 200]:
        per_page = 30
    paginator = Paginator(brs, per_page)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)
    magasins = Magasin.objects.all().order_by('code')

    context = {
        'brs': page_obj,
        'page_obj': page_obj,
        'magasins': magasins,
        'filtres': {
            'date_debut': date_debut or (date_debut_parsed.isoformat() if date_debut_parsed else ''),
            'date_fin': date_fin or (date_fin_parsed.isoformat() if date_fin_parsed else ''),
            'magasin': codes_magasins,
            'numero_br': numero_br,
            'statut_ic': 'non_integre',
        },
        'total': paginator.count,
        'per_page': per_page,
        'per_page_options': [30, 50, 100, 200],
        'titre': "BR en écart",
    }

    context.setdefault('date_debut_val', (context.get('filtres') or {}).get('date_debut', ''))
    context.setdefault('date_fin_val', (context.get('filtres') or {}).get('date_fin', ''))
    return render(request, 'dashboard/liste_br_asten.html', context)


def liste_br_ic(request):
    """Affiche la liste des BR IC"""
    return redirect('dashboard:liste_br_asten')


def detail_br_asten(request, br_id):
    """Affiche le détail d'un BR et permet de modifier son statut et ajouter un avis"""
    from django.contrib import messages
    
    try:
        br = BRAsten.objects.select_related('code_magasin').get(pk=br_id)
        
        # Gérer la modification du statut
        if request.method == 'POST':
            nouveau_statut_ic = request.POST.get('statut_ic', '').strip()
            ic_integre = request.POST.get('ic_integre') == 'on'
            avis = request.POST.get('avis', '').strip()
            
            # Mettre à jour le statut IC
            if nouveau_statut_ic:
                br.statut_ic = nouveau_statut_ic
            br.ic_integre = ic_integre
            br.override_statut_ic = True
            if avis:
                br.avis = avis
            br.save()
            # Recalcul des écarts après changement manuel de statut
            try:
                from ecarts.services import recalculer_ecarts
                recalculer_ecarts()
            except Exception:
                pass
            from django.core.cache import cache as _cache
            _cache.clear()

            messages.success(request, f"Le statut du BR {br.numero_br} a été mis à jour avec succès. Les statistiques ont été recalculées.")
            
            # Récupérer les paramètres de filtres depuis la requête pour préserver les filtres
            date_debut = request.GET.get('date_debut', '')
            date_fin = request.GET.get('date_fin', '')
            magasin = request.GET.getlist('magasin')
            numero_br = request.GET.get('numero_br', '')
            from_dashboard = request.GET.get('from_dashboard', '')
            
            # Si on vient du dashboard, rediriger vers le dashboard pour mettre à jour les stats
            if from_dashboard == '1':
                redirect_url = reverse('dashboard:dashboard')
                params = ['type_donnees=br']
                if date_debut:
                    params.append(f'date_debut={date_debut}')
                if date_fin:
                    params.append(f'date_fin={date_fin}')
                for m in magasin:
                    params.append(f'magasin={m}')
                if params:
                    redirect_url += '?' + '&'.join(params)
                return redirect(redirect_url)
            
            # Sinon, rediriger vers la liste des BR en écart
            redirect_url = reverse('dashboard:liste_br_ecart')
            params = []
            if date_debut:
                params.append(f'date_debut={date_debut}')
            if date_fin:
                params.append(f'date_fin={date_fin}')
            for m in magasin:
                params.append(f'magasin={m}')
            if numero_br:
                params.append(f'numero_br={numero_br}')
            
            if params:
                redirect_url += '?' + '&'.join(params)
            
            return redirect(redirect_url)
        
        from br.models import BRICLigne
        # Lignes IC : match exact (numero_br + commande) ou par commande seule
        lignes_ic_exactes = BRICLigne.objects.filter(
            numero_br=br.numero_br,
            commande_fournisseur=br.commande_fournisseur
        ).order_by('-date_reception') if br.commande_fournisseur else BRICLigne.objects.none()
        lignes_ic_commande = BRICLigne.objects.filter(
            commande_fournisseur=br.commande_fournisseur
        ).exclude(numero_br=br.numero_br).order_by('-date_reception') if br.commande_fournisseur else BRICLigne.objects.none()

        context = {
            'br': br,
            'lignes_ic_exactes': lignes_ic_exactes,
            'lignes_ic_commande': lignes_ic_commande,
        }
        return render(request, 'dashboard/detail_br_asten.html', context)
    except BRAsten.DoesNotExist:
        messages.error(request, "BR introuvable.")
        return redirect('dashboard:liste_br_ecart')


def detail_commande_asten(request, commande_id):
    """Affiche le détail d'une commande Asten"""
    try:
        commande = CommandeAsten.objects.select_related('code_magasin').get(pk=commande_id)
        
        # Vérifier si la commande existe dans Cyrus avec plusieurs critères
        commande_cyrus = CommandeCyrus.objects.filter(
            date_commande=commande.date_commande,
            numero_commande=commande.numero_commande,
            code_magasin=commande.code_magasin
        ).first()
        
        # Recherche alternative : même numéro et magasin mais date différente
        commande_cyrus_alt = None
        if not commande_cyrus:
            commande_cyrus_alt = CommandeCyrus.objects.filter(
                numero_commande=commande.numero_commande,
                code_magasin=commande.code_magasin
            ).exclude(date_commande=commande.date_commande).first()
        
        # Recherche par numéro seulement (sans magasin)
        commande_cyrus_numero = None
        if not commande_cyrus and not commande_cyrus_alt:
            commande_cyrus_numero = CommandeCyrus.objects.filter(
                numero_commande=commande.numero_commande
            ).first()
        
        # Vérifier si un écart existe
        try:
            ecart = commande.ecart
        except:
            ecart = None
        
        # Analyser pourquoi la commande est absente
        raisons_absence = []
        if not commande_cyrus:
            raisons_absence.append("La commande n'existe pas dans Cyrus avec les mêmes critères (date, numéro, magasin)")
            if commande_cyrus_alt:
                raisons_absence.append(f"⚠ Une commande avec le même numéro et magasin existe dans Cyrus mais avec une date différente: {commande_cyrus_alt.date_commande}")
            elif commande_cyrus_numero:
                raisons_absence.append(f"⚠ Une commande avec le même numéro existe dans Cyrus mais pour un autre magasin: {commande_cyrus_numero.code_magasin.code}")
            else:
                raisons_absence.append("Aucune commande avec ce numéro n'a été trouvée dans Cyrus")
        
        context = {
            'commande': commande,
            'commande_cyrus': commande_cyrus,
            'commande_cyrus_alt': commande_cyrus_alt,
            'commande_cyrus_numero': commande_cyrus_numero,
            'ecart': ecart,
            'raisons_absence': raisons_absence,
        }
        return render(request, 'dashboard/detail_commande_asten.html', context)
    except CommandeAsten.DoesNotExist:
        messages.error(request, "Commande introuvable.")
        return redirect('dashboard:liste_commandes_asten')


def detail_commande_cyrus(request, commande_id):
    """Affiche le détail d'une commande Cyrus"""
    try:
        commande = CommandeCyrus.objects.select_related('code_magasin').get(pk=commande_id)
        
        # Vérifier si la commande existe dans Asten
        commande_asten = CommandeAsten.objects.filter(
            date_commande=commande.date_commande,
            numero_commande=commande.numero_commande,
            code_magasin=commande.code_magasin
        ).first()
        
        context = {
            'commande': commande,
            'commande_asten': commande_asten,
        }
        return render(request, 'dashboard/detail_commande_cyrus.html', context)
    except CommandeCyrus.DoesNotExist:
        messages.error(request, "Commande introuvable.")
        return redirect('dashboard:liste_commandes_cyrus')


def detail_commande_legend(request, commande_id):
    """Affiche le détail d'une commande Legend"""
    from legend.models import CommandeLegend
    from gpv.models import CommandeGPV
    from cyrus.models import CommandeCyrus

    try:
        commande = CommandeLegend.objects.get(pk=commande_id)

        # Vérifier si la commande existe dans GPV et Cyrus (comparaison sans code magasin)
        commande_gpv = CommandeGPV.objects.filter(
            date_creation=commande.date_commande,
            numero_commande=commande.numero_commande
        ).first()

        # Fonction de normalisation pour comparer les numéros
        def normalize_numero(numero):
            if not numero:
                return ''
            numero_str = str(numero).strip()
            digits = ''.join(ch for ch in numero_str if ch.isdigit())
            if digits:
                return digits.lstrip('0') or '0'
            return numero_str

        numero_legend_normalise = normalize_numero(commande.numero_commande)
        
        # Chercher dans Cyrus avec normalisation
        commande_cyrus = None
        # Chercher d'abord par date + numéro exact, puis fallback numéro seul
        # On utilise __in sur les candidats proches pour éviter de charger toute la table
        for cyrus_cmd in CommandeCyrus.objects.filter(
            date_commande=commande.date_commande,
            numero_commande__in=CommandeCyrus.objects.filter(
                date_commande=commande.date_commande
            ).values_list('numero_commande', flat=True)
        ):
            if normalize_numero(cyrus_cmd.numero_commande) == numero_legend_normalise:
                commande_cyrus = cyrus_cmd
                break

        if commande_cyrus is None:
            # Fallback : chercher uniquement les numéros qui commencent par les mêmes chiffres
            prefix = numero_legend_normalise[:4] if len(numero_legend_normalise) >= 4 else numero_legend_normalise
            for cyrus_cmd in CommandeCyrus.objects.filter(
                numero_commande__startswith=prefix
            ).values('id', 'numero_commande', 'date_commande', 'code_magasin_id')[:500]:
                if normalize_numero(cyrus_cmd['numero_commande']) == numero_legend_normalise:
                    commande_cyrus = CommandeCyrus.objects.filter(pk=cyrus_cmd['id']).first()
                    break

        # Vérifier s'il y a un écart
        try:
            ecart = commande.ecart
        except Exception:
            ecart = None

        context = {
            'commande': commande,
            'commande_gpv': commande_gpv,
            'commande_cyrus': commande_cyrus,
            'ecart': ecart,
        }
        return render(request, 'dashboard/detail_commande_legend.html', context)
    except CommandeLegend.DoesNotExist:
        messages.error(request, "Commande introuvable.")
        return redirect('dashboard:dashboard')


def detail_ecart_gpv(request, ecart_id):
    """Affiche le détail d'un écart GPV et permet de modifier son statut"""
    from ecarts.models import EcartGPV
    from cyrus.models import CommandeCyrus
    
    try:
        ecart = EcartGPV.objects.select_related('commande_gpv__code_magasin').get(pk=ecart_id)
        
        # Vérifier si la commande existe maintenant dans Cyrus
        existe_cyrus = CommandeCyrus.objects.filter(
            Q(date_commande=ecart.commande_gpv.date_creation) |
            Q(numero_commande=ecart.commande_gpv.numero_commande, code_magasin=ecart.commande_gpv.code_magasin),
            numero_commande=ecart.commande_gpv.numero_commande,
            code_magasin=ecart.commande_gpv.code_magasin
        ).first()
        
        # Gérer la modification du statut
        if request.method == 'POST':
            nouveau_statut = request.POST.get('statut')
            commentaire = request.POST.get('commentaire', '').strip()
            
            if nouveau_statut in ['ouvert', 'resolu', 'ignore', 'quantite_0']:
                # Ne PAS supprimer l'écart, mais le garder avec le statut modifié
                # Cela permet de préserver les modifications manuelles lors du recalcul
                ecart.statut = nouveau_statut
                if commentaire:
                    ecart.commentaire = commentaire
                ecart.save()
                
                if nouveau_statut == 'resolu':
                    messages.success(request, "L'écart a été marqué comme résolu. La commande sera comptée comme intégrée. Les pourcentages seront mis à jour sur le dashboard.")
                elif nouveau_statut == 'ignore':
                    messages.info(request, "L'écart a été marqué comme ignoré. Les pourcentages seront mis à jour sur le dashboard.")
                elif nouveau_statut == 'quantite_0':
                    messages.info(request, "L'écart a été marqué comme 'Quantité 0'. La commande ne sera comptée ni comme intégrée ni comme non intégrée. Les pourcentages seront mis à jour sur le dashboard.")
                else:
                    messages.info(request, "L'écart a été remis à ouvert. Les pourcentages seront mis à jour sur le dashboard.")
                
                # Rediriger vers le dashboard pour que les pourcentages soient recalculés
                type_donnees = request.GET.get('type_donnees', 'commandes_gpv')
                return redirect(f"{reverse('dashboard:dashboard')}?type_donnees={type_donnees}")
        
        context = {
            'ecart': ecart,
            'existe_cyrus': existe_cyrus,
        }
        return render(request, 'dashboard/detail_ecart_gpv.html', context)
    except EcartGPV.DoesNotExist:
        messages.error(request, "Écart introuvable.")
        return redirect('dashboard:dashboard')


def detail_ecart_legend(request, ecart_id):
    """Affiche le détail d'un écart Legend et permet de modifier son statut"""
    from ecarts.models import EcartLegend
    from gpv.models import CommandeGPV
    from cyrus.models import CommandeCyrus

    try:
        ecart = EcartLegend.objects.select_related('commande_legend').get(pk=ecart_id)

        # Vérifier si la commande existe dans GPV (flux Legend → GPV → Cyrus)
        def _norm(n):
            if not n: return ''
            d = ''.join(c for c in str(n).strip() if c.isdigit())
            return d.lstrip('0') or '0' if d else str(n).strip()
        existe_gpv = CommandeGPV.objects.filter(
            numero_commande=ecart.commande_legend.numero_commande
        ).first()
        if existe_gpv is None:
            num_norm = _norm(ecart.commande_legend.numero_commande)
            existe_gpv = CommandeGPV.objects.filter(
                numero_commande__regex=r'^0*' + num_norm + r'$'
            ).first()

        if request.method == 'POST':
            nouveau_statut = request.POST.get('statut')
            commentaire = request.POST.get('commentaire', '').strip()

            if nouveau_statut in ['ouvert', 'resolu', 'ignore', 'quantite_0']:
                # Ne PAS supprimer l'écart, mais le garder avec le statut modifié
                # Cela permet de préserver les modifications manuelles lors du recalcul
                ecart.statut = nouveau_statut
                if commentaire:
                    ecart.commentaire = commentaire
                ecart.save()
                
                if nouveau_statut == 'resolu':
                    messages.success(request, "L'écart a été marqué comme résolu. La commande sera comptée comme intégrée. Les pourcentages seront mis à jour sur le dashboard.")
                elif nouveau_statut == 'ignore':
                    messages.info(request, "L'écart a été marqué comme ignoré. Les pourcentages seront mis à jour sur le dashboard.")
                elif nouveau_statut == 'quantite_0':
                    messages.info(request, "L'écart a été marqué comme 'Quantité 0'. La commande ne sera comptée ni comme intégrée ni comme non intégrée. Les pourcentages seront mis à jour sur le dashboard.")
                else:
                    messages.info(request, "L'écart a été remis à ouvert. Les pourcentages seront mis à jour sur le dashboard.")

                type_donnees = request.GET.get('type_donnees', 'commandes_legend')
                return redirect(f"{reverse('dashboard:dashboard')}?type_donnees={type_donnees}")

        context = {
            'ecart': ecart,
            'existe_gpv': existe_gpv,
        }
        return render(request, 'dashboard/detail_ecart_legend.html', context)
    except EcartLegend.DoesNotExist:
        messages.error(request, "Écart introuvable.")
        return redirect('dashboard:dashboard')




def liste_commandes_gpv(request):
    """Affiche la liste des commandes GPV"""
    from datetime import date, timedelta
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    codes_magasins = request.GET.getlist('magasin')
    numero_commande = request.GET.get('numero_commande', '').strip()
    recherche_magasin = request.GET.get('recherche_magasin', '').strip()

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    if not date_debut_parsed and not date_fin_parsed and not numero_commande and not codes_magasins:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_creation__date__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_creation__date__lte'] = date_fin_parsed
    if codes_magasins:
        filtres['code_magasin__code__in'] = codes_magasins
    if numero_commande:
        filtres['numero_commande__icontains'] = numero_commande
    
    commandes = CommandeGPV.objects.filter(**filtres).select_related(
        'code_magasin'
    ).order_by('-date_creation', 'numero_commande')

    per_page = int(request.GET.get('per_page', 30))
    if per_page not in [30, 50, 100, 200]:
        per_page = 30
    paginator = Paginator(commandes, per_page)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    magasins = Magasin.objects.all().order_by('code')

    context = {
        'commandes': page_obj,
        'page_obj': page_obj,
        'magasins': magasins,
        'filtres': {
            'date_debut': date_debut,
            'date_fin': date_fin,
            'magasin': codes_magasins,
            'numero_commande': numero_commande,
            'recherche_magasin': recherche_magasin,
        },
        'total': paginator.count,
        'per_page': per_page,
        'per_page_options': [30, 50, 100, 200],
    }
    
    context.setdefault('date_debut_val', (context.get('filtres') or {}).get('date_debut', ''))
    context.setdefault('date_fin_val', (context.get('filtres') or {}).get('date_fin', ''))
    return render(request, 'dashboard/liste_commandes_gpv.html', context)


def liste_commandes_legend(request):
    """Affiche la liste des commandes Legend"""
    from datetime import date, timedelta
    # Filtres
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    numero_commande = request.GET.get('numero_commande', '').strip()
    depot_recherche = request.GET.get('depot', '').strip()
    exportee = request.GET.get('exportee', '')

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    # Par défaut : 30 derniers jours si aucun filtre de date ni de numéro
    _has_filtre = date_debut_parsed or date_fin_parsed or numero_commande or depot_recherche
    if not _has_filtre:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_commande__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_commande__lte'] = date_fin_parsed
    if numero_commande:
        filtres['numero_commande__icontains'] = numero_commande
    if exportee == 'oui':
        filtres['exportee'] = True
    elif exportee == 'non':
        filtres['exportee'] = False
    depot_dest_recherche = request.GET.get('depot_dest', '').strip()
    if depot_recherche:
        filtres['depot_origine__icontains'] = depot_recherche
    if depot_dest_recherche:
        filtres['depot_destination__icontains'] = depot_dest_recherche

    commandes = CommandeLegend.objects.filter(**filtres).order_by('-date_commande', 'numero_commande')

    per_page = int(request.GET.get('per_page', 30))
    if per_page not in [30, 50, 100, 200]:
        per_page = 30
    paginator = Paginator(commandes, per_page)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    # Fonction de normalisation pour comparer les numéros de commande
    def normalize_numero(numero):
        """Normalise un numéro de commande pour la comparaison (enlève les zéros en tête)"""
        if not numero:
            return ''
        numero_str = str(numero).strip()
        digits = ''.join(ch for ch in numero_str if ch.isdigit())
        if digits:
            return digits.lstrip('0') or '0'
        return numero_str

    # Préparer les données de comparaison Cyrus avec normalisation
    # Récupérer uniquement les numéros/dates Cyrus pour les commandes de la page courante
    page_numeros_raw = {cmd.numero_commande for cmd in page_obj.object_list}

    cyrus_lookup = set()
    cyrus_numero_lookup = set()

    filtres_cyrus_lookup = {}
    if date_debut_parsed:
        filtres_cyrus_lookup['date_commande__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres_cyrus_lookup['date_commande__lte'] = date_fin_parsed

    for date_cmd, num in CommandeCyrus.objects.filter(
        **filtres_cyrus_lookup,
        numero_commande__in=page_numeros_raw,
    ).values_list('date_commande', 'numero_commande'):
        numero_normalise = normalize_numero(num)
        cyrus_lookup.add((date_cmd, numero_normalise))
        cyrus_numero_lookup.add(numero_normalise)

    # Annoter les objets du page_obj pour l'affichage
    for cmd in page_obj.object_list:
        numero_normalise = normalize_numero(cmd.numero_commande)
        key = (cmd.date_commande, numero_normalise)
        cyrus_present = key in cyrus_lookup or numero_normalise in cyrus_numero_lookup
        cmd.cyrus_present = cyrus_present

    context = {
        'commandes': page_obj,
        'page_obj': page_obj,
        'filtres': {
            'date_debut': date_debut,
            'date_fin': date_fin,
            'numero_commande': numero_commande,
            'depot': depot_recherche,
            'exportee': exportee,
        },
        'total': paginator.count,
        'per_page': per_page,
        'per_page_options': [30, 50, 100, 200],
    }

    context.setdefault('date_debut_val', (context.get('filtres') or {}).get('date_debut', ''))
    context.setdefault('date_fin_val', (context.get('filtres') or {}).get('date_fin', ''))
    return render(request, 'dashboard/liste_commandes_legend.html', context)


def detail_commande_gpv(request, commande_id):
    """Affiche le détail d'une commande GPV"""
    from cyrus.models import CommandeCyrus
    
    try:
        commande = CommandeGPV.objects.select_related('code_magasin').get(pk=commande_id)
        
        # Vérifier si la commande existe dans Cyrus
        commande_cyrus = CommandeCyrus.objects.filter(
            Q(date_commande=commande.date_creation) |
            Q(numero_commande=commande.numero_commande, code_magasin=commande.code_magasin),
            numero_commande=commande.numero_commande,
            code_magasin=commande.code_magasin
        ).first()
        
        # Recherche alternative : même numéro et magasin mais date différente
        commande_cyrus_alt = None
        if not commande_cyrus:
            commande_cyrus_alt = CommandeCyrus.objects.filter(
                numero_commande=commande.numero_commande,
                code_magasin=commande.code_magasin
            ).exclude(date_commande=commande.date_creation).first()
        
        # Recherche par numéro seulement (sans magasin)
        commande_cyrus_numero = None
        if not commande_cyrus and not commande_cyrus_alt:
            commande_cyrus_numero = CommandeCyrus.objects.filter(
                numero_commande=commande.numero_commande
            ).first()
        
        # Vérifier s'il y a un écart
        ecart = None
        try:
            ecart = commande.ecart
        except:
            pass
        
        # Analyser pourquoi la commande est absente
        raisons_absence = []
        statut_gpv = (commande.statut or '').strip().upper()
        doit_etre_dans_cyrus = (statut_gpv == 'TRANSMISE' or statut_gpv == 'TRANSMIS')
        
        if not commande_cyrus:
            if doit_etre_dans_cyrus:
                raisons_absence.append("La commande n'existe pas dans Cyrus avec les mêmes critères (date, numéro, magasin)")
                if commande_cyrus_alt:
                    raisons_absence.append(f"⚠ Une commande avec le même numéro et magasin existe dans Cyrus mais avec une date différente: {commande_cyrus_alt.date_commande}")
                elif commande_cyrus_numero:
                    raisons_absence.append(f"⚠ Une commande avec le même numéro existe dans Cyrus mais pour un autre magasin: {commande_cyrus_numero.code_magasin.code}")
                else:
                    raisons_absence.append("Aucune commande avec ce numéro n'a été trouvée dans Cyrus")
            else:
                raisons_absence.append(f"Le statut de la commande GPV est '{commande.statut}', donc elle ne doit pas être dans Cyrus (seules les commandes 'Transmise' doivent être dans Cyrus)")
        
        context = {
            'commande': commande,
            'commande_cyrus': commande_cyrus,
            'commande_cyrus_alt': commande_cyrus_alt,
            'commande_cyrus_numero': commande_cyrus_numero,
            'ecart': ecart,
            'raisons_absence': raisons_absence,
            'doit_etre_dans_cyrus': doit_etre_dans_cyrus,
        }
        return render(request, 'dashboard/detail_commande_gpv.html', context)
    except CommandeGPV.DoesNotExist:
        messages.error(request, "Commande introuvable.")
        return redirect('dashboard:liste_commandes_gpv')


def historique_imports(request):
    """Affiche l'historique des imports de fichiers de commandes"""
    from core.permissions import user_has_perm
    if not user_has_perm(request.user, 'configurer_systeme'):
        messages.error(request, "Accès non autorisé.")
        return redirect('dashboard:dashboard')
    type_fichier = request.GET.get('type_fichier', '')
    statut = request.GET.get('statut', '')
    date_debut = request.GET.get('date_debut', '')
    date_fin = request.GET.get('date_fin', '')

    queryset = ImportFichier.objects.all()

    if type_fichier:
        queryset = queryset.filter(type_fichier=type_fichier)
    if statut:
        queryset = queryset.filter(statut=statut)
    if date_debut:
        try:
            from datetime import datetime
            queryset = queryset.filter(date_import__date__gte=datetime.strptime(date_debut, '%Y-%m-%d').date())
        except ValueError:
            pass
    if date_fin:
        try:
            from datetime import datetime
            queryset = queryset.filter(date_import__date__lte=datetime.strptime(date_fin, '%Y-%m-%d').date())
        except ValueError:
            pass
    
    # Pagination
    paginator = Paginator(queryset, 50)
    page_obj = paginator.get_page(request.GET.get('page'))
    
    # Statistiques globales
    total_imports = ImportFichier.objects.count()
    imports_termines = ImportFichier.objects.filter(statut='termine').count()
    imports_erreur = ImportFichier.objects.filter(statut='erreur').count()
    imports_en_cours = ImportFichier.objects.filter(statut='en_cours').count()
    
    # Derniers imports par type
    derniers_imports = {}
    for type_f in ['asten', 'cyrus', 'gpv', 'legend', 'br_asten', 'br_ic']:
        dernier = ImportFichier.objects.filter(type_fichier=type_f).first()
        if dernier:
            derniers_imports[type_f] = dernier
    
    context = {
        'page_obj': page_obj,
        'type_fichier': type_fichier,
        'statut': statut,
        'date_debut': date_debut,
        'date_fin': date_fin,
        'stats': {
            'total': total_imports,
            'termines': imports_termines,
            'erreur': imports_erreur,
            'en_cours': imports_en_cours,
        },
        'derniers_imports': derniers_imports,
        'type_choices': ImportFichier.TYPE_CHOICES,
        'statut_choices': [
            ('en_cours', 'En cours'),
            ('termine', 'Terminé'),
            ('erreur', 'Erreur'),
        ],
    }
    return render(request, 'dashboard/historique_imports.html', context)


def configuration_systeme(request):
    from core.permissions import get_user_role, user_has_perm
    role = get_user_role(request.user)
    peut_configurer_systeme    = role == 'superadmin'
    peut_configurer_integration = role == 'superadmin' or user_has_perm(request.user, 'configurer_integration')

    if not peut_configurer_systeme and not peut_configurer_integration:
        messages.error(request, "Accès non autorisé.")
        return redirect('dashboard:dashboard')

    config_path = Path(settings.BASE_DIR) / 'config.env'

    CHAMPS_IA = [
        ('GEMINI_API_KEY',       'Clé API Gemini',          'password'),
        ('GEMINI_MODEL_DEFAULT', 'Modèle Gemini',           'text'),
        ('NVIDIA_API_KEY',       'Clé API NVIDIA',          'password'),
        ('NVIDIA_MODEL_DEFAULT', 'Modèle NVIDIA',           'text'),
    ]

    CHAMPS = [
        ('MEDIA_ROOT',                  'Dossier média racine',             'folder'),
        ('DOSSIER_COMMANDES_ASTEN',     'Commandes Asten',                  'folder'),
        ('DOSSIER_COMMANDES_CYRUS',     'Commandes Cyrus',                  'folder'),
        ('DOSSIER_COMMANDES_GPV',       'Commandes GPV',                    'folder'),
        ('DOSSIER_COMMANDES_LEGEND',    'Commandes Legend',                 'folder'),
        ('DOSSIER_BR_ASTEN',            'Bons de réception Asten',          'folder'),
        ('DOSSIER_BR_IC',               'Bons de réception IC',             'folder'),
        ('DOSSIER_ANOMALIE_BR',         'Anomalies BR ASTEN/IC',            'folder'),
        ('DOSSIER_FACTURES_ASTEN',      'Factures Asten (CSV)',             'folder'),
        ('DOSSIER_FACTURES_ASTEN_BACKUP','Factures Asten (Backup SMB)',     'smb'),
        ('DOSSIER_FACTURES_SAGE',       'Factures Sage (Archive)',          'smb'),
        ('FACTURES_SAGE_PREFIX',        'Préfixe fichiers Sage',            'text'),
        ('DOSSIER_VERSIONS_ASTEN',      'Versions Asten (Backup)',          'folder'),
    ]

    CHAMPS_SOURCES_SMB = [
        ('SOURCE_SMB_COMMANDES_ASTEN',  'Source SMB — Commandes Asten',     'smb'),
        ('SOURCE_SMB_COMMANDES_CYRUS',  'Source SMB — Commandes Cyrus',     'smb'),
        ('SOURCE_SMB_COMMANDES_GPV',    'Source SMB — Commandes GPV',       'smb'),
        ('SOURCE_SMB_COMMANDES_LEGEND', 'Source SMB — Commandes Legend',    'smb'),
        ('SOURCE_SMB_BR_IC',            'Source SMB — BR IC',               'smb'),
        ('SOURCE_SMB_BR_ASTEN',         'Source SMB — BR Asten',            'smb'),
        ('SOURCE_SMB_ANOMALIE_BR',      'Source SMB — Anomalies BR',        'smb'),
        ('SOURCE_SMB_FACTURE_ASTEN',    'Source SMB — Factures Asten',      'smb'),
        ('SOURCE_SMB_FACTURE_CYRUS',    'Source SMB — Factures Cyrus',      'smb'),
        ('INTERVALLE_RUN_AUTO_MINUTES', 'Intervalle copie SMB → media (minutes) — pilote aussi le compteur "Prochain import"', 'text'),
    ]

    # Lire le fichier config.env
    def read_config():
        vals = {}
        if config_path.exists():
            for line in config_path.read_text(encoding='utf-8').splitlines():
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, _, v = line.partition('=')
                    vals[k.strip()] = v.strip()
        return vals

    # Écrire une clé dans config.env
    def update_config(key, value):
        content = config_path.read_text(encoding='utf-8') if config_path.exists() else ''
        lines = content.splitlines()
        found = False
        new_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(f'{key}=') or stripped.startswith(f'{key} ='):
                new_lines.append(f'{key}={value}')
                found = True
            else:
                new_lines.append(line)
        if not found:
            new_lines.append(f'{key}={value}')
        config_path.write_text('\n'.join(new_lines) + '\n', encoding='utf-8')

    from entree_journal.models import TypeFichierConfig, TYPES_CONNUS, ErreurIgnoreeConfig, PATTERNS_IGNORES_CONNUS

    if request.method == 'POST':
        action = request.POST.get('action', 'config')

        if action == 'types_fichiers':
            if not peut_configurer_integration:
                messages.error(request, "Permission insuffisante.")
                return redirect('dashboard:configuration_systeme')
            TypeFichierConfig.get_types_actifs()
            for key in TYPES_CONNUS:
                actif = request.POST.get(f'type_{key}') == '1'
                TypeFichierConfig.objects.filter(type_key=key).update(actif=actif)
            messages.success(request, "Configuration des types de fichiers enregistrée.")
            return redirect('dashboard:configuration_systeme')

        if action == 'erreurs_ignorees':
            if not peut_configurer_integration:
                messages.error(request, "Permission insuffisante.")
                return redirect('dashboard:configuration_systeme')
            ErreurIgnoreeConfig.get_patterns_ignores()
            for pattern in PATTERNS_IGNORES_CONNUS:
                comptabilise = request.POST.get(f'pattern_{pattern}') == '1'
                ErreurIgnoreeConfig.objects.filter(pattern=pattern).update(ignorer=not comptabilise)
            # Mettre à jour aussi les patterns découverts automatiquement
            for e in ErreurIgnoreeConfig.objects.exclude(pattern__in=list(PATTERNS_IGNORES_CONNUS.keys())):
                comptabilise = request.POST.get(f'pattern_{e.pattern}') == '1'
                e.ignorer = not comptabilise
                e.save()
            messages.success(request, "Configuration des erreurs enregistrée.")
            return redirect('dashboard:configuration_systeme')

        if action == 'ia':
            if not peut_configurer_systeme:
                messages.error(request, "Permission insuffisante.")
                return redirect('dashboard:configuration_systeme')
            try:
                provider = request.POST.get('AI_PROVIDER', 'gemini').strip()
                if provider in ('gemini', 'nvidia'):
                    update_config('AI_PROVIDER', provider)
                    setattr(settings, 'AI_PROVIDER', provider)
                for key, label, _ in CHAMPS_IA:
                    new_val = request.POST.get(key, '').strip()
                    if new_val:
                        update_config(key, new_val)
                        setattr(settings, key, new_val)
                        if key == 'GEMINI_MODEL_DEFAULT':
                            setattr(settings, 'GEMINI_MODEL', new_val)
                        elif key == 'NVIDIA_MODEL_DEFAULT':
                            setattr(settings, 'NVIDIA_MODEL', new_val)
                messages.success(request, "Configuration IA enregistrée.")
            except PermissionError:
                messages.error(request, f"Impossible d'écrire dans config.env — vérifiez les permissions du fichier sur le serveur (chown/chmod).")
            except Exception as e:
                messages.error(request, f"Erreur lors de la sauvegarde : {e}")
            return redirect('dashboard:configuration_systeme')

        if action == 'article_commandable':
            if not peut_configurer_integration:
                messages.error(request, "Permission insuffisante.")
                return redirect('dashboard:configuration_systeme')
            auto_corriger = request.POST.get('AUTO_CORRIGER_KO') == '1'
            update_config('AUTO_CORRIGER_KO', '1' if auto_corriger else '0')
            if auto_corriger:
                messages.success(request, "Correction automatique des KO activée — s'exécutera après chaque contrôle de conformité.")
            else:
                messages.success(request, "Correction automatique des KO désactivée.")
            return redirect('dashboard:configuration_systeme')

        vals = read_config()
        changed = []
        for key, label, _ in CHAMPS + CHAMPS_SOURCES_SMB:
            new_val = request.POST.get(key, '').strip()
            if new_val != vals.get(key, ''):
                update_config(key, new_val)
                # Recharger en mémoire immédiatement
                setattr(settings, key, new_val)
                # Recalculer les _PATH si besoin
                path_attr = key + '_PATH'
                if hasattr(settings, path_attr):
                    from verification_commande.settings import get_dossier_path
                    setattr(settings, path_attr, get_dossier_path(new_val))
                changed.append(label)
        if changed:
            messages.success(request, f"Enregistré : {', '.join(changed)}")
        else:
            messages.info(request, "Aucune modification détectée.")
        return redirect('dashboard:configuration_systeme')

    vals = read_config()
    def get_default(key):
        val = getattr(settings, key, None)
        if val is not None:
            return str(val)
        return ''
    champs_ctx    = [{'key': k, 'label': l, 'type': t, 'value': vals.get(k) or get_default(k)} for k, l, t in CHAMPS]
    champs_ia_ctx = [{'key': k, 'label': l, 'type': t, 'value': vals.get(k) or get_default(k)} for k, l, t in CHAMPS_IA]
    champs_sources_smb_ctx = [{'key': k, 'label': l, 'type': t, 'value': vals.get(k) or get_default(k)} for k, l, t in CHAMPS_SOURCES_SMB]

    # Charger config types fichiers + erreurs ignorées en arrière-plan
    import threading as _th
    def _init_configs():
        TypeFichierConfig.get_types_actifs()
        ErreurIgnoreeConfig.get_patterns_ignores()
        ErreurIgnoreeConfig.decouvrir_nouveaux_patterns()
    _th.Thread(target=_init_configs, daemon=True).start()
    types_fichiers_ctx = list(TypeFichierConfig.objects.order_by('type_key'))
    erreurs_ignorees_ctx = list(ErreurIgnoreeConfig.objects.order_by('ignorer', 'pattern'))

    ai_provider = vals.get('AI_PROVIDER') or get_default('AI_PROVIDER') or 'gemini'
    auto_corriger_ko = vals.get('AUTO_CORRIGER_KO') == '1'

    return render(request, 'dashboard/configuration_systeme.html', {
        'champs': champs_ctx,
        'champs_ia': champs_ia_ctx,
        'champs_sources_smb': champs_sources_smb_ctx,
        'ai_provider': ai_provider,
        'types_fichiers': types_fichiers_ctx,
        'erreurs_ignorees': erreurs_ignorees_ctx,
        'auto_corriger_ko': auto_corriger_ko,
        'peut_configurer_systeme':    peut_configurer_systeme,
        'peut_configurer_integration': peut_configurer_integration,
    })


def gestion_magasins(request):
    """
    Page de gestion des magasins.
    Permet d'ajouter / modifier / supprimer un magasin.
    Les magasins sont ensuite visibles dans tous les filtres (commandes, BR, remontées, etc.).
    """
    from core.permissions import user_has_perm
    if not user_has_perm(request.user, 'gerer_magasins'):
        messages.error(request, "Accès non autorisé.")
        return redirect('dashboard:dashboard')
    # Code du magasin en édition (pour pré‑remplir le formulaire)
    edit_code = request.GET.get('edit')
    magasin_edit = None
    if edit_code:
        magasin_edit = Magasin.objects.filter(code=edit_code).first()

    if request.method == 'POST':
        action = request.POST.get('action') or 'create'
        code = (request.POST.get('code') or '').strip()
        nom = (request.POST.get('nom') or '').strip()

        if action == 'delete':
            if not code:
                messages.error(request, "Code magasin manquant pour la suppression.")
            else:
                try:
                    Magasin.objects.get(code=code).delete()
                    messages.success(request, f"Magasin {code} supprimé avec succès.")
                    return redirect('dashboard:gestion_magasins')
                except Magasin.DoesNotExist:
                    messages.error(request, "Magasin introuvable.")
                except ProtectedError:
                    messages.error(
                        request,
                        "Impossible de supprimer ce magasin car il est déjà utilisé dans des commandes, BR ou tickets."
                    )
        elif action == 'update':
            original_code = (request.POST.get('original_code') or '').strip()
            if not original_code or not nom:
                messages.error(request, "Le nom du magasin est obligatoire pour la modification.")
            else:
                try:
                    magasin = Magasin.objects.get(code=original_code)
                    magasin.nom = nom
                    magasin.prononciation_voix = (request.POST.get('prononciation_voix') or '').strip() or None
                    magasin.full_asten = request.POST.get('full_asten') == '1'
                    magasin.magasin_asten = request.POST.get('magasin_asten') == '1'
                    magasin.magasin_br = request.POST.get('magasin_br') == '1'
                    magasin.controle_conformite = request.POST.get('controle_conformite') == '1'
                    nouvel_exclu = request.POST.get('exclure_factures') == '1'
                    ancien_exclu = magasin.exclure_factures
                    magasin.exclure_factures = nouvel_exclu
                    magasin.save()
                    if nouvel_exclu and not ancien_exclu:
                        from django.db import connection as _c
                        with _c.cursor() as cur:
                            cur.execute("""
                                INSERT INTO imports_factureecartstatut (cle_facture, dfac_str, cidc, statut, note, date_modif)
                                SELECT cle_facture, dfac_str, cidc, 'ignore', 'Magasin exclu', NOW()
                                FROM mv_factures_joined
                                WHERE cidc = %s AND statut_effectif = 'non_integre'
                                ON CONFLICT (cle_facture, dfac_str, cidc) DO UPDATE SET statut = 'ignore', date_modif = NOW()
                            """, [original_code])
                        with _c.cursor() as cur:
                            cur.execute("SET lock_timeout = '30s'")
                            cur.execute('REFRESH MATERIALIZED VIEW mv_factures_joined')
                    messages.success(request, f"Magasin {original_code} mis à jour avec succès.")
                    return redirect('dashboard:gestion_magasins')
                except Magasin.DoesNotExist:
                    messages.error(request, "Magasin introuvable pour la modification.")
        elif action == 'toggle_full_asten':
            # Cocher ou décocher tous les magasins d'un coup
            val = request.POST.get('full_asten_val') == '1'
            Magasin.objects.all().update(full_asten=val)
            label = "cochés" if val else "décochés"
            messages.success(request, f"Tous les magasins ont été {label} (Full Asten).")
            return redirect('dashboard:gestion_magasins')
        elif action == 'toggle_magasin_asten':
            val = request.POST.get('magasin_asten_val') == '1'
            Magasin.objects.all().update(magasin_asten=val)
            label = "cochés" if val else "décochés"
            messages.success(request, f"Tous les magasins ont été {label} (Magasin Asten).")
            return redirect('dashboard:gestion_magasins')
        elif action == 'toggle_magasin_br':
            val = request.POST.get('magasin_br_val') == '1'
            Magasin.objects.all().update(magasin_br=val)
            label = "cochés" if val else "décochés"
            messages.success(request, f"Tous les magasins ont été {label} (Magasin BR).")
            return redirect('dashboard:gestion_magasins')
        elif action == 'toggle_controle_conformite':
            val = request.POST.get('controle_conformite_val') == '1'
            Magasin.objects.all().update(controle_conformite=val)
            label = "cochés" if val else "décochés"
            messages.success(request, f"Tous les magasins ont été {label} (Contrôle conformité).")
            return redirect('dashboard:gestion_magasins')
        elif action == 'toggle_one':
            # Basculer Full Asten ou exclure_factures d'un seul magasin (appel AJAX)
            field = request.POST.get('field', 'full_asten')
            if code:
                try:
                    magasin = Magasin.objects.get(code=code)
                    if field == 'exclure_factures':
                        magasin.exclure_factures = not magasin.exclure_factures
                        magasin.save()
                        nb_ignores = 0
                        if magasin.exclure_factures:
                            # Ignorer toutes les factures non intégrées de ce magasin
                            from django.db import connection as _c
                            from django.utils import timezone
                            with _c.cursor() as cur:
                                cur.execute("""
                                    INSERT INTO imports_factureecartstatut (cle_facture, dfac_str, cidc, statut, note, date_modif)
                                    SELECT cle_facture, dfac_str, cidc, 'ignore', 'Magasin exclu', NOW()
                                    FROM mv_factures_joined
                                    WHERE cidc = %s AND statut_effectif = 'non_integre'
                                    ON CONFLICT (cle_facture, dfac_str, cidc) DO UPDATE SET statut = 'ignore', date_modif = NOW()
                                """, [code])
                                nb_ignores = cur.rowcount
                            with _c.cursor() as cur:
                                cur.execute("SET lock_timeout = '30s'")
                                cur.execute('REFRESH MATERIALIZED VIEW mv_factures_joined')
                        from django.http import JsonResponse
                        return JsonResponse({'ok': True, 'exclure_factures': magasin.exclure_factures, 'nb_ignores': nb_ignores})
                    elif field == 'magasin_asten':
                        magasin.magasin_asten = not magasin.magasin_asten
                        magasin.save()
                        from django.http import JsonResponse
                        return JsonResponse({'ok': True, 'magasin_asten': magasin.magasin_asten})
                    elif field == 'magasin_br':
                        magasin.magasin_br = not magasin.magasin_br
                        magasin.save()
                        from django.http import JsonResponse
                        return JsonResponse({'ok': True, 'magasin_br': magasin.magasin_br})
                    elif field == 'controle_conformite':
                        magasin.controle_conformite = not magasin.controle_conformite
                        magasin.save()
                        from django.http import JsonResponse
                        return JsonResponse({'ok': True, 'controle_conformite': magasin.controle_conformite})
                    else:
                        magasin.full_asten = not magasin.full_asten
                        magasin.save()
                        from django.http import JsonResponse
                        return JsonResponse({'ok': True, 'full_asten': magasin.full_asten})
                except Magasin.DoesNotExist:
                    from django.http import JsonResponse
                    return JsonResponse({'ok': False}, status=404)
        else:
            # Création d'un nouveau magasin
            if not code or not nom:
                messages.error(request, "Le code et le nom du magasin sont obligatoires.")
            elif len(code) > 10:
                messages.error(request, "Le code du magasin ne doit pas dépasser 10 caractères.")
            else:
                try:
                    full_asten = request.POST.get('full_asten') == '1'
                    exclure_factures = request.POST.get('exclure_factures') == '1'
                    magasin_asten = request.POST.get('magasin_asten') == '1'
                    magasin_br = request.POST.get('magasin_br') == '1'
                    controle_conformite = request.POST.get('controle_conformite') == '1'
                    prononciation_voix = (request.POST.get('prononciation_voix') or '').strip() or None
                    Magasin.objects.create(code=code, nom=nom, prononciation_voix=prononciation_voix, full_asten=full_asten, exclure_factures=exclure_factures, magasin_asten=magasin_asten, magasin_br=magasin_br, controle_conformite=controle_conformite)
                    messages.success(request, f"Magasin {code} - {nom} ajouté avec succès.")
                    return redirect('dashboard:gestion_magasins')
                except IntegrityError:
                    messages.error(request, f"Un magasin avec le code {code} existe déjà.")

    magasins = Magasin.objects.all().order_by('code')
    return render(
        request,
        'dashboard/gestion_magasins.html',
        {
            'magasins':      magasins,
            'magasin_edit':  magasin_edit,
            'nb_full_asten': magasins.filter(full_asten=True).count(),
            'nb_magasin_asten': magasins.filter(magasin_asten=True).count(),
            'nb_magasin_br': magasins.filter(magasin_br=True).count(),
            'nb_controle_conformite': magasins.filter(controle_conformite=True).count(),
        },
    )


def gestion_utilisateurs(request):
    """Liste des utilisateurs."""
    from django.contrib.auth.models import User
    from core.permissions import get_user_role, user_has_perm

    if not user_has_perm(request.user, 'gerer_utilisateurs'):
        messages.error(request, "Accès réservé aux administrateurs.")
        return redirect('dashboard:dashboard')

    role = get_user_role(request.user)

    # Désactiver / réactiver
    if request.method == 'POST' and request.POST.get('action') == 'toggle_active' and role in ('admin', 'superadmin'):
        user_id = request.POST.get('user_id')
        try:
            u = User.objects.get(pk=user_id)
            if u == request.user:
                messages.error(request, "Impossible de modifier votre propre compte.")
            else:
                u.is_active = not u.is_active
                u.save()
                etat = "réactivé" if u.is_active else "désactivé"
                messages.success(request, f"Utilisateur '{u.username}' {etat}.")
        except User.DoesNotExist:
            messages.error(request, "Utilisateur introuvable.")
        return redirect('dashboard:gestion_utilisateurs')

    # Suppression
    if request.method == 'POST' and request.POST.get('action') == 'delete' and role == 'superadmin':
        user_id = request.POST.get('user_id')
        try:
            u = User.objects.get(pk=user_id)
            if u == request.user:
                messages.error(request, "Impossible de supprimer votre propre compte.")
            else:
                nom = u.username
                u.delete()
                messages.success(request, f"Utilisateur '{nom}' supprimé.")
        except User.DoesNotExist:
            messages.error(request, "Utilisateur introuvable.")
        return redirect('dashboard:gestion_utilisateurs')

    users = User.objects.select_related('profile').prefetch_related('profile__permissions').order_by('username')
    return render(request, 'dashboard/gestion_utilisateurs.html', {
        'users': users,
        'current_role': role,
    })


def creer_utilisateur(request):
    """Page de création d'un nouvel utilisateur."""
    from django.contrib.auth.models import User
    from core.permissions import get_user_role, user_has_perm

    if not user_has_perm(request.user, 'gerer_utilisateurs'):
        messages.error(request, "Accès réservé aux administrateurs.")
        return redirect('dashboard:dashboard')

    role = get_user_role(request.user)

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        new_role = request.POST.get('role', 'user')
        if role != 'superadmin' and new_role != 'user':
            messages.error(request, "Vous ne pouvez créer que des comptes 'Utilisateur'.")
        elif not username or not password:
            messages.error(request, "Nom d'utilisateur et mot de passe obligatoires.")
        elif User.objects.filter(username=username).exists():
            messages.error(request, f"L'utilisateur '{username}' existe déjà.")
        else:
            user = User.objects.create_user(username=username, password=password)
            profile = user.profile
            profile.role = new_role
            profile.must_change_password = True
            profile.save()
            # Mettre à jour le hash de session de l'admin pour éviter son invalidation
            from django.contrib.auth import update_session_auth_hash
            update_session_auth_hash(request, request.user)
            messages.success(request, f"Utilisateur '{username}' créé.")
            return redirect('dashboard:permissions_utilisateur', user_id=user.pk)

    return render(request, 'dashboard/creer_utilisateur.html', {
        'current_role': role,
    })


def permissions_utilisateur(request, user_id):
    """Page de gestion des permissions d'un utilisateur."""
    from django.contrib.auth.models import User
    from core.models import UserProfile, AppPermission
    from core.permissions import get_user_role, user_has_perm

    if not user_has_perm(request.user, 'gerer_utilisateurs'):
        messages.error(request, "Accès réservé aux administrateurs.")
        return redirect('dashboard:dashboard')

    role = get_user_role(request.user)

    try:
        u = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        messages.error(request, "Utilisateur introuvable.")
        return redirect('dashboard:gestion_utilisateurs')

    profile, _ = UserProfile.objects.get_or_create(user=u)

    if request.method == 'POST':
        if role != 'superadmin':
            messages.error(request, "Action réservée au Super-Admin.")
            return redirect('dashboard:permissions_utilisateur', user_id=user_id)

        # Modifier les infos du compte
        if request.POST.get('action') == 'edit_info':
            new_username = request.POST.get('username', '').strip()
            new_first_name = request.POST.get('first_name', '').strip()
            new_last_name = request.POST.get('last_name', '').strip()
            new_email = request.POST.get('email', '').strip()
            if not new_username:
                messages.error(request, "Le nom d'utilisateur est obligatoire.")
            elif new_username != u.username and User.objects.filter(username=new_username).exists():
                messages.error(request, f"Le nom d'utilisateur '{new_username}' est déjà pris.")
            else:
                u.username = new_username
                u.first_name = new_first_name
                u.last_name = new_last_name
                u.email = new_email
                u.save()
                messages.success(request, f"Informations de '{new_username}' mises à jour.")
            return redirect('dashboard:permissions_utilisateur', user_id=user_id)

        # Réinitialisation mot de passe
        if request.POST.get('action') == 'reset_password':
            nouveau_mdp = request.POST.get('nouveau_mdp', '').strip()
            if len(nouveau_mdp) < 6:
                messages.error(request, "Le mot de passe doit contenir au moins 6 caractères.")
            else:
                u.set_password(nouveau_mdp)
                u.save()
                # Si l'admin change son propre mot de passe, garder sa session active
                from django.contrib.auth import update_session_auth_hash
                if u == request.user:
                    update_session_auth_hash(request, u)
                messages.success(request, f"Mot de passe de '{u.username}' réinitialisé.")
            return redirect('dashboard:permissions_utilisateur', user_id=user_id)

        new_role = request.POST.get('role', 'user')
        profile.role = new_role
        profile.save()
        if new_role != 'superadmin':
            codes = request.POST.getlist('permissions')
            perms = AppPermission.objects.filter(code__in=codes)
            profile.permissions.set(perms)
        messages.success(request, f"Permissions de '{u.username}' mises à jour.")
        return redirect('dashboard:gestion_utilisateurs')

    all_permissions = AppPermission.objects.all()
    user_perm_codes = set(profile.permissions.values_list('code', flat=True))
    return render(request, 'dashboard/permissions_utilisateur.html', {
        'u': u,
        'profile': profile,
        'current_role': role,
        'all_permissions': all_permissions,
        'user_perm_codes': user_perm_codes,
    })


def preferences_utilisateur(request):
    """Préférences utilisateur — changement de mot de passe."""
    if request.method == 'POST':
        ancien = request.POST.get('ancien_mdp', '')
        nouveau = request.POST.get('nouveau_mdp', '')
        confirm = request.POST.get('confirm_mdp', '')
        if not request.user.check_password(ancien):
            messages.error(request, "Mot de passe actuel incorrect.")
        elif len(nouveau) < 6:
            messages.error(request, "Le nouveau mot de passe doit contenir au moins 6 caractères.")
        elif nouveau != confirm:
            messages.error(request, "Les deux mots de passe ne correspondent pas.")
        else:
            request.user.set_password(nouveau)
            request.user.save()
            from django.contrib.auth import update_session_auth_hash
            update_session_auth_hash(request, request.user)
            messages.success(request, "Mot de passe modifié avec succès.")
            return redirect('dashboard:preferences_utilisateur')
    return render(request, 'dashboard/preferences_utilisateur.html', {})


def _section_to_source(section):
    """Convertit la section du rapport en source pour _get_top5_magasins."""
    return {
        'commandes': None,          # toutes les sources
        'br':        'br',
        'factures':  None,          # pas de top magasin pertinent
        'versions':  None,
        'remontees': 'remontees',   # top remontées par magasin
    }.get(section, None)


def rapport_global(request):
    """Page de rapports avec stats, récaps et exports CSV par période."""
    import json
    import csv
    from datetime import date, timedelta
    from django.http import HttpResponse
    from django.db.models import Count, Q
    from tickets.models import Ticket
    from imports.models import FactureBackupCyrus, FactureSage, FactureEcartStatut, VersionAstenSnap

    today = date.today()
    periode = request.GET.get('periode', 'mois')
    section = request.GET.get('section', 'commandes')
    date_debut_str = request.GET.get('date_debut', '')
    date_fin_str = request.GET.get('date_fin', '')

    if periode == 'aujourd_hui':
        date_debut = date_fin = today
    elif periode == 'semaine':
        date_debut = today - timedelta(days=today.weekday())
        date_fin = today
    elif periode == '3mois':
        date_debut = today - timedelta(days=90)
        date_fin = today
    elif periode == 'annee':
        date_debut = date(today.year, 1, 1)
        date_fin = today
    elif periode == 'custom':
        date_debut = parse_date(date_debut_str) or today - timedelta(days=30)
        date_fin = parse_date(date_fin_str) or today
    else:  # mois (default)
        date_debut = today - timedelta(days=30)
        date_fin = today

    # ---- COMMANDES ----
    asten_qs = CommandeAsten.objects.filter(date_commande__gte=date_debut, date_commande__lte=date_fin)
    cyrus_qs = CommandeCyrus.objects.filter(date_commande__gte=date_debut, date_commande__lte=date_fin)
    gpv_qs = CommandeGPV.objects.filter(date_creation__date__gte=date_debut, date_creation__date__lte=date_fin)
    legend_qs = CommandeLegend.objects.filter(date_commande__gte=date_debut, date_commande__lte=date_fin)

    # ~20 requêtes agrégées (commandes/BR/factures backup/écarts/versions/tickets)
    # recalculées à chaque visite de cette page, sans aucun cache — jusqu'à 1 an
    # de données en mode "annee". Mis en cache 90s par (periode, date_debut,
    # date_fin) ; les querysets ci-dessus restent toujours recréés hors cache
    # (paresseux, nécessaires pour l'export CSV plus bas, qui lui reste toujours
    # recalculé à la demande sans passer par ce cache).
    from django.core.cache import cache as _cache_rg
    _ck_rg = f'rapport_global_{periode}_{date_debut}_{date_fin}'
    _cached_rg = _cache_rg.get(_ck_rg)

    if _cached_rg is not None:
        (cmd_totaux, cmd_total, cmd_par_magasin, gpv_par_magasin, legend_par_depot,
         cmd_par_jour, br_total, br_integrees, br_non_integrees, br_par_magasin,
         br_par_jour, backup_total, backup_generales, backup_promos, backup_par_magasin,
         ecart_integre, ecart_non_integre, ecart_ignore, ecart_total,
         versions_total, versions_ok, versions_warning, versions_error,
         versions_par_jour, versions_recentes,
         tickets_total, tickets_ouverts, tickets_resolus, tickets_par_statut,
         tickets_par_type, tickets_par_urgence, tickets_par_magasin, tickets_par_jour,
        ) = _cached_rg
    else:
        cmd_totaux = {
            'asten': asten_qs.count(),
            'cyrus': cyrus_qs.count(),
            'gpv': gpv_qs.count(),
            'legend': legend_qs.count(),
        }
        cmd_total = sum(cmd_totaux.values())

        cmd_par_magasin = list(
            asten_qs.values('code_magasin__code', 'code_magasin__nom')
            .annotate(total=Count('id')).order_by('-total')[:10]
        )
        gpv_par_magasin = list(
            gpv_qs.values('code_magasin__code', 'code_magasin__nom')
            .annotate(total=Count('id')).order_by('-total')[:10]
        )
        legend_par_depot = list(
            legend_qs.values('depot_destination')
            .annotate(total=Count('id')).order_by('-total')[:10]
        )

        cmd_par_jour = list(
            asten_qs.values('date_commande').annotate(total=Count('id')).order_by('date_commande')
        )

        # ---- BR ----
        br_qs = BRAsten.objects.filter(date_br__gte=date_debut, date_br__lte=date_fin)
        br_total = br_qs.count()
        br_integrees = br_qs.filter(ic_integre=True).count()
        br_non_integrees = br_total - br_integrees

        br_par_magasin = list(
            br_qs.values('code_magasin__code', 'code_magasin__nom')
            .annotate(
                total=Count('id'),
                integrees=Count('id', filter=Q(ic_integre=True)),
                non_integrees=Count('id', filter=Q(ic_integre=False)),
            ).order_by('-total')[:10]
        )

        br_par_jour = list(
            br_qs.values('date_br').annotate(total=Count('id')).order_by('date_br')
        )

        # ---- FACTURES BACKUP CYRUS ----
        backup_qs = FactureBackupCyrus.objects.filter(date_modif__date__gte=date_debut, date_modif__date__lte=date_fin)
        backup_total = backup_qs.count()
        backup_generales = backup_qs.filter(type_facture='general').count()
        backup_promos = backup_qs.filter(type_facture='promo').count()
        backup_par_magasin = list(
            backup_qs.values('code_magasin')
            .annotate(total=Count('id')).order_by('-total')[:10]
        )

        # ---- FACTURES ÉCARTS (statuts) ----
        fes_agg = FactureEcartStatut.objects.aggregate(
            integre=Count('id', filter=Q(statut='integre')),
            non_integre=Count('id', filter=Q(statut='non_integre')),
            ignore=Count('id', filter=Q(statut='ignore')),
        )
        ecart_integre = fes_agg['integre']
        ecart_non_integre = fes_agg['non_integre']
        ecart_ignore = fes_agg['ignore']
        ecart_total = ecart_integre + ecart_non_integre + ecart_ignore

        # ---- VERSIONS ASTEN ----
        versions_qs = VersionAstenSnap.objects.filter(date__gte=date_debut, date__lte=date_fin)
        ver_agg = versions_qs.aggregate(
            total=Count('id'),
            ok=Count('id', filter=Q(statut='ok')),
            warning=Count('id', filter=Q(statut='warning')),
            error=Count('id', filter=Q(statut='error')),
        )
        versions_total = ver_agg['total']
        versions_ok = ver_agg['ok']
        versions_warning = ver_agg['warning']
        versions_error = ver_agg['error']
        versions_par_jour = list(
            versions_qs.values('date').annotate(total=Count('id')).order_by('date')
        )
        versions_recentes = list(versions_qs.order_by('-date', '-heure')[:10])

        # ---- REMONTÉES ----
        tickets_qs = Ticket.objects.filter(
            date_creation__date__gte=date_debut, date_creation__date__lte=date_fin
        )
        tkt_agg = tickets_qs.aggregate(
            total=Count('id'),
            ouverts=Count('id', filter=Q(statut__in=['nouveau', 'en_cours', 'en_attente'])),
            resolus=Count('id', filter=Q(statut__in=['resolu', 'ferme'])),
        )
        tickets_total = tkt_agg['total']
        tickets_ouverts = tkt_agg['ouverts']
        tickets_resolus = tkt_agg['resolus']

        tickets_par_statut = list(tickets_qs.values('statut').annotate(total=Count('id')).order_by('statut'))
        tickets_par_type = list(tickets_qs.values('type_demande').annotate(total=Count('id')))
        tickets_par_urgence = list(tickets_qs.values('urgence').annotate(total=Count('id')).order_by('urgence'))
        tickets_par_magasin = list(
            tickets_qs.values('magasin__code', 'magasin__nom')
            .annotate(total=Count('id')).order_by('-total')[:10]
        )
        tickets_par_jour = list(
            tickets_qs.values('date_creation__date').annotate(total=Count('id')).order_by('date_creation__date')
        )

        _cache_rg.set(_ck_rg, (
            cmd_totaux, cmd_total, cmd_par_magasin, gpv_par_magasin, legend_par_depot,
            cmd_par_jour, br_total, br_integrees, br_non_integrees, br_par_magasin,
            br_par_jour, backup_total, backup_generales, backup_promos, backup_par_magasin,
            ecart_integre, ecart_non_integre, ecart_ignore, ecart_total,
            versions_total, versions_ok, versions_warning, versions_error,
            versions_par_jour, versions_recentes,
            tickets_total, tickets_ouverts, tickets_resolus, tickets_par_statut,
            tickets_par_type, tickets_par_urgence, tickets_par_magasin, tickets_par_jour,
        ), 90)

    # ---- EXPORT CSV ----
    export = request.GET.get('export')
    top_n_export = int(request.GET.get('top_n', 10))
    if export == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
        filename = f"rapport_{section}_{date_debut}_{date_fin}.csv"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        writer = csv.writer(response, delimiter=';')

        if section == 'commandes':
            writer.writerow(['Source', 'Total'])
            for src, total in cmd_totaux.items():
                writer.writerow([src.capitalize(), total])
            writer.writerow([])
            # Asten
            writer.writerow([f'Top {top_n_export} Asten', '', ''])
            writer.writerow(['Magasin', 'Code', 'Total'])
            asten_export = list(
                asten_qs.values('code_magasin__code', 'code_magasin__nom')
                .annotate(total=Count('id')).order_by('-total')[:top_n_export]
            )
            for row in asten_export:
                writer.writerow([row['code_magasin__nom'] or '', row['code_magasin__code'], row['total']])
            writer.writerow([])
            # GPV
            writer.writerow([f'Top {top_n_export} GPV', '', ''])
            writer.writerow(['Magasin', 'Code', 'Total'])
            gpv_export = list(
                gpv_qs.values('code_magasin__code', 'code_magasin__nom')
                .annotate(total=Count('id')).order_by('-total')[:top_n_export]
            )
            for row in gpv_export:
                writer.writerow([row['code_magasin__nom'] or '', row['code_magasin__code'], row['total']])
            writer.writerow([])
            # Legend
            writer.writerow([f'Top {top_n_export} Legend', ''])
            writer.writerow(['Magasin (dépôt)', 'Total'])
            legend_export = list(
                legend_qs.values('depot_destination')
                .annotate(total=Count('id')).order_by('-total')[:top_n_export]
            )
            for row in legend_export:
                writer.writerow([row['depot_destination'] or '', row['total']])
        elif section == 'br':
            writer.writerow(['Total BR', 'Intégrées', 'Non intégrées'])
            writer.writerow([br_total, br_integrees, br_non_integrees])
            writer.writerow([])
            writer.writerow(['Magasin (Code)', 'Nom', 'Total', 'Intégrées', 'Non intégrées'])
            for row in br_par_magasin:
                writer.writerow([row['code_magasin__code'], row['code_magasin__nom'] or '', row['total'], row['integrees'], row['non_integrees']])
        elif section == 'remontees':
            writer.writerow(['Total', 'Ouverts', 'Résolus/Fermés'])
            writer.writerow([tickets_total, tickets_ouverts, tickets_resolus])
            writer.writerow([])
            writer.writerow(['Statut', 'Total'])
            for row in tickets_par_statut:
                writer.writerow([row['statut'], row['total']])
            writer.writerow([])
            writer.writerow(['Magasin (Code)', 'Nom', 'Total'])
            for row in tickets_par_magasin:
                writer.writerow([row['magasin__code'], row['magasin__nom'] or '', row['total']])
        return response

    # ---- CHART JSON ----
    chart_cmd = {
        'labels': [str(r['date_commande']) for r in cmd_par_jour],
        'values': [r['total'] for r in cmd_par_jour],
    }
    chart_br = {
        'labels': [str(r['date_br']) for r in br_par_jour],
        'values': [r['total'] for r in br_par_jour],
    }
    chart_tickets = {
        'labels': [str(r['date_creation__date']) for r in tickets_par_jour],
        'values': [r['total'] for r in tickets_par_jour],
    }

    _sl = {'nouveau': 'Nouveau', 'en_cours': 'En cours', 'en_attente': 'En attente', 'resolu': 'Résolu', 'ferme': 'Fermé'}
    _ul = {'tres_basse': 'Très basse', 'basse': 'Basse', 'moyenne': 'Moyenne', 'haute': 'Haute'}

    tickets_par_statut = [
        {'statut': r['statut'], 'label': _sl.get(r['statut'], r['statut']), 'total': r['total']}
        for r in tickets_par_statut
    ]
    tickets_par_urgence = [
        {'urgence': r['urgence'], 'label': _ul.get(r['urgence'], r['urgence']), 'total': r['total']}
        for r in tickets_par_urgence
    ]

    context = {
        'section': section,
        'periode': periode,
        'date_debut': date_debut,
        'date_fin': date_fin,
        # Commandes
        'cmd_total': cmd_total,
        'cmd_totaux': cmd_totaux,
        'cmd_par_magasin': cmd_par_magasin,
        'gpv_par_magasin': gpv_par_magasin,
        'legend_par_depot': legend_par_depot,
        'chart_cmd_json': json.dumps(chart_cmd),
        # BR
        'br_total': br_total,
        'br_integrees': br_integrees,
        'br_non_integrees': br_non_integrees,
        'br_par_magasin': br_par_magasin,
        'chart_br_json': json.dumps(chart_br),
        # Remontées
        'tickets_total': tickets_total,
        'tickets_ouverts': tickets_ouverts,
        'tickets_resolus': tickets_resolus,
        'tickets_par_statut': tickets_par_statut,
        'tickets_par_type': tickets_par_type,
        'tickets_par_urgence': tickets_par_urgence,
        'tickets_par_magasin': tickets_par_magasin,
        'chart_tickets_json': json.dumps(chart_tickets),
        # Factures Backup
        'backup_total': backup_total,
        'backup_generales': backup_generales,
        'backup_promos': backup_promos,
        'backup_par_magasin': backup_par_magasin,
        # Factures Écarts
        'ecart_total': ecart_total,
        'ecart_integre': ecart_integre,
        'ecart_non_integre': ecart_non_integre,
        'ecart_ignore': ecart_ignore,
        # Versions Asten
        'versions_total': versions_total,
        'versions_ok': versions_ok,
        'versions_warning': versions_warning,
        'versions_error': versions_error,
        'versions_recentes': versions_recentes,
        'chart_versions_json': json.dumps({'labels': [str(r['date']) for r in versions_par_jour], 'values': [r['total'] for r in versions_par_jour]}),
        'semaine_comparison': _get_semaine_comparison(request.GET.get('periode_cmp', 'semaine')),
        'periode_cmp': request.GET.get('periode_cmp', 'semaine'),
        'top5': _get_top5_magasins(debut=date_debut, fin=date_fin, n=request.GET.get('top_n', 5),
                                   source=_section_to_source(section)),
        'top_url_base': f"?section={section}&periode={periode}&date_debut={date_debut}&date_fin={date_fin}",
    }
    return render(request, 'dashboard/rapport_global.html', context)


def remontee_asten(request):
    return render(request, 'dashboard/en_cours.html', {
        'page_title': 'Remontée Asten',
        'page_icon': 'bi-arrow-up-circle',
        'page_color': '#ef4444',
        'page_color_light': '#fff1f2',
    })


def version_asten(request):
    from imports.services import get_versions_asten
    filtre = request.GET.get('periode', '30')
    try:
        filtre_jours = None if filtre == 'tout' else int(filtre)
    except ValueError:
        filtre, filtre_jours = '30', 30
    data = get_versions_asten(filtre_jours=filtre_jours)
    filtre_choices = [('7','7 jours'),('30','30 jours'),('90','3 mois'),('365','1 an'),('tout','Tout')]
    return render(request, 'dashboard/version_asten.html', {
        'disponible':     data['disponible'],
        'versions':       data['versions'],
        'stats':          data['stats'],
        'filtre':         filtre,
        'filtre_choices': filtre_choices,
    })


def version_asten_detail(request, version_name):
    from imports.services import get_version_asten_detail
    from django.http import Http404
    detail = get_version_asten_detail(version_name)
    if detail is None:
        raise Http404("Version introuvable")
    return render(request, 'dashboard/version_asten_detail.html', {'detail': detail})


def version_asten_fichier(request, version_name, assortiment, file_type):
    from imports.services import get_fichier_content
    from django.http import Http404
    search   = request.GET.get('q', '').strip()
    page     = int(request.GET.get('page', 1))
    per_page = int(request.GET.get('per_page', 50))
    if per_page not in (20, 50, 100, 200):
        per_page = 50
    data = get_fichier_content(version_name, assortiment, file_type,
                               search=search, page=page, per_page=per_page)
    if data is None:
        raise Http404("Fichier introuvable")
    return render(request, 'dashboard/version_asten_fichier.html', {
        'data':         data,
        'version_name': version_name,
        'assortiment':  assortiment,
        'file_type':    file_type,
        'per_page':     per_page,
        'pp_choices':   [20, 50, 100, 200],
    })



def version_asten_sync(request):
    """Déclenche la synchronisation SMB → DB (POST uniquement)."""
    from imports.services import sync_versions_to_db
    from django.http import JsonResponse
    from core.permissions import user_has_perm
    if not user_has_perm(request.user, 'actualiser_importer'):
        return JsonResponse({'error': 'Accès non autorisé.'}, status=403)
    if request.method != 'POST':
        return JsonResponse({'error': 'POST requis'}, status=405)
    force = request.POST.get('force', '0') == '1'
    result = sync_versions_to_db(force=force)
    return JsonResponse(result)


def integration_asten(request):
    from entree_journal.services import get_integration_asten
    from datetime import date, timedelta
    date_str = request.GET.get('date', '')
    today    = date.today()
    if date_str:
        try:
            run_date = date.fromisoformat(date_str)
        except ValueError:
            run_date = today
        data = get_integration_asten(run_date)
    else:
        # Pas de date précisée → chercher la nuit la plus récente avec données
        data = None
        run_date = today
        for _delta in range(3):
            _candidate = today - timedelta(days=_delta)
            _result    = get_integration_asten(run_date=_candidate)
            if _result.get('nb_entrees_total', 0) > 0:
                data     = _result
                run_date = _candidate
                break
        if data is None:
            data = get_integration_asten(run_date=today)
    yesterday = today - timedelta(days=1)
    total_art_err = sum(
        shop.get('nb_erreurs_articles', 0)
        for pos in data.get('pos', {}).values()
        for shop in pos.get('shops', {}).values()
    )
    # Agréger les 4 types obligatoires pour le bandeau résumé
    from entree_journal.services import TYPES_OBLIGATOIRES
    ia_types = {}
    for tk, tlabel in TYPES_OBLIGATOIRES.items():
        ia_types[tk] = {'label': tlabel, 'nb_ok': 0, 'nb_ok_erreurs': 0, 'nb_absent': 0}
    for _pos in data.get('pos', {}).values():
        for _shop in _pos.get('shops', {}).values():
            for tk in TYPES_OBLIGATOIRES:
                _t = _shop.get('types', {}).get(tk, {})
                if _t.get('integre') and _t.get('nb_erreurs', 0) == 0:
                    ia_types[tk]['nb_ok'] += 1
                elif _t.get('integre'):
                    ia_types[tk]['nb_ok_erreurs'] += 1
                else:
                    ia_types[tk]['nb_absent'] += 1
    return render(request, 'dashboard/integration_asten.html', {
        'data':          data,
        'run_date':      run_date,
        'date_str':      str(run_date),
        'total_art_err': total_art_err,
        'ia_types':      ia_types,
        'today':         str(today),
        'yesterday':     str(yesterday),
    })


def integration_asten_detail_type(request, pos_id, shop_ref, type_key):
    from entree_journal.services import get_integration_asten
    from datetime import date
    from django.http import Http404
    date_str = request.GET.get('date', '')
    try:
        run_date = date.fromisoformat(date_str) if date_str else date.today()
    except ValueError:
        run_date = date.today()
    data = get_integration_asten(run_date)
    pos = data['pos'].get(pos_id)
    if not pos:
        raise Http404("POS introuvable")
    shop = pos['shops'].get(shop_ref)
    if not shop:
        raise Http404("Magasin introuvable")
    type_data = shop['types'].get(type_key) or shop.get('types_extra', {}).get(type_key)
    if not type_data:
        raise Http404("Type introuvable")
    return render(request, 'dashboard/integration_asten_detail_type.html', {
        'data': data,
        'pos_id': pos_id,
        'pos': pos,
        'shop_ref': shop_ref,
        'shop': shop,
        'type_key': type_key,
        'type_data': type_data,
        'run_date': run_date,
        'date_str': str(run_date),
    })


def integration_asten_import(request):
    from core.permissions import user_has_perm
    if not user_has_perm(request.user, 'actualiser_importer'):
        messages.error(request, "Action non autorisée.")
        return redirect('dashboard:dashboard')
    from entree_journal.services import importer_fichiers
    from django.contrib import messages
    from django.shortcuts import redirect

    result = importer_fichiers()

    if result['nouveaux'] == 0 and not result['erreurs']:
        messages.info(request, "Aucun nouveau fichier à importer.")
    elif result['nouveaux'] > 0:
        messages.success(
            request,
            f"{result['nouveaux']} fichier(s) importé(s) — {result['lignes_inserees']} entrées ajoutées."
        )

    for err in result['erreurs']:
        messages.error(request, f"Erreur : {err['fichier']} — {err['erreur']}")

    return redirect('dashboard:integration_asten')


def _load_assortiments():
    """Lit assortiment.txt et retourne la liste + le nombre d'assortiments."""
    from pathlib import Path
    path = Path(settings.BASE_DIR) / 'assortiment.txt'
    try:
        codes = [l.strip() for l in path.read_text(encoding='utf-8').splitlines() if l.strip()]
        return codes
    except Exception:
        return []


def integration_asten_stats(request):
    """Page de synthèse : fichiers intégrés par type et par magasin."""
    from entree_journal.services import get_integration_asten, TYPES_OBLIGATOIRES
    from datetime import date, timedelta

    date_str = request.GET.get('date', '')
    today    = date.today()
    if date_str:
        try:
            run_date = date.fromisoformat(date_str)
        except ValueError:
            run_date = today
        data = get_integration_asten(run_date)
    else:
        data = None
        run_date = today
        for _delta in range(3):
            _candidate = today - timedelta(days=_delta)
            _result    = get_integration_asten(run_date=_candidate)
            if _result.get('nb_entrees_total', 0) > 0:
                data     = _result
                run_date = _candidate
                break
        if data is None:
            data = get_integration_asten(run_date=today)

    # ── Calcul stats par type de fichier ──────────────────────────────
    types_order = list(TYPES_OBLIGATOIRES.keys())
    stats_par_type = {}
    for tk in types_order:
        stats_par_type[tk] = {
            'label':             TYPES_OBLIGATOIRES[tk],
            'nb_ok':             0,
            'nb_ok_erreurs':     0,
            'nb_absent':         0,
            'nb_articles_ok':    0,   # articles créés + MAJ (rapport)
            'nb_articles_erreurs': 0, # articles en erreur (rapport)
            'shops_erreurs':     [],
        }

    def _sum_report(entrees):
        """Agrège nb_crees + nb_maj et nb_erreurs depuis les report_summary."""
        art_ok = art_err = 0
        for e in entrees:
            s = e.get('report_summary') or {}
            art_ok  += (s.get('nb_crees') or 0) + (s.get('nb_maj') or 0)
            art_err += (s.get('nb_erreurs') or 0)
        return art_ok, art_err

    # ── Calcul stats par magasin (liste plate) ────────────────────────
    shops_list = []

    for pos_id, pos in data.get('pos', {}).items():
        for shop_ref, shop in pos.get('shops', {}).items():
            types_status = {}
            for tk in types_order:
                t = shop.get('types', {}).get(tk, {})
                nb_run_err = t.get('nb_erreurs', 0)
                integre    = t.get('integre', False)
                art_ok, art_err = _sum_report(t.get('entrees', []))
                types_status[tk] = {
                    'label':        TYPES_OBLIGATOIRES[tk],
                    'statut':       t.get('statut', 'absent'),
                    'nb_succes':    t.get('nb_succes', 0),
                    'nb_erreurs':   nb_run_err,
                    'integre':      integre,
                    'art_ok':       art_ok,
                    'art_err':      art_err,
                }
                # Agréger dans stats_par_type
                if integre and nb_run_err == 0:
                    stats_par_type[tk]['nb_ok'] += 1
                elif integre and nb_run_err > 0:
                    stats_par_type[tk]['nb_ok_erreurs'] += 1
                    stats_par_type[tk]['shops_erreurs'].append({
                        'shop_ref':  shop_ref,
                        'shop_name': shop.get('name', shop_ref),
                        'nb_erreurs': nb_run_err,
                    })
                else:
                    stats_par_type[tk]['nb_absent'] += 1
                stats_par_type[tk]['nb_articles_ok']      += art_ok
                stats_par_type[tk]['nb_articles_erreurs'] += art_err

            shops_list.append({
                'ref':    shop_ref,
                'name':   shop.get('name', shop_ref),
                'pos_id': pos_id,
                'statut': shop.get('statut', 'absent'),
                'nb_ok':  shop.get('nb_ok', 0),
                'nb_total': shop.get('nb_total', 4),
                'nb_erreurs_articles': shop.get('nb_erreurs_articles', 0),
                'types':  types_status,
            })

    # Trier les magasins : absents/partiels d'abord, puis avec erreurs, puis ok
    statut_order = {'absent': 0, 'partial': 1, 'ok_erreurs': 2, 'ok': 3}
    shops_list.sort(key=lambda s: (statut_order.get(s['statut'], 9), s['ref']))

    # Totaux globaux
    total_ok_strict   = sum(1 for s in shops_list if s['statut'] == 'ok')
    total_ok_erreurs  = sum(1 for s in shops_list if s['statut'] == 'ok_erreurs')
    total_partial     = sum(1 for s in shops_list if s['statut'] == 'partial')
    total_absent      = sum(1 for s in shops_list if s['statut'] == 'absent')
    total_art_erreurs = sum(s['nb_erreurs_articles'] for s in shops_list)

    # Convertir en liste ordonnée pour le template (évite {% with %} imbriqués)
    ICONS = {
        'price_updater':     'bi-tag-fill',
        'linked_code':       'bi-link-45deg',
        'product':           'bi-box-seam',
        'product_suppliers': 'bi-truck',
    }
    stats_par_type_list = []
    for tk in types_order:
        td = stats_par_type[tk]
        stats_par_type_list.append({
            'key':                 tk,
            'label':               td['label'],
            'icon':                ICONS.get(tk, 'bi-file-earmark'),
            'nb_ok':               td['nb_ok'],
            'nb_ok_erreurs':       td['nb_ok_erreurs'],
            'nb_absent':           td['nb_absent'],
            'nb_articles_ok':      td['nb_articles_ok'],
            'nb_articles_erreurs': td['nb_articles_erreurs'],
            'shops_erreurs':       td['shops_erreurs'],
            'nb_integres':         td['nb_ok'] + td['nb_ok_erreurs'],
        })

    assortiments = _load_assortiments()

    return render(request, 'dashboard/integration_asten_stats.html', {
        'data':                 data,
        'run_date':             run_date,
        'date_str':             str(run_date),
        'today':                str(today),
        'stats_par_type_list':  stats_par_type_list,
        'shops_list':           shops_list,
        'assortiments':         assortiments,
        'nb_assortiments':      len(assortiments),
        'totaux': {
            'ok':           total_ok_strict,
            'ok_erreurs':   total_ok_erreurs,
            'partial':      total_partial,
            'absent':       total_absent,
            'total':        len(shops_list),
            'art_erreurs':  total_art_erreurs,
        },
    })


def integration_asten_type_errors(request, type_key):
    """Détail des erreurs pour un type de fichier donné."""
    from entree_journal.services import get_integration_asten, TYPES_OBLIGATOIRES
    from datetime import date, timedelta
    from django.http import Http404

    if type_key not in TYPES_OBLIGATOIRES:
        raise Http404("Type inconnu")

    date_str = request.GET.get('date', '')
    today    = date.today()
    if date_str:
        try:
            run_date = date.fromisoformat(date_str)
        except ValueError:
            run_date = today
        data = get_integration_asten(run_date)
    else:
        data = None
        run_date = today
        for _delta in range(3):
            _candidate = today - timedelta(days=_delta)
            _result    = get_integration_asten(run_date=_candidate)
            if _result.get('nb_entrees_total', 0) > 0:
                data     = _result
                run_date = _candidate
                break
        if data is None:
            data = get_integration_asten(run_date=today)

    def _build_shop(shop_ref, shop, pos_id, t):
        entrees = t.get('entrees', [])
        # art_ok : depuis le run le plus récent
        art_ok = 0
        if entrees:
            s = entrees[0].get('report_summary') or {}
            art_ok = (s.get('nb_crees') or 0) + (s.get('nb_maj') or 0)

        # Construire d'abord entrees_err (uniquement les runs avec erreurs articles)
        entrees_err = []
        for e in entrees:
            rs = e.get('report_summary') or {}
            nb_art_err = rs.get('nb_erreurs') or 0
            re_list    = e.get('report_errors') or []
            rl_list    = e.get('report_logs') or []
            if nb_art_err > 0 or re_list:
                # Priorité : report_errors → report_logs → rapport brut
                if re_list:
                    msg_src    = re_list
                    report_raw = ''
                elif nb_art_err > 0 and rl_list:
                    msg_src    = rl_list
                    report_raw = ''
                else:
                    msg_src    = []
                    report_raw = (e.get('report') or '')[:2000]
                entrees_err.append({
                    'created_at':   e.get('created_at', ''),
                    'status_value': e.get('status_value', 3),
                    'status_label': e.get('status_label', ''),
                    'type_detail':  e.get('type_detail', ''),
                    'nb_art_err':   nb_art_err,
                    'nb_crees':     rs.get('nb_crees') or 0,
                    'nb_maj':       rs.get('nb_maj') or 0,
                    'nb_formatees': rs.get('nb_formatees') or 0,
                    'messages':     [{'msg': er.get('message', ''), 'ts': er.get('timestamp', '')}
                                     for er in msg_src if er.get('message')],
                    'report_raw':   report_raw,
                })

        # art_err = somme des erreurs articles des runs en erreur (cohérent avec ce qui est affiché)
        art_err = sum(r['nb_art_err'] for r in entrees_err)

        return {
            'shop_ref':    shop_ref,
            'shop_name':   shop.get('name', shop_ref),
            'pos_id':      pos_id,
            'art_ok':      art_ok,
            'art_err':     art_err,
            'entrees_err': entrees_err,
            'entrees_all': entrees,
        }

    shops_with_errors = []
    shops_ok          = []
    total_shops = 0
    for pos_id, pos in data.get('pos', {}).items():
        for shop_ref, shop in pos.get('shops', {}).items():
            t = shop.get('types', {}).get(type_key, {})
            total_shops += 1
            if not t.get('integre'):
                continue
            built = _build_shop(shop_ref, shop, pos_id, t)
            if built['entrees_err']:  # a des runs avec erreurs articles réelles
                shops_with_errors.append(built)
            else:
                shops_ok.append(built)

    shops_with_errors.sort(key=lambda s: -s['art_err'])
    shops_ok.sort(key=lambda s: s['shop_ref'])

    total_art_ok  = sum(s['art_ok']  for s in shops_with_errors + shops_ok)
    total_art_err = sum(s['art_err'] for s in shops_with_errors)
    nb_shops_ok   = len(shops_ok)

    return render(request, 'dashboard/integration_asten_type_errors.html', {
        'data':              data,
        'run_date':          run_date,
        'date_str':          str(run_date),
        'type_key':          type_key,
        'type_label':        TYPES_OBLIGATOIRES[type_key],
        'shops_with_errors': shops_with_errors,
        'shops_ok':          shops_ok,
        'total_shops':       total_shops,
        'nb_shops_ok':       nb_shops_ok,
        'total_art_ok':      total_art_ok,
        'total_art_err':     total_art_err,
    })


# ---------------------------------------------------------------------------
# Vues Factures (Asten / Cyrus / Backup)
# ---------------------------------------------------------------------------

def _factures_parse_date_filter(date_str):
    """Parse une date filtre (YYYY-MM-DD) → date ou None."""
    if not date_str:
        return None
    try:
        from datetime import date as _date
        return datetime.strptime(date_str.strip(), '%Y-%m-%d').date()
    except (ValueError, AttributeError):
        return None


def _paginate(request, rows, per_page=50):
    """Pagine une liste. Retourne (page_obj, paginator)."""
    from django.core.paginator import Paginator
    paginator = Paginator(rows, per_page)
    page_num  = request.GET.get('page', 1)
    try:
        page_obj = paginator.page(page_num)
    except Exception:
        page_obj = paginator.page(1)
    return page_obj, paginator


def vue_factures_asten(request):
    from imports.models import FactureAstenLigne
    from datetime import date as _date, timedelta as _td
    error = None

    # Filtres
    f_magasin    = request.GET.get('magasin', '').strip()
    f_numero     = request.GET.get('numero', '').strip()
    f_date_debut = _factures_parse_date_filter(request.GET.get('date_debut', ''))
    f_date_fin   = _factures_parse_date_filter(request.GET.get('date_fin', ''))

    # Par défaut : 30 derniers jours (sauf si on cherche un numéro précis,
    # qui peut être ancien)
    if not f_date_debut and not f_date_fin and not f_magasin and not f_numero:
        f_date_fin   = _date.today()
        f_date_debut = f_date_fin - _td(days=30)

    try:
        qs = FactureAstenLigne.objects.order_by('magasin', '-date_reception_date')
        magasins_list = sorted(FactureAstenLigne.objects.values_list('magasin', flat=True).distinct())

        if f_magasin:
            qs = qs.filter(magasin=f_magasin)
        if f_numero:
            qs = qs.filter(n_bon_livraison__icontains=f_numero)
        if f_date_debut:
            qs = qs.filter(date_reception_date__gte=f_date_debut)
        if f_date_fin:
            qs = qs.filter(date_reception_date__lte=f_date_fin)

        total = qs.count()
        page_obj, paginator = _paginate(request, qs)
    except Exception as e:
        error = str(e)
        page_obj, paginator, total, magasins_list = None, None, 0, []

    return render(request, 'dashboard/factures_asten.html', {
        'rows':          page_obj,
        'page_obj':      page_obj,
        'paginator':     paginator,
        'error':         error,
        'magasins_list': magasins_list,
        'f_magasin':     f_magasin,
        'f_numero':      f_numero,
        'f_date_debut':  request.GET.get('date_debut', ''),
        'f_date_fin':    request.GET.get('date_fin', ''),
        'total':         total,
    })


def vue_factures_cyrus(request):
    from django.db import connection
    from datetime import date as _date, timedelta as _td
    PER_PAGE = 50

    f_magasin    = request.GET.get('magasin', '').strip()
    f_nsee       = request.GET.get('nsee', '').strip()
    f_numero     = request.GET.get('numero', '').strip()
    f_date_debut = request.GET.get('date_debut', '').strip()
    f_date_fin   = request.GET.get('date_fin', '').strip()

    # Par défaut : 30 derniers jours (sauf si on cherche un numéro précis,
    # qui peut être ancien)
    if not f_date_debut and not f_date_fin and not f_magasin and not f_nsee and not f_numero:
        f_date_fin   = _date.today().isoformat()
        f_date_debut = (_date.today() - _td(days=30)).isoformat()

    try:
        page_num = max(1, int(request.GET.get('page', 1)))
    except (ValueError, TypeError):
        page_num = 1

    where  = ["statut_effectif != 'ignore'"]
    params = []
    if f_magasin:
        where.append("cidc = %s"); params.append(f_magasin)
    if f_nsee:
        where.append("nsee = %s"); params.append(f_nsee)
    if f_numero:
        where.append("(cle_facture ILIKE %s OR nfac ILIKE %s)")
        params.append(f"%{f_numero}%")
        params.append(f"%{f_numero}%")
    if f_date_debut:
        where.append("dfac_date >= %s"); params.append(f_date_debut)
    if f_date_fin:
        where.append("dfac_date <= %s"); params.append(f_date_fin)

    where_sql = "WHERE " + " AND ".join(where) if where else ""

    try:
        with connection.cursor() as cur:
            # Listes de filtres (depuis la MV, pas de chargement complet)
            cur.execute("SELECT DISTINCT cidc FROM mv_factures_joined WHERE cidc IS NOT NULL ORDER BY cidc")
            magasins_list = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT DISTINCT nsee FROM mv_factures_joined WHERE nsee IS NOT NULL ORDER BY nsee")
            nsee_list = [r[0] for r in cur.fetchall()]

            # Total
            cur.execute(f"SELECT COUNT(*) FROM mv_factures_joined {where_sql}", params)
            total = cur.fetchone()[0]

            # Page courante uniquement
            offset = (page_num - 1) * PER_PAGE
            cur.execute(f"""
                SELECT cle_facture, nfac, nsee, dfac_str, dfac_date, cidc,
                       pfth_total, nb_articles, qt_asten, valo_ttc, integree,
                       statut_effectif, statut_manuel, ecart_valo, has_ecart_valo
                FROM mv_factures_joined
                {where_sql}
                ORDER BY cidc, dfac_date DESC
                LIMIT %s OFFSET %s
            """, params + [PER_PAGE, offset])
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]

        error = None
    except Exception as e:
        rows, total, magasins_list, nsee_list, error = [], 0, [], [], str(e)

    import math
    num_pages = max(1, math.ceil(total / PER_PAGE))

    return render(request, 'dashboard/factures_cyrus.html', {
        'rows':          rows,
        'page_obj':      rows,
        'total':         total,
        'page_num':      page_num,
        'num_pages':     num_pages,
        'has_prev':      page_num > 1,
        'has_next':      page_num < num_pages,
        'page_range':    range(max(1, page_num - 3), min(num_pages + 1, page_num + 4)),
        'error':         error,
        'magasins_list': magasins_list,
        'nsee_list':     nsee_list,
        'f_magasin':     f_magasin,
        'f_nsee':        f_nsee,
        'f_numero':      f_numero,
        'f_date_debut':  f_date_debut,
        'f_date_fin':    f_date_fin,
    })


def vue_factures_backup(request):
    from django.db import connection
    from core.models import Magasin as MagasinModel
    from datetime import date as _date, timedelta as _td
    PER_PAGE = 50

    f_statut     = request.GET.get('statut', 'non_integree_et_vide').strip()
    f_magasin    = request.GET.get('magasin', '').strip()
    f_nsee       = request.GET.get('nsee', '').strip()
    f_search     = request.GET.get('search', '').strip()
    f_date_debut = request.GET.get('date_debut', '').strip()
    f_date_fin   = request.GET.get('date_fin', '').strip()

    # Pas de filtre de date par défaut : à l'arrivée sur la page, on veut voir
    # directement TOUS les écarts non traités, pas seulement ceux du jour —
    # une restriction "aujourd'hui" masquait les écarts des jours précédents
    # encore non résolus. L'utilisateur reste libre de filtrer par date.
    # Par défaut : Full Asten inactif — on veut voir TOUTES les factures
    # non intégrées, pas seulement celles des magasins marqués "Full Asten"
    # (sinon des écarts bien réels restent invisibles par défaut).
    # Activable explicitement via full_asten=1.
    f_full_asten = request.GET.get('full_asten', '0').strip()
    if f_full_asten == '0':
        f_full_asten = ''
    try:
        page_num = max(1, int(request.GET.get('page', 1)))
    except (ValueError, TypeError):
        page_num = 1

    full_asten_codes = list(
        MagasinModel.objects.filter(full_asten=True).values_list('code', flat=True)
    )

    where  = ["statut_effectif != 'ignore'"]
    params = []

    # Exclure les magasins marqués "exclure_factures"
    exclu_codes = list(MagasinModel.objects.filter(exclure_factures=True).values_list('code', flat=True))
    if exclu_codes:
        where.append("cidc != ALL(%s)")
        params.append(exclu_codes)

    if f_full_asten == '1' and full_asten_codes:
        where.append(f"cidc = ANY(%s)"); params.append(full_asten_codes)
    if f_statut == 'integree':
        where.append("statut_effectif = 'integre'")
    elif f_statut == 'integree_vide':
        where.append("statut_effectif = 'integre_vide'")
    elif f_statut == 'non_integree':
        where.append("statut_effectif = 'non_integre'")
    elif f_statut == 'non_integree_et_vide':
        where.append("statut_effectif IN ('non_integre', 'integre_vide')")
    elif f_statut == 'ecart_valo':
        where.append("has_ecart_valo = true")
    elif f_statut == 'ecart':
        where.append("integree = false")
    elif f_statut == 'manuel_integre':
        where.append("statut_manuel = 'integre'")
    if f_magasin:
        where.append("cidc = %s"); params.append(f_magasin)
    if f_nsee:
        where.append("nsee = %s"); params.append(f_nsee)
    if f_date_debut:
        where.append("dfac_date >= %s"); params.append(f_date_debut)
    if f_date_fin:
        where.append("dfac_date <= %s"); params.append(f_date_fin)
    if f_search:
        where.append("(UPPER(cle_facture) LIKE %s OR UPPER(nfac) LIKE %s)")
        s = f_search.upper()
        params += [f'%{s}%', f'%{s}%']

    where_sql = "WHERE " + " AND ".join(where)

    try:
        with connection.cursor() as cur:
            # Stats globales — suivent les filtres magasin/nsee/date/recherche
            # affichés (pas le filtre "statut", pour garder les 5 KPI cohérents
            # entre eux), afin de refléter la période choisie par l'utilisateur
            # au lieu de tout l'historique.
            base_where = ["statut_effectif != 'ignore'"]
            base_params = []
            if exclu_codes:
                base_where.append("cidc != ALL(%s)")
                base_params.append(exclu_codes)
            if f_full_asten == '1' and full_asten_codes:
                base_where.append("cidc = ANY(%s)"); base_params.append(full_asten_codes)
            if f_magasin:
                base_where.append("cidc = %s"); base_params.append(f_magasin)
            if f_nsee:
                base_where.append("nsee = %s"); base_params.append(f_nsee)
            if f_date_debut:
                base_where.append("dfac_date >= %s"); base_params.append(f_date_debut)
            if f_date_fin:
                base_where.append("dfac_date <= %s"); base_params.append(f_date_fin)
            if f_search:
                base_where.append("(UPPER(cle_facture) LIKE %s OR UPPER(nfac) LIKE %s)")
                s = f_search.upper()
                base_params += [f'%{s}%', f'%{s}%']
            base_sql = "WHERE " + " AND ".join(base_where)

            cur.execute(f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN statut_effectif='integre'     THEN 1 ELSE 0 END) AS integrees,
                    SUM(CASE WHEN statut_effectif='integre_vide'THEN 1 ELSE 0 END) AS integrees_vide,
                    SUM(CASE WHEN statut_effectif='non_integre' THEN 1 ELSE 0 END) AS ecarts,
                    SUM(CASE WHEN has_ecart_valo               THEN 1 ELSE 0 END) AS ecarts_valo
                FROM mv_factures_joined {base_sql}
            """, base_params)
            r = cur.fetchone()
            stats = {
                'total': r[0] or 0, 'integrees': r[1] or 0,
                'integrees_vide': r[2] or 0, 'ecarts': r[3] or 0,
                'ecarts_valo': r[4] or 0,
            }

            # Listes filtres
            cur.execute("SELECT DISTINCT cidc FROM mv_factures_joined WHERE cidc IS NOT NULL ORDER BY cidc")
            magasins_list = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT DISTINCT nsee FROM mv_factures_joined WHERE nsee IS NOT NULL ORDER BY nsee")
            nsee_list = [r[0] for r in cur.fetchall()]

            # Total avec filtres
            cur.execute(f"SELECT COUNT(*) FROM mv_factures_joined {where_sql}", params)
            total = cur.fetchone()[0]

            # Page courante seulement
            offset = (page_num - 1) * PER_PAGE
            cur.execute(f"""
                SELECT cle_facture, nfac, nsee, dfac_str, dfac_date, cidc,
                       pfth_total, nb_articles, qt_asten, valo_ttc, integree,
                       statut_effectif, statut_manuel, ecart_valo, has_ecart_valo
                FROM mv_factures_joined
                {where_sql}
                ORDER BY cidc, dfac_date DESC
                LIMIT %s OFFSET %s
            """, params + [PER_PAGE, offset])
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]

        error = None
    except Exception as e:
        rows, total, magasins_list, nsee_list, stats, error = [], 0, [], [], {}, str(e)

    import math
    num_pages = max(1, math.ceil(total / PER_PAGE)) if total else 1

    return render(request, 'dashboard/factures_backup.html', {
        'rows':            rows,
        'page_obj':        rows,
        'stats':           stats,
        'error':           error,
        'magasins_list':   magasins_list,
        'nsee_list':       nsee_list,
        'f_statut':        f_statut,
        'f_magasin':       f_magasin,
        'f_nsee':          f_nsee,
        'f_search':        f_search,
        'f_date_debut':    f_date_debut,
        'f_date_fin':      f_date_fin,
        'f_full_asten':    f_full_asten,
        'full_asten_codes': set(full_asten_codes),
        'total':           total,
        'page_num':        page_num,
        'num_pages':       num_pages,
        'has_prev':        page_num > 1,
        'has_next':        page_num < num_pages,
        'page_range':      range(max(1, page_num - 3), min(num_pages + 1, page_num + 4)),
    })


def detail_facture_cyrus(request):
    """Détail d'une facture Cyrus : tous les articles de (cle_facture, dfac_date, cidc)."""
    from imports.services import get_factures_verification
    cle   = request.GET.get('cle', '').strip()
    cidc  = request.GET.get('cidc', '').strip()
    dfac  = request.GET.get('dfac', '').strip()

    if not cle or not cidc:
        return render(request, 'dashboard/facture_detail_cyrus.html', {'error': 'Paramètres manquants.'})

    result = get_factures_verification()
    facture = None
    for r in result['joined']:
        if r['cle_facture'] == cle and r['cidc'] == cidc and str(r.get('dfac_str', '')) == dfac:
            facture = r
            break
    if facture is None:
        return render(request, 'dashboard/facture_detail_cyrus.html', {'error': f'Facture {cle} introuvable.'})

    return render(request, 'dashboard/facture_detail_cyrus.html', {
        'facture': facture,
        'error':   None,
    })


def detail_facture_asten(request):
    """Détail d'une réception Asten : toutes les lignes de (n_bon_livraison, magasin)."""
    from imports.services import _lire_asten_factures
    from django.conf import settings as _settings
    n_bon   = request.GET.get('n_bon', '').strip()
    magasin = request.GET.get('magasin', '').strip()

    if not n_bon or not magasin:
        return render(request, 'dashboard/facture_detail_asten.html', {'error': 'Paramètres manquants.'})

    asten_path = _settings.DOSSIER_FACTURES_ASTEN_CSV_PATH
    all_rows = _lire_asten_factures(asten_path)
    lignes = [r for r in all_rows if r['n_bon_livraison'] == n_bon and r['magasin'] == magasin]

    if not lignes:
        return render(request, 'dashboard/facture_detail_asten.html', {'error': f'Réception {n_bon} introuvable.'})

    premier = lignes[0]
    return render(request, 'dashboard/facture_detail_asten.html', {
        'premier': premier,
        'lignes':  lignes,
        'error':   None,
    })


def set_statut_facture_ecart(request):
    """API POST : enregistre le statut manuel d'une facture en écart."""
    from core.permissions import user_has_perm
    from django.http import JsonResponse
    if not user_has_perm(request.user, 'modifier_statuts'):
        return JsonResponse({'error': 'Non autorisé'}, status=403)
    import json
    from imports.models import FactureEcartStatut
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Méthode non autorisée'}, status=405)
    try:
        data        = json.loads(request.body)
        cle         = data.get('cle_facture', '').strip()
        dfac_str    = data.get('dfac_str', '').strip()
        cidc        = data.get('cidc', '').strip()
        statut      = data.get('statut', '').strip()
        note        = data.get('note', '').strip()
        if not cle or not cidc or statut not in ('non_integre', 'integre', 'ignore'):
            return JsonResponse({'ok': False, 'error': 'Paramètres invalides'}, status=400)
        obj, created = FactureEcartStatut.objects.update_or_create(
            cle_facture=cle,
            dfac_str=dfac_str,
            cidc=cidc,
            defaults={'statut': statut, 'note': note},
        )
        _refresh_mv_background()
        return JsonResponse({'ok': True, 'statut': statut, 'created': created})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


def set_statut_facture_ecart_bulk(request):
    """API POST bulk : enregistre plusieurs statuts + REFRESH synchrone + retourne les stats à jour."""
    from core.permissions import user_has_perm
    from django.http import JsonResponse
    if not user_has_perm(request.user, 'modifier_statuts'):
        return JsonResponse({'error': 'Non autorisé'}, status=403)
    import json
    from django.db import connection
    from imports.models import FactureEcartStatut
    from core.models import Magasin as MagasinModel
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Méthode non autorisée'}, status=405)
    try:
        data  = json.loads(request.body)
        items = data.get('items', [])
        # Mode "tout filtré" : on reçoit les filtres actuels + statut, sans liste d'items
        all_filtered = data.get('all_filtered', False)

        if all_filtered:
            # Marquer toutes les factures non-intégrées visibles (selon les filtres)
            statut    = (data.get('statut') or '').strip()
            note      = (data.get('note') or '').strip()
            f_magasin = (data.get('magasin') or '').strip()
            f_nsee    = (data.get('nsee') or '').strip()
            f_date_debut = (data.get('date_debut') or '').strip()
            f_date_fin   = (data.get('date_fin') or '').strip()
            f_search     = (data.get('search') or '').strip()
            f_full_asten = (data.get('full_asten') or '').strip()
            if not statut or statut not in ('non_integre', 'integre', 'ignore'):
                return JsonResponse({'ok': False, 'error': 'Statut invalide'}, status=400)

            # Récupérer toutes les clés filtrées depuis la MV
            exclu_codes       = list(MagasinModel.objects.filter(exclure_factures=True).values_list('code', flat=True))
            full_asten_codes  = list(MagasinModel.objects.filter(full_asten=True).values_list('code', flat=True))
            # Déterminer quel statut source on cible (non_integre ou integre_vide)
            source_statut = (data.get('source_statut') or 'non_integre').strip()
            if source_statut not in ('non_integre', 'integre_vide'):
                source_statut = 'non_integre'
            where  = [f"statut_effectif = '{source_statut}'"]
            params = []
            if exclu_codes:
                where.append("cidc != ALL(%s)"); params.append(exclu_codes)
            if f_full_asten == '1' and full_asten_codes:
                where.append("cidc = ANY(%s)"); params.append(full_asten_codes)
            if f_magasin:
                where.append("cidc = %s"); params.append(f_magasin)
            if f_nsee:
                where.append("nsee = %s"); params.append(f_nsee)
            if f_date_debut:
                where.append("dfac_date >= %s"); params.append(f_date_debut)
            if f_date_fin:
                where.append("dfac_date <= %s"); params.append(f_date_fin)
            if f_search:
                where.append("(UPPER(cle_facture) LIKE %s OR UPPER(nfac) LIKE %s)")
                s = f_search.upper(); params += [f'%{s}%', f'%{s}%']
            where_sql = "WHERE " + " AND ".join(where)
            with connection.cursor() as cur:
                cur.execute(f"SELECT cle_facture, dfac_str, cidc FROM mv_factures_joined {where_sql}", params)
                rows = cur.fetchall()
            items = [{'cle_facture': r[0], 'dfac_str': r[1], 'cidc': r[2], 'statut': statut, 'note': note} for r in rows]

        if not items:
            return JsonResponse({'ok': False, 'error': 'Aucune facture à traiter'}, status=400)

        updated = 0
        for item in items:
            cle      = (item.get('cle_facture') or '').strip()
            dfac_str = (item.get('dfac_str') or '').strip()
            cidc     = (item.get('cidc') or '').strip()
            statut   = (item.get('statut') or '').strip()
            note     = (item.get('note') or '').strip()
            if not cle or not cidc or statut not in ('non_integre', 'integre', 'ignore'):
                continue
            FactureEcartStatut.objects.update_or_create(
                cle_facture=cle, dfac_str=dfac_str, cidc=cidc,
                defaults={'statut': statut, 'note': note},
            )
            updated += 1

        # REFRESH synchrone pour que les stats retournées soient à jour
        with connection.cursor() as cur:
            cur.execute("SET lock_timeout = '30s'")
            cur.execute('REFRESH MATERIALIZED VIEW mv_factures_joined')

        # Retourner les stats fraîches directement dans la réponse
        exclu_codes      = list(MagasinModel.objects.filter(exclure_factures=True).values_list('code', flat=True))
        full_asten_codes = list(MagasinModel.objects.filter(full_asten=True).values_list('code', flat=True))
        f_full_asten     = (data.get('full_asten') or '').strip()
        base_where  = ["statut_effectif != 'ignore'"]
        base_params = []
        if exclu_codes:
            base_where.append("cidc != ALL(%s)"); base_params.append(exclu_codes)
        if f_full_asten == '1' and full_asten_codes:
            base_where.append("cidc = ANY(%s)"); base_params.append(full_asten_codes)
        with connection.cursor() as cur:
            cur.execute(f"""
                SELECT COUNT(*),
                    SUM(CASE WHEN statut_effectif='integre'      THEN 1 ELSE 0 END),
                    SUM(CASE WHEN statut_effectif='integre_vide' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN statut_effectif='non_integre'  THEN 1 ELSE 0 END),
                    SUM(CASE WHEN has_ecart_valo                 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN statut_effectif='ignore'       THEN 1 ELSE 0 END)
                FROM mv_factures_joined WHERE {" AND ".join(base_where)}
            """, base_params)
            r = cur.fetchone()
        stats = {
            'total': r[0] or 0, 'integrees': r[1] or 0, 'integrees_vide': r[2] or 0,
            'ecarts': r[3] or 0, 'ecarts_valo': r[4] or 0, 'ignores': r[5] or 0,
        }
        return JsonResponse({'ok': True, 'updated': updated, 'stats': stats})
    except Exception as e:
        import traceback; traceback.print_exc()
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


def api_factures_backup_stats(request):
    """Retourne les compteurs globaux de mv_factures_joined (pour mise à jour live des stats)."""
    from django.db import connection
    from django.http import JsonResponse
    from core.models import Magasin as MagasinModel
    f_full_asten = request.GET.get('full_asten', '').strip()
    try:
        full_asten_codes = list(MagasinModel.objects.filter(full_asten=True).values_list('code', flat=True))
        exclu_codes = list(MagasinModel.objects.filter(exclure_factures=True).values_list('code', flat=True))
        base_where = ["statut_effectif != 'ignore'"]
        base_params = []
        if exclu_codes:
            base_where.append("cidc != ALL(%s)"); base_params.append(exclu_codes)
        if f_full_asten == '1' and full_asten_codes:
            base_where.append("cidc = ANY(%s)"); base_params.append(full_asten_codes)
        base_sql = "WHERE " + " AND ".join(base_where)
        with connection.cursor() as cur:
            cur.execute(f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN statut_effectif='integre'      THEN 1 ELSE 0 END),
                    SUM(CASE WHEN statut_effectif='integre_vide' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN statut_effectif='non_integre'  THEN 1 ELSE 0 END),
                    SUM(CASE WHEN has_ecart_valo                 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN statut_effectif='ignore'       THEN 1 ELSE 0 END)
                FROM mv_factures_joined {base_sql}
            """, base_params)
            r = cur.fetchone()
        return JsonResponse({'ok': True, 'stats': {
            'total': r[0] or 0, 'integrees': r[1] or 0,
            'integrees_vide': r[2] or 0, 'ecarts': r[3] or 0,
            'ecarts_valo': r[4] or 0, 'ignores': r[5] or 0,
        }})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


def _refresh_mv_background():
    """Lance un REFRESH MATERIALIZED VIEW dans un thread daemon, en évitant les doublons."""
    import threading, django.db, time

    _refresh_mv_background._lock      = getattr(_refresh_mv_background, '_lock', threading.Lock())
    _refresh_mv_background._pending   = getattr(_refresh_mv_background, '_pending', False)
    _refresh_mv_background._last_done = getattr(_refresh_mv_background, '_last_done', 0)

    with _refresh_mv_background._lock:
        if _refresh_mv_background._pending:
            return
        _refresh_mv_background._pending = True

    def _run():
        try:
            django.db.close_old_connections()
            from django.db import connection as _conn
            with _conn.cursor() as _cur:
                _cur.execute("SET lock_timeout = '30s'")
                _cur.execute('REFRESH MATERIALIZED VIEW mv_factures_joined')
            _refresh_mv_background._last_done = time.time()
        finally:
            with _refresh_mv_background._lock:
                _refresh_mv_background._pending = False
            django.db.close_old_connections()

    threading.Thread(target=_run, daemon=True).start()


def api_mv_refresh_status(request):
    """Retourne si le REFRESH est en cours et le timestamp de la dernière fin."""
    from django.http import JsonResponse
    import time
    pending   = getattr(_refresh_mv_background, '_pending', False)
    last_done = getattr(_refresh_mv_background, '_last_done', 0)
    return JsonResponse({'pending': pending, 'last_done': last_done})


def api_last_import(request):
    """Retourne le timestamp du dernier import réussi — utilisé pour le polling auto-refresh,
    et les compteurs de commandes non intégrées — utilisés pour l'alerte sonore globale
    (jouée depuis n'importe quelle page dès qu'un nouveau cycle d'import laisse des commandes
    non remontées dans Cyrus). Les trois sources (Asten, GPV, Legend) sont comptées
    séparément, chacune avec sa propre logique métier déjà établie ailleurs
    (dashboard(), vue_accueil()) plutôt qu'un total mélangé."""
    from imports.models import ImportFichier
    from asten.models import CommandeAsten
    from gpv.models import CommandeGPV
    from legend.models import CommandeLegend
    from ecarts.models import EcartCommande, EcartGPV, EcartLegend
    from django.utils import timezone as _tz
    last = ImportFichier.objects.filter(statut='termine').order_by('-date_import').values('date_import').first()
    ts = last['date_import'].isoformat() if last else None
    aujourdhui = _tz.localdate()

    # ── Asten ──
    # Les commandes "Validation automatique" ne remontent jamais dans Cyrus par
    # design (cf. dashboard() et liste_ecarts()) : à exclure, comme partout ailleurs.
    ecarts_asten_ouverts = EcartCommande.objects.filter(statut='ouvert').exclude(
        commande_asten__validee_par='Validation automatique'
    )
    non_integrees_asten = ecarts_asten_ouverts.count()
    non_integrees_asten_jour = ecarts_asten_ouverts.filter(
        commande_asten__date_commande=aujourdhui
    ).count()
    total_asten = CommandeAsten.objects.count()
    integrees_asten = total_asten - non_integrees_asten
    total_asten_jour = CommandeAsten.objects.filter(date_commande=aujourdhui).count()
    integrees_asten_jour = total_asten_jour - non_integrees_asten_jour

    # Détail par magasin des commandes Asten du jour non intégrées, pour l'annonce
    # vocale ("le magasin X a Y commandes non intégrées") — trié du plus
    # concerné au moins concerné.
    magasins_qs_asten = (
        ecarts_asten_ouverts
        .filter(commande_asten__date_commande=aujourdhui)
        .values(
            'commande_asten__code_magasin',
            'commande_asten__code_magasin__nom',
            'commande_asten__code_magasin__prononciation_voix',
        )
        .annotate(nb=Count('id'))
        .order_by('-nb')
    )
    magasins_asten_jour = [
        {
            'code': m['commande_asten__code_magasin'],
            # La voix utilise la prononciation phonétique si renseignée sur le
            # magasin (/parametres/magasins/), sinon le nom tel quel.
            'nom': m['commande_asten__code_magasin__prononciation_voix']
                or m['commande_asten__code_magasin__nom']
                or m['commande_asten__code_magasin'],
            'nb': m['nb'],
        }
        for m in magasins_qs_asten
    ]

    # ── GPV ──
    ecarts_gpv_ouverts = EcartGPV.objects.filter(statut='ouvert')
    non_integrees_gpv = ecarts_gpv_ouverts.count()
    non_integrees_gpv_jour = ecarts_gpv_ouverts.filter(
        commande_gpv__date_creation__date=aujourdhui
    ).count()
    total_gpv = CommandeGPV.objects.count()
    integrees_gpv = total_gpv - non_integrees_gpv
    total_gpv_jour = CommandeGPV.objects.filter(date_creation__date=aujourdhui).count()
    integrees_gpv_jour = total_gpv_jour - non_integrees_gpv_jour

    magasins_qs_gpv = (
        ecarts_gpv_ouverts
        .filter(commande_gpv__date_creation__date=aujourdhui)
        .values(
            'commande_gpv__code_magasin',
            'commande_gpv__code_magasin__nom',
            'commande_gpv__code_magasin__prononciation_voix',
        )
        .annotate(nb=Count('id'))
        .order_by('-nb')
    )
    magasins_gpv_jour = [
        {
            'code': m['commande_gpv__code_magasin'],
            'nom': m['commande_gpv__code_magasin__prononciation_voix']
                or m['commande_gpv__code_magasin__nom']
                or m['commande_gpv__code_magasin'],
            'nb': m['nb'],
        }
        for m in magasins_qs_gpv
    ]

    # ── Legend ──
    # Pas de code_magasin direct sur CommandeLegend (dépôt d'origine/destination
    # uniquement) : pas de détail par magasin possible ici, seulement un total,
    # cohérent avec stats_legend dans vue_accueil().
    ecarts_legend_ouverts = EcartLegend.objects.filter(statut='ouvert')
    non_integrees_legend = ecarts_legend_ouverts.count()
    non_integrees_legend_jour = ecarts_legend_ouverts.filter(
        commande_legend__date_commande=aujourdhui
    ).count()
    total_legend = CommandeLegend.objects.filter(exportee=True).count()
    integrees_legend = total_legend - non_integrees_legend
    total_legend_jour = CommandeLegend.objects.filter(exportee=True, date_commande=aujourdhui).count()
    integrees_legend_jour = total_legend_jour - non_integrees_legend_jour

    return JsonResponse({
        'last_import': ts,

        # Rétrocompatibilité : anciens noms = alias Asten uniquement.
        'commandes_integrees': integrees_asten,
        'commandes_integrees_jour': integrees_asten_jour,
        'commandes_non_integrees': non_integrees_asten,
        'commandes_non_integrees_jour': non_integrees_asten_jour,
        'magasins_non_integres_jour': magasins_asten_jour,

        'asten': {
            'integrees': integrees_asten,
            'integrees_jour': integrees_asten_jour,
            'non_integrees': non_integrees_asten,
            'non_integrees_jour': non_integrees_asten_jour,
            'magasins_jour': magasins_asten_jour,
        },
        'gpv': {
            'integrees': integrees_gpv,
            'integrees_jour': integrees_gpv_jour,
            'non_integrees': non_integrees_gpv,
            'non_integrees_jour': non_integrees_gpv_jour,
            'magasins_jour': magasins_gpv_jour,
        },
        'legend': {
            'integrees': integrees_legend,
            'integrees_jour': integrees_legend_jour,
            'non_integrees': non_integrees_legend,
            'non_integrees_jour': non_integrees_legend_jour,
        },
    })


def activite_live(request):
    """Page journal d'activité : copie SMB + imports en base."""
    return render(request, 'dashboard/activite_live.html')


def api_activite(request):
    """API JSON — dernières activités pour le polling du journal live."""
    import os
    import json
    from imports.models import ImportFichier
    from django.utils import timezone as _tz

    # ── Derniers imports en base (50 max) ──────────────────────────────────
    imports = list(
        ImportFichier.objects
        .order_by('-date_import')
        .values('id', 'type_fichier', 'nom_fichier', 'statut',
                'nombre_lignes', 'nombre_nouveaux', 'message_erreur', 'date_import')
        [:50]
    )
    for imp in imports:
        imp['date_import'] = imp['date_import'].isoformat()

    # ── Dernières lignes du log run_auto ───────────────────────────────────
    log_path = os.path.join(settings.BASE_DIR, 'logs', 'run_auto.log')
    log_lines = []
    if os.path.exists(log_path):
        try:
            with open(log_path, 'r', errors='replace') as f:
                lines = f.readlines()
            log_lines = [l.rstrip() for l in lines[-100:]]
        except Exception:
            pass

    # ── Statut run_auto (en cours ou arrêté) ──────────────────────────────
    # Lecture directe de /proc (pas de fork de process comme pgrep, beaucoup plus rapide
    # et appelé toutes les 5s par le polling de la page Activité en direct).
    run_auto_actif = False
    try:
        for pid in os.listdir('/proc'):
            if not pid.isdigit():
                continue
            try:
                with open(f'/proc/{pid}/cmdline', 'rb') as f:
                    cmdline = f.read().decode('utf-8', errors='replace')
                if 'run_auto.py' in cmdline:
                    run_auto_actif = True
                    break
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
    except Exception:
        pass

    with _import_lock:
        import_bg = dict(_import_state)

    # ── Récupération fichiers SMB (copies run_auto.py → media/) ───────────
    # Lu depuis logs/run_auto_copies.jsonl (JSON lines écrit par run_auto.py
    # à chaque copie réussie). Permet de voir, par source (Cyrus, Asten...),
    # quand le dernier fichier a été récupéré — indépendamment de l'import DB.
    copies_log_path = os.path.join(settings.BASE_DIR, 'logs', 'run_auto_copies.jsonl')
    recuperation_sources = {}
    if os.path.exists(copies_log_path):
        try:
            with open(copies_log_path, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()[-2000:]
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                source = entry.get('source', '?')
                stats = recuperation_sources.setdefault(source, {'dernier_fichier': None, 'derniere_ts': None, 'nb_recent': 0})
                stats['nb_recent'] += 1
                if stats['derniere_ts'] is None or entry.get('ts', '') > stats['derniere_ts']:
                    stats['derniere_ts'] = entry.get('ts')
                    stats['dernier_fichier'] = entry.get('fichier')
        except Exception:
            pass
    recuperation_sources = [
        {'source': k, **v} for k, v in sorted(recuperation_sources.items())
    ]

    return JsonResponse({
        'imports':        imports,
        'log_lines':      log_lines,
        'run_auto_actif': run_auto_actif,
        'import_bg':      import_bg,
        'now':            _tz.now().isoformat(),
        'recuperation_sources': recuperation_sources,
    })


def api_import_status(request):
    """Retourne l'état courant de l'import asynchrone (pour polling JS)."""
    with _import_lock:
        state = dict(_import_state)
    return JsonResponse(state)


@require_http_methods(["POST"])
def api_recalcul_ecarts(request):
    """Lance le recalcul des écarts en arrière-plan."""
    from core.permissions import user_has_perm
    if not user_has_perm(request.user, 'actualiser_importer'):
        return JsonResponse({'ok': False, 'error': 'Non autorisé'}, status=403)

    def _run():
        from ecarts.services import recalculer_ecarts
        try:
            recalculer_ecarts()
        except Exception:
            pass

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return JsonResponse({'ok': True})


@require_http_methods(["POST"])
def api_supprimer_historique(request):
    """Supprime des entrées de l'historique des imports (pas les données en base)."""
    from core.permissions import get_user_role
    if get_user_role(request.user) != 'superadmin':
        return JsonResponse({'ok': False, 'error': 'Non autorisé'}, status=403)
    ids = request.POST.getlist('ids')
    type_fichier = request.POST.get('type_fichier', '')
    date_debut = request.POST.get('date_debut', '')
    date_fin = request.POST.get('date_fin', '')
    qs = ImportFichier.objects.all()
    if ids:
        qs = qs.filter(id__in=ids)
    else:
        if type_fichier:
            qs = qs.filter(type_fichier=type_fichier)
        if date_debut:
            from datetime import date as _d
            qs = qs.filter(date_import__date__gte=_d.fromisoformat(date_debut))
        if date_fin:
            from datetime import date as _d
            qs = qs.filter(date_import__date__lte=_d.fromisoformat(date_fin))
    count, _ = qs.delete()
    return JsonResponse({'ok': True, 'supprime': count})


@require_http_methods(["POST"])
def api_vider_factures(request):
    """Vide toutes les factures Asten et Cyrus (équivalent vider_factures.sql)."""
    if not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({'ok': False, 'error': 'Non autorisé'}, status=403)
    try:
        from imports.models import FactureAstenLigne, FactureCyrusLigne
        from django.db import connection
        n_asten = FactureAstenLigne.objects.count()
        n_cyrus = FactureCyrusLigne.objects.count()
        FactureAstenLigne.objects.all().delete()
        FactureCyrusLigne.objects.all().delete()
        ImportFichier.objects.filter(type_fichier__in=['facture_asten', 'facture_cyrus']).delete()
        from django.core.cache import cache as _c
        _c.clear()
        return JsonResponse({'ok': True, 'supprime_asten': n_asten, 'supprime_cyrus': n_cyrus})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


@require_http_methods(["POST"])
def api_purge_periode(request):
    """Supprime les données (commandes/BR/factures) sur une période donnée."""
    if not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({'ok': False, 'error': 'Non autorisé'}, status=403)

    type_donnee = request.POST.get('type_donnee', '')
    date_debut  = request.POST.get('date_debut', '').strip()
    date_fin    = request.POST.get('date_fin', '').strip()

    if not type_donnee or not date_debut or not date_fin:
        return JsonResponse({'ok': False, 'error': 'Paramètres manquants'}, status=400)

    try:
        from datetime import date as _date
        d1 = _date.fromisoformat(date_debut)
        d2 = _date.fromisoformat(date_fin)
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Dates invalides'}, status=400)

    try:
        count = 0
        if type_donnee == 'commandes_asten':
            count, _ = CommandeAsten.objects.filter(date_commande__gte=d1, date_commande__lte=d2).delete()
        elif type_donnee == 'commandes_cyrus':
            from cyrus.models import CommandeCyrus
            count, _ = CommandeCyrus.objects.filter(date_commande__gte=d1, date_commande__lte=d2).delete()
        elif type_donnee == 'commandes_gpv':
            from gpv.models import CommandeGPV
            count, _ = CommandeGPV.objects.filter(date_commande__gte=d1, date_commande__lte=d2).delete()
        elif type_donnee == 'commandes_legend':
            from legend.models import CommandeLegend
            count, _ = CommandeLegend.objects.filter(date_commande__gte=d1, date_commande__lte=d2).delete()
        elif type_donnee == 'br_asten':
            count, _ = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2).delete()
        elif type_donnee == 'factures_asten':
            from imports.models import FactureAstenLigne
            count, _ = FactureAstenLigne.objects.filter(date_reception_date__gte=d1, date_reception_date__lte=d2).delete()
        elif type_donnee == 'factures_cyrus':
            from imports.models import FactureCyrusLigne
            count, _ = FactureCyrusLigne.objects.filter(dfac_date__gte=d1, dfac_date__lte=d2).delete()
        else:
            return JsonResponse({'ok': False, 'error': 'Type inconnu'}, status=400)

        from django.core.cache import cache as _c
        _c.clear()
        return JsonResponse({'ok': True, 'supprime': count, 'type': type_donnee, 'de': date_debut, 'a': date_fin})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


def changer_mot_de_passe(request):
    """Vue forcée au premier login si must_change_password=True."""
    from django.contrib.auth import update_session_auth_hash

    if request.method == 'POST':
        pwd1 = request.POST.get('password1', '').strip()
        pwd2 = request.POST.get('password2', '').strip()
        if not pwd1 or len(pwd1) < 6:
            messages.error(request, "Le mot de passe doit contenir au moins 6 caractères.")
        elif pwd1 != pwd2:
            messages.error(request, "Les mots de passe ne correspondent pas.")
        else:
            request.user.set_password(pwd1)
            request.user.save()
            request.user.profile.must_change_password = False
            request.user.profile.save()
            update_session_auth_hash(request, request.user)
            messages.success(request, "Mot de passe mis à jour avec succès.")
            return redirect('/')
    return render(request, 'dashboard/changer_mot_de_passe.html')


def configuration_chemins(request):
    return configuration_systeme(request)


@require_http_methods(["GET", "POST"])
def assistant_ia(request):
    """Assistant IA Text-to-SQL avec Gemini — accès restreint par permission."""
    import uuid, datetime
    from core.permissions import user_has_perm
    if not user_has_perm(request.user, 'assistant_ia'):
        from django.contrib import messages as _msg
        _msg.error(request, "Vous n'avez pas accès à l'Assistant IA.")
        return redirect('dashboard:accueil')

    CHATS_KEY   = 'ai_chats'       # liste de toutes les sessions [{id, title, turns}]
    CURRENT_KEY = 'ai_current_chat' # id de la session active

    def _get_chats():
        return request.session.get(CHATS_KEY, [])

    def _save_chats(chats):
        request.session[CHATS_KEY] = chats
        request.session.modified = True

    action = request.GET.get('action') or request.POST.get('action', '')

    # ── Nouveau chat ──────────────────────────────────────────────────
    if action == 'new':
        new_id = str(uuid.uuid4())[:8]
        chats = _get_chats()
        chats.insert(0, {
            'id': new_id,
            'title': 'Nouvelle conversation',
            'created': datetime.datetime.now().strftime('%d/%m %H:%M'),
            'turns': []
        })
        _save_chats(chats)
        request.session[CURRENT_KEY] = new_id
        return redirect('dashboard:assistant_ia')

    # ── Supprimer un chat ─────────────────────────────────────────────
    if action == 'delete':
        del_id = request.GET.get('id', '')
        chats = [c for c in _get_chats() if c['id'] != del_id]
        _save_chats(chats)
        if request.session.get(CURRENT_KEY) == del_id:
            request.session[CURRENT_KEY] = chats[0]['id'] if chats else None
        return redirect('dashboard:assistant_ia')

    # ── Changer de chat ───────────────────────────────────────────────
    if action == 'switch':
        request.session[CURRENT_KEY] = request.GET.get('id', '')
        request.session.modified = True
        return redirect('dashboard:assistant_ia')

    # ── Récupérer ou créer le chat courant ────────────────────────────
    chats = _get_chats()
    current_id = request.session.get(CURRENT_KEY)

    if not chats or not current_id or not any(c['id'] == current_id for c in chats):
        new_id = str(uuid.uuid4())[:8]
        chats = [{'id': new_id, 'title': 'Nouvelle conversation',
                  'created': datetime.datetime.now().strftime('%d/%m %H:%M'), 'turns': []}]
        _save_chats(chats)
        current_id = new_id
        request.session[CURRENT_KEY] = current_id

    current_chat = next(c for c in chats if c['id'] == current_id)

    # ── Fournisseur IA choisi pour cette session de chat ──────────────
    PROVIDER_KEY = 'ai_provider_choice'
    if request.POST.get('ai_provider') in ('gemini', 'nvidia'):
        request.session[PROVIDER_KEY] = request.POST.get('ai_provider')
    ai_provider_choice = request.session.get(PROVIDER_KEY) or getattr(settings, 'AI_PROVIDER', 'gemini')

    # ── POST : question ───────────────────────────────────────────────
    if request.method == 'POST':
        question = request.POST.get('question', '').strip()
        if question:
            from dashboard.ai_service import query_with_gemini
            turns = current_chat.get('turns', [])
            historique = turns[-10:]
            result = query_with_gemini(question, provider=ai_provider_choice, historique=historique)
            turns.append({'question': question, 'result': result})
            if len(turns) > 20:
                turns = turns[-20:]
            current_chat['turns'] = turns
            # Titre = première question tronquée
            if len(turns) == 1:
                current_chat['title'] = question[:48] + ('…' if len(question) > 48 else '')
            _save_chats(chats)

    return render(request, 'dashboard/assistant_ia.html', {
        'chats': chats,
        'current_chat': current_chat,
        'conversation': current_chat.get('turns', []),
        'ai_provider_choice': ai_provider_choice,
    })


def magasins_par_commande(request):
    """Page dédiée : magasins ayant / n'ayant pas passé commande sur une période, par source."""
    from datetime import timedelta

    source = request.GET.get('source', 'commandes_asten')
    if source not in ('commandes_asten', 'commandes_gpv', 'commandes_legend'):
        source = 'commandes_asten'

    periode = request.GET.get('periode', '')
    date_debut = None
    date_fin = None

    if periode == 'aujourdhui':
        date_debut = timezone.now().date()
        date_fin = timezone.now().date()
    elif periode == 'hier':
        date_debut = timezone.now().date() - timedelta(days=1)
        date_fin = timezone.now().date() - timedelta(days=1)
    elif periode == 'semaine':
        date_fin = timezone.now().date()
        date_debut = date_fin - timedelta(days=7)
    elif periode == 'mois':
        date_fin = timezone.now().date()
        date_debut = date_fin - timedelta(days=30)
    elif periode == '3mois':
        date_fin = timezone.now().date()
        date_debut = date_fin - timedelta(days=90)
    elif periode == 'annee':
        date_fin = timezone.now().date()
        date_debut = date_fin.replace(month=1, day=1)
    elif periode == 'personnalise':
        date_debut_str = request.GET.get('date_debut', '')
        date_fin_str = request.GET.get('date_fin', '')
        if date_debut_str:
            date_debut = parse_date(date_debut_str)
        if date_fin_str:
            date_fin = parse_date(date_fin_str)

    liste_avec, liste_sans = _magasins_commande_listes(source, date_debut, date_fin)

    context = {
        'source': source,
        'periode': periode,
        'date_debut': date_debut.strftime('%Y-%m-%d') if date_debut else '',
        'date_fin': date_fin.strftime('%Y-%m-%d') if date_fin else '',
        'liste_avec': liste_avec,
        'liste_sans': liste_sans,
        'is_legend': source == 'commandes_legend',
    }
    return render(request, 'dashboard/magasins_par_commande.html', context)


# ─────────────────────────────────────────────────────────────────────────────
# EXPORTS CSV
# ─────────────────────────────────────────────────────────────────────────────

import csv as _csv
from io import StringIO as _StringIO


def _csv_response(filename):
    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _csv_writer(response):
    return _csv.writer(response, delimiter=';')


def export_ecarts_csv(request):
    """Export CSV de la liste des écarts (mêmes filtres que liste_ecarts)"""
    from datetime import date as _date
    date_debut  = request.GET.get('date_debut')
    date_fin    = request.GET.get('date_fin')
    code_magasin = request.GET.get('magasin')
    statut      = request.GET.get('statut', '')
    type_ecart  = request.GET.get('type_ecart', '')
    theme_promo_filtre = request.GET.get('theme_promo', '')

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed   = parse_date(date_fin)   if date_fin   else None

    # Même défaut que liste_ecarts : aujourd'hui si aucun filtre
    if not date_debut_parsed and not date_fin_parsed and not statut and not type_ecart and not code_magasin:
        date_debut_parsed = date_fin_parsed = _date.today()

    from django.db import connection as _conn
    statuts_actifs = ['ouvert', 'ignore']
    unions = []
    params = []

    if not type_ecart or type_ecart == 'asten':
        w = ["1=1"]
        if statut:
            w.append("ea.statut = %s"); params.append(statut)
        else:
            w.append("ea.statut = ANY(%s)"); params.append(statuts_actifs)
        if date_debut_parsed:
            w.append("ca.date_commande >= %s"); params.append(date_debut_parsed)
        if date_fin_parsed:
            w.append("ca.date_commande <= %s"); params.append(date_fin_parsed)
        if code_magasin:
            w.append("ca.code_magasin = %s"); params.append(code_magasin)
        if theme_promo_filtre == 'oui':
            w.append("ca.theme_promo = TRUE")
        elif theme_promo_filtre == 'non':
            w.append("ca.theme_promo = FALSE")
        unions.append(f"""
            SELECT ea.id, 'asten' AS type_ecart, ea.statut, ea.date_creation,
                   ca.date_commande, ca.numero_commande,
                   ca.code_magasin::text, COALESCE(m.nom,'') AS nom_magasin,
                   ca.montant::text,
                   NULL::text AS depot_origine, NULL::text AS depot_destination,
                   CASE WHEN ca.heure_validation IS NOT NULL
                        THEN (ca.date_validation::timestamp + ca.heure_validation::interval)
                        ELSE ca.date_validation::timestamp END AS date_validation,
                   ca.theme_promo
            FROM ecarts_ecartcommande ea
            JOIN asten_commandeasten ca ON ca.id = ea.commande_asten_id
            LEFT JOIN core_magasin m ON m.code = ca.code_magasin::text
            WHERE {' AND '.join(w)}
        """)

    if not type_ecart or type_ecart == 'gpv':
        w = ["1=1"]
        if statut:
            w.append("eg.statut = %s"); params.append(statut)
        else:
            w.append("eg.statut = ANY(%s)"); params.append(statuts_actifs)
        if date_debut_parsed:
            w.append("cg.date_creation::date >= %s"); params.append(date_debut_parsed)
        if date_fin_parsed:
            w.append("cg.date_creation::date <= %s"); params.append(date_fin_parsed)
        if code_magasin:
            w.append("cg.code_magasin = %s"); params.append(code_magasin)
        unions.append(f"""
            SELECT eg.id, 'gpv' AS type_ecart, eg.statut, eg.date_creation,
                   cg.date_creation::date, cg.numero_commande,
                   cg.code_magasin::text, COALESCE(m.nom,''),
                   NULL::text, NULL::text, NULL::text,
                   cg.date_validation, NULL::boolean
            FROM ecarts_ecartgpv eg
            JOIN gpv_commandegpv cg ON cg.id = eg.commande_gpv_id
            LEFT JOIN core_magasin m ON m.code = cg.code_magasin::text
            WHERE {' AND '.join(w)}
        """)

    if (not type_ecart or type_ecart == 'legend') and not code_magasin:
        w = ["1=1"]
        if statut:
            w.append("el.statut = %s"); params.append(statut)
        else:
            w.append("el.statut = ANY(%s)"); params.append(statuts_actifs)
        if date_debut_parsed:
            w.append("cl.date_commande >= %s"); params.append(date_debut_parsed)
        if date_fin_parsed:
            w.append("cl.date_commande <= %s"); params.append(date_fin_parsed)
        unions.append(f"""
            SELECT el.id, 'legend' AS type_ecart, el.statut, el.date_creation,
                   cl.date_commande, cl.numero_commande,
                   NULL::text, NULL::text, NULL::text,
                   cl.depot_origine, cl.depot_destination,
                   NULL::timestamp, NULL::boolean
            FROM ecarts_ecartlegend el
            JOIN legend_commandelegend cl ON cl.id = el.commande_legend_id
            WHERE {' AND '.join(w)}
        """)

    response = _csv_response('ecarts_export.csv')
    writer = _csv_writer(response)
    writer.writerow(['Type', 'Statut', 'Date Commande', 'N° Commande',
                     'Code Magasin', 'Nom Magasin', 'Date Validation',
                     'Thème/Promo', 'Montant', 'Dépôt Origine', 'Dépôt Destination',
                     'Date Création Écart'])

    if unions:
        sql = " UNION ALL ".join(unions)
        sql = f"SELECT * FROM ({sql}) sub ORDER BY date_creation DESC"
        with _conn.cursor() as cur:
            cur.execute(sql, params)
            while True:
                rows = cur.fetchmany(200)
                if not rows:
                    break
                for row in rows:
                    ecart_id, type_e, stat, date_crea, date_cmd, num_cmd, code_mag, nom_mag, montant, depot_o, depot_d, date_val, theme = row
                    writer.writerow([
                        type_e.upper(), stat,
                        date_cmd.strftime('%d/%m/%Y') if date_cmd else '',
                        num_cmd,
                        code_mag or '', nom_mag or '',
                        date_val.strftime('%d/%m/%Y %H:%M') if date_val else '',
                        'Oui' if theme is True else ('Non' if theme is False else ''),
                        montant or '',
                        depot_o or '', depot_d or '',
                        date_crea.strftime('%d/%m/%Y %H:%M') if date_crea else '',
                    ])
    return response


def export_commandes_asten_csv(request):
    """Export CSV de la liste des commandes Asten"""
    from datetime import date, timedelta
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    codes_magasins = request.GET.getlist('magasin')
    numero_commande = request.GET.get('numero_commande', '').strip()
    theme_promo = request.GET.get('theme_promo', '')

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    # Même défaut que liste_commandes_asten : 30 derniers jours
    if not date_debut_parsed and not date_fin_parsed and not numero_commande and not codes_magasins:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_commande__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_commande__lte'] = date_fin_parsed
    if codes_magasins:
        filtres['code_magasin__code__in'] = codes_magasins
    if numero_commande:
        filtres['numero_commande__icontains'] = numero_commande
    if theme_promo == 'oui':
        filtres['theme_promo'] = True
    elif theme_promo == 'non':
        filtres['theme_promo'] = False

    commandes = CommandeAsten.objects.filter(**filtres).select_related('code_magasin').order_by('-date_commande', 'numero_commande')

    response = _csv_response('commandes_asten_export.csv')
    writer = _csv_writer(response)
    writer.writerow(['N° Commande', 'Date Commande', 'Date Validation', 'Heure Validation',
                     'Code Magasin', 'Nom Magasin', 'Thème/Promo', 'Statut',
                     'Fournisseur', 'Montant', 'Créée par', 'Validée par', 'Date Import'])
    for c in commandes.iterator(chunk_size=500):
        writer.writerow([
            c.numero_commande,
            c.date_commande.strftime('%d/%m/%Y') if c.date_commande else '',
            c.date_validation.strftime('%d/%m/%Y') if c.date_validation else '',
            c.heure_validation.strftime('%H:%M') if c.heure_validation else '',
            c.code_magasin.code if c.code_magasin else '',
            c.code_magasin.nom if c.code_magasin else '',
            'Oui' if c.theme_promo is True else ('Non' if c.theme_promo is False else ''),
            c.statut or '',
            c.fournisseur or '',
            str(c.montant) if c.montant else '',
            c.cree_par or '',
            c.validee_par or '',
            c.date_import.strftime('%d/%m/%Y %H:%M') if c.date_import else '',
        ])
    return response


def export_commandes_cyrus_csv(request):
    """Export CSV de la liste des commandes Cyrus"""
    from datetime import date, timedelta
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    codes_magasins = request.GET.getlist('magasin')
    numero_commande = request.GET.get('numero_commande', '').strip()

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    if not date_debut_parsed and not date_fin_parsed and not numero_commande and not codes_magasins:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_commande__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_commande__lte'] = date_fin_parsed
    if codes_magasins:
        filtres['code_magasin__code__in'] = codes_magasins
    if numero_commande:
        filtres['numero_commande__icontains'] = numero_commande

    commandes = CommandeCyrus.objects.filter(**filtres).select_related('code_magasin').order_by('-date_commande', 'numero_commande')

    response = _csv_response('commandes_cyrus_export.csv')
    writer = _csv_writer(response)
    writer.writerow(['N° Commande', 'Date Commande', 'Code Magasin', 'Nom Magasin',
                     'Fournisseur', 'Montant', 'Statut', 'Date Import'])
    for c in commandes.iterator(chunk_size=500):
        writer.writerow([
            c.numero_commande,
            c.date_commande.strftime('%d/%m/%Y') if c.date_commande else '',
            c.code_magasin.code if c.code_magasin else '',
            c.code_magasin.nom if c.code_magasin else '',
            getattr(c, 'fournisseur', '') or '',
            str(c.montant) if getattr(c, 'montant', None) else '',
            getattr(c, 'statut', '') or '',
            c.date_import.strftime('%d/%m/%Y %H:%M') if getattr(c, 'date_import', None) else '',
        ])
    return response


def export_commandes_gpv_csv(request):
    """Export CSV de la liste des commandes GPV"""
    from datetime import date, timedelta
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    codes_magasins = request.GET.getlist('magasin')
    numero_commande = request.GET.get('numero_commande', '').strip()

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    if not date_debut_parsed and not date_fin_parsed and not numero_commande and not codes_magasins:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_creation__date__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_creation__date__lte'] = date_fin_parsed
    if codes_magasins:
        filtres['code_magasin__code__in'] = codes_magasins
    if numero_commande:
        filtres['numero_commande__icontains'] = numero_commande

    commandes = CommandeGPV.objects.filter(**filtres).select_related('code_magasin').order_by('-date_creation', 'numero_commande')

    response = _csv_response('commandes_gpv_export.csv')
    writer = _csv_writer(response)
    writer.writerow(['N° Commande', 'Date Création', 'Date Validation', 'Code Magasin', 'Nom Magasin',
                     'Fournisseur', 'Montant', 'Statut', 'Date Import'])
    for c in commandes.iterator(chunk_size=500):
        writer.writerow([
            c.numero_commande,
            c.date_creation.strftime('%d/%m/%Y %H:%M') if c.date_creation else '',
            c.date_validation.strftime('%d/%m/%Y %H:%M') if getattr(c, 'date_validation', None) else '',
            c.code_magasin.code if c.code_magasin else '',
            c.code_magasin.nom if c.code_magasin else '',
            getattr(c, 'fournisseur', '') or '',
            str(c.montant) if getattr(c, 'montant', None) else '',
            getattr(c, 'statut', '') or '',
            c.date_import.strftime('%d/%m/%Y %H:%M') if getattr(c, 'date_import', None) else '',
        ])
    return response


def export_commandes_legend_csv(request):
    """Export CSV de la liste des commandes Legend"""
    from datetime import date, timedelta
    date_debut = request.GET.get('date_debut')
    date_fin = request.GET.get('date_fin')
    numero_commande = request.GET.get('numero_commande', '').strip()
    depot_recherche = request.GET.get('depot', '').strip()
    depot_dest_recherche = request.GET.get('depot_dest', '').strip()
    exportee = request.GET.get('exportee', '')

    date_debut_parsed = parse_date(date_debut) if date_debut else None
    date_fin_parsed = parse_date(date_fin) if date_fin else None

    if not date_debut_parsed and not date_fin_parsed and not numero_commande and not depot_recherche:
        date_fin_parsed = date.today()
        date_debut_parsed = date_fin_parsed - timedelta(days=30)

    filtres = {}
    if date_debut_parsed:
        filtres['date_commande__gte'] = date_debut_parsed
    if date_fin_parsed:
        filtres['date_commande__lte'] = date_fin_parsed
    if numero_commande:
        filtres['numero_commande__icontains'] = numero_commande
    if exportee == 'oui':
        filtres['exportee'] = True
    elif exportee == 'non':
        filtres['exportee'] = False
    if depot_recherche:
        filtres['depot_origine__icontains'] = depot_recherche
    if depot_dest_recherche:
        filtres['depot_destination__icontains'] = depot_dest_recherche

    commandes = CommandeLegend.objects.filter(**filtres).order_by('-date_commande', 'numero_commande')

    response = _csv_response('commandes_legend_export.csv')
    writer = _csv_writer(response)
    writer.writerow(['N° Commande', 'Date Commande', 'Dépôt Origine', 'Dépôt Destination',
                     'Fournisseur', 'Montant', 'Exportée', 'Date Import'])
    for c in commandes.iterator(chunk_size=500):
        writer.writerow([
            c.numero_commande,
            c.date_commande.strftime('%d/%m/%Y') if c.date_commande else '',
            getattr(c, 'depot_origine', '') or '',
            getattr(c, 'depot_destination', '') or '',
            getattr(c, 'fournisseur', '') or '',
            str(c.montant) if getattr(c, 'montant', None) else '',
            'Oui' if getattr(c, 'exportee', None) else 'Non',
            c.date_import.strftime('%d/%m/%Y %H:%M') if getattr(c, 'date_import', None) else '',
        ])
    return response


def config_sons_alertes(request):
    """Page de configuration des sons d'alerte."""
    return render(request, 'dashboard/config_sons_alertes.html')


def api_voix_alerte(request):
    """Lit/écrit le réglage "annonce vocale activée".

    Deux niveaux :
    - UserProfile.voix_alerte_active : préférence personnelle de chaque
      compte, suit l'utilisateur sur toutes ses sessions/navigateurs.
    - ConfigurationGlobale.voix_alerte_active_globale : interrupteur général,
      réservé aux administrateurs. Quand il est désactivé, la voix est
      coupée pour TOUT LE MONDE, quel que soit le réglage personnel de
      chaque compte — un admin peut ainsi couper l'annonce vocale pour
      toute l'équipe sans devoir le faire compte par compte.

    La valeur exposée au front ("active") est toujours le ET logique des
    deux : désactivé si l'un des deux l'est."""
    from core.models import ConfigurationGlobale
    profile = request.user.profile
    config_globale = ConfigurationGlobale.get_solo()

    if request.method == 'POST':
        import json as _json
        try:
            body = _json.loads(request.body or b'{}')
        except ValueError:
            body = {}

        if 'active_globale' in body:
            if not profile.is_admin_or_above():
                return JsonResponse({'error': "Réservé aux administrateurs."}, status=403)
            config_globale.voix_alerte_active_globale = bool(body.get('active_globale', True))
            config_globale.save(update_fields=['voix_alerte_active_globale'])
        elif 'active' in body:
            profile.voix_alerte_active = bool(body.get('active', True))
            profile.save(update_fields=['voix_alerte_active'])

    return JsonResponse({
        'active': profile.voix_alerte_active and config_globale.voix_alerte_active_globale,
        'active_personnelle': profile.voix_alerte_active,
        'active_globale': config_globale.voix_alerte_active_globale,
        'peut_gerer_globale': profile.is_admin_or_above(),
    })


def presentation_hebdo(request):
    """Page de configuration du diaporama de présentation hebdomadaire :
    l'utilisateur choisit une période puis lance le mode plein écran
    (presentation_hebdo_data fournit les données en JSON pour ce mode)."""
    from datetime import date as _date, timedelta as _td
    today = _date.today()
    # Défaut : semaine glissante (7 derniers jours), modifiable par l'utilisateur
    # avant de lancer la présentation — cohérent avec _get_semaine_comparison.
    default_debut = (today - _td(days=6)).isoformat()
    default_fin = today.isoformat()
    return render(request, 'dashboard/presentation_hebdo.html', {
        'default_debut': default_debut,
        'default_fin': default_fin,
    })


def presentation_hebdo_diaporama(request):
    """Page plein écran du diaporama (hors layout standard, pas de sidebar) —
    les données sont chargées en JS via api_presentation_hebdo_data."""
    f_date_debut = request.GET.get('date_debut', '').strip()
    f_date_fin = request.GET.get('date_fin', '').strip()
    return render(request, 'dashboard/presentation_hebdo_diaporama.html', {
        'date_debut': f_date_debut,
        'date_fin': f_date_fin,
    })


def api_presentation_hebdo_data(request):
    """Calcule les données de toutes les slides pour la période demandée
    (date_debut/date_fin en GET). Réutilise les mêmes requêtes que les pages
    dédiées existantes (dashboard, factures, versions, conformité) pour que
    les chiffres de la présentation restent cohérents avec le reste de
    l'application."""
    from datetime import date as _date, timedelta as _td
    from django.db import connection
    from django.db.models import Count, Q as _Q

    f_date_debut = request.GET.get('date_debut', '').strip()
    f_date_fin = request.GET.get('date_fin', '').strip()
    today = _date.today()
    try:
        d1 = parse_date(f_date_debut) if f_date_debut else (today - _td(days=6))
        d2 = parse_date(f_date_fin) if f_date_fin else today
    except (ValueError, TypeError):
        d1, d2 = today - _td(days=6), today

    def _top5_magasins_ouverts(ecart_qs, champ_date, champ_magasin_code, champ_magasin_nom):
        qs = (
            ecart_qs.filter(statut='ouvert', **{f'{champ_date}__gte': d1, f'{champ_date}__lte': d2})
            .values(champ_magasin_code, champ_magasin_nom)
            .annotate(nb=Count('id'))
            .order_by('-nb')[:5]
        )
        return [
            {'code': r[champ_magasin_code], 'nom': r[champ_magasin_nom] or r[champ_magasin_code], 'nb': r['nb']}
            for r in qs
        ]

    # Statuts de commande qui ne sont pas de vraies causes de non-intégration
    # (simples étapes normales du cycle de vie de la commande chez le
    # fournisseur), à exclure de la liste des causes affichées.
    STATUTS_NON_CAUSES = ['en attente de livraison']

    def _repartition_dates_validation_ouverts(ecart_qs, champ_date, champ_date_validation):
        """Regroupe les commandes non intégrées (ouvertes) par date de
        validation, du type « 5 le 11/12/2026 », trié du plus récent au
        plus ancien, limité aux 5 dates les plus représentées."""
        qs = (
            ecart_qs.filter(statut='ouvert', **{f'{champ_date}__gte': d1, f'{champ_date}__lte': d2})
            .exclude(**{f'{champ_date_validation}__isnull': True})
            .values(champ_date_validation)
            .annotate(nb=Count('id'))
            .order_by('-' + champ_date_validation)[:5]
        )
        return [
            {'date': r[champ_date_validation].isoformat(), 'nb': r['nb']}
            for r in qs
        ]

    def _top5_motifs_ouverts(ecart_qs, champ_date, champ_statut_cmd):
        qs = (
            ecart_qs.filter(statut='ouvert', **{f'{champ_date}__gte': d1, f'{champ_date}__lte': d2})
            .exclude(**{f'{champ_statut_cmd}__iexact': 'en attente de livraison'})
            .values(champ_statut_cmd)
            .annotate(nb=Count('id'))
            .order_by('-nb')[:5]
        )
        return [
            {'motif': (r[champ_statut_cmd] or 'Non précisé'), 'nb': r['nb']}
            for r in qs
            if (r[champ_statut_cmd] or '').strip().lower() not in STATUTS_NON_CAUSES
        ]

    def _evolution_quotidienne(total_qs, champ_date_total, ni_qs, champ_date_ni):
        """Calcule, jour par jour sur la période, le total et le nombre non
        intégré, pour tracer une courbe de taux d'intégration dans le
        diaporama (vue d'ensemble d'un flux, en plus des KPI instantanés)."""
        totaux = dict(
            total_qs.filter(**{f'{champ_date_total}__gte': d1, f'{champ_date_total}__lte': d2})
            .values(champ_date_total).annotate(n=Count('id')).values_list(champ_date_total, 'n')
        )
        non_integres = dict(
            ni_qs.filter(**{f'{champ_date_ni}__gte': d1, f'{champ_date_ni}__lte': d2})
            .values(champ_date_ni).annotate(n=Count('id')).values_list(champ_date_ni, 'n')
        )
        serie = []
        jour = d1
        while jour <= d2:
            total_j = totaux.get(jour, 0)
            ni_j = non_integres.get(jour, 0)
            taux_j = round((total_j - ni_j) / total_j * 100, 1) if total_j else None
            serie.append({'date': jour.isoformat(), 'total': total_j, 'non_integrees': ni_j, 'taux': taux_j})
            jour += _td(days=1)
        return serie

    # ── 1. Commandes Asten ──
    try:
        total_asten = CommandeAsten.objects.filter(date_commande__gte=d1, date_commande__lte=d2).count()
        q0_asten = EcartCommande.objects.filter(
            commande_asten__date_commande__gte=d1, commande_asten__date_commande__lte=d2, statut='quantite_0'
        ).count()
        ni_asten = EcartCommande.objects.filter(
            commande_asten__date_commande__gte=d1, commande_asten__date_commande__lte=d2, statut='ouvert'
        ).exclude(commande_asten__validee_par='Validation automatique').count()
        t_asten = max(0, total_asten - q0_asten)
        i_asten = max(0, t_asten - ni_asten)
        top5_asten = _top5_magasins_ouverts(
            EcartCommande.objects.exclude(commande_asten__validee_par='Validation automatique'),
            'commande_asten__date_commande', 'commande_asten__code_magasin', 'commande_asten__code_magasin__nom'
        )
        top_motifs_asten = _top5_motifs_ouverts(
            EcartCommande.objects.exclude(commande_asten__validee_par='Validation automatique'),
            'commande_asten__date_commande', 'commande_asten__statut'
        )  # commande_asten.statut : statut source Asten de la commande (cause de non-intégration)
        dates_validation_asten = _repartition_dates_validation_ouverts(
            EcartCommande.objects.exclude(commande_asten__validee_par='Validation automatique'),
            'commande_asten__date_commande', 'commande_asten__date_validation'
        )
        evolution_asten = _evolution_quotidienne(
            CommandeAsten.objects.exclude(validee_par='Validation automatique'), 'date_commande',
            EcartCommande.objects.filter(statut='ouvert').exclude(commande_asten__validee_par='Validation automatique'),
            'commande_asten__date_commande',
        )
        asten = {
            'total': t_asten, 'integrees': i_asten, 'non_integrees': ni_asten,
            'top5': top5_asten, 'top_motifs': top_motifs_asten,
            'dates_validation': dates_validation_asten, 'evolution': evolution_asten,
        }
    except Exception:
        asten = {'total': 0, 'integrees': 0, 'non_integrees': 0, 'top5': [], 'top_motifs': [], 'evolution': []}

    # ── 2. Commandes GPV ──
    try:
        total_gpv = CommandeGPV.objects.filter(
            date_creation__date__gte=d1, date_creation__date__lte=d2, statut__iexact='Transmise'
        ).count()
        q0_gpv = EcartGPV.objects.filter(
            commande_gpv__date_creation__date__gte=d1, commande_gpv__date_creation__date__lte=d2, statut='quantite_0'
        ).count()
        ni_gpv = EcartGPV.objects.filter(
            commande_gpv__date_creation__date__gte=d1, commande_gpv__date_creation__date__lte=d2, statut='ouvert'
        ).count()
        t_gpv = max(0, total_gpv - q0_gpv)
        i_gpv = max(0, t_gpv - ni_gpv)
        top5_gpv = _top5_magasins_ouverts(
            EcartGPV.objects.all(),
            'commande_gpv__date_creation__date', 'commande_gpv__code_magasin', 'commande_gpv__code_magasin__nom'
        )
        top_motifs_gpv = _top5_motifs_ouverts(
            EcartGPV.objects.all(),
            'commande_gpv__date_creation__date', 'commande_gpv__statut'
        )
        # Date de création (et non de validation) : les commandes GPV non
        # intégrées n'ont le plus souvent pas de date_validation renseignée,
        # alors que date_creation est toujours disponible.
        dates_creation_gpv = _repartition_dates_validation_ouverts(
            EcartGPV.objects.all(),
            'commande_gpv__date_creation__date', 'commande_gpv__date_creation__date'
        )
        evolution_gpv = _evolution_quotidienne(
            CommandeGPV.objects.filter(statut__iexact='Transmise'), 'date_creation__date',
            EcartGPV.objects.filter(statut='ouvert'), 'commande_gpv__date_creation__date',
        )
        gpv = {
            'total': t_gpv, 'integrees': i_gpv, 'non_integrees': ni_gpv,
            'top5': top5_gpv, 'top_motifs': top_motifs_gpv,
            'dates_validation': dates_creation_gpv, 'evolution': evolution_gpv,
        }
    except Exception:
        gpv = {'total': 0, 'integrees': 0, 'non_integrees': 0, 'top5': [], 'top_motifs': [], 'evolution': []}

    # ── 2bis. BR (bons de réception) Asten ──
    try:
        q0_br = _Q(statut_ic__icontains='Quantité 0') | _Q(statut_ic__icontains='quantite_0') | _Q(statut_ic__icontains='Quantite 0')
        total_br = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2).count()
        q0_count_br = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2).filter(q0_br).count()
        t_br = max(0, total_br - q0_count_br)
        i_br = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2, ic_integre=True).exclude(q0_br).count()
        ni_br = BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2, ic_integre=False).exclude(q0_br).count()

        top5_br_qs = (
            BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2, ic_integre=False)
            .exclude(q0_br)
            .values('code_magasin', 'code_magasin__nom')
            .annotate(nb=Count('id'))
            .order_by('-nb')[:5]
        )
        top5_br = [
            {'code': r['code_magasin'], 'nom': r['code_magasin__nom'] or r['code_magasin'], 'nb': r['nb']}
            for r in top5_br_qs
        ]

        motifs_br_counts = dict(
            BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2, ic_integre=False)
            .exclude(q0_br)
            .values('statut_ic').annotate(n=Count('id')).values_list('statut_ic', 'n')
        )
        top_motifs_br = [
            {'motif': m or 'Non précisé', 'nb': n}
            for m, n in sorted(motifs_br_counts.items(), key=lambda x: -x[1])[:5]
        ]

        # Nombre de BR non intégrés qui portent en plus une anomalie connue
        # (fichier Anomalies_BR_ASTEN_IC), pour signaler les cas les plus
        # problématiques parmi les non-intégrés.
        ni_br_avec_anomalie = (
            BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2, ic_integre=False, en_anomalie=True)
            .exclude(q0_br)
            .count()
        )

        # Évolution quotidienne (pas d'écart séparé pour BR : ic_integre
        # porte directement sur BRAsten, donc calcul inline plutôt que via
        # _evolution_quotidienne qui attend deux querysets distincts).
        totaux_br_jour = dict(
            BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2).exclude(q0_br)
            .values('date_br').annotate(n=Count('id')).values_list('date_br', 'n')
        )
        ni_br_jour = dict(
            BRAsten.objects.filter(date_br__gte=d1, date_br__lte=d2, ic_integre=False).exclude(q0_br)
            .values('date_br').annotate(n=Count('id')).values_list('date_br', 'n')
        )
        evolution_br = []
        _jour = d1
        while _jour <= d2:
            _total_j = totaux_br_jour.get(_jour, 0)
            _ni_j = ni_br_jour.get(_jour, 0)
            _taux_j = round((_total_j - _ni_j) / _total_j * 100, 1) if _total_j else None
            evolution_br.append({'date': _jour.isoformat(), 'total': _total_j, 'non_integrees': _ni_j, 'taux': _taux_j})
            _jour += _td(days=1)

        br_data = {
            'total': t_br, 'integrees': i_br, 'non_integrees': ni_br,
            'top5': top5_br, 'top_motifs': top_motifs_br,
            'non_integrees_avec_anomalie': ni_br_avec_anomalie, 'evolution': evolution_br,
        }
    except Exception:
        br_data = {'total': 0, 'integrees': 0, 'non_integrees': 0, 'top5': [], 'top_motifs': [], 'evolution': []}

    # ── 3. Commandes Legend (pas de FK magasin, pas de top5) ──
    try:
        total_legend = CommandeLegend.objects.filter(date_commande__gte=d1, date_commande__lte=d2, exportee=True).count()
        q0_legend = EcartLegend.objects.filter(
            commande_legend__date_commande__gte=d1, commande_legend__date_commande__lte=d2, statut='quantite_0'
        ).count()
        ni_legend = EcartLegend.objects.filter(
            commande_legend__date_commande__gte=d1, commande_legend__date_commande__lte=d2, statut='ouvert'
        ).count()
        t_legend = max(0, total_legend - q0_legend)
        i_legend = max(0, t_legend - ni_legend)

        type_ecart_labels = dict(EcartLegend.TYPE_CHOICES)
        motifs_legend_counts = dict(
            EcartLegend.objects.filter(
                commande_legend__date_commande__gte=d1, commande_legend__date_commande__lte=d2, statut='ouvert'
            ).values('type_ecart').annotate(n=Count('id')).values_list('type_ecart', 'n')
        )
        top_motifs_legend = [
            {'motif': type_ecart_labels.get(t, t or 'Non précisé'), 'nb': n}
            for t, n in sorted(motifs_legend_counts.items(), key=lambda x: -x[1])[:5]
        ]

        # Pas de date de validation pour Legend (aucun champ dédié sur
        # CommandeLegend) : on regroupe par date de commande à la place.
        dates_creation_legend = _repartition_dates_validation_ouverts(
            EcartLegend.objects.all(),
            'commande_legend__date_commande', 'commande_legend__date_commande'
        )
        evolution_legend = _evolution_quotidienne(
            CommandeLegend.objects.filter(exportee=True), 'date_commande',
            EcartLegend.objects.filter(statut='ouvert'), 'commande_legend__date_commande',
        )

        legend = {
            'total': t_legend, 'integrees': i_legend, 'non_integrees': ni_legend,
            'top_motifs': top_motifs_legend, 'dates_validation': dates_creation_legend,
            'evolution': evolution_legend,
        }
    except Exception:
        legend = {'total': 0, 'integrees': 0, 'non_integrees': 0, 'top_motifs': [], 'evolution': []}

    # ── 4. Factures Asten (mv_factures_joined, même logique que vue_factures_backup) ──
    try:
        exclu_codes = list(Magasin.objects.filter(exclure_factures=True).values_list('code', flat=True))
        where = ["statut_effectif != 'ignore'", "dfac_date >= %s", "dfac_date <= %s"]
        params = [d1.isoformat(), d2.isoformat()]
        if exclu_codes:
            where.append("cidc != ALL(%s)")
            params.append(exclu_codes)
        where_sql = "WHERE " + " AND ".join(where)
        with connection.cursor() as cur:
            cur.execute(f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN statut_effectif='integre'      THEN 1 ELSE 0 END) AS integrees,
                    SUM(CASE WHEN statut_effectif='integre_vide' THEN 1 ELSE 0 END) AS integrees_vide,
                    SUM(CASE WHEN statut_effectif='non_integre'  THEN 1 ELSE 0 END) AS ecarts,
                    SUM(CASE WHEN has_ecart_valo                THEN 1 ELSE 0 END) AS ecarts_valo
                FROM mv_factures_joined {where_sql}
            """, params)
            r = cur.fetchone()
            factures_asten = {
                'total': r[0] or 0, 'integrees': r[1] or 0, 'integrees_vide': r[2] or 0,
                'non_integrees': r[3] or 0, 'ecarts_valo': r[4] or 0,
            }

            # Causes : magasins les plus concernés par une facture non intégrée
            # ou un écart de valorisation sur la période (le matérialized view
            # n'a pas de champ "motif" dédié — le magasin est l'explication la
            # plus actionnable disponible).
            noms_magasins = dict(Magasin.objects.values_list('code', 'nom'))
            where_nf = where + ["statut_effectif = 'non_integre'"]
            where_nf_sql = "WHERE " + " AND ".join(where_nf)
            cur.execute(f"""
                SELECT cidc, COUNT(*) AS nb FROM mv_factures_joined {where_nf_sql}
                GROUP BY cidc ORDER BY nb DESC LIMIT 5
            """, params)
            top_motifs_fa = [
                {'motif': noms_magasins.get(code, code) or 'Magasin inconnu', 'nb': nb}
                for code, nb in cur.fetchall()
            ]
            factures_asten['top_motifs'] = top_motifs_fa

            # Évolution quotidienne du taux d'intégration sur la période.
            cur.execute(f"""
                SELECT dfac_date,
                       COUNT(*) AS total,
                       SUM(CASE WHEN statut_effectif='non_integre' THEN 1 ELSE 0 END) AS non_integrees
                FROM mv_factures_joined {where_sql}
                GROUP BY dfac_date
            """, params)
            par_jour_fa = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
            evolution_fa = []
            jour = d1
            while jour <= d2:
                total_j, ni_j = par_jour_fa.get(jour, (0, 0))
                taux_j = round((total_j - ni_j) / total_j * 100, 1) if total_j else None
                evolution_fa.append({'date': jour.isoformat(), 'total': total_j, 'non_integrees': ni_j, 'taux': taux_j})
                jour += _td(days=1)
            factures_asten['evolution'] = evolution_fa
    except Exception:
        factures_asten = {'total': 0, 'integrees': 0, 'integrees_vide': 0, 'non_integrees': 0, 'ecarts_valo': 0, 'top_motifs': [], 'evolution': []}

    # ── 5. Factures Sage : suivi de dépôt de fichiers uniquement (pas de
    # notion intégré/non intégré, FactureSage ne stocke que des métadonnées
    # de fichier — confirmé en lisant imports/models.py) ──
    try:
        nb_fichiers_sage = FactureSage.objects.filter(date_depot__gte=d1, date_depot__lte=d2).count()
        total_lignes_sage = FactureSage.objects.filter(date_depot__gte=d1, date_depot__lte=d2).aggregate(
            total=Sum('nombre_lignes')
        )['total'] or 0

        # Calendrier jour par jour sur la période : un fichier Sage est
        # déposé une fois par jour, donc le nombre de jours couverts dit
        # directement si un dépôt a été manqué (pas seulement un total brut).
        # Le fichier du jour J reflète le travail de la veille (J-1) : comme
        # le samedi et le dimanche ne sont pas travaillés, aucun fichier
        # n'est normalement attendu ni le dimanche (reflèterait le samedi)
        # ni le lundi (reflèterait le dimanche). Ces deux jours ne comptent
        # donc jamais comme "manquants" — un dépôt exceptionnel ces jours-là
        # reste affiché normalement, simplement sans jamais déclencher
        # d'alerte si rien n'est déposé.
        JOURS_SANS_DEPOT_ATTENDU = (0, 6)  # weekday() : 0=lundi, 6=dimanche
        lignes_par_jour = dict(
            FactureSage.objects.filter(date_depot__gte=d1, date_depot__lte=d2)
            .values('date_depot').annotate(n=Sum('nombre_lignes')).values_list('date_depot', 'n')
        )
        calendrier_sage = []
        jour = d1
        while jour <= d2:
            depot_attendu = jour.weekday() not in JOURS_SANS_DEPOT_ATTENDU
            calendrier_sage.append({
                'date': jour.isoformat(),
                'depose': jour in lignes_par_jour,
                'lignes': lignes_par_jour.get(jour, 0),
                'attendu': depot_attendu,
            })
            jour += _td(days=1)
        jours_manquants_sage = sum(1 for j in calendrier_sage if j['attendu'] and not j['depose'])

        facture_sage = {
            'nb_fichiers': nb_fichiers_sage, 'total_lignes': total_lignes_sage,
            'calendrier': calendrier_sage, 'jours_manquants': jours_manquants_sage,
        }
    except Exception:
        facture_sage = {'nb_fichiers': 0, 'total_lignes': 0, 'calendrier': [], 'jours_manquants': 0}

    # ── 6. Version Asten (accepte déjà date_debut/date_fin nativement) ──
    try:
        from imports.services import get_versions_asten
        data_versions = get_versions_asten(date_debut=d1, date_fin=d2)
        stats_v = data_versions.get('stats', {}) or {}
        version_asten_data = {
            'total': stats_v.get('total', 0),
            'nb_ok': stats_v.get('nb_ok', 0),
            'nb_warning': stats_v.get('nb_warning', 0),
            'nb_error': stats_v.get('nb_error', 0),
            'streak': stats_v.get('streak', 0),
            'derniere': stats_v.get('derniere').isoformat() if stats_v.get('derniere') else None,
        }
    except Exception:
        version_asten_data = {'total': 0, 'nb_ok': 0, 'nb_warning': 0, 'nb_error': 0, 'streak': 0, 'derniere': None}

    # ── 7. Statut Articles Asten (conformité) — dernier contrôle disponible
    # par magasin (pas de vraie notion de période, le contrôle n'est pas
    # quotidien ; on garde le comportement standard de la page dédiée). ──
    try:
        from entree_journal.models import ControleConformite, ArticleConformite
        from django.db.models import Max as _Max
        magasins_exclus = set(Magasin.objects.filter(controle_conformite=False).values_list('code', flat=True))
        derniers_ids = list(
            ControleConformite.objects
            .exclude(magasin__in=magasins_exclus)
            .values('magasin')
            .annotate(last_id=_Max('id'))
            .values_list('last_id', flat=True)
        )
        controles = ControleConformite.objects.filter(id__in=derniers_ids)
        refs = (
            ArticleConformite.objects.filter(controle__in=controles)
            .exclude(resultat='INFO')
            .values('reference')
            .annotate(ko_count=Count('id', filter=_Q(resultat='KO')))
        )
        total_conf = len(refs)
        ko_conf = sum(1 for r in refs if r['ko_count'] > 0)
        ok_conf = total_conf - ko_conf

        # Causes des non-conformités (motif), dédupliquées par référence comme
        # pour le KO global ci-dessus, pour éviter de compter plusieurs fois
        # la même référence partagée entre magasins d'un même assortiment.
        vu_refs = set()
        motifs_counts = {}
        for ref, mot in (
            ArticleConformite.objects.filter(controle__in=controles, resultat='KO')
            .order_by('reference', 'id')
            .values_list('reference', 'motif')
        ):
            if ref in vu_refs:
                continue
            vu_refs.add(ref)
            label = mot or 'Non précisé'
            motifs_counts[label] = motifs_counts.get(label, 0) + 1
        top_motifs = [
            {'motif': m, 'nb': n}
            for m, n in sorted(motifs_counts.items(), key=lambda x: -x[1])[:5]
        ]

        statut_articles = {'total': total_conf, 'ok': ok_conf, 'ko': ko_conf, 'top_motifs': top_motifs}
    except Exception:
        statut_articles = {'total': 0, 'ok': 0, 'ko': 0, 'top_motifs': []}

    return JsonResponse({
        'periode': {'debut': d1.isoformat(), 'fin': d2.isoformat()},
        'asten': asten,
        'gpv': gpv,
        'br': br_data,
        'legend': legend,
        'factures_asten': factures_asten,
        'facture_sage': facture_sage,
        'version_asten': version_asten_data,
        'statut_articles': statut_articles,
    })


def rapport_quotidien(request):
    """Prévisualisation web du récap (même contenu/HTML que le mail envoyé
    par cron) sur un jour ou une période — permet de voir le récap depuis
    l'UI même si le mail automatique n'est pas passé, et de renvoyer
    manuellement."""
    from datetime import date as _date
    from dashboard.services_rapport_quotidien import (
        construire_html, destinataires_configures, sections_actives, SECTIONS_DISPONIBLES,
    )

    def _parse_date(valeur, defaut):
        valeur = (valeur or '').strip()
        try:
            return _date.fromisoformat(valeur) if valeur else defaut
        except ValueError:
            return defaut

    aujourdhui = _date.today()
    date_debut = _parse_date(request.GET.get('date_debut') or request.GET.get('date'), aujourdhui)
    date_fin = _parse_date(request.GET.get('date_fin'), date_debut)
    if date_fin < date_debut:
        date_debut, date_fin = date_fin, date_debut

    actives = sections_actives()
    html, _sections = construire_html(date_debut, date_fin, actives=actives)
    # Dans l'aperçu web, "cid:logo_prosuma" (réservé à la pièce jointe inline
    # du vrai mail) ne résout rien : on le remplace par l'URL statique.
    html = html.replace('cid:logo_prosuma', static('core/favicon.png'))
    return render(request, 'dashboard/rapport_quotidien_preview.html', {
        'date_debut': date_debut.isoformat(),
        'date_fin': date_fin.isoformat(),
        'rapport_html': html,
        'destinataires_configures': destinataires_configures(),
        'sections_disponibles': [
            {'id': sid, 'titre': titre, 'actif': sid in actives} for sid, titre in SECTIONS_DISPONIBLES
        ],
        'heure_envoi': _config_rapport_courante().heure_envoi,
    })


@require_http_methods(["POST"])
def api_envoyer_rapport_quotidien(request):
    """Envoi manuel du récap (bouton de secours si le cron de 16h30 n'est
    pas passé, ou pour renvoyer un jour/une période précise)."""
    from datetime import date as _date
    from dashboard.services_rapport_quotidien import destinataires_configures, envoyer_rapport

    def _parse_date(valeur, defaut):
        valeur = (valeur or '').strip()
        return _date.fromisoformat(valeur) if valeur else defaut

    try:
        aujourdhui = _date.today()
        date_debut = _parse_date(request.POST.get('date_debut') or request.POST.get('date'), aujourdhui)
        date_fin = _parse_date(request.POST.get('date_fin'), date_debut)
    except ValueError:
        return JsonResponse({'error': "Date invalide (attendu AAAA-MM-JJ)."}, status=400)
    if date_fin < date_debut:
        date_debut, date_fin = date_fin, date_debut

    destinataires_raw = request.POST.get('destinataires', '').strip()
    destinataires = [e.strip() for e in destinataires_raw.split(',') if e.strip()] \
        or destinataires_configures()
    if not destinataires:
        return JsonResponse({
            'error': "Aucun destinataire configuré. Ajoutez-en depuis cette page, "
                     "ou via RAPPORT_QUOTIDIEN_DESTINATAIRES dans .env."
        }, status=400)

    sections_list = request.POST.getlist('sections')
    actives = set(sections_list) if sections_list else None

    try:
        envoyer_rapport(date_debut, destinataires, date_fin=date_fin, actives=actives)
    except Exception as e:
        return JsonResponse({'error': f"Échec de l'envoi : {e}"}, status=500)

    return JsonResponse({
        'status': 'sent', 'destinataires': destinataires,
        'date_debut': date_debut.isoformat(), 'date_fin': date_fin.isoformat(),
    })


def _config_rapport_courante():
    """Config actuelle du récap (dernière ligne), ou une instance vide si
    aucune n'existe encore — jamais sauvegardée telle quelle, juste un
    point de départ pour ne modifier qu'un seul champ à la fois."""
    from dashboard.models import RapportQuotidienConfig

    return RapportQuotidienConfig.objects.order_by('-date_modification').first() \
        or RapportQuotidienConfig()


@require_http_methods(["POST"])
def api_enregistrer_destinataires_rapport(request):
    """Ajoute un/des destinataire(s) à la liste existante du récap quotidien
    (ne remplace plus toute la liste), utilisée ensuite par le cron de 16h30
    et l'envoi manuel. Préserve la sélection de sections déjà enregistrée
    (nouvelle ligne, mêmes sections)."""
    from dashboard.models import RapportQuotidienConfig

    destinataires_raw = request.POST.get('destinataires', '').strip()
    nouveaux = [e.strip() for e in destinataires_raw.split(',') if e.strip()]

    import re
    email_re = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
    invalides = [e for e in nouveaux if not email_re.match(e)]
    if invalides:
        return JsonResponse({'error': f"Email(s) invalide(s) : {', '.join(invalides)}"}, status=400)

    config_actuelle = _config_rapport_courante()
    existants = config_actuelle.liste_destinataires()
    # Fusion sans doublon (insensible à la casse), en gardant l'ordre existant
    existants_lower = {e.lower() for e in existants}
    emails = existants + [e for e in nouveaux if e.lower() not in existants_lower]

    RapportQuotidienConfig.objects.create(destinataires=', '.join(emails), sections=config_actuelle.sections)
    return JsonResponse({'status': 'saved', 'destinataires': emails})


@require_http_methods(["POST"])
def api_retirer_destinataire_rapport(request):
    """Retire un seul destinataire de la liste du récap quotidien."""
    from dashboard.models import RapportQuotidienConfig

    email_a_retirer = request.POST.get('email', '').strip().lower()
    if not email_a_retirer:
        return JsonResponse({'error': "Email manquant."}, status=400)

    config_actuelle = _config_rapport_courante()
    emails = [e for e in config_actuelle.liste_destinataires() if e.lower() != email_a_retirer]

    RapportQuotidienConfig.objects.create(destinataires=', '.join(emails), sections=config_actuelle.sections)
    return JsonResponse({'status': 'saved', 'destinataires': emails})


@require_http_methods(["POST"])
def api_enregistrer_sections_rapport(request):
    """Sauvegarde la sélection de sections à inclure dans le récap (cases à
    cocher de l'UI), utilisée ensuite par le cron de 16h30 et l'envoi
    manuel. Préserve les destinataires déjà enregistrés."""
    from dashboard.models import RapportQuotidienConfig
    from dashboard.services_rapport_quotidien import SECTIONS_DISPONIBLES

    ids_valides = {sid for sid, _ in SECTIONS_DISPONIBLES}
    sections = [s for s in request.POST.getlist('sections') if s in ids_valides]

    destinataires_actuels = _config_rapport_courante().destinataires
    RapportQuotidienConfig.objects.create(destinataires=destinataires_actuels, sections=', '.join(sections))
    return JsonResponse({'status': 'saved', 'sections': sections})


@require_http_methods(["POST"])
def api_enregistrer_heure_rapport(request):
    """Change l'heure d'envoi du récap quotidien global (admin), lue par le
    cron rapport_quotidien_email (tourne toutes les 15 min, vérifie si
    l'heure configurée est atteinte) — permet de changer l'heure sans
    toucher au crontab du serveur."""
    import datetime as dt
    from dashboard.models import RapportQuotidienConfig

    heure_str = request.POST.get('heure_envoi', '').strip()
    try:
        heure_envoi = dt.datetime.strptime(heure_str, '%H:%M').time()
    except ValueError:
        return JsonResponse({'error': "Heure invalide (format attendu HH:MM)."}, status=400)

    config_actuelle = _config_rapport_courante()
    RapportQuotidienConfig.objects.create(
        destinataires=config_actuelle.destinataires,
        sections=config_actuelle.sections,
        heure_envoi=heure_envoi,
    )
    return JsonResponse({'status': 'saved', 'heure_envoi': heure_envoi.strftime('%H:%M')})


def rapport_magasin_config(request):
    """Page de configuration des abonnements au récap par magasin : chaque
    destinataire reçoit, par email, uniquement les données de son/ses
    magasin(s), quotidien ou hebdomadaire."""
    from dashboard.models import AbonnementMagasinRapport, SectionsDefautMagasin
    from core.models import Magasin
    from dashboard.services_rapport_quotidien import SECTIONS_DISPONIBLES

    abonnements = AbonnementMagasinRapport.objects.all()
    magasins = list(Magasin.objects.order_by('code').values('code', 'nom'))
    config_defaut = SectionsDefautMagasin.objects.order_by('-date_modification').first()
    sections_defaut = config_defaut.liste_sections() if config_defaut else []
    return render(request, 'dashboard/rapport_magasin_config.html', {
        'abonnements': abonnements,
        'magasins': magasins,
        'sections_disponibles': SECTIONS_DISPONIBLES,
        'sections_defaut': sections_defaut,
    })


@require_http_methods(["POST"])
def api_enregistrer_sections_defaut_magasin(request):
    """Enregistre les sections par défaut pour les abonnements au récap par
    magasin. Si appliquer_a_tous=1, réapplique aussi ce défaut à tous les
    abonnements existants qui ne sont pas personnalisés individuellement
    (sections_personnalisees=False) — jamais à ceux marqués comme
    personnalisés, pour ne pas écraser un choix volontaire."""
    from dashboard.models import SectionsDefautMagasin, AbonnementMagasinRapport
    from dashboard.services_rapport_quotidien import SECTIONS_DISPONIBLES

    ids_valides = {sid for sid, _ in SECTIONS_DISPONIBLES}
    sections_choisies = [s.strip() for s in request.POST.getlist('sections') if s.strip()]
    sections_invalides = [s for s in sections_choisies if s not in ids_valides]
    if sections_invalides:
        return JsonResponse({'error': f"Section(s) inconnue(s) : {', '.join(sections_invalides)}"}, status=400)
    sections_str = ', '.join(sections_choisies)

    SectionsDefautMagasin.objects.create(sections=sections_str)

    nb_appliques = 0
    if request.POST.get('appliquer_a_tous', '').strip() == '1':
        nb_appliques = AbonnementMagasinRapport.objects.filter(
            sections_personnalisees=False
        ).update(sections=sections_str)

    return JsonResponse({'status': 'saved', 'sections': sections_choisies, 'nb_appliques': nb_appliques})


@require_http_methods(["POST"])
def api_creer_abonnement_magasin(request):
    """Crée un nouvel abonnement au récap par magasin."""
    import re
    from dashboard.models import AbonnementMagasinRapport
    from core.models import Magasin

    email = request.POST.get('email', '').strip()
    if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
        return JsonResponse({'error': f"Email invalide : {email}"}, status=400)

    tous_magasins = request.POST.get('tous_magasins', '').strip() == '1'
    if tous_magasins:
        magasins_str = '*'
    else:
        codes_magasins = [c.strip() for c in request.POST.getlist('magasins') if c.strip()]
        if not codes_magasins:
            return JsonResponse({'error': "Sélectionnez au moins un magasin, ou cochez « Tous les magasins »."}, status=400)

        codes_valides = set(Magasin.objects.filter(code__in=codes_magasins).values_list('code', flat=True))
        codes_invalides = [c for c in codes_magasins if c not in codes_valides]
        if codes_invalides:
            return JsonResponse({'error': f"Code(s) magasin inconnu(s) : {', '.join(codes_invalides)}"}, status=400)
        magasins_str = ', '.join(codes_magasins)

    # Plusieurs fréquences peuvent être cochées en même temps (ex: Quotidien
    # ET Hebdomadaire) : un abonnement distinct est créé par fréquence, pour
    # que chacun garde sa propre logique d'envoi (doit_envoyer()) et son
    # propre historique (derniere_envoi) indépendamment des autres.
    frequences_valides = dict(AbonnementMagasinRapport.FREQUENCE_CHOICES)
    frequences = [f for f in request.POST.getlist('frequences') if f in frequences_valides]
    if not frequences:
        # Compat : ancien champ 'frequence' (valeur unique)
        frequence_unique = request.POST.get('frequence', '').strip()
        if frequence_unique in frequences_valides:
            frequences = [frequence_unique]
    if not frequences:
        return JsonResponse({'error': "Sélectionnez au moins une fréquence."}, status=400)

    # Plusieurs jours de la semaine peuvent être cochés pour un envoi
    # hebdomadaire (ex: Lundi ET Vendredi) : un abonnement distinct par jour,
    # même logique que pour les fréquences cumulables.
    jours_semaine = [int(j) for j in request.POST.getlist('jours_semaine') if j.isdigit() and 0 <= int(j) <= 6]
    if not jours_semaine:
        # Compat : ancien champ 'jour_semaine' (valeur unique)
        jour_semaine_unique = request.POST.get('jour_semaine', '').strip()
        if jour_semaine_unique.isdigit():
            jours_semaine = [int(jour_semaine_unique)]
    if 'hebdomadaire' in frequences and not jours_semaine:
        return JsonResponse({'error': "Précisez au moins un jour de la semaine pour un envoi hebdomadaire."}, status=400)

    jour_mois = request.POST.get('jour_mois', '').strip()
    jour_mois = int(jour_mois) if jour_mois.isdigit() else None
    if 'mensuel' in frequences and (jour_mois is None or not (1 <= jour_mois <= 28)):
        return JsonResponse({'error': "Précisez un jour du mois valide (1 à 28) pour un envoi mensuel."}, status=400)

    heure_envoi_str = request.POST.get('heure_envoi', '').strip()
    import datetime as _dt
    try:
        heure_envoi = _dt.datetime.strptime(heure_envoi_str, '%H:%M').time() if heure_envoi_str else _dt.time(16, 30)
    except ValueError:
        return JsonResponse({'error': "Heure d'envoi invalide (format attendu HH:MM)."}, status=400)

    from dashboard.models import SectionsDefautMagasin
    from dashboard.services_rapport_quotidien import SECTIONS_DISPONIBLES
    ids_valides = {sid for sid, _ in SECTIONS_DISPONIBLES}

    personnalise = request.POST.get('sections_personnalisees', '').strip() == '1'
    if personnalise:
        sections_choisies = [s.strip() for s in request.POST.getlist('sections') if s.strip()]
        sections_invalides = [s for s in sections_choisies if s not in ids_valides]
        if sections_invalides:
            return JsonResponse({'error': f"Section(s) inconnue(s) : {', '.join(sections_invalides)}"}, status=400)
        sections_str = ', '.join(sections_choisies)
    else:
        # Pas de personnalisation : utilise le défaut global, qui pourra
        # changer plus tard sans avoir à retoucher cet abonnement (voir
        # api_enregistrer_sections_defaut_magasin / "appliquer à tous").
        config_defaut = SectionsDefautMagasin.objects.order_by('-date_modification').first()
        sections_str = config_defaut.sections if config_defaut else ''

    ids_crees = []
    for freq in frequences:
        if freq == 'hebdomadaire':
            for js in jours_semaine:
                abo = AbonnementMagasinRapport.objects.create(
                    email=email, magasins=magasins_str, sections=sections_str,
                    sections_personnalisees=personnalise,
                    frequence=freq, jour_semaine=js, jour_mois=None,
                    heure_envoi=heure_envoi,
                )
                ids_crees.append(abo.id)
        else:
            abo = AbonnementMagasinRapport.objects.create(
                email=email, magasins=magasins_str, sections=sections_str,
                sections_personnalisees=personnalise,
                frequence=freq, jour_semaine=None,
                jour_mois=jour_mois if freq == 'mensuel' else None,
                heure_envoi=heure_envoi,
            )
            ids_crees.append(abo.id)
    return JsonResponse({'status': 'created', 'ids': ids_crees})


@require_http_methods(["POST"])
def api_supprimer_abonnement_magasin(request, abonnement_id):
    from dashboard.models import AbonnementMagasinRapport

    AbonnementMagasinRapport.objects.filter(id=abonnement_id).delete()
    return JsonResponse({'status': 'deleted'})


@require_http_methods(["POST"])
def api_basculer_abonnement_magasin(request, abonnement_id):
    """Active/désactive un abonnement sans le supprimer."""
    from dashboard.models import AbonnementMagasinRapport

    abo = AbonnementMagasinRapport.objects.filter(id=abonnement_id).first()
    if not abo:
        return JsonResponse({'error': "Abonnement introuvable."}, status=404)
    abo.actif = not abo.actif
    abo.save(update_fields=['actif'])
    return JsonResponse({'status': 'ok', 'actif': abo.actif})


@require_http_methods(["POST"])
def api_envoyer_abonnement_magasin_maintenant(request, abonnement_id):
    """Envoie immédiatement le récap de cet abonnement (test manuel), sans
    attendre le cron ni se soucier de doit_envoyer()/derniere_envoi — ne
    modifie pas derniere_envoi pour ne pas perturber le prochain envoi
    automatique prévu par le cron."""
    from datetime import date, timedelta
    from dashboard.models import AbonnementMagasinRapport
    from dashboard.services_rapport_quotidien import envoyer_rapport_magasin

    abo = AbonnementMagasinRapport.objects.filter(id=abonnement_id).first()
    if not abo:
        return JsonResponse({'error': "Abonnement introuvable."}, status=404)

    jour = date.today()
    date_debut = jour - timedelta(days=6) if abo.frequence == 'hebdomadaire' else jour
    actives = set(abo.liste_sections()) if abo.liste_sections() else None

    try:
        envoyer_rapport_magasin(
            date_debut, jour, abo.liste_magasins(), abo.email, actives=actives,
        )
    except Exception as e:
        return JsonResponse({'error': f"Échec de l'envoi : {e}"}, status=500)

    return JsonResponse({'status': 'envoye'})


def historique_rapports(request):
    """Liste des récaps réellement envoyés (global et par magasin), les plus
    récents d'abord — pour retrouver facilement ce qui a été envoyé à une
    date donnée sans fouiller les boîtes mail."""
    from dashboard.models import HistoriqueRapportEnvoye

    entrees = HistoriqueRapportEnvoye.objects.all()[:200]
    return render(request, 'dashboard/historique_rapports.html', {'entrees': entrees})


def historique_rapport_detail(request, entree_id):
    """Affiche le HTML exact d'un récap déjà envoyé, tel qu'il est parti à
    l'époque (snapshot figé, ne change pas même si les données sous-jacentes
    changent depuis)."""
    from django.http import Http404
    from dashboard.models import HistoriqueRapportEnvoye

    try:
        entree = HistoriqueRapportEnvoye.objects.get(id=entree_id)
    except HistoriqueRapportEnvoye.DoesNotExist:
        raise Http404("Récap introuvable dans l'historique.")
    # "cid:logo_prosuma" n'est résolu que dans le vrai mail (pièce jointe
    # inline) : dans cet aperçu web, on le remplace par l'URL statique.
    entree.html = entree.html.replace('cid:logo_prosuma', static('core/favicon.png'))
    return render(request, 'dashboard/historique_rapport_detail.html', {'entree': entree})
