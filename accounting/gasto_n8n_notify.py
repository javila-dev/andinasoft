"""Webhooks salientes n8n para avisos de gastos Alegra (contables y aprobadores)."""
import logging
from datetime import timedelta

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from django.db.models import Q

from accounting.gasto_aprobacion_link import build_gasto_aprobacion_direct_link
from accounting.models import (
    Facturas,
    GastoAprobador,
    GastoContableNotificacion,
    GastoNotificacionEnvio,
)
from accounting.n8n_http import n8n_outbound_headers

logger = logging.getLogger(__name__)


def contables_notificacion_para_empresa(empresa_id):
    return GastoContableNotificacion.objects.filter(
        empresa_id=str(empresa_id).strip(),
        activo=True,
        user__is_active=True,
    ).select_related('user', 'empresa')


def _user_recipient(user, role, *, telefono=''):
    name = (user.get_full_name() or '').strip() or user.username
    data = {
        'role': role,
        'user_id': user.pk,
        'username': user.username,
        'email': (user.email or '').strip(),
        'name': name,
        'telefono': (telefono or '').strip(),
    }
    return data


def _gasto_aprobador_entry(user, empresa_id):
    """Fila GastoAprobador: empresa específica o global (empresa vacía)."""
    if not user:
        return None
    empresa_id = str(empresa_id or '').strip()
    base = GastoAprobador.objects.filter(user=user, activo=True)
    if empresa_id:
        entry = base.filter(empresa_id=empresa_id).first()
        if entry:
            return entry
    return base.filter(empresa__isnull=True).first()


def _aprobador_recipient(user, empresa_id):
    entry = _gasto_aprobador_entry(user, empresa_id)
    telefono = (entry.telefono or '').strip() if entry else ''
    return _user_recipient(user, 'aprobador', telefono=telefono)


def _public_url(path):
    base = (getattr(settings, 'ANDINA_PUBLIC_BASE_URL', None) or '').rstrip('/')
    if not base:
        return path
    if not path.startswith('/'):
        path = '/' + path
    return f'{base}{path}'


def _empresa_payload(factura):
    emp = factura.empresa
    return {
        'nit': str(factura.empresa_id),
        'nombre': getattr(emp, 'nombre', '') or str(factura.empresa_id),
    }


def _soporte_radicado_legible(field_file):
    """True si el FileField apunta a un objeto existente y legible en storage."""
    if not field_file or not getattr(field_file, 'name', None):
        return False
    try:
        if not field_file.storage.exists(field_file.name):
            return False
        with field_file.open('rb'):
            pass
        return True
    except Exception:
        return False


def _attach_soporte_from_alegra(factura, *, force=False):
    """
    Descarga PDF desde Alegra a soporte_radicado.
    force=True: reintenta aunque ya haya ruta en BD (p. ej. archivo ausente en S3).
    """
    if not force:
        if _soporte_radicado_legible(factura.soporte_radicado):
            return False
        if not getattr(settings, 'N8N_ALEGRA_ENSURE_SOPORTE_BEFORE_NOTIFY', False):
            return False
    elif _soporte_radicado_legible(factura.soporte_radicado):
        return False

    if (factura.origen or '').strip() != 'Alegra':
        return False
    from alegra_integration.bill_mapping import (
        ALEGRA_DOC_BILL,
        infer_alegra_document_type,
        parse_alegra_bill_id_for_api,
    )

    doc_type = (factura.alegra_document_type or '').strip() or infer_alegra_document_type(
        factura.alegra_bill_id,
    )
    if doc_type != ALEGRA_DOC_BILL:
        return False
    _, alegra_numeric_id = parse_alegra_bill_id_for_api(factura.alegra_bill_id)
    if not alegra_numeric_id:
        return False
    try:
        from alegra_integration.bill_pdf import attach_bill_pdf_from_alegra

        attach_bill_pdf_from_alegra(factura.empresa, alegra_numeric_id, factura)
        factura.refresh_from_db(fields=['soporte_radicado'])
        return _soporte_radicado_legible(factura.soporte_radicado)
    except Exception:
        logger.exception(
            'n8n gasto: no se pudo adjuntar soporte Alegra factura_pk=%s',
            factura.pk,
        )
        return False


def _try_attach_soporte_from_alegra(factura):
    """Opcional: descarga PDF de Alegra antes del POST a n8n (N8N_ALEGRA_ENSURE_SOPORTE_BEFORE_NOTIFY)."""
    _attach_soporte_from_alegra(factura, force=False)


def ensure_soporte_radicado_descargable(factura):
    """
    Devuelve (field_file, error_detail, http_status) listo para FileResponse.
    Reintenta descarga desde Alegra si la ruta en BD no es legible (p. ej. S3).
    """
    if _soporte_radicado_legible(factura.soporte_radicado):
        return factura.soporte_radicado, None, None

    _attach_soporte_from_alegra(factura, force=True)
    factura.refresh_from_db(fields=['soporte_radicado'])

    if not factura.soporte_radicado or not factura.soporte_radicado.name:
        return None, 'Este radicado no tiene soporte PDF.', 404

    if not _soporte_radicado_legible(factura.soporte_radicado):
        return None, (
            'No se pudo leer el archivo de soporte. '
            'Verifique storage (S3) o que Alegra tenga el PDF disponible.'
        ), 503

    return factura.soporte_radicado, None, None


def _soporte_pdf_url(factura):
    """
    URL para que n8n descargue el PDF vía la app (lee S3 privado con credenciales del servidor).
    GET con el mismo Authorization Bearer que el webhook saliente.
    """
    _try_attach_soporte_from_alegra(factura)
    factura.refresh_from_db(fields=['soporte_radicado'])
    if not factura.soporte_radicado or not factura.soporte_radicado.name:
        return ''
    return _public_url(f'/accounting/webhooks/n8n/gastos-alegra/soporte-pdf/{factura.pk}')


def _alegra_bill_snapshot_from_factura(factura):
    """Snapshot mínimo para n8n (p. ej. plantillas que usan alegra_bill.total)."""
    from accounting.gasto_aprobacion import alegra_id_para_tabla

    alegra_id = alegra_id_para_tabla(factura.alegra_bill_id or '')
    if not alegra_id:
        return None
    valor = int(factura.valor or 0)
    return {
        'id': alegra_id,
        'total': valor,
        'number': (factura.nrofactura or '').strip(),
        'provider_name': (factura.nombretercero or '').strip(),
        'provider_identification': (factura.idtercero or '').strip(),
    }


def _factura_payload(factura):
    from accounting.gasto_aprobacion import factura_a_dict

    data = dict(factura_a_dict(factura))
    data['idtercero'] = factura.idtercero or ''
    data['origen'] = factura.origen or ''
    data['soporte_pdf_url'] = _soporte_pdf_url(factura)
    data['soporte_pdf_listo'] = bool(data['soporte_pdf_url'])
    return data


def _notification_links(factura, *, base_links):
    links = dict(base_links)
    direct = build_gasto_aprobacion_direct_link(factura, public_url_fn=_public_url)
    if direct:
        links['aprobar'] = direct
    url = _soporte_pdf_url(factura)
    if url:
        links['soporte_pdf'] = url
    return links


def build_alegra_bill_snapshot(bill):
    if not isinstance(bill, dict):
        return None
    client = bill.get('client') or bill.get('provider') or {}
    if not isinstance(client, dict):
        client = {}
    number_tpl = bill.get('numberTemplate') or {}
    nro = ''
    if isinstance(number_tpl, dict):
        nro = str(number_tpl.get('number') or '').strip()
    return {
        'id': str(bill.get('id') or '').strip(),
        'total': bill.get('total'),
        'state': bill.get('state'),
        'provider_name': (client.get('name') or '').strip(),
        'provider_identification': str(client.get('identification') or '').strip(),
        'number': nro,
    }


def build_gasto_notification_payload(
    factura,
    *,
    event,
    trigger,
    recipients,
    extra=None,
):
    payload = {
        'event': event,
        'occurred_at': timezone.now().isoformat(),
        'trigger': trigger,
        'empresa': _empresa_payload(factura),
        'factura': _factura_payload(factura),
        'recipients': recipients,
    }
    if extra:
        payload.update(extra)
    return payload


def _notifications_enabled():
    return bool(getattr(settings, 'N8N_ALEGRA_NOTIFICATIONS_ENABLED', False))


def _post_n8n(url, payload):
    """
    POST al webhook n8n. Retorna (ok, detalle): ok=False si n8n no recibió el aviso
    (URL vacía, error de red, HTTP >= 400).
    """
    if not url:
        logger.warning('n8n gasto notify: URL vacía, event=%s', payload.get('event'))
        return False, 'Webhook n8n no configurado (URL vacía).'
    try:
        timeout = 25 if getattr(settings, 'N8N_ALEGRA_ENSURE_SOPORTE_BEFORE_NOTIFY', False) else 5
        response = requests.post(
            url, json=payload, headers=n8n_outbound_headers(content_type_json=True), timeout=timeout,
        )
        if response.status_code >= 400:
            logger.warning(
                'n8n gasto notify HTTP %s event=%s factura_pk=%s body=%s',
                response.status_code,
                payload.get('event'),
                (payload.get('factura') or {}).get('pk'),
                (response.text or '')[:500],
            )
            return False, f'n8n respondió HTTP {response.status_code}: {(response.text or "")[:300]}'
        return True, ''
    except Exception as exc:
        logger.exception(
            'n8n gasto notify falló event=%s factura_pk=%s',
            payload.get('event'),
            (payload.get('factura') or {}).get('pk'),
        )
        return False, f'No se pudo contactar n8n: {exc}'[:500]


def gasto_notificacion_sin_confirmar_minutos():
    try:
        return max(1, int(getattr(settings, 'GASTO_NOTIFICACION_SIN_CONFIRMAR_MINUTOS', 5)))
    except (TypeError, ValueError):
        return 5


def envio_notificacion_a_dict(envio):
    """Estado del aviso para la UI. `estado_visible` agrega `sin_confirmar` si n8n nunca respondió."""
    if not envio:
        return None
    estado_visible = envio.estado
    if envio.estado == GastoNotificacionEnvio.ESTADO_ENVIANDO and envio.creado_en:
        limite = envio.creado_en + timedelta(minutes=gasto_notificacion_sin_confirmar_minutos())
        if timezone.now() >= limite:
            estado_visible = 'sin_confirmar'
    return {
        'id': envio.pk,
        'canal': envio.canal,
        'trigger': envio.trigger,
        'estado': envio.estado,
        'estado_visible': estado_visible,
        'detalle': envio.detalle or '',
        'telefono': envio.telefono or '',
        'creado_en': envio.creado_en.isoformat() if envio.creado_en else '',
        'actualizado_en': envio.actualizado_en.isoformat() if envio.actualizado_en else '',
    }


def ultimos_envios_por_factura(factura_pks):
    """{factura_pk: dict del último envío} en una sola consulta."""
    pks = [pk for pk in factura_pks if pk]
    if not pks:
        return {}
    out = {}
    qs = GastoNotificacionEnvio.objects.filter(factura_id__in=pks).order_by('factura_id', '-creado_en', '-pk')
    for envio in qs:
        if envio.factura_id not in out:
            out[envio.factura_id] = envio_notificacion_a_dict(envio)
    return out


def _marcar_envio(envio, estado, detalle=''):
    envio.estado = estado
    envio.detalle = (detalle or '')[:2000]
    envio.save(update_fields=['estado', 'detalle', 'actualizado_en'])


def registrar_resultado_envio(envio_id, *, ok, detalle=''):
    """
    Resultado reportado por n8n tras llamar a Evolution API.
    Retorna el envío actualizado o None si no existe.
    """
    envio = GastoNotificacionEnvio.objects.filter(pk=envio_id).first()
    if not envio:
        return None
    estado = GastoNotificacionEnvio.ESTADO_ENVIADO if ok else GastoNotificacionEnvio.ESTADO_ERROR
    if not detalle and not ok:
        detalle = 'Evolution API no pudo enviar el mensaje.'
    _marcar_envio(envio, estado, detalle)
    if not ok:
        logger.warning(
            'gasto notificación WhatsApp falló envio=%s factura_pk=%s detalle=%s',
            envio.pk, envio.factura_id, detalle,
        )
    return envio


def notify_gasto_pendiente_asignacion(factura_pk, *, trigger, alegra_bill_snapshot=None):
    if not _notifications_enabled():
        return

    def _after_commit():
        factura = Facturas.objects.select_related('empresa').filter(pk=factura_pk).first()
        if not factura:
            return
        entries = list(contables_notificacion_para_empresa(factura.empresa_id))
        if not entries:
            logger.warning(
                'n8n gasto pendiente_asignacion: sin destinatarios empresa=%s factura_pk=%s',
                factura.empresa_id,
                factura_pk,
            )
            return
        recipients = [_user_recipient(e.user, 'contabilidad') for e in entries]
        extra = {
            'links': _notification_links(
                factura, base_links={'asignar': _public_url('/accounting/gastos-alegra/asignar/')},
            ),
        }
        if alegra_bill_snapshot:
            extra['alegra_bill'] = alegra_bill_snapshot
        payload = build_gasto_notification_payload(
            factura,
            event='gasto_alegra.pendiente_asignacion',
            trigger=trigger,
            recipients=recipients,
            extra=extra,
        )
        _post_n8n(settings.N8N_WEBHOOK_ALEGRA_GASTO_PENDIENTE_ASIGNACION, payload)

    transaction.on_commit(_after_commit)


def _build_pendiente_aprobacion_payload(
    factura, envio, recipient, *, assigned_by_user_id, trigger, previous_approver_user_id,
):
    # Mismo criterio que soporte en UI: reintentar Alegra si el PDF no es legible aun.
    _attach_soporte_from_alegra(factura, force=True)
    factura.refresh_from_db(fields=['soporte_radicado'])

    assigned_by = None
    if assigned_by_user_id:
        User = get_user_model()
        u = User.objects.filter(pk=assigned_by_user_id).first()
        if u:
            assigned_by = _user_recipient(u, 'contabilidad')
    extra = {
        'links': _notification_links(
            factura,
            base_links={'aprobar_ui': _public_url('/accounting/gastos-alegra/aprobar/')},
        ),
        # n8n reporta el resultado del envío WhatsApp a callback_url con este envio_id.
        'notificacion': {
            'envio_id': envio.pk,
            'callback_url': _public_url('/accounting/webhooks/n8n/gasto-notificacion-resultado'),
        },
    }
    if assigned_by:
        extra['assigned_by'] = assigned_by
    if previous_approver_user_id:
        User = get_user_model()
        prev = User.objects.filter(pk=previous_approver_user_id).first()
        if prev:
            extra['previous_approver'] = _aprobador_recipient(prev, factura.empresa_id)
    bill_snap = _alegra_bill_snapshot_from_factura(factura)
    if bill_snap:
        extra['alegra_bill'] = bill_snap
    payload = build_gasto_notification_payload(
        factura,
        event='gasto_alegra.pendiente_aprobacion',
        trigger=trigger,
        recipients=[recipient],
        extra=extra,
    )
    url = settings.N8N_WEBHOOK_ALEGRA_GASTO_PENDIENTE_APROBACION
    logger.info(
        'n8n gasto pendiente_aprobacion: enviando pk=%s envio=%s trigger=%s url=%s aprobador=%s soporte_listo=%s',
        factura.pk,
        envio.pk,
        trigger,
        url,
        recipient.get('user_id'),
        bool((payload.get('factura') or {}).get('soporte_pdf_listo')),
    )
    return payload, url


def _send_gasto_pendiente_aprobacion_webhook(
    factura_pk,
    *,
    assigned_by_user_id,
    trigger='asignacion_contable',
    previous_approver_user_id=None,
):
    """
    POST a N8N_WEBHOOK_ALEGRA_GASTO_PENDIENTE_APROBACION.
    Mismo payload que asignacion inicial; reasignacion usa trigger distinto para n8n.
    Retorna True si se envió el POST, False si se omitió (aprobador inactivo, sin fila, etc.).
    """
    factura = Facturas.objects.select_related(
        'empresa', 'gasto_aprobador_asignado', 'gasto_asignado_por',
    ).filter(pk=factura_pk).first()
    if not factura or not factura.gasto_aprobador_asignado_id:
        logger.warning(
            'n8n gasto pendiente_aprobacion: sin factura o aprobador pk=%s',
            factura_pk,
        )
        return False
    aprobador = factura.gasto_aprobador_asignado
    if not aprobador or not aprobador.is_active:
        logger.warning(
            'n8n gasto pendiente_aprobacion: aprobador inactivo factura_pk=%s',
            factura_pk,
        )
        return False
    recipient = _aprobador_recipient(aprobador, factura.empresa_id)
    envio = GastoNotificacionEnvio.objects.create(
        factura=factura,
        evento='gasto_alegra.pendiente_aprobacion',
        trigger=trigger or '',
        canal='whatsapp',
        destinatario=aprobador,
        telefono=recipient.get('telefono') or '',
        enviado_por_id=assigned_by_user_id or None,
    )
    if not envio.telefono:
        _marcar_envio(
            envio,
            GastoNotificacionEnvio.ESTADO_ERROR,
            'El aprobador no tiene teléfono WhatsApp configurado (Aprobadores de gasto Alegra).',
        )
        logger.warning(
            'n8n gasto pendiente_aprobacion: aprobador sin teléfono factura_pk=%s aprobador=%s',
            factura_pk, aprobador.pk,
        )
        return False
    try:
        payload, url = _build_pendiente_aprobacion_payload(
            factura, envio, recipient,
            assigned_by_user_id=assigned_by_user_id,
            trigger=trigger,
            previous_approver_user_id=previous_approver_user_id,
        )
    except Exception as exc:
        logger.exception('n8n gasto pendiente_aprobacion: error armando aviso factura_pk=%s', factura_pk)
        _marcar_envio(envio, GastoNotificacionEnvio.ESTADO_ERROR, f'Error preparando el aviso: {exc}')
        return False
    ok, detalle = _post_n8n(url, payload)
    if not ok:
        _marcar_envio(envio, GastoNotificacionEnvio.ESTADO_ERROR, detalle)
        return False
    return True


def notify_gasto_pendiente_aprobacion(
    factura_pk,
    *,
    assigned_by_user_id,
    trigger='asignacion_contable',
    previous_approver_user_id=None,
):
    if not _notifications_enabled():
        return

    def _after_commit():
        _send_gasto_pendiente_aprobacion_webhook(
            factura_pk,
            assigned_by_user_id=assigned_by_user_id,
            trigger=trigger,
            previous_approver_user_id=previous_approver_user_id,
        )

    transaction.on_commit(_after_commit)
