from django.contrib import admin

from novedades_nomina.models import CentroTrabajo, HorarioDia, Novedad, Trabajador


@admin.register(Trabajador)
class TrabajadorAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'cedula', 'empresa', 'cargo', 'centro', 'horario_propio', 'supervisor', 'activo')
    list_filter = ('empresa', 'centro', 'activo')
    search_fields = ('nombre', 'cedula')


@admin.register(Novedad)
class NovedadAdmin(admin.ModelAdmin):
    list_display = ('trabajador', 'tipo', 'fecha', 'estado', 'creado_por', 'revisado_por', 'creado_en')
    list_filter = ('estado', 'tipo')
    search_fields = ('trabajador__nombre', 'trabajador__cedula')
    raw_id_fields = ('trabajador',)


class HorarioDiaInline(admin.TabularInline):
    model = HorarioDia
    fk_name = 'centro'
    extra = 0


@admin.register(CentroTrabajo)
class CentroTrabajoAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'activo')
    inlines = [HorarioDiaInline]
