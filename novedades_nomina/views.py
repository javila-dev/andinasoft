import datetime
import json
import logging

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from novedades_nomina import calculo
from novedades_nomina import horas as horas_srv
from novedades_nomina import servicio
from novedades_nomina.horas import HorarioInvalido
from novedades_nomina.aleluya import AleluyaError
from novedades_nomina.models import (
    AUSENCIAS_COMUNES, AUSENCIAS_OTRAS, GRUPO_APROBADOR, CentroTrabajo, HorarioDia, Novedad, Trabajador,
)

logger = logging.getLogger(__name__)
MAX_DIAS_ATRAS = 62


def es_aprobador(user):
    return user.is_superuser or user.groups.filter(name=GRUPO_APROBADOR).exists()


def _solo_aprobador(request):
    if not es_aprobador(request.user):
        raise PermissionDenied


def _puede_reportar(user, trabajador):
    return trabajador.supervisor_id == user.pk or es_aprobador(user)


def _hora(texto):
    try:
        return datetime.time.fromisoformat(texto)
    except (TypeError, ValueError):
        return None


def _fecha(texto):
    try:
        return datetime.date.fromisoformat(texto)
    except (TypeError, ValueError):
        return None


def _leer_dia(trabajador, horario, fila):
    """Valida un dia {fecha, entrada, almuerzo_desde, almuerzo_hasta, salida, compensado}.

    Devuelve (datos_para_guardar | None, calculo | None, error | None).
    """
    fecha, entrada, salida = _fecha(fila.get('fecha')), _hora(fila.get('entrada')), _hora(fila.get('salida'))
    alm_desde, alm_hasta = _hora(fila.get('almuerzo_desde')), _hora(fila.get('almuerzo_hasta'))
    if not (fecha and entrada and salida):
        return None, None, 'Completa el día, la hora de entrada y la de salida.'
    hoy = timezone.localdate()
    if fecha > hoy:
        return None, None, 'No se pueden reportar días que no han pasado.'
    if (hoy - fecha).days > MAX_DIAS_ATRAS:
        return None, None, 'Ese día es muy antiguo. Habla con Gestión Humana.'
    compensado = {'si': True, 'no': False}.get(fila.get('compensado'))
    try:
        calc = calculo.calcular_dia(trabajador, fecha, entrada, alm_desde, alm_hasta, salida, compensado, horario=horario)
    except HorarioInvalido as exc:
        return None, None, str(exc)
    if calc['falta_compensar']:
        return None, calc, 'Ese día era de descanso: responde si se le va a compensar con otro día.'
    if not calc['detalle']:
        return None, calc, 'Ese día cumplió su horario normal: no hay horas extra ni recargos que reportar.'
    return {
        'fecha': fecha, 'hora_entrada': entrada, 'hora_salida': salida,
        'almuerzo_desde': alm_desde, 'almuerzo_hasta': alm_hasta,
        'compensado': compensado if calc['descanso'] else None,
        'horario_aplicado': calc['horario_texto'][:250],
        'horas_detalle': calc['detalle'],
    }, calc, None


def _ya_reportado(trabajador, fecha):
    return Novedad.objects.filter(
        trabajador=trabajador, tipo=Novedad.HORAS, fecha=fecha,
    ).exclude(estado=Novedad.RECHAZADA).exists()


# --- Supervisor ----------------------------------------------------------------

@login_required
def inicio(request):
    equipo = (
        Trabajador.objects.filter(supervisor=request.user, activo=True)
        .annotate(pendientes=Count('novedades', filter=Q(novedades__estado=Novedad.PENDIENTE)))
    )
    hace = timezone.now() - datetime.timedelta(days=45)
    reportadas = (
        Novedad.objects.filter(creado_por=request.user, creado_en__gte=hace)
        .select_related('trabajador', 'revisado_por')[:60]
    )
    aprobador = es_aprobador(request.user)
    por_aprobar = Novedad.objects.filter(estado__in=[Novedad.PENDIENTE, Novedad.ERROR]).count() if aprobador else 0
    return render(request, 'novedades_nomina/inicio.html', {
        'equipo': equipo, 'reportadas': reportadas, 'aprobador': aprobador, 'por_aprobar': por_aprobar,
    })


@login_required
@require_http_methods(['GET', 'POST'])
def reportar(request, trabajador_id):
    trabajador = get_object_or_404(Trabajador, pk=trabajador_id, activo=True)
    if not _puede_reportar(request.user, trabajador):
        raise PermissionDenied

    if request.method == 'POST':
        tipo = request.POST.get('tipo')
        observacion = (request.POST.get('observacion') or '').strip()
        if tipo == Novedad.HORAS:
            try:
                filas = json.loads(request.POST.get('turnos') or '[]')
            except ValueError:
                filas = []
            if not filas:
                messages.error(request, 'Agrega al menos un día con sus horas.')
                return redirect('novedades-nomina-reportar', trabajador_id=trabajador.pk)
            turnos, fechas = [], set()
            horario = trabajador.horario()
            for i, fila in enumerate(filas, start=1):
                datos, _, error = _leer_dia(trabajador, horario, fila)
                if not error and (datos['fecha'] in fechas or _ya_reportado(trabajador, datos['fecha'])):
                    error = 'Ya hay horas reportadas para ese día. Si hay que corregirlas, borra el reporte anterior.'
                if error:
                    messages.error(request, f'Día {i}: {error}')
                    return redirect('novedades-nomina-reportar', trabajador_id=trabajador.pk)
                fechas.add(datos['fecha'])
                turnos.append(datos)
            for datos in turnos:
                Novedad.objects.create(trabajador=trabajador, tipo=Novedad.HORAS, observacion=observacion,
                                       creado_por=request.user, **datos)
            messages.success(request, f'Listo. Se enviaron {len(turnos)} día(s) de horas de {trabajador.nombre} para aprobación.')
            return redirect('novedades-nomina-inicio')

        if tipo == Novedad.AUSENCIA:
            concepto = request.POST.get('concepto') or request.POST.get('concepto_otro') or ''
            desde, hasta = _fecha(request.POST.get('desde')), _fecha(request.POST.get('hasta'))
            validos = dict(Novedad._meta.get_field('concepto').choices)
            error = None
            if concepto not in validos:
                error = 'Escoge qué tipo de ausencia es.'
            elif not (desde and hasta):
                error = 'Indica desde qué día y hasta qué día.'
            elif hasta < desde:
                error = 'El último día no puede ser antes del primero.'
            elif (hasta - desde).days > 180:
                error = 'El rango de fechas es demasiado largo. Revisa las fechas.'
            if error:
                messages.error(request, error)
                return redirect('novedades-nomina-reportar', trabajador_id=trabajador.pk)
            Novedad.objects.create(trabajador=trabajador, tipo=Novedad.AUSENCIA, concepto=concepto,
                                   fecha=desde, fecha_fin=hasta, observacion=observacion, creado_por=request.user)
            messages.success(request, f'Listo. La ausencia de {trabajador.nombre} quedó enviada para aprobación.')
            return redirect('novedades-nomina-inicio')

        messages.error(request, 'Escoge qué quieres reportar.')
        return redirect('novedades-nomina-reportar', trabajador_id=trabajador.pk)

    horario = trabajador.horario()
    return render(request, 'novedades_nomina/reportar.html', {
        'trabajador': trabajador,
        'horario': [(nombre, horario.get(i)) for i, nombre in enumerate(horas_srv.DIAS_SEMANA)] if horario else None,
        'ausencias_comunes': AUSENCIAS_COMUNES,
        'ausencias_otras': AUSENCIAS_OTRAS,
        'hoy': timezone.localdate(),
        'minimo': timezone.localdate() - datetime.timedelta(days=MAX_DIAS_ATRAS),
    })


@login_required
@require_POST
def calcular(request, trabajador_id):
    """Vista previa: compara cada dia contra su horario mientras el supervisor escribe."""
    trabajador = get_object_or_404(Trabajador, pk=trabajador_id)
    if not _puede_reportar(request.user, trabajador):
        raise PermissionDenied
    try:
        filas = json.loads(request.body or b'[]')
    except ValueError:
        filas = []
    horario = trabajador.horario()
    resultado = []
    for fila in filas[:31]:
        _, calc, error = _leer_dia(trabajador, horario, fila)
        item = {'error': error}
        if calc:
            item.update(
                descanso=calc['descanso'],
                falta_compensar=calc['falta_compensar'],
                horario=calc['horario_texto'],
                trabajado=horas_srv.horas_texto(calc['trabajado_min']),
                detalle=[{'nombre': n, 'horas': h} for n, h in horas_srv.describir(calc['detalle'])],
            )
        resultado.append(item)
    return JsonResponse({'filas': resultado})


@login_required
@require_POST
def anular(request, pk):
    novedad = get_object_or_404(Novedad, pk=pk, creado_por=request.user, estado=Novedad.PENDIENTE)
    novedad.delete()
    messages.success(request, 'Se borró la novedad.')
    return redirect('novedades-nomina-inicio')


# --- Gerente -------------------------------------------------------------------

@login_required
@require_http_methods(['GET', 'POST'])
def aprobar(request):
    _solo_aprobador(request)
    if request.method == 'POST':
        ids = [int(i) for i in request.POST.getlist('ids') if i.isdigit()]
        accion = request.POST.get('accion')
        if not ids:
            messages.error(request, 'No seleccionaste ninguna novedad.')
            return redirect('novedades-nomina-aprobar')
        if accion == 'rechazar':
            motivo = (request.POST.get('motivo') or '').strip()
            if not motivo:
                messages.error(request, 'Escribe por qué la rechazas, para que el supervisor sepa qué corregir.')
                return redirect('novedades-nomina-aprobar')
            n = Novedad.objects.filter(pk__in=ids, estado=Novedad.PENDIENTE).update(
                estado=Novedad.RECHAZADA, motivo_rechazo=motivo,
                revisado_por=request.user, revisado_en=timezone.now(),
            )
            messages.success(request, f'Se rechazaron {n} novedad(es).')
            return redirect('novedades-nomina-aprobar')
        if accion == 'aprobar':
            Novedad.objects.filter(pk__in=ids, estado=Novedad.PENDIENTE).update(
                revisado_por=request.user, revisado_en=timezone.now(),
            )
            try:
                enviadas, con_error = servicio.enviar(ids)
            except AleluyaError as exc:
                messages.error(request, exc.mensaje)
                return redirect('novedades-nomina-aprobar')
            if enviadas:
                messages.success(request, f'{enviadas} novedad(es) aprobadas y registradas en Aleluya.')
            if con_error:
                messages.error(request, f'{con_error} novedad(es) no se pudieron registrar en Aleluya. Revisa el motivo abajo y vuelve a intentar.')
            return redirect('novedades-nomina-aprobar')
        messages.error(request, 'Acción no reconocida.')
        return redirect('novedades-nomina-aprobar')

    base = Novedad.objects.select_related('trabajador', 'creado_por', 'revisado_por')
    pendientes = list(base.filter(estado=Novedad.PENDIENTE).order_by('trabajador__nombre', 'fecha'))
    grupos = {}
    for n in pendientes:
        grupos.setdefault(n.trabajador, []).append(n)
    return render(request, 'novedades_nomina/aprobar.html', {
        'grupos': list(grupos.items()),
        'total_pendientes': len(pendientes),
        'con_error': base.filter(estado__in=[Novedad.ERROR, Novedad.ENVIANDO]).order_by('-revisado_en'),
        'recientes': base.filter(estado__in=[Novedad.ENVIADA, Novedad.RECHAZADA]).order_by('-revisado_en')[:40],
    })


@login_required
@require_POST
def reintentar(request, pk):
    _solo_aprobador(request)
    novedad = get_object_or_404(Novedad, pk=pk, estado=Novedad.ERROR)
    enviadas, _ = servicio.enviar([novedad.pk])
    if enviadas:
        messages.success(request, 'Listo, quedó registrada en Aleluya.')
    else:
        novedad.refresh_from_db()
        messages.error(request, f'Aleluya todavía no la acepta: {novedad.error}')
    return redirect('novedades-nomina-aprobar')


@login_required
@require_POST
def descartar(request, pk):
    """Para una novedad aprobada que Aleluya no recibió y que ya no se va a enviar."""
    _solo_aprobador(request)
    novedad = get_object_or_404(Novedad, pk=pk, estado=Novedad.ERROR)
    motivo = (request.POST.get('motivo') or '').strip() or 'Descartada después de un error al enviar a Aleluya.'
    novedad.estado = Novedad.RECHAZADA
    novedad.motivo_rechazo = motivo
    novedad.save(update_fields=['estado', 'motivo_rechazo'])
    messages.success(request, 'Se descartó la novedad.')
    return redirect('novedades-nomina-aprobar')


@login_required
@require_http_methods(['GET', 'POST'])
def equipos(request):
    _solo_aprobador(request)
    User = get_user_model()
    if request.method == 'POST':
        if request.POST.get('accion') == 'sincronizar':
            try:
                nuevos, actualizados, retirados = servicio.sincronizar_trabajadores()
                messages.success(request, f'Empleados actualizados desde Aleluya: {nuevos} nuevos, {actualizados} ya estaban, {retirados} ya no están activos.')
            except AleluyaError as exc:
                messages.error(request, exc.mensaje)
            return redirect('novedades-nomina-equipos')
        trabajador = get_object_or_404(Trabajador, pk=request.POST.get('trabajador'))
        valor = request.POST.get('valor')
        if request.POST.get('campo') == 'centro':
            trabajador.centro = CentroTrabajo.objects.filter(pk=valor, activo=True).first() if valor else None
            trabajador.save(update_fields=['centro'])
        else:
            trabajador.supervisor = User.objects.filter(pk=valor, is_active=True).first() if valor else None
            trabajador.save(update_fields=['supervisor'])
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'ok': True, 'horario': trabajador.origen_horario})
        return redirect('novedades-nomina-equipos')

    activos = Trabajador.objects.filter(activo=True)
    return render(request, 'novedades_nomina/equipos.html', {
        'trabajadores': activos.select_related('supervisor', 'centro').order_by('empresa', 'nombre'),
        'usuarios': User.objects.filter(is_active=True).order_by('first_name', 'last_name', 'username'),
        'centros': CentroTrabajo.objects.filter(activo=True),
        'sin_supervisor': activos.filter(supervisor__isnull=True).count(),
        'sin_horario': activos.filter(horario_propio=False, centro__isnull=True).count(),
    })


# --- Centros de trabajo y horarios -------------------------------------------

def _leer_horario(post):
    """Lee el editor semanal. Devuelve (lista de dicts por dia trabajado, error)."""
    dias = []
    for i, nombre in enumerate(horas_srv.DIAS_SEMANA):
        if not post.get(f'trabaja_{i}'):
            continue
        dia = {
            'dia_semana': i,
            'entrada': _hora(post.get(f'entrada_{i}')),
            'salida': _hora(post.get(f'salida_{i}')),
            'almuerzo_desde': _hora(post.get(f'alm_desde_{i}')),
            'almuerzo_hasta': _hora(post.get(f'alm_hasta_{i}')),
        }
        try:
            horas_srv.intervalos(datetime.date(2000, 1, 3), dia['entrada'], dia['salida'],
                                 dia['almuerzo_desde'], dia['almuerzo_hasta'])
        except HorarioInvalido as exc:
            return None, f'{nombre}: {exc}'
        dias.append(dia)
    if not dias:
        return None, 'Marca al menos un día de trabajo.'
    return dias, None


def _guardar_horario(dias, centro=None, trabajador=None):
    with transaction.atomic():
        HorarioDia.objects.filter(centro=centro, trabajador=trabajador).delete()
        HorarioDia.objects.bulk_create([HorarioDia(centro=centro, trabajador=trabajador, **d) for d in dias])


def _filas_editor(horario):
    return [{'i': i, 'nombre': nombre, 'dia': horario.get(i)} for i, nombre in enumerate(horas_srv.DIAS_SEMANA)]


@login_required
@require_http_methods(['GET', 'POST'])
def centros(request):
    _solo_aprobador(request)
    if request.method == 'POST':
        nombre = (request.POST.get('nombre') or '').strip()
        if not nombre:
            messages.error(request, 'Escribe el nombre del centro de trabajo.')
        elif CentroTrabajo.objects.filter(nombre__iexact=nombre).exists():
            messages.error(request, f'Ya existe el centro «{nombre}».')
        else:
            centro = CentroTrabajo.objects.create(nombre=nombre)
            messages.success(request, f'Se creó «{centro.nombre}». Ahora configura su horario.')
            return redirect('novedades-nomina-horario-centro', pk=centro.pk)
        return redirect('novedades-nomina-centros')
    lista = []
    for c in CentroTrabajo.objects.filter(activo=True).annotate(personas=Count('trabajadores', filter=Q(trabajadores__activo=True))):
        horario = {d.dia_semana: d for d in c.horario.all()}
        lista.append({'centro': c, 'filas': _filas_editor(horario), 'tiene': bool(horario)})
    return render(request, 'novedades_nomina/centros.html', {'centros': lista})


@login_required
@require_http_methods(['GET', 'POST'])
def horario_centro(request, pk):
    _solo_aprobador(request)
    centro = get_object_or_404(CentroTrabajo, pk=pk)
    if request.method == 'POST':
        if request.POST.get('accion') == 'renombrar':
            nombre = (request.POST.get('nombre') or '').strip()
            if nombre and not CentroTrabajo.objects.filter(nombre__iexact=nombre).exclude(pk=pk).exists():
                centro.nombre = nombre
                centro.save(update_fields=['nombre'])
            return redirect('novedades-nomina-horario-centro', pk=pk)
        dias, error = _leer_horario(request.POST)
        if error:
            messages.error(request, error)
            return redirect('novedades-nomina-horario-centro', pk=pk)
        _guardar_horario(dias, centro=centro)
        messages.success(request, f'Se guardó el horario de {centro.nombre}.')
        return redirect('novedades-nomina-centros')
    return render(request, 'novedades_nomina/horario.html', {
        'titulo': centro.nombre, 'centro': centro, 'maximo_semanal': horas_srv.maximo_semanal(timezone.localdate()),
        'filas': _filas_editor({d.dia_semana: d for d in centro.horario.all()}),
        'personas': centro.trabajadores.filter(activo=True).count(),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def horario_trabajador(request, pk):
    _solo_aprobador(request)
    trabajador = get_object_or_404(Trabajador.objects.select_related('centro'), pk=pk)
    if request.method == 'POST':
        if request.POST.get('accion') == 'usar_centro':
            trabajador.horario_propio = False
            trabajador.save(update_fields=['horario_propio'])
            HorarioDia.objects.filter(trabajador=trabajador).delete()
            messages.success(request, f'{trabajador.nombre} vuelve a usar el horario de su centro de trabajo.')
            return redirect('novedades-nomina-equipos')
        dias, error = _leer_horario(request.POST)
        if error:
            messages.error(request, error)
            return redirect('novedades-nomina-horario-trabajador', pk=pk)
        _guardar_horario(dias, trabajador=trabajador)
        trabajador.horario_propio = True
        trabajador.save(update_fields=['horario_propio'])
        messages.success(request, f'Se guardó el horario propio de {trabajador.nombre}.')
        return redirect('novedades-nomina-equipos')
    # Si aun no tiene horario propio, arranca con el de su centro para solo ajustar.
    horario = trabajador.horario()
    return render(request, 'novedades_nomina/horario.html', {
        'titulo': trabajador.nombre, 'trabajador': trabajador, 'filas': _filas_editor(horario),
        'maximo_semanal': horas_srv.maximo_semanal(timezone.localdate()),
    })
