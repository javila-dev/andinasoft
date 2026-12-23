"""
Facturas de los titulares desde la conciliación.

- Informativa: la factura ya se emitió (en Alegra, SIIGO o donde sea). Se registra número, fecha y valor; el
  negocio deja de sumar en Andinasoft por ese valor y, si el cruce aún no está en el archivo contable, se resta
  de la cuenta de anticipos.
- Alegra: se crea la factura por API (borrador o emitida según la configuración del proyecto) y, cuando está
  emitida, se cruza el anticipo con un journal: débito a la cuenta de anticipos y crédito a la cuenta por cobrar
  asociado a la factura. POST /invoices y /journals no se reintentan solos (podrían duplicar).

Se factura a cada titular en partes iguales.
"""
import datetime
import logging
import re
import uuid
from collections import Counter
from contextlib import contextmanager
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from andinasoft.models import empresas
from conciliacion_terceros.models import (Conciliacion, ConciliacionLinea, ConfigEmpresa, ConfigFacturacion,
                                          FacturaConciliacion)

logger = logging.getLogger(__name__)
CENT = Decimal('0.01')
PESO = Decimal('1')


class FacturacionError(Exception):
    pass


class RequiereConfirmacion(FacturacionError):
    """El negocio ya tiene facturas para esos titulares: se registra otra solo si el usuario lo confirma."""


def partes_iguales(total, n):
    """Mismo reparto que los recibos: partes iguales, residuo al primero."""
    total = Decimal(total).quantize(CENT)
    n = max(1, n)
    base = (total / n).quantize(CENT, rounding=ROUND_DOWN)
    out = [base] * n
    out[0] = (out[0] + total - base * n).quantize(CENT)
    return out


# ---------------------------------------------------------------------------
# Referencias de Alegra para la pantalla de configuración
# ---------------------------------------------------------------------------

def cuentas_alegra(empresa, client=None):
    """Cuentas contables de movimiento activas de la empresa en Alegra: [{id, codigo, nombre}] por código."""
    # Mismo caché que el buscador de cuentas de la integración (alegra:categories:<empresa>).
    cats = cache.get(f'alegra:categories:{empresa.pk}')
    if cats is None:
        if client is None:
            from alegra_integration.client import AlegraMCPClient
            client = AlegraMCPClient(empresa, timeout=60)
        cats = client.rest('GET', '/categories?format=plain')
        if isinstance(cats, dict) and 'data' in cats:
            cats = cats['data']
        cats = cats if isinstance(cats, list) else []
        cache.set(f'alegra:categories:{empresa.pk}', cats, timeout=60 * 10)
    out = [{'id': str(c.get('id')), 'codigo': str(c.get('code') or ''), 'nombre': c.get('name') or ''}
           for c in cats if isinstance(c, dict) and c.get('use') == 'movement' and (c.get('status') or 'active') == 'active']
    return sorted(out, key=lambda c: c['codigo'])


def referencias_alegra(empresa):
    """Numeraciones de factura, ítems, impuestos, centros de costo y cuentas contables de movimiento.
    Las cuentas se piden una sola vez y alimentan todos los selectores de cuenta del formulario."""
    from alegra_integration.client import AlegraMCPClient

    key = f'conciliacion_terceros:facturacion:refs:{empresa.pk}'
    hit = cache.get(key)
    if hit:
        return hit
    client = AlegraMCPClient(empresa, timeout=60)

    def nombre_num(n):
        pref = n.get('prefix') or ''
        return f"{n.get('name') or ''} {('(' + pref + ')') if pref else ''}".strip()

    def lista(path, **params):
        return client._rest_list_all(path, extra_params=params or None)

    refs = {
        'numeraciones_factura': [{'id': str(n.get('id')), 'nombre': nombre_num(n)} for n in lista('/number-templates', documentType='invoice')],
        'items': [{'id': str(i.get('id')), 'nombre': i.get('name') or ''} for i in lista('/items') if (i.get('status') or 'active') == 'active'],
        'impuestos': [{'id': str(t.get('id')), 'nombre': f"{t.get('name') or ''} {t.get('percentage') or ''}%".strip()} for t in client._rest_taxes()],
        'centros_costo': [{'id': str(c.get('id')), 'nombre': f"{c.get('code') or ''} {c.get('name') or ''}".strip()} for c in lista('/cost-centers')],
        'cuentas': cuentas_alegra(empresa, client),
    }
    cache.set(key, refs, 60 * 10)
    return refs


def config_de(proyecto):
    return ConfigFacturacion.objects.select_related('empresa').filter(proyecto=proyecto).first()


def config_empresa(empresa_id):
    """Config de autorretención de la empresa (tarifa y cuentas); None si la empresa no tiene ninguna."""
    return ConfigEmpresa.objects.filter(empresa_id=str(empresa_id or '')).first()


def autorrenta_valor(total, tarifa):
    """Autorretención sobre el total facturado (estas facturas no llevan impuesto), redondeada al peso."""
    return (Decimal(total or 0) * Decimal(tarifa or 0) / 100).quantize(PESO, rounding=ROUND_HALF_UP)


def autorrenta_aplica(f):
    """Solo las facturas que este módulo emitió en Alegra llevan el asiento de autorretención. Las informativas se
    emitieron por fuera, así que su autorretención se liquida donde se emitieron: registrarla aquí la duplicaría."""
    return f.tipo == FacturaConciliacion.TIPO_ALEGRA and f.estado == FacturaConciliacion.ESTADO_EMITIDA


def autorrenta_pendiente(f, cfg_emp=None):
    """Lo que falta autorretener de esta factura, o 0 si no aplica. El cálculo es en vivo: basta configurar la
    tarifa de la empresa para que las facturas emitidas antes queden pendientes y se puedan registrar."""
    if not autorrenta_aplica(f) or f.autorrenta_estado != FacturaConciliacion.CRUCE_PENDIENTE:
        return Decimal(0)
    if not getattr(f.empresa, 'alegra_enabled', False):
        return Decimal(0)  # sin Alegra el asiento se hace a mano
    cfg_emp = cfg_emp if cfg_emp is not None else config_empresa(f.empresa_id)
    if not (cfg_emp and cfg_emp.autorrenta_activa):
        return Decimal(0)
    return autorrenta_valor(f.total, cfg_emp.autorrenta_tarifa)


def costo_sugerido(proyecto, negocio_ref):
    """Costo sugerido del inmueble: valor por m² del proyecto × área del lote."""
    from andinasoft.shared_models import Adjudicacion, Inmuebles

    config = config_de(proyecto)
    out = {'inmueble': '', 'area': '0', 'costo_m2': str(config.costo_m2 if config else 0), 'sugerido': '0'}
    adj = Adjudicacion.objects.using(proyecto).filter(pk=negocio_ref).first() if (negocio_ref or '').upper().startswith('ADJ') else None
    if not adj:
        return out
    inm = Inmuebles.objects.using(proyecto).filter(pk=adj.idinmueble).first()
    area = (inm.area_lt or inm.areaprivada or 0) if inm else 0
    out.update(inmueble=adj.idinmueble or '', area=str(Decimal(area or 0)))
    if config and config.costo_m2:
        out['sugerido'] = str((Decimal(area or 0) * config.costo_m2).quantize(CENT))
    return out


def vencimiento_sugerido(proyecto, negocio_ref):
    """La última cuota del plan de pagos, que es cuando de verdad vence lo que falta. Vacío si ya pasó o no hay plan."""
    from andinasoft.shared_models import PlanPagos

    if not (negocio_ref or '').upper().startswith('ADJ'):
        return ''
    ultima = PlanPagos.objects.using(proyecto).filter(adj=negocio_ref).order_by('-fecha').values_list('fecha', flat=True).first()
    return ultima.isoformat() if ultima and ultima > timezone.localdate() else ''


# ---------------------------------------------------------------------------
# Registro
# ---------------------------------------------------------------------------

def registrar(conciliacion, datos, user):
    """
    datos = {tipo, empresa, proyecto, negocio_ref, concepto, fecha, vencimiento, nota,
             titulares: [{identificacion, nombre, valor_venta, valor_intereses, valor_cruce, numero, cruce_cuenta, cruce_cuenta_nombre, ya_cruzado}]}
    `valor_cruce` es cuánto del anticipo se cruza al facturar; sin él se cruza la factura completa. Si es menos, la
    factura queda con saldo por cobrar.
    """
    tipo = datos.get('tipo')
    if tipo not in dict(FacturaConciliacion.TIPO_CHOICES):
        raise FacturacionError('Tipo de factura inválido.')
    try:
        fecha = datetime.date.fromisoformat(datos.get('fecha') or '')
    except ValueError:
        raise FacturacionError('Indica la fecha de la factura.')
    vencimiento = None
    if tipo == FacturaConciliacion.TIPO_ALEGRA and datos.get('vencimiento'):
        try:
            vencimiento = datetime.date.fromisoformat(datos['vencimiento'])
        except (TypeError, ValueError):
            raise FacturacionError('La fecha de vencimiento no es válida.')
        if vencimiento < fecha:
            raise FacturacionError('El vencimiento no puede ser anterior a la fecha de la factura.')
    titulares = datos.get('titulares') or []
    if not titulares:
        raise FacturacionError('No hay titulares para facturar.')
    empresa = empresas.objects.filter(pk=datos.get('empresa')).first()
    if not empresa:
        raise FacturacionError('Selecciona la empresa que factura.')
    config = config_de(datos.get('proyecto'))
    if tipo == FacturaConciliacion.TIPO_ALEGRA:
        if not empresa.alegra_enabled:
            raise FacturacionError(f'{empresa.nombre} no tiene integración con Alegra.')
        if not config or config.modo != ConfigFacturacion.MODO_ALEGRA or str(config.empresa_id) != str(empresa.pk):
            raise FacturacionError('El proyecto no está configurado para facturar en Alegra con esta empresa.')
        faltan = config.faltantes_alegra()
        if faltan:
            raise FacturacionError('Completa la configuración de facturación del proyecto: ' + ', '.join(faltan) + '.')

    costo = Decimal(0)
    if tipo == FacturaConciliacion.TIPO_ALEGRA:
        try:
            costo = Decimal(str(datos.get('costo') or 0)).quantize(CENT)
        except Exception:
            raise FacturacionError('Costo del inmueble inválido.')
        if costo < 0:
            raise FacturacionError('El costo del inmueble no puede ser negativo.')

    if tipo == FacturaConciliacion.TIPO_ALEGRA:
        codigos = Counter(c['codigo'] for c in cuentas_alegra(empresa))
        for t in titulares:
            cta = (t.get('cruce_cuenta') or '').strip()
            if cta and codigos[cta] != 1:
                motivo = 'no existe en Alegra como cuenta de movimiento' if not codigos[cta] else 'está repetida en Alegra con el mismo código'
                raise FacturacionError(f'{t.get("identificacion")}: la cuenta {cta} {motivo}; elige otra cuenta de anticipos para el cruce.')

    idents = [str(t.get('identificacion') or '').strip() for t in titulares]
    if len(set(idents)) != len(idents):
        raise FacturacionError('Hay titulares repetidos en la factura.')
    # La revisión de duplicados y la creación van bajo un bloqueo de la conciliación: dos pestañas o un
    # reintento del navegador no pueden pasar la revisión a la vez y crear dos grupos (dos facturas DIAN).
    with transaction.atomic():
        Conciliacion.objects.select_for_update().filter(pk=conciliacion.pk).first()
        facturas = _crear_registros(conciliacion, datos, user, tipo, fecha, titulares, idents, empresa, costo, vencimiento)
    if tipo == FacturaConciliacion.TIPO_INFORMATIVA:
        con_venta = [f for f in facturas if f.valor_venta > 0]  # solo intereses no factura el inmueble
        if con_venta:
            marcar_escritura(con_venta[0], getattr(user, 'username', ''))
    # Las de Alegra quedan pendientes: la pantalla envía cada una en su propia petición (factura, costo y cruce
    # por separado), para que ninguna petición dependa de varias llamadas largas a Alegra.
    return facturas


def recaudo_contado_hasta(conciliacion, proyecto, negocio_ref):
    """Hasta qué fecha está contado lo recaudado de ese negocio en la conciliación: el corte, o más allá si alguien lo
    volvió a leer después."""
    hasta = conciliacion.recaudos_releidos.filter(proyecto=proyecto, negocio_ref=negocio_ref).values_list('hasta', flat=True).first()
    return max(conciliacion.fecha_corte, hasta) if hasta else conciliacion.fecha_corte


def _crear_registros(conciliacion, datos, user, tipo, fecha, titulares, idents, empresa, costo, vencimiento=None):
    previas = list(FacturaConciliacion.objects.filter(
        proyecto=datos.get('proyecto') or '', negocio_ref=datos.get('negocio_ref') or '', identificacion__in=idents,
    ).exclude(estado=FacturaConciliacion.ESTADO_ANULADA).order_by('id'))
    sin_terminar = [p for p in previas if p.estado in (FacturaConciliacion.ESTADO_PENDIENTE, FacturaConciliacion.ESTADO_ERROR)]
    if sin_terminar:
        raise FacturacionError(
            'Ya hay facturas de este negocio que no terminaron de crearse (' +
            ', '.join(f'{p.identificacion} #{p.pk}' for p in sin_terminar) +
            '). Reintenta esas desde el historial o anula su registro; no se crea otra para no duplicar.')
    if previas and not datos.get('confirmar_duplicado'):
        raise RequiereConfirmacion(
            'Este negocio ya tiene ' + str(len(previas)) + ' factura(s) para estos titulares: ' +
            ', '.join(f'{p.identificacion} {p.numero or "#" + str(p.pk)} por ${p.total:,.0f} ({p.get_estado_display().lower()})' for p in previas) +
            '. ¿Registrar otra de todos modos?')

    grupo = str(uuid.uuid4())
    hasta = (recaudo_contado_hasta(conciliacion, datos.get('proyecto') or '', datos.get('negocio_ref') or '')
             if tipo == FacturaConciliacion.TIPO_ALEGRA else None)
    creadas = []
    for t in titulares:
        try:
            venta = Decimal(str(t.get('valor_venta') or 0)).quantize(CENT)
            intereses = Decimal(str(t.get('valor_intereses') or 0)).quantize(CENT)
            previos = Decimal(str(t.get('intereses_previos') or 0)).quantize(CENT)
        except Exception:
            raise FacturacionError(f'{t.get("identificacion")}: valores inválidos.')
        total = venta + intereses
        if venta < 0 or intereses < 0 or previos < 0:
            raise FacturacionError(f'{t.get("identificacion")}: los valores no pueden ser negativos.')
        if total <= 0:
            raise FacturacionError(f'{t.get("identificacion")}: el valor a facturar debe ser mayor que cero.')
        if tipo == FacturaConciliacion.TIPO_INFORMATIVA and not (t.get('numero') or '').strip():
            raise FacturacionError(f'{t.get("identificacion")}: indica el número de la factura emitida.')
        cruce_cuenta = (t.get('cruce_cuenta') or '').strip()
        # Sin cuenta de anticipos no hay cruce; en informativas también puede venir ya cruzado en contabilidad.
        ya_cruzado = not cruce_cuenta or (bool(t.get('ya_cruzado')) and tipo == FacturaConciliacion.TIPO_INFORMATIVA)
        # Cruzar menos que la factura la deja con saldo por cobrar. Solo si se crea en Alegra: una informativa se
        # emitió por fuera y su saldo se lleva allá.
        cruce_valor = None
        if tipo == FacturaConciliacion.TIPO_ALEGRA and cruce_cuenta and t.get('valor_cruce') not in (None, ''):
            try:
                cruce_valor = Decimal(str(t['valor_cruce'])).quantize(CENT)
            except Exception:
                raise FacturacionError(f'{t.get("identificacion")}: el valor que se cruza del anticipo no es válido.')
            if not 0 <= cruce_valor <= total:
                raise FacturacionError(f'{t.get("identificacion")}: del anticipo se cruza entre 0 y el total de la factura (${total:,.0f}).')
            if cruce_valor == total:
                cruce_valor = None
            elif cruce_valor == 0:
                ya_cruzado = True  # no hay anticipo que cruzar: la factura queda toda por cobrar
        creadas.append(FacturaConciliacion(
            conciliacion=conciliacion, grupo=grupo, tipo=tipo, empresa=empresa, proyecto=datos.get('proyecto') or '',
            negocio_ref=datos.get('negocio_ref') or '', identificacion=t['identificacion'], nombre=t.get('nombre') or '',
            concepto=datos.get('concepto') or 'venta_intereses', fecha=fecha, numero=(t.get('numero') or '').strip(),
            valor_venta=venta, valor_intereses=intereses, total=total, intereses_previos=previos,
            cruce_cuenta=cruce_cuenta, cruce_cuenta_nombre=(t.get('cruce_cuenta_nombre') or '') if cruce_cuenta else '',
            cruce_estado=FacturaConciliacion.CRUCE_NO_APLICA if ya_cruzado else FacturaConciliacion.CRUCE_PENDIENTE,
            estado=FacturaConciliacion.ESTADO_REGISTRADA if tipo == FacturaConciliacion.TIPO_INFORMATIVA else FacturaConciliacion.ESTADO_PENDIENTE,
            cruce_valor=cruce_valor, recaudo_hasta=hasta, vencimiento=vencimiento,
            nota=(datos.get('nota') or '')[:2000], created_by=user,
        ))
    if creadas and costo > 0:
        # El costo del inmueble es del negocio, no de un titular: se reparte en partes iguales entre las facturas
        # del grupo, igual que el valor de la venta. Cada una registra su asiento a nombre de la empresa, así el
        # costo no queda cargado a un solo propietario. La suma de las partes es el costo completo.
        for creada, parte in zip(creadas, partes_iguales(costo, len(creadas))):
            creada.costo = parte
            creada.costo_estado = (FacturaConciliacion.CRUCE_PENDIENTE if parte > 0
                                   else FacturaConciliacion.CRUCE_NO_APLICA)
    FacturaConciliacion.objects.bulk_create(creadas)
    return list(FacturaConciliacion.objects.filter(grupo=grupo).order_by('id'))


# ---------------------------------------------------------------------------
# Alegra
# ---------------------------------------------------------------------------

def _client(empresa):
    from alegra_integration.client import AlegraMCPClient
    return AlegraMCPClient(empresa, timeout=90)


def _contacto(empresa, identificacion):
    from alegra_integration.exceptions import AlegraConfigurationError
    from alegra_integration.mapping import MappingResolver
    from conciliacion_terceros.engine import alias_identificaciones, equivalencias
    # Si el contacto se corrigió en Alegra después de registrar el movimiento, allá ya está con el Id nuevo.
    identificacion = alias_identificaciones()[0].get((str(empresa.pk), identificacion), identificacion)
    # Y si en contabilidad va con otro Id (Alegra no admite letras), el contacto está con ese.
    identificacion = equivalencias()[1].get(identificacion, identificacion)
    try:
        return str(MappingResolver(empresa).contact_for_cliente(identificacion))
    except AlegraConfigurationError as exc:
        raise SinContactoAlegra(empresa, identificacion, f'{identificacion} no tiene contacto en Alegra ({empresa.nombre}): {exc}')


class SinContactoAlegra(FacturacionError):
    """El tercero existe en Alegra pero no está enlazado (o no existe): la pantalla ofrece enlazarlo por su id."""
    def __init__(self, empresa, identificacion, mensaje):
        super().__init__(mensaje)
        self.falta_contacto = {'empresa': str(empresa.pk), 'empresa_nombre': empresa.nombre, 'identificacion': identificacion}


def payload_factura(f, config, contacto_id):
    items = []
    tax = [{'id': int(config.impuesto_id)}] if config.impuesto_id else []

    def linea(item_id, valor, descripcion):
        d = {'id': int(item_id), 'price': float(valor), 'quantity': 1, 'description': descripcion[:500]}
        if tax:
            d['tax'] = tax
        return d

    ref = f'{f.proyecto} {f.negocio_ref}'
    # Una factura que queda con saldo es a crédito, diga lo que diga la configuración del proyecto.
    forma_pago = 'CREDIT' if f.es_parcial else (config.forma_pago or 'CREDIT')
    if f.valor_venta > 0:
        items.append(linea(config.item_venta_id, f.valor_venta, f'Venta inmueble {ref}'))
    if f.valor_intereses > 0:
        items.append(linea(config.item_intereses_id, f.valor_intereses, f'Intereses de financiación {ref}'))
    payload = {
        'date': f.fecha.isoformat(),
        'dueDate': (f.vencimiento or f.fecha + datetime.timedelta(days=config.dias_vencimiento or 0)).isoformat(),
        'client': {'id': int(contacto_id)},
        'items': items,
        'numberTemplate': {'id': int(config.numeracion_id)},
        'paymentForm': forma_pago,
        'observations': f'Conciliación de terceros · {ref} · FC-{f.pk}'[:500],
    }
    if forma_pago == 'CASH':
        payload['paymentMethod'] = 'INSTRUMENT_NOT_DEFINED'
    if config.centro_costo_id:
        payload['costCenter'] = {'id': int(config.centro_costo_id)}
    if config.emision == ConfigFacturacion.EMISION_EMITIR:
        payload['status'] = 'open'
        payload['stamp'] = {'generateStamp': True}
    else:
        payload['status'] = 'draft'
    return payload


def _numero(resp):
    nt = (resp or {}).get('numberTemplate') or {}
    return nt.get('fullNumber') or f"{nt.get('prefix') or ''}{nt.get('number') or ''}" or str((resp or {}).get('id') or '')


# ---------------------------------------------------------------------------
# Protección contra duplicados
#
# Cada paso (factura, costo, cruce) es independiente y se puede reintentar solo. Antes de crear algo en Alegra:
#   1. Se toma un bloqueo del paso en la base (dos clics, dos pestañas o dos personas no envían a la vez).
#   2. Se busca en Alegra si el documento ya existe (factura con «FC-<id>» en observaciones; journal con la
#      referencia exacta). Si existe uno se enlaza sin crear otro; si hay varios se detiene para revisión manual;
#      si no se puede consultar Alegra, no se envía.
#   3. Si el envío falla sin respuesta clara (timeout, 5xx) se vuelve a buscar: si quedó creado, se enlaza.
# ---------------------------------------------------------------------------

BLOQUEO_MINUTOS = 10
ESTADOS_ALEGRA_EMITIDA = ('open', 'closed')


@contextmanager
def _bloqueo(f, paso):
    ahora = timezone.now()
    libre = Q(paso_en_curso='') | Q(paso_en_curso_desde__lt=ahora - datetime.timedelta(minutes=BLOQUEO_MINUTOS))
    if not FacturaConciliacion.objects.filter(libre, pk=f.pk).update(paso_en_curso=paso, paso_en_curso_desde=ahora):
        raise FacturacionError('Este paso ya se está enviando a Alegra (otra pestaña u otra persona). '
                               'Espera un momento y recarga la página antes de volver a intentarlo.')
    try:
        f.refresh_from_db()  # estado fresco: otro proceso pudo completarlo
        yield
    finally:
        FacturaConciliacion.objects.filter(pk=f.pk, paso_en_curso=paso).update(paso_en_curso='', paso_en_curso_desde=None)
        f.paso_en_curso, f.paso_en_curso_desde = '', None


def _lista(resp):
    data = resp.get('data') if isinstance(resp, dict) and 'data' in resp else resp
    return data if isinstance(data, list) else []


def _token_factura(pk):
    return re.compile(r'(?<![\w-])FC-%d(?!\d)' % pk)


def _buscar_facturas_alegra(f, contacto_id):
    """Facturas del cliente en esa fecha cuyas observaciones traen «FC-<id>» (las que creó este registro)."""
    client, token, hallados, start = _client(f.empresa), _token_factura(f.pk), [], 0
    for _ in range(10):
        data = _lista(client.rest('GET', f'/invoices?start={start}&limit=30&client_id={contacto_id}&date={f.fecha.isoformat()}'))
        hallados += [i for i in data if isinstance(i, dict) and token.search(i.get('observations') or '')]
        if len(data) < 30:
            return hallados
        start += 30
    raise FacturacionError('El cliente tiene demasiadas facturas en esa fecha para verificar duplicados; revisa en Alegra.')


def _ya_enlazada(campo, alegra_id, f):
    """Otro registro vigente ya apunta a ese documento de Alegra. Un registro anulado no cuenta: para anularlo se
    verificó que su factura ya no estaba en Alegra, y al eliminar un borrador allá el id puede quedar libre y reusarse."""
    return bool(alegra_id) and FacturaConciliacion.objects.filter(empresa_id=f.empresa_id, **{campo: str(alegra_id)}) \
        .exclude(pk=f.pk).exclude(estado=FacturaConciliacion.ESTADO_ANULADA).exists()


def _journal_idempotente(f, referencia, construir_payload):
    return journal_idempotente(f.empresa, referencia, construir_payload)


ESTADOS_JOURNAL_ANULADO = ('void', 'voided', 'annulled', 'cancelled', 'canceled')


def journal_idempotente(empresa, referencia, construir_payload):
    """Devuelve (journal, ya_existia). Nunca crea un segundo journal con la misma referencia.
    Solo devuelve un journal válido: con id y no anulado; si no, lanza FacturacionError."""
    journal, ya = _journal_idempotente_crudo(empresa, referencia, construir_payload)
    jid = str(journal.get('id') or '') if isinstance(journal, dict) else ''
    if not jid:
        raise FacturacionError(f'Alegra no devolvió el journal «{referencia}»; no quedó registrado. Respuesta: {journal}'[:1000])
    if str(journal.get('status') or '').lower() in ESTADOS_JOURNAL_ANULADO:
        raise FacturacionError(f'En Alegra existe el journal {jid} con la referencia «{referencia}», pero está anulado. '
                               'Elimínalo en Alegra para volver a registrarlo.')
    return journal, ya


def _journal_idempotente_crudo(empresa, referencia, construir_payload):
    from alegra_integration.journal_reconcile import _journal_reference, list_journals_by_reference

    client = _client(empresa)

    def buscar():
        return [j for j in list_journals_by_reference(client, referencia) if _journal_reference(j) == referencia]

    try:
        hallados = buscar()
    except Exception as exc:
        raise FacturacionError(f'No se pudo verificar en Alegra si el journal «{referencia}» ya existe ({exc}); '
                               'no se envió nada. Intenta de nuevo en un momento.')
    if len(hallados) > 1:
        raise FacturacionError(f'En Alegra hay {len(hallados)} journals con la referencia «{referencia}». '
                               'Elimina los sobrantes en Alegra y vuelve a intentar.')
    if hallados:
        return hallados[0], True
    payload = construir_payload()
    try:
        return client.rest('POST', '/journals', json_payload=payload), False
    except Exception:
        try:
            hallados = buscar()
        except Exception:
            hallados = []
        if len(hallados) == 1:
            return hallados[0], True
        raise


def _aplicar_factura_alegra(f, inv, reconciliada=False):
    status = (inv or {}).get('status')
    if status == 'voided':
        raise FacturacionError(f'La factura {_numero(inv)} está anulada en Alegra.')
    f.alegra_invoice_id = str(inv.get('id') or '')
    f.numero = _numero(inv) or f.numero
    f.estado = FacturaConciliacion.ESTADO_EMITIDA if status in ESTADOS_ALEGRA_EMITIDA else FacturaConciliacion.ESTADO_BORRADOR
    f.respuesta = dict(f.respuesta or {}, factura=inv, **({'factura_reconciliada': True} if reconciliada else {}))
    f.error = ''


def _encadenar(f, config, usuario):
    """Tras la factura emitida: marca la escrituración (local). El costo y el cruce van cada uno en su propia
    petición (la pantalla los encadena), para no juntar varias llamadas largas a Alegra en un solo request."""
    if f.estado == FacturaConciliacion.ESTADO_EMITIDA:
        marcar_escritura(f, usuario)
        if f.cruce_estado != FacturaConciliacion.CRUCE_PENDIENTE:
            _anotar_abonos(f)
    return f


def _anotar_abonos(f):
    """Los recibos que ya entraron después del recaudo con el que se facturó: quedan listos para abonarse."""
    if f.es_parcial:
        from conciliacion_terceros import abonos
        abonos.detectar_seguro(f)


def siguiente_paso(f, cfg_emp=None):
    """Lo que le falta a una factura, en orden: 'enviar', 'costo', 'cruzar', 'abonar', 'autorrenta' o '' si no falta nada
    (o si lo que sigue depende de una acción del usuario, como emitir un borrador). Una informativa no tiene pasos:
    se emitió por fuera y aquí solo queda registrada."""
    if f.estado == FacturaConciliacion.ESTADO_ANULADA:
        return ''

    def autorrenta():
        return 'autorrenta' if not f.error_autorrenta and autorrenta_pendiente(f, cfg_emp) > 0 else ''

    if f.tipo != FacturaConciliacion.TIPO_ALEGRA:
        return ''
    if f.estado in (FacturaConciliacion.ESTADO_PENDIENTE, FacturaConciliacion.ESTADO_ERROR) and not f.error:
        return 'enviar'
    if f.estado != FacturaConciliacion.ESTADO_EMITIDA:
        return ''
    if f.costo_estado == FacturaConciliacion.CRUCE_PENDIENTE and f.costo > 0 and not f.error_costo:
        return 'costo'
    if f.cruce_estado == FacturaConciliacion.CRUCE_PENDIENTE and f.cruce_cuenta and not f.error_cruce:
        return 'cruzar'
    if f.es_parcial and f.cruce_estado != FacturaConciliacion.CRUCE_PENDIENTE \
            and any(a.estado == a.ESTADO_PENDIENTE and not a.error for a in f.abonos.all()):
        return 'abonar'
    return autorrenta()


def crear_en_alegra(f, config, user=None):
    """Paso 1: la factura. Si ya existe en Alegra (por un intento anterior) se enlaza en vez de crear otra."""
    usuario = getattr(user, 'username', '') or getattr(f.created_by, 'username', '')
    with _bloqueo(f, 'factura'):
        if f.alegra_invoice_id and f.estado in (FacturaConciliacion.ESTADO_BORRADOR, FacturaConciliacion.ESTADO_EMITIDA):
            pass  # otro proceso ya la creó
        else:
            try:
                contacto = _contacto(f.empresa, f.identificacion)
                try:
                    existentes = _buscar_facturas_alegra(f, contacto)
                except FacturacionError:
                    raise
                except Exception as exc:
                    raise FacturacionError(f'No se pudo verificar en Alegra si la factura ya existe ({exc}); no se envió nada.')
                if len(existentes) > 1:
                    raise FacturacionError(f'En Alegra hay {len(existentes)} facturas con «FC-{f.pk}» en observaciones: '
                                           'anula las sobrantes en Alegra y vuelve a intentar.')
                if existentes:
                    _aplicar_factura_alegra(f, existentes[0], reconciliada=True)
                else:
                    payload = payload_factura(f, config, contacto)
                    try:
                        inv = _client(f.empresa).rest('POST', '/invoices', json_payload=payload)
                        reconciliada = False
                    except Exception:
                        try:
                            existentes = _buscar_facturas_alegra(f, contacto)
                        except Exception:
                            existentes = []
                        if len(existentes) != 1:
                            raise
                        inv, reconciliada = existentes[0], True
                    _aplicar_factura_alegra(f, inv, reconciliada)
                if _ya_enlazada('alegra_invoice_id', f.alegra_invoice_id, f):
                    raise FacturacionError(f'La factura {f.numero} de Alegra ya está enlazada a otro registro.')
                f.save()
            except Exception as exc:
                f.estado = FacturaConciliacion.ESTADO_ERROR
                f.error = (f'{exc} Al reintentar, el sistema busca primero en Alegra la factura «FC-{f.pk}» para no duplicarla.')[:4000]
                f.save()
                return f
    return _encadenar(f, config, usuario)


def emitir(f):
    """Emite (DIAN) una factura que quedó en borrador. Si ya está emitida en Alegra, solo se actualiza aquí."""
    if f.estado != FacturaConciliacion.ESTADO_BORRADOR or not f.alegra_invoice_id:
        raise FacturacionError('Solo se puede emitir una factura en borrador de Alegra.')
    with _bloqueo(f, 'factura'):
        if f.estado != FacturaConciliacion.ESTADO_BORRADOR:
            return f
        client = _client(f.empresa)
        inv = client.rest('GET', f'/invoices/{f.alegra_invoice_id}')
        if (inv or {}).get('status') == 'draft':
            resp = client.rest('POST', '/invoices/stamp', json_payload={'ids': [f.alegra_invoice_id]})
            filas = resp if isinstance(resp, list) else (resp.get('data') or resp.get('results') or [resp]) if isinstance(resp, dict) else []
            ok = any(str(r.get('id')) == f.alegra_invoice_id and r.get('success') for r in filas if isinstance(r, dict))
            f.respuesta = dict(f.respuesta or {}, emision=resp)
            inv = client.rest('GET', f'/invoices/{f.alegra_invoice_id}')
            if not ok and (inv or {}).get('status') not in ESTADOS_ALEGRA_EMITIDA:
                f.error = f'Alegra no emitió la factura: {resp}'[:4000]
                f.save(update_fields=['respuesta', 'error'])
                raise FacturacionError(f.error)
        _aplicar_factura_alegra(f, inv)
        f.save()
    config = config_de(f.proyecto)
    if config:
        _encadenar(f, config, getattr(f.created_by, 'username', ''))
    return f


def _parte_costo(f):
    """«parte N de M» cuando el costo del negocio se repartió entre varios titulares (vacío si es uno solo).
    Va en la descripción para que dos asientos del mismo inmueble no parezcan un cobro doble."""
    if not f.grupo:
        return ''
    con_costo = [pk for pk, c in FacturaConciliacion.objects.filter(grupo=f.grupo).order_by('id')
                 .values_list('pk', 'costo') if c and c > 0]
    if len(con_costo) < 2 or f.pk not in con_costo:
        return ''
    return f' · parte {con_costo.index(f.pk) + 1} de {len(con_costo)}'


def puede_poner_costo(f):
    """Una factura de venta hecha en Alegra a la que todavía se le puede poner o cambiar el costo. Si ya se intentó
    registrar y falló no se cambia: el asiento pudo quedar en Alegra con el valor anterior."""
    return (f.tipo == FacturaConciliacion.TIPO_ALEGRA and f.vigente and f.valor_venta > 0
            and f.costo_estado != FacturaConciliacion.CRUCE_REGISTRADO and not f.error_costo and not f.alegra_costo_journal_id)


def facturas_para_costo(f):
    """Las facturas entre las que se reparte el costo: las del mismo registro (una por titular) si a ninguna se le ha
    registrado; si no, solo esta."""
    grupo = [x for x in FacturaConciliacion.objects.select_related('empresa').filter(grupo=f.grupo).order_by('id')
             if x.vigente and x.valor_venta > 0] if f.grupo else []
    return grupo if any(x.pk == f.pk for x in grupo) and all(puede_poner_costo(x) for x in grupo) else [f]


def _config_costo(f):
    config = config_de(f.proyecto)
    if not config or not config.cuenta_costo_id or not config.cuenta_inventario_id:
        raise FacturacionError(f'Falta configurar la cuenta de costo o la de inventario de {f.proyecto} en Facturación.')
    return config


def costo_previa(f):
    """Lo que se muestra antes de ponerle el costo a una factura: cuentas, sugerido y entre cuáles se reparte."""
    if not puede_poner_costo(f):
        raise FacturacionError('A esta factura ya no se le puede cambiar el costo.')
    config = _config_costo(f)
    try:
        sugerido = costo_sugerido(f.proyecto, f.negocio_ref)
    except Exception:
        sugerido = {'inmueble': '', 'area': '0', 'costo_m2': '0', 'sugerido': '0'}
    fs = facturas_para_costo(f)
    otras = [x for x in FacturaConciliacion.objects.filter(proyecto=f.proyecto, negocio_ref=f.negocio_ref, costo__gt=0)
             .exclude(pk__in=[x.pk for x in fs]) if x.vigente]
    return {
        **sugerido, 'proyecto': f.proyecto, 'negocio_ref': f.negocio_ref, 'empresa': f.empresa.nombre,
        'fecha': f.fecha.isoformat(), 'actual': str(sum((x.costo for x in fs), Decimal(0))),
        'cuentas': [f'{config.cuenta_costo_codigo} {config.cuenta_costo_nombre}'.strip(),
                    f'{config.cuenta_inventario_codigo} {config.cuenta_inventario_nombre}'.strip()],
        'facturas': [{'id': x.pk, 'numero': x.numero or f'#{x.pk}', 'nombre': x.nombre,
                      'emitida': x.estado == FacturaConciliacion.ESTADO_EMITIDA} for x in fs],
        'ya_con_costo': [{'numero': x.numero or f'#{x.pk}', 'costo': str(x.costo)} for x in otras],
    }


def poner_costo(f, valor):
    """Le pone el costo del inmueble a una factura que quedó sin él, repartido entre las de sus titulares. Solo lo deja
    pendiente: el asiento lo manda `registrar_costo`, una factura por petición."""
    try:
        valor = Decimal(str(valor)).quantize(CENT)
    except Exception:
        raise FacturacionError('El costo del inmueble no es válido.')
    if not valor.is_finite() or valor <= 0:
        raise FacturacionError('Escribe el costo del inmueble.')
    _config_costo(f)
    with transaction.atomic():
        fs = facturas_para_costo(f)
        # Bloqueadas y releídas: otra pestaña pudo estar registrando este mismo costo.
        fs = list(FacturaConciliacion.objects.select_for_update().filter(pk__in=[x.pk for x in fs]).order_by('id'))
        if not all(puede_poner_costo(x) and x.paso_en_curso != 'costo' for x in fs):
            raise FacturacionError('El costo de esta factura ya se registró o se está enviando. Recarga la página.')
        for x, parte in zip(fs, partes_iguales(valor, len(fs))):
            x.costo = parte
            x.costo_estado = FacturaConciliacion.CRUCE_PENDIENTE if parte > 0 else FacturaConciliacion.CRUCE_NO_APLICA
            x.save(update_fields=['costo', 'costo_estado'])
    return fs


def registrar_costo(f, config):
    """Paso 2: journal de costo de venta (débito costo 6, crédito inventario 15), a nombre de la empresa.
    Con varios titulares el costo del negocio va repartido en partes iguales: una por factura."""
    if f.costo_estado != FacturaConciliacion.CRUCE_PENDIENTE or f.costo <= 0:
        return f
    if f.estado != FacturaConciliacion.ESTADO_EMITIDA:
        raise FacturacionError('El costo se registra cuando la factura está emitida.')
    with _bloqueo(f, 'costo'):
        if f.costo_estado != FacturaConciliacion.CRUCE_PENDIENTE:
            return f
        referencia = f'COSTO-FC-{f.pk}'

        def construir():
            from alegra_integration.mapping import MappingResolver
            try:
                empresa_contacto = {'client': {'id': int(MappingResolver(f.empresa).contact_for_empresa(f.empresa.pk))}}
            except Exception:
                empresa_contacto = {}
            cc = {'costCenter': {'id': int(config.centro_costo_id)}} if config.centro_costo_id else {}
            desc = f'Costo de venta {f.proyecto} {f.negocio_ref} · factura {f.numero}{_parte_costo(f)}'
            payload = {
                'date': f.fecha.isoformat(),
                'observations': f'{desc} · FC-{f.pk}'[:500],
                'reference': referencia,
                'entries': [
                    dict({'id': int(config.cuenta_costo_id), 'debit': float(f.costo), 'credit': 0, 'description': desc[:255]}, **empresa_contacto, **cc),
                    dict({'id': int(config.cuenta_inventario_id), 'debit': 0, 'credit': float(f.costo), 'description': desc[:255]}, **empresa_contacto, **cc),
                ],
            }
            if config.numeracion_journal_id:
                payload['numberTemplate'] = str(config.numeracion_journal_id)  # mismo contrato que caja (_journal_payload)
            return payload

        try:
            resp, ya = _journal_idempotente(f, referencia, construir)
            f.alegra_costo_journal_id = str(resp.get('id') or '')
            f.costo_estado = FacturaConciliacion.CRUCE_REGISTRADO
            f.respuesta = dict(f.respuesta or {}, costo=resp, **({'costo_reconciliado': True} if ya else {}))
            f.error_costo = ''
        except Exception as exc:
            f.error_costo = (f'{exc} Al reintentar, el sistema busca primero en Alegra el journal «{referencia}».')[:4000]
        f.save()
    return f


def cruzar(f, config):
    """Paso 3: RC. Débito a la cuenta de anticipos del tercero, crédito a la CxC asociado a la factura."""
    if f.cruce_estado != FacturaConciliacion.CRUCE_PENDIENTE:
        return f
    if f.tipo != FacturaConciliacion.TIPO_ALEGRA or f.estado != FacturaConciliacion.ESTADO_EMITIDA:
        raise FacturacionError('El cruce por journal se hace sobre una factura emitida en Alegra.')
    with _bloqueo(f, 'cruce'):
        if f.cruce_estado != FacturaConciliacion.CRUCE_PENDIENTE:
            return f
        referencia = f'CRUCE-FC-{f.pk}'

        def construir():
            # El cruce acredita la CxC por lo que había de anticipo. Si la factura en Alegra vale otra cosa que el registro
            # (p. ej. con impuesto), quedaría un saldo que nadie dejó a propósito: no se envía y queda el error para revisarlo.
            total_alegra = ((f.respuesta or {}).get('factura') or {}).get('total')
            try:
                total_alegra = Decimal(str(total_alegra)) if total_alegra not in (None, '') else None
            except Exception:
                total_alegra = None
            if total_alegra is not None and abs(total_alegra - f.total) > 1:
                raise FacturacionError(
                    f'La factura en Alegra vale ${total_alegra:,.0f} y el registro ${f.total:,.0f} (¿impuesto en la factura?). '
                    'No se envió el cruce: dejaría un saldo abierto en la cuenta por cobrar. Revisa el impuesto configurado del proyecto.')
            halladas = [c for c in cuentas_alegra(f.empresa) if f.cruce_cuenta and c['codigo'] == f.cruce_cuenta]
            if len(halladas) != 1:
                raise FacturacionError(f'La cuenta de anticipos {f.cruce_cuenta or "(vacía)"} '
                                       + ('no existe en Alegra como cuenta de movimiento.' if not halladas else 'está repetida en Alegra con el mismo código.'))
            contacto = {'id': int(_contacto(f.empresa, f.identificacion))}
            cc = {'costCenter': {'id': int(config.centro_costo_id)}} if config.centro_costo_id else {}
            payload = {
                'date': f.fecha.isoformat(),
                'observations': f'Cruce anticipo factura {f.numero} · {f.proyecto} {f.negocio_ref} · FC-{f.pk}'[:500],
                'reference': referencia,
                'entries': [
                    dict({'id': int(halladas[0]['id']), 'debit': float(f.valor_cruce), 'credit': 0, 'client': contacto,
                          'description': f'Cruce anticipo {f.proyecto} {f.negocio_ref}'}, **cc),
                    dict({'id': int(config.cuenta_cxc_id), 'debit': 0, 'credit': float(f.valor_cruce), 'client': contacto,
                          'description': f'Factura {f.numero}',
                          'associatedDocument': {'idResource': int(f.alegra_invoice_id), 'resourceType': 'invoice'}}, **cc),
                ],
            }
            if config.numeracion_journal_id:
                payload['numberTemplate'] = str(config.numeracion_journal_id)  # mismo contrato que caja (_journal_payload)
            return payload

        try:
            resp, ya = _journal_idempotente(f, referencia, construir)
            f.alegra_journal_id = str(resp.get('id') or '')
            f.cruce_estado = FacturaConciliacion.CRUCE_REGISTRADO
            f.cruce_registrado_en = timezone.now()
            f.respuesta = dict(f.respuesta or {}, cruce=resp, **({'cruce_reconciliado': True} if ya else {}))
            f.error_cruce = ''
        except Exception as exc:
            f.error_cruce = (f'{exc} Al reintentar, el sistema busca primero en Alegra el journal «{referencia}».')[:4000]
        f.save()
    if f.cruce_estado == FacturaConciliacion.CRUCE_REGISTRADO:
        _anotar_abonos(f)
    return f


def autorrenta_previa(f, cfg_emp=None, fecha=None):
    """Cómo quedaría el asiento de autorretención de esta factura, sin enviar nada: las dos partidas con su cuenta
    y su valor, la base, la tarifa y la fecha. Es lo que se le muestra a quien va a registrarlo."""
    cfg_emp = cfg_emp if cfg_emp is not None else config_empresa(f.empresa_id)
    valor = autorrenta_pendiente(f, cfg_emp)
    tarifa = cfg_emp.autorrenta_tarifa if cfg_emp else Decimal(0)
    fecha = fecha or timezone.localdate()
    desc = (f'Autorretención de renta {tarifa}% · {f.proyecto} {f.negocio_ref} · factura '
            f'{f.numero or "#" + str(f.pk)}')
    avisos = []
    if not (cfg_emp and cfg_emp.autorrenta_activa):
        avisos.append(f'{f.empresa.nombre} no tiene lista la autorretención: '
                      + ', '.join(cfg_emp.autorrenta_faltantes() if cfg_emp else ['tarifa', 'cuentas']) + '.')
    if not autorrenta_aplica(f):
        avisos.append('Solo llevan asiento las facturas emitidas en Alegra desde aquí.')
    if f.autorrenta_estado == FacturaConciliacion.CRUCE_REGISTRADO:
        avisos.append(f'Ya tiene su asiento registrado (${f.autorrenta:,.0f}).')
    return {
        'id': f.pk, 'numero': f.numero or f'#{f.pk}', 'identificacion': f.identificacion, 'nombre': f.nombre,
        'proyecto': f.proyecto, 'negocio_ref': f.negocio_ref, 'empresa': f.empresa.nombre,
        'base': str(f.total), 'tarifa': str(tarifa), 'valor': str(valor), 'fecha': fecha.isoformat(),
        'fecha_factura': f.fecha.isoformat(), 'referencia': f'AUTORRENTA-FC-{f.pk}', 'descripcion': desc,
        'partidas': [
            {'cuenta': cfg_emp.autorrenta_cuenta_anticipo_codigo if cfg_emp else '',
             'nombre': cfg_emp.autorrenta_cuenta_anticipo_nombre if cfg_emp else '',
             'debito': str(valor), 'credito': '0'},
            {'cuenta': cfg_emp.autorrenta_cuenta_pasivo_codigo if cfg_emp else '',
             'nombre': cfg_emp.autorrenta_cuenta_pasivo_nombre if cfg_emp else '',
             'debito': '0', 'credito': str(valor)},
        ],
        'avisos': avisos,
        'puede': not avisos and valor > 0,
    }


def registrar_autorrenta(f, cfg_emp=None, fecha=None):
    """Paso 4: asiento de autorretención de renta (débito al anticipo de renta, crédito a autorretenciones por
    pagar), los dos a nombre de la empresa, igual que el costo. La base es el total facturado y la tarifa la de la
    empresa. Lleva la fecha en que se registra, no la de la factura, para no mover meses ya declarados: por eso una
    factura de hace meses se puede registrar hoy sin tocar su periodo."""
    cfg_emp = cfg_emp if cfg_emp is not None else config_empresa(f.empresa_id)
    if not (cfg_emp and cfg_emp.autorrenta_activa):
        faltan = cfg_emp.autorrenta_faltantes() if cfg_emp else ['tarifa', 'cuentas']
        raise FacturacionError(f'{f.empresa.nombre} no tiene lista la autorretención: falta {", ".join(faltan)}. '
                               'Se configura una vez por empresa en la pantalla de facturación.')
    if not autorrenta_aplica(f):
        raise FacturacionError('La autorretención se registra sobre una factura emitida en Alegra desde aquí. '
                               'La de una factura informativa se liquida donde se emitió.')
    if f.autorrenta_estado != FacturaConciliacion.CRUCE_PENDIENTE:
        return f
    valor = autorrenta_valor(f.total, cfg_emp.autorrenta_tarifa)
    if valor <= 0:
        raise FacturacionError(f'La autorretención de esta factura da ${valor:,.0f}: revisa la tarifa '
                               f'({cfg_emp.autorrenta_tarifa}%) y el valor facturado.')
    fecha = fecha or timezone.localdate()
    tarifa = cfg_emp.autorrenta_tarifa
    with _bloqueo(f, 'autorrenta'):
        f.refresh_from_db()
        if f.autorrenta_estado != FacturaConciliacion.CRUCE_PENDIENTE:
            return f
        referencia = f'AUTORRENTA-FC-{f.pk}'
        config = config_de(f.proyecto)

        def construir():
            from alegra_integration.mapping import MappingResolver
            try:
                empresa_contacto = {'client': {'id': int(MappingResolver(f.empresa).contact_for_empresa(f.empresa.pk))}}
            except Exception:
                empresa_contacto = {}
            cc = {'costCenter': {'id': int(config.centro_costo_id)}} if config and config.centro_costo_id else {}
            desc = (f'Autorretención de renta {tarifa}% · {f.proyecto} {f.negocio_ref} · factura '
                    f'{f.numero or "#" + str(f.pk)}')
            payload = {
                'date': fecha.isoformat(),
                'observations': f'{desc} · base ${f.total:,.0f} · FC-{f.pk}'[:500],
                'reference': referencia,
                'entries': [
                    dict({'id': int(cfg_emp.autorrenta_cuenta_anticipo_id), 'debit': float(valor), 'credit': 0,
                          'description': desc[:255]}, **empresa_contacto, **cc),
                    dict({'id': int(cfg_emp.autorrenta_cuenta_pasivo_id), 'debit': 0, 'credit': float(valor),
                          'description': desc[:255]}, **empresa_contacto, **cc),
                ],
            }
            numeracion = (config.numeracion_journal_id if config else '') or cfg_emp.numeracion_journal_id
            if numeracion:
                payload['numberTemplate'] = str(numeracion)  # mismo contrato que caja (_journal_payload)
            return payload

        try:
            resp, ya = _journal_idempotente(f, referencia, construir)
            f.alegra_autorrenta_journal_id = str(resp.get('id') or '')
            f.autorrenta = valor
            f.autorrenta_tarifa = tarifa
            f.autorrenta_fecha = fecha
            f.autorrenta_estado = FacturaConciliacion.CRUCE_REGISTRADO
            f.respuesta = dict(f.respuesta or {}, autorrenta=resp, **({'autorrenta_reconciliado': True} if ya else {}))
            f.error_autorrenta = ''
        except Exception as exc:
            f.error_autorrenta = (f'{exc} Al reintentar, el sistema busca primero en Alegra el journal «{referencia}».')[:4000]
        f.save()
    return f


# ---------------------------------------------------------------------------
# Escrituración: la factura deja la ADJ como escriturada y con el paso "Facturado"
# ---------------------------------------------------------------------------

def marcar_escritura(f, usuario):
    """
    Marca en el módulo de escrituración el paso "Facturado" y deja la ADJ escriturada.
    No exige los pasos previos (muchas escrituras antiguas no los tienen cargados) y no pisa fechas existentes.
    Guarda en la factura qué cambió para poder deshacerlo si se anula.
    """
    from andinasoft import promesas_service
    from andinasoft.models import PromesaCumplimiento, PromesaHito

    if not (f.negocio_ref or '').upper().startswith('ADJ'):
        return None  # ventas sin adjudicar: no hay escritura
    if f.valor_venta <= 0:
        return None  # solo intereses: el inmueble no se ha facturado, la escritura no avanza
    ya = FacturaConciliacion.objects.filter(
        proyecto=f.proyecto, negocio_ref=f.negocio_ref, respuesta__escritura__isnull=False,
    ).exclude(pk=f.pk).exclude(estado=FacturaConciliacion.ESTADO_ANULADA).exists()
    if ya:
        return None  # otra factura vigente del negocio ya lo marcó
    cambios = {'cumplimiento': {}, 'promesa': {}}
    try:
        cambios['cumplimiento_creado'] = not PromesaCumplimiento.objects.filter(proyecto_id=f.proyecto, adj=f.negocio_ref).exists()
        cump = promesas_service.ensure_cumplimiento(f.proyecto, f.negocio_ref)
        for campo in ('fecha_facturado', 'fecha_escritura_real'):
            if not getattr(cump, campo):
                cambios['cumplimiento'][campo] = None
                setattr(cump, campo, f.fecha)
        hechos = promesas_service.hechos_from_cumplimiento(cump)
        hechos.add(PromesaCumplimiento.PASO_FACTURADO)
        cambios['cumplimiento']['paso_escritura_actual'] = cump.paso_escritura_actual
        cump.paso_escritura_actual = promesas_service.resumen_paso(hechos)
        if not cump.usuario_escritura:
            cambios['cumplimiento']['usuario_escritura'] = ''
            cump.usuario_escritura = str(usuario or '')
        cump.save()
        hito = PromesaHito.objects.create(
            proyecto=cump.proyecto, adj=f.negocio_ref, paso=PromesaCumplimiento.PASO_FACTURADO, fecha=f.fecha,
            usuario=str(usuario or ''),
            nota=f'Registrado desde la conciliación de terceros: factura {f.numero or "(sin número)"} ({f.get_tipo_display().lower()}).',
        )
        cambios['hito_id'] = hito.pk
        promesa = promesas_service.ensure_promesa(f.proyecto, f.negocio_ref, usuario=usuario)
        if not promesa.escriturado:
            cambios['promesa']['escriturado'] = promesa.escriturado
            promesa.escriturado = True
        if not promesa.fechaescritura:
            cambios['promesa']['fechaescritura'] = None
            promesa.fechaescritura = f.fecha
        if cambios['promesa']:
            promesa.save(using=f.proyecto)
    except Exception as exc:
        logger.exception('No se pudo marcar la escritura de %s %s', f.proyecto, f.negocio_ref)
        f.error = (f.error + ' ' if f.error else '') + f'La factura quedó registrada pero no se pudo marcar la escrituración: {exc}'
        f.save(update_fields=['error'])
        return None
    f.respuesta = dict(f.respuesta or {}, escritura=cambios)
    f.save(update_fields=['respuesta'])
    return cambios


def desmarcar_escritura(f):
    """Deshace lo que hizo `marcar_escritura` si no queda otra factura vigente del negocio."""
    from andinasoft.models import PromesaCumplimiento, PromesaHito
    from andinasoft.shared_models import Promesas

    f.refresh_from_db()
    cambios = (f.respuesta or {}).get('escritura')
    if not cambios:
        return
    otra = FacturaConciliacion.objects.filter(proyecto=f.proyecto, negocio_ref=f.negocio_ref).exclude(pk=f.pk).exclude(
        estado__in=(FacturaConciliacion.ESTADO_ANULADA, FacturaConciliacion.ESTADO_ERROR, FacturaConciliacion.ESTADO_PENDIENTE)).first()
    if otra:
        # Otra factura del negocio sigue vigente: le pasa el registro de lo cambiado.
        otra.respuesta = dict(otra.respuesta or {}, escritura=cambios)
        otra.save(update_fields=['respuesta'])
    else:
        cump = PromesaCumplimiento.objects.filter(proyecto_id=f.proyecto, adj=f.negocio_ref).first()
        if cump and cambios.get('cumplimiento_creado'):
            cump.delete()
        elif cump:
            for campo, antes in (cambios.get('cumplimiento') or {}).items():
                setattr(cump, campo, antes)
            cump.save()
        if cambios.get('hito_id'):
            PromesaHito.objects.filter(pk=cambios['hito_id']).delete()
        if cambios.get('promesa'):
            Promesas.objects.using(f.proyecto).filter(idadjudicacion=f.negocio_ref).update(**cambios['promesa'])
    f.respuesta = dict(f.respuesta or {}, escritura_revertida=cambios)
    f.respuesta.pop('escritura', None)
    f.save(update_fields=['respuesta'])


def _no_existe(exc):
    return 'HTTP 404' in str(exc)


def verificar_anulacion(f, user):
    """Factura emitida o en borrador: consulta Alegra. Si allá está anulada (o el borrador se eliminó), el registro
    se anula aquí y deja de contar. Devuelve (anulada, mensaje)."""
    if f.tipo != FacturaConciliacion.TIPO_ALEGRA or f.estado not in (FacturaConciliacion.ESTADO_EMITIDA, FacturaConciliacion.ESTADO_BORRADOR) \
            or not f.alegra_invoice_id:
        raise FacturacionError('Solo se verifica una factura emitida o en borrador en Alegra.')
    try:
        inv = _client(f.empresa).rest('GET', f'/invoices/{f.alegra_invoice_id}')
    except Exception as exc:
        if not _no_existe(exc):
            raise FacturacionError(f'No se pudo consultar la factura en Alegra ({exc}).')
        inv = None
    status = (inv or {}).get('status') if isinstance(inv, dict) else None
    if inv is not None and status != 'voided':
        return False, f'En Alegra la factura {_numero(inv) or f.numero} sigue vigente (estado «{status}»). No se cambió nada.'
    estado_antes = f.estado
    marca = {'fecha': timezone.now().isoformat(), 'usuario': getattr(user, 'username', ''),
             'motivo': 'anulada en Alegra' if inv is not None else 'ya no existe en Alegra'}
    if not FacturaConciliacion.objects.filter(pk=f.pk, estado=estado_antes).update(
            estado=FacturaConciliacion.ESTADO_ANULADA, anulada_por=user, anulada_en=timezone.now()):
        raise FacturacionError('El registro cambió mientras se verificaba; recarga la página.')
    f.refresh_from_db()
    f.respuesta = dict(f.respuesta or {}, anulada_en_alegra=marca)
    f.save(update_fields=['respuesta'])
    desmarcar_escritura(f)
    extra = ''
    if f.alegra_journal_id or f.alegra_costo_journal_id:
        extra = ' Revisa en Alegra que también estén anulados sus journals de ' + ' y '.join(
            x for x, j in (('cruce', f.alegra_journal_id), ('costo', f.alegra_costo_journal_id)) if j) + '.'
    abonados = [a.alegra_journal_id for a in f.abonos.all() if a.alegra_journal_id]
    if abonados:
        extra += f' También los de los recibos abonados: {", ".join(abonados)}.'
    return True, f'La factura {f.numero} está {marca["motivo"]}: el registro quedó anulado aquí y deja de contar.{extra}'


def corregir_previos(f, valor, user):
    """Corrige los intereses que ya se habían facturado antes de la conciliación. Solo cambia lo que espera
    Andinasoft: no toca la factura, el cruce ni nada en Alegra."""
    try:
        nuevo = Decimal(str(valor).strip()).quantize(CENT)
    except Exception:
        raise FacturacionError('Escribe el valor de los intereses ya facturados.')
    if not nuevo.is_finite() or nuevo < 0:
        raise FacturacionError('El valor no puede ser negativo.')
    with transaction.atomic():
        f = FacturaConciliacion.objects.select_for_update().select_related('conciliacion').get(pk=f.pk)
        if not f.vigente:
            raise FacturacionError('Esta factura no está contando en la conciliación: no hay nada que corregir.')
        antes = f.intereses_previos
        if nuevo == antes:
            raise FacturacionError('Ese es el valor que ya tiene.')
        # No se puede descontar más de lo que el titular tiene recaudado en ese negocio.
        linea = ConciliacionLinea.objects.filter(conciliacion=f.conciliacion, identificacion=f.identificacion).first()
        if linea and nuevo > antes:
            queda = sum((Decimal(str(n.get('valor') or 0)) for n in linea.negocios
                         if n.get('suma') and n.get('proyecto') == f.proyecto
                         and str(n.get('negocio_ref') or n.get('ref')) == str(f.negocio_ref)), Decimal(0))
            tope = antes + max(queda, Decimal(0))
            if nuevo > tope + f.conciliacion.tolerancia:
                raise FacturacionError(f'Es más de lo recaudado: para este negocio, los intereses ya facturados pueden ser máximo ${tope:,.0f}.')
        f.intereses_previos = nuevo
        cambios = list((f.respuesta or {}).get('previos_corregidos') or [])
        cambios.append({'antes': str(antes), 'despues': str(nuevo), 'usuario': user.get_username(),
                        'fecha': timezone.localtime().strftime('%d/%m/%Y %H:%M')})
        f.respuesta = dict(f.respuesta or {}, previos_corregidos=cambios)
        f.save(update_fields=['intereses_previos', 'respuesta'])
    logger.info('Factura %s: %s cambió los intereses ya facturados de %s a %s', f.pk, user, antes, nuevo)
    return f


def anular_registro(f, user):
    """Anula el registro local. Una factura emitida en Alegra no se anula aquí (requiere nota crédito).
    Si el registro es de Alegra y quedó pendiente o con error, antes se verifica que no se haya creado allá:
    anularlo y registrar otra produciría una segunda factura electrónica."""
    if f.tipo == FacturaConciliacion.TIPO_ALEGRA and f.estado == FacturaConciliacion.ESTADO_EMITIDA:
        raise FacturacionError('La factura ya está emitida en Alegra: se anula con nota crédito en Alegra.')
    if f.tipo == FacturaConciliacion.TIPO_ALEGRA and f.estado == FacturaConciliacion.ESTADO_BORRADOR:
        raise FacturacionError('La factura está como borrador en Alegra: elimínala allá antes de anular el registro.')
    if f.autorrenta_estado == FacturaConciliacion.CRUCE_REGISTRADO:
        # Las informativas sí se pueden anular, y su asiento de autorretención quedaría suelto en la contabilidad.
        raise FacturacionError(
            f'Esta factura ya tiene el asiento de autorretención en Alegra (journal {f.alegra_autorrenta_journal_id or "sin id"}, '
            f'${f.autorrenta:,.0f}). Anúlalo o elimínalo allá y vuelve a intentar: si no, quedaría un anticipo de renta '
            'sin factura que lo respalde.')
    estado_antes = f.estado
    if f.tipo == FacturaConciliacion.TIPO_ALEGRA:
        if f.paso_en_curso and f.paso_en_curso_desde and f.paso_en_curso_desde > timezone.now() - datetime.timedelta(minutes=BLOQUEO_MINUTOS):
            raise FacturacionError('La factura se está enviando a Alegra en este momento; espera y recarga la página.')
        try:
            contacto = _contacto(f.empresa, f.identificacion)
        except FacturacionError:
            contacto = None  # sin contacto en Alegra no se pudo crear la factura
        if contacto:
            try:
                existentes = _buscar_facturas_alegra(f, contacto)
            except Exception as exc:
                raise FacturacionError(f'No se pudo verificar en Alegra si la factura «FC-{f.pk}» quedó creada ({exc}); '
                                       'no se anuló. Intenta de nuevo en un momento.')
            if existentes:
                raise FacturacionError(f'En Alegra sí existe la factura {_numero(existentes[0])} de este registro (FC-{f.pk}). '
                                       'Usa «Reintentar» para enlazarla en vez de anular y crear otra.')
    # Cambio condicional: si otro proceso cambió el estado mientras tanto, no se anula.
    if not FacturaConciliacion.objects.filter(pk=f.pk, estado=estado_antes).update(
            estado=FacturaConciliacion.ESTADO_ANULADA, anulada_por=user, anulada_en=timezone.now()):
        raise FacturacionError('El registro cambió mientras se anulaba; recarga la página.')
    f.refresh_from_db()
    desmarcar_escritura(f)
    return f
