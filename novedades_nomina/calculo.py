"""Calcula un dia reportado contra el horario de la persona."""
from novedades_nomina import horas
from novedades_nomina.horas import HorarioInvalido
from novedades_nomina.models import jornada_minutos


def calcular_dia(trabajador, fecha, entrada, almuerzo_desde, almuerzo_hasta, salida, compensado=None, horario=None):
    """
    Devuelve un dict con:
      descanso        True si ese dia no le tocaba trabajar (sin horario o festivo)
      falta_compensar True si es descanso y aun no se ha dicho si se compensa
      horario_texto   el horario que se uso, en palabras
      trabajado_min   minutos trabajados (sin almuerzo)
      detalle         {concepto_aleluya: horas}
    Lanza HorarioInvalido si los datos no cuadran.
    """
    if horario is None:
        horario = trabajador.horario()
    if not horario:
        raise HorarioInvalido(f'{trabajador.nombre} no tiene horario configurado. Pídele a Gestión Humana que lo configure.')

    trabajado = horas.intervalos(fecha, entrada, salida, almuerzo_desde, almuerzo_hasta)
    if horas.minutos(trabajado) > 24 * 60:
        raise HorarioInvalido('Un día no puede tener más de 24 horas trabajadas.')
    nombre_dia = horas.DIAS_SEMANA[fecha.weekday()]
    dia = horario.get(fecha.weekday())
    festivo = horas.es_festivo(fecha)

    resultado = {'descanso': False, 'falta_compensar': False, 'trabajado_min': horas.minutos(trabajado)}
    if dia and not festivo:
        resultado['horario_texto'] = f'{nombre_dia}: {dia.texto}'
        resultado['detalle'] = horas.calcular(trabajado, dia.tramos(fecha))
        return resultado

    resultado['descanso'] = True
    texto = f'{nombre_dia} festivo: día de descanso' if festivo else f'{nombre_dia}: día de descanso'
    if compensado is None:
        resultado.update(falta_compensar=True, horario_texto=texto, detalle={})
        return resultado
    jornada = jornada_minutos(horario)
    if compensado:
        texto += f', se le compensa con otro día (jornada normal de {horas.horas_texto(jornada)})'
    else:
        texto += ', no se le compensa'
    resultado['horario_texto'] = texto
    resultado['detalle'] = horas.calcular(trabajado, None, compensado=compensado, jornada_min=jornada)
    return resultado
