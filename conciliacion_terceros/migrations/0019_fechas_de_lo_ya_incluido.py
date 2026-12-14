from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('conciliacion_terceros', '0018_recaudo_releido'),
    ]

    operations = [
        migrations.AddField(
            model_name='fuenteconciliacion',
            name='generado_en',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='facturaconciliacion',
            name='cruce_registrado_en',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
