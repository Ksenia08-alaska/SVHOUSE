from django.db import models


class InstagramLead(models.Model):
    """
    Человек, который написал в Директ Instagram. contact_id — это ID
    подписчика в SendPulse — по нему ведём историю переписки и понимаем,
    кто повторно написал. Полностью отдельная модель — намеренно не
    связана с основными моделями SV House (User, Project и т.д.).
    """
    contact_id = models.CharField(max_length=100, unique=True, db_index=True, verbose_name="ID контакта в SendPulse")
    username = models.CharField(max_length=255, blank=True, verbose_name="Instagram username")
    name = models.CharField(max_length=255, blank=True, verbose_name="Имя")
    handoff_active = models.BooleanField(default=False, verbose_name="Передано менеджеру (ИИ не отвечает)")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Лид из Instagram"
        verbose_name_plural = "Лиды из Instagram"
        ordering = ['-updated_at']

    def __str__(self):
        return self.username or self.name or self.contact_id


class InstagramMessage(models.Model):
    ROLE_CHOICES = [('user', 'Клиент'), ('ai', 'ИИ')]
    lead = models.ForeignKey(InstagramLead, on_delete=models.CASCADE, related_name="messages", verbose_name="Лид")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Сообщение Instagram"
        verbose_name_plural = "Сообщения Instagram"
        ordering = ['created_at']
