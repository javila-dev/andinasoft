"""Abono a capital: paga lo vencido, crea la cuota CO y recalcula el plan.

Lo usan el recibo nuevo (`_guardar_recaudo`) y la reaplicación de recaudos.

Reglas que mantiene:
- El capital total del plan no cambia: lo que entra como cuota CO sale de las cuotas
  futuras. El plan conserva su propio total aunque no coincida con
  `adjudicacion.valor` (hay contratos con diferencias de redondeo o de negociación);
  en ese caso se avisa pero no se toca la diferencia.
- El usuario elige qué baja: el tiempo (misma cuota; las cuotas que sobran se eliminan)
  o el valor de la cuota (mismas fechas). Al bajar el valor solo cambian las cuotas de
  financiación (FN), salvo que el abono cubra todo lo que ellas deben.
- Si el plan tiene mensuales (FN) y extraordinarias (CE), cada grupo liquida su interés
  sobre su propio saldo y se recalcula por separado. El usuario elige el alcance: el
  abono baja todo en proporción, o solo las mensuales.
- Lo vencido siempre se paga primero. La cuota del mes que aún no vence solo se paga si
  el usuario lo pide; si no, entra al recálculo como cualquier cuota futura.
- Lo ya pagado en una cuota futura (anticipos) se respeta: esa cuota nunca queda con
  capital o interés por debajo de lo recaudado.
- Al desvincular el recibo de un abono, el plan vuelve a como estaba antes (desde el
  respaldo que se tomó al aplicarlo). Si no volviera, reaplicarlo lo descontaría dos veces.
- El abono nunca supera el capital pendiente; el excedente se devuelve para que el
  llamador lo registre como saldo a favor.

`plan_pagos` es MyISAM: `transaction.atomic` revierte los recaudos (InnoDB) pero no el
plan. Si algo falla, el plan se restaura desde la foto tomada al inicio, después de
salir del bloque atómico.
"""
import datetime
import logging
from decimal import Decimal

from django.db import transaction
from django.db.models import Max, Sum

from andinasoft.models import bk_bfchangeplan, bk_planpagos
from andinasoft.ajuste_capital_service import backup_plan_y_recaudos
from andinasoft.shared_models import Adjudicacion, PlanPagos, Recaudos, saldos_adj, usuario_corto

logger = logging.getLogger(__name__)

TOLERANCIA = Decimal('1')  # pesos, por redondeos
CERO = Decimal('0')

REDUCIR_TIEMPO = 'tiempo'
REDUCIR_CUOTA = 'cuota'
MODALIDADES = (REDUCIR_TIEMPO, REDUCIR_CUOTA)

ALCANCE_TODAS = 'todas'
ALCANCE_MENSUALES = 'mensuales'
ALCANCES = (ALCANCE_TODAS, ALCANCE_MENSUALES)


class AbonoCapitalError(Exception):
    """El abono no se aplicó; el plan y los recaudos quedaron como estaban."""

    def __init__(self, mensaje, errores=None):
        super().__init__(mensaje)
        self.errores = errores or []


def _d(valor):
    return Decimal(str(valor or 0))


def _sin_sf(qs):
    return qs.exclude(tipocta='SF').exclude(idcta__startswith='SF')


def _a_fecha(valor):
    if isinstance(valor, datetime.datetime):
        return valor.date()
    return valor


# ---------------------------------------------------------------------------
# Cálculos puros (sin BD)
# ---------------------------------------------------------------------------

def distribuir_en_vencidas(cuotas, valor):
    """Reparte `valor` en las cuotas vencidas: mora, luego interés, luego capital.

    `cuotas`: dicts con idcta, saldocapital, saldointcte, mora (ya con condonación).
    Retorna (lineas, sobrante); cada línea trae capital/interes/mora pagados.
    """
    disponible = _d(valor)
    lineas = []
    for cuota in cuotas:
        if disponible <= 0:
            break
        pagos = {}
        for campo, pendiente in (('mora', cuota['mora']),
                                 ('interes', cuota['saldointcte']),
                                 ('capital', cuota['saldocapital'])):
            pendiente = max(_d(pendiente), CERO)
            pagado = min(disponible, pendiente)
            pagos[campo] = pagado
            disponible -= pagado
        if pagos['mora'] > 0 or pagos['interes'] > 0 or pagos['capital'] > 0:
            lineas.append({'idcta': cuota['idcta'], **pagos})
    return lineas, disponible


def recalcular_cuotas(cuotas, pendiente, tasa):
    """Redistribuye `pendiente` (capital que queda tras el abono) en las cuotas vivas.

    `cuotas`: dicts ordenados por fecha con idcta, cuota, intcte (originales) y
    rcdocapital, rcdointcte (lo ya recaudado en cada una).

    Amortización con cuota fija: el interés de cada cuota se calcula sobre el capital
    que se debía al empezar ese periodo, que incluye lo que ya se anticipó a esa cuota.
    Retorna (cambios, sobrante): cambios = [('update', idcta, capital, intcte, cuota)
    | ('delete', idcta)]. `sobrante` > 0 significa que las cuotas no alcanzaron.
    """
    tasa = _d(tasa)
    restante = _d(pendiente)
    cambios = []
    for cta in cuotas:
        pagado_cap = _d(cta['rcdocapital'])
        pagado_int = _d(cta['rcdointcte'])

        if restante <= 0:
            if pagado_cap > 0 or pagado_int > 0:
                # Se deja la cuota con lo que ya se pagó; no se borra un recaudo.
                cambios.append(('update', cta['idcta'], pagado_cap, pagado_int, pagado_cap + pagado_int))
            else:
                cambios.append(('delete', cta['idcta']))
            continue

        if _d(cta['intcte']) > 0:
            interes = Decimal(round((restante + pagado_cap) * tasa))
        else:
            interes = CERO
        interes = max(interes, pagado_int)

        capital = _d(cta['cuota']) - interes
        capital_nuevo = capital - pagado_cap  # lo que esta cuota aporta a `restante`

        if capital_nuevo >= restante:
            capital = pagado_cap + restante
            cambios.append(('update', cta['idcta'], capital, interes, capital + interes))
            restante = CERO
        elif capital_nuevo <= 0:
            raise AbonoCapitalError(
                f'La cuota {cta["idcta"]} no alcanza a cubrir su interés con el nuevo saldo; '
                'el plan no se puede recalcular automáticamente.'
            )
        else:
            cambios.append(('update', cta['idcta'], capital, interes, _d(cta['cuota'])))
            restante -= capital_nuevo
    return cambios, restante


def _es(cta, tipo):
    return str(cta['idcta']).startswith(tipo)


def _falta_capital(cuotas):
    return sum((max(_d(c['capital']) - _d(c['rcdocapital']), CERO) for c in cuotas), CERO)


def _bajar_en_proporcion(cuotas, objetivo):
    """Baja lo que falta de cada cuota (capital e interés) en la misma proporción, hasta
    que el capital pendiente sume `objetivo`."""
    debe = _falta_capital(cuotas)
    factor = objetivo / debe if debe > 0 else CERO
    aportes, intereses = {}, {}
    for cta in cuotas:
        falta_int = max(_d(cta['intcte']) - _d(cta['rcdointcte']), CERO)
        intereses[cta['idcta']] = Decimal(round(falta_int * factor))
        valor = Decimal(round((_falta_capital([cta]) + falta_int) * factor))
        aportes[cta['idcta']] = max(valor - intereses[cta['idcta']], CERO)
    # Los pesos del redondeo quedan en la última cuota (o en las anteriores si no caben).
    diferencia = objetivo - sum(aportes.values(), CERO)
    for cta in reversed(cuotas):
        ajuste = max(diferencia, -aportes[cta['idcta']])
        aportes[cta['idcta']] += ajuste
        diferencia -= ajuste

    cambios = []
    for cta in cuotas:
        capital = _d(cta['rcdocapital']) + aportes[cta['idcta']]
        interes = _d(cta['rcdointcte']) + intereses[cta['idcta']]
        if capital + interes > 0:
            cambios.append(('update', cta['idcta'], capital, interes, capital + interes))
        else:
            cambios.append(('delete', cta['idcta']))
    return cambios


def bajar_valor_cuotas(cuotas, pendiente):
    """Redistribuye `pendiente` conservando las fechas y bajando el valor de la cuota.

    En un plan de cuota fija, bajar en proporción da la cuota fija del nuevo saldo. Solo
    bajan las FN; si el abono cubre todo lo que ellas deben, bajan todas por igual.
    `cuotas`: como en `recalcular_cuotas`, más `capital`. Retorna los cambios.
    """
    abono = _falta_capital(cuotas) - _d(pendiente)
    ajustar = [c for c in cuotas if _es(c, 'FN')]
    if _falta_capital(ajustar) <= abono:
        ajustar = cuotas
    return _bajar_en_proporcion(ajustar, _falta_capital(ajustar) - abono)


def tiene_extraordinarias(cuotas):
    """True si hay mensuales y extraordinarias: toca escoger a cuáles va el abono."""
    return any(_es(c, 'CE') for c in cuotas) and any(_es(c, 'FN') for c in cuotas)


def tasa_del_plan(cuotas, tasa):
    """Tasa por cuota. Si solo quedan extraordinarias, su periodo no es mensual (suelen ser
    semestrales o anuales): se toma la que trae el plan en su próxima cuota."""
    if any(_es(c, 'FN') for c in cuotas) or not any(_es(c, 'CE') for c in cuotas):
        return _d(tasa)
    extras = [c for c in cuotas if _es(c, 'CE')]
    capital = sum((_d(c['capital']) for c in extras), CERO)
    return _d(extras[0]['intcte']) / capital if capital > 0 else _d(tasa)


def recalcular_con_extraordinarias(cuotas, pendiente, tasa, modalidad, alcance):
    """Recalcula un plan con FN y CE sin mezclar sus saldos.

    ALCANCE_TODAS reparte el abono según lo que debe cada grupo; ALCANCE_MENSUALES lo
    lleva a las FN y solo lo que sobre baja las CE. Las FN bajan según la modalidad; las CE
    conservan su fecha y bajan de valor. Las demás (cuota inicial) no se tocan, salvo que el
    abono cubra todas las FN y CE. Retorna (cambios, sobrante).
    """
    mensuales = [c for c in cuotas if _es(c, 'FN')]
    extras = [c for c in cuotas if _es(c, 'CE')]
    otras = [c for c in cuotas if not _es(c, 'FN') and not _es(c, 'CE')]
    debe_mensuales, debe_extras, debe_otras = (
        _falta_capital(g) for g in (mensuales, extras, otras))
    abono = debe_mensuales + debe_extras + debe_otras - _d(pendiente)
    a_financiacion = min(abono, debe_mensuales + debe_extras)
    a_otras = abono - a_financiacion
    if alcance == ALCANCE_TODAS and a_financiacion > 0:
        a_mensuales = Decimal(round(
            a_financiacion * debe_mensuales / (debe_mensuales + debe_extras)))
        a_mensuales = max(a_mensuales, a_financiacion - debe_extras)
    else:
        a_mensuales = a_financiacion
    a_mensuales = min(a_mensuales, debe_mensuales, a_financiacion)
    a_extras = a_financiacion - a_mensuales

    cambios, sobrante = [], CERO
    if a_mensuales > 0:
        if modalidad == REDUCIR_CUOTA:
            cambios = _bajar_en_proporcion(mensuales, debe_mensuales - a_mensuales)
        else:
            cambios, sobrante = recalcular_cuotas(mensuales, debe_mensuales - a_mensuales, tasa)
    if a_extras > 0:
        cambios += _bajar_en_proporcion(extras, debe_extras - a_extras)
    if a_otras > 0:
        cambios += _bajar_en_proporcion(otras, debe_otras - a_otras)
    return cambios, sobrante


def _valor_habitual(valores):
    """La cuota que más se repite; en empate, la primera."""
    return max(dict.fromkeys(valores), key=valores.count) if valores else CERO


def resumir_cambios(cuotas, cambios):
    """Antes y después del plan futuro, para que el usuario compare las opciones.

    `cuotas`: las de la entrada del recálculo, con `fecha`. Las que no están en `cambios`
    quedan igual.
    """
    por_id = {c['idcta']: c for c in cuotas}
    cambio_de = {c[1]: c for c in cambios}
    plan = [cambio_de.get(c['idcta']) or
            ('update', c['idcta'], _d(c['capital']), _d(c['intcte']), _d(c['cuota'])) for c in cuotas]
    siguen = [c for c in plan if c[0] == 'update'
              and (c[2] > _d(por_id[c[1]]['rcdocapital']) or c[3] > _d(por_id[c[1]]['rcdointcte']))]
    interes = sum((max(c[3] - _d(por_id[c[1]]['rcdointcte']), CERO) for c in siguen), CERO)

    def comparar(antes, despues):
        tipo = 'FN' if any(_es(c, 'FN') for c in antes) else ''
        return {
            'cuotas_antes': len(antes), 'cuotas_despues': len(despues),
            'valor_antes': _valor_habitual([_d(c['cuota']) for c in antes if _es(c, tipo)]),
            'valor_despues': _valor_habitual([c[4] for c in despues if str(c[1]).startswith(tipo)]),
            'fin_antes': antes[-1]['fecha'] if antes else None,
            'fin_despues': por_id[despues[-1][1]]['fecha'] if despues else None,
        }

    if not tiene_extraordinarias(cuotas):
        return {**comparar(cuotas, siguen), 'interes_despues': interes}
    # Con extraordinarias, las mensuales se comparan aparte para no mezclar valores.
    resumen = comparar([c for c in cuotas if _es(c, 'FN')],
                       [c for c in siguen if str(c[1]).startswith('FN')])
    ce = comparar([c for c in cuotas if _es(c, 'CE')],
                  [c for c in siguen if str(c[1]).startswith('CE')])
    return {**resumen, 'interes_despues': interes,
            'ce_cuotas': ce['cuotas_antes'],
            'ce_antes': ce['valor_antes'], 'ce_despues': ce['valor_despues']}


# ---------------------------------------------------------------------------
# Validación
# ---------------------------------------------------------------------------

# El abono solo se rechaza por lo que él mismo daña. Hay planes con descuadres viejos
# (p. ej. una cuota de 2019 pagada con $995 de más); si se validara el plan entero,
# ningún abono a capital pasaría en esas adjudicaciones. Por eso se lee el estado
# antes y después y se comparan: una cuota que ya estaba negativa o descuadrada y que
# no empeoró se avisa, no bloquea. Los descuadres de totales (plan contra saldos,
# recaudos sin cuota) siempre bloquean: con ellos el abono calcularía sobre datos malos.

SIN_ANOMALIAS = {
    'cap_plan': CERO, 'cap_saldos': CERO,
    'cap_recaudado': CERO, 'cap_rcdo_saldos': CERO,
    'descuadradas': [], 'capital_negativo': {}, 'interes_negativo': {},
}


def leer_anomalias(proyecto, adj):
    """Foto de los totales y de las cuotas con problemas del plan de `adj`."""
    plan = _sin_sf(PlanPagos.objects.using(proyecto).filter(adj=adj))
    saldos = _sin_sf(saldos_adj.objects.using(proyecto).filter(adj=adj))
    return {
        'cap_plan': plan.aggregate(s=Sum('capital'))['s'] or CERO,
        'cap_saldos': saldos.aggregate(s=Sum('capital'))['s'] or CERO,
        'cap_recaudado': Recaudos.objects.using(proyecto).filter(
            idadjudicacion=adj, estado='Aprobado'
        ).exclude(idcta__startswith='SF').aggregate(s=Sum('capital'))['s'] or CERO,
        'cap_rcdo_saldos': saldos.aggregate(s=Sum('rcdocapital'))['s'] or CERO,
        'descuadradas': [
            c.idcta for c in plan
            if abs(_d(c.capital) + _d(c.intcte) - _d(c.cuota)) > TOLERANCIA
        ],
        'capital_negativo': dict(saldos.filter(saldocapital__lt=-TOLERANCIA)
                                 .values_list('idcta', 'saldocapital')),
        'interes_negativo': dict(saldos.filter(saldointcte__lt=-TOLERANCIA)
                                 .values_list('idcta', 'saldointcte')),
    }


def _empeoraron(antes, despues):
    """Cuotas negativas nuevas, o que ya lo eran y quedaron más negativas."""
    return [idcta for idcta, saldo in despues.items()
            if idcta not in antes or _d(saldo) < _d(antes[idcta]) - TOLERANCIA]


def comparar_anomalias(antes, despues, capital_plan_antes=None):
    """Errores que causó el abono: lo nuevo o lo que empeoró respecto a `antes`."""
    antes = antes or SIN_ANOMALIAS
    errores = []

    if abs(despues['cap_plan'] - despues['cap_saldos']) > TOLERANCIA:
        errores.append({
            'code': 'CAPITAL_PLAN_MISMATCH',
            'message': (f'Capital del plan ({despues["cap_plan"]:,.0f}) no coincide con saldos '
                        f'({despues["cap_saldos"]:,.0f}).'),
            'severity': 'critical',
        })

    if capital_plan_antes is not None and abs(despues['cap_plan'] - _d(capital_plan_antes)) > TOLERANCIA:
        errores.append({
            'code': 'CAPITAL_TOTAL_CAMBIO',
            'message': (f'El capital total del plan cambió de {_d(capital_plan_antes):,.0f} '
                        f'a {despues["cap_plan"]:,.0f}.'),
            'severity': 'critical',
        })

    if abs(despues['cap_recaudado'] - despues['cap_rcdo_saldos']) > TOLERANCIA:
        errores.append({
            'code': 'CAPITAL_RECAUDADO_MISMATCH',
            'message': (f'Capital recaudado ({despues["cap_recaudado"]:,.0f}) no coincide con lo '
                        f'aplicado a cuotas del plan ({despues["cap_rcdo_saldos"]:,.0f}); '
                        'hay recaudos sin cuota.'),
            'severity': 'critical',
        })

    descuadradas = [c for c in despues['descuadradas'] if c not in antes['descuadradas']]
    if descuadradas:
        errores.append({
            'code': 'CUOTAS_DESCUADRADAS',
            'message': f'{len(descuadradas)} cuotas descuadradas (capital + interés ≠ cuota): {", ".join(descuadradas[:5])}',
            'severity': 'critical',
        })

    negativas = _empeoraron(antes['capital_negativo'], despues['capital_negativo'])
    if negativas:
        errores.append({
            'code': 'SALDO_CAPITAL_NEGATIVO',
            'message': f'Cuotas con saldo de capital negativo: {", ".join(negativas[:5])}',
            'severity': 'critical',
        })

    int_negativo = _empeoraron(antes['interes_negativo'], despues['interes_negativo'])
    if int_negativo:
        errores.append({
            'code': 'SALDO_INTERES_NEGATIVO',
            'message': f'Cuotas con saldo de interés negativo: {", ".join(int_negativo[:5])}',
            'severity': 'critical',
        })

    return errores


def avisos_previos(antes):
    """Lo que ya estaba mal antes del abono, como aviso para que se revise aparte."""
    partes = [f'{idcta} con saldo de capital {_d(saldo):,.0f}'
              for idcta, saldo in antes['capital_negativo'].items()]
    partes += [f'{idcta} con saldo de interés {_d(saldo):,.0f}'
               for idcta, saldo in antes['interes_negativo'].items()]
    if antes['descuadradas']:
        partes.append(f'cuotas descuadradas: {", ".join(antes["descuadradas"][:5])}')
    if not partes:
        return []
    return [{
        'code': 'PLAN_CON_DESCUADRES_PREVIOS',
        'message': ('El plan ya tenía descuadres antes de este abono (no los causó este recibo '
                    'y no se tocaron): ' + '; '.join(partes[:6]) + '. Revísalos aparte.'),
        'severity': 'warning',
    }]


def validar_integridad_plan(proyecto, adj, capital_plan_antes=None, antes=None):
    """Valida el plan después del abono contra la foto `antes`. Retorna (es_valido, errores)."""
    errores = comparar_anomalias(antes, leer_anomalias(proyecto, adj), capital_plan_antes)
    return len(errores) == 0, errores


# ---------------------------------------------------------------------------
# Aplicación
# ---------------------------------------------------------------------------

def _siguiente_idcta_co(proyecto, adj):
    nro = PlanPagos.objects.using(proyecto).filter(adj=adj, tipocta='CO').aggregate(
        m=Max('nrocta'))['m'] or 0
    nro += 1
    while PlanPagos.objects.using(proyecto).filter(idcta=f'CO{nro}{adj}').exists():
        nro += 1
    return nro, f'CO{nro}{adj}'


def _restaurar_plan(proyecto, adj, foto):
    PlanPagos.objects.using(proyecto).filter(adj=adj).delete()
    PlanPagos.objects.using(proyecto).bulk_create([PlanPagos(**fila) for fila in foto])


def _preparar(proyecto, adj, fecha_corte, valor, cobro_mora, pagar_cuota_mes):
    """Reparte el pago sin escribir nada. Lo usan la vista previa y la aplicación,
    para que lo que se ve al validar sea lo que se guarda."""
    saldos = list(_sin_sf(saldos_adj.objects.using(proyecto).filter(
        adj=adj, saldocuota__gt=0)).order_by('fecha', 'idcta'))
    vencidas = [c for c in saldos if c.fecha <= fecha_corte]
    del_mes = [c for c in saldos if c.fecha > fecha_corte
               and (c.fecha.year, c.fecha.month) == (fecha_corte.year, fecha_corte.month)]

    entrada = []
    for cuota in vencidas:
        datos = PlanPagos.objects.using(proyecto).get(idcta=cuota.idcta).mora(dia_pago=fecha_corte)
        mora = Decimal(round(_d(datos.get('valor')) * cobro_mora)) if cobro_mora > 0 else CERO
        entrada.append({'idcta': cuota.idcta, 'saldocapital': cuota.saldocapital,
                        'saldointcte': cuota.saldointcte, 'mora': mora,
                        'saldomora': cuota.saldomora, 'fecha': cuota.fecha,
                        'dias': datos.get('dias') or 0})
    _, tras_vencidas = distribuir_en_vencidas(entrada, valor)
    if pagar_cuota_mes:
        entrada += [{'idcta': c.idcta, 'saldocapital': c.saldocapital,
                     'saldointcte': c.saldointcte, 'mora': CERO, 'saldomora': c.saldomora,
                     'fecha': c.fecha, 'dias': 0} for c in del_mes]
    lineas, disponible = distribuir_en_vencidas(entrada, valor)

    pagadas = {c['idcta'] for c in entrada}
    vivas = list(_sin_sf(saldos_adj.objects.using(proyecto).filter(
        adj=adj, saldocapital__gt=0, fecha__gt=fecha_corte)).order_by('fecha', 'idcta'))
    vivas = [c for c in vivas if c.idcta not in pagadas]
    pendiente = sum((_d(c.saldocapital) for c in vivas), CERO)
    abono = min(disponible, pendiente)
    planes = {p.idcta: p for p in PlanPagos.objects.using(proyecto).filter(
        adj=adj, idcta__in=[c.idcta for c in vivas])}
    return {
        'lineas': lineas,
        'info': {c['idcta']: c for c in entrada},
        # Solo se ofrece pagar la cuota del mes si queda plata después de lo vencido.
        'cuotas_mes': [{'idcta': c.idcta, 'fecha': c.fecha, 'saldo': _d(c.saldocuota)}
                       for c in del_mes] if tras_vencidas > 0 else [],
        'abono': abono,
        'excedente': disponible - abono,
        'pendiente': pendiente - abono,
        'cuotas': [{
            'idcta': c.idcta,
            'fecha': c.fecha,
            'cuota': planes[c.idcta].cuota,
            'capital': planes[c.idcta].capital,
            'intcte': planes[c.idcta].intcte,
            'rcdocapital': c.rcdocapital,
            'rcdointcte': c.rcdointcte,
        } for c in vivas],
    }


def _recalcular(prep, tasa, modalidad, alcance):
    if prep['pendiente'] > 0 and tiene_extraordinarias(prep['cuotas']):
        cambios, sobrante = recalcular_con_extraordinarias(
            prep['cuotas'], prep['pendiente'], tasa, modalidad, alcance)
    elif prep['pendiente'] > 0 and modalidad == REDUCIR_CUOTA:
        return bajar_valor_cuotas(prep['cuotas'], prep['pendiente'])
    else:
        cambios, sobrante = recalcular_cuotas(prep['cuotas'], prep['pendiente'],
                                              tasa_del_plan(prep['cuotas'], tasa))
    if sobrante > TOLERANCIA:
        raise AbonoCapitalError(
            f'Las cuotas del plan no alcanzan para cubrir el saldo; quedarían {sobrante:,.0f} sin cuota.'
        )
    return cambios


def simular_abono_capital(*, proyecto, adj, fecha_corte, valor, cobro_mora,
                          pagar_cuota_mes=False, alcance=ALCANCE_TODAS):
    """Vista previa: cómo se reparte el pago y cómo quedaría el plan con cada modalidad.

    No escribe nada. `opciones[modalidad]` trae el resumen, o {'error': mensaje}; queda
    vacío si no hay abono o si el abono liquida el plan (no hay nada que escoger).
    """
    prep = _preparar(proyecto, adj, _a_fecha(fecha_corte), _d(valor), _d(cobro_mora),
                     pagar_cuota_mes)
    opciones = {}
    if prep['abono'] > 0 and prep['pendiente'] > 0:
        tasa = _d(Adjudicacion.objects.using(proyecto).get(pk=adj).tasafnc)
        for modalidad in MODALIDADES:
            try:
                cambios = _recalcular(prep, tasa, modalidad, alcance)
                opciones[modalidad] = resumir_cambios(prep['cuotas'], cambios)
            except AbonoCapitalError as exc:
                opciones[modalidad] = {'error': str(exc)}
    return {
        'lineas': [{**linea, 'fecha': prep['info'][linea['idcta']]['fecha'],
                    'dias': prep['info'][linea['idcta']]['dias']} for linea in prep['lineas']],
        'cuotas_mes': prep['cuotas_mes'],
        'abono': prep['abono'],
        'excedente': prep['excedente'],
        'opciones': opciones,
        'extraordinarias': bool(opciones) and tiene_extraordinarias(prep['cuotas']),
    }


def aplicar_abono_capital(*, proyecto, adj, nro_recibo, fecha, fecha_corte, valor,
                          cobro_mora, user, modalidad=REDUCIR_TIEMPO, pagar_cuota_mes=False,
                          alcance=ALCANCE_TODAS):
    """Aplica un recibo como abono a capital.

    - `fecha`: fecha de los recaudos y de la cuota CO (la del recibo).
    - `fecha_corte`: hasta qué fecha se consideran cuotas vencidas (la del pago).
    - `cobro_mora`: fracción de la mora a cobrar (1 = toda, 0 = nada).
    - `modalidad`: qué baja con el abono, REDUCIR_TIEMPO o REDUCIR_CUOTA.
    - `alcance`: en planes con extraordinarias, ALCANCE_TODAS o ALCANCE_MENSUALES.
    - `pagar_cuota_mes`: paga también las cuotas del mes de `fecha_corte` que no han
      vencido, antes de abonar.

    No crea Recaudos_general ni registra saldo a favor: eso es del llamador.
    Lanza AbonoCapitalError si no se pudo aplicar; en ese caso no queda nada aplicado.
    """
    if modalidad not in MODALIDADES:
        raise AbonoCapitalError(f'La modalidad de abono "{modalidad}" no es válida.')
    if alcance not in ALCANCES:
        raise AbonoCapitalError(f'El alcance del abono "{alcance}" no es válido.')
    fecha = _a_fecha(fecha)
    fecha_corte = _a_fecha(fecha_corte) or fecha
    valor = _d(valor)
    cobro_mora = _d(cobro_mora)
    usuario = usuario_corto(user)

    obj_adj = Adjudicacion.objects.using(proyecto).get(pk=adj)
    tasa = _d(obj_adj.tasafnc)

    foto = list(PlanPagos.objects.using(proyecto).filter(adj=adj).values())
    capital_plan_antes = sum(
        (_d(f['capital']) for f in foto
         if f['tipocta'] != 'SF' and not str(f['idcta']).startswith('SF')),
        CERO,
    )
    alertas = []
    if obj_adj.valor is not None and abs(capital_plan_antes - _d(obj_adj.valor)) > TOLERANCIA:
        alertas.append({
            'code': 'PLAN_DIFIERE_DEL_CONTRATO',
            'message': (f'El plan suma {capital_plan_antes:,.0f} y el contrato vale '
                        f'{_d(obj_adj.valor):,.0f}. El abono conserva el total del plan; '
                        'revisa la diferencia aparte.'),
            'severity': 'warning',
        })
    anomalias_antes = leer_anomalias(proyecto, adj)
    alertas += avisos_previos(anomalias_antes)

    backup_plan_y_recaudos(proyecto, adj, user)

    resultado = None
    error = None
    try:
        with transaction.atomic(using=proyecto):
            resultado = _aplicar(proyecto, adj, nro_recibo, fecha, fecha_corte, valor,
                                 cobro_mora, usuario, tasa, modalidad, pagar_cuota_mes,
                                 alcance)
            es_valido, errores = validar_integridad_plan(proyecto, adj, capital_plan_antes,
                                                         anomalias_antes)
            det = Recaudos.objects.using(proyecto).filter(
                recibo=nro_recibo, idadjudicacion=adj
            ).aggregate(c=Sum('capital'), i=Sum('interescte'), m=Sum('interesmora'))
            aplicado = _d(det['c']) + _d(det['i']) + _d(det['m'])
            if abs(aplicado + resultado['excedente'] - valor) > TOLERANCIA:
                errores.append({
                    'code': 'RECIBO_DESCUADRADO',
                    'message': (f'El detalle del recibo suma {aplicado:,.0f} más un excedente de '
                                f'{resultado["excedente"]:,.0f}, pero el recibo vale {valor:,.0f}.'),
                    'severity': 'critical',
                })
                es_valido = False
            if not es_valido:
                raise AbonoCapitalError('La validación del plan falló.', errores)
    except Exception as exc:  # noqa: BLE001 - se restaura el plan ante cualquier fallo
        error = exc

    if error is not None:
        try:
            _restaurar_plan(proyecto, adj, foto)
        except Exception:
            logger.exception('abono_capital: no se pudo restaurar plan_pagos de %s %s', proyecto, adj)
            raise AbonoCapitalError(
                f'El abono falló y NO se pudo restaurar el plan de pagos de {adj}. '
                'Hay una copia en el respaldo de planes (bk_planpagos); avisa a sistemas.',
                getattr(error, 'errores', []),
            ) from error
        if isinstance(error, AbonoCapitalError):
            raise error
        logger.exception('abono_capital: error inesperado en %s %s', proyecto, adj, exc_info=error)
        raise AbonoCapitalError(f'Error inesperado: {error}') from error

    resultado['alertas'] = alertas + resultado.get('alertas', [])
    return resultado


def _aplicar(proyecto, adj, nro_recibo, fecha, fecha_corte, valor, cobro_mora, usuario, tasa,
             modalidad, pagar_cuota_mes, alcance):
    hoy = datetime.datetime.today()

    def crear_recaudo(idcta, capital, interes, mora, moralqd):
        Recaudos.objects.using(proyecto).create(
            recibo=nro_recibo, fecha=fecha, idcta=idcta, idadjudicacion=adj,
            capital=capital, interescte=interes, interesmora=mora, moralqd=moralqd,
            fechaoperacion=hoy, usuario=usuario, estado='Aprobado',
        )

    prep = _preparar(proyecto, adj, fecha_corte, valor, cobro_mora, pagar_cuota_mes)
    lineas, abono = prep['lineas'], prep['abono']

    # PASO 1: cuotas vencidas a la fecha de corte y, si se pidió, la del mes.
    for linea in lineas:
        crear_recaudo(linea['idcta'], linea['capital'], linea['interes'], linea['mora'],
                      prep['info'][linea['idcta']]['saldomora'] or 0)

    tipos = {linea['idcta'][:2] for linea in lineas}
    resultado = {
        'lineas_vencidas': lineas,
        'es_ci': 'CI' in tipos, 'es_fn': 'FN' in tipos,
        'es_ce': 'CE' in tipos, 'es_co': 'CO' in tipos,
        'abono': CERO, 'excedente': prep['excedente'], 'idcta_co': None,
        'cuotas_eliminadas': [], 'cuotas_recalculadas': [],
    }
    if abono <= 0:
        return resultado

    # PASO 2: abono a capital sobre las cuotas futuras.
    cambios = _recalcular(prep, tasa, modalidad, alcance)

    nro, idcta_co = _siguiente_idcta_co(proyecto, adj)
    PlanPagos.objects.using(proyecto).create(
        adj=adj, fecha=fecha, tipocta='CO', idcta=idcta_co,
        capital=abono, cuota=abono, nrocta=nro, intcte=0,
    )
    crear_recaudo(idcta_co, abono, 0, 0, 0)

    for cambio in cambios:
        if cambio[0] == 'delete':
            PlanPagos.objects.using(proyecto).filter(adj=adj, idcta=cambio[1]).delete()
            resultado['cuotas_eliminadas'].append(cambio[1])
        else:
            _, idcta, capital, intcte, cuota = cambio
            PlanPagos.objects.using(proyecto).filter(adj=adj, idcta=idcta).update(
                capital=capital, intcte=intcte, cuota=cuota)
            resultado['cuotas_recalculadas'].append(idcta)

    resultado.update({'abono': abono, 'idcta_co': idcta_co})
    return resultado


# ---------------------------------------------------------------------------
# Deshacer un abono
# ---------------------------------------------------------------------------

def motivo_no_revertir(actual, previo, cuotas_co, recaudado):
    """Por qué el plan `previo` (del respaldo) no puede reemplazar al `actual`; '' si puede.

    Solo sirve si la diferencia entre los dos es la del abono: un ajuste o una
    reestructuración posterior se perdería. `actual` y `previo`: dicts por idcta con fecha,
    capital, intcte y cuota, sin SF. `cuotas_co`: las de los abonos que se deshacen.
    `recaudado`: {idcta: (capital, interés)} de los recibos que siguen aplicados.
    """
    def total(plan):
        return sum((_d(c['capital']) for c in plan.values()), CERO)

    if abs(total(actual) - total(previo)) > TOLERANCIA:
        return 'el capital del plan cambió después del abono'
    for idcta, cuota in actual.items():
        if idcta in cuotas_co:
            continue
        antes = previo.get(idcta)
        # El abono quita cuotas o baja su valor (más unos pesos de redondeo): nunca agrega,
        # mueve ni sube.
        if (antes is None or antes['fecha'] != cuota['fecha']
                or _d(cuota['cuota']) > _d(antes['cuota']) + 100):
            return f'la cuota {idcta} cambió después del abono'
    for idcta, pagado in recaudado.items():
        if idcta not in actual:
            continue
        if idcta not in previo:
            return f'la cuota {idcta} tiene pagos de otro recibo'
        for campo, valor in zip(('capital', 'intcte'), pagado):
            sobra = _d(valor) - _d(previo[idcta][campo])
            if sobra > TOLERANCIA and sobra > _d(valor) - _d(actual[idcta][campo]) + TOLERANCIA:
                return f'la cuota {idcta} tiene pagos hechos después del abono'
    return ''


def _plan_antes_del_abono(proyecto, adj, cuotas_co):
    """El plan del último respaldo que todavía no tenía esas cuotas CO, o None."""
    respaldos = bk_bfchangeplan.objects.filter(proyecto=proyecto, adj=adj).order_by('-pk')
    for pk in respaldos.values_list('pk', flat=True):
        plan = list(bk_planpagos.objects.filter(id_bk=pk).values(
            'idcta', 'tipocta', 'nrocta', 'adj', 'capital', 'intcte', 'cuota', 'fecha'))
        if plan and not any(c['idcta'] in cuotas_co for c in plan):
            return plan
    return None


def _revertir_plan(proyecto, adj, cuotas_co):
    """Devuelve el plan a como estaba antes de esos abonos. Sus recaudos ya no deben existir."""
    previo = _plan_antes_del_abono(proyecto, adj, cuotas_co)
    if previo is None:
        raise AbonoCapitalError('no hay un respaldo del plan anterior al abono')
    foto = list(PlanPagos.objects.using(proyecto).filter(adj=adj).values())

    def sin_sf(filas):
        return {f['idcta']: f for f in filas
                if f['tipocta'] != 'SF' and not str(f['idcta']).startswith('SF')}

    recaudado = {r['idcta']: (r['c'], r['i']) for r in Recaudos.objects.using(proyecto).filter(
        idadjudicacion=adj, estado='Aprobado'
    ).values('idcta').annotate(c=Sum('capital'), i=Sum('interescte'))}
    previo = sin_sf(previo)
    motivo = motivo_no_revertir(sin_sf(foto), previo, cuotas_co, recaudado)
    if motivo:
        raise AbonoCapitalError(motivo)
    saldos_a_favor = [f for f in foto if f['idcta'] not in sin_sf(foto)]
    try:
        _restaurar_plan(proyecto, adj, list(previo.values()) + saldos_a_favor)
    except Exception:
        _restaurar_plan(proyecto, adj, foto)
        raise


def desvincular_recaudos(proyecto, adj, recibos, user):
    """Borra el detalle de `recibos` y, si alguno fue abono a capital, deshace el abono.

    Retorna (cuotas_revertidas, motivo). Con `motivo`, los recibos quedaron desvinculados
    pero el plan sigue con el abono descontado.
    """
    detalle = Recaudos.objects.using(proyecto).filter(idadjudicacion=adj, recibo__in=recibos)
    pagos_co = {r.idcta: r for r in detalle.filter(idcta__startswith='CO')}
    # Hay cuotas CO pactadas en el plan que se pagan como cualquier otra; la que creó el
    # abono tiene la fecha y el valor de su recibo.
    cuotas_co = {c.idcta for c in PlanPagos.objects.using(proyecto).filter(
        adj=adj, idcta__in=list(pagos_co))
        if c.fecha == _a_fecha(pagos_co[c.idcta].fecha)
        and abs(_d(c.capital) - _d(pagos_co[c.idcta].capital)) <= TOLERANCIA}
    if cuotas_co:
        backup_plan_y_recaudos(proyecto, adj, user)
    detalle.delete()
    if not cuotas_co:
        return set(), ''
    try:
        _revertir_plan(proyecto, adj, cuotas_co)
    except AbonoCapitalError as exc:
        return set(), str(exc)
    return cuotas_co, ''


def revertir_abonos_sueltos(proyecto, adj, recibos, user):
    """Antes de reaplicar: deshace los abonos de `recibos` (Recaudos_general sin aplicar)
    que siguen descontados del plan. Lanza AbonoCapitalError si no se puede."""
    pagadas = Recaudos.objects.using(proyecto).filter(idadjudicacion=adj).values_list('idcta', flat=True)
    cuotas_co = {
        c.idcta for c in PlanPagos.objects.using(proyecto).filter(
            adj=adj, tipocta='CO', capital__gt=0).exclude(idcta__in=list(pagadas))
        if any(c.fecha == _a_fecha(r.fecha) and _d(c.capital) <= _d(r.valor) + TOLERANCIA
               for r in recibos)}
    if not cuotas_co:
        return
    backup_plan_y_recaudos(proyecto, adj, user)
    try:
        _revertir_plan(proyecto, adj, cuotas_co)
    except AbonoCapitalError as exc:
        raise AbonoCapitalError(
            f'El plan todavía tiene descontado el abono {", ".join(sorted(cuotas_co))} y no se pudo '
            f'devolver: {exc}. Restaura el respaldo anterior al abono, o reaplica el recibo sin '
            'marcar "Abono a capital" para que pague esa misma cuota.') from exc
