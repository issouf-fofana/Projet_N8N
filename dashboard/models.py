from django.db import models


class AIKnowledgeEntry(models.Model):
    """
    Base de connaissance pour l'Assistant IA (Text-to-SQL).
    Chaque entrée associe une question type (en français) à la requête SQL
    correcte à utiliser, avec une note explicative. L'embedding de la question
    permet de retrouver par similarité les exemples les plus pertinents pour
    guider le modèle IA sur une nouvelle question, au lieu de lui envoyer le
    schéma complet à chaque fois.
    """
    question = models.TextField(verbose_name="Question type (en français)")
    sql = models.TextField(verbose_name="Requête SQL correcte associée")
    note = models.TextField(blank=True, default='', verbose_name="Explication / piège à éviter")
    embedding = models.JSONField(null=True, blank=True)
    date_creation = models.DateTimeField(auto_now_add=True)
    date_modification = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Entrée base de connaissance IA"
        verbose_name_plural = "Entrées base de connaissance IA"
        ordering = ['-date_modification']

    def __str__(self):
        return self.question[:80]


class RapportQuotidienConfig(models.Model):
    """
    Configuration du récap quotidien par email (destinataires + sections
    incluses), modifiable depuis l'UI (/dashboard/rapport-quotidien/). Une
    seule ligne utilisée (la plus récente). Si destinataires est vide/absent,
    on retombe sur RAPPORT_QUOTIDIEN_DESTINATAIRES (settings.py) ; si
    sections est vide/absent, toutes les sections sont actives (voir
    dashboard/services_rapport_quotidien.py::sections_actives).
    """
    destinataires = models.TextField(
        blank=True, default='',
        verbose_name="Destinataires (emails séparés par des virgules)",
    )
    sections = models.TextField(
        blank=True, default='',
        verbose_name="Identifiants de sections actives (séparés par des virgules)",
    )
    heure_envoi = models.TimeField(
        default='16:30',
        verbose_name="Heure d'envoi (le cron vérifie toutes les 15 min si l'heure est atteinte)",
    )
    derniere_envoi = models.DateField(
        null=True, blank=True,
        verbose_name="Date du dernier envoi automatique (évite un double envoi le même jour)",
    )
    date_modification = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Configuration récap quotidien"
        verbose_name_plural = "Configuration récap quotidien"

    def __str__(self):
        return f"Config récap quotidien ({self.date_modification:%Y-%m-%d %H:%M})"

    def liste_destinataires(self):
        return [e.strip() for e in self.destinataires.split(',') if e.strip()]


class AbonnementMagasinRapport(models.Model):
    """
    Un destinataire reçoit, par email, le récap d'un ou plusieurs magasins
    précis (pas le récap global) — quotidien ou hebdomadaire selon sa
    préférence. Configuré depuis l'UI (/dashboard/rapport-quotidien/magasins/),
    envoyé par la commande rapport_magasin_email, lancée en cron toutes les
    15 min : elle ne déclenche réellement un envoi pour un abonnement que
    s'il est dû (cf. doit_envoyer_aujourdhui()).
    """
    FREQUENCE_CHOICES = [
        ('quotidien', 'Quotidien'),
        ('hebdomadaire', 'Hebdomadaire'),
        ('mensuel', 'Mensuel'),
    ]
    JOUR_CHOICES = [
        (0, 'Lundi'), (1, 'Mardi'), (2, 'Mercredi'), (3, 'Jeudi'),
        (4, 'Vendredi'), (5, 'Samedi'), (6, 'Dimanche'),
    ]

    email = models.EmailField(verbose_name="Destinataire")
    magasins = models.TextField(verbose_name="Codes magasin (séparés par des virgules)")
    sections = models.TextField(
        blank=True, default='',
        verbose_name="Sections incluses (séparées par des virgules, vide = toutes)",
    )
    sections_personnalisees = models.BooleanField(
        default=False,
        verbose_name="Sections personnalisées (ne pas écraser avec le défaut global)",
    )
    frequence = models.CharField(max_length=20, choices=FREQUENCE_CHOICES, default='quotidien')
    jour_semaine = models.IntegerField(
        choices=JOUR_CHOICES, null=True, blank=True,
        verbose_name="Jour d'envoi (si hebdomadaire)",
    )
    jour_mois = models.IntegerField(
        null=True, blank=True,
        verbose_name="Jour du mois d'envoi (si mensuel, 1 à 28)",
    )
    heure_envoi = models.TimeField(
        default='16:30',
        verbose_name="Heure d'envoi (le cron, toutes les 15 min, vérifie si l'heure est atteinte)",
    )
    actif = models.BooleanField(default=True)
    derniere_envoi = models.DateField(null=True, blank=True)
    date_creation = models.DateTimeField(auto_now_add=True)
    date_modification = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Abonnement récap par magasin"
        verbose_name_plural = "Abonnements récap par magasin"
        ordering = ['email']

    def __str__(self):
        return f"{self.email} — {self.magasins} ({self.get_frequence_display()})"

    def est_tous_magasins(self):
        return self.magasins.strip() == '*'

    def liste_magasins(self):
        if self.est_tous_magasins():
            return ['*']
        return [m.strip() for m in self.magasins.split(',') if m.strip()]

    def liste_sections(self):
        return [s.strip() for s in self.sections.split(',') if s.strip()]

    def doit_envoyer(self, jour, heure_actuelle=None):
        """True si cet abonnement doit être envoyé pour ce jour (date), en
        tenant compte de la fréquence, de l'heure configurée (heure_envoi) et
        de ce qui a déjà été envoyé — évite un double envoi si le cron
        tourne plusieurs fois le même jour.

        heure_actuelle : heure (datetime.time) à laquelle on vérifie, par
        défaut l'heure système au moment de l'appel. Le cron tournant toutes
        les 15 min, on considère que l'heure est atteinte dès qu'on l'a
        dépassée (pas d'égalité stricte, sinon un léger décalage du cron
        ferait sauter l'envoi du jour)."""
        if not self.actif:
            return False
        if self.derniere_envoi == jour:
            return False
        if heure_actuelle is None:
            from django.utils import timezone
            heure_actuelle = timezone.localtime().time()
        if heure_actuelle < self.heure_envoi:
            return False
        if self.frequence == 'quotidien':
            return True
        if self.frequence == 'hebdomadaire':
            return self.jour_semaine is not None and jour.weekday() == self.jour_semaine
        if self.frequence == 'mensuel':
            return self.jour_mois is not None and jour.day == self.jour_mois
        return False


class HistoriqueRapportEnvoye(models.Model):
    """
    Trace chaque récap réellement envoyé (global ou par magasin) : qui,
    quand, pour quelle période, et le HTML exact envoyé — pour retrouver
    facilement « qu'est-ce qu'on avait envoyé le 10 décembre » sans fouiller
    les boîtes mail de chacun. Écrit par envoyer_rapport/envoyer_rapport_magasin
    juste après un envoi réussi (jamais sur un échec).
    """
    TYPE_CHOICES = [
        ('global', 'Récap global'),
        ('magasin', 'Récap par magasin'),
    ]

    type_rapport = models.CharField(max_length=20, choices=TYPE_CHOICES)
    date_debut = models.DateField(verbose_name="Début de la période couverte")
    date_fin = models.DateField(verbose_name="Fin de la période couverte")
    destinataires = models.TextField(verbose_name="Destinataires (séparés par des virgules)")
    magasins = models.TextField(blank=True, default='', verbose_name="Codes magasin (récap par magasin uniquement)")
    sujet = models.CharField(max_length=255)
    html = models.TextField(verbose_name="Contenu HTML exact envoyé")
    date_envoi = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Historique de récap envoyé"
        verbose_name_plural = "Historique des récaps envoyés"
        ordering = ['-date_envoi']
        indexes = [
            models.Index(fields=['-date_envoi']),
            models.Index(fields=['date_debut', 'date_fin']),
        ]

    def __str__(self):
        return f"{self.get_type_rapport_display()} — {self.date_debut} au {self.date_fin} — {self.date_envoi:%d/%m/%Y %H:%M}"

    def liste_destinataires(self):
        return [e.strip() for e in self.destinataires.split(',') if e.strip()]


class SectionsDefautMagasin(models.Model):
    """
    Sections par défaut appliquées aux abonnements au récap PAR MAGASIN
    (distinctes du récap global/admin) — une seule ligne utilisée (la plus
    récente). Sert à pré-remplir la création d'un nouvel abonnement, et peut
    être réappliquée en masse aux abonnements existants qui n'ont pas de
    sections personnalisées (champ personnalise=False sur l'abonnement).
    """
    sections = models.TextField(
        blank=True, default='',
        verbose_name="Identifiants de sections par défaut (séparés par des virgules, vide = toutes)",
    )
    date_modification = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Sections par défaut (récap magasin)"
        verbose_name_plural = "Sections par défaut (récap magasin)"

    def __str__(self):
        return f"Sections par défaut magasin ({self.date_modification:%Y-%m-%d %H:%M})"

    def liste_sections(self):
        return [s.strip() for s in self.sections.split(',') if s.strip()]
