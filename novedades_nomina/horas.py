"""Compara lo que trabajó una persona un día contra su horario y lo traduce a conceptos de Aleluya.

Reglas (Colombia):
- Hora nocturna: de 7:00 p. m. a 6:00 a. m. (Ley 2466 de 2025).
- Domingo o festivo se mira minuto a minuto: un turno que empieza el domingo y termina el lunes
  solo es dominical hasta la medianoche.
- Día con horario: lo trabajado DENTRO del horario es jornada normal (solo genera recargo si es de
  noche o en domingo/festivo); lo trabajado FUERA del horario es hora extra.
- Día de descanso (sin horario ese día, o festivo):
    * si se le compensa con otro día de descanso, las primeras horas hasta completar su jornada
      son jornada normal (recargo) y el resto es extra;
    * si no se le compensa, todo lo trabajado es hora extra.
"""
import datetime
from functools import lru_cache

NOCHE_DESDE = datetime.time(19, 0)
NOCHE_HASTA = datetime.time(6, 0)
UN_DIA = datetime.timedelta(days=1)
UN_MINUTO = datetime.timedelta(minutes=1)


def maximo_semanal(fecha=None):
    """Jornada maxima legal semanal (Ley 2101 de 2021): 44 h desde jul-2025, 42 h desde jul-2026."""
    fecha = fecha or datetime.date.today()
    return 42 if fecha >= datetime.date(2026, 7, 15) else 44

DIAS_SEMANA = ['Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado', 'Domingo']

# Orden y nombres claros para mostrar en pantalla.
CONCEPTOS = [
    ('daily_hour', 'Horas extra de día'),
    ('nightly_hour', 'Horas extra de noche'),
    ('dominical_daily_hour', 'Horas extra de día en domingo o festivo'),
    ('dominical_nightly_hour', 'Horas extra de noche en domingo o festivo'),
    ('nightly_surcharge', 'Recargo nocturno'),
    ('dominical_surcharge', 'Recargo por domingo o festivo'),
    ('dominical_and_nightly_surcharge', 'Recargo nocturno en domingo o festivo'),
]
NOMBRES = dict(CONCEPTOS)

# (es_extra, de_noche, domingo_o_festivo) -> concepto. Jornada normal de día entre semana no genera nada.
_MAPA = {
    (True, False, False): 'daily_hour',
    (True, True, False): 'nightly_hour',
    (True, False, True): 'dominical_daily_hour',
    (True, True, True): 'dominical_nightly_hour',
    (False, True, False): 'nightly_surcharge',
    (False, False, True): 'dominical_surcharge',
    (False, True, True): 'dominical_and_nightly_surcharge',
}


class HorarioInvalido(ValueError):
    pass


# --- Festivos -----------------------------------------------------------------

def _pascua(anio):
    a = anio % 19
    b, c = divmod(anio, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mes = (h + l - 7 * m + 114) // 31
    dia = (h + l - 7 * m + 114) % 31 + 1
    return datetime.date(anio, mes, dia)


def _lunes_siguiente(dia):
    return dia + datetime.timedelta(days=(7 - dia.weekday()) % 7)


@lru_cache(maxsize=None)
def festivos(anio):
    """Festivos de Colombia (Ley 51 de 1983, 'Ley Emiliani')."""
    fijo = lambda m, d: datetime.date(anio, m, d)
    pascua = _pascua(anio)
    dias = lambda n: pascua + datetime.timedelta(days=n)
    return frozenset([
        fijo(1, 1), fijo(5, 1), fijo(7, 20), fijo(8, 7), fijo(12, 8), fijo(12, 25),
        *(_lunes_siguiente(fijo(m, d)) for m, d in ((1, 6), (3, 19), (6, 29), (8, 15), (10, 12), (11, 1), (11, 11))),
        dias(-3), dias(-2),            # Jueves y Viernes Santo
        dias(43), dias(64), dias(71),  # Ascension, Corpus Christi, Sagrado Corazon (trasladados a lunes)
    ])


def es_festivo(dia):
    return dia in festivos(dia.year)


def es_domingo_o_festivo(dia):
    return dia.weekday() == 6 or es_festivo(dia)


def _de_noche(hora):
    return hora >= NOCHE_DESDE or hora < NOCHE_HASTA


# --- Intervalos ---------------------------------------------------------------

def _siguiente(desde, hora, permitir_igual=False):
    """Primer momento con esa hora a partir de `desde` (puede caer al dia siguiente)."""
    momento = datetime.datetime.combine(desde.date(), hora)
    if momento < desde or (momento == desde and not permitir_igual):
        momento += UN_DIA
    return momento


def intervalos(fecha, entrada, salida, almuerzo_desde=None, almuerzo_hasta=None):
    """Tramos trabajados: [(inicio, fin)], descontando el almuerzo. Acepta turnos que pasan la medianoche."""
    if not (entrada and salida):
        raise HorarioInvalido('Falta la hora de entrada o de salida.')
    if entrada == salida:
        raise HorarioInvalido('La hora de entrada y la de salida son iguales.')
    inicio = datetime.datetime.combine(fecha, entrada)
    fin = _siguiente(inicio, salida)
    if bool(almuerzo_desde) != bool(almuerzo_hasta):
        raise HorarioInvalido('Completa las dos horas del almuerzo, o deja las dos vacías.')
    if not almuerzo_desde:
        return [(inicio, fin)]
    a = _siguiente(inicio, almuerzo_desde, permitir_igual=True)
    b = _siguiente(a, almuerzo_hasta)
    if b > fin:
        raise HorarioInvalido('El almuerzo tiene que estar entre la hora de entrada y la de salida.')
    return [t for t in ((inicio, a), (b, fin)) if t[1] > t[0]]


def minutos(tramos):
    return int(sum((f - i).total_seconds() for i, f in tramos) // 60)


def _cada_minuto(tramos):
    for inicio, fin in tramos:
        actual = inicio
        while actual < fin:
            yield actual
            actual += UN_MINUTO


# --- Calculo ------------------------------------------------------------------

def calcular(trabajado, programado=None, compensado=False, jornada_min=0):
    """
    trabajado:  tramos que trabajó ese día.
    programado: tramos de su horario ese día, o None si era día de descanso.
    compensado: solo para día de descanso, si se le dará otro día de descanso a cambio.
    jornada_min: minutos de una jornada normal (para el día de descanso compensado).
    Devuelve {concepto_aleluya: horas}.
    """
    normal_restante = jornada_min if (programado is None and compensado) else 0
    conteo = {}
    for t in _cada_minuto(trabajado):
        if programado is not None:
            es_extra = not any(a <= t < b for a, b in programado)
        elif normal_restante > 0:
            es_extra = False
            normal_restante -= 1
        else:
            es_extra = True
        concepto = _MAPA.get((es_extra, _de_noche(t.time()), es_domingo_o_festivo(t.date())))
        if concepto:
            conteo[concepto] = conteo.get(concepto, 0) + 1
    return {c: round(conteo[c] / 60, 2) for c, _ in CONCEPTOS if c in conteo}


def describir(detalle):
    """Lista de (nombre claro, horas) en orden fijo."""
    return [(NOMBRES[c], detalle[c]) for c, _ in CONCEPTOS if c in detalle]


def hora_texto(h):
    """7:00 a. m. / 12:30 p. m."""
    sufijo = 'a. m.' if h.hour < 12 else 'p. m.'
    hora = h.hour % 12 or 12
    return f'{hora}:{h.minute:02d} {sufijo}'


def horas_texto(minutos_):
    h, m = divmod(int(minutos_), 60)
    return f'{h} h' if not m else f'{h} h {m} min'
