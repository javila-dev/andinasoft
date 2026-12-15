from decimal import Decimal

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from conciliacion_terceros.models import ConciliacionLinea

FMT_MONEY = '#,##0;[Red]-#,##0'
HEADER_FILL = PatternFill('solid', fgColor='1F3A34')
HEADER_FONT = Font(name='Calibri', bold=True, color='FFFFFF', size=10)
THIN = Border(*(Side(style='thin', color='D5D8DC'),) * 4)
ESTADO_FILL = {
    ConciliacionLinea.ESTADO_CUADRADO: 'E8F5E9',
    ConciliacionLinea.ESTADO_JUSTIFICADO: 'F1F8E9',
    ConciliacionLinea.ESTADO_DIFERENCIA: 'FFF8E1',
    ConciliacionLinea.ESTADO_SOLO_CONTABLE: 'FDECEA',
    ConciliacionLinea.ESTADO_SOLO_ANDINA: 'E3F2FD',
}


def _header(ws, cols, widths):
    ws.append(cols)
    for i, w in enumerate(widths, start=1):
        c = ws.cell(ws.max_row, i)
        c.fill, c.font, c.border = HEADER_FILL, HEADER_FONT, THIN
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = f'A{ws.max_row + 1}'  # como texto: ws.cell() crearía una fila vacía bajo el encabezado
    ws.auto_filter.ref = f'A{ws.max_row}:{get_column_letter(len(cols))}{ws.max_row}'


def _row(ws, values, money_cols=(), fill=None):
    ws.append(values)
    r = ws.max_row
    for i in range(1, len(values) + 1):
        c = ws.cell(r, i)
        c.border = THIN
        c.font = Font(name='Calibri', size=10)
        if i in money_cols:
            c.number_format = FMT_MONEY
        if fill:
            c.fill = PatternFill('solid', fgColor=fill)


def construir_libro_cierre(cierre):
    """El Excel de un cierre: lo que se guardó ese día, sin recalcular nada."""
    conc = cierre.conciliacion
    t = cierre.totales or {}
    estados = dict(ConciliacionLinea.ESTADO_CHOICES)
    revisiones = dict(ConciliacionLinea.REVISION_CHOICES)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Resumen'
    quien = conc.empresa.nombre if conc.empresa_id else 'todas las empresas'
    ws['A1'] = f'Cierre al {cierre.fecha_corte:%d/%m/%Y} · {quien}'
    ws['A1'].font = Font(name='Calibri', bold=True, size=14)
    guardado = timezone.localtime(cierre.created_at)
    ws['A2'] = (f'Guardado el {guardado:%d/%m/%Y %H:%M}'
                + (f' por {cierre.created_by.get_username()}' if cierre.created_by_id else '')
                + f' · {cierre.get_motivo_display()}')
    ws.append([])
    _header(ws, ['Totales', 'Valor'], [34, 22])
    _row(ws, ['Andinasoft', Decimal(t.get('andinasoft') or 0)], money_cols=(2,))
    _row(ws, ['Contabilidad', Decimal(t.get('contabilidad') or 0)], money_cols=(2,))
    _row(ws, ['Diferencia (contabilidad − Andinasoft)', Decimal(t.get('diferencia') or 0)], money_cols=(2,))
    _row(ws, ['Terceros', t.get('terceros', 0)])
    _row(ws, ['Conciliados', t.get('conciliados', 0)])
    _row(ws, ['Pendientes', t.get('pendientes', 0)])
    _row(ws, ['Conciliado (%)', t.get('pct', 0)])
    ws.append([])
    _header(ws, ['Por estado', 'Terceros'], [34, 22])
    for k, v in sorted((t.get('por_estado') or {}).items()):
        _row(ws, [estados.get(k, k), v])
    ws.append([])
    _header(ws, ['Archivo', 'Empresa', 'Corte del archivo', 'Generado', 'Cuentas'], [34, 32, 18, 18, 30])
    for a in cierre.archivos or []:
        _row(ws, [a.get('archivo', '') + ('' if a.get('confirmada', True) else ' (sin confirmar)'),
                  a.get('empresa_nombre', ''), a.get('corte', ''),
                  a.get('generado_en', ''), ', '.join(a.get('cuentas') or [])])
    # `_header` los deja puestos en cada llamada; en una hoja de varios bloques estorban.
    ws.freeze_panes = None
    ws.auto_filter.ref = None

    dt = wb.create_sheet('Terceros')
    _header(dt, ['Identificación', 'Nombre', 'Andinasoft', 'Contabilidad', 'Diferencia', 'Capital', 'Intereses',
                 'Estado', 'Revisión', 'Justificado', 'Nota', 'Revisó'],
            [16, 34, 18, 18, 18, 16, 16, 22, 20, 16, 40, 16])
    for l in cierre.lineas or []:
        _row(dt, [l.get('identificacion'), l.get('nombre'), Decimal(l.get('andinasoft') or 0),
                  Decimal(l.get('contabilidad') or 0), Decimal(l.get('diferencia') or 0),
                  Decimal(l.get('capital') or 0), Decimal(l.get('intereses') or 0),
                  estados.get(l.get('estado'), l.get('estado')),
                  revisiones.get(l.get('revision'), l.get('revision')),
                  Decimal(l['justificado']) if l.get('justificado') else None,
                  l.get('nota'), l.get('revisado_por')],
             money_cols=(3, 4, 5, 6, 7, 10), fill=ESTADO_FILL.get(l.get('estado')))
    dt.freeze_panes = 'A2'
    return wb


def construir_libro(conciliacion):
    fuentes = list(conciliacion.fuentes.select_related('empresa'))
    resumen = conciliacion.resumen or {}
    lineas = list(conciliacion.lineas.select_related('revisado_por').order_by('identificacion'))
    estados = dict(ConciliacionLinea.ESTADO_CHOICES)
    revisiones = dict(ConciliacionLinea.REVISION_CHOICES)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Resumen'
    ws['A1'] = f'Conciliación de saldos de terceros · corte {conciliacion.fecha_corte:%d/%m/%Y}'
    ws['A1'].font = Font(name='Calibri', bold=True, size=14)
    ws['A2'] = f'Tolerancia ${conciliacion.tolerancia:,.0f} · ' + ' · '.join(f'{f.empresa.nombre}: {f.archivo_nombre}' for f in fuentes)
    ws.append([])
    _header(ws, ['Andinasoft · proyecto', 'Terceros', 'Valor'], [32, 12, 20])
    for p in resumen.get('proyectos', []):
        _row(ws, [p['proyecto'], p['terceros'], Decimal(p['valor'])], money_cols=(3,))
    ws.append([])
    _header(ws, ['Contabilidad · empresa', 'Cuenta', 'Nombre', 'Terceros', 'Saldo'], [32, 14, 40, 12, 20])
    for c in resumen.get('cuentas', []):
        _row(ws, [c['empresa_nombre'], c['cuenta'], c['cuenta_nombre'], c['terceros'], Decimal(c['saldo'])], money_cols=(5,))
    ws.freeze_panes = None
    ws.auto_filter.ref = None

    # Una fila por tercero.
    sh = wb.create_sheet('Terceros')
    _header(sh, ['Identificación', 'Nombre', 'Andinasoft', 'Contabilidad', 'Diferencia', 'Estado', 'Proyectos', 'Empresas · cuentas',
                 'Observación', 'Alertas', 'Revisión', 'Diferencia justificada', 'Nota', 'Revisado por'],
            [14, 34, 16, 16, 16, 16, 30, 50, 50, 60, 20, 18, 40, 16])
    for l in sorted(lineas, key=lambda x: -abs(x.diferencia)):
        proyectos = ', '.join(sorted({f"{n['proyecto']} {n['ref']}" for n in l.negocios if n['suma']}))
        cuentas = ' | '.join(f"{c['empresa_nombre']} {c['cuenta']}: {Decimal(c['saldo']):,.0f}" for c in l.cuentas)
        _row(sh, [l.identificacion, l.nombre, l.saldo_andina, l.saldo_contable, l.diferencia, estados.get(l.estado, l.estado),
                  proyectos, cuentas, l.observacion, ' | '.join(a['texto'] for a in l.alertas), revisiones.get(l.revision, l.revision),
                  l.justificado_valor if l.revision == ConciliacionLinea.REVISION_JUSTIFICADO else None,
                  l.nota, (l.revisado_por.get_username() if l.revisado_por else '')],
             money_cols=(3, 4, 5, 12), fill=ESTADO_FILL.get(l.estado))

    # Detalle débito / crédito: una fila por negocio y por saldo contable (sirve para tablas dinámicas).
    dt = wb.create_sheet('Detalle')
    _header(dt, ['Identificación', 'Nombre', 'Lado', 'Proyecto / empresa', 'Negocio / cuenta', 'Situación / nombre cuenta', 'Suma',
                 'Andinasoft', 'Contabilidad', 'Estado del tercero'], [14, 34, 13, 30, 22, 36, 8, 16, 16, 18])
    for l in lineas:
        for n in l.negocios:
            # Si el negocio se volvió a leer después del corte, se dice aquí: el valor no es el de la foto.
            sit = n['situacion_label'] + (f" · releído al {n['releido']['hasta']}" if n.get('releido') else '')
            _row(dt, [l.identificacion, l.nombre, 'Andinasoft', n['proyecto'], n['ref'], sit, 'Sí' if n['suma'] else 'No',
                      Decimal(n['valor']) if n['suma'] else Decimal(0), None, estados.get(l.estado, l.estado)], money_cols=(8, 9))
        for c in l.cuentas:
            _row(dt, [l.identificacion, l.nombre, 'Contabilidad', c['empresa_nombre'], c['cuenta'], c['cuenta_nombre'], 'Sí',
                      None, Decimal(c['saldo']), estados.get(l.estado, l.estado)], money_cols=(8, 9))
    # Negocios en $0 por los dos lados: no generan línea, así que no están en las hojas anteriores.
    sueltos = resumen.get('sin_movimiento') or []
    if sueltos:
        sm = wb.create_sheet('Sin movimiento')
        _header(sm, ['Proyecto', 'Negocio', 'Identificación', 'Nombre', 'Situación', 'Estado del negocio'],
                [30, 16, 16, 34, 22, 20])
        for n in sueltos:
            for t in n['titulares']:  # una fila por titular, para poder buscar por cédula
                _row(sm, [n['proyecto'], n['ref'], t['identificacion'], t['nombre'], n['situacion_label'], n['estado']])

    # Saldos escritos a mano porque el archivo de la empresa quedó desactualizado: mandan sobre el archivo.
    manuales = list(conciliacion.saldos_manuales.select_related('empresa', 'created_by'))
    if manuales:
        sa = wb.create_sheet('Saldos a mano')
        _header(sa, ['Empresa', 'Cuenta', 'Nombre de la cuenta', 'Identificación', 'Nombre', 'Saldo a mano',
                     'Saldo del archivo', 'Diferencia', '¿Incluye lo registrado aquí?', 'Nota', 'Quién', 'Cuándo'],
                [26, 14, 30, 16, 34, 16, 16, 16, 24, 40, 16, 18])
        for m in manuales:
            incluye = bool((m.incluidos or {}).get('ajustes') or (m.incluidos or {}).get('facturas'))
            _row(sa, [m.empresa.nombre, m.cuenta, m.cuenta_nombre, m.identificacion, m.nombre, m.saldo,
                      m.saldo_archivo, m.saldo - m.saldo_archivo, 'Sí' if incluye else 'No', m.nota,
                      m.created_by.get_username() if m.created_by else '',
                      timezone.localtime(m.updated_at).strftime('%d/%m/%Y %H:%M') if m.updated_at else ''])

    # Ajustes registrados (todos): solo los «Enviado a Alegra» y «Registrado a mano» mueven el saldo.
    aj = wb.create_sheet('Traslados')
    _header(aj, ['Registrado', 'Referencia', 'Tipo', 'Origen tercero', 'Origen empresa', 'Origen cuenta', 'Destino tercero', 'Destino empresa',
                 'Destino cuenta', 'Valor', 'Nota', 'Vigencia', 'Contabilidad', 'Fecha comprobante', 'Journal / comprobante', 'Error',
                 'Ya viene en el archivo', 'Registrado por'],
            [16, 12, 16, 14, 26, 26, 14, 26, 26, 16, 40, 10, 18, 12, 18, 40, 14, 16])
    nombres = {f.empresa_id: f.empresa.nombre for f in fuentes}
    from conciliacion_terceros.incluidos import ajuste_incluido, por_empresa
    inc = por_empresa(fuentes)
    todos = list(conciliacion.ajustes.select_related('created_by', 'origen_empresa').order_by('created_at', 'id'))
    for a in todos:
        _row(aj, [a.created_at.strftime('%d/%m/%Y %H:%M'), a.referencia, a.get_tipo_display(), a.origen_identificacion,
                  nombres.get(a.origen_empresa_id, a.origen_empresa_id), f'{a.origen_cuenta} {a.origen_cuenta_nombre}',
                  a.destino_identificacion, nombres.get(a.destino_empresa_id, a.destino_empresa_id), f'{a.destino_cuenta} {a.destino_cuenta_nombre}',
                  a.valor, a.nota, 'Anulado' if a.anulado else 'Vigente', a.get_journal_estado_display(),
                  a.fecha.strftime('%d/%m/%Y') if a.fecha else '', a.journal_ref, a.journal_error,
                  'Sí' if ajuste_incluido(a, inc) else '',
                  a.created_by.get_username() if a.created_by else ''], money_cols=(10,),
             fill='F2F3F4' if a.anulado else ('FDECEA' if a.journal_estado == a.JOURNAL_PENDIENTE else None))

    # Empresas sin Alegra: asiento (débito / crédito) de cada traslado para registrarlo a mano.
    manuales = [a for a in todos if not a.anulado and (not a.via_alegra or a.journal_estado == a.JOURNAL_MANUAL)]
    if manuales:
        from conciliacion_terceros.ajustes import lineas_asiento
        mm = wb.create_sheet('Traslados a mano')
        _header(mm, ['Referencia', 'Empresa', 'Tercero', 'Cuenta', 'Nombre cuenta', 'Débito', 'Crédito', 'Motivo', 'Estado',
                     'Fecha', 'Comprobante'], [12, 30, 14, 12, 34, 16, 16, 40, 18, 12, 18])
        for a in manuales:
            for l in lineas_asiento(a):
                _row(mm, [a.referencia, nombres.get(a.origen_empresa_id, a.origen_empresa_id), l['identificacion'], l['cuenta'],
                          l['cuenta_nombre'], l['debito'] or None, l['credito'] or None, a.nota, a.get_journal_estado_display(),
                          a.fecha.strftime('%d/%m/%Y') if a.fecha else '', a.journal_ref],
                     money_cols=(6, 7), fill='FFF4E5' if a.journal_estado == a.JOURNAL_PENDIENTE else None)
    return wb
