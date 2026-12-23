"""
Motor de conciliación de saldos por tercero: Andinasoft vs contabilidad (Alegra / SIIGO).

Una línea por tercero:
- Andinasoft: lo recaudado de cada negocio repartido en partes iguales entre sus titulares, igual que
  `ReceiptPaymentBuilder` (ROUND_DOWN y el residuo al primero). Los desistidos esperan $0.
- Contabilidad: la suma de sus saldos en las cuentas seleccionadas de cada empresa.
"""
import datetime
import logging
import re
from collections import defaultdict
from decimal import ROUND_DOWN, Decimal

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from andinasoft.models import clientes
from andinasoft.shared_models import (
    Adjudicacion,
    Promesas,
    Recaudos,
    Recaudos_general,
    RecaudosNoradicados,
    timeline,
    ventas_nuevas,
)
from conciliacion_terceros.formatos import leer_fuente
from conciliacion_terceros.models import AjusteConciliacion, ConciliacionLinea
from conciliacion_terceros.parser import norm_ident

logger = logging.getLogger(__name__)
ZERO = Decimal('0')
CENT = Decimal('0.01')

SIT_ACTIVA = 'activa'
SIT_DESISTIDA = 'desistida'
SIT_ESCRITURADA = 'escriturada'
SIT_VENTA_PENDIENTE = 'venta_pendiente'
SIT_VENTA_ANULADA = 'venta_anulada'
# Desistida porque el cliente se pasó a otro negocio (novación). Lo que no se trasladó (normalmente los intereses)
# no se devolvió: sigue siendo del cliente y cuenta hasta que se facture.
SIT_NOVADA = 'novada'

SIT_LABEL = {
    SIT_ACTIVA: 'Activa',
    SIT_DESISTIDA: 'Desistida',
    SIT_NOVADA: 'Desistida por novación',
    SIT_ESCRITURADA: 'Escriturada',
    SIT_VENTA_PENDIENTE: 'Venta sin adjudicar',
    SIT_VENTA_ANULADA: 'Venta anulada',
}


def _q(value):
    return Decimal(value or 0).quantize(CENT)


def _split(total, n):
    """Mismo reparto que ReceiptPaymentBuilder: partes iguales, residuo al primer titular."""
    n = max(1, n)
    base = (total / Decimal(n)).quantize(CENT, rounding=ROUND_DOWN)
    amounts = [base] * n
    amounts[0] = (amounts[0] + (total - base * n)).quantize(CENT)
    return amounts


def _parse_date(value):
    if isinstance(value, datetime.date):
        return value
    text = str(value or '').strip()[:10]
    for fmt in ('%Y-%m-%d', '%d/%m/%Y'):
        try:
            return datetime.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _titulares(*values):
    out = []
    for v in values:
        t = norm_ident(v)
        if t and t not in out:
            out.append(t)
    return out


# ---------------------------------------------------------------------------
# Foto de Andinasoft
# ---------------------------------------------------------------------------

def snapshot_proyecto(proyecto, corte):
    """Lista de negocios (adjudicaciones y ventas sin adjudicar) con lo recaudado al corte."""
    totales = dict(
        Recaudos_general.objects.using(proyecto).filter(fecha__lte=corte)
        .values_list('idadjudicacion').annotate(s=Sum('valor'))
    )
    componentes = {
        r['idadjudicacion']: r for r in
        Recaudos.objects.using(proyecto).filter(fecha__lte=corte)
        .values('idadjudicacion').annotate(cap=Sum('capital'), cte=Sum('interescte'), mora=Sum('interesmora'))
    }
    pagadores = defaultdict(set)
    for adj, tercero in Recaudos_general.objects.using(proyecto).filter(fecha__lte=corte).values_list('idadjudicacion', 'idtercero').distinct():
        if adj and tercero:
            pagadores[adj].add(norm_ident(tercero))
    # Para reconocer novaciones: notas negativas (desistimiento) y recibos que entraron por novación.
    notas_negativas, recibido_novacion = defaultdict(list), defaultdict(list)
    for adj, valor, forma in Recaudos_general.objects.using(proyecto).filter(fecha__lte=corte).filter(
            Q(valor__lt=0) | Q(formapago__istartswith='NOVACION', valor__gt=0)).values_list('idadjudicacion', 'valor', 'formapago'):
        if valor < 0:
            notas_negativas[adj].append(str(_q(-valor)))
        else:
            recibido_novacion[adj].append(str(_q(valor)))
    escrituras = {
        p['idadjudicacion']: p['fechaescritura']
        for p in Promesas.objects.using(proyecto).filter(escriturado=True).values('idadjudicacion', 'fechaescritura')
    }
    cesiones = defaultdict(list)
    for adj, fecha in timeline.objects.using(proyecto).filter(accion__icontains='cesi').values_list('adj', 'fecha'):
        cesiones[adj].append(_parse_date(fecha))

    negocios = []
    for a in Adjudicacion.objects.using(proyecto).values(
        'idadjudicacion', 'estado', 'fechadesistimiento', 'origenventa',
        'idtercero1', 'idtercero2', 'idtercero3', 'idtercero4',
    ):
        pk = a['idadjudicacion']
        tits = _titulares(a['idtercero1'], a['idtercero2'], a['idtercero3'], a['idtercero4'])
        if not tits:
            continue
        estado = a['estado'] or ''
        fdes = a['fechadesistimiento']
        fesc = escrituras.get(pk, 'no')
        sit = situacion_negocio(estado, fesc, corte)
        comp = componentes.get(pk) or {}
        negocios.append({
            'proyecto': proyecto,
            'ref': pk,
            'situacion': sit,
            'estado': estado,
            'origen': a['origenventa'] or '',
            'fecha_desistimiento': fdes.isoformat() if fdes else '',
            'titulares': tits,
            'total': _q(totales.get(pk)),
            'capital': _q(comp.get('cap')),
            'interes_cte': _q(comp.get('cte')),
            'interes_mora': _q(comp.get('mora')),
            'no_radicado': ZERO,
            'pagadores': sorted(pagadores.get(pk, set()) - set(tits)),
            'cesiones': sorted(d.isoformat() for d in cesiones.get(pk, []) if d),
            'notas_negativas': notas_negativas.get(pk, []) if sit == SIT_DESISTIDA else [],
            'recibido_novacion': recibido_novacion.get(pk, []),
        })

    no_radicado = defaultdict(lambda: ZERO)
    for contrato, fecha, valor in RecaudosNoradicados.objects.using(proyecto).values_list('contrato', 'fecha', 'valor'):
        f = _parse_date(fecha)
        if f is None or f <= corte:
            no_radicado[str(contrato)] += _q(valor)
    for v in ventas_nuevas.objects.using(proyecto).exclude(estado='Adjudicado').values(
        'id_venta', 'estado', 'inmueble', 'id_t1', 'id_t2', 'id_t3', 'id_t4',
    ):
        tits = _titulares(v['id_t1'], v['id_t2'], v['id_t3'], v['id_t4'])
        if not tits:
            continue
        nr = no_radicado.get(str(v['id_venta']), ZERO)
        negocios.append({
            'proyecto': proyecto,
            'ref': f'Venta {v["id_venta"]} ({v["inmueble"]})',
            'situacion': SIT_VENTA_ANULADA if (v['estado'] or '') == 'Anulado' else SIT_VENTA_PENDIENTE,
            'estado': v['estado'] or '',
            'origen': '',
            'fecha_desistimiento': '',
            'titulares': tits,
            'total': nr,
            'capital': nr,
            'interes_cte': ZERO,
            'interes_mora': ZERO,
            'no_radicado': nr,
            'pagadores': [],
            'cesiones': [],
        })
    return negocios


REDONDEO_PRECIO = Decimal(1000)  # menos que esto entre el precio y lo pagado son redondeos del plan, no una deuda


def precios(negocios):
    """El precio de venta de cada negocio, que es el capital que el cliente tiene que pagar: {(proyecto, ref): valor}.
    Se lee en el momento y no en la foto del corte, para que se vea sin volver a calcular la conciliación.
    `negocios`: pares (proyecto, ref)."""
    por_proyecto = defaultdict(set)
    for proyecto, ref in negocios:
        if str(ref).upper().startswith('ADJ'):
            por_proyecto[proyecto].add(str(ref))
    out = {}
    for proyecto, refs in por_proyecto.items():
        try:
            for ref, valor in Adjudicacion.objects.using(proyecto).filter(pk__in=refs).values_list('pk', 'valor'):
                if valor and valor > 0:
                    out[(proyecto, str(ref))] = _q(valor)
        except Exception:
            logger.exception('No se pudieron leer los precios de %s', proyecto)
    return out


def falta_por_pagar(precio, capital, estado=''):
    """El capital que el cliente todavía debe del precio. Un negocio marcado «Pagado» no debe nada."""
    if not precio or (estado or '').strip().lower() == 'pagado':
        return ZERO
    falta = Decimal(precio) - Decimal(capital or 0)
    return falta if falta >= REDONDEO_PRECIO else ZERO


def recaudo_negocio(proyecto, ref, hasta):
    """Lo recaudado de un negocio hasta una fecha, con su reparto en capital e intereses. Es lo mismo que calcula
    la foto al corte, pero para un solo negocio y hasta la fecha que se pida: así se puede releer uno después del
    corte sin volver a leer el proyecto entero."""
    ref = str(ref or '').strip()
    total = (Recaudos_general.objects.using(proyecto).filter(idadjudicacion=ref, fecha__lte=hasta)
             .aggregate(s=Sum('valor'))['s'])
    comp = (Recaudos.objects.using(proyecto).filter(idadjudicacion=ref, fecha__lte=hasta)
            .aggregate(cap=Sum('capital'), cte=Sum('interescte'), mora=Sum('interesmora')))
    return {'total': _q(total), 'capital': _q(comp['cap']),
            'interes_cte': _q(comp['cte']), 'interes_mora': _q(comp['mora'])}


def _aplicar_releidos(conciliacion, negocios):
    """Reemplaza lo recaudado de los negocios que alguien volvió a leer después del corte. Devuelve una lista
    nueva: la de `_negocios` está cacheada y es de todos."""
    releidos = {(r.proyecto, str(r.negocio_ref)): r for r in conciliacion.recaudos_releidos.all()}
    if not releidos:
        return negocios
    out = []
    for n in negocios:
        r = releidos.get((n['proyecto'], str(n['ref'])))
        if not r:
            out.append(n)
            continue
        out.append(dict(n, total=r.total, capital=r.capital, interes_cte=r.interes_cte, interes_mora=r.interes_mora,
                        releido={'hasta': r.hasta.strftime('%d/%m/%Y'), 'al_corte': str(r.total_corte), 'nota': r.nota,
                                 'quien': r.created_by.get_username() if r.created_by else '',
                                 'cuando': timezone.localtime(r.updated_at).strftime('%d/%m/%Y %H:%M') if r.updated_at else ''}))
    return out


# ---------------------------------------------------------------------------
# Cruce por tercero
# ---------------------------------------------------------------------------

def _alerta(codigo, texto):
    return {'codigo': codigo, 'texto': texto}


def _fmt(v):
    return f'${Decimal(v):,.0f}'.replace(',', '.')


def _tokens(nombre):
    return {t for t in re.split(r'\W+', (nombre or '').upper()) if len(t) > 3}


def _participacion(n):
    """Lo que le corresponde a cada titular del negocio (mismo reparto que el journal)."""
    k = len(n['titulares'])
    return {
        'total': dict(zip(n['titulares'], _split(n['total'], k))),
        'capital': dict(zip(n['titulares'], _split(n['capital'], k))),
        'intereses': dict(zip(n['titulares'], _split(n['interes_cte'] + n['interes_mora'], k))),
    }


NO_SUMAN = (SIT_DESISTIDA, SIT_VENTA_ANULADA)


def situacion_negocio(estado, fecha_escritura, corte):
    """En qué situación está el negocio para la conciliación. `fecha_escritura` es la del módulo de promesas
    ('no' si no está escriturado).

    Un negocio desistido lo está aunque haya desistido después del corte: la conciliación se revisa hoy y hoy ese
    negocio ya no espera nada. Mirar la fecha dejaba a los desistidos de ayer pidiendo el saldo del corte contra
    una contabilidad que ya no lo tiene, y eso no es una diferencia que haya que perseguir: lo único que importa
    de un desistido es si la contabilidad todavía le tiene saldo, y eso se avisa aparte. La fecha se sigue
    mostrando en la pantalla."""
    if (estado or '').startswith('Desistido'):
        return SIT_DESISTIDA
    if fecha_escritura != 'no' and (fecha_escritura is None or fecha_escritura <= corte):
        return SIT_ESCRITURADA
    return SIT_ACTIVA


def _suma(n):
    """Si el negocio suma al saldo esperado: desistidos y ventas anuladas esperan $0."""
    return n['situacion'] not in NO_SUMAN


def sin_movimiento(negocios, lineas, nombres=None):
    """Negocios que esperan saldo pero no tienen ni un recaudo al corte y cuyos titulares tampoco quedaron con línea.
    Cuadran en $0 contra $0, así que no aparecen en ninguna de las dos vistas: se listan aparte para poder
    confirmar que se revisaron. Si un titular sí tiene línea, el negocio ya se ve en su ficha y no entra aquí."""
    nombres = nombres or {}
    fuera, vistos = [], set()
    for n in negocios:
        if not _suma(n) or n['total'] or any(t in lineas for t in n['titulares']):
            continue
        k = (n['proyecto'], str(n['ref']))
        if k in vistos:  # el mismo negocio aparece una vez por titular
            continue
        vistos.add(k)
        tits = [{'identificacion': t, 'nombre': nombres.get(t, '')} for t in n['titulares']]
        fuera.append({
            'proyecto': n['proyecto'], 'ref': str(n['ref']), 'situacion': n['situacion'],
            'situacion_label': SIT_LABEL.get(n['situacion'], n['situacion']), 'estado': n['estado'],
            'titulares': tits,
            'busqueda': ' '.join([n['proyecto'], str(n['ref'])] + [t['identificacion'] + ' ' + t['nombre'] for t in tits]).lower(),
        })
    fuera.sort(key=lambda r: (r['proyecto'], r['ref']))
    return fuera


def proyectos_conciliables():
    """Proyectos con base de datos y tabla de adjudicaciones (Alttum, p. ej., no la tiene)."""
    from django.conf import settings
    from django.db import connections
    from andinasoft.models import proyectos as Proyectos

    out = []
    for p in Proyectos.objects.order_by('proyecto').values_list('pk', flat=True):
        if p not in settings.DATABASES:
            continue
        try:
            if 'adjudicacion' in connections[p].introspection.table_names():
                out.append(p)
        except Exception:
            continue
    return out


def marcar_novaciones(negocios, incluidos=None):
    """Un negocio desistido con saldo es una novación cuando su nota de desistimiento tiene el mismo valor que un recibo
    que entró por novación (forma de pago NOVACION…) a otro negocio del mismo titular. Lo que le quedó no se devolvió:
    pasa a contar (situación «novada»). Lo trasladado ya está en el negocio destino.
    `incluidos`: proyectos de la conciliación; si hay varios destinos posibles se prefiere uno de ellos."""
    por_titular = defaultdict(list)
    for n in negocios:
        if n.get('recibido_novacion'):
            for t in n['titulares']:
                por_titular[t].append(n)
    for n in negocios:
        if n['situacion'] != SIT_DESISTIDA or n['total'] <= 0 or not n.get('notas_negativas'):
            continue
        notas = [Decimal(v) for v in n['notas_negativas']]
        candidatos = [m for t in n['titulares'] for m in por_titular.get(t, [])
                      if m is not n and any(abs(Decimal(v) - x) <= 1 for v in m['recibido_novacion'] for x in notas)]
        if not candidatos:
            continue
        destino = next((m for m in candidatos if incluidos is None or m['proyecto'] in incluidos), candidatos[0])
        n['situacion'] = SIT_NOVADA
        n['novada_a'] = f'{destino["proyecto"]} {destino["ref"]}'
        n['novada_a_proyecto'], n['novada_a_ref'] = destino['proyecto'], str(destino['ref'])
        # Lo que queda se reparte entre capital e intereses sin pasarse del total (el detalle puede no cuadrar con los recibos).
        cap = min(max(n['capital'], ZERO), n['total'])
        n['capital'], n['interes_cte'], n['interes_mora'] = cap, n['total'] - cap, ZERO
    return negocios


def _negocios(conciliacion, usar_cache):
    """Foto de Andinasoft al corte. Se cachea para que registrar ajustes no vuelva a leer todos los proyectos."""
    excluidos = sorted(conciliacion.proyectos_excluidos or [])
    key = f'conciliacion_terceros:negocios:v4:{conciliacion.pk}:{conciliacion.fecha_corte}:{"|".join(excluidos)}'
    if usar_cache:
        hit = cache.get(key)
        if hit is not None:
            return hit
    # Los proyectos excluidos también se leen, pero solo para encontrar el origen de una novación hacia un proyecto
    # incluido: de ellos entra únicamente ese negocio desistido (con lo que le quedó). El resto no aparece.
    todos = proyectos_conciliables()
    incluidos = {p for p in todos if p not in excluidos}
    leidos = []
    for p in todos:
        leidos.extend(snapshot_proyecto(p, conciliacion.fecha_corte))
    marcar_novaciones(leidos, incluidos)
    negocios = []
    for n in leidos:
        if n['proyecto'] in incluidos:
            negocios.append(n)
        elif n['situacion'] == SIT_NOVADA and n.get('novada_a_proyecto') in incluidos:
            n['solo_por_novacion'] = True
            negocios.append(n)
    cache.set(key, negocios, 60 * 60)
    return negocios


def catalogo_cuentas(conciliacion, balances=None):
    """Cuentas seleccionadas de todas las empresas: {(empresa, cuenta): {empresa, empresa_nombre, cuenta, cuenta_nombre}}."""
    out = {}
    for f in conciliacion.fuentes.filter(confirmada=True).select_related('empresa'):
        balance = (balances or {}).get(f.empresa_id) or leer_fuente(f.formato, f.archivo)
        for codigo in f.cuentas_usadas or []:
            cta = balance.cuentas.get(codigo)
            out[(f.empresa_id, codigo)] = {'empresa': f.empresa_id, 'empresa_nombre': f.empresa.nombre,
                                           'cuenta': codigo, 'cuenta_nombre': cta.nombre if cta else ''}
    return out


def calcular(conciliacion, usar_cache=False):
    corte = conciliacion.fecha_corte
    tol = Decimal(conciliacion.tolerancia)
    fuentes = list(conciliacion.fuentes.filter(confirmada=True).select_related('empresa'))

    # Lado contable: saldo por tercero en cada cuenta seleccionada de cada empresa (archivo + ajustes).
    contable = defaultdict(dict)  # ident -> {(empresa, cuenta): entrada}
    nombres_contables = {}
    balances = {}
    # Identificaciones corregidas: en Andinasoft (siempre) y en el contacto de Alegra (por empresa). El archivo y los
    # movimientos registrados con el Id viejo se leen con el nuevo donde la corrección aplica.
    alias_c, alias_a = alias_identificaciones()
    # El mismo tercero con otro Id en contabilidad: su saldo se suma al tercero de Andinasoft.
    eq_contable, _ = equivalencias()
    confirmadas = {f.empresa_id for f in fuentes}
    for f in fuentes:
        balance = leer_fuente(f.formato, f.archivo)
        balances[f.empresa_id] = balance
        usadas = set(f.cuentas_usadas or [])
        for codigo, cta in balance.cuentas.items():
            if codigo not in usadas:
                continue
            for ident, t in cta.terceros.items():
                if t['saldo'] == 0:
                    continue
                ident = alias_c.get((f.empresa_id, ident), ident)
                ident = eq_contable.get(ident, ident)
                e = contable[ident].get((f.empresa_id, codigo))
                if e:  # el archivo trae el Id viejo y el nuevo en la misma cuenta: se suman
                    e['saldo_archivo'] += t['saldo']
                    continue
                contable[ident][(f.empresa_id, codigo)] = {
                    'empresa': f.empresa_id, 'empresa_nombre': f.empresa.nombre, 'cuenta': codigo,
                    'cuenta_nombre': cta.nombre, 'saldo_archivo': t['saldo'], 'ajustes': ZERO,
                }
                nombres_contables.setdefault(ident, t['nombre'])
    catalogo = catalogo_cuentas(conciliacion, balances)
    nombres_empresa = {f.empresa_id: f.empresa.nombre for f in fuentes}

    def clave_ident(ident, emp):
        """El Id con el que ese tercero queda en el lado contable: el corregido en Alegra y su equivalente."""
        ident = alias_c.get((emp, ident), ident)
        return eq_contable.get(ident, ident)

    def entrada(ident, emp, cuenta, nombre_cuenta):
        ident = clave_ident(ident, emp)
        e = contable[ident].get((emp, cuenta))
        if e is None:
            info = catalogo.get((emp, cuenta)) or {'empresa': emp, 'empresa_nombre': nombres_empresa.get(emp, emp),
                                                  'cuenta': cuenta, 'cuenta_nombre': nombre_cuenta}
            e = contable[ident][(emp, cuenta)] = dict(info, saldo_archivo=ZERO, ajustes=ZERO)
        return e

    # Movimientos que el archivo de cada empresa ya trae: no se vuelven a sumar en esa empresa.
    from conciliacion_terceros import incluidos as incl
    inc = incl.por_empresa(fuentes)

    # Saldos puestos a mano: para ese tercero en esa cuenta mandan sobre el archivo, que quedó desactualizado y
    # nadie va a volver a exportar. Cada uno dice además qué movimientos de la conciliación ya refleja —quien lo
    # consultó en la contabilidad los vio ahí— para no sumarlos dos veces. Sin archivo confirmado de la empresa
    # no hay lado contable al que aplicarlos.
    inc_manual = {}
    fuente_de = {f.empresa_id: f for f in fuentes if f.confirmada}
    for sm in conciliacion.saldos_manuales.select_related('created_by'):
        if sm.empresa_id not in confirmadas:
            continue
        e = entrada(sm.identificacion, sm.empresa_id, sm.cuenta, sm.cuenta_nombre)
        ids_manual = (incl.ids_de(sm.incluidos, 'ajustes'), incl.ids_de(sm.incluidos, 'facturas'),
                      incl.ids_de(sm.incluidos, 'abonos'))
        # Con un archivo más nuevo encima, el saldo a mano caduca: se sigue viendo, pero ya no manda.
        vencido, motivo = incl.caduco(sm, fuente_de.get(sm.empresa_id))
        e['manual'] = {
            'saldo': str(sm.saldo), 'archivo': str(e['saldo_archivo']), 'nota': sm.nota,
            'por': sm.created_by.get_username() if sm.created_by else '',
            'en': timezone.localtime(sm.updated_at).strftime('%d/%m/%Y %H:%M') if sm.updated_at else '',
            'con_movimientos': any(ids_manual),
            'caducado': vencido, 'motivo': motivo,
        }
        if vencido:
            continue
        e['saldo_archivo'] = sm.saldo
        inc_manual[(clave_ident(sm.identificacion, sm.empresa_id), sm.empresa_id, sm.cuenta)] = ids_manual
        nombres_contables.setdefault(clave_ident(sm.identificacion, sm.empresa_id), sm.nombre)

    def no_contado(tipo, pk, ident, emp, cuenta):
        """Si ese movimiento todavía no está en el saldo del tercero: ni en el archivo de la empresa ni en el
        saldo que alguien puso a mano para esa cuenta."""
        if emp not in confirmadas:
            return False
        if pk in inc.get(emp, incl.VACIO)[0 if tipo == 'ajuste' else 1]:
            return False
        ids = inc_manual.get((clave_ident(ident, emp), emp, cuenta))
        return not (ids and pk in (ids[0] if tipo == 'ajuste' else ids[1]))

    # Solo los ajustes aplicados: confirmados por Alegra o registrados a mano. Los pendientes no mueven saldos.
    # Y solo en empresas con archivo confirmado: sin archivo no hay saldo al que sumarlos.
    for a in conciliacion.ajustes.filter(anulado=False, journal_estado__in=AjusteConciliacion.ESTADOS_APLICADOS):
        if no_contado('ajuste', a.pk, a.origen_identificacion, a.origen_empresa_id, a.origen_cuenta):
            entrada(a.origen_identificacion, a.origen_empresa_id, a.origen_cuenta, a.origen_cuenta_nombre)['ajustes'] -= a.valor
        # Un cruce con otra cuenta solo baja el origen: la otra cuenta no hace parte de la conciliación.
        if not a.es_cruce and no_contado('ajuste', a.pk, a.destino_identificacion, a.destino_empresa_id, a.destino_cuenta):
            entrada(a.destino_identificacion, a.destino_empresa_id, a.destino_cuenta, a.destino_cuenta_nombre)['ajustes'] += a.valor

    # Facturas: cierran el anticipo. Si el cruce no está en el archivo contable, se resta de la cuenta de anticipos.
    facturas = defaultdict(list)
    from conciliacion_terceros.models import FacturaConciliacion

    def cuenta_como_facturada(fac):
        # Igual que los traslados: lo de Alegra cuenta solo cuando existe allá. Un borrador no está facturado.
        return fac.vigente and (fac.tipo != FacturaConciliacion.TIPO_ALEGRA or fac.estado == FacturaConciliacion.ESTADO_EMITIDA)

    for fac in conciliacion.facturas.select_related('empresa').prefetch_related('abonos'):
        if not cuenta_como_facturada(fac):
            continue
        facturas[alias_a.get(fac.identificacion, fac.identificacion)].append(fac)
        alegra = fac.tipo == FacturaConciliacion.TIPO_ALEGRA
        cruce_hecho = (fac.cruce_estado == FacturaConciliacion.CRUCE_REGISTRADO if alegra
                       else fac.cruce_estado != FacturaConciliacion.CRUCE_NO_APLICA)
        if cruce_hecho and fac.cruce_cuenta and no_contado('factura', fac.pk, fac.identificacion, fac.empresa_id, fac.cruce_cuenta):
            entrada(fac.identificacion, fac.empresa_id, fac.cruce_cuenta, fac.cruce_cuenta_nombre)['ajustes'] -= fac.valor_cruce
    # Facturas registradas en conciliaciones anteriores (con fecha hasta este corte): el negocio ya se facturó, así que
    # Andinasoft ya no lo espera. Su cruce, si se hizo, ya viene en el archivo de esta conciliación: no se resta otra vez.
    anteriores = FacturaConciliacion.objects.filter(conciliacion__fecha_corte__lt=corte, fecha__lte=corte) \
        .exclude(conciliacion=conciliacion).select_related('conciliacion').prefetch_related('abonos')
    for fac in anteriores:
        if cuenta_como_facturada(fac):
            fac.de_otra_conciliacion = True
            facturas[alias_a.get(fac.identificacion, fac.identificacion)].append(fac)
    # Recibos abonados a facturas que quedaron con saldo: salen del anticipo igual que el cruce inicial. Cuentan los de
    # recibos que este corte ya tiene (o hasta donde se releyó el negocio); los de después son del corte siguiente.
    leido_hasta = {(r.proyecto, str(r.negocio_ref)): max(corte, r.hasta) for r in conciliacion.recaudos_releidos.all()}
    for fac in (x for fs in facturas.values() for x in fs):
        fac.abonos_corte = ZERO
        if not fac.es_parcial:
            continue
        limite = leido_hasta.get((fac.proyecto, str(fac.negocio_ref)), corte)
        for ab in fac.abonos.all():
            if ab.estado != ab.ESTADO_REGISTRADO or ab.fecha > limite:
                continue
            fac.abonos_corte += ab.valor
            ids = inc_manual.get((clave_ident(fac.identificacion, fac.empresa_id), fac.empresa_id, ab.cuenta))
            ya = ab.pk in ids[2] if ids else incl.abono_en_archivo(ab, fuente_de.get(fac.empresa_id), corte)
            if fac.empresa_id in confirmadas and not ya:
                entrada(fac.identificacion, fac.empresa_id, ab.cuenta, ab.cuenta_nombre)['ajustes'] -= ab.valor

    # Lado Andinasoft: negocios de todos los proyectos, con los que alguien volvió a leer después del corte.
    negocios = _aplicar_releidos(conciliacion, _negocios(conciliacion, usar_cache))
    por_tercero = defaultdict(list)
    pagador_de = defaultdict(list)
    partes = {}
    for n in negocios:
        partes[id(n)] = _participacion(n)
        for t in n['titulares']:
            por_tercero[t].append(n)
        for t in n['pagadores']:
            pagador_de[t].append(n)
    nombres_locales = {k: v[1] for k, v in identificaciones_andina().items()}
    escrituras = _escrituraciones(negocios)

    lineas = {}
    for ident in set(contable) | set(facturas) | {t for t, ns in por_tercero.items() if any(_suma(n) and n['total'] for n in ns)}:
        refs = por_tercero.get(ident, [])
        lado_a, esperado, capital, intereses = [], ZERO, ZERO, ZERO
        por_facturar = {}  # por negocio: [intereses, lo recaudado que Andinasoft no repartió en cuotas]
        for n in refs:
            p = partes[id(n)]
            valor = p['total'][ident]
            suma = _suma(n)
            if suma:
                esperado += valor
                capital += p['capital'][ident]
                intereses += p['intereses'][ident]
                por_facturar[(n['proyecto'], str(n['ref']))] = [
                    p['intereses'][ident], valor - p['capital'][ident] - p['intereses'][ident]]
            lado_a.append({
                'proyecto': n['proyecto'], 'ref': n['ref'], 'situacion': n['situacion'], 'situacion_label': SIT_LABEL.get(n['situacion'], n['situacion']),
                'estado': n['estado'], 'origen': n['origen'], 'fecha_desistimiento': n['fecha_desistimiento'],
                'titulares': n['titulares'], 'total_negocio': str(n['total']), 'valor': str(valor), 'suma': suma,
                'capital': str(p['capital'][ident]), 'intereses': str(p['intereses'][ident]),
                'no_radicado': str(n['no_radicado']), 'pagadores': n['pagadores'], 'cesiones': n['cesiones'],
                'escritura': escrituras.get((n['proyecto'], str(n['ref']))),
                'novada_a': n.get('novada_a', ''), 'novada_proyecto': n.get('novada_a_proyecto', ''), 'novada_ref': n.get('novada_a_ref', ''),
                'solo_por_novacion': bool(n.get('solo_por_novacion')), 'releido': n.get('releido'),
            })
        for fac in facturas.get(ident, []):
            # Lo que la factura saca del anticipo —el cruce y los recibos abonados después; lo que siga por cobrar no ha
            # salido de ahí— más los intereses que ya se habían facturado antes de la conciliación.
            int_fac = min(fac.valor_intereses, fac.valor_cruce)
            cap_fac = fac.valor_cruce - int_fac + fac.abonos_corte
            facturado = cap_fac + int_fac + fac.intereses_previos
            por_cobrar = fac.total - cap_fac - int_fac - fac.pagado_fuera if fac.es_parcial else ZERO
            # Lo facturado por encima de los intereses sale primero de lo que Andinasoft no repartió en cuotas: así
            # no aparecen intereses en negativo que nadie facturó de más.
            int_total, resta = int_fac + fac.intereses_previos, por_facturar.get((fac.proyecto, str(fac.negocio_ref)))
            if resta:
                sin_repartir = min(max(int_total - max(resta[0], ZERO), ZERO), max(resta[1], ZERO))
                int_total -= sin_repartir
                resta[0] -= int_total
                resta[1] -= sin_repartir
            esperado -= facturado
            capital -= cap_fac
            intereses -= int_total
            lado_a.append({
                'proyecto': fac.proyecto,
                'ref': f'Factura {fac.numero or "(sin número)"}' + (' + intereses facturados antes' if fac.intereses_previos else '')
                       + (f' · por cobrar {_fmt(por_cobrar)}' if por_cobrar > 0 else '')
                       + (f' · conciliación al {fac.conciliacion.fecha_corte:%d/%m/%Y}' if getattr(fac, 'de_otra_conciliacion', False) else ''),
                'de_otra_conciliacion': bool(getattr(fac, 'de_otra_conciliacion', False)),
                'situacion': 'factura',
                'situacion_label': 'Facturado', 'estado': fac.get_estado_display(), 'origen': fac.get_tipo_display(),
                'fecha_desistimiento': '', 'titulares': [ident], 'total_negocio': str(-facturado), 'valor': str(-facturado),
                'suma': True, 'capital': str(-cap_fac), 'intereses': str(-int_total),
                'facturado': str(fac.total + fac.intereses_previos), 'por_cobrar': str(por_cobrar),
                'intereses_previos': str(fac.intereses_previos), 'no_radicado': '0',
                'pagadores': [], 'cesiones': [], 'factura_id': fac.pk, 'negocio_ref': fac.negocio_ref,
            })
        lado_c = []
        for e in sorted(contable.get(ident, {}).values(), key=lambda e: (e['empresa_nombre'], e['cuenta'])):
            e['saldo'] = e['saldo_archivo'] + e['ajustes']
            lado_c.append(e)
        saldo_c = sum((c['saldo'] for c in lado_c), ZERO)
        dif = saldo_c - esperado
        l = ConciliacionLinea(
            identificacion=ident, nombre=nombres_contables.get(ident) or nombres_locales.get(ident, ''),
            saldo_andina=esperado, saldo_contable=saldo_c, diferencia=dif, capital=capital, intereses=intereses,
            negocios=lado_a, alertas=[], sugerencia={},
            cuentas=[dict(c, saldo=str(c['saldo']), saldo_archivo=str(c['saldo_archivo']), ajustes=str(c['ajustes'])) for c in lado_c],
        )
        l.estado = estado_base(l, tol)
        _observaciones(l, refs, tol, corte, pagador_de.get(ident, []))
        lineas[ident] = l

    _regla_adjudicacion(lineas, negocios, partes, tol)
    _regla_mismo_numero(lineas)
    _regla_mismo_valor(lineas, tol)
    _regla_nombre(lineas)
    return balances, list(lineas.values()), catalogo, sin_movimiento(negocios, lineas, nombres_locales)


PASOS_ESCRITURA = (  # (paso, campo con la fecha) en el orden del módulo de escrituración
    ('firma_cliente', 'fecha_firma_cliente'),
    ('factura_notaria', 'fecha_factura_notaria'),
    ('firma_empresa', 'fecha_firma_empresa'),
    ('carga_escritura', 'fecha_carga_escritura'),
    ('registro', 'fecha_registro'),
    ('facturado', 'fecha_facturado'),
)


def _escrituraciones(negocios):
    """Pasos de escrituración de cada ADJ (módulo de promesas) con su fecha: {(proyecto, adj): {...}}.
    Se lee en cada cálculo (no se cachea con la foto de Andinasoft) para que refleje cambios recientes."""
    from andinasoft import promesas_service
    from andinasoft.models import PromesaCumplimiento

    refs = {(n['proyecto'], str(n['ref'])) for n in negocios if str(n['ref']).upper().startswith('ADJ')}
    if not refs:
        return {}
    labels = dict(PromesaCumplimiento.PASO_CHOICES)
    out = {}
    try:
        for c in PromesaCumplimiento.objects.filter(proyecto_id__in={p for p, _ in refs}):
            if (c.proyecto_id, c.adj) not in refs:
                continue
            hechos = promesas_service.hechos_from_cumplimiento(c)
            out[(c.proyecto_id, c.adj)] = {
                'actual': labels.get(c.paso_escritura_actual, c.paso_escritura_actual),
                'completa': promesas_service.escritura_completa(hechos),
                'fecha_escritura': c.fecha_escritura_real.isoformat() if c.fecha_escritura_real else '',
                'pasos': [{'codigo': paso, 'label': labels.get(paso, paso), 'hecho': paso in hechos,
                           'fecha': getattr(c, campo).isoformat() if getattr(c, campo) else ''}
                          for paso, campo in PASOS_ESCRITURA],
            }
    except Exception:
        logger.exception('No se pudieron leer los pasos de escrituración')
    return out


def estado_base(l, tol):
    """Estado según los saldos, sin tener en cuenta la revisión."""
    if abs(l.diferencia) <= tol:
        return ConciliacionLinea.ESTADO_CUADRADO
    if l.saldo_andina == 0:
        return ConciliacionLinea.ESTADO_SOLO_CONTABLE
    if l.saldo_contable == 0:
        return ConciliacionLinea.ESTADO_SOLO_ANDINA
    return ConciliacionLinea.ESTADO_DIFERENCIA


ALERTA_JUSTIFICACION = 'justificacion_desactualizada'


def aplicar_justificacion(l, tol):
    """Revisión «justificado»: la línea cuadra con justificación solo si la diferencia sigue siendo la aceptada.
    Si cambió (archivo nuevo, traslado, factura…), vuelve a su estado con un aviso. Devuelve el estado."""
    l.alertas = [a for a in (l.alertas or []) if a.get('codigo') != ALERTA_JUSTIFICACION]
    base = estado_base(l, tol)
    l.estado = base
    if (l.revision == ConciliacionLinea.REVISION_JUSTIFICADO and l.justificado_valor is not None
            and base != ConciliacionLinea.ESTADO_CUADRADO):
        if abs(l.diferencia - l.justificado_valor) <= tol:
            l.estado = ConciliacionLinea.ESTADO_JUSTIFICADO
        else:
            l.alertas.append(_alerta(ALERTA_JUSTIFICACION,
                                     f'La justificación cubre {_fmt(l.justificado_valor)} pero la diferencia es {_fmt(l.diferencia)}: '
                                     f'quedan {_fmt(l.diferencia - l.justificado_valor)} sin explicar (o la diferencia cambió desde que se justificó).'))
    return l.estado


def _observaciones(l, refs, tol, corte, pagador_de):
    obs, alertas = [], []
    cuadra = l.estado == ConciliacionLinea.ESTADO_CUADRADO
    if l.estado == ConciliacionLinea.ESTADO_DIFERENCIA and l.intereses > 0:
        if abs(l.saldo_contable - l.capital) <= tol:
            obs.append(f'La contabilidad coincide solo con el capital: intereses por {_fmt(l.intereses)} no están en las cuentas (¿facturados?).')
            l.sugerencia = {'regla': 'solo_capital'}
        elif l.capital < l.saldo_contable < l.saldo_andina:
            obs.append(f'La contabilidad tiene todo el capital y {_fmt(l.saldo_contable - l.capital)} de los {_fmt(l.intereses)} '
                       f'de intereses: faltan {_fmt(-l.diferencia)}, que suelen ser intereses ya facturados antes.')
            l.sugerencia = {'regla': 'intereses_parciales'}

    sits = {n['situacion'] for n in refs}
    if l.saldo_contable != 0 and refs and sits <= set(NO_SUMAN):
        alertas.append(_alerta('aplicar_desistimiento', 'Desistido o anulado en Andinasoft con saldo en contabilidad: aplicar el desistimiento ('
                               + ', '.join(f'{n["proyecto"]} {n["ref"]} {n["fecha_desistimiento"]}'.strip() for n in refs) + ').'))
    if l.saldo_contable != 0 and not refs:
        ex = sorted({f'{n["proyecto"]} {n["ref"]}' for n in pagador_de})
        if ex:
            alertas.append(_alerta('ex_titular', f'Aparece como tercero en recibos de {", ".join(ex)} pero hoy no es titular (posible cesión).'))
        else:
            alertas.append(_alerta('sin_negocio', 'Sin negocios en Andinasoft.'))

    for n in refs:
        for f in n['cesiones']:
            if f > corte.isoformat():
                alertas.append(_alerta('cesion_posterior', f'{n["ref"]}: cesión registrada el {f}, después del corte; el saldo puede estar en el titular anterior.'))
            elif not cuadra:
                alertas.append(_alerta('cesion_registrada', f'{n["ref"]}: cesión registrada el {f}.'))
        if n['pagadores'] and not cuadra:
            alertas.append(_alerta('pagador_distinto', f'{n["ref"]}: hay recibos a nombre de {", ".join(n["pagadores"])}, que no es titular hoy.'))
        if n['situacion'] == SIT_VENTA_PENDIENTE and n['no_radicado'] == 0 and l.saldo_contable != 0 and l.saldo_andina == 0:
            alertas.append(_alerta('venta_sin_recaudo', f'{n["ref"]}: venta sin adjudicar sin recaudo no radicado en Andinasoft; '
                                                        f'el saldo contable no tiene otro negocio que lo explique.'))
        if n['situacion'] == SIT_VENTA_ANULADA and n['no_radicado'] > 0:
            alertas.append(_alerta('venta_anulada_con_saldo', f'{n["ref"]}: venta anulada con {_fmt(n["no_radicado"])} de recaudo no radicado '
                                                              f'(¿devolución pendiente?).'))
    vistos = set()
    for a in alertas:
        if a['texto'] not in vistos:
            vistos.add(a['texto'])
            l.alertas.append(a)
    l.observacion = ' '.join(obs)


def _abierta(l):
    return l.estado != ConciliacionLinea.ESTADO_CUADRADO


def _regla_adjudicacion(lineas, negocios, partes, tol):
    """La adjudicación cuadra sumando a todos sus titulares, pero el saldo está mal repartido entre ellos."""
    for n in negocios:
        if not _suma(n) or len(n['titulares']) < 2:
            continue
        ls = [lineas.get(t) for t in n['titulares']]
        if any(x is None for x in ls) or not any(_abierta(x) for x in ls):
            continue
        # Solo si los titulares no tienen otros negocios que sumen (si no, la suma no es comparable).
        if any(sum(1 for r in x.negocios if r['suma'] and r.get('situacion') != 'factura') != 1 for x in ls):
            continue
        suma_c = sum((x.saldo_contable for x in ls), ZERO)
        if abs(suma_c - n['total']) > tol:
            continue
        traslados = [{'identificacion': x.identificacion, 'nombre': x.nombre, 'ajuste': str(-x.diferencia)}
                     for x in ls if abs(x.diferencia) > tol]
        for x in ls:
            if not _abierta(x):
                continue
            x.observacion = (x.observacion + ' ' if x.observacion else '') + (
                f'{n["ref"]} cuadra en conjunto ({_fmt(suma_c)}) pero el saldo está mal repartido entre sus {len(ls)} titulares.')
            x.sugerencia = {'regla': 'adjudicacion_conjunta', 'adj': n['ref'], 'traslados': traslados}


def clave_numero(ident):
    """Clave para reconocer el mismo tercero escrito distinto: solo los dígitos y, si es un NIT con el dígito de
    verificación pegado, sin él. Así «CE504122» y «504122» caen juntos, y «901472227-8» con «901472227»."""
    from conciliacion_terceros.correccion import digito_verificacion
    d = re.sub(r'\D', '', ident or '')
    if len(d) == 10 and d[0] in '89' and digito_verificacion(d[:-1]) == int(d[-1]):
        return d[:-1]
    return d


def _regla_mismo_numero(lineas):
    """El mismo tercero escrito distinto en cada lado: con el tipo de documento pegado (CE504122 contra 504122) o con
    el dígito de verificación del NIT (901472227-8 contra 901472227). No es un traslado de saldo: o se enlazan los dos
    Id (el de Andinasoft se deja como está) o se corrige la identificación en Andinasoft."""
    por_numero = defaultdict(list)
    for x in lineas.values():
        clave = clave_numero(x.identificacion)
        if len(clave) >= 4:
            por_numero[clave].append(x)
    for clave, grupo in por_numero.items():
        if len(grupo) < 2 or not any(_abierta(x) for x in grupo):
            continue
        for x in grupo:
            otros = [o for o in grupo if o is not x]
            x.alertas = list(x.alertas) + [_alerta('mismo_numero', 'Mismo tercero con el Id escrito distinto: ' + ', '.join(
                f'{o.identificacion} {o.nombre} (Andinasoft {_fmt(o.saldo_andina)}, contabilidad {_fmt(o.saldo_contable)})'.strip()
                for o in otros) + '. No es un traslado de saldo: enlázalos o corrige la identificación.')]
            sug = dict(x.sugerencia or {}, regla='mismo_numero', contrapartes=[o.identificacion for o in otros])
            # Con el Id limpio (sin letras ni dígito de verificación) la conciliación los une en una sola línea.
            correcto = next((o.identificacion for o in grupo if o.identificacion == clave), '')
            if correcto and x.identificacion != correcto:
                sug['correcto'] = correcto
            # Enlazar: este tercero es de Andinasoft y el otro solo existe en contabilidad.
            if x.saldo_andina or x.negocios:
                contable = next((o.identificacion for o in otros if not o.negocios and o.saldo_contable), '')
                if contable:
                    sug['equivalente'] = contable
            x.sugerencia = sug


def _regla_mismo_valor(lineas, tol):
    """Otro tercero sin conciliar con la diferencia opuesta: posible cesión no registrada o tercero errado."""
    abiertas = [x for x in lineas.values() if _abierta(x)
                and (x.sugerencia or {}).get('regla') not in ('adjudicacion_conjunta', 'mismo_numero')]
    sobrantes = [x for x in abiertas if x.diferencia > tol]
    faltantes = [x for x in abiertas if x.diferencia < -tol]
    for s in sobrantes:
        candidatos = [f for f in faltantes if abs(s.diferencia + f.diferencia) <= tol]
        if not candidatos:
            continue

        def score(f):
            refs_f = {r['ref'] for r in f.negocios}
            pag = any(s.identificacion in r.get('pagadores', []) for r in f.negocios)
            return (2 if pag else 0) + (1 if refs_f & {r['ref'] for r in s.negocios} else 0)

        candidatos.sort(key=score, reverse=True)
        top = candidatos[:3]
        texto = ', '.join(f'{c.identificacion} {c.nombre}'.strip() for c in top)
        s.sugerencia = {'regla': 'mismo_valor', 'contrapartes': [c.identificacion for c in top],
                        'traslados': [{'desde': s.identificacion, 'hacia': top[0].identificacion, 'valor': str(s.diferencia)}]}
        s.observacion = (s.observacion + ' ' if s.observacion else '') + (
            f'Le sobran {_fmt(s.diferencia)} y a {texto} le falta el mismo valor: posible cesión no registrada o tercero errado.')
        for c in top:
            c.sugerencia = c.sugerencia or {}
            c.sugerencia.setdefault('regla', 'mismo_valor')
            c.sugerencia.setdefault('contrapartes', [])
            if s.identificacion not in c.sugerencia['contrapartes']:
                c.sugerencia['contrapartes'].append(s.identificacion)
            c.observacion = (c.observacion + ' ' if c.observacion else '') + (
                f'Le faltan {_fmt(-c.diferencia)} y {s.identificacion} {s.nombre} tiene ese valor de más en contabilidad.')


def _regla_nombre(lineas):
    """Tercero solo en contabilidad con nombre parecido a uno solo en Andinasoft: posible identificación errada."""
    solo_c = [x for x in lineas.values() if x.estado == ConciliacionLinea.ESTADO_SOLO_CONTABLE]
    tok_b = [(x, _tokens(x.nombre)) for x in lineas.values() if x.estado == ConciliacionLinea.ESTADO_SOLO_ANDINA]
    for a in solo_c:
        ta = _tokens(a.nombre)
        if len(ta) < 2:
            continue
        parecidos = [x for x, tb in tok_b if len(ta & tb) >= 2]
        if parecidos:
            a.alertas = list(a.alertas) + [_alerta('nombre_parecido', 'Nombre parecido a tercero solo en Andinasoft: ' + ', '.join(
                f'{x.identificacion} {x.nombre} ({_fmt(x.saldo_andina)})' for x in parecidos[:3]))]


# ---------------------------------------------------------------------------
# Persistencia
# ---------------------------------------------------------------------------

def _resumen(lineas, balances, fuentes):
    """Totales por empresa/cuenta (lado contable) y por proyecto (lado Andinasoft)."""
    cuentas, proyectos, estados = {}, {}, defaultdict(int)
    for l in lineas:
        estados[l.estado] += 1
        for c in l.cuentas:
            k = (c['empresa'], c['cuenta'])
            r = cuentas.setdefault(k, {'empresa': c['empresa'], 'empresa_nombre': c['empresa_nombre'], 'cuenta': c['cuenta'],
                                       'cuenta_nombre': c['cuenta_nombre'], 'saldo': ZERO, 'terceros': 0})
            r['saldo'] += Decimal(c['saldo'])
            r['terceros'] += 1
        for n in l.negocios:
            if not n['suma']:
                continue
            r = proyectos.setdefault(n['proyecto'], {'proyecto': n['proyecto'], 'valor': ZERO, 'terceros': 0})
            r['valor'] += Decimal(n['valor'])
            r['terceros'] += 1
    return {
        'cuentas': [dict(r, saldo=str(r['saldo'])) for r in sorted(cuentas.values(), key=lambda r: (r['empresa_nombre'], r['cuenta']))],
        'proyectos': [dict(r, valor=str(r['valor'])) for r in sorted(proyectos.values(), key=lambda r: r['proyecto'])],
        'estados': dict(estados),
        'total_andina': str(sum((l.saldo_andina for l in lineas), ZERO)),
        'total_contable': str(sum((l.saldo_contable for l in lineas), ZERO)),
    }


def _resolver_alias(d):
    """Encadena correcciones (X→Y y luego Y→Z quedan X→Z)."""
    out = {}
    for k in d:
        v, vistos = d[k], {k}
        while v in d and v not in vistos:
            vistos.add(v)
            v = d[v]
        out[k] = v
    return out


def identificaciones_andina():
    """Clientes de Andinasoft por su Id normalizado: {normalizado: (Id tal como está guardado, nombre)}.

    Muchos Id traen puntos, guiones o espacios («901472227-8»). La conciliación compara normalizado, pero el nombre
    del tercero y las correcciones necesitan el Id tal como está guardado, o no lo encuentran."""
    out = {}
    for pk, nombre in clientes.objects.values_list('pk', 'nombrecompleto'):
        pk = str(pk or '')
        k = norm_ident(pk)
        if not k:
            continue
        previo = out.get(k)
        # Si el mismo número está con varias grafías, manda el que ya está limpio, y entre sucios el que tenga nombre.
        if previo is None or (pk == k and previo[0] != k) or (not previo[1] and nombre):
            out[k] = (pk, nombre or '')
    return out


def equivalencias():
    """Terceros cuyo Id en contabilidad es otro (Alegra no admite letras). ({contable: andinasoft}, {andinasoft: contable})."""
    from conciliacion_terceros.models import EquivalenciaIdentificacion
    pares = list(EquivalenciaIdentificacion.objects.values_list('identificacion', 'identificacion_contable'))
    return {c: a for a, c in pares}, {a: c for a, c in pares}


def alias_identificaciones():
    """Identificaciones corregidas vigentes (no revertidas):
    - contable: {(empresa, errado): correcto} donde también se corrigió el contacto en Alegra (el archivo cargado
      antes de la corrección aún trae el Id viejo);
    - andina: {errado: correcto} si la corrección quedó ejecutada en Andinasoft."""
    from conciliacion_terceros.models import CorreccionIdentificacion
    contable, andina = {}, {}
    for c in CorreccionIdentificacion.objects.exclude(estado=CorreccionIdentificacion.ESTADO_REVERTIDA).order_by('created_at'):
        # El Id errado puede estar guardado con puntos o guiones; aquí se compara contra líneas y archivos ya normalizados.
        errado, correcto = norm_ident(c.id_errado), norm_ident(c.id_correcto)
        if c.estado == CorreccionIdentificacion.ESTADO_EJECUTADA:
            andina[errado] = correcto
        for a in c.alegra or []:
            if a.get('estado') == 'ok' and a.get('accion') == 'corregir_contacto':
                contable[(a['empresa'], errado)] = correcto
    andina = _resolver_alias(andina)
    por_empresa = defaultdict(dict)
    for (emp, x), y in contable.items():
        por_empresa[emp][x] = y
    contable = {(emp, x): y for emp, d in por_empresa.items() for x, y in _resolver_alias(d).items()}
    return contable, andina


# Lo que calcula el motor; la revisión (revision, nota, revisado_por, revisado_en) es del usuario y no se toca.
CAMPOS_CALCULADOS = ['nombre', 'saldo_andina', 'saldo_contable', 'diferencia', 'capital', 'intereses', 'estado',
                     'negocios', 'cuentas', 'alertas', 'observacion', 'sugerencia']


def ejecutar(conciliacion, usar_cache=False):
    """Calcula y guarda una línea por tercero. Actualiza las líneas que ya existen (mismo id, así una revisión que
    se esté guardando en paralelo no se pierde ni da 404), crea las nuevas y borra las que ya no aparecen."""
    from conciliacion_terceros.models import Conciliacion

    balances, lineas, catalogo, sueltos = calcular(conciliacion, usar_cache=usar_cache)
    tol = Decimal(conciliacion.tolerancia)
    _, alias_a = alias_identificaciones()
    fuentes = list(conciliacion.fuentes.all())
    with transaction.atomic():
        Conciliacion.objects.select_for_update().filter(pk=conciliacion.pk).first()  # un recálculo a la vez
        existentes = {e.identificacion: e for e in conciliacion.lineas.all()}
        idents = {l.identificacion for l in lineas}
        crear, actualizar, heredan = [], [], []
        for l in lineas:
            l.conciliacion = conciliacion
            e = existentes.get(l.identificacion)
            if e is not None:
                l.pk = e.pk
                l.revision, l.nota, l.revisado_por_id, l.revisado_en = e.revision, e.nota, e.revisado_por_id, e.revisado_en
                l.justificado_valor = e.justificado_valor
            # Id corregido: la línea del Id viejo desaparece y su revisión pasa a la del nuevo (las notas se juntan).
            for x, y in alias_a.items():
                p = existentes.get(x)
                if y != l.identificacion or p is None or x in idents:
                    continue
                if p.revision == ConciliacionLinea.REVISION_PENDIENTE and not p.nota:
                    continue
                if l.revision == ConciliacionLinea.REVISION_PENDIENTE:
                    l.revision, l.revisado_por_id, l.revisado_en = p.revision, p.revisado_por_id, p.revisado_en
                    l.justificado_valor = p.justificado_valor
                if p.nota:
                    l.nota = (l.nota + '\n' if l.nota else '') + f'[Id anterior {x}] {p.nota}'
                if e is not None:
                    heredan.append(l)
            aplicar_justificacion(l, tol)
            (actualizar if e is not None else crear).append(l)
        conciliacion.lineas.exclude(identificacion__in=idents).delete()
        ConciliacionLinea.objects.bulk_update(actualizar, CAMPOS_CALCULADOS, batch_size=300)
        if heredan:
            ConciliacionLinea.objects.bulk_update(heredan, ['revision', 'nota', 'revisado_por', 'revisado_en', 'justificado_valor'])
        ConciliacionLinea.objects.bulk_create(crear, batch_size=500)
        conciliacion.resumen = dict(
            _resumen(lineas, balances, fuentes), calculado_en=timezone.now().isoformat(),
            catalogo=sorted(catalogo.values(), key=lambda c: (c['empresa_nombre'], c['cuenta'])),
            sin_movimiento=sueltos,
        )
        conciliacion.save(update_fields=['resumen', 'updated_at'])
    return conciliacion
