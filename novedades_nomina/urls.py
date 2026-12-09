from django.urls import path

from novedades_nomina import views

urlpatterns = [
    path('', views.inicio, name='novedades-nomina-inicio'),
    path('reportar/<int:trabajador_id>/', views.reportar, name='novedades-nomina-reportar'),
    path('calcular/<int:trabajador_id>/', views.calcular, name='novedades-nomina-calcular'),
    path('<int:pk>/borrar/', views.anular, name='novedades-nomina-anular'),
    path('aprobar/', views.aprobar, name='novedades-nomina-aprobar'),
    path('<int:pk>/reintentar/', views.reintentar, name='novedades-nomina-reintentar'),
    path('<int:pk>/descartar/', views.descartar, name='novedades-nomina-descartar'),
    path('equipos/', views.equipos, name='novedades-nomina-equipos'),
    path('equipos/<int:pk>/horario/', views.horario_trabajador, name='novedades-nomina-horario-trabajador'),
    path('centros/', views.centros, name='novedades-nomina-centros'),
    path('centros/<int:pk>/', views.horario_centro, name='novedades-nomina-horario-centro'),
]
