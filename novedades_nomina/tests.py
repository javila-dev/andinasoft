import datetime as dt

from django.test import SimpleTestCase

from novedades_nomina import horas
from novedades_nomina.horas import HorarioInvalido


def t(h, m=0):
    return dt.time(h, m)


MARTES = dt.date(2026, 11, 24)
SABADO = dt.date(2026, 11, 28)
DOMINGO = dt.date(2026, 11, 29)
FESTIVO = dt.date(2026, 12, 8)  # martes festivo


def oficina(fecha):
    """7:00 a 5:00 con almuerzo de 12 a 1 (9 h)."""
    return horas.intervalos(fecha, t(7), t(17), t(12), t(13))


class FestivosTests(SimpleTestCase):
    def test_festivos_2026(self):
        esperados = [
            dt.date(2026, 1, 1), dt.date(2026, 1, 12), dt.date(2026, 3, 23), dt.date(2026, 4, 2),
            dt.date(2026, 4, 3), dt.date(2026, 5, 1), dt.date(2026, 5, 18), dt.date(2026, 6, 8),
            dt.date(2026, 6, 15), dt.date(2026, 6, 29), dt.date(2026, 7, 20), dt.date(2026, 8, 7),
            dt.date(2026, 8, 17), dt.date(2026, 10, 12), dt.date(2026, 11, 2), dt.date(2026, 11, 16),
            dt.date(2026, 12, 8), dt.date(2026, 12, 25),
        ]
        self.assertEqual(sorted(horas.festivos(2026)), esperados)


class IntervalosTests(SimpleTestCase):
    def test_descuenta_almuerzo(self):
        self.assertEqual(horas.minutos(oficina(MARTES)), 9 * 60)

    def test_turno_que_pasa_medianoche_con_almuerzo(self):
        tramos = horas.intervalos(MARTES, t(18), t(6), t(0), t(1))
        self.assertEqual(horas.minutos(tramos), 11 * 60)

    def test_almuerzo_fuera_del_turno(self):
        with self.assertRaises(HorarioInvalido):
            horas.intervalos(MARTES, t(8), t(12), t(13), t(14))

    def test_almuerzo_incompleto(self):
        with self.assertRaises(HorarioInvalido):
            horas.intervalos(MARTES, t(8), t(17), t(12), None)


class DiaConHorarioTests(SimpleTestCase):
    def test_cumplio_su_horario_no_genera_nada(self):
        self.assertEqual(horas.calcular(oficina(MARTES), oficina(MARTES)), {})

    def test_se_quedo_despues_de_la_salida(self):
        trabajado = horas.intervalos(MARTES, t(7), t(21), t(12), t(13))
        self.assertEqual(horas.calcular(trabajado, oficina(MARTES)), {'daily_hour': 2, 'nightly_hour': 2})

    def test_llego_antes(self):
        trabajado = horas.intervalos(MARTES, t(5), t(17), t(12), t(13))
        self.assertEqual(horas.calcular(trabajado, oficina(MARTES)), {'nightly_hour': 1, 'daily_hour': 1})

    def test_trabajo_durante_el_almuerzo(self):
        trabajado = horas.intervalos(MARTES, t(7), t(17))
        self.assertEqual(horas.calcular(trabajado, oficina(MARTES)), {'daily_hour': 1})

    def test_turno_normal_nocturno_genera_recargo(self):
        programado = horas.intervalos(MARTES, t(14), t(22))
        self.assertEqual(horas.calcular(programado, programado), {'nightly_surcharge': 3})

    def test_domingo_dentro_del_horario_es_recargo(self):
        programado = horas.intervalos(DOMINGO, t(8), t(14))
        trabajado = horas.intervalos(DOMINGO, t(8), t(16))
        self.assertEqual(horas.calcular(trabajado, programado), {'dominical_daily_hour': 2, 'dominical_surcharge': 6})

    def test_vigilante_pasa_la_medianoche_del_domingo(self):
        programado = horas.intervalos(DOMINGO, t(18), t(6))
        trabajado = horas.intervalos(DOMINGO, t(18), t(8))
        self.assertEqual(horas.calcular(trabajado, programado), {
            'daily_hour': 2,                        # lunes 6 a 8 a. m.
            'dominical_surcharge': 1,               # domingo 6 a 7 p. m.
            'nightly_surcharge': 6,                 # lunes 0 a 6 a. m.
            'dominical_and_nightly_surcharge': 5,   # domingo 7 p. m. a medianoche
        })


class DiaDeDescansoTests(SimpleTestCase):
    def test_sabado_no_compensado_todo_extra(self):
        trabajado = horas.intervalos(SABADO, t(8), t(14))
        self.assertEqual(horas.calcular(trabajado, None, compensado=False, jornada_min=540), {'daily_hour': 6})

    def test_domingo_compensado_jornada_es_recargo_y_resto_extra(self):
        trabajado = horas.intervalos(DOMINGO, t(7), t(19), t(12), t(13))  # 11 h
        self.assertEqual(
            horas.calcular(trabajado, None, compensado=True, jornada_min=540),
            {'dominical_daily_hour': 2, 'dominical_surcharge': 9},
        )

    def test_domingo_no_compensado(self):
        trabajado = horas.intervalos(DOMINGO, t(17), t(21))
        self.assertEqual(
            horas.calcular(trabajado, None, compensado=False),
            {'dominical_daily_hour': 2, 'dominical_nightly_hour': 2},
        )

    def test_festivo_entre_semana_cuenta_como_dominical(self):
        trabajado = horas.intervalos(FESTIVO, t(8), t(10))
        self.assertEqual(horas.calcular(trabajado, None, compensado=False), {'dominical_daily_hour': 2})

    def test_fracciones(self):
        trabajado = horas.intervalos(MARTES, t(7), t(17, 45), t(12), t(13))
        self.assertEqual(horas.calcular(trabajado, oficina(MARTES)), {'daily_hour': 0.75})
