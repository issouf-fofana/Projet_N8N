"""
Envoie un email de récap quotidien (commandes Asten/GPV/Legend/BR, Factures
Asten/Sage, Version Asten), avec le détail intégré/non intégré par magasin
pour chaque système.

Lancé en cron toutes les 15 min (comme rapport_magasin_email) : l'envoi n'a
lieu que si l'heure configurée (RapportQuotidienConfig.heure_envoi, modifiable
depuis /dashboard/rapport-quotidien/) est atteinte et n'a pas déjà eu lieu
aujourd'hui (derniere_envoi), pour permettre de changer l'heure sans toucher
au crontab du serveur. --force ignore cette vérification (test manuel).

La construction des données/HTML est partagée avec la vue web (voir
dashboard/services_rapport_quotidien.py et dashboard/views.py::rapport_quotidien
/ api_envoyer_rapport_quotidien) pour n'avoir qu'une seule logique de calcul.
"""
import datetime as dt

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from dashboard.models import RapportQuotidienConfig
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
        parser.add_argument(
            '--force', action='store_true',
            help="Ignore l'heure configurée et derniere_envoi : envoie immédiatement (test manuel)"
        )

    def handle(self, *args, **options):
        jour_str = options['date'].strip() or dt.date.today().isoformat()
        jour = dt.date.fromisoformat(jour_str)

        config = RapportQuotidienConfig.objects.order_by('-date_modification').first()

        if not options['force']:
            if config and config.derniere_envoi == jour:
                return  # déjà envoyé aujourd'hui
            heure_envoi = config.heure_envoi if config else dt.time(16, 30)
            if timezone.localtime().time() < heure_envoi:
                return  # heure pas encore atteinte

        destinataires = [e.strip() for e in options['destinataires'].split(',') if e.strip()] \
            or destinataires_configures()
        if not destinataires:
            raise CommandError(
                "Aucun destinataire : configurez-les depuis /dashboard/rapport-quotidien/, "
                "ou RAPPORT_QUOTIDIEN_DESTINATAIRES dans .env, ou passez --destinataires."
            )

        envoyer_rapport(jour, destinataires)

        if config:
            config.derniere_envoi = jour
            config.save(update_fields=['derniere_envoi'])

        self.stdout.write(self.style.SUCCESS(
            f"Rapport envoyé à {len(destinataires)} destinataire(s) : {', '.join(destinataires)}"
        ))
