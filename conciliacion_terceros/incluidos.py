"""
Movimientos de la conciliación que un archivo contable ya trae, para no contarlos dos veces.

El saldo contable de un tercero es «saldo del archivo + movimientos aplicados desde la conciliación» (traslados
enviados a Alegra o registrados a mano, y cruces de anticipo de facturas). El archivo es un balance al corte: un
movimiento con fecha posterior al corte nunca está en él. Pero si el movimiento tiene fecha dentro del corte y el
archivo de esa empresa se exporta y se carga después de registrarlo, el archivo ya lo trae.

Quién lo trae se decide con dos fechas, sin preguntar: un movimiento viene en el archivo si su asiento cae dentro
del corte y quedó registrado antes de que la contabilidad generara el archivo (Alegra escribe esa fecha en la
cabecera). Además se compara el archivo nuevo con el anterior de la misma empresa: si el saldo del tercero cambió
justo en el valor del movimiento, el archivo lo trae. Lo normal es que las dos cosas coincidan; cuando no, el
movimiento se marca para mirarlo. Lo decidido se guarda en `FuenteConciliacion.incluidos` y el engine no lo vuelve
a sumar.
"""
import datetime
from collections import defaultdict
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from conciliacion_terceros.models import AjusteConciliacion, FacturaConciliacion

TOL = Decimal('1')
VACIO = (frozenset(), frozenset())


def _ids(d, clave):
    out = set()
    for x in (d or {}).get(clave, []):
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            continue
    return out


def ids_de(incluidos, clave):
    """Ids de los movimientos que una fuente —o un saldo puesto a mano— declara que ya reflejó."""
    return _ids(incluidos, clave)


def por_empresa(fuentes):
    """{empresa_id: (ids de ajustes, ids de facturas)} que trae el archivo confirmado de cada empresa."""
    return {f.empresa_id: (_ids(f.incluidos, 'ajustes'), _ids(f.incluidos, 'facturas')) for f in fuentes if f.confirmada}


def ajuste_incluido(a, inc):
    return a.pk in inc.get(a.origen_empresa_id, VACIO)[0] or a.pk in inc.get(a.destino_empresa_id, VACIO)[0]


def factura_incluida(f, inc):
    return f.pk in inc.get(f.empresa_id, VACIO)[1]


def abono_en_archivo(ab, fuente, corte):
    """Si el archivo de la empresa ya trae el abono de un recibo a una factura. Se decide solo, por las fechas: el
    asiento cae dentro del corte y ya estaba registrado cuando la contabilidad sacó el archivo (o cuando se cargó aquí,
    si el archivo no dice cuándo se generó)."""
    if not fuente or not ab.registrado_en or ab.fecha > corte:
        return False
    if fuente.cargado_en and ab.registrado_en > fuente.cargado_en:
        return False
    return not fuente.generado_en or _fecha_local(ab.registrado_en) <= fuente.generado_en


def movimientos_en_corte(fuente):
    """Movimientos aplicados de la conciliación en la empresa del archivo, con fecha dentro del corte (o sin fecha)."""
    conc, emp, corte = fuente.conciliacion, fuente.empresa_id, fuente.conciliacion.fecha_corte
    out = []
    ajustes = conc.ajustes.filter(anulado=False, journal_estado__in=AjusteConciliacion.ESTADOS_APLICADOS) \
        .filter(Q(origen_empresa_id=emp) | Q(destino_empresa_id=emp)).order_by('created_at', 'id')
    for a in ajustes:
        if a.fecha and a.fecha > corte:
            continue
        efectos = []
        if a.origen_empresa_id == emp:
            efectos.append((a.origen_identificacion, a.origen_cuenta, -a.valor))
        if a.destino_empresa_id == emp and not a.es_cruce:  # la cuenta del cruce no se concilia
            efectos.append((a.destino_identificacion, a.destino_cuenta, a.valor))
        quien = (f'{a.origen_identificacion} → {a.destino_identificacion}' if a.origen_identificacion != a.destino_identificacion
                 else a.origen_identificacion)
        out.append({
            'tipo': 'ajuste', 'id': a.pk, 'referencia': a.referencia, 'fecha': a.fecha, 'registrado_en': a.enviado_en or a.created_at,
            'descripcion': (f'Cruce {quien} · {a.origen_cuenta} contra {a.destino_cuenta}' if a.es_cruce
                            else f'Traslado {quien} · {a.origen_cuenta} → {a.destino_cuenta}'), 'valor': a.valor,
            'estado': a.get_journal_estado_display() + (f' · {a.journal_ref}' if a.journal_ref else ''), 'efectos': efectos,
        })
    facturas = conc.facturas.filter(empresa_id=emp).exclude(cruce_cuenta='').filter(
        Q(tipo=FacturaConciliacion.TIPO_ALEGRA, cruce_estado=FacturaConciliacion.CRUCE_REGISTRADO)
        | Q(tipo=FacturaConciliacion.TIPO_INFORMATIVA, cruce_estado=FacturaConciliacion.CRUCE_PENDIENTE)
    ).order_by('created_at', 'id')
    for f in facturas:
        if not f.vigente or f.fecha > corte:
            continue
        out.append({
            # Lo que cuenta es cuándo quedó el cruce en la contabilidad; una informativa no tiene asiento
            # propio, así que ahí vale cuándo se registró la factura aquí.
            'tipo': 'factura', 'id': f.pk, 'referencia': f'FC-{f.pk}', 'fecha': f.fecha,
            'registrado_en': f.cruce_registrado_en or f.created_at,
            'descripcion': f'Cruce de anticipo · factura {f.numero or "(sin número)"} · {f.identificacion} · {f.proyecto} {f.negocio_ref}',
            'valor': f.valor_cruce, 'estado': f.get_cruce_estado_display() + (f' · {f.alegra_journal_id}' if f.alegra_journal_id else ''),
            'efectos': [(f.identificacion, f.cruce_cuenta, -f.valor_cruce)],
        })
    return out


def _saldo(balance, ident, cuenta):
    cta = balance.cuentas.get(cuenta)
    t = cta.terceros.get(ident) if cta else None
    return t['saldo'] if t else Decimal(0)


def caduco(sm, fuente):
    """Si un saldo puesto a mano ya no manda: llegó un archivo más nuevo que él. El saldo a mano existe porque el
    archivo estaba desactualizado; cuando la contabilidad vuelve a exportar después, el archivo es la verdad y
    seguir aplicando el saldo escrito a mano sería mostrar un número viejo. Devuelve (caducó, por qué)."""
    if not fuente:
        return False, ''
    puesto = _fecha_local(sm.updated_at)
    if fuente.generado_en and puesto and fuente.generado_en > puesto:
        return True, (f'La contabilidad generó el archivo el {fuente.generado_en:%d/%m/%Y}, después de que se '
                      f'pusiera este saldo ({puesto:%d/%m/%Y}): manda el archivo.')
    if not fuente.generado_en and fuente.cargado_en and sm.archivo_cargado_en and fuente.cargado_en > sm.archivo_cargado_en:
        return True, (f'Se cargó un archivo nuevo el {_fecha_local(fuente.cargado_en):%d/%m/%Y}, después de que se '
                      f'pusiera este saldo: manda el archivo.')
    return False, ''


def _fecha_local(valor):
    return timezone.localtime(valor).date() if valor else None


def sugerir(fuente, movs):
    """Agrega a cada movimiento `verificacion` (si / no / otro / ''), `explicacion`, `sugerido` (bool) y `seguro`
    (si se pudo decidir sin preguntar: por las fechas o porque los saldos lo confirman)."""
    from conciliacion_terceros.formatos import leer_fuente

    ant = fuente.anterior or {}
    ya_antes = (_ids(ant.get('incluidos'), 'ajustes'), _ids(ant.get('incluidos'), 'facturas'))
    viejo = nuevo = None
    if ant.get('archivo') and movs:
        try:
            viejo = leer_fuente(ant['formato'], ant['archivo'])
            nuevo = leer_fuente(fuente.formato, fuente.archivo)
        except Exception:
            viejo = nuevo = None

    def en_anterior(m):
        return m['id'] in (ya_antes[0] if m['tipo'] == 'ajuste' else ya_antes[1])

    # Cambio de saldo entre el archivo anterior y el nuevo por cada movimiento, según si el nuevo lo trae o no:
    # - el anterior no lo traía: si el nuevo lo trae, el saldo cambia en su valor; si no, no cambia.
    # - el anterior ya lo traía: si el nuevo lo trae, no cambia; si no, cambia en el valor contrario.
    def cambio(m, d, lo_trae):
        if en_anterior(m):
            return Decimal(0) if lo_trae else -d
        return d if lo_trae else Decimal(0)

    # Se supone que el nuevo trae todos; a cada movimiento se le prueba la hipótesis contraria.
    todos = defaultdict(Decimal)
    for m in movs:
        for ident, cuenta, d in m['efectos']:
            todos[(ident, cuenta)] += cambio(m, d, True)
    real = {k: _saldo(nuevo, *k) - _saldo(viejo, *k) for k in todos} if viejo is not None else {}

    cargado = fuente.cargado_en
    generado = fuente.generado_en  # cuándo lo sacó la contabilidad: dice qué alcanzó a ver
    for m in movs:
        m['verificacion'] = ''
        # Por fechas: el asiento ya está dentro del corte (movimientos_en_corte lo filtró), así que solo falta
        # saber si el archivo se generó después de registrarlo.
        registrado = _fecha_local(m['registrado_en'])
        porfecha = None if not (generado and registrado) else registrado <= generado
        m['fechas'] = ('' if porfecha is None else
                       f'El archivo se generó el {generado:%d/%m/%Y}, '
                       + (f'después de que esto quedara en la contabilidad ({registrado:%d/%m/%Y}): ya lo trae.'
                          if porfecha else
                          f'antes de que esto quedara en la contabilidad ({registrado:%d/%m/%Y}): no puede traerlo.'))
        if real:
            si = all(abs(real[(i, c)] - todos[(i, c)]) <= TOL for i, c, _ in m['efectos'])
            no = all(abs(real[(i, c)] - (todos[(i, c)] - cambio(m, d, True) + cambio(m, d, False))) <= TOL for i, c, d in m['efectos'])
            if si and not no:
                m['verificacion'] = 'si'
                m['explicacion'] = ('Ya venía en el archivo anterior y el saldo no cambió: el archivo lo trae.' if en_anterior(m)
                                    else 'Frente al archivo anterior, el saldo cambió justo en este valor: el archivo lo trae.')
            elif no and not si:
                m['verificacion'] = 'no'
                m['explicacion'] = ('Venía en el archivo anterior pero el saldo se devolvió en su valor: este archivo no lo trae.'
                                    if en_anterior(m) else 'Frente al archivo anterior, el saldo no cambió: el archivo no lo trae.')
            else:
                m['verificacion'] = 'otro'
                m['explicacion'] = 'Frente al archivo anterior, el saldo cambió en ' + ', '.join(
                    f'{i} {c}: ${real[(i, c)]:,.0f}' for i, c, _ in m['efectos']) + '; revisa si lo trae.'
        porsaldo = m['verificacion'] == 'si' if m['verificacion'] in ('si', 'no') else None
        if porsaldo is not None and porfecha is not None and porsaldo != porfecha:
            # Las dos señales se contradicen. Se sugiere lo que dicen los saldos, que es lo que se vio en el
            # archivo; las fechas son una deducción. Pero no se decide solo: esto hay que mirarlo.
            m['sugerido'], m['seguro'] = porsaldo, False
            m['explicacion'] = (m['explicacion'] + ' ' + m['fechas'] +
                                ' Las dos cosas no coinciden: por ahora manda lo que muestran los saldos. Revísalo.')
        elif porsaldo is not None:
            m['sugerido'], m['seguro'] = porsaldo, True
            if porfecha is not None:
                m['explicacion'] += ' ' + m['fechas']
        elif porfecha is not None:
            m['sugerido'], m['seguro'] = porfecha, True
            m['explicacion'] = (m.get('explicacion', '') + ' ' if m.get('explicacion') else '') + m['fechas']
        else:
            # Sin fecha de generación (SIIGO) y sin archivo anterior: queda la suposición de siempre.
            antes = bool(cargado and m['registrado_en'] and m['registrado_en'] < cargado)
            m['sugerido'], m['seguro'] = antes, False
            base = m.get('explicacion', '') + (' ' if m.get('explicacion') else '')
            m['explicacion'] = base + ('Se registró antes de cargar este archivo: probablemente lo trae.' if antes
                                       else 'Se registró después de cargar este archivo: no puede traerlo.') + \
                ('' if real else ' No hay archivo anterior para comparar.')
        m['fecha_txt'] = m['fecha'].strftime('%d/%m/%Y') if isinstance(m['fecha'], datetime.date) else 'sin fecha'
    return movs
