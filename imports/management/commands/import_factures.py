"""
Management command : python manage.py import_factures

Importe uniquement les factures (Cyrus + Asten), sans toucher aux
commandes, BR ou entrée journal. Rafraîchit la vue matérialisée
mv_factures_joined et vide le cache associé si un import a eu lieu.
"""
from django.core.management.base import BaseCommand
from imports.services import (
    importer_factures_cyrus_en_base,
    importer_factures_asten_en_base,
    scanner_factures_sage,
    scanner_factures_backup,
)


class Command(BaseCommand):
    help = "Importe uniquement les factures Cyrus/Asten et rafraîchit la vue matérialisée"

    def handle(self, *args, **options):
        try:
            scanner_factures_sage()
        except Exception as e:
            self.stderr.write(self.style.ERROR(f"Erreur scan Facture Sage: {e}"))

        try:
            scanner_factures_backup()
        except Exception as e:
            self.stderr.write(self.style.ERROR(f"Erreur scan Facture Backup: {e}"))

        try:
            cyrus_recharge = importer_factures_cyrus_en_base()
            asten_recharge = importer_factures_asten_en_base()
        except Exception as e:
            self.stderr.write(self.style.ERROR(f"Erreur import factures en base: {e}"))
            raise

        factures_importees = bool(cyrus_recharge or asten_recharge)

        if factures_importees:
            try:
                from django.db import connection
                from django.core.cache import cache
                with connection.cursor() as cur:
                    cur.execute("SET lock_timeout = '30s'")
                    cur.execute('REFRESH MATERIALIZED VIEW mv_factures_joined')
                cache.delete('factures_verification_v1')
                cache.delete('factures_stats_sql_v1')
                self.stdout.write(self.style.SUCCESS(
                    "[import_factures] Factures importées, mv_factures_joined rafraîchie, cache vidé"
                ))
            except Exception as e:
                self.stderr.write(self.style.ERROR(f"Erreur refresh vue matérialisée: {e}"))
        else:
            self.stdout.write("[import_factures] Aucune nouvelle facture à importer")
