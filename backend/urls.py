"""
URL configuration for backend project.
"""
from django.contrib import admin
from django.conf import settings
from django.conf.urls.static import static
from django.urls import path, include
from django.views.generic import TemplateView
from django.views.decorators.cache import never_cache
from core.views import (
    client_dashboard_api,
    manager_dashboard_api,
    manager_chat_api,
    manager_explain_api,
    manager_chat_history_api,
    manager_chat_clear_api,
    manager_staff_chat_history_api,
    manager_staff_chat_send_api,
    manager_invoice_decision_api,
    client_set_language_api,
    client_select_maintenance_services_api,
    manager_photos_api,
    manager_photo_image_api,
    smeta_upload_api,
    client_send_message_api,
    client_photo_image_api,
    client_team_photo_api,
    manager_team_photo_api,
    client_message_to_staff_api,
    client_check_contract_api,
    client_upload_purchase_document_api,
    client_smeta_upload_api,
    client_smeta_message_api,
    client_staff_chat_history_api,
    client_staff_chat_send_api,
    client_chat_api,
    client_delete_smeta_api,
)

urlpatterns = [
    path('admin/', admin.site.urls),
    # ИЗМЕНЕНО: never_cache — явно запрещаем браузеру/Telegram WebView
    # кэшировать эти страницы. Раньше при обновлении файла на сервере
    # Telegram мог показывать старую копию сколько угодно долго.
    path('', never_cache(TemplateView.as_view(template_name='index.html')), name='index'),
    path('manager/', never_cache(TemplateView.as_view(template_name='manager.html')), name='manager'),
    path('api/v1/client/dashboard', client_dashboard_api, name='client_dashboard_api'),
    path('api/v1/client/message/send', client_send_message_api, name='client_send_message_api'),
    path('api/v1/client/photo/<int:media_asset_id>', client_photo_image_api, name='client_photo_image_api'),
    path('api/v1/client/team_photo/<int:verification_id>', client_team_photo_api, name='client_team_photo_api'),
    path('api/v1/manager/team_photo/<int:verification_id>', manager_team_photo_api, name='manager_team_photo_api'),
    path('api/v1/client/message_to_staff', client_message_to_staff_api, name='client_message_to_staff_api'),
    path('api/v1/client/check_contract', client_check_contract_api, name='client_check_contract_api'),
    path('api/v1/client/upload_purchase_document', client_upload_purchase_document_api, name='client_upload_purchase_document_api'),
    path('api/v1/client/smeta_upload', client_smeta_upload_api, name='client_smeta_upload_api'),
    path('api/v1/client/smeta_message', client_smeta_message_api, name='client_smeta_message_api'),
    path('api/v1/client/staff_chat_history', client_staff_chat_history_api, name='client_staff_chat_history_api'),
    path('api/v1/client/staff_chat_send', client_staff_chat_send_api, name='client_staff_chat_send_api'),
    path('api/v1/client/chat', client_chat_api, name='client_chat_api'),
    path('api/v1/manager/dashboard', manager_dashboard_api, name='manager_dashboard_api'),
    path('api/v1/manager/chat', manager_chat_api, name='manager_chat_api'),
    path('api/v1/manager/explain', manager_explain_api, name='manager_explain_api'),
    path('api/v1/manager/chat_history', manager_chat_history_api, name='manager_chat_history_api'),
    path('api/v1/manager/chat_clear', manager_chat_clear_api, name='manager_chat_clear_api'),
    path('api/v1/manager/staff_chat_history', manager_staff_chat_history_api, name='manager_staff_chat_history_api'),
    path('api/v1/manager/staff_chat_send', manager_staff_chat_send_api, name='manager_staff_chat_send_api'),
    path('api/v1/manager/invoice_decision', manager_invoice_decision_api, name='manager_invoice_decision_api'),
    path('api/v1/client/set_language', client_set_language_api, name='client_set_language_api'),
    path('api/v1/client/select_maintenance_services', client_select_maintenance_services_api, name='client_select_maintenance_services_api'),
    path('api/v1/instagram/', include('instagram_consultant.urls')),
    path('api/v1/manager/photos', manager_photos_api, name='manager_photos_api'),
    path('api/v1/manager/photo/<int:media_asset_id>', manager_photo_image_api, name='manager_photo_image_api'),
    path('api/v1/smeta/upload', smeta_upload_api, name='smeta_upload_api'),
    path('api/v1/smeta/<int:upload_id>/delete', client_delete_smeta_api, name='client_delete_smeta_api'),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
