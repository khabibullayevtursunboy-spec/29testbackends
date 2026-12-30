from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.http import JsonResponse

urlpatterns = [
    path('api/', include('school.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)


def handler404(request, exception=None):
    if request.path.startswith('/api/'):
        return JsonResponse({'error': 'Endpoint topilmadi. Backend eski versiyada ishlayotgan bo\'lishi mumkin.'}, status=404)
    return JsonResponse({'error': 'Sahifa topilmadi.'}, status=404)
