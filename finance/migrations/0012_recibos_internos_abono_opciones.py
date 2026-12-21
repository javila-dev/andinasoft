from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('finance', '0011_saldo_favor_cliente'),
    ]

    operations = [
        migrations.AddField(
            model_name='recibos_internos',
            name='abono_modalidad',
            field=models.CharField(blank=True, choices=[('tiempo', 'Reducir el tiempo'), ('cuota', 'Reducir la cuota')], help_text='Qué baja con el abono a capital', max_length=10, null=True),
        ),
        migrations.AddField(
            model_name='recibos_internos',
            name='abono_paga_cuota_mes',
            field=models.BooleanField(blank=True, help_text='Si el abono pagó antes la cuota del mes sin vencer; se llena al crear el recibo', null=True),
        ),
    ]
