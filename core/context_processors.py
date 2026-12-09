from django.conf import settings
from django.utils import timezone


def config_run_auto(request):
    """Expose l'intervalle de run_auto.py (config.env) pour le compteur 'Prochain import' du bandeau."""
    try:
        return {'intervalle_run_auto_minutes': int(getattr(settings, 'INTERVALLE_RUN_AUTO_MINUTES', 2))}
    except (TypeError, ValueError):
        return {'intervalle_run_auto_minutes': 2}


def ecarts_notification(request):
    """Compte les écarts ouverts créés depuis la dernière visite de la page écarts."""
    if not request.user.is_authenticated:
        return {'nb_nouveaux_ecarts': 0}

    try:
        from ecarts.models import EcartCommande, EcartGPV, EcartLegend

        last_seen = request.session.get('ecarts_last_seen')

        if last_seen:
            from django.utils.dateparse import parse_datetime
            last_seen_dt = parse_datetime(last_seen)
            nb = (
                EcartCommande.objects.filter(statut='ouvert', date_creation__gt=last_seen_dt)
                .exclude(commande_asten__validee_par='Validation automatique').count()
                + EcartGPV.objects.filter(statut='ouvert', date_creation__gt=last_seen_dt).count()
                + EcartLegend.objects.filter(statut='ouvert', date_creation__gt=last_seen_dt).count()
            )
        else:
            nb = 0
    except Exception:
        nb = 0

    return {'nb_nouveaux_ecarts': nb}
