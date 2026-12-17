import json
import os
import threading
import time
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

LOGS_DIR   = Path(__file__).parent.parent / "Entree_journal" / "logs"
PROGRESS_F = LOGS_DIR / "verif_progress.json"

SMB_BACKUP = Path(
    os.environ.get(
        "SMB_BACKUP_PATH",
        "/run/user/1000/gvfs/smb-share:server=10.0.70.104,share=d/"
        "Cegid/AstenProd/ReferentielPrecom/Backup"
    )
)

# ─── état global de la vérification en cours ────────────────────────────────
_verif_lock   = threading.Lock()
_verif_thread = None


def _is_running():
    with _verif_lock:
        if _verif_thread is not None and _verif_thread.is_alive():
            return True
    # Fallback : vérifier le fichier de progression (au cas où le process a redémarré)
    if PROGRESS_F.exists():
        try:
            d = json.loads(PROGRESS_F.read_text(encoding="utf-8"))
            return bool(d.get("running"))
        except Exception:
            pass
    return False


def _run_in_thread(pos_filter, source_file):
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "Entree_journal"))
    import importlib
    import verif_points as vp
    importlib.reload(vp)   # au cas où le module était déjà chargé
    vp.run(pos_filter=pos_filter, source_file=source_file)


def _list_articlespoints_files():
    """
    Liste les fichiers dispo sur le partage SMB. Chaque appel fait un aller-retour
    réseau (glob + éventuel second glob + .exists() sur un montage CIFS), rejoué
    à chaque chargement de /verif-points/ : mis en cache 30s pour éviter de
    resolliciter le partage à chaque visite rapprochée de la page.
    """
    from django.core.cache import cache as _cache
    _cached = _cache.get('verif_points_fichiers_dispo')
    if _cached is not None:
        return _cached

    files = sorted(SMB_BACKUP.glob("999_articlespoints_*.csv"), reverse=True)
    if not files:
        sous = SMB_BACKUP / "articlespoints"
        if sous.exists():
            files = sorted(sous.glob("999_articlespoints_*.csv"), reverse=True)
    result = [f.name for f in files[:20]]
    _cache.set('verif_points_fichiers_dispo', result, 30)
    return result


def _list_rapports():
    """
    Historique des runs de vérification de points (verif_points_*.json).

    Volume faible aujourd'hui (runs manuels, pas de cron quotidien), mais
    même défaut que celui corrigé sur liste_corrections()/_list_controle_rapports
    ailleurs cette session : sorted(Path.glob()) matérialise tout le dossier
    avant de tronquer. os.scandir() + tri par nom (le timestamp
    %Y-%m-%d_%H-%M-%S du nom de fichier trie déjà chronologiquement) évite
    ça sans changer le comportement.
    """
    if not LOGS_DIR.exists():
        return []
    try:
        with os.scandir(LOGS_DIR) as it:
            noms = sorted(
                (e.name for e in it if e.is_file() and e.name.startswith("verif_points_") and e.name.endswith(".json")),
                reverse=True,
            )
    except FileNotFoundError:
        noms = []

    rapports = [LOGS_DIR / n for n in noms[:20]]
    result = []
    for p in rapports:
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            result.append({
                "filename":   p.name,
                "started_at": data.get("started_at", ""),
                "elapsed_s":  data.get("elapsed_s", ""),
                "source":     data.get("source_file", ""),
                "total":      data.get("total", 0),
                "ok":         data.get("ok", 0),
                "ecart":      data.get("ecart", 0),
                "absent":     data.get("absent", 0),
            })
        except Exception:
            result.append({"filename": p.name, "error": True})
    return result


def get_dernier_rapport():
    """Retourne le dernier rapport verif_points (pour le dashboard)."""
    if not LOGS_DIR.exists():
        return None
    rapports = sorted(LOGS_DIR.glob("verif_points_*.json"), reverse=True)
    if not rapports:
        return None
    try:
        with open(rapports[0], encoding="utf-8") as f:
            data = json.load(f)
        data["filename"] = rapports[0].name
        return data
    except Exception:
        return None


# ─── vues ────────────────────────────────────────────────────────────────────

def _smb_accessible():
    """SMB_BACKUP.exists() = stat réseau sur un montage CIFS, mis en cache 30s
    comme _list_articlespoints_files() pour la même raison."""
    from django.core.cache import cache as _cache
    _cached = _cache.get('verif_points_smb_accessible')
    if _cached is not None:
        return _cached
    result = SMB_BACKUP.exists()
    _cache.set('verif_points_smb_accessible', result, 30)
    return result


@login_required
def verif_points(request):
    rapports = _list_rapports()
    context = {
        "fichiers_dispo":  _list_articlespoints_files(),
        "rapports":        rapports,
        "dernier":         rapports[0] if rapports else None,
        "smb_accessible":  _smb_accessible(),
        "verif_en_cours":  _is_running(),
    }
    return render(request, "entree_journal/verif_points.html", context)


@login_required
@require_POST
def lancer_verif_points(request):
    global _verif_thread

    if _is_running():
        return JsonResponse({"error": "Une vérification est déjà en cours."}, status=409)

    pos_filter_raw = request.POST.get("pos", "").strip()
    fichier        = request.POST.get("fichier", "").strip()
    pos_filter = {p.strip() for p in pos_filter_raw.split(",") if p.strip()} if pos_filter_raw else None

    source_file = None
    if fichier:
        candidates = [SMB_BACKUP / fichier, SMB_BACKUP / "articlespoints" / fichier]
        found = next((p for p in candidates if p.exists()), None)
        if not found:
            return JsonResponse({"error": f"Fichier introuvable : {fichier}"}, status=400)
        source_file = str(found)

    with _verif_lock:
        t = threading.Thread(target=_run_in_thread, args=(pos_filter, source_file), daemon=True)
        _verif_thread = t
        t.start()

    return JsonResponse({"status": "started"})


@login_required
def progression_verif_points(request):
    """
    SSE : envoie l'état de progression toutes les 2 secondes.
    Se termine quand running=False dans le fichier de progression.
    """
    def event_stream():
        last_data = None
        idle = 0
        while True:
            time.sleep(2)
            try:
                if PROGRESS_F.exists():
                    raw = PROGRESS_F.read_text(encoding="utf-8")
                    if raw != last_data:
                        last_data = raw
                        idle = 0
                        yield f"data: {raw}\n\n"
                    else:
                        idle += 1
                    # Arrêter le stream si terminé et idle depuis 10s
                    try:
                        state = json.loads(raw)
                        if not state.get("running") and state.get("finished"):
                            yield f"data: {raw}\n\n"
                            return
                    except Exception:
                        pass
                else:
                    # Pas encore de fichier → heartbeat
                    yield "data: {\"running\": false, \"waiting\": true}\n\n"
                    idle += 1

                if idle > 150:   # 5 min sans changement → fermer
                    return
            except Exception:
                yield "data: {\"error\": true}\n\n"
                return

    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


@login_required
def statut_verif_points(request):
    """État rapide (polling JSON) pour vérifier si une vérif tourne."""
    state = {"running": _is_running()}
    if PROGRESS_F.exists():
        try:
            state.update(json.loads(PROGRESS_F.read_text(encoding="utf-8")))
        except Exception:
            pass
    return JsonResponse(state)


@login_required
def rapport_verif_points(request, filename):
    if ".." in filename or "/" in filename:
        return JsonResponse({"error": "Nom invalide"}, status=400)
    path = LOGS_DIR / filename
    if not path.exists():
        return JsonResponse({"error": "Rapport introuvable"}, status=404)
    with open(path, encoding="utf-8") as f:
        return JsonResponse(json.load(f))


# ─── Article commandable ─────────────────────────────────────────────────────

CONTROLE_DIR = Path(__file__).parent.parent / "Article_commandable" / "output"
CONTROLE_SCRIPT = Path(__file__).parent.parent / "Article_commandable" / "controler_conformite.py"
EXPORT_SCRIPT   = Path(__file__).parent.parent / "Article_commandable" / "export_commandable.py"
CONTROLE_PROGRESS_F = CONTROLE_DIR / "controle_progress.json"

_controle_lock   = threading.Lock()
_controle_thread = None


def _controle_running():
    with _controle_lock:
        if _controle_thread is not None and _controle_thread.is_alive():
            return True
    if CONTROLE_PROGRESS_F.exists():
        try:
            d = json.loads(CONTROLE_PROGRESS_F.read_text(encoding="utf-8"))
            return bool(d.get("running"))
        except Exception:
            pass
    return False


def _auto_corriger_active():
    """Lit AUTO_CORRIGER_KO depuis config.env (toggle Paramètres > Articles commandables)."""
    from django.conf import settings
    config_path = Path(settings.BASE_DIR) / 'config.env'
    if not config_path.exists():
        return False
    for line in config_path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line.startswith('AUTO_CORRIGER_KO='):
            return line.split('=', 1)[1].strip() == '1'
    return False


def _run_controle(magasin_codes):
    """Lance export puis contrôle pour chaque magasin, puis correction auto si activée."""
    import subprocess, sys
    codes = magasin_codes if isinstance(magasin_codes, list) else [magasin_codes]
    total = len(codes)

    CONTROLE_DIR.mkdir(parents=True, exist_ok=True)
    CONTROLE_PROGRESS_F.write_text(
        json.dumps({"running": True, "etape": "démarrage", "done": 0, "total": total}),
        encoding="utf-8"
    )

    try:
        for i, code in enumerate(codes):
            CONTROLE_PROGRESS_F.write_text(
                json.dumps({"running": True, "etape": f"contrôle magasin {code}", "done": i, "total": total, "magasin": code}),
                encoding="utf-8"
            )
            subprocess.run(
                [sys.executable, str(CONTROLE_SCRIPT), code],
                cwd=str(CONTROLE_SCRIPT.parent),
                timeout=600,
            )
    finally:
        CONTROLE_PROGRESS_F.write_text(
            json.dumps({"running": False, "finished": True, "done": total, "total": total}),
            encoding="utf-8"
        )
        # Les compteurs KPI de /article-commandable/ sont cachés 15 min : à
        # invalider ici pour refléter ce nouveau contrôle immédiatement.
        from django.core.cache import cache as _cache
        _cache.delete("article_commandable_kpi_TOUS")
        _cache.delete("article_commandable_kpi_filtres_TOUS")
        for code in codes:
            _cache.delete(f"article_commandable_kpi_{code}")
            _cache.delete(f"article_commandable_kpi_filtres_{code}")

    if _auto_corriger_active():
        from .models import ControleConformite
        magasins_avec_ko = list(
            ControleConformite.objects
            .filter(magasin__in=codes, ko__gt=0)
            .order_by('magasin').values_list('magasin', flat=True).distinct()
        )
        if magasins_avec_ko and not _correction_running():
            _run_correction(magasins_avec_ko, apply_=True)


def _list_controle_rapports():
    """Liste un rapport (le plus récent) par magasin, depuis la base
    ControleConformite plutôt qu'en scannant le dossier de sortie sur disque.

    Le dossier CONTROLE_DIR accumule un fichier .json par contrôle depuis des
    mois sans jamais être purgé (potentiellement des dizaines de milliers de
    fichiers en production) : lister ce dossier avec un stat()/open() par
    fichier pouvait faire tourner un worker Gunicorn à 90%+ CPU pendant
    plusieurs minutes à chaque chargement de /article-commandable/, bloquant
    la page indéfiniment. La base a exactement les mêmes champs utiles
    (magasin, date, total/ok/ko, taux) avec un index (magasin, -date_controle),
    donc une requête SQL remplace ce scan disque.
    """
    from .models import ControleConformite
    from django.db.models import Max

    derniers_ids = list(
        ControleConformite.objects.values('magasin')
            .annotate(last_id=Max('id')).values_list('last_id', flat=True)
    )
    controles = ControleConformite.objects.filter(id__in=derniers_ids).order_by('-date_controle')[:40]

    result = []
    for c in controles:
        # "filename" synthétique au même format que l'ancien fichier
        # (conformite_{magasin}_{AAAAMMJJ_HHMMSS}) : le JS n'en extrait que
        # le code magasin (cf. chargerRapport()), donc ce format suffit.
        filename = f"conformite_{c.magasin}_{c.date_controle.strftime('%Y%m%d_%H%M%S')}.json"
        result.append({
            "filename":        filename,
            "magasin":         c.magasin,
            "date":            c.date_controle.strftime('%Y-%m-%d %H:%M:%S'),
            "total":           c.total,
            "ok":              c.ok,
            "ko":              c.ko,
            "taux_conformite": c.taux_conformite,
        })
    return result


def _get_magasins():
    import json as _json
    p = Path(__file__).parent.parent / "assortiments_magasins.json"
    if not p.exists():
        return []
    with open(p, encoding="utf-8") as f:
        data = _json.load(f)
    magasins = []
    for backup_code, liste in data.items():
        for m in liste:
            magasins.append({"code": m["code_magasin"], "nom": m["nom_magasin"]})
    magasins = sorted(magasins, key=lambda x: x["code"])

    # Exclure les magasins décochés "Contrôle conformité" (paramètre Gestion des magasins)
    from core.models import Magasin
    exclus = set(Magasin.objects.filter(controle_conformite=False).values_list("code", flat=True))
    if exclus:
        magasins = [m for m in magasins if m["code"] not in exclus]
    return magasins


def _get_magasin_to_backup():
    p = Path(__file__).parent.parent / "assortiments_magasins.json"
    if not p.exists():
        return {}
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    mapping = {}
    for backup_code, magasins in data.items():
        for m in magasins:
            mapping[m["code_magasin"]] = backup_code
    return mapping


@login_required
def article_commandable(request):
    rapports = _list_controle_rapports()
    # Permet d'ouvrir directement un rapport depuis le dashboard (?rapport=filename)
    rapport_param = request.GET.get("rapport", "")
    dernier = next((r for r in rapports if r["filename"] == rapport_param), None) if rapport_param else None
    if dernier is None:
        dernier = rapports[0] if rapports else None
    context = {
        "rapports":          rapports,
        "dernier":           dernier,
        "controle_en_cours": _controle_running(),
        "magasins":          _get_magasins(),
        "magasin_to_backup": json.dumps(_get_magasin_to_backup()),
    }
    return render(request, "entree_journal/article_commandable.html", context)


@login_required
@require_POST
def lancer_controle(request):
    global _controle_thread

    if _controle_running():
        return JsonResponse({"error": "Un contrôle est déjà en cours."}, status=409)

    magasin_raw = request.POST.get("magasin", "").strip()
    if not magasin_raw:
        return JsonResponse({"error": "Code magasin manquant."}, status=400)

    codes = [c.strip() for c in magasin_raw.split(",") if c.strip()]

    with _controle_lock:
        t = threading.Thread(target=_run_controle, args=(codes,), daemon=True)
        _controle_thread = t
        t.start()

    return JsonResponse({"status": "started", "magasins": codes})


@login_required
def statut_controle(request):
    """Polling JSON — état en cours du contrôle."""
    state = {"running": _controle_running()}
    if CONTROLE_PROGRESS_F.exists():
        try:
            state.update(json.loads(CONTROLE_PROGRESS_F.read_text(encoding="utf-8")))
        except Exception:
            pass
    return JsonResponse(state)


@login_required
def cegid_products(request, backup_prefix):
    """
    Retourne les articles du fichier Product CEGID (backup) en JSON.

    Le front (modale CEGID de article_commandable.html) charge la réponse en
    une fois pour filtrer/trier/construire des KPI côté client — pas de vraie
    pagination serveur possible sans casser ce fonctionnement. Le fichier CSV
    lui-même (lecture réseau SMB, dizaines de milliers de lignes pour un gros
    assortiment) change rarement dans la journée : mis en cache 5 min par
    backup_prefix pour éviter de relire le fichier à chaque ouverture de modale.
    """
    import csv as _csv
    if not backup_prefix.isdigit() or len(backup_prefix) != 3:
        return JsonResponse({"error": "Préfixe invalide"}, status=400)

    from django.core.cache import cache as _cache
    _cache_key = f"cegid_products_{backup_prefix}"
    _cached = _cache.get(_cache_key)
    if _cached is not None:
        return JsonResponse(_cached)

    # Cherche d'abord dans prdP2A_* (backup quotidien), puis dans VG_VERIF_PPROMO2
    fichier = None
    backup_dir_name = None
    for candidate_dir in [
        *sorted(SMB_BACKUP.glob("prdP2A_*"), reverse=True),
        SMB_BACKUP / "VG_VERIF_PPROMO2",
    ]:
        if not candidate_dir.exists():
            continue
        pattern = list(candidate_dir.glob(f"{backup_prefix}_products_*.csv"))
        if pattern:
            fichier = sorted(pattern)[-1]
            backup_dir_name = candidate_dir.name
            break

    if not fichier:
        return JsonResponse({"error": f"Fichier {backup_prefix}_products_*.csv introuvable dans les backups"}, status=404)

    # Garde-fou mémoire : un assortiment CEGID réel compte au plus quelques
    # dizaines de milliers d'articles. Cette limite n'est pas censée être
    # atteinte en usage normal — elle protège le worker Gunicorn (dont la
    # réponse entière tient en mémoire avant d'être sérialisée en JSON) contre
    # un fichier anormalement énorme (corrompu, mal filtré, format qui change).
    MAX_ARTICLES = 100_000
    tronque = False
    articles = []
    with open(fichier, encoding="utf-8", errors="replace") as f:
        for row in _csv.reader(f, delimiter=";"):
            if len(row) < 16:
                continue
            code_art = row[4].strip()
            if not code_art:
                continue
            if len(articles) >= MAX_ARTICLES:
                tronque = True
                break
            articles.append({
                "deref":             row[0].strip() == "D",
                "code_interne":      row[1].strip(),
                "code_article":      code_art,
                "num_assortiment":   backup_prefix,
                "qte_cond":          row[5].strip(),
                "libelle_long":      row[6].strip(),
                "libelle_court":     row[7].strip(),
                "statut":            row[10].strip(),
                "tva":               row[12].strip(),
                "prix_vente":        row[13].strip(),
                "prix_achat":        row[14].strip(),
                "code_mak":          row[15].strip(),
            })

    n_deref = sum(1 for a in articles if a["deref"])
    resultat = {
        "backup_dir": backup_dir_name,
        "fichier": fichier.name,
        "total": len(articles),
        "n_deref": n_deref,
        "articles": articles,
        "tronque": tronque,
    }
    _cache.set(_cache_key, resultat, 300)
    return JsonResponse(resultat)


@login_required
def rapport_controle(request, filename):
    if ".." in filename or "/" in filename:
        return JsonResponse({"error": "Nom invalide"}, status=400)
    path = CONTROLE_DIR / filename
    if not path.exists():
        return JsonResponse({"error": "Rapport introuvable"}, status=404)
    with open(path, encoding="utf-8") as f:
        return JsonResponse(json.load(f))


CORRECTION_DIR = Path(__file__).parent.parent / "Article_commandable" / "output"
CORRECTION_PROGRESS_F = CORRECTION_DIR / "correction_progress.json"

_correction_lock   = threading.Lock()
_correction_thread = None


CORRECTION_STALE_SECONDS = 300  # si le fichier de progression n'a pas bougé depuis 5 min, on le considère mort


def _correction_running():
    with _correction_lock:
        if _correction_thread is not None and _correction_thread.is_alive():
            return True
    if CORRECTION_PROGRESS_F.exists():
        try:
            d = json.loads(CORRECTION_PROGRESS_F.read_text(encoding="utf-8"))
            if not d.get("running"):
                return False
            # Le thread qui écrivait ce fichier est mort sans nettoyer son état
            # (ex: redémarrage du service) — un fichier "running" trop ancien est
            # un résidu, pas une correction active.
            age = time.time() - CORRECTION_PROGRESS_F.stat().st_mtime
            if age > CORRECTION_STALE_SECONDS:
                d["running"] = False
                d["finished"] = True
                try:
                    CORRECTION_PROGRESS_F.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
                return False
            return True
        except Exception:
            pass
    return False


def _run_correction(magasins, apply_):
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "Article_commandable"))
    import corriger_conformite as cc
    cc.run(magasins=magasins, apply=apply_, log=lambda *a: None)


@login_required
@require_POST
def lancer_correction(request):
    global _correction_thread

    if _correction_running():
        return JsonResponse({"error": "Une correction est déjà en cours."}, status=409)
    if _controle_running():
        return JsonResponse({"error": "Un contrôle de conformité est en cours — attendre la fin avant de corriger."}, status=409)

    magasin_raw = request.POST.get("magasin", "").strip()
    apply_ = request.POST.get("apply", "").strip() in ("1", "true", "True")
    magasins = [c.strip() for c in magasin_raw.split(",") if c.strip()] or None

    with _correction_lock:
        t = threading.Thread(target=_run_correction, args=(magasins, apply_), daemon=True)
        _correction_thread = t
        t.start()

    return JsonResponse({"status": "started", "magasins": magasins, "apply": apply_})


@login_required
@require_POST
def corriger_article_unique(request):
    """Corrige un seul article KO (bouton par ligne dans le tableau de détail)."""
    article_id = request.POST.get("article_id", "").strip()
    apply_ = request.POST.get("apply", "1").strip() in ("1", "true", "True")
    if not article_id:
        return JsonResponse({"error": "article_id manquant"}, status=400)

    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "Article_commandable"))
    import corriger_conformite as cc

    try:
        result = cc.corriger_un_article(article_id, apply=apply_)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)

    if not result.get("ok"):
        return JsonResponse({"error": result.get("error", "Erreur inconnue")}, status=400)
    return JsonResponse(result)


@login_required
@require_POST
def annuler_correction(request):
    """Demande l'arrêt propre de la correction en cours (flag lu entre deux articles)."""
    if not _correction_running():
        return JsonResponse({"error": "Aucune correction en cours."}, status=409)
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "Article_commandable"))
    import corriger_conformite as cc
    try:
        ok = cc.demander_arret()
    except OSError as e:
        return JsonResponse({"error": f"Impossible d'écrire le flag d'arrêt : {e}"}, status=500)
    if not ok:
        return JsonResponse({"error": "Le flag d'arrêt n'a pas pu être confirmé sur disque."}, status=500)
    return JsonResponse({"status": "stop_requested"})


@login_required
@require_POST
def corriger_articles_multiples(request):
    """Corrige plusieurs articles KO sélectionnés dans le tableau (synchrone)."""
    ids_raw = request.POST.get("article_ids", "").strip()
    if not ids_raw:
        return JsonResponse({"error": "article_ids manquant"}, status=400)
    ids = [i.strip() for i in ids_raw.split(",") if i.strip()]
    if not ids:
        return JsonResponse({"error": "Aucun article fourni"}, status=400)
    if len(ids) > 200:
        return JsonResponse({"error": "Trop d'articles sélectionnés (max 200 à la fois)"}, status=400)

    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "Article_commandable"))
    import corriger_conformite as cc

    results = []
    for article_id in ids:
        try:
            r = cc.corriger_un_article(article_id, apply=True)
        except Exception as e:
            r = {"ok": False, "error": str(e)}
        r["article_id"] = article_id
        results.append(r)

    return JsonResponse({"results": results})


@login_required
def statut_correction(request):
    """Polling JSON — état en cours de la correction (progression par magasin/article)."""
    state = {"running": _correction_running()}
    if CORRECTION_PROGRESS_F.exists():
        try:
            state.update(json.loads(CORRECTION_PROGRESS_F.read_text(encoding="utf-8")))
        except Exception:
            pass
    return JsonResponse(state)


@login_required
def progression_correction(request):
    """SSE : flux de progression de la correction en cours."""
    def event_stream():
        last_data = None
        idle = 0
        while True:
            time.sleep(1)
            try:
                if CORRECTION_PROGRESS_F.exists():
                    raw = CORRECTION_PROGRESS_F.read_text(encoding="utf-8")
                    if raw != last_data:
                        last_data = raw
                        idle = 0
                        yield f"data: {raw}\n\n"
                    else:
                        idle += 1
                    try:
                        state = json.loads(raw)
                        if not state.get("running") and state.get("finished"):
                            yield f"data: {raw}\n\n"
                            return
                    except Exception:
                        pass
                else:
                    yield "data: {\"running\": false, \"waiting\": true}\n\n"
                    idle += 1
                if idle > 150:
                    return
            except Exception:
                yield "data: {\"error\": true}\n\n"
                return

    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


@login_required
def liste_corrections(request):
    """
    Historique des runs de correction (rapports JSON correction_*.json).

    Même dossier (Article_commandable/output/) que celui qui avait déjà
    accumulé des milliers de fichiers jamais purgés et causé des pics CPU sur
    _list_controle_rapports() (corrigé plus tôt cette session) — ce glob-ci
    avait été oublié. os.scandir() + tri par nom (timestamp %Y%m%d_%H%M%S
    donc tri lexicographique = tri chronologique) évite un sorted(Path.glob())
    qui matérialiserait toute la liste d'un coup avant de la trier.
    """
    try:
        with os.scandir(CORRECTION_DIR) as it:
            noms = sorted(
                (e.name for e in it if e.is_file() and e.name.startswith("correction_") and e.name.endswith(".json")),
                reverse=True,
            )
    except FileNotFoundError:
        noms = []

    rapports = [CORRECTION_DIR / n for n in noms[:30]]
    result = []
    for p in rapports:
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            result.append({
                "filename": p.name,
                "date": data.get("date", ""),
                "mode": data.get("mode", ""),
                "total_traites": data.get("total_traites", 0),
                "total_ignores": data.get("total_ignores", 0),
                "total_erreurs": data.get("total_erreurs", 0),
                "magasins": data.get("magasins", []),
            })
        except Exception:
            result.append({"filename": p.name, "error": True})
    return JsonResponse({"rapports": result})


@login_required
def rapport_correction(request, filename):
    """Détail d'un run de correction (liste article par article)."""
    if ".." in filename or "/" in filename:
        return JsonResponse({"error": "Nom invalide"}, status=400)
    path = CORRECTION_DIR / filename
    if not path.exists():
        return JsonResponse({"error": "Rapport introuvable"}, status=404)
    with open(path, encoding="utf-8") as f:
        return JsonResponse(json.load(f))


@login_required
def historique_articles_corriges(request):
    """Articles marqués corrigés en base (toutes magasins confondus), paginé."""
    from .models import ArticleConformite

    magasin = request.GET.get("magasin", "")
    page = max(1, int(request.GET.get("page", 1)))
    page_size = min(200, max(10, int(request.GET.get("page_size", 50))))

    qs = ArticleConformite.objects.filter(corrige=True).select_related("controle")
    if magasin:
        qs = qs.filter(controle__magasin=magasin)
    qs = qs.order_by("-date_correction")

    total = qs.count()
    start = (page - 1) * page_size
    items = qs[start:start + page_size]

    return JsonResponse({
        "total": total, "page": page, "page_size": page_size,
        "articles": [{
            "magasin": a.controle.magasin,
            "reference": a.reference,
            "libelle": a.libelle,
            "motif": a.motif,
            "action_correction": a.action_correction,
            "date_correction": a.date_correction.isoformat() if a.date_correction else None,
            "correction_erreur": a.correction_erreur,
        } for a in items],
    })


@login_required
def rapport_controle_db(request):
    """Lecture depuis la base Django avec pagination et filtres côté serveur."""
    from .models import ControleConformite, ArticleConformite

    magasin      = request.GET.get("magasin", "")      # vide = tous
    resultat     = request.GET.get("resultat", "")
    motif        = request.GET.get("motif", "")
    status       = request.GET.get("status", "")
    code_mak     = request.GET.get("code_mak", "")
    num_assort   = request.GET.get("num_assortiment", "")
    present_assort = request.GET.get("present_assortiment", "")
    q            = request.GET.get("q", "").strip()
    sort_col     = request.GET.get("sort", "")
    sort_dir     = request.GET.get("sort_dir", "asc")
    # Valeurs non bornées/invalides tolérées en silence (retombent sur le
    # défaut) : un ?page= malformé ou démesuré ne doit ni faire planter la
    # vue (int() lève sinon ValueError, 500) ni forcer un OFFSET énorme sur
    # une table de 1.6M+ lignes (coûteux côté Postgres, Postgres doit quand
    # même scanner et jeter les N lignes précédentes).
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    page = min(page, 100_000)
    try:
        page_size = min(200, max(10, int(request.GET.get("page_size", 50))))
    except (TypeError, ValueError):
        page_size = 50

    # Mapping frontend → champ Django
    SORT_FIELDS = {
        'magasin': 'controle__magasin',
        'reference': 'reference', 'libelle': 'libelle',
        'status_product': 'status_product', 'code_mak': 'code_mak',
        'num_assortiment': 'num_assortiment', 'resultat': 'resultat',
        'motif': 'motif', 'date_statut': 'date_statut',
    }

    # Magasins exclus du suivi conformité (paramètre Gestion des magasins)
    from core.models import Magasin
    magasins_exclus = set(Magasin.objects.filter(controle_conformite=False).values_list("code", flat=True))

    if magasin and magasin in magasins_exclus:
        return JsonResponse({"error": f"Le magasin {magasin} est exclu du suivi conformité."}, status=404)

    # Récupérer le(s) contrôle(s) le(s) plus récent(s)
    from django.db.models import Max
    if magasin:
        dernier = ControleConformite.objects.filter(magasin=magasin).order_by('-date_controle').first()
        if not dernier:
            return JsonResponse({"error": f"Aucun rapport en base pour magasin {magasin}"}, status=404)
        controles = ControleConformite.objects.filter(id=dernier.id)
    else:
        # Un seul contrôle par magasin (le plus récent), hors magasins exclus
        derniers_ids = list(
            ControleConformite.objects
                .exclude(magasin__in=magasins_exclus)
                .values('magasin')
                .annotate(last_id=Max('id'))
                .values_list('last_id', flat=True)
        )
        if not derniers_ids:
            return JsonResponse({"error": "Aucun rapport en base"}, status=404)
        controles = ControleConformite.objects.filter(id__in=derniers_ids)

    # Stats globales + compteurs par motif (pour les onglets) — coûteux en mode
    # "Tous les magasins" (déduplication par référence sur tout le catalogue),
    # donc mis en cache 15 min : sinon ce recalcul tournait à chaque clic de
    # filtre/tri/page alors que le tableau lui-même est déjà paginé côté serveur.
    from django.core.cache import cache as _cache
    from django.db.models import Count, Sum
    _cache_key = f"article_commandable_kpi_{magasin or 'TOUS'}"
    _cached = _cache.get(_cache_key)
    if _cached is not None:
        total_global, ok_global, ko_global, motifs_counts, info_count = _cached
    else:
        if magasin:
            # Un seul magasin : les stats du contrôle reflètent déjà sa situation réelle.
            stats = controles.aggregate(total=Sum('total'), ok=Sum('ok'), ko=Sum('ko'))
            total_global = stats['total'] or 0
            ok_global    = stats['ok'] or 0
            ko_global    = stats['ko'] or 0
        else:
            # Tous les magasins : plusieurs magasins physiques partagent parfois le même
            # assortiment CEGID (même fichier source), donc une même référence apparaît
            # plusieurs fois dans la somme brute des "total" par magasin. On déduplique
            # par référence pour que le KPI global reflète le catalogue réel, pas le
            # nombre de vérifications magasin×article (le détail par ligne, lui, reste
            # inchangé : chaque magasin garde sa propre situation OK/KO dans le tableau).
            from django.db.models import Q as _Qko
            refs = (
                ArticleConformite.objects
                    .filter(controle__in=controles)
                    .exclude(resultat='INFO')
                    .values('reference')
                    .annotate(ko_count=Count('id', filter=_Qko(resultat='KO')))
            )
            total_global = len(refs)
            ko_global    = sum(1 for r in refs if r['ko_count'] > 0)
            ok_global    = total_global - ko_global

        _articles_kpi_qs = ArticleConformite.objects.filter(controle__in=controles)
        if magasin:
            motifs_counts = dict(
                _articles_kpi_qs.filter(resultat='KO')
                           .values('motif')
                           .annotate(n=Count('id'))
                           .values_list('motif', 'n')
            )
            info_count = _articles_kpi_qs.filter(resultat='INFO').count()
        else:
            # Même déduplication par référence que pour ko_global ci-dessus, sinon les
            # compteurs par motif (onglets) ne correspondent plus au total KO affiché.
            # Une référence peut avoir le même motif dans plusieurs magasins partageant
            # l'assortiment : on ne la compte qu'une fois, avec le premier motif rencontré.
            # Fait en SQL (DISTINCT ON) plutôt qu'en itérant toutes les lignes KO en
            # Python : sur ~200k+ articles cette boucle pouvait dépasser le timeout
            # du worker applicatif et laisser la page chargée indéfiniment côté client.
            from django.db import connection as _connection
            controle_ids = list(controles.values_list('id', flat=True))
            motifs_counts = {}
            if controle_ids:
                with _connection.cursor() as _cur:
                    _cur.execute(
                        """
                        SELECT motif, COUNT(*) FROM (
                            SELECT DISTINCT ON (reference) reference, motif
                            FROM entree_journal_articleconformite
                            WHERE controle_id = ANY(%s) AND resultat = 'KO'
                            ORDER BY reference, id
                        ) sub
                        GROUP BY motif
                        """,
                        [controle_ids],
                    )
                    motifs_counts = dict(_cur.fetchall())

            info_count = 0
            if controle_ids:
                with _connection.cursor() as _cur:
                    _cur.execute(
                        """
                        SELECT COUNT(*) FROM (
                            SELECT DISTINCT reference
                            FROM entree_journal_articleconformite
                            WHERE controle_id = ANY(%s) AND resultat = 'INFO'
                        ) info
                        WHERE info.reference NOT IN (
                            SELECT DISTINCT reference
                            FROM entree_journal_articleconformite
                            WHERE controle_id = ANY(%s) AND resultat = 'KO'
                        )
                        """,
                        [controle_ids, controle_ids],
                    )
                    info_count = _cur.fetchone()[0]

        _cache.set(_cache_key, (total_global, ok_global, ko_global, motifs_counts, info_count), 900)

    taux_global  = round(ok_global / total_global * 100, 1) if total_global else 0
    articles_qs = ArticleConformite.objects.filter(controle__in=controles)

    # Filtres
    if resultat:
        articles_qs = articles_qs.filter(resultat=resultat)
    if motif:
        articles_qs = articles_qs.filter(motif=motif)
    if status:
        articles_qs = articles_qs.filter(status_product=status)
    if code_mak:
        articles_qs = articles_qs.filter(code_mak=code_mak)
    if num_assort:
        articles_qs = articles_qs.filter(num_assortiment=num_assort)
    if present_assort == "Oui":
        articles_qs = articles_qs.filter(present_assortiment=True)
    elif present_assort == "Non":
        articles_qs = articles_qs.filter(present_assortiment=False)
    if q:
        from django.db.models import Q
        articles_qs = articles_qs.filter(Q(reference__icontains=q) | Q(libelle__icontains=q))

    # Stats après filtres (pour les KPIs filtrés) — sans aucun filtre actif (onglet
    # "Tous" par défaut), c'est la même requête coûteuse sur l'intégralité des lignes
    # (1.6M+ en base, tous magasins × tous articles) qui tournait à chaque chargement
    # de page : on la cache aussi dans ce cas précis (le plus fréquent).
    aucun_filtre = not (resultat or motif or status or code_mak or num_assort or present_assort or q)
    _cache_key_filtres = f"article_commandable_kpi_filtres_{magasin or 'TOUS'}"
    _cached_filtres = _cache.get(_cache_key_filtres) if aucun_filtre else None
    if _cached_filtres is not None:
        total_f, ok_f, ko_f, motifs_ko_filtres = _cached_filtres
    else:
        from django.db.models import Q as _Q
        stats_filtres = articles_qs.aggregate(
            ok_f=Count('id', filter=_Q(resultat='OK')),
            ko_f=Count('id', filter=_Q(resultat='KO')),
            total_f=Count('id'),
        )
        total_f = stats_filtres['total_f'] or 0
        ok_f    = stats_filtres['ok_f'] or 0
        ko_f    = stats_filtres['ko_f'] or 0

        # Motifs filtrés
        motifs_ko_filtres = dict(
            articles_qs.filter(resultat='KO')
                       .values('motif')
                       .annotate(n=Count('id'))
                       .values_list('motif', 'n')
        )
        if aucun_filtre:
            _cache.set(_cache_key_filtres, (total_f, ok_f, ko_f, motifs_ko_filtres), 900)

    taux_f  = round(ok_f / total_f * 100, 1) if total_f else 0

    # Tri serveur
    if sort_col and sort_col in SORT_FIELDS:
        order = SORT_FIELDS[sort_col]
        if sort_dir == 'desc':
            order = '-' + order
        articles_qs = articles_qs.order_by(order)

    total_filtre = total_f
    offset = (page - 1) * page_size
    articles_page = articles_qs.values(
        'id', 'reference', 'libelle', 'status_product', 'code_mak',
        'num_assortiment', 'deref', 'present_asten',
        'present_assortiment', 'resultat', 'motif', 'absent_cegid',
        'fournisseur_nom', 'fournisseur_code',
        'corrige', 'controle__magasin', 'date_statut'
    )[offset:offset + page_size]

    # Convertir pour compatibilité avec le frontend existant
    def fmt(a):
        return {
            'id':                  a['id'],
            'magasin':             a['controle__magasin'],
            'reference':           a['reference'],
            'libelle':             a['libelle'],
            'status_product':      a['status_product'],
            'code_mak':            a['code_mak'],
            'num_assortiment':     a['num_assortiment'],
            'deref':               'Oui' if a['deref'] else 'Non',
            'present_asten':       'Oui' if a['present_asten'] else 'Non',
            'actif_asten':         'Oui' if a['present_asten'] else 'Non',
            'present_assortiment': 'Oui' if a['present_assortiment'] is True
                                   else ('Non' if a['present_assortiment'] is False else 'N/A'),
            'resultat':            a['resultat'],
            'motif':               a['motif'],
            'absent_cegid':        'Oui' if a['absent_cegid'] else 'Non',
            'fournisseur_nom':     a['fournisseur_nom'],
            'fournisseur_code':    a['fournisseur_code'],
            'corrige':             a['corrige'],
            'date_statut':         a['date_statut'].isoformat() if a['date_statut'] else None,
        }

    # Numéros d'assortiments et magasins disponibles
    assortiments = sorted(set(controles.values_list('num_assortiment', flat=True)))
    _mag_noms = {m['code']: m['nom'] for m in _get_magasins()}
    magasins_list = [
        {"code": c, "nom": _mag_noms.get(c, c)}
        for c in sorted(set(controles.values_list('magasin', flat=True)))
    ]

    # Date du contrôle le plus récent parmi les contrôles sélectionnés
    dernier_controle = controles.order_by('-date_controle').first()
    date_str = dernier_controle.date_controle.strftime("%Y-%m-%d %H:%M") if dernier_controle else ""

    return JsonResponse({
        "magasin":         magasin or "TOUS",
        "date":            date_str,
        "total":           total_global,
        "ok":              ok_global,
        "ko":              ko_global,
        "taux_conformite": taux_global,
        "total_filtre":    total_f,
        "ok_filtre":       ok_f,
        "ko_filtre":       ko_f,
        "taux_filtre":     taux_f,
        "motifs_counts":   motifs_counts,
        "motifs_ko_filtres": motifs_ko_filtres,
        "info_count":      info_count,
        "assortiments":    assortiments,
        "magasins_list":   magasins_list,
        "pagination": {
            "page":        page,
            "page_size":   page_size,
            "total":       total_filtre,
            "pages":       (total_filtre + page_size - 1) // page_size,
        },
        "all_rows": [fmt(a) for a in articles_page],
    })


@login_required
def rapport_controle_tous(request):
    """
    Fusionne le dernier rapport de chaque magasin en un seul JSON.

    Historiquement lisait Article_commandable/output/conformite_*.json (glob +
    json.load par magasin, sans pagination) — même défaut que celui corrigé
    cette session sur rapport_controle_db/_list_controle_rapports, mais jamais
    corrigé ici (route non appelée depuis le JS actuel, mais toujours active).
    Délègue maintenant à rapport_controle_db (lecture base, paginée, filtrée),
    avec magasin=TOUS, pour éviter de maintenir deux implémentations.
    """
    get = request.GET.copy()
    if request.GET.get("ko_only") == "1":
        get["resultat"] = "KO"
    request.GET = get
    return rapport_controle_db(request)


# ─── Vue tâches planifiées ────────────────────────────────────────────────────

BASE_DIR = Path(__file__).parent.parent

# Définition des tâches (chemins relatifs à BASE_DIR)
TACHES_DEF = [
    {
        "id":          "export_pos",
        "nom":         "Export articles commandables (POS)",
        "description": "Télécharge les articles commandables depuis chaque POS",
        "cron":        "0 2 * * *",
        "heure":       "02h00",
        "log":         BASE_DIR / "Article_commandable" / "logs" / "cron_export.log",
        "icone":       "bi-cloud-download",
        "couleur":     "#6b4c35",
        "mots_ok":     ["Extraction terminée", "terminée"],
        "mots_ko":     ["ERREUR", "⛔", "Traceback"],
    },
    {
        "id":          "controle_conformite",
        "nom":         "Contrôle conformité articles",
        "description": "Compare les articles POS avec le référentiel Asten",
        "cron":        "0 4 * * *",
        "heure":       "04h00",
        "log":         BASE_DIR / "Article_commandable" / "logs" / "cron_controle.log",
        "icone":       "bi-clipboard-check",
        "couleur":     "#10b981",
        "mots_ok":     ["Terminé —"],
        "mots_ko":     ["ERREUR", "Traceback"],
    },
    {
        "id":          "verif_points",
        "nom":         "Vérification points fidélité",
        "description": "Compare les points entre Asten et le référentiel",
        "cron":        "0 6 * * *",
        "heure":       "06h00",
        "log":         BASE_DIR / "Entree_journal" / "logs" / "verif_points.log",
        "icone":       "bi-stars",
        "couleur":     "#f59e0b",
        "mots_ok":     ["terminée", "Terminé"],
        "mots_ko":     ["ERREUR", "Traceback", "erreur"],
    },
    {
        "id":          "purge",
        "nom":         "Purge anciens rapports",
        "description": "Supprime les rapports de plus de 3 jours",
        "cron":        "0 5 * * *",
        "heure":       "05h00",
        "log":         BASE_DIR / "Article_commandable" / "logs" / "cron_purge.log",
        "icone":       "bi-trash",
        "couleur":     "#6b7280",
        "mots_ok":     ["Purge terminée"],
        "mots_ko":     ["ERREUR", "Traceback"],
    },
    {
        "id":          "collecte_journal",
        "nom":         "Collecte entrées journal POS",
        "description": "Collecte les entrées journal depuis les POS",
        "cron":        "—",
        "heure":       "Manuel",
        "log":         BASE_DIR / "Entree_journal" / "logs" / "collector.log",
        "icone":       "bi-journal-arrow-down",
        "couleur":     "#8b5cf6",
        "mots_ok":     ["Collecte terminée", "terminée"],
        "mots_ko":     ["ERREUR", "Traceback", "Erreur"],
    },
]


def _lire_statut_log(tache):
    """Lit les dernières lignes du log et détermine le statut."""
    log_path = tache["log"]
    if not log_path.exists():
        return {"statut": "inconnu", "derniere_ligne": "Aucun log trouvé", "derniere_exec": None, "nb_lignes": 0}

    try:
        # Lire les 100 dernières lignes
        with open(log_path, encoding="utf-8", errors="replace") as f:
            lignes = f.readlines()
        dernieres = lignes[-100:] if len(lignes) > 100 else lignes
        nb_lignes = len(lignes)

        if not dernieres:
            return {"statut": "inconnu", "derniere_ligne": "Log vide", "derniere_exec": None, "nb_lignes": 0}

        derniere = dernieres[-1].strip()

        # Chercher la date de dernière exécution (format ISO dans les logs)
        import re
        derniere_exec = None
        for ligne in reversed(dernieres):
            m = re.search(r'(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2})', ligne)
            if m:
                derniere_exec = m.group(1)
                break

        # Déterminer le statut
        statut = "inconnu"
        for mot in tache["mots_ok"]:
            if any(mot in l for l in dernieres[-5:]):
                statut = "ok"
                break
        if statut != "ok":
            for mot in tache["mots_ko"]:
                if any(mot in l for l in dernieres[-20:]):
                    statut = "erreur"
                    break

        # Chercher résumé (ex: "51 OK, 1 erreurs")
        resume = None
        for ligne in reversed(dernieres[-10:]):
            if "OK" in ligne and ("erreur" in ligne.lower() or "terminé" in ligne.lower()):
                resume = ligne.strip()
                break

        return {
            "statut": statut,
            "derniere_ligne": derniere,
            "derniere_exec": derniere_exec,
            "nb_lignes": nb_lignes,
            "resume": resume,
            "log_path": str(log_path),
        }
    except Exception as e:
        return {"statut": "erreur", "derniere_ligne": str(e), "derniere_exec": None, "nb_lignes": 0}


@login_required
def taches_planifiees(request):
    """Vue tableau de bord des tâches planifiées."""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        # Retourne le statut JSON pour le rafraîchissement auto
        taches = []
        for t in TACHES_DEF:
            statut = _lire_statut_log(t)
            taches.append({
                "id":           t["id"],
                "statut":       statut["statut"],
                "derniere_exec": statut.get("derniere_exec"),
                "resume":       statut.get("resume"),
                "derniere_ligne": statut.get("derniere_ligne", "")[:200],
            })
        return JsonResponse({"taches": taches})

    taches = []
    for t in TACHES_DEF:
        statut = _lire_statut_log(t)
        taches.append({**t, **statut, "log": str(t["log"])})

    return render(request, "entree_journal/taches_planifiees.html", {"taches": taches})


# ─── Supervision des imports réussis ────────────────────────────────────────
# Dossier SMB \\10.0.70.145\import\Sauvegardes des imports réussis, en
# lecture seule stricte : ce module ne fait que lire les métadonnées déjà
# scannées par imports.services.scanner_imports_reussis (appelée par
# auto_import), jamais le contenu des fichiers ni leur emplacement.

@login_required
def supervision_imports(request):
    """Page de supervision : présence des fichiers numériques et FGPV par
    jour, pour détecter qu'une tâche planifiée a cessé de déposer ses
    fichiers avant que l'anomalie ne remonte des magasins."""
    from datetime import date as _date, timedelta as _td
    from django.utils.dateparse import parse_date as _parse_date
    from imports.models import FichierImportReussi

    today = _date.today()
    f_debut = request.GET.get("date_debut", "").strip()
    f_fin = request.GET.get("date_fin", "").strip()
    try:
        d1 = _parse_date(f_debut) if f_debut else (today - _td(days=6))
        d2 = _parse_date(f_fin) if f_fin else today
    except (ValueError, TypeError):
        d1, d2 = today - _td(days=6), today
    if d1 is None:
        d1 = today - _td(days=6)
    if d2 is None:
        d2 = today

    fichiers_periode = list(
        FichierImportReussi.objects.filter(date_depot__gte=d1, date_depot__lte=d2)
        .order_by('-date_modif')
    )

    # Calendrier jour par jour : pour chaque jour de la période, les
    # fichiers numériques et FGPV présents ce jour-là.
    par_jour = {}
    for f in fichiers_periode:
        par_jour.setdefault(f.date_depot, {'numerique': [], 'fgpv': [], 'autre': []})
        par_jour[f.date_depot][f.type_fichier].append(f)

    calendrier = []
    jour = d1
    while jour <= d2:
        jour_data = par_jour.get(jour, {'numerique': [], 'fgpv': [], 'autre': []})
        calendrier.append({
            'date': jour,
            'nb_numerique': len(jour_data['numerique']),
            'nb_fgpv': len(jour_data['fgpv']),
            'nb_autre': len(jour_data['autre']),
            'complet': bool(jour_data['numerique']) and bool(jour_data['fgpv']),
            'absent_numerique': not jour_data['numerique'],
            'absent_fgpv': not jour_data['fgpv'],
        })
        jour += _td(days=1)
    calendrier.reverse()  # du plus récent au plus ancien, comme le reste de l'UI

    # Statuts du jour et de la veille (vérification rapide demandée)
    def _statut_jour(j):
        d = par_jour.get(j, {'numerique': [], 'fgpv': [], 'autre': []})
        return {
            'date': j,
            'nb_numerique': len(d['numerique']),
            'nb_fgpv': len(d['fgpv']),
            'complet': bool(d['numerique']) and bool(d['fgpv']),
        }

    statut_jour = _statut_jour(today)
    statut_veille = _statut_jour(today - _td(days=1))

    try:
        from django.conf import settings as _settings
        dossier_surveille = str(_settings.DOSSIER_IMPORTS_REUSSIS_PATH)
    except Exception:
        dossier_surveille = ""

    # Pagination du tableau détaillé uniquement (le calendrier, lui, a
    # besoin de tous les fichiers de la période pour ses comptages par jour).
    from django.core.paginator import Paginator
    page_size = 50
    paginator = Paginator(fichiers_periode, page_size)
    page_num = request.GET.get('page', '1')
    try:
        page_obj = paginator.page(page_num)
    except Exception:
        page_obj = paginator.page(1)

    context = {
        'date_debut': d1.isoformat(),
        'date_fin': d2.isoformat(),
        'calendrier': calendrier,
        'statut_jour': statut_jour,
        'statut_veille': statut_veille,
        'fichiers_periode': page_obj,
        'nb_fichiers_total': len(fichiers_periode),
        'dossier_surveille': dossier_surveille,
    }
    return render(request, "entree_journal/supervision_imports.html", context)


@login_required
def api_supervision_imports_scan(request):
    """Force un scan immédiat du dossier (sans attendre le prochain cycle
    auto_import), pour un rafraîchissement manuel depuis l'UI.

    scanner_imports_reussis() liste par SMB un dossier qui accumule plus de
    80 000 fichiers depuis 2022 (le filtre par date s'applique après le
    listing réseau, pas pendant) : c'est un appel lourd qui bloque le worker
    Gunicorn le temps du listing. Un verrou cache (comme celui de
    scanner_et_importer_fichiers) empêche plusieurs clics rapprochés —
    ou plusieurs utilisateurs à la fois — de déclencher ce scan en parallèle
    sur plusieurs workers simultanément.
    """
    from django.core.cache import cache as _cache
    from imports.services import scanner_imports_reussis

    _lock_key = 'api_supervision_imports_scan_lock'
    if not _cache.add(_lock_key, 1, 30):
        return JsonResponse({'error': "Scan déjà en cours, réessayez dans quelques secondes."}, status=429)
    try:
        resultats = scanner_imports_reussis()
    finally:
        _cache.delete(_lock_key)
    return JsonResponse(resultats)
