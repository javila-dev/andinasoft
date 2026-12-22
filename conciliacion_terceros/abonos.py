"""
Abonos de los recibos a una factura que quedó con saldo.

El recibo de Andinasoft entra siempre completo al anticipo del cliente (28), esté o no facturado el negocio. Si el
negocio ya tiene factura con saldo, un segundo asiento pasa de la 28 a la cuenta por cobrar la parte que es de esa
factura: solo el capital (los intereses que se causan después no están en ella) y solo hasta su saldo. Lo que sobra se
queda en la 28 del cliente. Cada titular paga únicamente su factura.

Va en dos pasos para poder reintentar: `detectar` anota qué recibos le tocan a cada factura (solo base de datos) y
`registrar` hace el asiento en Alegra, con referencia propia y mirando antes el saldo que la factura tiene allá.
"""
import logging
from decimal import ROUND_DOWN, Decimal

from django.utils import timezone

from conciliacion_terceros.models import AbonoFactura, FacturaConciliacion

logger = logging.getLogger(__name__)
CENT = Decimal('0.01')
TOL = Decimal('1')
CERO = Decimal(0)
HOLGURA = Decimal('0.04')  # los centavos que el reparto entre titulares le carga al primero
MINIMO = Decimal('0.10')  # menos que esto son centavos del reparto entre titulares, no un abono


# Con esto empieza el error cuando el saldo de Alegra no es el esperado: solo ese se puede dar por revisado.
AVISO_SALDO = 'El saldo no coincide: '


class _SinSaldo(Exception):
    """La factura ya no debe nada en Alegra: el recibo se queda en la 28."""


def con_saldo(**filtros):
    """Facturas emitidas en Alegra que quedaron con saldo por cobrar, de la más antigua a la más nueva."""
    qs = FacturaConciliacion.objects.filter(
        tipo=FacturaConciliacion.TIPO_ALEGRA, estado=FacturaConciliacion.ESTADO_EMITIDA, cruce_valor__isnull=False,
        **filtros).exclude(alegra_invoice_id='').select_related('empresa').prefetch_related('abonos')
    return [f for f in qs.order_by('fecha', 'id') if f.saldo > 0]


def pendientes(f):
    return [a for a in f.abonos.all() if a.estado == AbonoFactura.ESTADO_PENDIENTE] if f.es_parcial else []


# ---------------------------------------------------------------------------
# Qué recibos le tocan a la factura
# ---------------------------------------------------------------------------

def _topes(f, hasta, capital_nuevos):
    """Cuánto de lo recaudado le falta cruzar a este titular en este negocio, para no aplicar otra vez un recibo que ya
    venía contado en el cruce inicial: (en total, solo de los recibos hasta la fecha con la que se facturó).

    Se cuenta su parte del capital recaudado hasta esa fecha, la de los recibos posteriores que ya están en Alegra
    (`capital_nuevos`: uno que no se ha enviado todavía no tiene de dónde salir) y los intereses que se le facturaron;
    se resta lo que ya se cruzó o está por cruzar."""
    from andinasoft.shared_models import Adjudicacion
    from conciliacion_terceros.engine import _titulares, recaudo_negocio

    adj = Adjudicacion.objects.using(f.proyecto).filter(pk=f.negocio_ref).first()
    if not adj:
        return CERO, CERO
    k = max(1, len(_titulares(adj.idtercero1, adj.idtercero2, adj.idtercero3, adj.idtercero4)))
    antes = recaudo_negocio(f.proyecto, f.negocio_ref, hasta)['capital']
    viejos = (antes / k).quantize(CENT)
    abonos_nuevos = CERO
    for x in FacturaConciliacion.objects.filter(proyecto=f.proyecto, negocio_ref=f.negocio_ref,
                                                identificacion=f.identificacion).prefetch_related('abonos'):
        if not x.vigente:
            continue
        viejos += x.valor_intereses - x.valor_cruce
        for a in x.abonos.all():
            if a.estado == AbonoFactura.ESTADO_OMITIDO:
                continue
            if a.recibo_fecha <= hasta:
                viejos -= a.valor
            else:
                abonos_nuevos += a.valor
    return viejos + (capital_nuevos / k).quantize(CENT) - abonos_nuevos, viejos


def _creditos(doc):
    """{(cuenta, contacto): valor} que el recibo dejó en el anticipo, tal como se mandó a Alegra."""
    out = {}
    for e in (doc.payload or {}).get('entries') or []:
        valor = Decimal(str(e.get('credit') or 0))
        if valor > 0:
            cliente = e.get('client')
            cliente = cliente.get('id') if isinstance(cliente, dict) else cliente
            k = (str(e.get('id')), str(cliente))
            out[k] = out.get(k, CERO) + valor
    return out


def detectar(f):
    """Anota los recibos ya enviados a Alegra que le abonan a esta factura. No envía nada.

    Cuentan los de después del recaudo con el que se facturó, y los de antes que entraron tarde (se mandaron a Alegra
    cuando la factura ya existía). Los que no se pueden cruzar quedan anotados con el motivo, para que se vea."""
    from alegra_integration.models import AlegraDocument
    from andinasoft.shared_models import Recaudos_general
    from conciliacion_terceros import facturacion

    if f.tipo != FacturaConciliacion.TIPO_ALEGRA or f.estado != FacturaConciliacion.ESTADO_EMITIDA or not f.es_parcial:
        return []
    f = FacturaConciliacion.objects.select_related('empresa').get(pk=f.pk)
    saldo = f.saldo - sum((a.valor for a in pendientes(f)), CERO)
    if saldo <= 0:
        return []
    vistos = set(f.abonos.values_list('numrecibo', flat=True))
    recibos = list(Recaudos_general.objects.using(f.proyecto).filter(
        idadjudicacion=f.negocio_ref, valor__gt=0).order_by('fecha', 'idrecaudo'))
    if all(r.numrecibo in vistos for r in recibos):
        return []
    docs = {}
    for d in AlegraDocument.objects.filter(
            document_type='receipt', status=AlegraDocument.STATUS_SENT,
            local_key__in=[f'receipt:{f.proyecto}:{r.numrecibo}' for r in recibos]):
        # Si estuviera en dos empresas manda el de la que factura.
        if d.local_key not in docs or str(d.empresa_id) == str(f.empresa_id):
            docs[d.local_key] = d
    hasta = f.recaudo_hasta or f.fecha
    enviados = [(r, docs[f'receipt:{f.proyecto}:{r.numrecibo}']) for r in recibos
                if f'receipt:{f.proyecto}:{r.numrecibo}' in docs]
    por_ver = [(r, d) for r, d in enviados if r.numrecibo not in vistos
               and (r.fecha > hasta or (d.sent_at and d.sent_at > f.created_at))]
    if not por_ver:
        return []
    # De los que entraron tarde, primero el último que se envió: es el que acaba de aparecer.
    por_ver = (sorted((x for x in por_ver if x[0].fecha <= hasta), key=lambda x: x[1].sent_at, reverse=True)
               + [x for x in por_ver if x[0].fecha > hasta])
    capitales = {r.numrecibo: r.detalle_pago() for r, d in enviados if r.fecha > hasta or r.numrecibo not in vistos}
    tope, tope_viejos = _topes(f, hasta, sum(
        (Decimal(capitales[r.numrecibo]['capital'] or 0) for r, d in enviados
         if r.fecha > hasta and str(d.empresa_id) == str(f.empresa_id)), CERO))
    contacto, nuevos = None, []
    for r, doc in por_ver:
        if saldo < MINIMO:
            break
        base = {'recibo_fecha': r.fecha, 'recibo_valor': r.valor, 'fecha': max(r.fecha, f.fecha)}

        def omitir(motivo):
            AbonoFactura.objects.get_or_create(factura=f, numrecibo=r.numrecibo, defaults=dict(
                base, estado=AbonoFactura.ESTADO_OMITIDO, nota=motivo))

        limite = tope if r.fecha > hasta else min(tope, tope_viejos)
        if r.fecha <= hasta and limite < MINIMO:
            continue  # ya venía contado en el cruce inicial
        if str(doc.empresa_id) != str(f.empresa_id):
            omitir('El recibo entró por otra empresa.')
            continue
        contacto = contacto or facturacion._contacto(f.empresa, f.identificacion)
        creditos = [(cta, v) for (cta, cli), v in _creditos(doc).items() if cli == contacto]
        if not creditos:
            omitir('El recibo no entró a nombre de este titular.')
            continue
        det = capitales[r.numrecibo]
        if all(v is None for v in det.values()):
            continue  # todavía no tiene el desglose: se mira la próxima vez
        capital = Decimal(det['capital'] or 0)
        if capital <= 0:
            omitir('El recibo es solo de intereses, que no están en esta factura.')
            continue
        cuenta_id, credito = max(creditos, key=lambda c: c[1])
        parte = credito if capital >= r.valor else (credito * capital / r.valor).quantize(CENT, rounding=ROUND_DOWN)
        # Lo que ese mismo recibo ya le abonó a otra factura del titular.
        parte -= sum(AbonoFactura.objects.filter(
            numrecibo=r.numrecibo, factura__proyecto=f.proyecto, factura__identificacion=f.identificacion)
            .exclude(estado=AbonoFactura.ESTADO_OMITIDO).exclude(factura__estado=FacturaConciliacion.ESTADO_ANULADA)
            .values_list('valor', flat=True), CERO)
        valor = min(parte, saldo, limite if parte > limite + HOLGURA else parte).quantize(CENT)
        if valor < MINIMO:
            continue
        a, creado = AbonoFactura.objects.get_or_create(factura=f, numrecibo=r.numrecibo, defaults=dict(
            base, valor=valor, cuenta_id=cuenta_id))
        if creado:
            nuevos.append(a)
            saldo -= valor
            tope -= valor
            if r.fecha <= hasta:
                tope_viejos -= valor
    return nuevos


def detectar_seguro(f):
    """`detectar` para los pasos automáticos: si algo falla no estropea lo que se acaba de registrar."""
    try:
        return detectar(f)
    except Exception:
        logger.exception('No se pudieron buscar los abonos de la factura %s', f.pk)
        return []


# ---------------------------------------------------------------------------
# El asiento en Alegra
# ---------------------------------------------------------------------------

def registrar(a, config, revisado=False):
    """Débito a la cuenta de anticipos y crédito a la cuenta por cobrar, asociado a la factura. Mira antes el saldo que
    la factura tiene en Alegra. Si allá no es el que se espera —alguien le registró un pago o una nota—, se detiene;
    `revisado` es que una persona ya lo miró y manda seguir con el saldo que muestra Alegra."""
    from conciliacion_terceros.facturacion import (
        FacturacionError, _bloqueo, _client, _contacto, _journal_idempotente, cuentas_alegra)

    f = a.factura
    if a.estado != AbonoFactura.ESTADO_PENDIENTE:
        return a
    if f.estado != FacturaConciliacion.ESTADO_EMITIDA or not f.alegra_invoice_id:
        raise FacturacionError('Los recibos se abonan sobre una factura emitida en Alegra.')
    if f.cruce_estado == FacturaConciliacion.CRUCE_PENDIENTE:
        raise FacturacionError('Primero hay que registrar el cruce del anticipo de esta factura.')
    with _bloqueo(f, 'abono'):
        a.refresh_from_db()
        if a.estado != AbonoFactura.ESTADO_PENDIENTE:
            return a
        f = a.factura

        def construir():
            inv = _client(f.empresa).rest('GET', f'/invoices/{f.alegra_invoice_id}') or {}
            if inv.get('status') not in ('open', 'closed') or inv.get('balance') in (None, ''):
                raise FacturacionError(f'En Alegra la factura {f.numero} está en estado «{inv.get("status")}»: no se le puede abonar.')
            en_alegra, esperado = Decimal(str(inv['balance'])), f.saldo
            if en_alegra <= 0:
                raise _SinSaldo()
            if abs(en_alegra - esperado) > TOL:
                if not revisado:
                    raise FacturacionError(
                        f'{AVISO_SALDO}en Alegra la factura {f.numero} debe ${en_alegra:,.0f} y aquí se esperaban ${esperado:,.0f}: alguien le '
                        'registró allá un pago o una nota. Revisa que este recibo no esté ya cruzado antes de reintentar.')
                f.respuesta = dict(f.respuesta or {}, pagado_fuera=str(f.pagado_fuera + esperado - en_alegra))
                f.save(update_fields=['respuesta'])
            a.valor = min(a.valor, en_alegra)
            cuenta = next((c for c in cuentas_alegra(f.empresa) if c['id'] == a.cuenta_id), None)
            if not cuenta:
                raise FacturacionError(f'La cuenta de anticipos del recibo (id {a.cuenta_id}) no está activa en Alegra.')
            a.cuenta, a.cuenta_nombre = cuenta['codigo'], cuenta['nombre']
            a.save(update_fields=['valor', 'cuenta', 'cuenta_nombre'])  # antes de enviar: si la respuesta se pierde, ya se sabe cuánto fue
            contacto = {'id': int(_contacto(f.empresa, f.identificacion))}
            cc = {'costCenter': {'id': int(config.centro_costo_id)}} if config.centro_costo_id else {}
            desc = f'Abono recibo {a.numrecibo} a factura {f.numero} · {f.proyecto} {f.negocio_ref}'
            payload = {
                'date': a.fecha.isoformat(),
                'observations': f'{desc} · FC-{f.pk}'[:500],
                'reference': a.referencia,
                'entries': [
                    dict({'id': int(a.cuenta_id), 'debit': float(a.valor), 'credit': 0, 'client': contacto,
                          'description': desc[:255]}, **cc),
                    dict({'id': int(config.cuenta_cxc_id), 'debit': 0, 'credit': float(a.valor), 'client': contacto,
                          'description': desc[:255],
                          'associatedDocument': {'idResource': int(f.alegra_invoice_id), 'resourceType': 'invoice'}}, **cc),
                ],
            }
            if config.numeracion_journal_id:
                payload['numberTemplate'] = str(config.numeracion_journal_id)
            return payload

        try:
            resp, _ = _journal_idempotente(f, a.referencia, construir)
            a.alegra_journal_id = str(resp.get('id') or '')
            a.estado = AbonoFactura.ESTADO_REGISTRADO
            a.registrado_en = timezone.now()
            a.error = ''
        except _SinSaldo:
            a.estado, a.valor, a.error = AbonoFactura.ESTADO_OMITIDO, CERO, ''
            a.nota = 'La factura ya no tenía saldo en Alegra: el recibo quedó en el anticipo.'
        except Exception as exc:
            a.error = str(exc)[:4000]
        a.save()
    return a


def aplicar(f, revisado=False):
    """Busca los recibos que le faltan a la factura y los registra. Un abono que ya falló solo se reintenta cuando
    lo pide una persona (`revisado`). Devuelve los que se procesaron."""
    from conciliacion_terceros import facturacion

    detectar(f)
    f = FacturaConciliacion.objects.select_related('empresa').get(pk=f.pk)
    if f.cruce_estado == FacturaConciliacion.CRUCE_PENDIENTE:
        return []  # el cruce inicial va primero; al registrarlo se siguen estos
    por_hacer = [a for a in pendientes(f) if revisado or not a.error]
    if not por_hacer:
        return []
    config = facturacion.config_de(f.proyecto)
    if not config or not config.cuenta_cxc_id:
        raise facturacion.FacturacionError('El proyecto no tiene configurada la cuenta por cobrar.')
    for a in por_hacer:
        registrar(a, config, revisado=revisado and a.error.startswith(AVISO_SALDO))
    return por_hacer


def aplicar_recibo(doc):
    """Al quedar un recibo en Alegra: si su negocio tiene factura con saldo, le abona. Nunca falla hacia afuera,
    porque el recibo ya quedó bien enviado; lo que no se pueda queda pendiente en el listado de facturas."""
    try:
        if doc.document_type != 'receipt' or not doc.proyecto_id:
            return
        facturas = con_saldo(proyecto=doc.proyecto_id)
        if not facturas:
            return
        from andinasoft.shared_models import Recaudos_general
        ref = Recaudos_general.objects.using(doc.proyecto_id).filter(pk=doc.source_pk) \
            .values_list('idadjudicacion', flat=True).first()
        for f in facturas:
            if ref and f.negocio_ref == ref:
                try:
                    aplicar(f)
                except Exception:
                    logger.exception('El recibo %s quedó enviado, pero no se pudo abonar a la factura %s', doc.local_key, f.pk)
    except Exception:
        logger.exception('No se pudo revisar si el recibo %s abona a una factura', getattr(doc, 'local_key', ''))
