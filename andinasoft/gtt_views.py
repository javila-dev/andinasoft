"""Pantallas de GTT: lista por estado de todos los proyectos (con filtro opcional),
formulario (nuevo/editar), acciones del flujo y PDF. El proyecto se elige al crear
el GTT, no al entrar. Las reglas viven en andinasoft/gtt_service.py."""
from datetime import date
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import connections
from django.db.models import Count, Q, Sum
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from andina.decorators import group_perm_required
from andinasoft import gtt_service as svc
from andinasoft.create_pdf import GenerarPDF
from andinasoft.models import Gtt, proyectos

APROBADOS_VISIBLES = 20
# Marcados activos en la tabla pero que la app no muestra (igual que proyectos_accesibles).
PROYECTOS_OCULTOS = {'sotavento'}


def _url_lista(tab=None, proyecto=None):
    params = {k: v for k, v in (('proyecto', proyecto), ('tab', tab)) if v}
    return '/comercial/gtt' + (f'?{urlencode(params)}' if params else '')


def _proyectos_activos():
    """Proyectos en los que se puede registrar un GTT nuevo: los mismos activos que
    muestran cartera y el inicio (con BD y sin Sotavento)."""
    nombres = (proyectos.objects.filter(activo=True).exclude(proyecto='default')
               .order_by('proyecto').values_list('proyecto', flat=True))
    return [p for p in nombres
            if p in connections.databases and p.lower() not in PROYECTOS_OCULTOS]


def _proyectos_filtro():
    """Proyectos por los que tiene sentido filtrar: los activos y los que ya tienen GTT."""
    con_gtt = set(Gtt.objects.values_list('proyecto', flat=True).distinct())
    return sorted(con_gtt.union(_proyectos_activos()) - {None, ''})


def _con_totales(qs):
    pagadas = Q(detalle_gtt__pagar=True, detalle_gtt__valor__gt=0)
    return qs.annotate(
        total=Sum('detalle_gtt__valor', filter=pagadas),
        n_pagados=Count('detalle_gtt', filter=pagadas),
        n_excluidos=Count('detalle_gtt', filter=~pagadas),
    )


def _preparar(gtts, user):
    for g in gtts:
        g.acciones = svc.acciones_permitidas(user, g)
        g.lineas = sorted(g.detalle_gtt_set.all(), key=lambda l: (not (l.pagar and l.valor > 0), l.asesor.nombre))
    return gtts


@group_perm_required(('andinasoft.view_gtt',), raise_exception=True)
def lista_gtt_proyecto(request, proyecto):
    """Compatibilidad con los enlaces viejos por proyecto: ahora es un filtro."""
    return redirect(_url_lista(request.GET.get('tab'), proyecto))


@group_perm_required(('andinasoft.view_gtt',), raise_exception=True)
def lista_gtt(request):
    proyecto = (request.GET.get('proyecto') or '').strip() or None
    base = Gtt.objects.all()
    if proyecto:
        base = base.filter(proyecto=proyecto)
    base = (base.select_related('creado_por', 'verificado_por', 'aprobado_por', 'devuelto_por')
            .prefetch_related('detalle_gtt_set__asesor'))
    pendientes = _preparar(list(_con_totales(base.filter(estado__in=Gtt.EDITABLES))
                                .order_by('-fecha_hasta', '-pk')), request.user)
    por_aprobar = _preparar(list(_con_totales(base.filter(estado=Gtt.VERIFICADO))
                                 .order_by('-fecha_hasta', '-pk')), request.user)
    ver_todos = request.GET.get('aprobados') == 'todos'
    # La pestana de aprobados tambien guarda los cerrados (pendientes viejos).
    terminados = (Gtt.APROBADO, Gtt.CERRADO)
    aprobados_qs = _con_totales(base.filter(estado__in=terminados)).order_by('-fecha_hasta', '-pk')
    total_aprobados = base.filter(estado__in=terminados).count()
    aprobados = _preparar(list(aprobados_qs if ver_todos else aprobados_qs[:APROBADOS_VISIBLES]), request.user)

    tab = request.GET.get('tab')
    if tab not in ('pendientes', 'por-aprobar', 'aprobados'):
        if por_aprobar and request.user.has_perm('andinasoft.aprobar_gtt'):
            tab = 'por-aprobar'
        elif pendientes:
            tab = 'pendientes'
        elif por_aprobar:
            tab = 'por-aprobar'
        else:
            tab = 'aprobados'

    return render(request, 'gtt/lista.html', {
        'proyecto': proyecto,
        'proyectos_filtro': _proyectos_filtro(),
        'proyectos_nuevo': _proyectos_activos(),
        'pendientes': pendientes,
        'por_aprobar': por_aprobar,
        'aprobados': aprobados,
        'total_aprobados': total_aprobados,
        'ver_todos': ver_todos,
        'hay_mas_aprobados': not ver_todos and total_aprobados > APROBADOS_VISIBLES,
        'tab': tab,
        'puede_crear': svc.puede_crear(request.user),
        'puede_verificar': request.user.has_perm('andinasoft.verificar_gtt'),
        'puede_aprobar': request.user.has_perm('andinasoft.aprobar_gtt'),
    })


def _leer_lineas(post):
    lineas = []
    for cedula in post.getlist('cedula'):
        lineas.append({
            'cedula': cedula,
            'valor': post.get(f'valor-{cedula}', ''),
            'pagar': post.get(f'pagar-{cedula}') == '1',
            'motivo': post.get(f'motivo-{cedula}', ''),
        })
    return lineas


def _filas_desde_post(lineas):
    """Para volver a pintar el formulario tal como lo envio el usuario."""
    from andinasoft.models import asesores
    por_cedula = {a.pk: a for a in asesores.objects.filter(pk__in=[l['cedula'] for l in lineas])}
    filas = []
    for l in lineas:
        asesor = por_cedula.get(l['cedula'])
        if asesor is None:
            continue
        filas.append({'asesor': asesor, 'valor': l['valor'], 'pagar': l['pagar'],
                      'motivo': l['motivo'], 'antes_excluido': False})
    return filas


def _fecha(texto):
    try:
        return date.fromisoformat((texto or '').strip())
    except ValueError:
        return None


@group_perm_required(('andinasoft.add_gtt',), raise_exception=True)
def formulario_gtt(request, proyecto, pk=None):
    gtt = None
    if pk is not None:
        gtt = get_object_or_404(Gtt, pk=pk, proyecto=proyecto)
        if 'editar' not in svc.acciones_permitidas(request.user, gtt):
            messages.error(request, 'Este GTT ya no se puede editar: solo lo edita quien lo creó, '
                                    'mientras esté pendiente o devuelto.')
            return redirect(_url_lista())
    activos = _proyectos_activos()
    if gtt is None and proyecto not in activos:
        messages.error(request, f'No se puede registrar un GTT en «{proyecto}»: elige un proyecto activo.')
        return redirect(_url_lista())

    if request.method == 'POST':
        desde = _fecha(request.POST.get('desde'))
        hasta = _fecha(request.POST.get('hasta'))
        lineas = _leer_lineas(request.POST)
        try:
            guardado = svc.guardar_gtt(request.user, proyecto, desde, hasta, lineas, gtt=gtt)
        except svc.GttError as e:
            messages.error(request, str(e))
            filas = _filas_desde_post(lineas)
        else:
            if gtt is None:
                messages.success(request, f'GTT #{guardado.pk} registrado. Queda pendiente de verificación.')
            else:
                messages.success(request, f'GTT #{guardado.pk} actualizado. Queda pendiente de verificación.')
            return redirect(_url_lista('pendientes') + f'#gtt-{guardado.pk}')
    elif gtt is not None:
        desde, hasta = gtt.fecha_desde, gtt.fecha_hasta
        filas = svc.planilla_de(gtt)
    else:
        desde, hasta = svc.fechas_sugeridas(proyecto)
        filas = svc.planilla_sugerida(proyecto)

    return render(request, 'gtt/formulario.html', {
        'proyecto': proyecto,
        'proyectos_nuevo': activos,
        'gtt': gtt,
        'desde': desde.isoformat() if desde else '',
        'hasta': hasta.isoformat() if hasta else '',
        'filas': filas,
        'valor_defecto': svc.valor_por_defecto(proyecto),
    })


@group_perm_required(('andinasoft.view_gtt',), raise_exception=True)
def buscar_asesores_gtt(request, proyecto):
    return JsonResponse({'data': svc.buscar_asesores(proyecto, request.GET.get('q'))})


@group_perm_required(('andinasoft.view_gtt',), raise_exception=True)
def traslapes_gtt(request, proyecto):
    desde = _fecha(request.GET.get('desde'))
    hasta = _fecha(request.GET.get('hasta'))
    if not desde or not hasta:
        return JsonResponse({'data': []})
    excluir = request.GET.get('excluir') or None
    data = [{
        'pk': g.pk,
        'desde': g.fecha_desde.strftime('%d/%m/%Y'),
        'hasta': g.fecha_hasta.strftime('%d/%m/%Y'),
        'estado': g.estado,
    } for g in svc.traslapes(proyecto, desde, hasta, excluir_pk=excluir)]
    return JsonResponse({'data': data})


@require_POST
@group_perm_required(('andinasoft.view_gtt',), raise_exception=True)
def accion_gtt(request, proyecto, pk):
    gtt = get_object_or_404(Gtt, pk=pk, proyecto=proyecto)
    accion = request.POST.get('accion')
    tab = request.POST.get('tab')
    filtro = request.POST.get('filtro') or None
    try:
        if accion == 'verificar':
            svc.verificar(request.user, gtt)
            messages.success(request, f'GTT #{pk} verificado. Ahora lo debe aprobar otra persona.')
        elif accion == 'aprobar':
            svc.aprobar(request.user, gtt)
            messages.success(request, f'GTT #{pk} aprobado. Ya está disponible para tesorería.')
        elif accion == 'devolver':
            svc.devolver(request.user, gtt, request.POST.get('motivo'))
            messages.success(request, f'GTT #{pk} devuelto a quien lo creó.')
        elif accion == 'eliminar':
            svc.eliminar(request.user, gtt)
            messages.success(request, f'GTT #{pk} eliminado.')
        else:
            raise Http404
    except svc.GttError as e:
        messages.error(request, str(e))
    return redirect(_url_lista(tab, filtro))


@login_required
@group_perm_required(('andinasoft.view_gtt',), raise_exception=True)
def pdf_gtt(request, proyecto, gtt):
    obj_gtt = get_object_or_404(Gtt, pk=gtt, proyecto=proyecto)
    if obj_gtt.estado != Gtt.APROBADO:
        raise Http404
    detalle = obj_gtt.detalle_gtt_set.filter(pagar=True, valor__gt=0).select_related('asesor').order_by('asesor__nombre')
    ruta = settings.DIR_EXPORT + f'GTT_{proyecto}_{gtt}.pdf'
    GenerarPDF().gtt(ruta=ruta, proyecto=proyecto, desde=obj_gtt.fecha_desde, hasta=obj_gtt.fecha_hasta,
                     contenido=detalle, crea=obj_gtt.usuario_crea, aprueba=obj_gtt.usuario_aprueba)
    return FileResponse(open(ruta, 'rb'), as_attachment=True, filename=f'GTT_{proyecto}_{gtt}.pdf')
