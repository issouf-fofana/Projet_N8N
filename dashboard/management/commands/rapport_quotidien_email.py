"""
Envoie un email de récap quotidien (commandes Asten/GPV/Legend/BR, Factures
Asten/Sage, Version Asten) — lancé en cron en fin de journée, avec le détail
intégré/non intégré par magasin pour chaque système.

La construction des données/HTML est partagée avec la vue web (voir
dashboard/services_rapport_quotidien.py et dashboard/views.py::rapport_quotidien
/ api_envoyer_rapport_quotidien) pour n'avoir qu'une seule logique de calcul.
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from dashboard.services_rapport_quotidien import destinataires_configures, envoyer_rapport


class Command(BaseCommand):
    help = "Envoie le récap quotidien (Asten/GPV/Legend/BR/Factures/Sage/Version) par email, détaillé par magasin"

    def add_arguments(self, parser):
        parser.add_argument(
            '--date', default='',
            help="Jour à récapituler (AAAA-MM-JJ), défaut : aujourd'hui"
        )
        parser.add_argument(
            '--destinataires', default='',
            help="Liste d'emails séparés par virgule (défaut : config UI, sinon settings.RAPPORT_QUOTIDIEN_DESTINATAIRES)"
        )

    def handle(self, *args, **options):
        jour_str = options['date'].strip() or date.today().isoformat()
        jour = date.fromisoformat(jour_str)

        destinataires = [e.strip() for e in options['destinataires'].split(',') if e.strip()] \
            or destinataires_configures()
        if not destinataires:
            raise CommandError(
                "Aucun destinataire : configurez-les depuis /dashboard/rapport-quotidien/, "
                "ou RAPPORT_QUOTIDIEN_DESTINATAIRES dans .env, ou passez --destinataires."
            )

        envoyer_rapport(jour, destinataires)

        self.stdout.write(self.style.SUCCESS(
            f"Rapport envoyé à {len(destinataires)} destinataire(s) : {', '.join(destinataires)}"
        ))
