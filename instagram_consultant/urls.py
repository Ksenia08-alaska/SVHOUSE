from django.urls import path
from . import views

urlpatterns = [
    path('message', views.message_api, name='instagram_message_api'),
    path('resume_bot', views.resume_bot_api, name='instagram_resume_bot_api'),
]
