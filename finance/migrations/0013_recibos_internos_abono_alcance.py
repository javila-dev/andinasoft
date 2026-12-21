from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('finance', '0012_recibos_internos_abono_opciones'),
    ]

    operations = [
        migrations.AddField(
            model_name='recibos_internos',
            name='abono_alcance',
            field=models.CharField(blank=True, choices=[('todas', 'Todo en proporción'), ('mensuales', 'Solo las mensuales')], help_text='En planes con extraordinarias, a qué cuotas fue el abono; se llena al crear el recibo', max_length=10, null=True),
        ),
    ]
