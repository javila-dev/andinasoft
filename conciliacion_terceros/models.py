from decimal import Decimal

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models

from andinasoft.models import empresas


class ConfigEmpresa(models.Model):
    """Lo que se recuerda de una empresa entre conciliaciones: qué cuentas de su archivo se suman."""
    empresa = models.OneToOneField(empresas, on_delete=models.CASCADE, related_name='+', db_constraint=False)
    cuentas = models.JSONField(default=list, blank=True)
    # Numeración (ID de Alegra) de los journals de ajuste; vacío = la predeterminada de Alegra.
    numeracion_journal_id = models.CharField(max_length=40, blank=True, default='')
    # Autorretención de renta: la obligación es de la empresa (responsabilidad 59 del RUT), no del proyecto, así que
    # la tarifa y las dos cuentas se guardan una sola vez por empresa. Tarifa en 0 = esta empresa no autorretiene.
    autorrenta_tarifa = models.DecimalField(max_digits=6, decimal_places=3, default=0)
    autorrenta_cuenta_anticipo_id = models.CharField(max_length=40, blank=True, default='')
    autorrenta_cuenta_anticipo_codigo = models.CharField(max_length=30, blank=True, default='')
    autorrenta_cuenta_anticipo_nombre = models.CharField(max_length=255, blank=True, default='')
    autorrenta_cuenta_pasivo_id = models.CharField(max_length=40, blank=True, default='')
    autorrenta_cuenta_pasivo_codigo = models.CharField(max_length=30, blank=True, default='')
    autorrenta_cuenta_pasivo_nombre = models.CharField(max_length=255, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Configuración de empresa'
        verbose_name_plural = 'Configuración de empresas'

    def __str__(self):
        return f'{self.empresa_id}: {", ".join(self.cuentas or [])}'

    @property
    def autorrenta_activa(self):
        """La empresa autorretiene y están las dos cuentas del asiento: sin esto no se registra nada."""
        return bool(self.autorrenta_tarifa > 0 and self.autorrenta_cuenta_anticipo_id and self.autorrenta_cuenta_pasivo_id)

    def autorrenta_faltantes(self):
        req = {'tarifa': self.autorrenta_tarifa > 0,
               'cuenta del anticipo de renta (débito)': self.autorrenta_cuenta_anticipo_id,
               'cuenta de autorretenciones por pagar (crédito)': self.autorrenta_cuenta_pasivo_id}
        return [k for k, v in req.items() if not v]


class Conciliacion(models.Model):
    ESTADO_BORRADOR = 'borrador'
    ESTADO_CERRADA = 'cerrada'
    ESTADO_CHOICES = (
        (ESTADO_BORRADOR, 'En revisión'),
        (ESTADO_CERRADA, 'Cerrada'),
    )

    # De quién es y de qué año: el archivo de saldos sale por empresa, así que la conciliación también es de una,
    # y el año le pone un final natural (la contabilidad cierra años). Las viejas, de antes de esto, no tienen.
    empresa = models.ForeignKey(empresas, null=True, blank=True, on_delete=models.PROTECT, related_name='+',
                                db_constraint=False)
    anio = models.PositiveIntegerField(null=True, blank=True)
    # Hasta dónde se compara. Hoy lo elige quien la crea; más adelante lo pondrá el archivo vigente.
    fecha_corte = models.DateField()
    tolerancia = models.DecimalField(max_digits=14, decimal_places=2, default=1000)
    # Proyectos de Andinasoft que no entran al cruce (p. ej. inactivos o aún no conciliables).
    proyectos_excluidos = models.JSONField(default=list, blank=True)
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default=ESTADO_BORRADOR)
    resumen = models.JSONField(default=dict, blank=True)
    notas = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Conciliación de terceros'
        verbose_name_plural = 'Conciliaciones de terceros'
        ordering = ['-created_at']

    def __str__(self):
        quien = self.empresa.nombre if self.empresa_id else 'todas las empresas'
        return f'Conciliación {quien} {self.anio or self.fecha_corte.year} (corte {self.fecha_corte})'

    @property
    def titulo(self):
        """Cómo se nombra en pantalla: la empresa y el año, que es lo que la distingue de las demás."""
        if not self.empresa_id:
            return f'Conciliación al {self.fecha_corte:%d/%m/%Y}'
        return f'{self.empresa.nombre} · {self.anio or self.fecha_corte.year}'


class FuenteConciliacion(models.Model):
    """Archivo de saldos por tercero de una empresa (Alegra, SIIGO...) dentro de una conciliación."""
    FORMATO_ALEGRA = 'alegra_balance_tercero'
    FORMATO_SIIGO = 'siigo_terceros_cuenta'
    FORMATO_CHOICES = (
        (FORMATO_ALEGRA, 'Alegra · Balance de prueba por tercero (.xlsx)'),
        (FORMATO_SIIGO, 'SIIGO · Terceros detallado por cuenta (.xlsx)'),
    )

    conciliacion = models.ForeignKey(Conciliacion, on_delete=models.CASCADE, related_name='fuentes')
    empresa = models.ForeignKey(empresas, on_delete=models.PROTECT, related_name='+', db_constraint=False)
    formato = models.CharField(max_length=40, choices=FORMATO_CHOICES)
    archivo = models.CharField(max_length=500)
    archivo_nombre = models.CharField(max_length=255, blank=True, default='')
    fecha_corte_archivo = models.DateField(null=True, blank=True)
    # Cuentas del archivo que se suman; el resto se descarta.
    cuentas_usadas = models.JSONField(default=list, blank=True)
    confirmada = models.BooleanField(default=False)
    # Cuándo se cargó el archivo vigente (created_at no cambia al recargar) y cuál había antes, para comparar saldos.
    cargado_en = models.DateTimeField(null=True, blank=True)
    # Cuándo lo generó la contabilidad (Alegra lo escribe en la cabecera). Con esto se sabe qué movimientos
    # alcanzó a ver el archivo, sin tener que preguntarlo.
    generado_en = models.DateField(null=True, blank=True)
    anterior = models.JSONField(default=dict, blank=True)  # {archivo, formato, archivo_nombre, cargado_en}
    # Movimientos de la conciliación que este archivo ya trae (fecha dentro del corte, registrados antes de exportarlo):
    # el engine no los vuelve a sumar en esta empresa. {'ajustes': [ids], 'facturas': [ids]}
    incluidos = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Fuente de conciliación'
        verbose_name_plural = 'Fuentes de conciliación'
        ordering = ['empresa__nombre']
        constraints = [
            models.UniqueConstraint(fields=['conciliacion', 'empresa'], name='unique_fuente_empresa'),
        ]

    def __str__(self):
        return f'{self.conciliacion_id} {self.empresa_id} {self.formato}'


class AjusteConciliacion(models.Model):
    """
    Traslado de saldo contable registrado durante la revisión: de (tercero, empresa, cuenta) a
    (tercero, empresa, cuenta). No modifica los archivos cargados: el saldo contable de cada tercero
    se recalcula como saldo del archivo + ajustes aplicados.

    Un ajuste solo cuenta (está aplicado) cuando Alegra confirmó el journal (`enviado`) o, en empresas sin
    Alegra, cuando alguien marcó que ya lo registró a mano (`manual`). Mientras esté `pendiente` no mueve saldos.
    """
    TIPO_CUENTA = 'cuenta'
    TIPO_TERCERO = 'tercero'
    # Cruce del saldo contra una cuenta que no hace parte de la conciliación (p. ej. anticipos contra clientes 13):
    # solo baja el origen; la otra cuenta no se concilia.
    TIPO_CRUCE = 'cruce'
    TIPO_CHOICES = (
        (TIPO_CUENTA, 'Entre cuentas del mismo tercero'),
        (TIPO_TERCERO, 'Entre terceros'),
        (TIPO_CRUCE, 'Cruce con otra cuenta'),
    )
    JOURNAL_PENDIENTE = 'pendiente'
    JOURNAL_ENVIADO = 'enviado'
    JOURNAL_MANUAL = 'manual'
    JOURNAL_CHOICES = (
        (JOURNAL_PENDIENTE, 'Pendiente'),
        (JOURNAL_ENVIADO, 'Enviado a Alegra'),
        (JOURNAL_MANUAL, 'Registrado a mano'),
    )
    ESTADOS_APLICADOS = (JOURNAL_ENVIADO, JOURNAL_MANUAL)

    conciliacion = models.ForeignKey(Conciliacion, on_delete=models.CASCADE, related_name='ajustes')
    grupo = models.CharField(max_length=36, db_index=True)  # movimientos guardados juntos
    # Los traslados guardados juntos de una misma empresa van en un solo comprobante en Alegra: esta es su referencia.
    grupo_ref = models.CharField(max_length=40, blank=True, default='', db_index=True)
    tipo = models.CharField(max_length=10, choices=TIPO_CHOICES)
    origen_identificacion = models.CharField(max_length=40, db_index=True)
    origen_empresa = models.ForeignKey(empresas, on_delete=models.PROTECT, related_name='+', db_constraint=False)
    origen_cuenta = models.CharField(max_length=30)
    origen_cuenta_nombre = models.CharField(max_length=255, blank=True, default='')
    destino_identificacion = models.CharField(max_length=40, db_index=True)
    destino_empresa = models.ForeignKey(empresas, on_delete=models.PROTECT, related_name='+', db_constraint=False)
    destino_cuenta = models.CharField(max_length=30)
    destino_cuenta_nombre = models.CharField(max_length=255, blank=True, default='')
    valor = models.DecimalField(max_digits=18, decimal_places=2)
    misma_empresa = models.BooleanField(default=True)
    nota = models.TextField(blank=True, default='')
    anulado = models.BooleanField(default=False)
    anulado_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    anulado_en = models.DateTimeField(null=True, blank=True)
    journal_estado = models.CharField(max_length=20, choices=JOURNAL_CHOICES, default=JOURNAL_PENDIENTE)
    journal_ref = models.CharField(max_length=100, blank=True, default='')  # id del journal en Alegra o comprobante manual
    fecha = models.DateField(null=True, blank=True)  # fecha del journal / comprobante
    journal_error = models.TextField(blank=True, default='')
    journal_respuesta = models.JSONField(null=True, blank=True)
    enviado_en = models.DateTimeField(null=True, blank=True)
    enviado_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    envio_en_curso_desde = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Ajuste de conciliación'
        verbose_name_plural = 'Ajustes de conciliación'
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'{self.origen_identificacion} {self.origen_cuenta} -> {self.destino_identificacion} {self.destino_cuenta}: {self.valor}'

    @property
    def aplicado(self):
        return not self.anulado and self.journal_estado in self.ESTADOS_APLICADOS

    @property
    def es_cruce(self):
        return self.tipo == self.TIPO_CRUCE

    @property
    def via_alegra(self):
        """La empresa tiene Alegra: el ajuste se envía como journal. Si no, se registra a mano."""
        return bool(getattr(self.origen_empresa, 'alegra_enabled', False))

    @property
    def referencia(self):
        """Referencia del comprobante en Alegra: la del grupo cuando varios traslados van en uno solo."""
        return self.grupo_ref or f'AJ-CT-{self.pk}'


class SaldoManual(models.Model):
    """
    Saldo de un tercero en una cuenta puesto a mano, porque el archivo de esa empresa quedó desactualizado y nadie
    va a volver a exportarlo. Reemplaza lo que dice el archivo para ese tercero en esa cuenta; lo que decía el
    archivo se guarda al lado para poder compararlo. No mueve nada en la contabilidad: solo cambia contra qué se
    compara lo que espera Andinasoft.

    `incluidos` son los movimientos de la conciliación que ese saldo ya refleja —quien lo consulta en la
    contabilidad lo ve despues de que los traslados y los cruces llegaron allá—, con el mismo contrato que
    `FuenteConciliacion.incluidos`: el engine no los vuelve a sumar.
    """
    conciliacion = models.ForeignKey(Conciliacion, on_delete=models.CASCADE, related_name='saldos_manuales')
    empresa = models.ForeignKey(empresas, on_delete=models.PROTECT, related_name='+', db_constraint=False)
    cuenta = models.CharField(max_length=30)
    cuenta_nombre = models.CharField(max_length=255, blank=True, default='')
    identificacion = models.CharField(max_length=40, db_index=True)
    nombre = models.CharField(max_length=255, blank=True, default='')
    saldo = models.DecimalField(max_digits=18, decimal_places=2)
    saldo_archivo = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    nota = models.TextField()
    incluidos = models.JSONField(default=dict, blank=True)  # {'ajustes': [ids], 'facturas': [ids]}
    # Cuándo se había cargado el archivo de la empresa al ponerlo: si después cargan otro, hay que revisar este saldo.
    archivo_cargado_en = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Saldo puesto a mano'
        verbose_name_plural = 'Saldos puestos a mano'
        ordering = ['empresa__nombre', 'cuenta', 'identificacion']
        constraints = [
            models.UniqueConstraint(fields=['conciliacion', 'empresa', 'cuenta', 'identificacion'],
                                    name='unique_saldo_manual_tercero_cuenta'),
        ]

    def __str__(self):
        return f'{self.identificacion} {self.cuenta} = {self.saldo} (a mano)'


class RecaudoReleido(models.Model):
    """
    Lo recaudado de un negocio leído de Andinasoft después de la fecha de corte, porque en algunos casos lo que
    pasó después es justo lo que explica la diferencia: un recibo que entró tarde, una devolución, un traslado.
    Reemplaza lo que dice la foto al corte para ese negocio y nada más; lo del corte se guarda al lado para poder
    compararlo y para poder volver atrás. No mueve nada en la contabilidad: solo cambia lo que Andinasoft espera.
    """
    conciliacion = models.ForeignKey(Conciliacion, on_delete=models.CASCADE, related_name='recaudos_releidos')
    proyecto = models.CharField(max_length=120)
    negocio_ref = models.CharField(max_length=60)
    hasta = models.DateField()  # hasta qué fecha se leyó (el día en que se pidió)
    total = models.DecimalField(max_digits=18, decimal_places=2)
    capital = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    interes_cte = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    interes_mora = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total_corte = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    nota = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Recaudo releído después del corte'
        verbose_name_plural = 'Recaudos releídos después del corte'
        ordering = ['proyecto', 'negocio_ref']
        constraints = [
            models.UniqueConstraint(fields=['conciliacion', 'proyecto', 'negocio_ref'],
                                    name='unique_recaudo_releido_negocio'),
        ]

    def __str__(self):
        return f'{self.proyecto} {self.negocio_ref} = {self.total} (al {self.hasta})'


class CierrePeriodo(models.Model):
    """
    Cómo quedó una conciliación a una fecha de corte, guardado tal cual. Las líneas se recalculan en su sitio
    cada vez que algo cambia, así que sin esta copia no hay manera de decir después cómo cerró octubre. No se
    recalcula nunca: es el histórico, y de aquí sale el Excel del periodo.
    """
    MOTIVO_CIERRE = 'cierre'
    MOTIVO_NUEVO_CORTE = 'nuevo_corte'
    MOTIVO_CHOICES = (
        (MOTIVO_CIERRE, 'Se cerró la conciliación'),
        (MOTIVO_NUEVO_CORTE, 'Llegó un archivo con corte posterior'),
    )

    conciliacion = models.ForeignKey(Conciliacion, on_delete=models.CASCADE, related_name='cierres')
    fecha_corte = models.DateField()
    motivo = models.CharField(max_length=20, choices=MOTIVO_CHOICES, default=MOTIVO_CIERRE)
    totales = models.JSONField(default=dict, blank=True)
    lineas = models.JSONField(default=list, blank=True)     # un tercero por entrada, con su estado y su revisión
    archivos = models.JSONField(default=list, blank=True)   # de qué archivos salió, para poder rastrearlo
    nota = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Cierre de periodo'
        verbose_name_plural = 'Cierres de periodo'
        ordering = ['-fecha_corte', '-id']

    def __str__(self):
        return f'Cierre {self.conciliacion_id} al {self.fecha_corte}'


class ConciliacionLinea(models.Model):
    """
    Un tercero: lo que le corresponde según Andinasoft (sus negocios) contra la suma de sus
    saldos en la contabilidad de todas las empresas (las cuentas seleccionadas).
    """
    ESTADO_CUADRADO = 'cuadrado'
    ESTADO_DIFERENCIA = 'diferencia'
    ESTADO_SOLO_CONTABLE = 'solo_contable'
    ESTADO_SOLO_ANDINA = 'solo_andina'
    # Hay diferencia, pero alguien la aceptó con una explicación y por ese valor exacto (revisión «justificado»).
    ESTADO_JUSTIFICADO = 'justificado'
    ESTADO_CHOICES = (
        (ESTADO_CUADRADO, 'Cuadra'),
        (ESTADO_JUSTIFICADO, 'Cuadra con justificación'),
        (ESTADO_DIFERENCIA, 'Con diferencia'),
        (ESTADO_SOLO_CONTABLE, 'Solo en contabilidad'),
        (ESTADO_SOLO_ANDINA, 'Solo en Andinasoft'),
    )
    ESTADOS_RESUELTOS = (ESTADO_CUADRADO, ESTADO_JUSTIFICADO)

    REVISION_PENDIENTE = 'pendiente'
    REVISION_OK = 'ok'
    REVISION_AJUSTE = 'ajuste'
    REVISION_ANDINA = 'corregir_andina'
    REVISION_JUSTIFICADO = 'justificado'
    REVISION_CHOICES = (
        (REVISION_PENDIENTE, 'Pendiente'),
        (REVISION_OK, 'Revisado, sin acción'),
        (REVISION_AJUSTE, 'Requiere ajuste contable'),
        (REVISION_ANDINA, 'Corregir en Andinasoft'),
        (REVISION_JUSTIFICADO, 'Cuadra con justificación'),
    )

    conciliacion = models.ForeignKey(Conciliacion, on_delete=models.CASCADE, related_name='lineas')
    identificacion = models.CharField(max_length=40, db_index=True)
    nombre = models.CharField(max_length=255, blank=True, default='')
    saldo_andina = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    saldo_contable = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    diferencia = models.DecimalField(max_digits=18, decimal_places=2, default=0)  # contable - Andinasoft
    capital = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    intereses = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, db_index=True)
    # Lado Andinasoft: [{proyecto, ref, situacion, ..., valor, suma}]
    negocios = models.JSONField(default=list, blank=True)
    # Lado contable: [{empresa, empresa_nombre, cuenta, cuenta_nombre, saldo_archivo, ajustes, saldo}]
    cuentas = models.JSONField(default=list, blank=True)
    alertas = models.JSONField(default=list, blank=True)  # [{codigo, texto}]
    observacion = models.TextField(blank=True, default='')
    sugerencia = models.JSONField(default=dict, blank=True)
    revision = models.CharField(max_length=20, choices=REVISION_CHOICES, default=REVISION_PENDIENTE, db_index=True)
    nota = models.TextField(blank=True, default='')
    revisado_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    revisado_en = models.DateTimeField(null=True, blank=True)
    # Diferencia aceptada con la revisión «justificado» (contable − Andinasoft). Solo vale mientras la diferencia
    # siga siendo esa: si cambia, la línea vuelve a quedar con diferencia y un aviso.
    justificado_valor = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)

    class Meta:
        verbose_name = 'Línea de conciliación'
        verbose_name_plural = 'Líneas de conciliación'
        ordering = ['identificacion']
        constraints = [
            models.UniqueConstraint(fields=['conciliacion', 'identificacion'], name='unique_linea_tercero'),
        ]
        indexes = [
            models.Index(fields=['conciliacion', 'estado'], name='conc_linea_estado_idx'),
        ]

    def __str__(self):
        return f'{self.identificacion} {self.estado}'


class EquivalenciaIdentificacion(models.Model):
    """
    El mismo tercero con otra identificación en contabilidad, sin cambiar nada en Andinasoft. Es para los casos en que
    el Id no puede ser igual en los dos lados (Alegra no admite letras, así que CE504122 allá es 504122).

    La conciliación suma el saldo contable de `identificacion_contable` al tercero `identificacion`, y los documentos
    que se envían a Alegra (traslados, facturas, cruces) buscan su contacto con `identificacion_contable`.
    Es uno a uno: una identificación contable no puede ser de dos terceros, ni un tercero tener dos.
    """
    identificacion = models.CharField(max_length=40, unique=True)  # en Andinasoft
    identificacion_contable = models.CharField(max_length=40, unique=True)  # en contabilidad / Alegra
    nota = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Equivalencia de identificación'
        verbose_name_plural = 'Equivalencias de identificación'
        ordering = ['identificacion']

    def __str__(self):
        return f'{self.identificacion} = {self.identificacion_contable} (contabilidad)'


class CorreccionIdentificacion(models.Model):
    """Registro de una corrección de identificación de tercero (Andinasoft y, opcionalmente, Alegra)."""
    ESTADO_EJECUTADA = 'ejecutada'
    ESTADO_PARCIAL = 'parcial'
    ESTADO_REVERTIDA = 'revertida'
    ESTADO_CHOICES = (
        (ESTADO_EJECUTADA, 'Ejecutada'),
        (ESTADO_PARCIAL, 'Parcial (con error)'),
        (ESTADO_REVERTIDA, 'Revertida'),
    )

    conciliacion = models.ForeignKey(Conciliacion, null=True, blank=True, on_delete=models.SET_NULL, related_name='correcciones')
    id_errado = models.CharField(max_length=40, db_index=True)
    id_correcto = models.CharField(max_length=40, db_index=True)
    modo = models.CharField(max_length=20)  # renombrar | fusionar
    motivo = models.TextField(blank=True, default='')
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default=ESTADO_EJECUTADA)
    vista_previa = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    # Filas cambiadas por tabla (para revertir) y snapshot de los clientes involucrados.
    detalle = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    alegra = models.JSONField(default=list, blank=True, encoder=DjangoJSONEncoder)
    error = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)
    revertido_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Corrección de identificación'
        verbose_name_plural = 'Correcciones de identificación'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.id_errado} -> {self.id_correcto} ({self.estado})'


class ConfigFacturacion(models.Model):
    """
    Cómo se factura cada proyecto: en qué empresa, si la factura es solo informativa o se crea en Alegra,
    y qué numeración, ítems, impuesto y cuentas usar para la factura y para cruzar el anticipo.
    """
    MODO_INFORMATIVA = 'informativa'
    MODO_ALEGRA = 'alegra'
    MODO_CHOICES = (
        (MODO_INFORMATIVA, 'Solo registro informativo'),
        (MODO_ALEGRA, 'Crear la factura en Alegra'),
    )
    EMISION_BORRADOR = 'borrador'
    EMISION_EMITIR = 'emitir'
    EMISION_CHOICES = (
        (EMISION_BORRADOR, 'Solo crear (borrador)'),
        (EMISION_EMITIR, 'Crear y emitir ante la DIAN'),
    )

    empresa = models.ForeignKey(empresas, on_delete=models.CASCADE, related_name='+', db_constraint=False)
    proyecto = models.CharField(max_length=255)
    modo = models.CharField(max_length=20, choices=MODO_CHOICES, default=MODO_INFORMATIVA)
    emision = models.CharField(max_length=20, choices=EMISION_CHOICES, default=EMISION_BORRADOR)
    forma_pago = models.CharField(max_length=10, default='CREDIT')  # CREDIT | CASH
    dias_vencimiento = models.PositiveIntegerField(default=0)
    numeracion_id = models.CharField(max_length=40, blank=True, default='')
    numeracion_nombre = models.CharField(max_length=255, blank=True, default='')
    item_venta_id = models.CharField(max_length=40, blank=True, default='')
    item_venta_nombre = models.CharField(max_length=255, blank=True, default='')
    item_intereses_id = models.CharField(max_length=40, blank=True, default='')
    item_intereses_nombre = models.CharField(max_length=255, blank=True, default='')
    impuesto_id = models.CharField(max_length=40, blank=True, default='')  # vacío = sin impuesto
    impuesto_nombre = models.CharField(max_length=255, blank=True, default='')
    centro_costo_id = models.CharField(max_length=40, blank=True, default='')
    centro_costo_nombre = models.CharField(max_length=255, blank=True, default='')
    # Cruce del anticipo: débito a la cuenta de anticipos, crédito a la cuenta por cobrar de la factura.
    cuenta_cxc_id = models.CharField(max_length=40, blank=True, default='')
    cuenta_cxc_codigo = models.CharField(max_length=30, blank=True, default='')
    cuenta_cxc_nombre = models.CharField(max_length=255, blank=True, default='')
    numeracion_journal_id = models.CharField(max_length=40, blank=True, default='')
    numeracion_journal_nombre = models.CharField(max_length=255, blank=True, default='')
    # Costo de venta: débito a costo (6) y crédito al inventario del proyecto (15), a nombre de la empresa.
    costo_m2 = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    cuenta_costo_id = models.CharField(max_length=40, blank=True, default='')
    cuenta_costo_codigo = models.CharField(max_length=30, blank=True, default='')
    cuenta_costo_nombre = models.CharField(max_length=255, blank=True, default='')
    cuenta_inventario_id = models.CharField(max_length=40, blank=True, default='')
    cuenta_inventario_codigo = models.CharField(max_length=30, blank=True, default='')
    cuenta_inventario_nombre = models.CharField(max_length=255, blank=True, default='')
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Configuración de facturación'
        verbose_name_plural = 'Configuración de facturación'
        ordering = ['proyecto']
        constraints = [
            models.UniqueConstraint(fields=['proyecto'], name='unique_config_facturacion_proyecto'),
        ]

    def __str__(self):
        return f'{self.proyecto} -> {self.empresa_id} ({self.modo})'

    def faltantes_alegra(self):
        req = {
            'numeración': self.numeracion_id, 'ítem de venta': self.item_venta_id, 'ítem de intereses': self.item_intereses_id,
            'cuenta por cobrar': self.cuenta_cxc_id,
            'cuenta de costo': self.cuenta_costo_id, 'cuenta de inventario': self.cuenta_inventario_id,
        }
        return [k for k, v in req.items() if not v]


class FacturaConciliacion(models.Model):
    """
    Factura de un titular registrada desde la conciliación. Cierra el anticipo:
    resta del lado Andinasoft (el negocio ya se facturó) y, si el cruce no está aún en el archivo contable,
    resta el valor de la cuenta de anticipos.
    """
    TIPO_INFORMATIVA = 'informativa'
    TIPO_ALEGRA = 'alegra'
    TIPO_CHOICES = ((TIPO_INFORMATIVA, 'Informativa (ya emitida)'), (TIPO_ALEGRA, 'Creada en Alegra'))
    CONCEPTO_CHOICES = (
        ('venta_intereses', 'Venta (capital + intereses)'),
        ('venta', 'Solo capital'),
        ('intereses', 'Solo intereses'),
    )
    ESTADO_REGISTRADA = 'registrada'
    ESTADO_PENDIENTE = 'pendiente'
    ESTADO_BORRADOR = 'borrador'
    ESTADO_EMITIDA = 'emitida'
    ESTADO_ERROR = 'error'
    ESTADO_ANULADA = 'anulada'
    ESTADO_CHOICES = (
        (ESTADO_REGISTRADA, 'Registrada'),
        (ESTADO_PENDIENTE, 'Pendiente de enviar'),
        (ESTADO_BORRADOR, 'Borrador en Alegra'),
        (ESTADO_EMITIDA, 'Emitida'),
        (ESTADO_ERROR, 'Error'),
        (ESTADO_ANULADA, 'Anulada'),
    )
    CRUCE_NO_APLICA = 'no_aplica'
    CRUCE_PENDIENTE = 'pendiente'
    CRUCE_REGISTRADO = 'registrado'
    CRUCE_CHOICES = ((CRUCE_NO_APLICA, 'Ya cruzado en contabilidad'), (CRUCE_PENDIENTE, 'Pendiente'), (CRUCE_REGISTRADO, 'Journal registrado'))
    AUTORRENTA_CHOICES = ((CRUCE_NO_APLICA, 'No aplica'), (CRUCE_PENDIENTE, 'Pendiente'), (CRUCE_REGISTRADO, 'Asiento registrado'))

    conciliacion = models.ForeignKey(Conciliacion, on_delete=models.CASCADE, related_name='facturas')
    grupo = models.CharField(max_length=36, db_index=True)  # facturas de los titulares de un mismo negocio
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    empresa = models.ForeignKey(empresas, on_delete=models.PROTECT, related_name='+', db_constraint=False)
    proyecto = models.CharField(max_length=255)
    negocio_ref = models.CharField(max_length=60)
    identificacion = models.CharField(max_length=40, db_index=True)
    nombre = models.CharField(max_length=255, blank=True, default='')
    concepto = models.CharField(max_length=20, choices=CONCEPTO_CHOICES, default='venta_intereses')
    fecha = models.DateField()
    numero = models.CharField(max_length=60, blank=True, default='')
    valor_venta = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    valor_intereses = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    # Intereses del negocio que ya se facturaron antes, fuera de la conciliación (el cruce ya está en contabilidad).
    # No se facturan ni se cruzan de nuevo: solo se descuentan de lo que espera Andinasoft.
    intereses_previos = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    cruce_cuenta = models.CharField(max_length=30, blank=True, default='')
    cruce_cuenta_nombre = models.CharField(max_length=255, blank=True, default='')
    cruce_estado = models.CharField(max_length=20, choices=CRUCE_CHOICES, default=CRUCE_PENDIENTE)
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default=ESTADO_REGISTRADA)
    alegra_invoice_id = models.CharField(max_length=40, blank=True, default='')
    alegra_journal_id = models.CharField(max_length=40, blank=True, default='')
    # Cuándo quedó registrado el cruce en la contabilidad: un archivo generado antes no puede traerlo.
    cruce_registrado_en = models.DateTimeField(null=True, blank=True)
    # Cuánto del anticipo se cruza al facturar. Vacío = la factura completa. Si es menos, la factura queda con saldo
    # por cobrar y los recibos que entren después lo van abonando (AbonoFactura).
    cruce_valor = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    # Hasta qué fecha está contado el recaudo del que salió ese cruce: lo de después son abonos nuevos.
    recaudo_hasta = models.DateField(null=True, blank=True)
    vencimiento = models.DateField(null=True, blank=True)  # vacío = los días configurados en el proyecto
    # Costo del inmueble: uno por negocio (va en la primera factura del grupo), a nombre de la empresa.
    costo = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    costo_estado = models.CharField(max_length=20, choices=CRUCE_CHOICES, default=CRUCE_NO_APLICA)
    alegra_costo_journal_id = models.CharField(max_length=40, blank=True, default='')
    # Autorretención de renta: un asiento por factura (anticipo de renta contra autorretenciones por pagar) con la
    # tarifa de la empresa sobre el total facturado. Queda pendiente mientras la empresa autorretenga y no se haya
    # registrado: así las facturas de antes de este cambio también se pueden registrar hacia atrás.
    autorrenta = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    autorrenta_tarifa = models.DecimalField(max_digits=6, decimal_places=3, default=0)
    autorrenta_fecha = models.DateField(null=True, blank=True)
    autorrenta_estado = models.CharField(max_length=20, choices=AUTORRENTA_CHOICES, default=CRUCE_PENDIENTE)
    alegra_autorrenta_journal_id = models.CharField(max_length=40, blank=True, default='')
    respuesta = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    # Un error por paso (factura, costo, cruce, autorretención) para reintentar solo el que falló.
    error = models.TextField(blank=True, default='')
    error_costo = models.TextField(blank=True, default='')
    error_cruce = models.TextField(blank=True, default='')
    error_autorrenta = models.TextField(blank=True, default='')
    # Bloqueo del paso que se está enviando a Alegra (evita dobles envíos simultáneos).
    paso_en_curso = models.CharField(max_length=20, blank=True, default='')
    paso_en_curso_desde = models.DateTimeField(null=True, blank=True)
    nota = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True)
    anulada_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+', db_constraint=False)
    anulada_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Factura de conciliación'
        verbose_name_plural = 'Facturas de conciliación'
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'{self.identificacion} {self.proyecto} {self.negocio_ref} {self.total} ({self.estado})'

    @property
    def vigente(self):
        return self.estado not in (self.ESTADO_ANULADA, self.ESTADO_ERROR, self.ESTADO_PENDIENTE)

    @property
    def valor_cruce(self):
        """Lo que se cruza contra el anticipo al facturar: toda la factura, salvo que se haya dejado saldo."""
        return self.total if self.cruce_valor is None else self.cruce_valor

    @property
    def es_parcial(self):
        return self.valor_cruce < self.total

    @property
    def pagado_fuera(self):
        """Lo que en Alegra le bajó el saldo a la factura sin pasar por aquí, aceptado por quien lo revisó."""
        return Decimal(str((self.respuesta or {}).get('pagado_fuera') or 0))

    @property
    def abonado(self):
        """Lo que los recibos posteriores le han abonado ya en la contabilidad."""
        if not self.es_parcial:
            return Decimal(0)
        return sum((a.valor for a in self.abonos.all() if a.estado == AbonoFactura.ESTADO_REGISTRADO), Decimal(0))

    @property
    def saldo(self):
        """Lo que la factura tiene por cobrar, según lo registrado aquí."""
        return self.total - self.valor_cruce - self.abonado - self.pagado_fuera if self.es_parcial else Decimal(0)


class AbonoFactura(models.Model):
    """
    Lo que un recibo de Andinasoft le abona a una factura que quedó con saldo. El recibo entra completo al anticipo
    del cliente (28) y este asiento pasa de ahí a la cuenta por cobrar solo el capital y solo hasta el saldo: lo que
    sobra se queda en la 28. Uno por factura y recibo, para que un reintento no lo cruce dos veces.
    """
    ESTADO_PENDIENTE = 'pendiente'
    ESTADO_REGISTRADO = 'registrado'
    ESTADO_OMITIDO = 'omitido'
    ESTADO_CHOICES = ((ESTADO_PENDIENTE, 'Por registrar'), (ESTADO_REGISTRADO, 'Registrado'),
                      (ESTADO_OMITIDO, 'No se cruza'))

    factura = models.ForeignKey(FacturaConciliacion, on_delete=models.CASCADE, related_name='abonos')
    numrecibo = models.CharField(max_length=20)
    recibo_fecha = models.DateField()
    recibo_valor = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    fecha = models.DateField()  # la del asiento: la del recibo, o la de la factura si es posterior
    valor = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    # La cuenta de anticipos donde entró el recibo, que es de donde sale el abono.
    cuenta_id = models.CharField(max_length=40, blank=True, default='')
    cuenta = models.CharField(max_length=30, blank=True, default='')
    cuenta_nombre = models.CharField(max_length=255, blank=True, default='')
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default=ESTADO_PENDIENTE)
    nota = models.CharField(max_length=255, blank=True, default='')  # por qué no se cruza
    error = models.TextField(blank=True, default='')
    alegra_journal_id = models.CharField(max_length=40, blank=True, default='')
    registrado_en = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Abono a factura'
        verbose_name_plural = 'Abonos a facturas'
        ordering = ['fecha', 'id']
        constraints = [
            models.UniqueConstraint(fields=['factura', 'numrecibo'], name='unique_abono_factura_recibo'),
        ]

    def __str__(self):
        return f'{self.referencia} {self.valor} ({self.estado})'

    @property
    def referencia(self):
        return f'ABONO-FC-{self.factura_id}-{self.numrecibo}'
