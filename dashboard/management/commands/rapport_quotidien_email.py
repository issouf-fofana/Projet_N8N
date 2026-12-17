"""
Envoie un email de récap quotidien (commandes Asten/GPV/Legend, Factures
Asten, Sage, BR, Version Asten) — lancé en cron en fin de journée.

Réutilise api_presentation_hebdo_data (dashboard/views.py) via RequestFactory
plutôt que de recalculer les mêmes chiffres : cette vue existe déjà et sert
le diaporama hebdomadaire, ses requêtes sont donc déjà testées et à jour avec
le reste de l'application (une seule source de vérité pour ces KPI).
"""
from datetime import date

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand
from django.test import RequestFactory


def _ligne(nom, d):
    total = d.get('total', 0)
    integrees = d.get('integrees', d.get('nb_ok', 0))
    non_integrees = d.get('non_integrees', 0)
    if total == 0 and non_integrees == 0 and integrees == 0:
        return f"{nom:<20} : aucune donnée aujourd'hui"
    return f"{nom:<20} : {total} total | {integrees} OK | {non_integrees} écart(s)"


class Command(BaseCommand):
    help = "Envoie le récap quotidien (Asten/GPV/Legend/Factures/Sage/BR/Version) par email"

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
        jour = options['date'].strip() or date.today().isoformat()

        destinataires = [e.strip() for e in options['destinataires'].split(',') if e.strip()] \
            or settings.RAPPORT_QUOTIDIEN_DESTINATAIRES
        if not destinataires:
            self.stderr.write(
                "Aucun destinataire : configurez RAPPORT_QUOTIDIEN_DESTINATAIRES "
                "dans .env (adresses séparées par des virgules), ou passez --destinataires."
            )
            return

        # Appel interne de la vue existante (même source de données que le
        # diaporama hebdomadaire), bornée à une seule journée (debut=fin=jour).
        from dashboard.views import api_presentation_hebdo_data
        factory = RequestFactory()
        request = factory.get('/dashboard/api/presentation-hebdo-data/', {
            'date_debut': jour, 'date_fin': jour,
        })
        response = api_presentation_hebdo_data(request)
        if response.status_code != 200:
            self.stderr.write(f"Erreur lors du calcul des données ({response.status_code})")
            return

        import json
        data = json.loads(response.content)

        lignes = [
            f"Récap quotidien — {jour}",
            "=" * 50,
            "",
            "COMMANDES",
            _ligne("Asten", data['asten']),
            _ligne("GPV", data['gpv']),
            _ligne("Legend", data['legend']),
            _ligne("BR", data['br']),
            "",
            "FACTURES",
            _ligne("Facture Asten", data['factures_asten']),
            f"{'Facture Sage':<20} : {data['facture_sage'].get('nb_fichiers', 0)} fichier(s) | "
            f"{data['facture_sage'].get('total_lignes', 0)} ligne(s)"
            + (f" | ⚠️ {data['facture_sage']['jours_manquants']} jour(s) sans dépôt"
               if data['facture_sage'].get('jours_manquants') else ""),
            "",
            "VERSION ASTEN",
            f"{'Version Asten':<20} : {data['version_asten'].get('nb_ok', 0)} OK | "
            f"{data['version_asten'].get('nb_warning', 0)} warning | "
            f"{data['version_asten'].get('nb_error', 0)} erreur(s)",
        ]

        # Top motifs d'écarts, si présents, pour ne pas juste donner un chiffre
        # brut sans piste d'action.
        for label, key in [("Asten", 'asten'), ("GPV", 'gpv'), ("Legend", 'legend')]:
            motifs = data.get(key, {}).get('top_motifs') or []
            if motifs:
                lignes.append("")
                lignes.append(f"Top motifs écarts {label} :")
                for m in motifs[:3]:
                    lignes.append(f"  - {m['motif']} : {m['nb']}")

        corps = "\n".join(lignes)

        send_mail(
            subject=f"[Projet N8N] Récap quotidien {jour}",
            message=corps,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=destinataires,
            fail_silently=False,
        )
        self.stdout.write(self.style.SUCCESS(
            f"Rapport envoyé à {len(destinataires)} destinataire(s) : {', '.join(destinataires)}"
        ))
