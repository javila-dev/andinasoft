"""Sincroniza empleados desde Aleluya y envia las novedades aprobadas."""
import datetime
import logging

from django.db import transaction
from django.utils import timezone

from novedades_nomina import aleluya
from novedades_nomina.aleluya import AleluyaError
from novedades_nomina.models import Novedad, Trabajador

logger = logging.getLogger(__name__)


def sincronizar_trabajadores():
    """Trae los empleados activos de todas las empresas. Devuelve (nuevos, actualizados, retirados)."""
    vistos, nuevos, actualizados = set(), 0, 0
    for empresa in aleluya.empresas():
        for w in aleluya.trabajadores(empresa['id']):
            vistos.add(w['id'])
            _, creado = Trabajador.objects.update_or_create(
                aleluya_id=w['id'],
                defaults={
                    'company_id': empresa['id'],
                    'empresa': empresa.get('name') or '',
                    'nombre': ' '.join(p for p in (w.get('name'), w.get('last_name')) if p).strip().title(),
                    'cedula': w.get('id_number') or '',
                    'cargo': (w.get('position') or '').strip(),
                    'sede': (w.get('location') or '').strip(),
                    'activo': True,
                },
            )
            nuevos += creado
            actualizados += not creado
    retirados = Trabajador.objects.filter(activo=True).exclude(aleluya_id__in=vistos).update(activo=False)
    return nuevos, actualizados, retirados


def _enviar_horas(trabajador, nomina, periodo, novedades):
    """Suma las horas de todas las novedades a lo que ya tenga la nomina en Aleluya.

    Aleluya reemplaza la cantidad de cada concepto, por eso se lee lo que hay y se suma.
    """
    conceptos = aleluya.conceptos_horas(trabajador.company_id, periodo['id'])
    actuales = {i['payroll_concept_id']: float(i.get('quantity') or 0)
                for i in aleluya.horas_registradas(trabajador.company_id, nomina['id'])}
    sumar = {}
    for n in novedades:
        for codigo, h in (n.horas_detalle or {}).items():
            sumar[codigo] = sumar.get(codigo, 0) + float(h)
    items = []
    for codigo, h in sumar.items():
        concept_id = conceptos.get(codigo)
        if not concept_id:
            raise AleluyaError(f'La empresa {trabajador.empresa} no tiene activo en Aleluya el concepto «{codigo}».')
        items.append({'payroll_concept_id': concept_id, 'quantity': round(actuales.get(concept_id, 0) + h, 2)})
    if items:
        aleluya.guardar_horas(trabajador.company_id, nomina['id'], items)


def _enviar_ausencia(trabajador, nomina, novedad):
    conceptos = aleluya.conceptos_ausencias(trabajador.company_id, novedad.fecha)
    concept_id = conceptos.get(novedad.concepto)
    if not concept_id:
        raise AleluyaError(f'Aleluya no permite «{novedad.get_concepto_display()}» para {trabajador.nombre} en esas fechas.')
    aleluya.agregar_ausencia(trabajador.company_id, nomina['id'], concept_id, novedad.fecha, novedad.fecha_fin)


def enviar(ids):
    """Envia a Aleluya las novedades (ya aprobadas) indicadas. Devuelve (enviadas, con_error)."""
    # Bloqueo optimista: solo las que estan pendientes de envio pasan a ENVIANDO, asi un doble clic no duplica horas.
    with transaction.atomic():
        tomadas = list(
            Novedad.objects.select_for_update()
            .filter(pk__in=ids, estado__in=[Novedad.PENDIENTE, Novedad.ERROR], revisado_por__isnull=False)
            .values_list('pk', flat=True)
        )
        Novedad.objects.filter(pk__in=tomadas).update(estado=Novedad.ENVIANDO, error='')

    por_trabajador = {}
    for n in Novedad.objects.filter(pk__in=tomadas).select_related('trabajador'):
        por_trabajador.setdefault(n.trabajador, []).append(n)

    enviadas, con_error = 0, 0
    periodos = {}
    for trabajador, novedades in por_trabajador.items():
        horas = [n for n in novedades if n.tipo == Novedad.HORAS]
        ausencias = [n for n in novedades if n.tipo == Novedad.AUSENCIA]
        try:
            if trabajador.company_id not in periodos:
                periodos[trabajador.company_id] = aleluya.periodo_actual(trabajador.company_id)
            periodo = periodos[trabajador.company_id]
            texto_periodo = _texto_periodo(periodo)
            nomina = aleluya.nomina_del_trabajador(trabajador.company_id, periodo['id'], trabajador.aleluya_id)
            if not nomina:
                raise AleluyaError(f'{trabajador.nombre} no aparece en la quincena abierta de Aleluya ({texto_periodo}).')
            if nomina.get('locked'):
                raise AleluyaError(f'La nómina de {trabajador.nombre} está bloqueada en Aleluya ({texto_periodo}).')
        except Exception as exc:
            con_error += _marcar_error(novedades, exc)
            continue

        if horas:
            try:
                _enviar_horas(trabajador, nomina, periodo, horas)
                enviadas += _marcar_enviadas(horas, texto_periodo)
            except Exception as exc:
                con_error += _marcar_error(horas, exc)
        for n in ausencias:
            try:
                _enviar_ausencia(trabajador, nomina, n)
                enviadas += _marcar_enviadas([n], texto_periodo)
            except Exception as exc:
                con_error += _marcar_error([n], exc, periodo=texto_periodo)
    return enviadas, con_error


def _texto_periodo(periodo):
    try:
        ini = datetime.date.fromisoformat(periodo.get('initial_day'))
        fin = datetime.date.fromisoformat(periodo.get('end_day'))
        return f'{ini:%d/%m} al {fin:%d/%m/%Y}'
    except (TypeError, ValueError):
        return f'{periodo.get("initial_day")} al {periodo.get("end_day")}'


def _marcar_enviadas(novedades, texto_periodo):
    Novedad.objects.filter(pk__in=[n.pk for n in novedades]).update(
        estado=Novedad.ENVIADA, enviado_en=timezone.now(), periodo_aleluya=texto_periodo, error='',
    )
    return len(novedades)


def _marcar_error(novedades, exc, periodo=None):
    if not isinstance(exc, AleluyaError):
        logger.exception('Error inesperado enviando novedades %s', [n.pk for n in novedades])
        exc = AleluyaError('Ocurrió un error inesperado al enviar. Avísale a sistemas.', detalle=repr(exc))
    mensaje = exc.mensaje
    if periodo and exc.status == 422:
        mensaje += f' La quincena abierta en Aleluya va del {periodo}.'
    logger.warning('Novedades %s no enviadas: %s %s', [n.pk for n in novedades], mensaje, exc.detalle)
    Novedad.objects.filter(pk__in=[n.pk for n in novedades]).update(estado=Novedad.ERROR, error=mensaje)
    return len(novedades)
