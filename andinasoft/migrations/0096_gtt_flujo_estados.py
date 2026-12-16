from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


NUEVOS_PERMISOS = (
    ('verificar_gtt', 'Puede verificar GTT'),
    ('aprobar_gtt', 'Puede aprobar GTT'),
)


def poblar_datos(apps, schema_editor):
    Gtt = apps.get_model('andinasoft', 'Gtt')
    Detalle_gtt = apps.get_model('andinasoft', 'Detalle_gtt')
    User = apps.get_model('auth', 'User')
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    ContentType = apps.get_model('contenttypes', 'ContentType')

    # Lineas historicas en 0: eran asesores a los que no se les pago.
    Detalle_gtt.objects.filter(valor__lte=0).update(pagar=False)

    # Los pendientes del flujo viejo ya no estan pendientes en la realidad:
    # se cierran (no se aprueban, para que tesoreria, PAB y Alegra no los tomen).
    Gtt.objects.filter(estado='Pendiente').update(estado='Cerrado')

    # creado_por / aprobado_por a partir de los usernames que ya se guardaban.
    usuarios = {u.username: u.pk for u in User.objects.only('pk', 'username')}
    for gtt in Gtt.objects.all().only('pk', 'usuario_crea', 'usuario_aprueba'):
        cambios = {}
        if gtt.usuario_crea in usuarios:
            cambios['creado_por_id'] = usuarios[gtt.usuario_crea]
        if gtt.usuario_aprueba in usuarios:
            cambios['aprobado_por_id'] = usuarios[gtt.usuario_aprueba]
        if cambios:
            Gtt.objects.filter(pk=gtt.pk).update(**cambios)

    # Quien hoy aprueba (change_gtt) recibe los dos permisos nuevos, para no
    # dejar a nadie sin acceso. La regla de "quien verifica no aprueba el mismo
    # GTT" la aplica la vista.
    ct, _ = ContentType.objects.get_or_create(app_label='andinasoft', model='gtt')
    nuevos = []
    for codename, nombre in NUEVOS_PERMISOS:
        perm, _ = Permission.objects.get_or_create(
            content_type=ct, codename=codename, defaults={'name': nombre})
        nuevos.append(perm)
    change = Permission.objects.filter(content_type=ct, codename='change_gtt').first()
    if change is None:
        return
    for group in Group.objects.filter(permissions=change):
        group.permissions.add(*nuevos)
    for user in User.objects.filter(user_permissions=change):
        user.user_permissions.add(*nuevos)


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('contenttypes', '0002_remove_content_type_name'),
        ('andinasoft', '0095_novacion'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='gtt',
            options={'managed': True, 'permissions': (('verificar_gtt', 'Puede verificar GTT'), ('aprobar_gtt', 'Puede aprobar GTT'))},
        ),
        migrations.AddField(
            model_name='detalle_gtt',
            name='motivo_no_pago',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='detalle_gtt',
            name='pagar',
            field=models.BooleanField(default=True),
        ),
        migrations.AlterField(
            model_name='detalle_gtt',
            name='asesor',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='andinasoft.asesores'),
        ),
        migrations.AlterField(
            model_name='gtt',
            name='estado',
            field=models.CharField(blank=True, choices=[('Pendiente', 'Pendiente'), ('Verificado', 'Verificado'), ('Aprobado', 'Aprobado'), ('Devuelto', 'Devuelto'), ('Cerrado', 'Cerrado')], max_length=255, null=True),
        ),
        migrations.AddField(
            model_name='gtt',
            name='creado_por',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='gtt_creados', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='gtt',
            name='creado_en',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='gtt',
            name='verificado_por',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='gtt_verificados', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='gtt',
            name='verificado_en',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='gtt',
            name='aprobado_por',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='gtt_aprobados', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='gtt',
            name='aprobado_en',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='gtt',
            name='devuelto_por',
            field=models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='gtt_devueltos', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='gtt',
            name='devuelto_en',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='gtt',
            name='motivo_devolucion',
            field=models.CharField(blank=True, default='', max_length=500),
        ),
        migrations.RunPython(poblar_datos, migrations.RunPython.noop),
    ]
