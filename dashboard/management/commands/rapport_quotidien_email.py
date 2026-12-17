"""
Envoie un email de récap quotidien (commandes Asten/GPV/Legend/BR, Factures
Asten/Sage, Version Asten) — lancé en cron en fin de journée, avec le détail
intégré/non intégré par magasin pour chaque système.
"""
from datetime import date

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.management.base import BaseCommand
from django.db.models import Count, Q
from django.template.loader import render_to_string


def _par_magasin_commande(commande_model, ecart_model, ecart_fk, jour, champ_date='date_commande'):
    """
    Regroupe par magasin (code_magasin -> Magasin.nom) le total de commandes
    du jour et le nombre non intégré (écart statut='ouvert'), pour un modèle
    de commande qui a un FK code_magasin direct (Asten, GPV) — pas Legend,
    qui n'a pas de code_magasin (voir _par_depot_legend).
    """
    totaux = dict(
        commande_model.objects.filter(**{f'{champ_date}': jour})
        .values('code_magasin', 'code_magasin__nom')
        .annotate(n=Count('id'))
        .values_list('code_magasin', 'n')
    )
    noms = dict(
        commande_model.objects.filter(**{f'{champ_date}': jour})
        .values_list('code_magasin', 'code_magasin__nom')
        .distinct()
    )
    non_integrees = dict(
        ecart_model.objects.filter(
            statut='ouvert', **{f'{ecart_fk}__{champ_date}': jour}
        )
        .values(f'{ecart_fk}__code_magasin')
        .annotate(n=Count('id'))
        .values_list(f'{ecart_fk}__code_magasin', 'n')
    )
    lignes = []
    for code, total in sorted(totaux.items(), key=lambda x: -x[1]):
        ni = non_integrees.get(code, 0)
        lignes.append({
            'nom': noms.get(code) or code,
            'total': total,
            'non_integrees': ni,
            'integrees': max(0, total - ni),
        })
    return lignes


def _par_depot_legend(jour):
    """Legend n'a pas de code_magasin (voir legend/models.py) : regroupé par
    depot_origine à la place."""
    from legend.models import CommandeLegend
    from ecarts.models import EcartLegend

    totaux = dict(
        CommandeLegend.objects.filter(date_commande=jour, exportee=True)
        .values('depot_origine').annotate(n=Count('id')).values_list('depot_origine', 'n')
    )
    non_integrees = dict(
        EcartLegend.objects.filter(statut='ouvert', commande_legend__date_commande=jour)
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


def _par_magasin_br(jour):
    from br.models import BRAsten

    q0 = Q(statut_ic__icontains='Quantité 0') | Q(statut_ic__icontains='quantite_0') | Q(statut_ic__icontains='Quantite 0')
    qs = BRAsten.objects.filter(date_br=jour).exclude(q0)
    totaux = dict(
        qs.values('code_magasin', 'code_magasin__nom').annotate(n=Count('id')).values_list('code_magasin', 'n')
    )
    noms = dict(qs.values_list('code_magasin', 'code_magasin__nom').distinct())
    non_integrees = dict(
        qs.filter(ic_integre=False).values('code_magasin').annotate(n=Count('id')).values_list('code_magasin', 'n')
    )
    lignes = []
    for code, total in sorted(totaux.items(), key=lambda x: -x[1]):
        ni = non_integrees.get(code, 0)
        lignes.append({
            'nom': noms.get(code) or code,
            'total': total,
            'non_integrees': ni,
            'integrees': max(0, total - ni),
        })
    return lignes


def _par_magasin_factures_asten(jour):
    """mv_factures_joined (vue matérialisée) : cidc = code magasin,
    statut_effectif in (integre, integre_vide, non_integre)."""
    from django.db import connection
    from core.models import Magasin

    noms_magasins = dict(Magasin.objects.values_list('code', 'nom'))
    lignes = []
    with connection.cursor() as cur:
        cur.execute("""
            SELECT cidc,
                   COUNT(*) AS total,
                   SUM(CASE WHEN statut_effectif IN ('integre', 'integre_vide') THEN 1 ELSE 0 END) AS integrees,
                   SUM(CASE WHEN statut_effectif = 'non_integre' THEN 1 ELSE 0 END) AS non_integrees
            FROM mv_factures_joined
            WHERE dfac_date = %s
            GROUP BY cidc
            ORDER BY total DESC
        """, [jour])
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
}


class Command(BaseCommand):
    help = "Envoie le récap quotidien (Asten/GPV/Legend/BR/Factures/Sage/Version) par email, détaillé par magasin"

    def add_arguments(self, parser):
        parser.add_argument(
            '--date', default='',
            help="Jour à récapituler (AAAA-MM-JJ), défaut : aujourd'hui"
        )
        parser.add_argument(
            '--destinataires', default='',
            help="Liste d'emails séparés par virgule (défaut : settings.RAPPORT_QUOTIDIEN_DESTINATAIRES)"
        )

    def handle(self, *args, **options):
        jour_str = options['date'].strip() or date.today().isoformat()
        jour = date.fromisoformat(jour_str)

        destinataires = [e.strip() for e in options['destinataires'].split(',') if e.strip()] \
            or settings.RAPPORT_QUOTIDIEN_DESTINATAIRES
        if not destinataires:
            self.stderr.write(
                "Aucun destinataire : configurez RAPPORT_QUOTIDIEN_DESTINATAIRES "
                "dans .env (adresses séparées par des virgules), ou passez --destinataires."
            )
            return

        from asten.models import CommandeAsten
        from gpv.models import CommandeGPV
        from ecarts.models import EcartCommande, EcartGPV

        def _total_ni_int(lignes):
            total = sum(l['total'] for l in lignes)
            ni = sum(l['non_integrees'] for l in lignes)
            return total, max(0, total - ni), ni

        par_mag_asten = _par_magasin_commande(CommandeAsten, EcartCommande, 'commande_asten', jour)
        par_mag_gpv = _par_magasin_commande(CommandeGPV, EcartGPV, 'commande_gpv', jour, champ_date='date_creation__date')
        par_depot_legend = _par_depot_legend(jour)
        par_mag_br = _par_magasin_br(jour)
        par_mag_factures = _par_magasin_factures_asten(jour)

        t_asten, i_asten, ni_asten = _total_ni_int(par_mag_asten)
        t_gpv, i_gpv, ni_gpv = _total_ni_int(par_mag_gpv)
        t_legend, i_legend, ni_legend = _total_ni_int(par_depot_legend)
        t_br, i_br, ni_br = _total_ni_int(par_mag_br)
        t_fa, i_fa, ni_fa = _total_ni_int(par_mag_factures)

        from imports.models import FactureSage
        sage_qs = FactureSage.objects.filter(date_depot=jour)
        nb_fichiers_sage = sage_qs.count()
        total_lignes_sage = sum(s.nombre_lignes or 0 for s in sage_qs)

        try:
            from imports.services import get_versions_asten
            data_versions = (get_versions_asten(date_debut=jour, date_fin=jour) or {}).get('stats', {}) or {}
        except Exception:
            data_versions = {}

        sections = [
            {
                'titre': 'Commandes Asten', 'groupe': 'Commandes', 'icone': ICONES['asten'], 'bg': '#f0f7f0',
                'total': t_asten, 'integrees': i_asten, 'non_integrees': ni_asten,
                'par_magasin': par_mag_asten,
            },
            {
                'titre': 'Commandes GPV', 'groupe': 'Commandes', 'icone': ICONES['gpv'], 'bg': '#f0f4fa',
                'total': t_gpv, 'integrees': i_gpv, 'non_integrees': ni_gpv,
                'par_magasin': par_mag_gpv,
            },
            {
                'titre': 'Commandes Legend (par dépôt)', 'groupe': 'Commandes', 'icone': ICONES['legend'], 'bg': '#faf5ec',
                'total': t_legend, 'integrees': i_legend, 'non_integrees': ni_legend,
                'par_magasin': par_depot_legend,
            },
            {
                'titre': 'Bons de Réception (BR)', 'groupe': 'Commandes', 'icone': ICONES['br'], 'bg': '#f5f0fa',
                'total': t_br, 'integrees': i_br, 'non_integrees': ni_br,
                'par_magasin': par_mag_br,
            },
            {
                'titre': 'Factures Asten', 'groupe': 'Factures', 'icone': ICONES['factures'], 'bg': '#fcefe9',
                'total': t_fa, 'integrees': i_fa, 'non_integrees': ni_fa,
                'par_magasin': par_mag_factures,
            },
            {
                'titre': 'Factures Sage', 'groupe': 'Factures', 'icone': ICONES['factures'], 'bg': '#fcefe9',
                'total': nb_fichiers_sage, 'integrees': nb_fichiers_sage, 'non_integrees': 0,
                'par_magasin': [],
            },
            {
                'titre': 'Version Asten', 'groupe': 'Suivi', 'icone': ICONES['version'], 'bg': '#eef6fb',
                'total': data_versions.get('total', 0),
                'integrees': data_versions.get('nb_ok', 0),
                'non_integrees': data_versions.get('nb_error', 0),
                'par_magasin': [],
            },
        ]

        contexte = {
            'jour_affiche': jour.strftime('%A %d/%m/%Y'),
            'sections': sections,
            'dashboard_url': settings.SITE_URL,
        }

        html = render_to_string('dashboard/emails/rapport_quotidien.html', contexte)

        lignes_txt = [f"Récap quotidien — {jour_str}", "=" * 50, ""]
        for s in sections:
            lignes_txt.append(f"{s['titre']} : {s['total']} total | {s['integrees']} intégrée(s) | {s['non_integrees']} non intégrée(s)")
            for m in s['par_magasin']:
                lignes_txt.append(f"    {m['nom']:<30} : {m['total']} total | {m['integrees']} OK | {m['non_integrees']} écart(s)")
        lignes_txt.append("")
        lignes_txt.append(f"Dashboard : {settings.SITE_URL}")
        texte = "\n".join(lignes_txt)

        email = EmailMultiAlternatives(
            subject=f"[Projet N8N] Récap quotidien {jour_str}",
            body=texte,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=destinataires,
        )
        email.attach_alternative(html, "text/html")
        email.send(fail_silently=False)

        self.stdout.write(self.style.SUCCESS(
            f"Rapport envoyé à {len(destinataires)} destinataire(s) : {', '.join(destinataires)}"
        ))
