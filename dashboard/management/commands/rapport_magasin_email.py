"""
Envoie, pour chaque abonnement actif (AbonnementMagasinRapport), le récap
filtré sur le(s) magasin(s) de ce destinataire — quotidien (la veille) ou
hebdomadaire (les 7 derniers jours), selon sa préférence.

Lancé en cron toutes les 15 min (contrairement à rapport_quotidien_email,
lancé une fois à 16h30) : chaque abonnement n'est traité que le jour où il
est réellement dû (cf. AbonnementMagasinRapport.doit_envoyer), avec une
marque derniere_envoi pour éviter un double envoi si le cron retombe sur le
même jour avant minuit.
"""
from datetime import date, timedelta

from django.core.management.base import BaseCommand

from dashboard.models import AbonnementMagasinRapport
from dashboard.services_rapport_quotidien import envoyer_rapport_magasin


class Command(BaseCommand):
    help = "Envoie le récap par magasin aux abonnés dont l'envoi est dû aujourd'hui (quotidien ou hebdomadaire)"

    def add_arguments(self, parser):
        parser.add_argument(
            '--date', default='',
            help="Jour de référence (AAAA-MM-JJ), défaut : aujourd'hui"
        )
        parser.add_argument(
            '--force', action='store_true',
            help="Ignore doit_envoyer() et derniere_envoi : envoie à tous les abonnements actifs (test manuel)"
        )

    def handle(self, *args, **options):
        jour_str = options['date'].strip() or date.today().isoformat()
        jour = date.fromisoformat(jour_str)

        abonnements = AbonnementMagasinRapport.objects.filter(actif=True)
        envoyes, erreurs = 0, 0

        for abo in abonnements:
            if not options['force'] and not abo.doit_envoyer(jour):
                continue

            date_debut = jour - timedelta(days=6) if abo.frequence == 'hebdomadaire' else jour
            actives = set(abo.liste_sections()) if abo.liste_sections() else None

            try:
                envoyer_rapport_magasin(
                    date_debut, jour, abo.liste_magasins(), abo.email, actives=actives,
                )
                abo.derniere_envoi = jour
                abo.save(update_fields=['derniere_envoi'])
                envoyes += 1
                self.stdout.write(self.style.SUCCESS(
                    f"OK — {abo.email} ({abo.magasins}, {abo.frequence})"
                ))
            except Exception as e:
                erreurs += 1
                self.stdout.write(self.style.ERROR(f"ÉCHEC — {abo.email} : {e}"))

        self.stdout.write(self.style.SUCCESS(
            f"Terminé — {envoyes} envoyé(s), {erreurs} échec(s), {abonnements.count()} abonnement(s) actif(s)"
        ))
