from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('conciliacion_terceros', '0017_saldo_manual'),
    ]

    operations = [
        migrations.CreateModel(
            name='RecaudoReleido',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('proyecto', models.CharField(max_length=120)),
                ('negocio_ref', models.CharField(max_length=60)),
                ('hasta', models.DateField()),
                ('total', models.DecimalField(decimal_places=2, max_digits=18)),
                ('capital', models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ('interes_cte', models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ('interes_mora', models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ('total_corte', models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ('nota', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('conciliacion', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                                   related_name='recaudos_releidos',
                                                   to='conciliacion_terceros.conciliacion')),
                ('created_by', models.ForeignKey(blank=True, db_constraint=False, null=True,
                                                 on_delete=django.db.models.deletion.SET_NULL, related_name='+',
                                                 to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'Recaudo releído después del corte',
                'verbose_name_plural': 'Recaudos releídos después del corte',
                'ordering': ['proyecto', 'negocio_ref'],
            },
        ),
        migrations.AddConstraint(
            model_name='recaudoreleido',
            constraint=models.UniqueConstraint(fields=('conciliacion', 'proyecto', 'negocio_ref'),
                                               name='unique_recaudo_releido_negocio'),
        ),
    ]
