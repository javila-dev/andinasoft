from django.db import models
from django.contrib.auth.models import User
from andinasoft.ajax_request import JSONRender
from andinasoft.models import proyectos, clientes
from andinasoft.shared_models import Adjudicacion
from andina.storage.media_policy import PRIVATE_MEDIA_STORAGE


# Create your models here.

class recibos_internos(models.Model):
    proyecto = models.ForeignKey(proyectos,on_delete=models.PROTECT)
    fecha = models.DateField(auto_now_add=True)
    fecha_pago = models.DateField()
    soporte = models.FileField(upload_to='soportes_recibos', storage=PRIVATE_MEDIA_STORAGE)
    soporte_hash = models.CharField(max_length=64, blank=True, null=True)
    valor = models.IntegerField()
    cliente = models.CharField(max_length=255,null=True,blank=True)
    condonacion = models.FloatField(default=0)
    abono_capital = models.BooleanField(null=True,blank=True)
    abono_modalidad = models.CharField(max_length=10, null=True, blank=True,
                                       choices=(('tiempo','Reducir el tiempo'),('cuota','Reducir la cuota')),
                                       help_text='Qué baja con el abono a capital')
    abono_alcance = models.CharField(max_length=10, null=True, blank=True,
                                     choices=(('todas','Todo en proporción'),('mensuales','Solo las mensuales')),
                                     help_text='En planes con extraordinarias, a qué cuotas fue el abono; se llena al crear el recibo')
    abono_paga_cuota_mes = models.BooleanField(null=True, blank=True,
                                               help_text='Si el abono pagó antes la cuota del mes sin vencer; se llena al crear el recibo')
    usuario_solicita = models.ForeignKey(User,on_delete=models.PROTECT,
                                         related_name='usuario_solicita')
    usuario_confirma = models.ForeignKey(User,on_delete=models.PROTECT,
                                         related_name='usuario_confirma',
                                         null=True,blank=True)
    fecha_confirma = models.DateField(null=True,blank=True)
    recibo_asociado = models.CharField(max_length=255,null=True,blank=True)
    anulado = models.BooleanField(default=False)
    requiere_revision_manual = models.BooleanField(default=False, help_text='Marca si la solicitud requiere revisión manual antes de procesar')
    motivo_revision = models.TextField(blank=True, null=True, help_text='Motivo por el cual la solicitud requiere revisión manual')

    class Meta:
        verbose_name = 'Recibo interno'
        verbose_name_plural = 'Recibos internos'
        
    def adj_info(self):
        obj_adj = Adjudicacion.objects.using(self.proyecto.proyecto).filter(
            pk=self.cliente
        ).values()
        return list(obj_adj)[0]

    def titular(self):
        obj_adj = Adjudicacion.objects.using(self.proyecto.proyecto).get(
            pk=self.cliente
        )
        
        clientes.objects.filter(pk=obj_adj.idtercero1).values()
        
        return list(clientes.objects.filter(pk=obj_adj.idtercero1).values())[0]


class SaldoFavorCliente(models.Model):
    """Ledger interno de saldo a favor al liquidar un credito con sobrante."""

    # Sin FKs: evita errno 150 por collation/engine entre tablas legacy.
    proyecto = models.CharField(max_length=255, db_index=True)
    adjudicacion = models.CharField(max_length=255, db_index=True)
    recibo = models.CharField(max_length=255, db_index=True)
    valor = models.IntegerField(help_text='Positivo = genera saldo a favor')
    fecha = models.DateField(auto_now_add=True)
    usuario = models.CharField(max_length=150, blank=True, null=True)
    nota = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        verbose_name = 'Saldo a favor cliente'
        verbose_name_plural = 'Saldos a favor clientes'
        indexes = [
            models.Index(fields=['proyecto', 'adjudicacion']),
        ]

    def __str__(self):
        return f'{self.proyecto} {self.adjudicacion} RC {self.recibo}: {self.valor}'
