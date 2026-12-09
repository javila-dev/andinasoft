import datetime

from django.conf import settings
from django.db import models

from novedades_nomina import horas as horas_srv

GRUPO_APROBADOR = 'Aprobar novedades de nomina'

# Tipos de ausencia (codigo de Aleluya -> nombre claro). Los primeros son los mas comunes.
AUSENCIAS_COMUNES = [
    ('enjoyed_days', 'Vacaciones', 'fa-umbrella-beach'),
    ('general_incapacity', 'Incapacidad por enfermedad', 'fa-notes-medical'),
    ('labor_incapacity', 'Incapacidad por accidente de trabajo', 'fa-user-injured'),
    ('paid_leave', 'Permiso pagado', 'fa-calendar-check'),
    ('unpaid_leave', 'Permiso sin pago', 'fa-calendar-minus'),
    ('job_abandonment', 'Faltó sin justificar', 'fa-user-slash'),
]
AUSENCIAS_OTRAS = [
    ('bereavement_leave', 'Licencia de luto'),
    ('domestic_calamity_leave', 'Calamidad doméstica'),
    ('family_day_leave', 'Día de la familia'),
    ('emergency_medical_leave', 'Cita médica de urgencia'),
    ('maternity_leave', 'Licencia de maternidad'),
    ('paternity_leave', 'Licencia de paternidad'),
    ('school_obligations_leave', 'Obligaciones escolares como acudiente'),
    ('judicial_or_administrative_summons_leave', 'Citación judicial o administrativa'),
    ('suffrage_leave', 'Licencia por votar (sufragio)'),
    ('bicycle_leave', 'Licencia por uso de la bicicleta'),
    ('childcare_leave', 'Licencia por cuidado de la niñez'),
    ('official_duties_leave', 'Cargo oficial transitorio'),
    ('union_commission_or_funeral_leave', 'Comisión sindical o entierro'),
    ('suspension', 'Suspensión'),
]
AUSENCIAS = [(c, n) for c, n, _ in AUSENCIAS_COMUNES] + AUSENCIAS_OTRAS


class CentroTrabajo(models.Model):
    nombre = models.CharField(max_length=120, unique=True)
    activo = models.BooleanField(default=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = 'centro de trabajo'
        verbose_name_plural = 'centros de trabajo'

    def __str__(self):
        return self.nombre


class Trabajador(models.Model):
    """Copia local de los empleados activos de Aleluya, para asignarles un supervisor."""
    aleluya_id = models.CharField(max_length=36, unique=True)
    company_id = models.CharField(max_length=36)
    empresa = models.CharField(max_length=150)
    nombre = models.CharField(max_length=200)
    cedula = models.CharField(max_length=30, blank=True)
    cargo = models.CharField(max_length=150, blank=True)
    sede = models.CharField(max_length=150, blank=True)
    activo = models.BooleanField(default=True)
    supervisor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='equipo_nomina', db_constraint=False,
    )
    centro = models.ForeignKey(CentroTrabajo, null=True, blank=True, on_delete=models.SET_NULL, related_name='trabajadores')
    horario_propio = models.BooleanField(default=False, help_text='Usa su propio horario en vez del de su centro de trabajo.')
    actualizado = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = 'trabajador'
        verbose_name_plural = 'trabajadores'

    def __str__(self):
        return self.nombre

    @property
    def iniciales(self):
        partes = self.nombre.split()
        return ''.join(p[0] for p in partes[:2]).upper()

    def horario(self):
        """{dia_semana: HorarioDia} que le aplica: el propio o el de su centro."""
        if self.horario_propio:
            qs = HorarioDia.objects.filter(trabajador=self)
        elif self.centro_id:
            qs = HorarioDia.objects.filter(centro_id=self.centro_id)
        else:
            return {}
        return {d.dia_semana: d for d in qs}

    @property
    def origen_horario(self):
        if self.horario_propio:
            return 'Horario propio'
        return f'Horario de {self.centro}' if self.centro_id else 'Sin horario'


class HorarioDia(models.Model):
    """Un dia de la semana de un horario. Si un dia no tiene registro, ese dia es de descanso."""
    centro = models.ForeignKey(CentroTrabajo, null=True, blank=True, on_delete=models.CASCADE, related_name='horario')
    trabajador = models.ForeignKey(Trabajador, null=True, blank=True, on_delete=models.CASCADE, related_name='horario_dias')
    dia_semana = models.PositiveSmallIntegerField(choices=list(enumerate(horas_srv.DIAS_SEMANA)))
    entrada = models.TimeField()
    salida = models.TimeField()
    almuerzo_desde = models.TimeField(null=True, blank=True)
    almuerzo_hasta = models.TimeField(null=True, blank=True)

    class Meta:
        ordering = ['dia_semana']
        constraints = [
            models.UniqueConstraint(fields=['centro', 'dia_semana'], name='nn_horario_centro_dia'),
            models.UniqueConstraint(fields=['trabajador', 'dia_semana'], name='nn_horario_trabajador_dia'),
        ]

    def tramos(self, fecha):
        return horas_srv.intervalos(fecha, self.entrada, self.salida, self.almuerzo_desde, self.almuerzo_hasta)

    @property
    def minutos(self):
        return horas_srv.minutos(self.tramos(datetime.date(2000, 1, 3)))

    @property
    def texto(self):
        t = f'{horas_srv.hora_texto(self.entrada)} a {horas_srv.hora_texto(self.salida)}'
        if self.almuerzo_desde:
            t += f' (almuerzo de {horas_srv.hora_texto(self.almuerzo_desde)} a {horas_srv.hora_texto(self.almuerzo_hasta)})'
        return t


def jornada_minutos(horario):
    """Jornada normal de un dia: la del dia mas largo de su horario."""
    return max((d.minutos for d in horario.values()), default=0)


class Novedad(models.Model):
    HORAS = 'horas'
    AUSENCIA = 'ausencia'
    TIPOS = [(HORAS, 'Horas extra o recargos'), (AUSENCIA, 'Ausencia')]

    PENDIENTE = 'pendiente'
    ENVIANDO = 'enviando'
    ENVIADA = 'enviada'
    RECHAZADA = 'rechazada'
    ERROR = 'error'
    ESTADOS = [
        (PENDIENTE, 'Esperando aprobación'),
        (ENVIANDO, 'Enviando a Aleluya'),
        (ENVIADA, 'Aprobada y registrada en Aleluya'),
        (RECHAZADA, 'Rechazada'),
        (ERROR, 'Aprobada, pero Aleluya no la recibió'),
    ]

    trabajador = models.ForeignKey(Trabajador, on_delete=models.PROTECT, related_name='novedades')
    tipo = models.CharField(max_length=10, choices=TIPOS)

    # Horas: fecha + entrada/almuerzo/salida. Ausencia: fecha (inicio) + fecha_fin.
    fecha = models.DateField()
    hora_entrada = models.TimeField(null=True, blank=True)
    almuerzo_desde = models.TimeField(null=True, blank=True)
    almuerzo_hasta = models.TimeField(null=True, blank=True)
    hora_salida = models.TimeField(null=True, blank=True)
    compensado = models.BooleanField(
        null=True, blank=True, help_text='Solo en dia de descanso: si se le dara otro dia de descanso a cambio.',
    )
    horario_aplicado = models.CharField(max_length=250, blank=True, help_text='Horario contra el que se calculo.')
    horas_detalle = models.JSONField(default=dict, blank=True)
    concepto = models.CharField(max_length=60, blank=True, choices=AUSENCIAS)
    fecha_fin = models.DateField(null=True, blank=True)
    observacion = models.TextField(blank=True)

    estado = models.CharField(max_length=10, choices=ESTADOS, default=PENDIENTE, db_index=True)
    creado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='novedades_nomina_creadas',
                                   db_constraint=False)
    creado_en = models.DateTimeField(auto_now_add=True)
    revisado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name='novedades_nomina_revisadas', db_constraint=False,
    )
    revisado_en = models.DateTimeField(null=True, blank=True)
    motivo_rechazo = models.TextField(blank=True)
    enviado_en = models.DateTimeField(null=True, blank=True)
    periodo_aleluya = models.CharField(max_length=40, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ['-creado_en']
        verbose_name = 'novedad de nómina'
        verbose_name_plural = 'novedades de nómina'

    def __str__(self):
        return f'{self.trabajador} - {self.resumen}'

    @property
    def detalle_legible(self):
        return horas_srv.describir(self.horas_detalle or {})

    @property
    def minutos_trabajados(self):
        if self.tipo != self.HORAS:
            return None
        return horas_srv.minutos(horas_srv.intervalos(
            self.fecha, self.hora_entrada, self.hora_salida, self.almuerzo_desde, self.almuerzo_hasta))

    @property
    def trabajado_texto(self):
        return horas_srv.horas_texto(self.minutos_trabajados)

    @property
    def total_reportado(self):
        return round(sum((self.horas_detalle or {}).values()), 2)

    @property
    def dias(self):
        if self.tipo != self.AUSENCIA or not self.fecha_fin:
            return None
        return (self.fecha_fin - self.fecha).days + 1

    @property
    def resumen(self):
        if self.tipo == self.HORAS:
            return f'Trabajó {self.trabajado_texto}'
        return f'{self.get_concepto_display()} ({self.dias} día{"s" if self.dias != 1 else ""})'

    @property
    def color_estado(self):
        return {
            self.PENDIENTE: 'warning', self.ENVIANDO: 'info', self.ENVIADA: 'success',
            self.RECHAZADA: 'secondary', self.ERROR: 'danger',
        }[self.estado]
