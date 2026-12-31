from django.http import JsonResponse
from django.urls import path
from routing.views import corridor, geocode_place, heatmap, plan_route


def health(_request):
    return JsonResponse({"status": "ok"})


urlpatterns = [
    path("", health),
    path("api/routes/", plan_route),
    path("api/plan-route/", plan_route),
    path("api/heatmap/", heatmap),
    path("api/corridor/", corridor),
    path("api/geocode/", geocode_place),
]
