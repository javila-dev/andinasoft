"""
Tests del abono a capital (andinasoft/abono_capital_service.py).

Solo prueban los cálculos puros, sin BD (SimpleTestCase). El flujo completo contra la
BD se verifica con scripts en el entorno de desarrollo.
"""
import random
from decimal import Decimal

from django.test import SimpleTestCase

from andinasoft.abono_capital_service import (
    SIN_ANOMALIAS,
    AbonoCapitalError,
    avisos_previos,
    bajar_valor_cuotas,
    comparar_anomalias,
    distribuir_en_vencidas,
    motivo_no_revertir,
    recalcular_con_extraordinarias,
    recalcular_cuotas,
    resumir_cambios,
    tasa_del_plan,
)

D = Decimal


def _cuota(idcta, cuota, intcte=1, rcdocapital=0, rcdointcte=0):
    return {'idcta': idcta, 'cuota': D(cuota), 'intcte': D(intcte), 'capital': D(cuota) - D(intcte),
            'rcdocapital': D(rcdocapital), 'rcdointcte': D(rcdointcte)}


def _algoritmo_anterior(cuotas, saldo_por_distribuir, tasa):
    """Copia del recálculo que vivía en views._guardar_recaudo (antes del servicio)."""
    cambios = []
    for cta in cuotas:
        if saldo_por_distribuir <= 0:
            cambios.append(('delete', cta['idcta']))
            continue
        intcte_nuevo = round(saldo_por_distribuir * tasa) if cta['intcte'] > 0 else 0
        cap_calculado = cta['cuota'] - intcte_nuevo
        if cap_calculado >= saldo_por_distribuir:
            capital = saldo_por_distribuir
            cambios.append(('update', cta['idcta'], capital, intcte_nuevo, capital + intcte_nuevo))
            saldo_por_distribuir = 0
        else:
            cambios.append(('update', cta['idcta'], cap_calculado, intcte_nuevo, cta['cuota']))
            saldo_por_distribuir -= cap_calculado
    return cambios


class RecalcularCuotasTests(SimpleTestCase):

    def test_acorta_plazo_y_cierra_en_la_ultima_cuota(self):
        cuotas = [_cuota('FN1', 1000), _cuota('FN2', 1000), _cuota('FN3', 1000)]
        cambios, sobrante = recalcular_cuotas(cuotas, D('1500'), D('0.01'))
        self.assertEqual(sobrante, 0)
        self.assertEqual(cambios, [
            ('update', 'FN1', D('985'), D('15'), D('1000')),
            ('update', 'FN2', D('515'), D('5'), D('520')),
            ('delete', 'FN3'),
        ])

    def test_igual_al_algoritmo_anterior_sin_anticipos(self):
        rnd = random.Random(7)
        for _ in range(300):
            tasa = rnd.choice([D('0'), D('0.008'), D('0.0099'), D('0.015'), D('0.02')])
            cuota = D(rnd.randrange(300_000, 3_000_000))
            cuotas = [_cuota(f'FN{i}', cuota, intcte=0 if tasa == 0 else 1) for i in range(rnd.randrange(1, 60))]
            # El saldo debe poder pagarse con esas cuotas (como en un plan real).
            pendiente = D(rnd.randrange(1, int(cuota * len(cuotas) * D('0.6')) + 2))
            nuevo, sobrante = recalcular_cuotas(cuotas, pendiente, tasa)
            if sobrante > 0:
                continue
            viejo = _algoritmo_anterior(cuotas, pendiente, tasa)
            self.assertEqual(
                [tuple(D(str(x)) if not isinstance(x, str) else x for x in c) for c in viejo],
                nuevo,
            )

    def test_respeta_anticipos_y_conserva_el_capital(self):
        rnd = random.Random(11)
        for _ in range(300):
            tasa = rnd.choice([D('0'), D('0.0099'), D('0.015')])
            cuota = D(rnd.randrange(400_000, 2_000_000))
            cuotas = []
            for i in range(rnd.randrange(2, 40)):
                pc = D(rnd.randrange(0, int(cuota * D('0.5')))) if i == 0 and rnd.random() < 0.7 else D(0)
                pi = D(rnd.randrange(0, 5000)) if pc else D(0)
                cuotas.append(_cuota(f'FN{i}', cuota, rcdocapital=pc, rcdointcte=pi))
            pendiente = D(rnd.randrange(0, int(cuota * len(cuotas) * D('0.5')) + 1))
            try:
                cambios, sobrante = recalcular_cuotas(cuotas, pendiente, tasa)
            except AbonoCapitalError:
                continue
            if sobrante > 0:
                continue
            por_id = {c['idcta']: c for c in cuotas}
            capital_total = D(0)
            for cambio in cambios:
                cta = por_id[cambio[1]]
                if cambio[0] == 'delete':
                    self.assertEqual(cta['rcdocapital'] + cta['rcdointcte'], 0,
                                     'no se puede borrar una cuota con recaudos')
                    continue
                _, _, capital, intcte, valor_cuota = cambio
                self.assertGreaterEqual(capital, cta['rcdocapital'])
                self.assertGreaterEqual(intcte, cta['rcdointcte'])
                self.assertEqual(capital + intcte, valor_cuota)
                capital_total += capital
            pagado = sum(c['rcdocapital'] for c in cuotas)
            self.assertEqual(capital_total, pendiente + pagado)

    def test_sin_saldo_deja_lo_pagado_y_borra_lo_demas(self):
        cuotas = [_cuota('FN1', 1000, rcdocapital=200, rcdointcte=10), _cuota('FN2', 1000)]
        cambios, sobrante = recalcular_cuotas(cuotas, D('0'), D('0.01'))
        self.assertEqual(sobrante, 0)
        self.assertEqual(cambios, [
            ('update', 'FN1', D('200'), D('10'), D('210')),
            ('delete', 'FN2'),
        ])

    def test_cuota_parcial_calcula_interes_sobre_saldo_al_inicio(self):
        # FN1 ya tiene 400 de capital anticipado; quedan 1000 por distribuir.
        cuotas = [_cuota('FN1', 600, rcdocapital=400), _cuota('FN2', 600), _cuota('FN3', 600)]
        cambios, sobrante = recalcular_cuotas(cuotas, D('1000'), D('0.01'))
        self.assertEqual(sobrante, 0)
        # Interés FN1 sobre 1400 = 14; capital 586 (400 ya pagado + 186 nuevo).
        self.assertEqual(cambios[0], ('update', 'FN1', D('586'), D('14'), D('600')))
        # Quedan 814: FN2 interés 8, capital 592; quedan 222 -> FN3 cierra.
        self.assertEqual(cambios[1], ('update', 'FN2', D('592'), D('8'), D('600')))
        self.assertEqual(cambios[2], ('update', 'FN3', D('222'), D('2'), D('224')))

    def test_cuotas_sin_interes_se_quedan_sin_interes(self):
        cuotas = [_cuota('CI1', 500, intcte=0), _cuota('FN1', 1000)]
        cambios, _ = recalcular_cuotas(cuotas, D('800'), D('0.015'))
        self.assertEqual(cambios[0], ('update', 'CI1', D('500'), D('0'), D('500')))

    def test_cuota_que_no_cubre_el_interes_falla(self):
        cuotas = [_cuota('FN1', 10)]
        with self.assertRaises(AbonoCapitalError):
            recalcular_cuotas(cuotas, D('100000'), D('0.015'))

    def test_cuotas_insuficientes_dejan_sobrante(self):
        cuotas = [_cuota('FN1', 100, intcte=0)]
        _, sobrante = recalcular_cuotas(cuotas, D('250'), D('0'))
        self.assertEqual(sobrante, D('150'))


class BajarValorCuotasTests(SimpleTestCase):
    """Modalidad "reducir la cuota": mismas fechas, cuota menor."""

    def _plan(self, n, tasa, capital):
        """Plan de cuota fija real: interés sobre el saldo y la última cierra."""
        tasa, saldo = D(tasa), D(capital)
        cuota = D(round(saldo * tasa / (1 - (1 + tasa) ** -n))) if tasa else D(round(saldo / n))
        plan = []
        for i in range(1, n + 1):
            interes = D(round(saldo * tasa))
            cap = saldo if i == n else cuota - interes
            plan.append(_cuota(f'FN{i}', cap + interes, intcte=interes))
            saldo -= cap
        return plan

    def test_misma_cantidad_de_cuotas_y_cuota_fija_del_nuevo_saldo(self):
        cambios = bajar_valor_cuotas(self._plan(12, '0.01', 12_000_000), D('6000000'))
        self.assertEqual([c[0] for c in cambios], ['update'] * 12)
        self.assertEqual(sum(c[2] for c in cambios), D('6000000'))
        # Cuota fija para 6.000.000 a 12 meses al 1%: 533.093
        for cambio in cambios:
            self.assertLess(abs(cambio[4] - D('533093')), 15)
        self.assertEqual(len({c[4] for c in cambios[:-1]}), 1)
        self.assertLessEqual(abs(cambios[0][3] - D('60000')), 1)  # 1% de 6.000.000

    def test_no_toca_cuota_inicial_ni_extraordinaria(self):
        cuotas = ([_cuota('CI1', 500_000, intcte=0)] + self._plan(10, '0.01', 5_000_000)
                  + [_cuota('CE1', 300_000, intcte=20_000)])
        cambios = bajar_valor_cuotas(cuotas, D('3780000'))  # abona 2.000.000 de 5.780.000
        self.assertEqual({c[1][:2] for c in cambios}, {'FN'})
        self.assertEqual(sum(c[2] for c in cambios), D('3000000'))

    def test_si_el_abono_cubre_la_financiacion_bajan_todas(self):
        cuotas = [_cuota('CI1', 1_000_000, intcte=0), _cuota('CI2', 1_000_000, intcte=0),
                  _cuota('FN1', 500_000, intcte=0), _cuota('FN2', 500_000, intcte=0)]
        cambios = bajar_valor_cuotas(cuotas, D('1500000'))
        self.assertEqual([c[4] for c in cambios], [D('500000'), D('500000'), D('250000'), D('250000')])

    def test_conserva_capital_y_anticipos_y_nunca_sube_la_cuota(self):
        rnd = random.Random(23)
        for _ in range(200):
            capital = rnd.randrange(5_000_000, 90_000_000)
            cuotas = self._plan(rnd.randrange(2, 60), rnd.choice(['0', '0.0099', '0.015']), capital)
            if rnd.random() < 0.5:
                cuotas[0]['rcdocapital'] = D(rnd.randrange(1, int(cuotas[0]['capital'])))
                cuotas[0]['rcdointcte'] = cuotas[0]['intcte']
            debe = capital - cuotas[0]['rcdocapital']
            pendiente = D(rnd.randrange(1, int(debe)))
            cambios = bajar_valor_cuotas(cuotas, pendiente)
            por_id = {c['idcta']: c for c in cuotas}
            total = D(0)
            for cambio in cambios:
                cta = por_id[cambio[1]]
                if cambio[0] == 'delete':
                    self.assertEqual(cta['rcdocapital'] + cta['rcdointcte'], 0)
                    continue
                _, _, cap, interes, valor = cambio
                self.assertGreaterEqual(cap, cta['rcdocapital'])
                self.assertGreaterEqual(interes, cta['rcdointcte'])
                self.assertLessEqual(interes, cta['intcte'])
                self.assertEqual(cap + interes, valor)
                self.assertLessEqual(valor, cta['cuota'] + 60)
                total += cap
            self.assertEqual(total, pendiente + cuotas[0]['rcdocapital'])

    def test_resumen_compara_antes_y_despues(self):
        cuotas = [{**c, 'fecha': i} for i, c in enumerate(self._plan(12, '0.01', 12_000_000), 1)]
        cuotas.append({**_cuota('CE1', 100_000, intcte=0), 'fecha': 13})
        tiempo = resumir_cambios(cuotas, recalcular_cuotas(cuotas, D('6000000'), D('0.01'))[0])
        cuota = resumir_cambios(cuotas, bajar_valor_cuotas(cuotas, D('6000000')))
        self.assertEqual(tiempo['valor_despues'], tiempo['valor_antes'])
        self.assertLess(tiempo['cuotas_despues'], 12)
        self.assertLess(tiempo['fin_despues'], tiempo['fin_antes'])
        self.assertEqual((cuota['cuotas_despues'], cuota['fin_despues']), (12, 12))
        self.assertLess(cuota['valor_despues'], cuota['valor_antes'])
        self.assertLess(tiempo['interes_despues'], cuota['interes_despues'])


class PlanConExtraordinariasTests(SimpleTestCase):
    """FN y CE liquidan interés sobre su propio saldo (así nacen los planes)."""

    TASA = D('0.015')

    def setUp(self):
        plan = BajarValorCuotasTests()._plan
        fn = [{**c, 'fecha': i} for i, c in enumerate(plan(24, '0.015', 20_000_000), 1)]
        ce = [{**c, 'idcta': f'CE{i}', 'fecha': i * 6} for i, c in enumerate(plan(4, '0.09', 10_000_000), 1)]
        self.cuotas = sorted(fn + ce, key=lambda c: (c['fecha'], c['idcta']))
        self.interes = sum(c['intcte'] for c in self.cuotas)

    def _recalcular(self, pendiente, modalidad, alcance):
        cambios, sobrante = recalcular_con_extraordinarias(
            self.cuotas, D(pendiente), self.TASA, modalidad, alcance)
        self.assertLessEqual(sobrante, 1)
        hechos = {c[1]: c for c in cambios}
        plan = {}
        for c in self.cuotas:
            nuevo = hechos.get(c['idcta'], ('update', c['idcta'], c['capital'], c['intcte'], c['cuota']))
            if nuevo[0] == 'update':
                self.assertEqual(nuevo[2] + nuevo[3], nuevo[4])
                self.assertLessEqual(nuevo[4], c['cuota'] + 60)
                plan[c['idcta']] = nuevo
        self.assertEqual(sum(c[2] for c in plan.values()), D(pendiente))
        self.assertLessEqual(sum(c[3] for c in plan.values()), self.interes)
        return plan

    def test_todas_baja_en_proporcion(self):
        plan = self._recalcular('15000000', 'cuota', 'todas')
        for c in self.cuotas:
            self.assertLess(abs(plan[c['idcta']][4] - c['cuota'] / 2), 40)

    def test_tiempo_todas_acorta_mensuales_y_baja_extraordinarias(self):
        plan = self._recalcular('15000000', 'tiempo', 'todas')
        self.assertEqual(sum(c[2] for i, c in plan.items() if i[:2] == 'CE'), D('5000000'))
        self.assertLess(len([i for i in plan if i[:2] == 'FN']), 24)
        self.assertEqual(plan['FN1'][3], D('150000'))  # 1,5% de los 10.000.000 de las FN

    def test_solo_mensuales_no_toca_las_extraordinarias(self):
        for modalidad in ('tiempo', 'cuota'):
            plan = self._recalcular('25000000', modalidad, 'mensuales')
            for c in self.cuotas:
                if c['idcta'].startswith('CE'):
                    self.assertEqual(plan[c['idcta']][4], c['cuota'])

    def test_solo_mensuales_lo_que_sobra_baja_las_extraordinarias(self):
        for modalidad in ('tiempo', 'cuota'):
            plan = self._recalcular('5000000', modalidad, 'mensuales')
            self.assertEqual({i[:2] for i in plan}, {'CE'})

    def test_abonos_de_cualquier_tamano(self):
        for pendiente in (1, 10, 999, 1_234_567, 19_999_999, 29_000_001, 29_999_990):
            for modalidad in ('tiempo', 'cuota'):
                for alcance in ('todas', 'mensuales'):
                    with self.subTest(pendiente=pendiente, modalidad=modalidad, alcance=alcance):
                        self._recalcular(pendiente, modalidad, alcance)

    def test_tasa_cuando_solo_quedan_extraordinarias(self):
        solo_ce = [c for c in self.cuotas if c['idcta'].startswith('CE')]
        self.assertEqual(tasa_del_plan(solo_ce, self.TASA), D('0.09'))
        self.assertEqual(tasa_del_plan(self.cuotas, self.TASA), self.TASA)

    def test_no_toca_la_cuota_inicial(self):
        ci = [{'idcta': f'CI{i}', 'fecha': i, 'cuota': D(2_000_000), 'capital': D(2_000_000),
               'intcte': D(0), 'rcdocapital': D(0), 'rcdointcte': D(0)} for i in (1, 2)]
        self.cuotas = sorted(ci + self.cuotas, key=lambda c: (c['fecha'], c['idcta']))
        for modalidad in ('tiempo', 'cuota'):
            for alcance in ('todas', 'mensuales'):
                plan = self._recalcular('19000000', modalidad, alcance)
                self.assertEqual([plan[i][4] for i in ('CI1', 'CI2')], [2_000_000, 2_000_000])
                # Solo baja si ya no queda nada de mensuales ni extraordinarias.
                plan = self._recalcular('3000000', modalidad, alcance)
                self.assertEqual({i[:2] for i in plan}, {'CI'})

    def test_tasa_con_cuota_inicial_y_extraordinarias(self):
        ci = [{'idcta': 'CI1', 'capital': D(2_000_000), 'intcte': D(0)}]
        solo_ce = [c for c in self.cuotas if c['idcta'].startswith('CE')]
        self.assertEqual(tasa_del_plan(ci + solo_ce, self.TASA), D('0.09'))

    def test_resumen_no_cuenta_el_interes_ya_pagado(self):
        antes = resumir_cambios(self.cuotas, [])['interes_despues']
        self.cuotas[0] = {**self.cuotas[0], 'rcdointcte': D(20_000)}
        self.assertEqual(resumir_cambios(self.cuotas, [])['interes_despues'], antes - 20_000)

    def test_resumen_separa_mensuales_y_extraordinarias(self):
        cambios, _ = recalcular_con_extraordinarias(self.cuotas, D('15000000'), self.TASA, 'cuota', 'todas')
        r = resumir_cambios(self.cuotas, cambios)
        self.assertEqual((r['cuotas_antes'], r['cuotas_despues'], r['ce_cuotas']), (24, 24, 4))
        self.assertLess(r['ce_despues'], r['ce_antes'])


class RevertirAbonoTests(SimpleTestCase):
    """Al desvincular un abono, el plan solo vuelve atrás si nada más lo cambió."""

    def setUp(self):
        self.previo = self._plan(FN1=(100, 10, 1), FN2=(100, 10, 2), FN3=(100, 10, 3))
        self.actual = self._plan(FN1=(105, 5, 1), CO1=(130, 0, 1), FN2=(65, 2, 2))

    def _plan(self, **cuotas):
        # Miles de pesos, para que las diferencias pasen las tolerancias.
        return {k: {'capital': D(c * 1000), 'intcte': D(i * 1000), 'cuota': D((c + i) * 1000), 'fecha': f}
                for k, (c, i, f) in cuotas.items()}

    def _motivo(self, recaudado=None):
        return motivo_no_revertir(self.actual, self.previo, {'CO1'}, recaudado or {})

    def test_solo_el_abono(self):
        self.assertEqual(self._motivo(), '')
        self.assertEqual(self._motivo({'FN1': (D(50_000), D(5_000)), 'ADJ1': (D(1), D(0))}), '')

    def test_cambio_el_capital(self):
        self.actual['FN2']['capital'] += 5000
        self.assertIn('capital', self._motivo())

    def test_cuota_nueva_movida_o_mas_alta(self):
        for cambio in ({'fecha': 9}, {'cuota': D(200_000)}):
            with self.subTest(cambio=cambio):
                self.setUp()
                self.actual['FN2'].update(cambio)
                self.assertIn('FN2', self._motivo())
        self.setUp()
        self.actual['FN9'] = self.actual.pop('FN2')
        self.assertIn('FN9', self._motivo())

    def test_pago_posterior_que_no_cabe_en_el_plan_anterior(self):
        self.assertIn('FN1', self._motivo({'FN1': (D(105_000), D(5_000))}))


class OpcionesAbonoTests(SimpleTestCase):
    """Lo que escoge el usuario manda; lo que falta sale de la solicitud."""

    def _opciones(self, modalidad, mes, solicitud=None, numsolic='7', alcance=None):
        from unittest.mock import patch
        from andinasoft.views import _opciones_abono
        with patch('andinasoft.views.recibos_internos') as modelo:
            modelo.objects.using.return_value.filter.return_value.first.return_value = solicitud
            r = _opciones_abono({'abono_modalidad': modalidad, 'pagar_cuota_mes': mes,
                                 'abono_alcance': alcance}, numsolic)
            return r['modalidad'], r['pagar_cuota_mes'], r['alcance']

    def test_prioridades(self):
        from types import SimpleNamespace
        solicitud = SimpleNamespace(abono_modalidad='cuota', abono_paga_cuota_mes=True, abono_alcance='mensuales')
        vieja = SimpleNamespace(abono_modalidad=None, abono_paga_cuota_mes=None, abono_alcance=None)
        self.assertEqual(self._opciones('', '', solicitud), ('cuota', True, 'mensuales'))
        self.assertEqual(self._opciones('tiempo', 'no', solicitud, alcance='todas'), ('tiempo', False, 'todas'))
        self.assertEqual(self._opciones('', 'si', vieja), ('tiempo', True, 'todas'))
        self.assertEqual(self._opciones(None, None, None, numsolic=None), ('tiempo', False, 'todas'))


class GuardarRecaudoAbonoTests(SimpleTestCase):
    """El recibo nuevo marcado como abono delega en el servicio y no se crea si falla."""

    def _guardar(self, **cleaned):
        from unittest.mock import Mock
        from andinasoft.views import _guardar_recaudo
        datos = {
            'abonocapital': True, 'fecha': '2026-11-25', 'fecha_pago': '2026-11-24',
            'forma_pago': 'Efectivo', 'condonacion_mora': 'No', 'valor': '5,000,000',
            'concepto': 'Abono', 'condonacion_porc': None, 'numsolicitud': None,
        }
        datos.update(cleaned)
        form = Mock(cleaned_data=datos)
        form.is_valid.return_value = True
        return _guardar_recaudo(
            request=Mock(session={}), proyecto='Casas de Verano', adj='ADJ1',
            titulares=Mock(), saldo_cuotas=[], saldos_cuotas=[],
            consecutivo=Mock(consecutivo=999), obj_adj=Mock(), form_recibo=form, form_token='t',
        )

    def test_abono_rechazado_no_crea_el_recibo(self):
        from unittest.mock import patch
        error = AbonoCapitalError('La validación del plan falló.', [{'message': 'Capital del plan cambió', 'code': 'X'}])
        with patch('andinasoft.views.novacion_pendiente_origen', return_value=None), \
             patch('andinasoft.views.validar_recaudo_caja_abierta'), \
             patch('andinasoft.views.aplicar_abono_capital', side_effect=error) as abono, \
             patch('andinasoft.views.Recaudos_general') as rg:
            updates, alerts, should_return = self._guardar()
        self.assertTrue(should_return)
        self.assertEqual(alerts[0]['code'], 'ABONO_CAPITAL_VALIDATION_FAILED')
        self.assertIn('Capital del plan cambió', alerts[0]['message'])
        self.assertEqual(updates['titulo'], 'Abono a capital rechazado')
        rg.objects.using.return_value.create.assert_not_called()
        kwargs = abono.call_args.kwargs
        self.assertEqual((kwargs['nro_recibo'], kwargs['valor'], kwargs['fecha_corte'], kwargs['cobro_mora']),
                         ('999', 5000000, '2026-11-24', 1))
        self.assertEqual((kwargs['modalidad'], kwargs['pagar_cuota_mes']), ('tiempo', False))


class DistribuirEnVencidasTests(SimpleTestCase):

    def test_orden_mora_interes_capital_y_sobrante(self):
        cuotas = [
            {'idcta': 'FN1', 'saldocapital': D('900'), 'saldointcte': D('100'), 'mora': D('50')},
            {'idcta': 'FN2', 'saldocapital': D('900'), 'saldointcte': D('100'), 'mora': D('0')},
        ]
        lineas, sobrante = distribuir_en_vencidas(cuotas, D('2500'))
        self.assertEqual(lineas, [
            {'idcta': 'FN1', 'mora': D('50'), 'interes': D('100'), 'capital': D('900')},
            {'idcta': 'FN2', 'mora': D('0'), 'interes': D('100'), 'capital': D('900')},
        ])
        self.assertEqual(sobrante, D('450'))

    def test_pago_parcial_no_deja_sobrante(self):
        cuotas = [{'idcta': 'FN1', 'saldocapital': D('900'), 'saldointcte': D('100'), 'mora': D('50')}]
        lineas, sobrante = distribuir_en_vencidas(cuotas, D('120'))
        self.assertEqual(lineas, [{'idcta': 'FN1', 'mora': D('50'), 'interes': D('70'), 'capital': D('0')}])
        self.assertEqual(sobrante, 0)

    def test_saldos_negativos_no_restan(self):
        cuotas = [{'idcta': 'FN1', 'saldocapital': D('-5'), 'saldointcte': D('0'), 'mora': D('0')}]
        lineas, sobrante = distribuir_en_vencidas(cuotas, D('100'))
        self.assertEqual(lineas, [])
        self.assertEqual(sobrante, D('100'))


class CompararAnomaliasTests(SimpleTestCase):
    """El abono solo se rechaza por lo que él mismo daña, no por descuadres viejos."""

    def _estado(self, **cambios):
        estado = {**SIN_ANOMALIAS, 'cap_plan': D('1000'), 'cap_saldos': D('1000'),
                  'cap_recaudado': D('400'), 'cap_rcdo_saldos': D('400')}
        estado.update(cambios)
        return estado

    def test_negativo_viejo_que_no_cambia_no_bloquea_y_se_avisa(self):
        antes = self._estado(capital_negativo={'FN16': D('-995.25')})
        despues = self._estado(capital_negativo={'FN16': D('-995.25')})
        self.assertEqual(comparar_anomalias(antes, despues, D('1000')), [])
        avisos = avisos_previos(antes)
        self.assertEqual(avisos[0]['severity'], 'warning')
        self.assertIn('FN16', avisos[0]['message'])

    def test_negativo_nuevo_bloquea(self):
        antes = self._estado(capital_negativo={'FN16': D('-995.25')})
        despues = self._estado(capital_negativo={'FN16': D('-995.25'), 'FN40': D('-500')})
        errores = comparar_anomalias(antes, despues)
        self.assertEqual([e['code'] for e in errores], ['SALDO_CAPITAL_NEGATIVO'])
        self.assertIn('FN40', errores[0]['message'])
        self.assertNotIn('FN16', errores[0]['message'])

    def test_negativo_viejo_que_empeora_bloquea(self):
        antes = self._estado(interes_negativo={'FN16': D('-10')})
        despues = self._estado(interes_negativo={'FN16': D('-300')})
        self.assertEqual([e['code'] for e in comparar_anomalias(antes, despues)],
                         ['SALDO_INTERES_NEGATIVO'])

    def test_descuadre_de_totales_siempre_bloquea_aunque_ya_existiera(self):
        antes = self._estado(cap_recaudado=D('450'), cap_saldos=D('900'))
        errores = comparar_anomalias(antes, self._estado(cap_recaudado=D('450'), cap_saldos=D('900')))
        self.assertEqual({e['code'] for e in errores},
                         {'CAPITAL_RECAUDADO_MISMATCH', 'CAPITAL_PLAN_MISMATCH'})
        self.assertEqual(avisos_previos(antes), [])

    def test_sin_foto_previa_valida_todo(self):
        despues = self._estado(capital_negativo={'FN16': D('-995.25')},
                               descuadradas=['FN3'], cap_saldos=D('900'))
        codigos = {e['code'] for e in comparar_anomalias(None, despues)}
        self.assertEqual(codigos, {'SALDO_CAPITAL_NEGATIVO', 'CUOTAS_DESCUADRADAS',
                                   'CAPITAL_PLAN_MISMATCH'})

    def test_capital_total_que_cambia_bloquea(self):
        errores = comparar_anomalias(self._estado(), self._estado(cap_plan=D('1200'), cap_saldos=D('1200')),
                                     capital_plan_antes=D('1000'))
        self.assertEqual([e['code'] for e in errores], ['CAPITAL_TOTAL_CAMBIO'])
