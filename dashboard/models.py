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
    date_modification = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Configuration récap quotidien"
        verbose_name_plural = "Configuration récap quotidien"

    def __str__(self):
        return f"Config récap quotidien ({self.date_modification:%Y-%m-%d %H:%M})"

    def liste_destinataires(self):
        return [e.strip() for e in self.destinataires.split(',') if e.strip()]
