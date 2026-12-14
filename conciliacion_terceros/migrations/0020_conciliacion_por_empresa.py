from django.db import migrations, models
import django.db.models.deletion


def poner_dueno(apps, schema_editor):
    """Cada conciliación que ya existe queda a nombre de la empresa de su archivo y del año de su corte.

    Hoy una conciliación ya es, en la práctica, la de una empresa: se crea y se le carga el balance de esa
    empresa. Si alguna tuviera archivos de varias, no se le pone dueño y sigue funcionando como hasta ahora.
    """
    Conciliacion = apps.get_model('conciliacion_terceros', 'Conciliacion')
    for conc in Conciliacion.objects.all():
        empresas_ids = {f.empresa_id for f in conc.fuentes.all()}
        conc.anio = conc.fecha_corte.year
        if len(empresas_ids) == 1:
            conc.empresa_id = empresas_ids.pop()
        conc.save(update_fields=['empresa', 'anio'])


def quitar_dueno(apps, schema_editor):
    Conciliacion = apps.get_model('conciliacion_terceros', 'Conciliacion')
    Conciliacion.objects.update(empresa=None, anio=None)


class Migration(migrations.Migration):

    dependencies = [
        ('andinasoft', '0095_novacion'),
        ('conciliacion_terceros', '0019_fechas_de_lo_ya_incluido'),
    ]

    operations = [
        migrations.AddField(
            model_name='conciliacion',
            name='empresa',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True,
                                    on_delete=django.db.models.deletion.PROTECT, related_name='+',
                                    to='andinasoft.empresas'),
        ),
        migrations.AddField(
            model_name='conciliacion',
            name='anio',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.RunPython(poner_dueno, quitar_dueno),
    ]
