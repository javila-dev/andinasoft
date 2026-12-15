"""
Cierres de periodo: cómo quedó una conciliación a una fecha de corte.

Las líneas de una conciliación se recalculan cada vez que algo cambia —se actualizan en su sitio, no se vuelven a
crear—, así que después de un recálculo ya no se puede saber cómo estaba antes. Mientras el corte era fijo eso
daba igual; con el corte avanzando a lo largo del año, hay que poder decir «así cerró octubre» aunque el archivo
de noviembre ya esté cargado. Eso es un cierre: una copia de los totales y de cada tercero con su estado y su
revisión, guardada tal cual, que ya nadie recalcula. Se guarda al cerrar la conciliación y cuando el corte avanza.
"""
from decimal import Decimal

from django.db import transaction

from conciliacion_terceros.models import CierrePeriodo, ConciliacionLinea


def _num(valor):
    return str(Decimal(valor or 0))


def resumen_de(conciliacion, lineas):
    """Los totales que se guardan en el cierre, con la misma definición de conciliado de las pantallas."""
    por_estado = {}
    andina = contable = Decimal(0)
    conciliados = 0
    for l in lineas:
        por_estado[l.estado] = por_estado.get(l.estado, 0) + 1
        andina += l.saldo_andina
        contable += l.saldo_contable
        if l.estado in ConciliacionLinea.ESTADOS_RESUELTOS:
            conciliados += 1
    return {
        'terceros': len(lineas), 'conciliados': conciliados, 'pendientes': len(lineas) - conciliados,
        'pct': round(conciliados * 100 / len(lineas)) if lineas else 100,
        'andinasoft': _num(andina), 'contabilidad': _num(contable), 'diferencia': _num(contable - andina),
        'por_estado': por_estado,
    }


def previa_de_avance(conciliacion, nuevo_corte, generado_en=None, empresa_id=None):
    """Lo que va a pasar si el corte avanza, para poder decirlo antes de hacerlo.

    `generado_en` es la fecha en que la contabilidad sacó el archivo nuevo: con ella se sabe qué saldos puestos a
    mano van a caducar, con la misma regla que usa el motor.
    """
    from types import SimpleNamespace

    from django.utils import timezone

    from conciliacion_terceros import incluidos as incl

    lineas = list(conciliacion.lineas.all())
    releidos = list(conciliacion.recaudos_releidos.all())
    futura = SimpleNamespace(generado_en=generado_en, cargado_en=timezone.now())
    suyos = conciliacion.saldos_manuales.select_related('empresa')
    if empresa_id:
        suyos = suyos.filter(empresa_id=empresa_id)  # el archivo que llega es de una empresa: los demás no le tocan
    manuales = [(sm, incl.caduco(sm, futura)[0]) for sm in suyos]
    return {
        'resumen': resumen_de(conciliacion, lineas),
        'calculado_en': (conciliacion.resumen or {}).get('calculado_en', ''),
        'alcanzados': [r for r in releidos if r.hasta <= nuevo_corte],
        'adelante': [r for r in releidos if r.hasta > nuevo_corte],
        'manuales_caducan': [sm for sm, caduca in manuales if caduca],
        'manuales_mandan': [sm for sm, caduca in manuales if not caduca],
    }


def avanzar(conciliacion, nuevo_corte, usuario=None):
    """Mueve la conciliación a un corte posterior y guarda antes la foto del que termina.

    Lo recaudado hasta el corte nuevo ya lo trae la foto de Andinasoft, así que los recaudos que alguien releyó
    «a hoy» y que el corte ya alcanzó sobran: dejarlos puestos congelaría un número viejo en lugar de lo que
    dice Andinasoft al corte. Los que siguen por delante del corte se quedan, que para eso se pusieron.

    Devuelve (cierre guardado, recaudos releídos que se quitaron).
    """
    anterior = conciliacion.fecha_corte
    if nuevo_corte <= anterior:
        # Nadie debería llamar aquí con un corte que no adelanta: retroceder volvería a contar lo ya enviado.
        raise ValueError(f'El corte solo avanza: {nuevo_corte:%d/%m/%Y} no es posterior a {anterior:%d/%m/%Y}.')
    # Entero o nada: a media faena quedaría una conciliación al corte nuevo con la foto o los releídos a medias.
    with transaction.atomic():
        cierre = guardar(conciliacion, CierrePeriodo.MOTIVO_NUEVO_CORTE, usuario,
                         nota=f'Al pasar el corte del {anterior:%d/%m/%Y} al {nuevo_corte:%d/%m/%Y}.')
        alcanzados = list(conciliacion.recaudos_releidos.filter(hasta__lte=nuevo_corte))
        conciliacion.recaudos_releidos.filter(pk__in=[r.pk for r in alcanzados]).delete()
        conciliacion.fecha_corte = nuevo_corte
        conciliacion.save(update_fields=['fecha_corte', 'updated_at'])
    return cierre, alcanzados


def guardar(conciliacion, motivo, usuario=None, nota=''):
    """Congela cómo quedó la conciliación a su corte y devuelve el cierre.

    Si ya había uno de ese mismo corte se reemplaza: pasa cuando alguien cierra, reabre para arreglar algo y
    vuelve a cerrar; lo que vale es lo último.
    """
    lineas = list(conciliacion.lineas.select_related('revisado_por').order_by('identificacion'))
    datos = [{
        'identificacion': l.identificacion, 'nombre': l.nombre,
        'andinasoft': _num(l.saldo_andina), 'contabilidad': _num(l.saldo_contable), 'diferencia': _num(l.diferencia),
        'capital': _num(l.capital), 'intereses': _num(l.intereses),
        'estado': l.estado, 'revision': l.revision, 'nota': l.nota,
        'justificado': _num(l.justificado_valor) if l.justificado_valor is not None else '',
        'revisado_por': l.revisado_por.get_username() if l.revisado_por_id else '',
    } for l in lineas]
    # Van todos los archivos, confirmados o no: si el corte avanza con uno a medio confirmar, el cierre se
    # quedaba sin decir de dónde salió.
    archivos = [{
        'empresa': f.empresa_id, 'empresa_nombre': f.empresa.nombre, 'archivo': f.archivo_nombre,
        'corte': f.fecha_corte_archivo.isoformat() if f.fecha_corte_archivo else '',
        'generado_en': f.generado_en.isoformat() if f.generado_en else '',
        'cuentas': list(f.cuentas_usadas or []), 'confirmada': f.confirmada,
    } for f in conciliacion.fuentes.select_related('empresa')]
    conciliacion.cierres.filter(fecha_corte=conciliacion.fecha_corte).delete()
    return CierrePeriodo.objects.create(
        conciliacion=conciliacion, fecha_corte=conciliacion.fecha_corte, motivo=motivo,
        totales=resumen_de(conciliacion, lineas), lineas=datos, archivos=archivos,
        nota=nota or '', created_by=usuario,
    )
