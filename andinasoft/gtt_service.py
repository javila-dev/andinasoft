"""Reglas del GTT: planilla sugerida, guardado y cambios de estado.

Flujo: Pendiente -> Verificado -> Aprobado. Quien verifica (Pendiente) o
aprueba (Verificado) puede devolverlo al creador con un motivo; al corregirlo
vuelve a Pendiente. Solo el creador edita o elimina, y solo mientras este
Pendiente o Devuelto. Quien verifico un GTT no puede aprobar ese mismo GTT.

Las tablas de GTT son MyISAM (sin transacciones): se valida todo antes de
escribir, y los cambios de estado usan un UPDATE condicionado al estado
esperado para que dos personas no pisen la misma accion.
"""
from collections import Counter
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from andinasoft.models import Detalle_gtt, Gtt, asesores

VALOR_POR_DEFECTO = 112500


class GttError(Exception):
    pass


# ---------------------------------------------------------------- permisos

def puede_crear(user):
    return user.has_perm('andinasoft.add_gtt')


def acciones_permitidas(user, gtt):
    acciones = set()
    if gtt.editable and puede_crear(user) and (gtt.es_creador(user) or user.is_superuser):
        acciones.update({'editar', 'eliminar'})
    verifica = user.has_perm('andinasoft.verificar_gtt')
    aprueba = user.has_perm('andinasoft.aprobar_gtt')
    if gtt.estado == Gtt.PENDIENTE and verifica:
        acciones.update({'verificar', 'devolver'})
    if gtt.estado == Gtt.VERIFICADO and aprueba:
        acciones.add('devolver')
        if gtt.verificado_por_id != user.pk:
            acciones.add('aprobar')
    if gtt.estado == Gtt.APROBADO:
        acciones.add('pdf')
    return acciones


# ---------------------------------------------------------------- planilla

def _ultimo_gtt(proyecto, excluir_pk=None):
    qs = Gtt.objects.filter(proyecto=proyecto)
    if excluir_pk:
        qs = qs.exclude(pk=excluir_pk)
    return qs.order_by('-fecha_hasta', '-pk').first()


def _asesor_disponible(asesor):
    return asesor.estado == 'Activo' and asesor.tipo_asesor == 'Externo'


def ultimos_valores_pagados(proyecto, cedulas):
    """Ultimo valor pagado (>0) a cada asesor en el proyecto."""
    valores = {}
    lineas = (Detalle_gtt.objects
              .filter(gtt__proyecto=proyecto, asesor_id__in=list(cedulas), valor__gt=0)
              .order_by('-gtt__fecha_hasta', '-pk')
              .values_list('asesor_id', 'valor'))
    for cedula, valor in lineas:
        valores.setdefault(cedula, valor)
    return valores


def valor_por_defecto(proyecto):
    """El valor mas comun del ultimo GTT del proyecto; si no hay, 112.500."""
    ultimo = _ultimo_gtt(proyecto)
    if ultimo:
        valores = [v for v in ultimo.detalle_gtt_set.filter(valor__gt=0).values_list('valor', flat=True)]
        if valores:
            return Counter(valores).most_common(1)[0][0]
    return VALOR_POR_DEFECTO


def fechas_sugeridas(proyecto):
    ultimo = _ultimo_gtt(proyecto)
    if ultimo:
        desde = ultimo.fecha_hasta + timedelta(days=1)
    else:
        hoy = timezone.localdate()
        desde = hoy - timedelta(days=hoy.weekday() + 7)  # lunes de la semana pasada
    return desde, desde + timedelta(days=6)


def planilla_sugerida(proyecto):
    """Filas para un GTT nuevo: quienes estaban en el ultimo GTT del proyecto
    (pagados o no) y siguen activos como externos. Si el proyecto no tiene GTT
    con lineas, los externos activos cuyo equipo es el proyecto."""
    ultimo = _ultimo_gtt(proyecto)
    lineas = list(ultimo.detalle_gtt_set.select_related('asesor').order_by('asesor__nombre')) if ultimo else []
    defecto = valor_por_defecto(proyecto)
    filas = []
    if lineas:
        pagados = ultimos_valores_pagados(proyecto, [l.asesor_id for l in lineas])
        for linea in lineas:
            if not _asesor_disponible(linea.asesor):
                continue
            filas.append({
                'asesor': linea.asesor,
                'valor': pagados.get(linea.asesor_id, defecto),
                'pagar': True,
                'motivo': '',
                'antes_excluido': not (linea.pagar and linea.valor > 0),
            })
    else:
        for asesor in (asesores.objects
                       .filter(equipo__iexact=proyecto, estado='Activo', tipo_asesor='Externo')
                       .order_by('nombre')):
            filas.append({'asesor': asesor, 'valor': defecto, 'pagar': True, 'motivo': '',
                          'antes_excluido': False})
    return filas


def planilla_de(gtt):
    filas = []
    defecto = valor_por_defecto(gtt.proyecto)
    lineas = list(gtt.detalle_gtt_set.select_related('asesor').order_by('asesor__nombre'))
    excluidos = [l.asesor_id for l in lineas if not (l.pagar and l.valor > 0)]
    pagados = ultimos_valores_pagados(gtt.proyecto, excluidos) if excluidos else {}
    for linea in lineas:
        paga = linea.pagar and linea.valor > 0
        filas.append({
            'asesor': linea.asesor,
            'valor': linea.valor if paga else pagados.get(linea.asesor_id, defecto),
            'pagar': paga,
            'motivo': linea.motivo_no_pago,
            'antes_excluido': False,
        })
    return filas


def buscar_asesores(proyecto, texto, limite=15):
    texto = (texto or '').strip()
    if len(texto) < 2:
        return []
    qs = (asesores.objects
          .filter(estado='Activo', tipo_asesor='Externo')
          .filter(Q(nombre__icontains=texto) | Q(cedula__startswith=texto))
          .order_by('nombre')[:limite])
    lista = list(qs)
    pagados = ultimos_valores_pagados(proyecto, [a.pk for a in lista])
    defecto = valor_por_defecto(proyecto)
    return [{
        'cedula': a.pk,
        'nombre': a.nombre.upper(),
        'equipo': a.equipo or '',
        'valor': pagados.get(a.pk, defecto),
    } for a in lista]


def traslapes(proyecto, desde, hasta, excluir_pk=None):
    qs = Gtt.objects.filter(proyecto=proyecto, fecha_desde__lte=hasta, fecha_hasta__gte=desde)
    if excluir_pk:
        qs = qs.exclude(pk=excluir_pk)
    return list(qs.order_by('fecha_desde'))


# ---------------------------------------------------------------- guardar

def _entero(texto):
    limpio = str(texto or '').replace('$', '').replace('.', '').replace(',', '').replace(' ', '')
    if limpio == '':
        return 0
    try:
        return int(limpio)
    except ValueError:
        raise GttError(f'"{texto}" no es un valor válido.')


def validar_lineas(lineas):
    """lineas: [{'cedula', 'valor', 'pagar', 'motivo'}]. Devuelve las lineas
    limpias con el objeto asesor; lanza GttError con un mensaje para el usuario."""
    if not lineas:
        raise GttError('Agrega al menos un asesor.')
    cedulas = [str(l['cedula']).strip() for l in lineas]
    repetidas = {c for c in cedulas if cedulas.count(c) > 1}
    if repetidas:
        raise GttError('Hay asesores repetidos en la planilla: ' + ', '.join(sorted(repetidas)))
    por_cedula = {a.pk: a for a in asesores.objects.filter(pk__in=cedulas)}
    limpias = []
    for linea, cedula in zip(lineas, cedulas):
        asesor = por_cedula.get(cedula)
        if asesor is None:
            raise GttError(f'No existe el asesor con cédula {cedula}.')
        if asesor.tipo_asesor != 'Externo':
            raise GttError(f'{asesor.nombre.upper()} no es asesor externo; el GTT solo aplica a externos.')
        pagar = bool(linea.get('pagar'))
        valor = _entero(linea.get('valor'))
        if valor < 0:
            raise GttError(f'El valor de {asesor.nombre.upper()} no puede ser negativo.')
        if pagar and valor == 0:
            raise GttError(f'{asesor.nombre.upper()} está marcado para pagar con valor 0. '
                           'Ponle un valor o márcalo como "No pagar".')
        limpias.append({
            'asesor': asesor,
            'valor': valor if pagar else 0,
            'pagar': pagar,
            'motivo': '' if pagar else (linea.get('motivo') or '').strip()[:255],
        })
    if not any(l['pagar'] for l in limpias):
        raise GttError('Nadie quedó marcado para pagar. Si no hay GTT esta semana, no lo registres.')
    return limpias


def guardar_gtt(user, proyecto, desde, hasta, lineas, gtt=None):
    if not desde or not hasta:
        raise GttError('Indica las fechas desde y hasta.')
    if desde > hasta:
        raise GttError('La fecha "desde" no puede ser posterior a la fecha "hasta".')
    limpias = validar_lineas(lineas)

    if gtt is None:
        gtt = Gtt.objects.create(
            proyecto=proyecto, estado=Gtt.PENDIENTE, fecha_desde=desde, fecha_hasta=hasta,
            usuario_crea=user.get_username(), creado_por=user, creado_en=timezone.now(),
        )
    else:
        if 'editar' not in acciones_permitidas(user, gtt):
            raise GttError('Este GTT ya no se puede editar.')
        actualizados = Gtt.objects.filter(pk=gtt.pk, estado__in=Gtt.EDITABLES).update(
            fecha_desde=desde, fecha_hasta=hasta, estado=Gtt.PENDIENTE)
        if not actualizados:
            raise GttError('Alguien cambió el estado de este GTT mientras lo editabas. Recarga la página.')
        gtt.refresh_from_db()
        gtt.detalle_gtt_set.all().delete()

    Detalle_gtt.objects.bulk_create([
        Detalle_gtt(gtt=gtt, asesor=l['asesor'], valor=l['valor'], pagar=l['pagar'],
                    motivo_no_pago=l['motivo'])
        for l in limpias
    ])
    return gtt


# ---------------------------------------------------------------- estados

def _exigir(user, gtt, accion):
    if accion not in acciones_permitidas(user, gtt):
        if accion == 'aprobar' and gtt.estado == Gtt.VERIFICADO and gtt.verificado_por_id == user.pk:
            raise GttError('Tú verificaste este GTT; lo debe aprobar otra persona.')
        raise GttError('No puedes hacer esta acción sobre este GTT en su estado actual.')


def _cambiar(gtt, estado_esperado, **campos):
    if not Gtt.objects.filter(pk=gtt.pk, estado=estado_esperado).update(**campos):
        raise GttError('Alguien cambió el estado de este GTT antes que tú. Recarga la página.')
    gtt.refresh_from_db()
    return gtt


def verificar(user, gtt):
    _exigir(user, gtt, 'verificar')
    return _cambiar(gtt, Gtt.PENDIENTE, estado=Gtt.VERIFICADO,
                    verificado_por=user, verificado_en=timezone.now())


def aprobar(user, gtt):
    _exigir(user, gtt, 'aprobar')
    return _cambiar(gtt, Gtt.VERIFICADO, estado=Gtt.APROBADO,
                    aprobado_por=user, aprobado_en=timezone.now(),
                    usuario_aprueba=user.get_username())


def devolver(user, gtt, motivo):
    _exigir(user, gtt, 'devolver')
    motivo = (motivo or '').strip()
    if not motivo:
        raise GttError('Escribe por qué lo devuelves; el creador verá ese mensaje.')
    return _cambiar(gtt, gtt.estado, estado=Gtt.DEVUELTO,
                    devuelto_por=user, devuelto_en=timezone.now(),
                    motivo_devolucion=motivo[:500],
                    verificado_por=None, verificado_en=None)


def eliminar(user, gtt):
    _exigir(user, gtt, 'eliminar')
    borrados = Gtt.objects.filter(pk=gtt.pk, estado__in=Gtt.EDITABLES)
    if not borrados.exists():
        raise GttError('Este GTT ya no se puede eliminar.')
    Detalle_gtt.objects.filter(gtt_id=gtt.pk).delete()
    borrados.delete()
