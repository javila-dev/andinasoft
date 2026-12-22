import logging
import re
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlparse

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.core.cache import cache

from accounting.models import Anticipos, Facturas, Pagos, Partners, gastos_caja, transferencias_companias
from alegra_integration.builders import (
    CajaGastoBillBuilder,
    CajaLegalizationJournalBuilder,
    CommissionBuilder,
    ExpensePaymentBuilder,
    GttBuilder,
    ReceiptPaymentBuilder,
)
from alegra_integration.bill_mapping import (
    ALEGRA_DOC_BILL,
    bill_saldo_por_pagar,
    cxp_category_id_from_bill,
    cxp_category_id_from_contact,
    deactivate_alegra_bill_mapping,
    parse_alegra_bill_id_for_api,
    sync_alegra_bill_mapping,
)
from alegra_integration.client import AlegraMCPClient
from alegra_integration.mapping import MappingResolver
from alegra_integration.pago_link import sync_pago_from_alegra_document
from alegra_integration.pago_reconcile import reconcile_expense_payment_document, should_attempt_payment_reconcile
from alegra_integration.journal_reconcile import (
    claim_existing_journal,
    reconcile_journal_document,
    should_attempt_journal_reconcile,
)
from alegra_integration.bill_reconcile import (
    bill_criteria_from_payload,
    caja_bill_key_kind,
    caja_bill_local_key,
    caja_bill_owners_by_alegra_ids,
    caja_gasto_pk_from_doc,
    claim_existing_caja_bill,
    collect_caja_bills_for_review,
    criteria_from_alegra_bill,
    find_sent_caja_bill_for_gasto,
    journal_locked_caja_bill_ids,
    list_sent_caja_bill_docs_for_gasto,
    mark_document_from_bill,
    reconcile_caja_bill_document,
    should_attempt_caja_bill_reconcile,
    summarize_caja_bill_for_review,
)
from alegra_integration.exceptions import (
    AlegraBuildError,
    AlegraClientError,
    AlegraConfigurationError,
    AlegraIntegrationError,
)

logger = logging.getLogger(__name__)


# #region agent log
def _agent_dbg(hypothesis_id, location, message, data=None):
    try:
        import json as _json
        with open('/code/.cursor/debug-fa765a.log', 'a') as _f:
            _f.write(_json.dumps({
                'sessionId': 'fa765a',
                'hypothesisId': hypothesis_id,
                'location': location,
                'message': message,
                'data': data or {},
                'timestamp': int(time.time() * 1000),
            }, ensure_ascii=False) + '\n')
    except Exception:
        pass
# #endregion

from alegra_integration.models import (
    AlegraContactIndex,
    AlegraDocument,
    AlegraMapping,
    AlegraSyncBatch,
    AlegraWebhookSubscriptionLog,
)
from andinasoft.models import Detalle_gtt, Gtt, asesores, clientes, empresas, proyectos
from andinasoft.shared_models import Pagocomision, Recaudos_general


# Eventos admitidos por POST /webhooks/subscriptions (Alegra API v1).
ALEGRA_WEBHOOK_EVENTS = frozenset({
    'new-invoice', 'edit-invoice', 'delete-invoice',
    'new-bill', 'edit-bill', 'delete-bill',
    'new-client', 'edit-client', 'delete-client',
    'new-item', 'edit-item', 'delete-item',
})

# Ruta fija (tras el dominio) donde Alegra llamará al webhook de bills (ingesta futura).
# Nota: algunas entregas parecen descartar query params; preferimos un path con empresa embebida.
ALEGRA_WEBHOOK_BILLS_INGEST_SUFFIX = '/accounting/alegra/webhooks/bills/'


def _norm_ident(value):
    """Normalize NIT/cédula: strip non-alphanumerics, uppercase."""
    return re.sub(r'[^0-9A-Za-z]', '', str(value or '')).strip().upper()


def _ident_variants(value):
    """
    Return acceptable lookup keys for an identification.
    Handles Colombia NIT with dígito de verificación (DV) where one side may include it and the other may not.
    Example: "901560549-1" -> {"9015605491", "901560549"}
    """
    key = _norm_ident(value)
    if not key:
        return []
    variants = {key}
    # If all digits, also try without last digit (DV) for matching "NIT" vs "NIT+DV".
    if key.isdigit() and len(key) >= 6:
        variants.add(key[:-1])
    return [v for v in variants if v]


_MISSING_CONTACT_RE = re.compile(r'model=(?P<model>[^,]+),\s*pk=(?P<pk>[^)]+)\)')
_MISSING_PARTNER_IDENT_RE = re.compile(r'identification=(?P<ident>[^)]+)\)')


def _pick_local_name(obj, fields):
    if not obj:
        return ''
    for field in fields:
        value = getattr(obj, field, None)
        value = (value or '').strip() if isinstance(value, str) else (str(value).strip() if value is not None else '')
        if value:
            return value
    return ''


def _partner_display_name(partner):
    if not partner:
        return ''
    nombre_completo = getattr(partner, 'nombre_completo', None)
    if callable(nombre_completo):
        name = (nombre_completo() or '').strip()
        if name:
            return name
    nombres = _pick_local_name(partner, ['nombres'])
    apellidos = _pick_local_name(partner, ['apellidos'])
    return f'{nombres} {apellidos}'.strip() or nombres or apellidos


def _local_third_party_info(local_model, local_pk):
    """
    Returns (resolved_local_model, ident, name, contact_types) for bulk contact tools.
    """
    ident = str(local_pk or '').strip()
    if not ident:
        return (local_model, '', '', ['client'])

    if local_model == 'accounting.partners':
        partner = Partners.objects.filter(pk=ident).first()
        name = _partner_display_name(partner)
        if partner:
            return ('accounting.partners', ident, name, ['provider'])

    if local_model == 'andinasoft.profiles':
        from andinasoft.models import Profiles
        profile = Profiles.objects.filter(pk=ident).first()
        if not profile:
            profile = Profiles.objects.filter(identificacion=ident).first()
        if profile:
            return ('andinasoft.profiles', str(profile.pk), str(profile), ['provider', 'client'])

    if local_model == 'andinasoft.terceros_raw':
        return ('andinasoft.terceros_raw', ident, '', ['provider', 'client'])

    if local_model == 'andinasoft.clientes':
        obj = clientes.objects.filter(pk=ident).first()
        name = _pick_local_name(obj, ['nombrecompleto', 'nombres', 'apellidos', 'nombre', 'razon_social', 'razonSocial'])
        if obj and not name:
            n = _pick_local_name(obj, ['nombres'])
            a = _pick_local_name(obj, ['apellidos'])
            name = f'{n} {a}'.strip()
        if name:
            return ('andinasoft.clientes', ident, name, ['client'])
    elif local_model == 'andinasoft.empresas':
        obj = empresas.objects.filter(pk=ident).first()
        name = _pick_local_name(obj, ['nombre', 'razon_social', 'razonSocial', 'nombrecompleto'])
        if name:
            return ('andinasoft.empresas', ident, name, ['provider'])
    elif local_model == 'andinasoft.asesores':
        obj = asesores.objects.filter(pk=ident).first()
        name = _pick_local_name(obj, ['nombre', 'nombrecompleto'])
        if name:
            return ('andinasoft.asesores', ident, name, ['provider'])

    partner = Partners.objects.filter(pk=ident).first()
    name = _partner_display_name(partner)
    if name:
        return ('accounting.partners', ident, name, ['provider'])

    obj = empresas.objects.filter(pk=ident).first()
    name = _pick_local_name(obj, ['nombre', 'razon_social', 'razonSocial', 'nombrecompleto'])
    if name:
        return ('andinasoft.empresas', ident, name, ['provider'])

    obj = clientes.objects.filter(pk=ident).first()
    name = _pick_local_name(obj, ['nombrecompleto', 'nombres', 'apellidos', 'nombre', 'razon_social', 'razonSocial'])
    if obj and not name:
        n = _pick_local_name(obj, ['nombres'])
        a = _pick_local_name(obj, ['apellidos'])
        name = f'{n} {a}'.strip()
    if name:
        return ('andinasoft.clientes', ident, name, ['client'])

    obj = asesores.objects.filter(pk=ident).first()
    name = _pick_local_name(obj, ['nombre', 'nombrecompleto'])
    if name:
        return ('andinasoft.asesores', ident, name, ['provider'])

    return (local_model, ident, '', ['client'])


def _resolve_identification_to_local(ident):
    """
    Resuelve cédula/NIT al registro local correcto para enlazar contactos.
    Orden: Partners → Profiles (responsable caja) → asesor → cliente → empresa.
    """
    raw = str(ident or '').strip()
    if not raw:
        return None

    from andinasoft.models import Profiles

    keys = _ident_variants(raw)
    for key in keys:
        partner = Partners.objects.filter(pk=key).first()
        if partner:
            return ('accounting.partners', str(partner.pk), _partner_display_name(partner))

    for key in keys:
        profile = Profiles.objects.filter(identificacion=key).first()
        if profile:
            return ('andinasoft.profiles', str(profile.pk), str(profile))

    for key in keys:
        obj = asesores.objects.filter(pk=key).first()
        if obj:
            return ('andinasoft.asesores', str(obj.pk), (obj.nombre or '').strip())

    for key in keys:
        obj = clientes.objects.filter(pk=key).first()
        if obj:
            name = _pick_local_name(obj, ['nombrecompleto', 'nombres', 'apellidos', 'nombre'])
            return ('andinasoft.clientes', str(obj.pk), name)

    for key in keys:
        obj = empresas.objects.filter(pk=key).first()
        if obj:
            name = _pick_local_name(obj, ['nombre', 'razon_social', 'razonSocial'])
            return ('andinasoft.empresas', str(obj.pk), name)

    return ('andinasoft.terceros_raw', raw, '')


def _contact_index_ident(resolved_model, local_pk):
    """Identificación para AlegraContactIndex (puede diferir del local_pk del mapeo)."""
    if resolved_model == 'andinasoft.profiles':
        from andinasoft.models import Profiles
        profile = Profiles.objects.filter(pk=local_pk).first()
        if profile and profile.identificacion:
            return _norm_ident(profile.identificacion)
    return _norm_ident(local_pk)


def _extract_missing_contact_refs(error):
    """Parse invalid-doc errors into (local_model, local_pk) pairs."""
    err = (error or '')
    refs = []
    seen = set()

    if 'tipo "contact"' in err:
        match = _MISSING_CONTACT_RE.search(err)
        if match:
            refs.append((match.group('model').strip(), match.group('pk').strip()))

    if 'accounting.partners' in err:
        match = _MISSING_CONTACT_RE.search(err)
        if match and match.group('model').strip() == 'accounting.partners':
            refs.append((match.group('model').strip(), match.group('pk').strip()))

    if 'identification=' in err and 'índice Alegra' in err:
        match = _MISSING_PARTNER_IDENT_RE.search(err)
        if match:
            ident = match.group('ident').strip()
            resolved = _resolve_identification_to_local(ident)
            if resolved:
                refs.append((resolved[0], resolved[1]))
            else:
                refs.append(('andinasoft.terceros_raw', ident))

    if 'responsable de la caja' in err.lower() and 'identificacion=' in err.lower():
        match = re.search(r'identificacion=([^)\s,]+)', err, re.I)
        if match:
            ident = match.group(1).strip()
            resolved = _resolve_identification_to_local(ident)
            if resolved:
                refs.append((resolved[0], resolved[1]))
            else:
                refs.append(('andinasoft.terceros_raw', ident))

    out = []
    for model, pk in refs:
        key = (model, pk)
        if model and pk and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _mirror_tercero_raw_contact_mapping(empresa_id, *, local_pk, alegra_id, name=''):
    """
    Guarda alias andinasoft.terceros_raw para que egresos resuelvan idtercero/NIT
    aunque el enlace manual se haya hecho como Cliente u otro tipo.
    """
    pk = str(local_pk or '').strip()
    aid = str(alegra_id or '').strip()
    if not pk or not aid:
        return
    AlegraMapping.objects.update_or_create(
        empresa_id=empresa_id,
        proyecto=None,
        mapping_type=AlegraMapping.CONTACT,
        local_model='andinasoft.terceros_raw',
        local_pk=pk,
        local_code='',
        defaults={
            'alegra_id': aid,
            'description': (name or '')[:255],
            'active': True,
        },
    )


def _upsert_contact_index_for_mapping(empresa, *, ident, alegra_id, name, contact_types):
    ident_key = _norm_ident(ident)
    if not ident_key or not alegra_id:
        return
    for contact_type in contact_types or ['client']:
        AlegraContactIndex.objects.update_or_create(
            empresa=empresa,
            contact_type=contact_type,
            identification=ident_key,
            defaults={
                'alegra_id': str(alegra_id),
                'name': (name or '')[:255],
                'raw': {},
            },
        )


class AlegraIntegrationService:
    def __init__(self, user=None):
        self.user = user

    def preview(self, *, empresa_id, document_type, fecha_desde, fecha_hasta, proyecto_id=None, caja_id=None):
        empresa, proyecto, desde, hasta, caja_id = self._validate_input(
            empresa_id, document_type, fecha_desde, fecha_hasta, proyecto_id, caja_id=caja_id,
        )
        batch = AlegraSyncBatch.objects.create(
            empresa=empresa,
            proyecto=proyecto,
            document_type=document_type,
            fecha_desde=desde,
            fecha_hasta=hasta,
            status=AlegraSyncBatch.STATUS_PREVIEW,
            created_by=self.user if getattr(self.user, 'is_authenticated', False) else None,
        )

        built_results = self._build_documents(
            empresa, proyecto, document_type, desde, hasta, caja_id=caja_id, batch=batch,
        )
        ready_to_send = 0
        already_sent = 0
        invalid = 0
        documents = []

        for result in built_results:
            if result.get('existing_sent'):
                doc = result['existing_sent']
                doc.batch = batch
                doc.save(update_fields=['batch', 'updated_at'])
                already_sent += 1
                documents.append(self._document_summary(doc))
                continue

            if result.get('pending_journal'):
                doc = result['pending_journal']
                documents.append(self._document_summary(doc))
                continue

            if result.get('error'):
                invalid += 1
                doc = self._upsert_document(
                    batch,
                    empresa,
                    proyecto,
                    document_type=result['document_type'],
                    source_model=result['source_model'],
                    source_pk=result['source_pk'],
                    local_key=result['local_key'],
                    payload=result.get('payload') or {},
                    operation=result.get('operation') or '',
                    transport=result.get('transport') or '',
                    status=AlegraDocument.STATUS_INVALID,
                    error=result['error'],
                )
            else:
                built = result['built']
                doc_empresa = empresas.objects.get(pk=built.empresa_id) if getattr(built, 'empresa_id', None) else empresa
                doc_proyecto = proyectos.objects.get(pk=built.proyecto_id) if getattr(built, 'proyecto_id', None) else proyecto
                doc = self._upsert_document(
                    batch,
                    doc_empresa,
                    doc_proyecto,
                    document_type=built.document_type,
                    source_model=built.source_model,
                    source_pk=built.source_pk,
                    local_key=built.local_key,
                    payload=built.payload,
                    operation=built.operation,
                    transport=built.transport,
                    status=AlegraDocument.STATUS_VALID,
                    error='',
                )
                if doc.status == AlegraDocument.STATUS_SENT:
                    already_sent += 1
                elif doc.status == AlegraDocument.STATUS_VALID:
                    ready_to_send += 1
            documents.append(self._document_summary(doc))

        batch.total_documents = len(documents)
        batch.success_count = ready_to_send
        batch.error_count = invalid
        batch.summary = {
            'ready_to_send': ready_to_send,
            'already_sent': already_sent,
            'built_ok': ready_to_send + already_sent,
            'invalid': invalid,
        }
        if caja_id is not None:
            batch.summary['caja_id'] = caja_id
        batch.save(update_fields=['total_documents', 'success_count', 'error_count', 'summary', 'updated_at'])
        return self._batch_response(batch, documents)

    def send(self, *, empresa_id, document_type, fecha_desde, fecha_hasta, proyecto_id=None, caja_id=None, retry_failed=True):
        preview = self.preview(
            empresa_id=empresa_id,
            document_type=document_type,
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            proyecto_id=proyecto_id,
            caja_id=caja_id,
        )
        batch = AlegraSyncBatch.objects.get(pk=preview['batch']['id'])
        return self._send_batch_documents(batch, retry_failed=retry_failed)

    def send_existing_batch(self, *, batch_id, retry_failed=True):
        """
        Envia un lote ya construido en vista previa (sin reconstruir documentos).
        Útil para: abrir un lote en preview y enviarlo directamente desde la UI.
        """
        batch = AlegraSyncBatch.objects.get(pk=int(batch_id))
        return self._send_batch_documents(batch, retry_failed=retry_failed)

    def send_one_batch_document(self, *, batch_id, document_id=None, retry_failed=True):
        """
        Envía un solo documento del lote (reinicia timeout HTTP por petición).
        Repetir hasta complete=True en la respuesta.
        """
        batch = AlegraSyncBatch.objects.get(pk=int(batch_id))
        # Con un documento explícito se envía aunque el lote esté completo
        # (p. ej. el asiento de cierre de caja que se arma después de enviar los gastos).
        if batch.status == AlegraSyncBatch.STATUS_DONE and not document_id:
            totals = self._batch_send_totals(batch)
            documents = [self._document_summary(d) for d in batch.documents.order_by('id')]
            return {
                **self._batch_response(batch, documents),
                'complete': True,
                'remaining': totals['pending'],
                'document': None,
            }

        if batch.status == AlegraSyncBatch.STATUS_PREVIEW:
            batch.status = AlegraSyncBatch.STATUS_PROCESSING
            batch.save(update_fields=['status', 'updated_at'])

        if document_id:
            doc = batch.documents.filter(pk=int(document_id)).first()
            if not doc:
                raise AlegraIntegrationError(f'Documento {document_id} no pertenece al lote {batch_id}.')
        else:
            doc = self._next_sendable_batch_document(batch, retry_failed=retry_failed)

        if not doc:
            self._finalize_batch_send(batch)
            documents = [self._document_summary(d) for d in batch.documents.order_by('id')]
            totals = self._batch_send_totals(batch)
            return {
                **self._batch_response(batch, documents),
                'complete': True,
                'remaining': totals['pending'],
                'document': None,
            }

        # #region agent log
        _agent_dbg('C', 'services.py:send_one_batch_document', 'send-one entry', {
            'batch_id': batch.pk,
            'document_id': doc.pk,
            'explicit_document_id': bool(document_id),
            'retry_failed': retry_failed,
            'doc_status': doc.status,
            'document_type': doc.document_type,
            'local_key': doc.local_key,
            'alegra_id': doc.alegra_id,
            'alegra_operation': doc.alegra_operation,
            'batch_status': batch.status,
        })
        # #endregion

        client_by_empresa = {}
        try:
            self._prepare_caja_document_for_send(batch, doc)
        except AlegraIntegrationError as exc:
            doc.status = AlegraDocument.STATUS_FAILED
            doc.error = str(exc)
            doc.save(update_fields=['status', 'error', 'updated_at'])
            batch.refresh_from_db()
            self._finalize_batch_send(batch)
            batch.refresh_from_db()
            totals = self._batch_send_totals(batch)
            documents = [self._document_summary(d) for d in batch.documents.order_by('id')]
            return {
                **self._batch_response(batch, documents),
                'complete': True,
                'stopped_on_error': True,
                'remaining': totals['pending'],
                'document': self._document_summary(doc),
            }

        if self._try_send_batch_document(batch, doc, client_by_empresa, retry_failed=retry_failed) == 'sent':
            self._abonar_factura(doc)
        doc.refresh_from_db()
        batch.refresh_from_db()

        stopped_on_error = doc.status == AlegraDocument.STATUS_FAILED
        remaining = self._count_sendable_batch_documents(batch, retry_failed=retry_failed)
        complete = stopped_on_error or remaining == 0
        if complete:
            self._finalize_batch_send(batch)
            batch.refresh_from_db()
            remaining = self._batch_send_totals(batch)['pending']

        documents = [self._document_summary(d) for d in batch.documents.order_by('id')]
        return {
            **self._batch_response(batch, documents),
            'complete': complete,
            'stopped_on_error': stopped_on_error,
            'remaining': remaining,
            'document': self._document_summary(doc),
        }

    def _batch_send_totals(self, batch):
        qs = batch.documents.all()
        return {
            'sent': qs.filter(status=AlegraDocument.STATUS_SENT).count(),
            'failed': qs.filter(status=AlegraDocument.STATUS_FAILED).count(),
            'invalid': qs.filter(status=AlegraDocument.STATUS_INVALID).count(),
            'skipped': qs.filter(status=AlegraDocument.STATUS_SKIPPED).count(),
            'pending': qs.filter(status=AlegraDocument.STATUS_VALID).count(),
        }

    def _count_sendable_batch_documents(self, batch, *, retry_failed=True):
        statuses = [AlegraDocument.STATUS_VALID]
        if retry_failed:
            statuses.append(AlegraDocument.STATUS_FAILED)
        return batch.documents.filter(status__in=statuses).count()

    def _next_sendable_batch_document(self, batch, *, retry_failed=True):
        statuses = [AlegraDocument.STATUS_VALID]
        if retry_failed:
            statuses.append(AlegraDocument.STATUS_FAILED)
        qs = batch.documents.filter(status__in=statuses)
        if batch.document_type == AlegraSyncBatch.DOC_CAJA:
            docs = sorted(qs, key=self._caja_document_sort_key)
            return docs[0] if docs else None
        return qs.order_by('id').first()

    def _finalize_batch_send(self, batch):
        totals = self._batch_send_totals(batch)
        sent = totals['sent']
        failed = totals['failed'] + totals['invalid']
        skipped = totals['skipped']
        if totals['pending'] and failed == 0:
            # Quedan documentos listos sin enviar (envío detenido a mitad): el lote no está completo.
            final_status = AlegraSyncBatch.STATUS_PROCESSING
        elif failed == 0:
            final_status = AlegraSyncBatch.STATUS_DONE
        elif sent > 0:
            final_status = AlegraSyncBatch.STATUS_PARTIAL
        else:
            final_status = AlegraSyncBatch.STATUS_FAILED
        batch.status = final_status
        batch.success_count = sent
        batch.error_count = failed
        # Se conservan los datos del lote (p. ej. caja_id) para poder reabrirlo después.
        summary = dict(batch.summary or {}) if isinstance(batch.summary, dict) else {}
        summary.update({'sent': sent, 'failed': failed, 'skipped': skipped})
        batch.summary = summary
        batch.completed_at = None if final_status == AlegraSyncBatch.STATUS_PROCESSING else timezone.now()
        batch.save(update_fields=['status', 'success_count', 'error_count', 'summary', 'completed_at', 'updated_at'])

    def finalize_batch(self, batch_id):
        """Cierra un envío hecho documento a documento: recalcula totales y estado del lote."""
        batch = AlegraSyncBatch.objects.get(pk=int(batch_id))
        if batch.status != AlegraSyncBatch.STATUS_PREVIEW:
            self._finalize_batch_send(batch)
            batch.refresh_from_db()
        documents = [self._document_summary(d) for d in batch.documents.order_by('id')]
        return self._batch_response(batch, documents)

    def _caja_document_sort_key(self, doc):
        type_order = {'caja_bill': 0, 'caja_journal': 1}
        return (type_order.get(doc.document_type, 9), doc.pk)

    def _prepare_caja_document_for_send(self, batch, doc):
        """Antes de enviar un journal de caja: construye (si falta) e inyecta CxP del bill."""
        if batch.document_type != AlegraSyncBatch.DOC_CAJA:
            return
        if doc.document_type != 'caja_journal':
            return
        payload = doc.payload or {}
        local = payload.get('__local') if isinstance(payload.get('__local'), dict) else {}
        pending_bills = local.get('pending_bills') or []
        entries = payload.get('entries') or []
        needs_build = bool(local.get('awaiting_bills')) or (
            pending_bills and len(entries) < len(pending_bills)
        )
        if needs_build:
            self._activate_caja_journal_doc(batch, doc)
        else:
            self._finalize_caja_journal_doc(doc)

    def _try_send_batch_document(self, batch, doc, client_by_empresa, *, retry_failed=True):
        # #region agent log
        _agent_dbg('B', 'services.py:_try_send_batch_document:entry', 'try send start', {
            'batch_id': getattr(batch, 'pk', None),
            'document_id': doc.pk,
            'status': doc.status,
            'retry_failed': retry_failed,
            'document_type': doc.document_type,
            'local_key': doc.local_key,
            'alegra_id': doc.alegra_id,
            'error_prev': (doc.error or '')[:180],
        })
        # #endregion
        if doc.status == AlegraDocument.STATUS_SENT:
            return 'skipped'
        if doc.status == AlegraDocument.STATUS_INVALID:
            return 'invalid'
        if doc.status == AlegraDocument.STATUS_FAILED and not retry_failed:
            return 'skipped'

        existing_sent = AlegraDocument.objects.filter(
            empresa=doc.empresa,
            document_type=doc.document_type,
            local_key=doc.local_key,
            status=AlegraDocument.STATUS_SENT,
        ).exclude(pk=doc.pk).first()
        if (
            not existing_sent
            and doc.document_type == 'caja_bill'
            and str(getattr(doc, 'source_model', '') or '') == 'accounting.gastos_caja'
        ):
            existing_sent = find_sent_caja_bill_for_gasto(doc.empresa, doc.source_pk)
            if existing_sent and existing_sent.pk == doc.pk:
                existing_sent = None
        if existing_sent:
            # #region agent log
            _agent_dbg('B', 'services.py:_try_send_batch_document:already_sent', 'skipped local already_sent', {
                'document_id': doc.pk,
                'local_key': doc.local_key,
                'existing_document_id': existing_sent.pk,
                'existing_alegra_id': existing_sent.alegra_id,
            })
            # #endregion
            doc.status = AlegraDocument.STATUS_SKIPPED
            doc.response = {
                'skipped_reason': 'already_sent',
                'existing_document_id': existing_sent.pk,
                'existing_local_key': existing_sent.local_key,
            }
            doc.alegra_id = existing_sent.alegra_id
            doc.save(update_fields=['status', 'response', 'alegra_id', 'updated_at'])
            sync_pago_from_alegra_document(doc)
            return 'skipped'

        client = None
        try:
            emp_id = str(doc.empresa_id)
            client = client_by_empresa.get(emp_id)
            if not client:
                client = AlegraMCPClient(doc.empresa)
                client_by_empresa[emp_id] = client
            if should_attempt_journal_reconcile(doc):
                # #region agent log
                _agent_dbg('E', 'services.py:_try_send_batch_document:precheck', 'journal reference pre-check', {
                    'document_id': doc.pk,
                    'document_type': doc.document_type,
                    'local_key': doc.local_key,
                    'reference': (doc.payload or {}).get('reference') if isinstance(doc.payload, dict) else None,
                })
                # #endregion
                try:
                    claimed = claim_existing_journal(doc, client)
                except Exception as precheck_exc:
                    # No bloquear el POST si la consulta de journals falla (rate limit, timeout, etc.).
                    logger.warning(
                        'Alegra journal pre-check failed doc=%s local_key=%s: %s',
                        doc.pk,
                        doc.local_key,
                        precheck_exc,
                    )
                    # #region agent log
                    _agent_dbg('E', 'services.py:_try_send_batch_document:precheck_error', 'pre-check failed; continuing to POST', {
                        'document_id': doc.pk,
                        'local_key': doc.local_key,
                        'error': str(precheck_exc)[:300],
                    })
                    # #endregion
                    claimed = False
                if claimed:
                    # #region agent log
                    _agent_dbg('E', 'services.py:_try_send_batch_document:precheck_hit', 'claimed existing journal by reference', {
                        'document_id': doc.pk,
                        'document_type': doc.document_type,
                        'local_key': doc.local_key,
                        'alegra_id': doc.alegra_id,
                    })
                    # #endregion
                    return 'sent'
            if should_attempt_caja_bill_reconcile(doc):
                try:
                    claimed = claim_existing_caja_bill(doc, client)
                except Exception as precheck_exc:
                    logger.warning(
                        'Alegra caja bill pre-check failed doc=%s local_key=%s: %s',
                        doc.pk,
                        doc.local_key,
                        precheck_exc,
                    )
                    claimed = False
                if claimed:
                    try:
                        self._capture_caja_bill_cxp(client, doc)
                    except Exception as capture_exc:
                        logger.warning(
                            'Alegra caja bill CxP capture after claim failed doc=%s: %s',
                            doc.pk,
                            capture_exc,
                        )
                    return 'sent'
            # #region agent log
            _agent_dbg('A', 'services.py:_try_send_batch_document:before_post', 'about to POST to Alegra', {
                'document_id': doc.pk,
                'local_key': doc.local_key,
                'document_type': doc.document_type,
                'status_before': doc.status,
                'operation': doc.alegra_operation,
            })
            # #endregion
            response = self._send_document(client, doc)
            doc.status = AlegraDocument.STATUS_SENT
            doc.response = response
            doc.alegra_id = self._extract_alegra_id(response)
            doc.error = ''
            doc.sent_at = timezone.now()
            doc.save(update_fields=['status', 'response', 'alegra_id', 'error', 'sent_at', 'updated_at'])
            # #region agent log
            _agent_dbg('A', 'services.py:_try_send_batch_document:after_post', 'marked sent after Alegra response', {
                'document_id': doc.pk,
                'local_key': doc.local_key,
                'alegra_id': doc.alegra_id,
                'document_type': doc.document_type,
            })
            # #endregion
            sync_pago_from_alegra_document(doc)
            if doc.document_type == 'caja_bill':
                try:
                    self._capture_caja_bill_cxp(client, doc)
                except Exception as capture_exc:
                    # No revertir SENT: el bill ya existe en Alegra.
                    logger.warning(
                        'Alegra caja bill CxP capture failed doc=%s alegra_id=%s: %s',
                        doc.pk,
                        doc.alegra_id,
                        capture_exc,
                    )
            return 'sent'
        except AlegraIntegrationError as exc:
            # #region agent log
            _agent_dbg('B', 'services.py:_try_send_batch_document:failed', 'send failed (may already exist in Alegra)', {
                'document_id': doc.pk,
                'local_key': doc.local_key,
                'document_type': doc.document_type,
                'status_before_fail_save': doc.status,
                'error': str(exc)[:300],
            })
            # #endregion
            if should_attempt_journal_reconcile(doc):
                try:
                    reconcile_client = client or AlegraMCPClient(doc.empresa)
                    if reconcile_journal_document(doc, reconcile_client, exc):
                        # #region agent log
                        _agent_dbg('E', 'services.py:_try_send_batch_document:reconciled', 'journal reconciled by reference after error', {
                            'document_id': doc.pk,
                            'document_type': doc.document_type,
                            'local_key': doc.local_key,
                            'alegra_id': doc.alegra_id,
                        })
                        # #endregion
                        return 'sent'
                except Exception as reconcile_exc:
                    doc.status = AlegraDocument.STATUS_FAILED
                    doc.error = f'{exc} · Reconciliación journal falló: {reconcile_exc}'
                    doc.save(update_fields=['status', 'error', 'updated_at'])
                    return 'failed'
            if should_attempt_caja_bill_reconcile(doc):
                try:
                    reconcile_client = client or AlegraMCPClient(doc.empresa)
                    if reconcile_caja_bill_document(doc, reconcile_client, exc):
                        try:
                            self._capture_caja_bill_cxp(reconcile_client, doc)
                        except Exception as capture_exc:
                            logger.warning(
                                'Alegra caja bill CxP capture after reconcile failed doc=%s: %s',
                                doc.pk,
                                capture_exc,
                            )
                        return 'sent'
                except Exception as reconcile_exc:
                    doc.status = AlegraDocument.STATUS_FAILED
                    doc.error = f'{exc} · Reconciliación caja bill falló: {reconcile_exc}'
                    doc.save(update_fields=['status', 'error', 'updated_at'])
                    return 'failed'
            if (
                doc.alegra_operation == 'POST /payments'
                and doc.document_type == 'expense_payment'
                and should_attempt_payment_reconcile(exc)
            ):
                try:
                    reconcile_client = client or AlegraMCPClient(doc.empresa)
                    if reconcile_expense_payment_document(doc, reconcile_client, exc):
                        return 'sent'
                except Exception as reconcile_exc:
                    doc.status = AlegraDocument.STATUS_FAILED
                    doc.error = f'{exc} · Reconciliación falló: {reconcile_exc}'
                    doc.save(update_fields=['status', 'error', 'updated_at'])
                    return 'failed'
            doc.status = AlegraDocument.STATUS_FAILED
            doc.error = str(exc)
            doc.save(update_fields=['status', 'error', 'updated_at'])
            return 'failed'

    @staticmethod
    def _abonar_factura(doc):
        """Un recibo recién enviado cuyo negocio ya tiene factura con saldo se le abona de una vez. Si no se puede, el
        recibo queda igual de bien enviado y el abono queda pendiente en el listado de facturas."""
        if doc.document_type == 'receipt':
            from conciliacion_terceros.abonos import aplicar_recibo
            aplicar_recibo(doc)

    def _send_batch_documents(self, batch, *, retry_failed=True):
        """Envía todo lo enviable del lote. Un documento que falla no detiene a los demás."""
        batch.status = AlegraSyncBatch.STATUS_PROCESSING
        batch.save(update_fields=['status', 'updated_at'])

        client_by_empresa = {}

        doc_list = list(batch.documents.order_by('id'))
        if batch.document_type == AlegraSyncBatch.DOC_CAJA:
            doc_list.sort(key=self._caja_document_sort_key)

        for doc in doc_list:
            if doc.status == AlegraDocument.STATUS_SENT:
                continue
            if doc.status == AlegraDocument.STATUS_INVALID:
                continue

            try:
                self._prepare_caja_document_for_send(batch, doc)
            except AlegraIntegrationError as exc:
                doc.status = AlegraDocument.STATUS_FAILED
                doc.error = str(exc)
                doc.save(update_fields=['status', 'error', 'updated_at'])
                continue

            if self._try_send_batch_document(
                batch, doc, client_by_empresa, retry_failed=retry_failed,
            ) == 'sent':
                self._abonar_factura(doc)

        self._finalize_batch_send(batch)
        batch.refresh_from_db()
        documents = [self._document_summary(d) for d in batch.documents.order_by('id')]
        return self._batch_response(batch, documents)

    @staticmethod
    def _reference_sections_for_type(ref_type):
        """Mapeo type= del frontend → claves a consultar en Alegra (evita cargar todo en cada tab)."""
        key = (ref_type or '').strip().lower()
        if not key:
            return None
        if key in ('banks', 'categories', 'cost_centers', 'retentions', 'taxes'):
            return {key}
        if key in ('journal_numerations', 'journal_numeration', 'journals_numerations'):
            return {'journal_numerations'}
        if key in ('number_templates', 'numerations', 'numeration'):
            return {'number_templates'}
        return None

    def reference_sync(
        self,
        *,
        empresa_id,
        ref_type=None,
        number_template_types=None,
        journal_max_pages=None,
        journal_stop_after_pages_without_new=None,
    ):
        empresa = empresas.objects.get(pk=empresa_id)
        client = AlegraMCPClient(empresa)
        sections = self._reference_sections_for_type(ref_type)
        return client.get_reference_data(
            sections=sections,
            number_template_types=number_template_types,
            journal_max_pages=journal_max_pages,
            journal_stop_after_pages_without_new=journal_stop_after_pages_without_new,
        )

    def contact_sync(self, *, empresa_id):
        empresa = empresas.objects.get(pk=empresa_id)
        client = AlegraMCPClient(empresa)

        alegra_contacts = client.get_all_contacts()

        # Save a simple identification->id index for payload building.
        for c in alegra_contacts:
            raw_ident = c.get('identification') or ''
            if isinstance(raw_ident, dict):
                raw_ident = raw_ident.get('number') or ''
            ident = _norm_ident(raw_ident)
            if not ident:
                continue
            types = c.get('type') or []
            if isinstance(types, str):
                types = [types]
            types = [t for t in types if t in ('client', 'provider')]
            if not types:
                # default: treat as client
                types = ['client']
            name = (c.get('name') or c.get('businessName') or '').strip()
            for t in set(types):
                AlegraContactIndex.objects.update_or_create(
                    empresa=empresa,
                    contact_type=t,
                    identification=ident,
                    defaults={
                        'alegra_id': str(c.get('id') or ''),
                        'name': name[:255],
                        'raw': c or {},
                    },
                )

        # Index by normalized identification for fast lookup.
        # Handle both string and object formats: {"type":..,"number":..}
        def _ident(contact):
            raw = contact.get('identification') or ''
            if isinstance(raw, dict):
                raw = raw.get('number') or ''
            return _norm_ident(raw)

        by_ident = {}
        for c in alegra_contacts:
            key = _ident(c)
            for k in _ident_variants(key):
                if k:
                    by_ident[k] = c

        new_count = 0
        updated_count = 0
        unmatched = []

        def _upsert_contact(local_model, local_pk, local_ident, name):
            nonlocal new_count, updated_count
            match = None
            for k in _ident_variants(local_ident):
                match = by_ident.get(k)
                if match:
                    break
            if not match:
                unmatched.append({
                    'model': local_model,
                    'pk': str(local_pk),
                    'identification': str(local_ident),
                    'name': name,
                })
                return

            alegra_id = str(match['id'])
            # Safe upsert: MySQL allows multiple NULLs in unique index,
            # so filter manually instead of update_or_create.
            existing = AlegraMapping.objects.filter(
                empresa=empresa,
                proyecto__isnull=True,
                mapping_type=AlegraMapping.CONTACT,
                local_model=local_model,
                local_pk=str(local_pk),
                local_code='',
            ).first()

            if existing:
                if existing.alegra_id != alegra_id or not existing.active:
                    existing.alegra_id = alegra_id
                    existing.description = name[:255]
                    existing.active = True
                    existing.save(update_fields=['alegra_id', 'description', 'active', 'updated_at'])
                    updated_count += 1
            else:
                AlegraMapping.objects.create(
                    empresa=empresa,
                    proyecto=None,
                    mapping_type=AlegraMapping.CONTACT,
                    local_model=local_model,
                    local_pk=str(local_pk),
                    local_code='',
                    alegra_id=alegra_id,
                    description=name[:255],
                    active=True,
                )
                new_count += 1

        for c in clientes.objects.all():
            _upsert_contact('andinasoft.clientes', c.idTercero, c.idTercero, c.nombrecompleto)

        for a in asesores.objects.all():
            _upsert_contact('andinasoft.asesores', a.cedula, a.cedula, a.nombre)

        for e in empresas.objects.all():
            _upsert_contact('andinasoft.empresas', e.Nit, e.Nit, e.nombre)

        return {
            'alegra_total': len(alegra_contacts),
            'mapped_new': new_count,
            'mapped_updated': updated_count,
            'unmatched_count': len(unmatched),
            'unmatched': unmatched,
        }

    def _contact_sync_log_state(self, state, *, prefix='contact_sync'):
        by_ident = state.get('by_ident') or {}
        logger.info(
            '%s state phase=%s stage=%s alegra_type=%s alegra_start=%s alegra_loaded=%s '
            'by_ident_keys=%s processed=%s total_local=%s status=%s',
            prefix,
            state.get('phase'),
            state.get('stage'),
            state.get('alegra_type'),
            state.get('alegra_start'),
            state.get('alegra_loaded'),
            len(by_ident) if isinstance(by_ident, dict) else 0,
            state.get('processed'),
            state.get('total_local'),
            state.get('status'),
        )

    def contact_sync_progress(self, *, empresa_id, action='start', chunk_size=250):
        """
        Progressive contact sync for UI progress feedback.
        The flow is:
        - action=start: fetch Alegra contacts once, compute totals, init cache state
        - action=step: process next chunk of local third parties, update cache state
        - action=status: return current state without processing
        """
        user_id = getattr(getattr(self.user, 'pk', None), '__str__', lambda: 'anon')()
        key = f'alegra:contact_sync:{empresa_id}:{user_id}'
        state = cache.get(key) or {}
        logger.info(
            'contact_sync_progress empresa=%s action=%s chunk_size=%s cache_key=%s has_state=%s',
            empresa_id,
            action,
            chunk_size,
            key,
            bool(state),
        )

        def _ident(contact):
            raw = contact.get('identification') or ''
            if isinstance(raw, dict):
                raw = raw.get('number') or ''
            return _norm_ident(raw)

        if action == 'step' and not state:
            logger.warning(
                'contact_sync step sin estado en cache (expirado o otro worker?) empresa=%s key=%s',
                empresa_id,
                key,
            )

        if action == 'start' or not state:
            state = {
                'status': 'running',
                'empresa_id': empresa_id,
                # Phase 1: fetch Alegra contacts progressively
                'phase': 'alegra',
                'alegra_total': 0,  # unknown until finished
                'alegra_loaded': 0,
                'alegra_start': 0,
                'alegra_limit': 30,
                'alegra_type': 'client',
                # Phase 2: process local third parties progressively
                'total_local': 0,
                'processed': 0,
                'stage': 'alegra',
                'offset': 0,
                'mapped_new': 0,
                'mapped_updated': 0,
                'unmatched': [],
                'unmatched_count': 0,
                'by_ident': {},
            }
            cache.set(key, state, timeout=60 * 30)
            self._contact_sync_log_state(state, prefix='contact_sync start')
            return self._contact_sync_state_public(state)

        if action == 'status':
            if not state:
                return {'status': 'idle', 'phase': None, 'stage': None}
            return self._contact_sync_state_public(state)

        # step
        empresa = empresas.objects.get(pk=empresa_id)
        by_ident = state.get('by_ident') or {}
        phase = state.get('phase') or 'alegra'
        stage = state.get('stage') or ('alegra' if phase == 'alegra' else 'clientes')
        offset = int(state.get('offset') or 0)

        if phase == 'alegra':
            client = AlegraMCPClient(empresa)
            start = int(state.get('alegra_start') or 0)
            limit = int(state.get('alegra_limit') or 30)
            contact_type = state.get('alegra_type') or 'client'
            logger.info(
                'contact_sync alegra page empresa=%s type=%s start=%s limit=%s loaded_so_far=%s',
                empresa_id,
                contact_type,
                start,
                limit,
                state.get('alegra_loaded'),
            )
            try:
                page = client.get_contacts_page(start=start, limit=limit, contact_type=contact_type)
            except Exception as exc:
                logger.error(
                    'contact_sync get_contacts_page failed empresa=%s type=%s start=%s limit=%s: %s',
                    empresa_id,
                    contact_type,
                    start,
                    limit,
                    exc,
                    exc_info=True,
                )
                raise
            # Alegra returns list; if wrapped in metadata=true it'd be page['data']
            if isinstance(page, dict) and 'data' in page:
                page = page['data']
            page = page if isinstance(page, list) else []
            logger.info(
                'contact_sync alegra page ok empresa=%s type=%s start=%s page_len=%s page_type=%s',
                empresa_id,
                contact_type,
                start,
                len(page),
                type(page).__name__ if not isinstance(page, list) else 'list',
            )
            for c in page:
                k = _ident(c)
                for kk in _ident_variants(k):
                    if kk:
                        by_ident[kk] = {'id': str(c.get('id')), 'name': c.get('name') or c.get('businessName') or ''}
                # Also upsert the contact index as we stream pages
                if k:
                    try:
                        AlegraContactIndex.objects.update_or_create(
                            empresa=empresa,
                            contact_type=contact_type,
                            identification=k,
                            defaults={
                                'alegra_id': str(c.get('id') or ''),
                                'name': (c.get('name') or c.get('businessName') or '')[:255],
                                'raw': c or {},
                            },
                        )
                    except Exception as exc:
                        logger.error(
                            'contact_sync AlegraContactIndex upsert failed empresa=%s type=%s '
                            'ident=%s alegra_id=%s: %s',
                            empresa_id,
                            contact_type,
                            k,
                            c.get('id'),
                            exc,
                            exc_info=True,
                        )
                        raise
            state['by_ident'] = by_ident
            state['alegra_loaded'] = int(state.get('alegra_loaded') or 0) + len(page)
            state['alegra_start'] = start + limit
            state['stage'] = 'alegra'

            if len(page) < limit:
                # finished this type; switch to providers if we just finished clients
                if contact_type == 'client':
                    logger.info(
                        'contact_sync alegra finished clients empresa=%s loaded=%s -> providers',
                        empresa_id,
                        state.get('alegra_loaded'),
                    )
                    state['alegra_type'] = 'provider'
                    state['alegra_start'] = 0
                else:
                    # finished loading all Alegra contacts (client + provider)
                    logger.info(
                        'contact_sync alegra finished all empresa=%s total_loaded=%s -> local phase',
                        empresa_id,
                        state.get('alegra_loaded'),
                    )
                    state['phase'] = 'local'
                    state['alegra_total'] = int(state.get('alegra_loaded') or 0)
                    state['total_local'] = (
                        clientes.objects.count()
                        + asesores.objects.count()
                        + empresas.objects.count()
                        + Partners.objects.count()
                    )
                    state['stage'] = 'clientes'
                    state['offset'] = 0
            try:
                cache.set(key, state, timeout=60 * 30)
            except Exception as exc:
                logger.error(
                    'contact_sync cache.set failed empresa=%s by_ident_keys=%s: %s',
                    empresa_id,
                    len(by_ident),
                    exc,
                    exc_info=True,
                )
                raise
            self._contact_sync_log_state(state, prefix='contact_sync alegra step')
            return self._contact_sync_state_public(state)

        def _iter_queryset(qs, to_process):
            return list(qs.order_by('pk')[offset:offset + to_process])

        def _upsert_contact(local_model, local_pk, local_ident, name):
            match = None
            for k in _ident_variants(local_ident):
                match = by_ident.get(k)
                if match:
                    break
            if not match:
                state['unmatched_count'] += 1
                if len(state['unmatched']) < 500:
                    state['unmatched'].append({
                        'model': local_model,
                        'pk': str(local_pk),
                        'identification': str(local_ident),
                        'name': name,
                    })
                return

            alegra_id = str(match['id'])
            existing = AlegraMapping.objects.filter(
                empresa=empresa,
                proyecto__isnull=True,
                mapping_type=AlegraMapping.CONTACT,
                local_model=local_model,
                local_pk=str(local_pk),
                local_code='',
            ).first()

            if existing:
                if existing.alegra_id != alegra_id or not existing.active:
                    existing.alegra_id = alegra_id
                    existing.description = (name or '')[:255]
                    existing.active = True
                    existing.save(update_fields=['alegra_id', 'description', 'active', 'updated_at'])
                    state['mapped_updated'] += 1
            else:
                AlegraMapping.objects.create(
                    empresa=empresa,
                    proyecto=None,
                    mapping_type=AlegraMapping.CONTACT,
                    local_model=local_model,
                    local_pk=str(local_pk),
                    local_code='',
                    alegra_id=alegra_id,
                    description=(name or '')[:255],
                    active=True,
                )
                state['mapped_new'] += 1

        remaining = chunk_size
        while remaining > 0 and stage:
            if stage == 'clientes':
                batch = _iter_queryset(clientes.objects.all(), remaining)
                for c in batch:
                    _upsert_contact('andinasoft.clientes', c.idTercero, c.idTercero, c.nombrecompleto)
                state['processed'] += len(batch)
                if len(batch) < remaining:
                    stage = 'asesores'
                    offset = 0
                else:
                    offset += len(batch)
            elif stage == 'asesores':
                batch = _iter_queryset(asesores.objects.all(), remaining)
                for a in batch:
                    _upsert_contact('andinasoft.asesores', a.cedula, a.cedula, a.nombre)
                state['processed'] += len(batch)
                if len(batch) < remaining:
                    stage = 'empresas'
                    offset = 0
                else:
                    offset += len(batch)
            elif stage == 'empresas':
                batch = _iter_queryset(empresas.objects.all(), remaining)
                for e in batch:
                    _upsert_contact('andinasoft.empresas', e.Nit, e.Nit, e.nombre)
                state['processed'] += len(batch)
                if len(batch) < remaining:
                    stage = 'partners'
                    offset = 0
                else:
                    offset += len(batch)
            elif stage == 'partners':
                batch = _iter_queryset(Partners.objects.all(), remaining)
                for partner in batch:
                    _upsert_contact(
                        'accounting.partners',
                        partner.idTercero,
                        partner.idTercero,
                        _partner_display_name(partner),
                    )
                state['processed'] += len(batch)
                if len(batch) < remaining:
                    stage = None
                else:
                    offset += len(batch)
            remaining = 0  # we used up the chunk in one stage per request

        state['stage'] = stage or 'done'
        state['offset'] = offset
        if state['processed'] >= state.get('total_local', 0) or stage is None:
            state['status'] = 'done'
            state['stage'] = 'done'
            # Drop big index to keep cache small
            state.pop('by_ident', None)
            logger.info(
                'contact_sync done empresa=%s alegra_total=%s mapped_new=%s mapped_updated=%s unmatched=%s',
                empresa_id,
                state.get('alegra_total'),
                state.get('mapped_new'),
                state.get('mapped_updated'),
                state.get('unmatched_count'),
            )
        try:
            cache.set(key, state, timeout=60 * 30)
        except Exception as exc:
            logger.error(
                'contact_sync cache.set (local) failed empresa=%s processed=%s: %s',
                empresa_id,
                state.get('processed'),
                exc,
                exc_info=True,
            )
            raise
        self._contact_sync_log_state(state, prefix='contact_sync local step')
        return self._contact_sync_state_public(state)

    def _contact_sync_state_public(self, state):
        total_local = int(state.get('total_local') or 0)
        processed = int(state.get('processed') or 0)
        # Backward-compatible fallback: older cached states may lack "phase"
        phase = state.get('phase') or ('alegra' if state.get('stage') == 'alegra' else 'local')
        if phase == 'alegra':
            # Only Alegra loading phase; show percent as unknown but increasing with loaded contacts.
            pct = 0
        else:
            pct = 0 if total_local <= 0 else int(round((processed / total_local) * 100))
        return {
            'status': state.get('status') or 'running',
            'stage': state.get('stage') or 'running',
            'phase': phase,
            'alegra_total': int(state.get('alegra_total') or 0),
            'alegra_loaded': int(state.get('alegra_loaded') or 0),
            'alegra_type': state.get('alegra_type') or None,
            'total_local': total_local,
            'processed': processed,
            'percent': pct,
            'mapped_new': int(state.get('mapped_new') or 0),
            'mapped_updated': int(state.get('mapped_updated') or 0),
            'unmatched_count': int(state.get('unmatched_count') or 0),
            'unmatched': state.get('unmatched') or [],
        }

    def batch_detail(self, batch_id):
        batch = AlegraSyncBatch.objects.select_related('created_by').get(pk=batch_id)
        return self._batch_response(batch, [self._document_summary(doc) for doc in batch.documents.order_by('id')])

    def delete_preview_batches(self, *, empresa_id=None, batch_id=None):
        """
        Elimina lotes en vista previa (o procesamiento abandonado) que no tengan
        documentos ya enviados o fallidos en Alegra. Los inválidos u omitidos sí
        se pueden borrar porque no hubo envío real.
        """
        non_deletable_doc_statuses = (
            AlegraDocument.STATUS_SENT,
            AlegraDocument.STATUS_FAILED,
        )
        qs = AlegraSyncBatch.objects.filter(
            status__in=(AlegraSyncBatch.STATUS_PREVIEW, AlegraSyncBatch.STATUS_PROCESSING),
        )
        if empresa_id:
            qs = qs.filter(empresa_id=empresa_id)
        if batch_id:
            qs = qs.filter(pk=int(batch_id))

        deleted_ids = []
        skipped_ids = []
        for batch in qs.prefetch_related('documents'):
            docs = list(batch.documents.all())
            if not docs:
                deleted_ids.append(batch.pk)
                continue
            statuses = {doc.status for doc in docs}
            if statuses.intersection(non_deletable_doc_statuses):
                skipped_ids.append(batch.pk)
                continue
            deleted_ids.append(batch.pk)

        if deleted_ids:
            AlegraSyncBatch.objects.filter(pk__in=deleted_ids).delete()

        return {
            'deleted': len(deleted_ids),
            'ids': deleted_ids,
            'skipped': len(skipped_ids),
            'skipped_ids': skipped_ids,
        }

    def bulk_create_missing_contacts(self, *, batch_id):
        """
        For a given batch, find invalid documents failing due to missing contact mappings,
        validate existence in Alegra by identification, and create missing contacts in bulk.
        Then create AlegraMapping(CONTACT) records.
        """
        batch = AlegraSyncBatch.objects.get(pk=batch_id)
        empresa = batch.empresa
        client = AlegraMCPClient(empresa)

        missing = {}
        contact_error_docs = batch.documents.filter(
            status__in=(AlegraDocument.STATUS_INVALID, AlegraDocument.STATUS_FAILED),
        ).values('error', 'source_model', 'source_pk', 'local_key')
        for doc in contact_error_docs:
            for local_model, local_pk in _extract_missing_contact_refs(doc.get('error')):
                missing[(local_model, local_pk)] = True

        candidates = [{'local_model': k[0], 'local_pk': k[1]} for k in missing.keys()]

        created = 0
        mapped = 0
        found_existing = 0
        skipped_already_mapped = 0
        errors = []
        warnings = []

        def _match_by_ident(results, ident):
            target_keys = set(_ident_variants(ident))
            for c in (results or []):
                if not isinstance(c, dict):
                    continue
                raw = c.get('identification') or ''
                if isinstance(raw, dict):
                    raw = raw.get('number') or ''
                keys = set(_ident_variants(raw))
                if target_keys & keys:
                    return c
            return None

        for item in candidates:
            local_model = item['local_model']
            local_pk = item['local_pk']

            resolved_model, ident, name, contact_types = _local_third_party_info(local_model, local_pk)

            # Skip if already mapped
            existing = AlegraMapping.objects.filter(
                empresa=empresa,
                proyecto__isnull=True,
                mapping_type=AlegraMapping.CONTACT,
                local_model=resolved_model,
                local_pk=str(ident),
                local_code='',
                active=True,
            ).first()
            if existing:
                skipped_already_mapped += 1
                continue

            if not ident:
                errors.append({'local_model': local_model, 'local_pk': local_pk, 'error': 'No se pudo obtener identificación local'})
                continue

            try:
                # Validate if already exists in Alegra
                page = client.search_contacts(ident, start=0, limit=30)
                if isinstance(page, dict) and 'data' in page:
                    page = page['data']
                page = page if isinstance(page, list) else []
                match = _match_by_ident(page, ident)
                if match:
                    alegra_id = str(match.get('id'))
                    found_existing += 1
                    if not name:
                        # If local name is missing, we can still create the mapping using Alegra's name.
                        name = (match.get('name') or match.get('fullName') or match.get('businessName') or '').strip()
                else:
                    if not name:
                        # Do not block the whole batch: create a placeholder contact name.
                        name = f'TERCERO {ident}'.strip()
                        warnings.append({'local_model': resolved_model, 'local_pk': ident, 'warning': 'Nombre local vacío; se creó en Alegra con nombre placeholder.'})
                    payload = {
                        'name': name[:255],
                        'identification': str(ident),
                        'type': contact_types,
                    }
                    # Alegra sometimes returns transient error code 905. Retry a few times.
                    last_exc = None
                    created_obj = None
                    for attempt in range(3):
                        try:
                            created_obj = client.create_contact(payload)
                            last_exc = None
                            break
                        except Exception as exc:
                            last_exc = exc
                            msg = str(exc)
                            if 'code' in msg and '905' in msg and attempt < 2:
                                time.sleep(1.0 + attempt)
                                continue
                            break
                    # If it keeps failing with 905, try a minimal payload (some accounts reject identification formats).
                    if last_exc and ('905' in str(last_exc)):
                        try:
                            created_obj = client.create_contact({'name': name[:255], 'type': contact_types})
                            warnings.append({
                                'local_model': resolved_model,
                                'local_pk': ident,
                                'warning': 'Alegra devolvió 905 al crear con identificación; se creó con payload mínimo (sin identificación).',
                            })
                            last_exc = None
                        except Exception as exc2:
                            last_exc = exc2
                    if last_exc:
                        raise last_exc
                    alegra_id = str(created_obj.get('id') or created_obj.get('idContact') or '')
                    if not alegra_id:
                        raise AlegraIntegrationError(f'No se pudo obtener id del contacto creado: {created_obj}')
                    created += 1

                # Ensure alegra_id isn't linked to other local third party in this company
                conflict = AlegraMapping.objects.filter(
                    empresa=empresa,
                    proyecto__isnull=True,
                    mapping_type=AlegraMapping.CONTACT,
                    alegra_id=alegra_id,
                    active=True,
                ).exclude(local_model=resolved_model, local_pk=str(ident)).first()
                if conflict:
                    # If it's the same identification (same pk) but a different local_model, treat it as a non-error:
                    # normalize to the existing mapping model instead of blocking the batch.
                    if str(conflict.local_pk) == str(ident):
                        resolved_model = conflict.local_model
                    else:
                        errors.append({'local_model': local_model, 'local_pk': local_pk, 'error': f'Alegra ID {alegra_id} ya está enlazado a {conflict.local_model} pk={conflict.local_pk}'})
                        continue

                AlegraMapping.objects.update_or_create(
                    empresa=empresa,
                    proyecto=None,
                    mapping_type=AlegraMapping.CONTACT,
                    local_model=resolved_model,
                    local_pk=str(ident),
                    local_code='',
                    defaults={
                        'alegra_id': alegra_id,
                        'description': name[:255],
                        'active': True,
                    },
                )
                _upsert_contact_index_for_mapping(
                    empresa,
                    ident=_contact_index_ident(resolved_model, str(ident)),
                    alegra_id=alegra_id,
                    name=name,
                    contact_types=contact_types,
                )
                mapped += 1
            except Exception as exc:
                errors.append({'local_model': local_model, 'local_pk': local_pk, 'error': str(exc)})

        return {
            'batch_id': batch.pk,
            'empresa': empresa.pk,
            'candidates': len(candidates),
            'created': created,
            'found_existing': found_existing,
            'mapped': mapped,
            'skipped_already_mapped': skipped_already_mapped,
            'errors': errors,
            'warnings': warnings,
        }

    def contacts_missing_in_alegra(self, *, batch_id, max_refs_per_third=5):
        """
        For a given batch, list third-parties referenced by invalid documents due to missing CONTACT mapping
        that still do NOT exist in Alegra (by identification search), without duplicates.
        Returns enough context to tell the user what to create in Alegra first.
        """
        batch = AlegraSyncBatch.objects.get(pk=batch_id)
        empresa = batch.empresa
        client = AlegraMCPClient(empresa)

        # Collect candidates + doc refs
        missing = {}
        contact_error_docs = batch.documents.filter(
            status__in=(AlegraDocument.STATUS_INVALID, AlegraDocument.STATUS_FAILED),
        ).values('error', 'source_model', 'source_pk', 'local_key')
        for doc in contact_error_docs:
            for local_model, local_pk in _extract_missing_contact_refs(doc.get('error')):
                key = (local_model, local_pk)
                entry = missing.setdefault(key, {'local_model': local_model, 'local_pk': local_pk, 'refs': []})
                if len(entry['refs']) < int(max_refs_per_third or 0):
                    entry['refs'].append(
                        {
                            'source_model': doc.get('source_model'),
                            'source_pk': doc.get('source_pk'),
                            'local_key': doc.get('local_key'),
                        }
                    )

        def _match_by_ident(results, ident):
            target_keys = set(_ident_variants(ident))
            for c in (results or []):
                if not isinstance(c, dict):
                    continue
                raw = c.get('identification') or ''
                if isinstance(raw, dict):
                    raw = raw.get('number') or ''
                keys = set(_ident_variants(raw))
                if target_keys & keys:
                    return c
            return None

        out = {}
        for key, info in missing.items():
            local_model, local_pk = info['local_model'], info['local_pk']
            resolved_model, ident, name, _contact_types = _local_third_party_info(local_model, local_pk)
            if not ident:
                continue

            # If already mapped, it's not "missing in Alegra"
            if AlegraMapping.objects.filter(
                empresa=empresa,
                proyecto__isnull=True,
                mapping_type=AlegraMapping.CONTACT,
                local_model=resolved_model,
                local_pk=str(ident),
                local_code='',
                active=True,
            ).exists():
                continue

            try:
                page = client.search_contacts(ident, start=0, limit=30)
                if isinstance(page, dict) and 'data' in page:
                    page = page['data']
                page = page if isinstance(page, list) else []
                if _match_by_ident(page, ident):
                    # It exists in Alegra; user can bulk-create mappings (or link manually).
                    continue
            except Exception:
                # If Alegra search fails, keep it out of this list (avoid false negatives).
                continue

            # Deduplicate by ident
            entry = out.setdefault(
                str(ident),
                {
                    'identification': str(ident),
                    'local_model': resolved_model,
                    'local_pk': str(ident),
                    'name': name or '',
                    'refs': [],
                },
            )
            entry['refs'].extend(info.get('refs') or [])

        # Keep stable ordering
        missing_list = sorted(out.values(), key=lambda x: x.get('identification') or '')
        return {
            'batch_id': batch.pk,
            'empresa': empresa.pk,
            'count': len(missing_list),
            'missing': missing_list,
        }

    def _validate_input(self, empresa_id, document_type, fecha_desde, fecha_hasta, proyecto_id, caja_id=None):
        if document_type not in dict(AlegraSyncBatch.DOCUMENT_TYPES):
            raise AlegraConfigurationError(f'Tipo de documento no soportado: {document_type}')
        desde = parse_date(str(fecha_desde or ''))
        hasta = parse_date(str(fecha_hasta or ''))
        if not desde or not hasta:
            raise AlegraConfigurationError('Las fechas deben enviarse en formato YYYY-MM-DD.')
        if desde > hasta:
            raise AlegraConfigurationError('fecha_desde no puede ser mayor que fecha_hasta.')
        empresa = empresas.objects.get(pk=empresa_id)
        proyecto = None
        if document_type in (AlegraSyncBatch.DOC_RECEIPT, AlegraSyncBatch.DOC_COMMISSION, AlegraSyncBatch.DOC_GTT):
            if not proyecto_id:
                raise AlegraConfigurationError('Este tipo de documento requiere proyecto.')
            proyecto = proyectos.objects.get(pk=proyecto_id)
        elif proyecto_id:
            raise AlegraConfigurationError('Este tipo de documento no usa proyecto.')

        validated_caja_id = None
        if document_type == AlegraSyncBatch.DOC_CAJA:
            if not caja_id:
                raise AlegraConfigurationError('Debe seleccionar la caja efectivo.')
            from andinasoft.models import cuentas_pagos
            cuenta = cuentas_pagos.objects.filter(
                pk=caja_id,
                nit_empresa=empresa,
                activo=True,
                es_caja=True,
            ).first()
            if not cuenta:
                raise AlegraConfigurationError('Caja no encontrada o no activa para esta empresa.')
            validated_caja_id = cuenta.pk
        elif caja_id:
            raise AlegraConfigurationError('caja_id solo aplica al tipo caja efectivo.')

        return empresa, proyecto, desde, hasta, validated_caja_id

    def _caja_tax_catalog(self, empresa):
        """Impuestos Alegra por id. None si no se pudo consultar: no invalida el preview."""
        empresa_id = getattr(empresa, 'pk', empresa)
        cache_key = f'alegra:caja-tax-catalog:{empresa_id}'
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached
        try:
            rows = AlegraMCPClient(empresa)._rest_taxes() or []
        except Exception:
            logger.warning('No se pudo leer GET /taxes para validar impuestos de caja', exc_info=True)
            return None
        catalog = {}
        for row in rows:
            if isinstance(row, dict) and row.get('id') is not None:
                catalog[str(row['id'])] = row
        cache.set(cache_key, catalog, timeout=60 * 10)
        return catalog

    def _build_documents(self, empresa, proyecto, document_type, desde, hasta, caja_id=None, batch=None):
        if document_type == AlegraSyncBatch.DOC_RECEIPT:
            builder = ReceiptPaymentBuilder(empresa, proyecto)
            queryset = Recaudos_general.objects.using(proyecto.pk).filter(fecha__range=(desde, hasta)).order_by('fecha', 'pk')
            results = []
            for receipt in queryset:
                results.extend(self._safe_build(builder, receipt, empresa=empresa, proyecto=proyecto))
            return results

        if document_type == AlegraSyncBatch.DOC_COMMISSION:
            builder = CommissionBuilder(empresa, proyecto)
            commissions = Pagocomision.objects.using(proyecto.pk).raw(
                f'CALL detalle_comisiones_fecha("{desde}","{hasta}")'
            )
            asesor_ids = {str(c.idgestor) for c in commissions if getattr(c, 'idgestor', None)}
            empresa_by_asesor = dict(
                asesores.objects.filter(cedula__in=asesor_ids).values_list(
                    'cedula', 'empresa_contable_id'
                )
            )
            batch_empresa_id = str(getattr(empresa, 'pk', empresa))
            results = []
            for commission in commissions:
                gestor_id = str(getattr(commission, 'idgestor', '') or '')
                asesor_empresa = empresa_by_asesor.get(gestor_id)
                if asesor_empresa is None:
                    asesor_empresa = asesores.EMPRESA_CONTABLE_DEFAULT
                if str(asesor_empresa) != batch_empresa_id:
                    continue
                results.extend(self._safe_build(builder, commission, empresa=empresa, proyecto=proyecto))
            return results

        if document_type == AlegraSyncBatch.DOC_GTT:
            builder = GttBuilder(empresa, proyecto)
            gtt_ids = Gtt.objects.filter(
                proyecto=proyecto.pk,
                estado__iexact='Aprobado',
                fecha_hasta__gte=desde,
                fecha_desde__lte=hasta,
            ).values_list('pk', flat=True)
            detalles = (
                Detalle_gtt.objects.filter(gtt_id__in=gtt_ids, valor__gt=0)
                .select_related('gtt', 'asesor')
                .order_by('gtt__fecha_hasta', 'gtt_id', 'pk')
            )
            results = []
            for detalle in detalles:
                results.extend(self._safe_build(builder, detalle, empresa=empresa, proyecto=proyecto))
            return results

        if document_type == AlegraSyncBatch.DOC_CAJA:
            bill_builder = CajaGastoBillBuilder(
                empresa,
                tax_catalog=self._caja_tax_catalog(empresa),
            )

            gastos_bill_qs = gastos_caja.objects.filter(
                estado__in=gastos_caja.ESTADOS_ELEGIBLES_ALEGRA_BILL,
                forma_pago_id=caja_id,
                forma_pago__nit_empresa=empresa,
                fecha_gasto__range=(desde, hasta),
            ).select_related(
                'reembolso',
                'reembolso__caja',
                'tercero',
                'concepto',
                'forma_pago',
                'cuenta_iva',
                'cuenta_rte',
            ).prefetch_related(
                'lineas',
                'retenciones',
            ).order_by('fecha_gasto', 'pk')

            results = []
            for gasto in gastos_bill_qs:
                results.extend(self._safe_build(bill_builder, gasto, empresa=empresa, proyecto=proyecto))

            # El journal se arma después, con selección explícita de bills enviados.
            return results

        builder = ExpensePaymentBuilder(empresa)
        pagos = list(Pagos.objects.filter(empresa=empresa, fecha_pago__range=(desde, hasta)).select_related('nroradicado', 'cuenta', 'empresa'))
        anticipos = list(Anticipos.objects.filter(empresa=empresa, fecha_pago__range=(desde, hasta)).select_related('tipo_anticipo', 'cuenta', 'empresa'))
        transferencias = list(transferencias_companias.objects.filter(
            Q(empresa_sale=empresa) | Q(empresa_entra=empresa),
            fecha__range=(desde, hasta),
        ).select_related('cuenta_sale', 'cuenta_entra', 'empresa_sale', 'empresa_entra'))
        results = []
        for item in pagos + anticipos + transferencias:
            results.extend(self._safe_build(builder, item, empresa=empresa, proyecto=proyecto))
        return results

    def _sent_documents_for_source(self, empresa, proyecto, source_model, source_pk):
        """Documentos ya enviados a Alegra para esta fuente y empresa (no reconstruir en preview)."""
        qs = AlegraDocument.objects.filter(
            empresa_id=empresa.pk,
            source_model=source_model,
            source_pk=str(source_pk),
            status=AlegraDocument.STATUS_SENT,
        )
        if self._document_source_scoped_by_proyecto(source_model):
            if proyecto:
                qs = qs.filter(proyecto_id=proyecto.pk)
            else:
                qs = qs.filter(proyecto__isnull=True)
        return list(qs.order_by('pk'))

    @staticmethod
    def _document_source_scoped_by_proyecto(source_model):
        """Fuentes por proyecto (recibos/comisiones/GTT). Egresos son a nivel empresa."""
        return source_model in (
            'andinasoft.Recaudos_general',
            'andinasoft.Pagocomision',
            'andinasoft.Detalle_gtt',
        )

    def _safe_build(self, builder, source, *, empresa, proyecto):
        source_model = f'{source.__class__._meta.app_label}.{source.__class__.__name__}'
        source_pk = getattr(source, 'pk', None) or getattr(source, 'id_pago', '')
        sent_docs = self._sent_documents_for_source(empresa, proyecto, source_model, source_pk)
        sent_by_key = {d.local_key: d for d in sent_docs}

        # Pago enviado antes como documento único (expense:pago:{pk}): no reconstruir por tercero.
        if source_model == 'accounting.Pagos' and sent_docs:
            legacy_key = f'expense:pago:{source_pk}'
            legacy_sent = [d for d in sent_docs if d.local_key == legacy_key]
            if legacy_sent:
                return [{'existing_sent': doc} for doc in legacy_sent]

        # Gasto de caja: si ya hay bill sent (cualquier local_key legacy/actual), no recrear.
        if source_model == 'accounting.gastos_caja' and sent_docs:
            return [{'existing_sent': doc} for doc in sent_docs]

        try:
            built = builder.build(source)
            built_list = built if isinstance(built, list) else [built]
            out = []
            for b in built_list:
                existing = sent_by_key.get(b.local_key)
                if existing:
                    out.append({'existing_sent': existing})
                    continue
                # Attach local debugging payload when available (never sent to Alegra).
                try:
                    if hasattr(builder, 'local_payload'):
                        lp = builder.local_payload(source)
                        if isinstance(lp, dict) and lp:
                            b.payload = dict(b.payload)
                            b.payload['__local'] = lp
                except Exception:
                    pass
                out.append({'built': b})
            return out
        except (AlegraBuildError, AlegraConfigurationError, Exception) as exc:
            local_payload = {}
            try:
                if hasattr(builder, 'local_payload'):
                    lp = builder.local_payload(source)
                    if isinstance(lp, dict):
                        local_payload = lp
            except Exception:
                local_payload = {}
            return [{
                'error': str(exc),
                'document_type': 'invalid',
                'source_model': source_model,
                'source_pk': str(source_pk),
                'local_key': f'invalid:{source_model}:{source_pk}',
                'payload': {'__local': local_payload} if local_payload else {},
            }]

    @transaction.atomic
    def _upsert_document(self, batch, empresa, proyecto, *, document_type, source_model, source_pk, local_key, payload, operation, transport, status, error):
        # unique_alegra_document_local_key = (empresa, document_type, local_key) — sin proyecto
        existing = AlegraDocument.objects.filter(
            empresa=empresa,
            document_type=document_type,
            local_key=local_key,
        ).first()
        if existing and existing.status == AlegraDocument.STATUS_SENT:
            existing.batch = batch
            existing.save(update_fields=['batch', 'updated_at'])
            return existing  # preview no debería llegar aquí si _safe_build omitió el build

        doc, _ = AlegraDocument.objects.update_or_create(
            empresa=empresa,
            document_type=document_type,
            local_key=local_key,
            defaults={
                'proyecto': proyecto,
                'batch': batch,
                'source_model': source_model,
                'source_pk': source_pk,
                'payload': payload,
                'alegra_operation': operation,
                'transport': transport,
                'status': status,
                'error': error,
                'created_by': self.user if getattr(self.user, 'is_authenticated', False) else None,
            },
        )
        return doc

    def _send_document(self, client, doc):
        payload = doc.payload or {}
        if isinstance(payload, dict) and any(str(k).startswith('__') for k in payload.keys()):
            payload = {k: v for k, v in payload.items() if not str(k).startswith('__')}
        if doc.alegra_operation == 'incomePayments__createIncomePayment':
            return client.create_income_payment(payload)
        if doc.alegra_operation == 'accounting__createJournal':
            created = client.create_journal(payload)
            # POST /journals no siempre retorna numberTemplate/type. Hacemos GET para confirmar numeración aplicada.
            try:
                if isinstance(created, dict) and created.get('id'):
                    details = client.get_journal(created.get('id'), fields='numberTemplate,type')
                    if isinstance(details, dict):
                        # Keep original response intact; add fetched details under a reserved key.
                        created = dict(created)
                        created['__fetched'] = {'journal': details}
            except Exception as exc:
                if isinstance(created, dict):
                    created = dict(created)
                    created['__fetched'] = {'error': str(exc)}
            return created
        if doc.alegra_operation == 'POST /bills':
            return client.create_bill(payload)
        if doc.alegra_operation == 'POST /payments':
            return client.create_out_payment(payload)
        if isinstance(doc.alegra_operation, str) and doc.alegra_operation.startswith('POST /bank-accounts/') and doc.alegra_operation.endswith('/transfer'):
            # Operation format: POST /bank-accounts/{origin}/transfer
            origin = doc.alegra_operation.split('/bank-accounts/', 1)[1].split('/transfer', 1)[0].strip().strip('/')
            return client.bank_account_transfer(origin, payload)
        raise AlegraConfigurationError(f'Operacion Alegra no soportada: {doc.alegra_operation}')

    def subscribe_webhook(self, *, empresa_id, event, domain_base):
        """
        Crea suscripción en Alegra y persiste la respuesta en AlegraWebhookSubscriptionLog.
        """
        event = (event or '').strip()
        if event not in ALEGRA_WEBHOOK_EVENTS:
            raise AlegraIntegrationError('Evento no permitido o desconocido.')

        raw_domain = (domain_base or '').strip()
        parsed = urlparse(raw_domain if '://' in raw_domain else f'https://{raw_domain}')
        scheme = (parsed.scheme or 'https').lower()
        netloc = (parsed.netloc or '').strip().lower()
        if not netloc:
            raise AlegraIntegrationError(
                'Dominio inválido. Ejemplo: ibex-daring-molly.ngrok-free.app o https://ibex-daring-molly.ngrok-free.app'
            )
        if scheme not in ('http', 'https'):
            raise AlegraIntegrationError('Esquema no válido (solo http/https para interpretar el host).')

        # Alegra POST /webhooks/subscriptions exige URL *sin* "http://" ni "https://" (host + ruta).
        netloc = netloc.rstrip('/')
        # Preferir path-param para evitar pérdida de query params en delivery.
        suffix = ALEGRA_WEBHOOK_BILLS_INGEST_SUFFIX
        if not suffix.startswith('/'):
            suffix = '/' + suffix
        try:
            empresa = empresas.objects.get(pk=empresa_id)
        except empresas.DoesNotExist:
            raise AlegraIntegrationError('Empresa no encontrada.') from None

        if not getattr(empresa, 'alegra_enabled', False):
            raise AlegraIntegrationError('La empresa no tiene Alegra habilitado.')
        if not (getattr(empresa, 'alegra_token', None) or '').strip():
            raise AlegraIntegrationError('La empresa no tiene token de Alegra configurado.')

        # URL robusta: empresa en el path.
        # Mantiene compatibilidad: el endpoint acepta tanto ?empresa=<NIT> como /bills/<NIT>/.
        empresa_path = quote(str(empresa.pk), safe='')
        callback_url_alegra = f'{netloc}{suffix}{empresa_path}/'
        callback_url_https = f'https://{netloc}{suffix}{empresa_path}/'

        client = AlegraMCPClient(empresa)
        existing = self.list_webhook_subscriptions(empresa_id=empresa_id).get('subscriptions') or []
        same_event = [s for s in existing if (s.get('event') or '').strip() == event]
        if same_event:
            exact = [s for s in same_event if (s.get('url') or '').strip().rstrip('/') == callback_url_alegra.rstrip('/')]
            if exact:
                return {
                    'log_id': None,
                    'success': True,
                    'already_subscribed': True,
                    'status_code': 200,
                    'callback_url': callback_url_alegra,
                    'callback_url_https': callback_url_https,
                    'response': {
                        'message': 'Ya existe esta suscripción en Alegra.',
                        'subscription': exact[0],
                    },
                }
            urls = ', '.join(f"{s.get('id')}: {s.get('url')}" for s in same_event)
            raise AlegraIntegrationError(
                f'Ya hay {len(same_event)} webhook(s) activo(s) para "{event}" en esta empresa. '
                f'Elimínalos en la tabla «Suscripciones activas» antes de crear otro (evita radicados duplicados). '
                f'Actuales: {urls}'
            )

        status, payload = client.post_webhooks_subscription(event, callback_url_alegra)
        if not isinstance(payload, dict):
            payload = {'raw': str(payload)}

        success = 200 <= int(status or 0) < 300
        if isinstance(payload, dict) and payload.get('error'):
            success = False

        log = AlegraWebhookSubscriptionLog.objects.create(
            empresa=empresa,
            event=event,
            callback_url=callback_url_alegra,
            request_json={'event': event, 'url': callback_url_alegra},
            response_status=status,
            response_json=payload,
            success=success,
            created_by=self.user if getattr(self.user, 'is_authenticated', False) else None,
        )
        return {
            'log_id': log.pk,
            'success': success,
            'status_code': status,
            'callback_url': callback_url_alegra,
            'callback_url_https': callback_url_https,
            'response': payload,
        }

    def list_webhook_subscriptions(self, *, empresa_id):
        """
        Lista suscripciones activas en Alegra para la empresa (fuente de verdad).
        """
        empresa = empresas.objects.get(pk=str(empresa_id).strip())
        client = AlegraMCPClient(empresa)
        payload = client.list_webhooks_subscriptions()
        # Alegra puede devolver:
        # - lista: [...]
        # - wrapper: {"data":[...]} o {"subscriptions":[...]}
        if isinstance(payload, dict):
            if 'subscriptions' in payload:
                payload = payload.get('subscriptions')
            elif 'data' in payload:
                payload = payload.get('data')
        subs = payload if isinstance(payload, list) else []
        # Normaliza shape para UI
        out = []
        for s in subs:
            if not isinstance(s, dict):
                continue
            out.append(
                {
                    'id': str(s.get('id') or ''),
                    'event': str(s.get('event') or ''),
                    'url': str(s.get('url') or ''),
                }
            )
        return {'empresa': str(empresa.pk), 'subscriptions': out}

    def delete_webhook_subscription(self, *, empresa_id, subscription_id):
        """
        Elimina una suscripción de webhook en Alegra por id.
        """
        empresa = empresas.objects.get(pk=str(empresa_id).strip())
        client = AlegraMCPClient(empresa)
        resp = client.delete_webhooks_subscription(subscription_id)
        return {'empresa': str(empresa.pk), 'deleted_id': str(subscription_id), 'response': resp}

    def review_caja_bill_duplicates(self, *, document_id):
        """
        Lista posibles duplicados en Alegra: marker [caja-gasto:N] y/o misma
        fecha + tercero + valor. Aplica a enviados y no enviados.
        Si el gasto no está enviado, el usuario puede asociar un candidato libre.
        """
        try:
            doc = AlegraDocument.objects.select_related('empresa').get(pk=int(document_id))
        except (TypeError, ValueError, AlegraDocument.DoesNotExist) as exc:
            raise AlegraIntegrationError('Documento no encontrado.') from exc

        if doc.document_type != 'caja_bill':
            raise AlegraIntegrationError('Solo aplica a documentos de gasto de caja.')

        gasto_pk = caja_gasto_pk_from_doc(doc)
        if not gasto_pk:
            raise AlegraIntegrationError('No se pudo determinar el gasto de caja del documento.')

        is_sent = doc.status == AlegraDocument.STATUS_SENT
        keep_alegra_id = str(doc.alegra_id or '').strip() if is_sent else ''
        can_associate = not is_sent
        criteria = bill_criteria_from_payload(doc.payload if isinstance(doc.payload, dict) else {})
        locked = journal_locked_caja_bill_ids(doc.empresa)
        client = AlegraMCPClient(doc.empresa)

        # Si el payload local no trae fecha/tercero/valor, usar el keep en Alegra (solo enviado).
        if (
            keep_alegra_id
            and (
                not criteria.get('provider_id')
                or not criteria.get('date')
                or criteria.get('amount') is None
            )
        ):
            try:
                keep_bill = client.get_bill(keep_alegra_id)
            except Exception:
                keep_bill = None
            if isinstance(keep_bill, dict):
                from_keep = criteria_from_alegra_bill(keep_bill)
                for key in ('date', 'provider_id', 'amount'):
                    if not criteria.get(key) and from_keep.get(key) not in (None, ''):
                        criteria[key] = from_keep[key]

        collected = collect_caja_bills_for_review(
            client,
            gasto_pk=gasto_pk,
            criteria=criteria,
            keep_alegra_id=keep_alegra_id,
        )
        owners = caja_bill_owners_by_alegra_ids(
            doc.empresa,
            collected.keys(),
            exclude_doc_pk=doc.pk,
        )

        # Hermanos locales del mismo gasto (p. ej. caja:bill:None:N vs caja:bill:200:N).
        for sib in list_sent_caja_bill_docs_for_gasto(
            doc.empresa, gasto_pk, exclude_doc_pk=doc.pk,
        ):
            aid = str(sib.alegra_id or '').strip()
            if not aid:
                continue
            owners[aid] = {
                'document_id': sib.pk,
                'gasto_id': gasto_pk,
                'local_key': sib.local_key,
                'batch_id': getattr(sib, 'batch_id', None),
            }
            if aid in collected:
                if collected[aid].get('match_kind') != 'marker':
                    collected[aid]['match_kind'] = 'same_gasto'
                continue
            try:
                bill = client.get_bill(aid)
            except Exception:
                bill = None
            if not isinstance(bill, dict):
                bill = {'id': aid}
            collected[aid] = {'bill': bill, 'match_kind': 'same_gasto'}

        bills = [
            summarize_caja_bill_for_review(
                item['bill'],
                criteria=criteria,
                keep_alegra_id=keep_alegra_id,
                locked_ids=locked,
                match_kind=item.get('match_kind') or 'soft',
                owner=owners.get(bid),
                current_gasto_pk=gasto_pk,
            )
            for bid, item in collected.items()
        ]
        # can_associate solo si el doc local aún no está enviado.
        if not can_associate:
            for row in bills:
                row['can_associate'] = False
        bills.sort(key=lambda b: (
            0 if b.get('is_keep') else 1,
            0 if b.get('same_gasto_duplicate') else 1,
            b.get('id') or '',
        ))

        remote_ids = {b['id'] for b in bills if b.get('id')}
        soft_count = sum(1 for b in bills if b.get('match_kind') == 'soft')
        marker_count = sum(1 for b in bills if b.get('match_kind') == 'marker')
        same_gasto_count = sum(1 for b in bills if b.get('same_gasto_duplicate'))
        none_key_count = sum(1 for b in bills if b.get('legacy_none_key'))
        has_duplicates = (
            len(remote_ids) > 1
            or bool(keep_alegra_id and remote_ids - {keep_alegra_id})
            or same_gasto_count > 0
        )
        associable = [b for b in bills if b.get('can_associate')]
        current_key_kind = caja_bill_key_kind(doc.local_key)

        if can_associate:
            if associable:
                message = (
                    f'Se encontraron {len(associable)} documento(s) en Alegra '
                    'que puedes asociar a este gasto (misma fecha/tercero/valor o marca). '
                    'También puedes eliminar posibles duplicados libres.'
                )
            elif remote_ids:
                message = (
                    'Hay documentos en Alegra, pero ya están asociados a otro gasto '
                    'o a un asiento; no se pueden asociar aquí.'
                )
            else:
                message = (
                    'No se encontraron documentos en Alegra por marca ni por '
                    'fecha/tercero/valor. Revisa que el gasto tenga proveedor, fecha y valor.'
                )
        elif same_gasto_count:
            none_hint = (
                f'; {none_key_count} con clave None (enviado sin reembolso).'
                if none_key_count else ''
            )
            message = (
                f'Hay {same_gasto_count} envío(s) del mismo gasto {gasto_pk} '
                f'con otra local_key (p. ej. None vs reembolso).{none_hint} '
                'Eso sí es duplicado real: conserva uno y elimina el otro.'
            )
        elif has_duplicates:
            parts = []
            if marker_count > 1:
                parts.append(f'{marker_count} con marca del gasto')
            if soft_count:
                parts.append(f'{soft_count} por misma fecha, tercero y valor')
            message = (
                'Posibles duplicados en Alegra'
                + (f' ({"; ".join(parts)})' if parts else '')
                + '. Elige cuáles eliminar; se conserva el enviado desde Andinasoft.'
            )
        elif remote_ids:
            message = 'Solo hay un documento en Alegra para este gasto.'
        else:
            message = (
                'No se encontraron documentos en Alegra por marca ni por '
                'fecha/tercero/valor. Revisa que el gasto tenga proveedor, fecha y valor.'
            )

        return {
            'document_id': doc.pk,
            'gasto_id': gasto_pk,
            'local_key': doc.local_key,
            'local_key_kind': current_key_kind,
            'doc_status': doc.status,
            'can_associate': can_associate,
            'keep_alegra_id': keep_alegra_id,
            'same_gasto_duplicates': same_gasto_count,
            'criteria': {
                'date': criteria.get('date') or '',
                'provider_id': criteria.get('provider_id') or '',
                'amount': float(criteria['amount']) if criteria.get('amount') is not None else None,
            },
            'bills': bills,
            'journal_locked_ids': sorted(locked),
            'has_duplicates': has_duplicates,
            'message': message,
        }

    def associate_caja_bill_from_review(self, *, document_id, alegra_id):
        """
        Asocia un bill Alegra libre a un gasto de caja aún no enviado.
        Rechaza si el id ya está en un caja_bill sent de la misma empresa.
        """
        try:
            doc = AlegraDocument.objects.select_related('empresa').get(pk=int(document_id))
        except (TypeError, ValueError, AlegraDocument.DoesNotExist) as exc:
            raise AlegraIntegrationError('Documento no encontrado.') from exc

        if doc.document_type != 'caja_bill':
            raise AlegraIntegrationError('Solo aplica a documentos de gasto de caja.')
        if doc.status == AlegraDocument.STATUS_SENT and str(doc.alegra_id or '').strip():
            raise AlegraIntegrationError('El gasto ya está enviado/asociado a Alegra.')

        alegra_id = str(alegra_id or '').strip()
        if not alegra_id:
            raise AlegraIntegrationError('Debes indicar el id Alegra a asociar.')

        gasto_pk = caja_gasto_pk_from_doc(doc)
        if not gasto_pk:
            raise AlegraIntegrationError('No se pudo determinar el gasto de caja del documento.')

        owners = caja_bill_owners_by_alegra_ids(
            doc.empresa, [alegra_id], exclude_doc_pk=doc.pk,
        )
        if alegra_id in owners:
            other = owners[alegra_id]
            raise AlegraIntegrationError(
                f'El id {alegra_id} ya está asociado al gasto de caja '
                f'{other.get("gasto_id") or "?"} (doc {other.get("document_id")}).'
            )

        locked = journal_locked_caja_bill_ids(doc.empresa)
        if alegra_id in locked:
            raise AlegraIntegrationError(
                'Ese documento está vinculado a un asiento de caja ya enviado.'
            )

        client = AlegraMCPClient(doc.empresa)
        criteria = bill_criteria_from_payload(doc.payload if isinstance(doc.payload, dict) else {})
        collected = collect_caja_bills_for_review(
            client,
            gasto_pk=gasto_pk,
            criteria=criteria,
            keep_alegra_id='',
        )
        if alegra_id not in collected:
            raise AlegraIntegrationError(
                'El documento no coincide con este gasto (marca ni fecha/tercero/valor).'
            )

        bill = collected[alegra_id]['bill']
        try:
            full = client.get_bill(alegra_id)
        except Exception:
            full = None
        if isinstance(full, dict):
            bill = full

        if not mark_document_from_bill(
            doc, bill, reason='caja_bill_associated_from_review',
        ):
            raise AlegraIntegrationError(
                'No se pudo asociar: el id ya está ligado a otro gasto de caja.'
            )

        self._capture_caja_bill_cxp(client, doc)
        return {
            'document_id': doc.pk,
            'gasto_id': gasto_pk,
            'alegra_id': str(doc.alegra_id or ''),
            'status': doc.status,
            'message': 'Gasto asociado al documento de Alegra.',
            'document': self._document_summary(doc),
        }

    def delete_caja_bill_duplicates(
        self, *, document_id, keep_alegra_id, delete_ids, confirm=False,
    ):
        """
        Elimina en Alegra bills elegidos por el usuario (marker o soft-match),
        nunca el keep local, ids en journal sent, ni ids asociados a otro gasto.
        """
        if not confirm:
            raise AlegraIntegrationError('Debes confirmar la eliminación.')

        try:
            doc = AlegraDocument.objects.select_related('empresa').get(pk=int(document_id))
        except (TypeError, ValueError, AlegraDocument.DoesNotExist) as exc:
            raise AlegraIntegrationError('Documento no encontrado.') from exc

        if doc.document_type != 'caja_bill':
            raise AlegraIntegrationError('Solo aplica a documentos de gasto de caja.')

        keep = str(keep_alegra_id or '').strip()
        local_keep = str(doc.alegra_id or '').strip()
        is_sent = doc.status == AlegraDocument.STATUS_SENT
        if is_sent:
            if local_keep and keep and keep != local_keep:
                raise AlegraIntegrationError(
                    'El documento a conservar no coincide con el enviado desde Andinasoft.'
                )
            if not keep and local_keep:
                keep = local_keep
        elif not keep and local_keep:
            keep = local_keep

        raw_ids = delete_ids if isinstance(delete_ids, (list, tuple)) else []
        to_delete = []
        for raw in raw_ids:
            bid = str(raw or '').strip()
            if bid and bid not in to_delete:
                to_delete.append(bid)

        if not to_delete:
            raise AlegraIntegrationError('No hay documentos seleccionados para eliminar.')
        if keep and keep in to_delete:
            raise AlegraIntegrationError('No se puede eliminar el documento que se conserva.')

        gasto_pk = caja_gasto_pk_from_doc(doc)
        if not gasto_pk:
            raise AlegraIntegrationError('No se pudo determinar el gasto de caja del documento.')

        client = AlegraMCPClient(doc.empresa)
        criteria = bill_criteria_from_payload(doc.payload if isinstance(doc.payload, dict) else {})
        if (
            keep
            and (
                not criteria.get('provider_id')
                or not criteria.get('date')
                or criteria.get('amount') is None
            )
        ):
            try:
                keep_bill = client.get_bill(keep)
            except Exception:
                keep_bill = None
            if isinstance(keep_bill, dict):
                from_keep = criteria_from_alegra_bill(keep_bill)
                for key in ('date', 'provider_id', 'amount'):
                    if not criteria.get(key) and from_keep.get(key) not in (None, ''):
                        criteria[key] = from_keep[key]

        # Revalidar: marker O soft-match (fecha/tercero/valor).
        collected = collect_caja_bills_for_review(
            client,
            gasto_pk=gasto_pk,
            criteria=criteria,
            keep_alegra_id=keep,
        )
        allowed = set(collected.keys())
        locked = journal_locked_caja_bill_ids(doc.empresa)
        owners = caja_bill_owners_by_alegra_ids(
            doc.empresa, to_delete, exclude_doc_pk=doc.pk,
        )

        from alegra_integration.webhook_bills import _handle_delete_bill, composite_alegra_bill_id

        results = []
        for bid in to_delete:
            if bid not in allowed:
                results.append({
                    'id': bid,
                    'ok': False,
                    'error': 'No coincide con este gasto (marca ni fecha/tercero/valor).',
                })
                continue
            if bid in locked:
                results.append({
                    'id': bid,
                    'ok': False,
                    'error': 'Está vinculado a un asiento de caja ya enviado.',
                })
                continue
            if keep and bid == keep:
                results.append({'id': bid, 'ok': False, 'error': 'Es el documento a conservar.'})
                continue
            owner = owners.get(bid)
            if owner:
                other_gasto = str(owner.get('gasto_id') or '').strip()
                # Cualquier dueño sent distinto (o sin gasto_id resoluble) bloquea borrado.
                if other_gasto != str(gasto_pk):
                    results.append({
                        'id': bid,
                        'ok': False,
                        'error': (
                            f'Ya está asociado a otro gasto de caja '
                            f'({other_gasto or "?"}); no se elimina.'
                        ),
                    })
                    continue
            try:
                client.delete_bill(bid)
                fac_result = _handle_delete_bill(
                    composite_alegra_bill_id(doc.empresa_id, bid)
                )
                results.append({
                    'id': bid,
                    'ok': True,
                    'factura': fac_result,
                })
            except Exception as exc:
                logger.exception('delete caja bill duplicate id=%s', bid)
                results.append({'id': bid, 'ok': False, 'error': str(exc)[:300]})

        ok_count = sum(1 for r in results if r.get('ok'))
        return {
            'document_id': doc.pk,
            'gasto_id': gasto_pk,
            'keep_alegra_id': keep,
            'deleted': ok_count,
            'results': results,
        }

    _EXPENSE_PAYMENT_BILL_EDITABLE = (
        AlegraDocument.STATUS_VALID,
        AlegraDocument.STATUS_FAILED,
        AlegraDocument.STATUS_INVALID,
    )

    def _expense_payment_context(self, document_id):
        """Documento expense_payment + pago + factura. Solo no enviados."""
        try:
            doc = AlegraDocument.objects.select_related('empresa').get(pk=int(document_id))
        except (TypeError, ValueError, AlegraDocument.DoesNotExist) as exc:
            raise AlegraIntegrationError('Documento no encontrado.') from exc

        if doc.document_type != 'expense_payment':
            raise AlegraIntegrationError('Solo aplica a pagos de egreso (expense_payment).')
        if doc.status not in self._EXPENSE_PAYMENT_BILL_EDITABLE:
            raise AlegraIntegrationError(
                'Solo se puede revisar o corregir pagos en estado válido, fallido o inválido.'
            )
        if str(doc.source_model or '') != 'accounting.Pagos':
            raise AlegraIntegrationError('El documento no proviene de un pago local.')

        try:
            pago = Pagos.objects.select_related('nroradicado', 'nroradicado__empresa', 'cuenta').get(
                pk=int(doc.source_pk),
            )
        except (TypeError, ValueError, Pagos.DoesNotExist) as exc:
            raise AlegraIntegrationError(
                f'No se encontró el pago local {doc.source_pk}.'
            ) from exc

        factura = pago.nroradicado
        if not factura:
            raise AlegraIntegrationError(f'El pago {pago.pk} no tiene radicado asociado.')
        return doc, pago, factura

    @staticmethod
    def _payload_bill_id(payload):
        if not isinstance(payload, dict):
            return ''
        bills = payload.get('bills') or []
        if not isinstance(bills, list) or not bills:
            return ''
        first = bills[0] if isinstance(bills[0], dict) else {}
        return str(first.get('id') or '').strip()

    @staticmethod
    def _mapping_bill_id(empresa, factura_pk):
        row = AlegraMapping.objects.filter(
            empresa_id=str(getattr(empresa, 'pk', empresa) or '').strip(),
            proyecto__isnull=True,
            mapping_type=AlegraMapping.BILL,
            local_model='accounting.Facturas',
            local_pk=str(factura_pk),
            local_code='',
            active=True,
        ).order_by('-updated_at').first()
        return str(row.alegra_id).strip() if row and row.alegra_id else ''

    @staticmethod
    def _factura_bill_owners(empresa, bill_id, *, exclude_factura_pk=None):
        """
        Otros radicados / mapeos que ya apuntan a este bill id numérico.
        Retorna lista de dicts {factura_id, nrofactura, via}.
        """
        bill_id = str(bill_id or '').strip()
        if not bill_id:
            return []
        empresa_pk = str(getattr(empresa, 'pk', empresa) or '').strip()
        composite = f'{empresa_pk}:{bill_id}'
        owners = []
        seen = set()

        fac_qs = Facturas.objects.filter(
            empresa_id=empresa_pk,
            alegra_bill_id=composite,
        )
        if exclude_factura_pk is not None:
            fac_qs = fac_qs.exclude(pk=exclude_factura_pk)
        for fac in fac_qs.only('pk', 'nrofactura')[:20]:
            key = ('factura', fac.pk)
            if key in seen:
                continue
            seen.add(key)
            owners.append({
                'factura_id': fac.pk,
                'nrofactura': (fac.nrofactura or '')[:80],
                'via': 'radicado',
            })

        map_qs = AlegraMapping.objects.filter(
            empresa_id=empresa_pk,
            mapping_type=AlegraMapping.BILL,
            local_model='accounting.Facturas',
            alegra_id=bill_id,
            active=True,
        )
        if exclude_factura_pk is not None:
            map_qs = map_qs.exclude(local_pk=str(exclude_factura_pk))
        for row in map_qs.only('local_pk', 'description')[:20]:
            try:
                fac_pk = int(row.local_pk)
            except (TypeError, ValueError):
                fac_pk = row.local_pk
            if ('factura', fac_pk) in seen:
                continue
            seen.add(('factura', fac_pk))
            owners.append({
                'factura_id': fac_pk,
                'nrofactura': (row.description or '')[:80],
                'via': 'enlace',
            })
        return owners

    @staticmethod
    def _factura_has_sent_expense_payment(empresa, factura_pk):
        """True si algún pago del radicado ya fue enviado a Alegra."""
        empresa_pk = str(getattr(empresa, 'pk', empresa) or '').strip()
        pagos = Pagos.objects.filter(nroradicado_id=factura_pk).only('pk', 'alegra_payment_id')
        pago_pks = []
        for p in pagos:
            pago_pks.append(str(p.pk))
            if str(getattr(p, 'alegra_payment_id', None) or '').strip():
                return True
        if not pago_pks:
            return False
        return AlegraDocument.objects.filter(
            empresa_id=empresa_pk,
            document_type='expense_payment',
            source_model='accounting.Pagos',
            source_pk__in=pago_pks,
            status=AlegraDocument.STATUS_SENT,
        ).exists()

    def _enrich_bill_owners(self, empresa, owners):
        out = []
        for o in owners or []:
            fac_pk = o.get('factura_id')
            sent = self._factura_has_sent_expense_payment(empresa, fac_pk) if fac_pk else True
            row = dict(o)
            row['payment_sent'] = bool(sent)
            row['can_release'] = not sent
            row['can_swap'] = not sent
            out.append(row)
        return out

    @staticmethod
    def _clear_factura_bill_link(empresa, factura):
        empresa_pk = str(getattr(empresa, 'pk', empresa) or '').strip()
        factura.alegra_bill_id = None
        update_fields = ['alegra_bill_id']
        if (getattr(factura, 'alegra_document_type', None) or '') == ALEGRA_DOC_BILL:
            factura.alegra_document_type = ''
            update_fields.append('alegra_document_type')
        factura.save(update_fields=update_fields)
        deactivate_alegra_bill_mapping(empresa_pk, factura.pk)

    @staticmethod
    def _set_factura_bill_link(empresa, factura, bill_id):
        empresa_pk = str(getattr(empresa, 'pk', empresa) or '').strip()
        bill_id = str(bill_id or '').strip()
        factura.alegra_bill_id = f'{empresa_pk}:{bill_id}'
        factura.alegra_document_type = ALEGRA_DOC_BILL
        factura.save(update_fields=['alegra_bill_id', 'alegra_document_type'])
        sync_alegra_bill_mapping(empresa, factura, bill_id)

    def _rebuild_open_expense_docs_for_factura(self, empresa, factura, *, prefer_doc=None):
        """
        Regenera payloads de expense_payment no enviados ligados a pagos del radicado.
        Retorna el resumen del prefer_doc si se actualizó.
        """
        pago_pks = [
            str(pk) for pk in Pagos.objects.filter(nroradicado_id=factura.pk).values_list('pk', flat=True)
        ]
        if not pago_pks:
            return None
        docs = list(
            AlegraDocument.objects.filter(
                empresa_id=str(getattr(empresa, 'pk', empresa) or '').strip(),
                document_type='expense_payment',
                source_model='accounting.Pagos',
                source_pk__in=pago_pks,
                status__in=self._EXPENSE_PAYMENT_BILL_EDITABLE,
            )
        )
        if prefer_doc and prefer_doc.pk not in {d.pk for d in docs}:
            docs.append(prefer_doc)

        preferred_summary = None
        builder = ExpensePaymentBuilder(empresa)
        for doc in docs:
            try:
                pago = Pagos.objects.select_related('nroradicado', 'cuenta').get(pk=int(doc.source_pk))
            except (TypeError, ValueError, Pagos.DoesNotExist):
                continue
            try:
                built = builder.build(pago)
            except AlegraBuildError as exc:
                doc.status = AlegraDocument.STATUS_INVALID
                doc.error = str(exc)[:500]
                doc.save(update_fields=['status', 'error', 'updated_at'])
                continue
            built_list = built if isinstance(built, list) else [built]
            match = next((b for b in built_list if b.local_key == doc.local_key), None)
            if match is None and len(built_list) == 1:
                match = built_list[0]
            if match is None:
                continue
            doc.payload = match.payload
            doc.alegra_operation = match.operation or doc.alegra_operation
            doc.transport = match.transport or doc.transport
            doc.status = AlegraDocument.STATUS_VALID
            doc.error = ''
            doc.save(update_fields=[
                'payload', 'alegra_operation', 'transport', 'status', 'error', 'updated_at',
            ])
            if prefer_doc and doc.pk == prefer_doc.pk:
                preferred_summary = self._document_summary(doc)
        return preferred_summary

    @staticmethod
    def _summarize_alegra_bill(bill_id, bill=None, *, error=None, owners=None):
        bill_id = str(bill_id or '').strip()
        owners = owners or []
        can_release = bool(owners) and all(o.get('can_release') for o in owners)
        can_swap = bool(owners) and all(o.get('can_swap') for o in owners)
        row = {
            'id': bill_id,
            'exists_in_alegra': False,
            'error': (error or '')[:300] if error else '',
            'fecha': '',
            'proveedor': '',
            'nit_proveedor': '',
            'numero': '',
            'estado': '',
            'observaciones': '',
            'saldo': None,
            'total': None,
            'owners': owners,
            'used_by_other': bool(owners),
            'can_release': can_release,
            'can_swap': can_swap,
        }
        if not isinstance(bill, dict):
            return row
        client = bill.get('client') or bill.get('provider') or {}
        if not isinstance(client, dict):
            client = {}
        nt = bill.get('numberTemplate') or {}
        if not isinstance(nt, dict):
            nt = {}
        number = nt.get('number')
        total = bill.get('total')
        saldo = bill_saldo_por_pagar(bill)
        row.update({
            'exists_in_alegra': True,
            'fecha': str(bill.get('date') or '')[:10],
            'proveedor': (client.get('name') or '')[:120],
            'nit_proveedor': (client.get('identification') or '')[:40],
            'numero': str(number).strip() if number is not None else '',
            'estado': str(bill.get('status') or '')[:40],
            'observaciones': (bill.get('observations') or '')[:280],
            'saldo': float(saldo) if saldo is not None else None,
            'total': float(total) if total is not None else None,
        })
        return row

    def _fetch_bill_summary(self, client, empresa, bill_id, *, exclude_factura_pk=None):
        bill_id = str(bill_id or '').strip()
        owners = self._enrich_bill_owners(
            empresa,
            self._factura_bill_owners(
                empresa, bill_id, exclude_factura_pk=exclude_factura_pk,
            ),
        )
        if not bill_id or not re.fullmatch(r'\d+', bill_id):
            return self._summarize_alegra_bill(
                bill_id, error='Id inválido (solo dígitos).', owners=owners,
            )
        try:
            bill = client.get_bill(bill_id)
        except (AlegraClientError, AlegraConfigurationError) as exc:
            return self._summarize_alegra_bill(bill_id, error=str(exc), owners=owners)
        except Exception as exc:
            logger.warning('expense bill review GET /bills/%s failed: %s', bill_id, exc)
            return self._summarize_alegra_bill(bill_id, error=str(exc)[:300], owners=owners)
        if not isinstance(bill, dict):
            return self._summarize_alegra_bill(
                bill_id, error='Respuesta vacía de Alegra.', owners=owners,
            )
        return self._summarize_alegra_bill(bill_id, bill=bill, owners=owners)

    def review_expense_payment_bill(self, *, document_id, bill_id=None):
        """
        Compara id del payload / mapeo / radicado y consulta GET /bills/{id}.
        bill_id opcional: id extra a consultar (campo del modal).
        """
        doc, pago, factura = self._expense_payment_context(document_id)
        empresa = doc.empresa
        payload_id = self._payload_bill_id(doc.payload)
        mapping_id = self._mapping_bill_id(empresa, factura.pk)
        _, factura_id = parse_alegra_bill_id_for_api(getattr(factura, 'alegra_bill_id', None))
        factura_id = str(factura_id or '').strip()

        sources = {
            'payload': payload_id,
            'mapping': mapping_id,
            'factura': factura_id,
        }
        ids = []
        for key in ('payload', 'mapping', 'factura'):
            bid = sources[key]
            if bid and bid not in ids:
                ids.append(bid)
        extra = str(bill_id or '').strip()
        if extra and re.fullmatch(r'\d+', extra) and extra not in ids:
            # Id tipado a mano: va primero para que el detalle/conflicto lo prioricen.
            ids.insert(0, extra)
        elif extra and extra not in ids:
            ids.append(extra)

        client = AlegraMCPClient(empresa)
        bills = [
            self._fetch_bill_summary(
                client, empresa, bid, exclude_factura_pk=factura.pk,
            )
            for bid in ids
        ]

        mismatch = len({
            v for v in (payload_id, mapping_id, factura_id) if v
        }) > 1
        if extra and re.fullmatch(r'\d+', extra):
            suggested = extra
        else:
            suggested = factura_id or mapping_id or payload_id or ''
            if mismatch and factura_id and factura_id != payload_id:
                suggested = factura_id

        used_elsewhere = [b for b in bills if b.get('used_by_other')]
        missing = [b for b in bills if b.get('id') and not b.get('exists_in_alegra')]
        conflict_bill = next(
            (b for b in bills if b.get('id') == suggested and b.get('used_by_other')),
            used_elsewhere[0] if used_elsewhere else None,
        )
        can_release = bool(conflict_bill and conflict_bill.get('can_release'))
        can_swap = bool(conflict_bill and conflict_bill.get('can_swap'))

        if mismatch and used_elsewhere:
            message = (
                'Hay IDs cruzados y este id ya está en otro radicado. '
                'Puedes liberarlo o intercambiarlo si ese pago aún no se envió.'
            )
        elif used_elsewhere:
            if can_release or can_swap:
                message = (
                    'Este id ya está en otro radicado. '
                    'Puedes liberarlo o intercambiarlo si ese pago aún no se envió.'
                )
            else:
                message = (
                    'Este id ya está en otro radicado y ese pago ya fue enviado a Alegra. '
                    'No se puede liberar ni intercambiar desde aquí.'
                )
        elif mismatch:
            message = (
                'Hay IDs distintos entre el pago, el enlace y el radicado. '
                'Revisa cuál corresponde en Alegra y aplícalo.'
            )
        elif missing:
            message = 'Uno o más IDs no existen en Alegra. Corrige el id antes de enviar.'
        elif not ids:
            message = 'Este pago no tiene factura de proveedor enlazada. Indica el id y consulta.'
        else:
            message = 'Los IDs coinciden. Puedes consultar de nuevo o aplicar otro id si hace falta.'

        return {
            'document_id': doc.pk,
            'local_key': doc.local_key,
            'doc_status': doc.status,
            'pago_id': pago.pk,
            'factura_id': factura.pk,
            'nrofactura': (factura.nrofactura or '')[:80],
            'alegra_bill_id': (factura.alegra_bill_id or '')[:80],
            'sources': sources,
            'mismatch': mismatch,
            'suggested_bill_id': suggested,
            'bills': bills,
            'can_apply': True,
            'can_release': can_release,
            'can_swap': can_swap,
            'conflict_owner': (conflict_bill or {}).get('owners', [None])[0] if conflict_bill else None,
            'message': message,
        }

    def apply_expense_payment_bill(self, *, document_id, bill_id, conflict_action=None):
        """
        Alinea radicado + AlegraMapping al bill id, regenera payload del documento
        y lo deja en estado válido para reenviar.

        conflict_action:
          - None: falla si el id pertenece a otro radicado
          - 'release': libera el otro (si no tiene pago enviado) y aplica aquí
          - 'swap': intercambia ids con el otro (si no tiene pago enviado) y aplica aquí
        """
        doc, pago, factura = self._expense_payment_context(document_id)
        bill_id = str(bill_id or '').strip()
        if not bill_id or not re.fullmatch(r'\d+', bill_id):
            raise AlegraIntegrationError('Indica un id numérico de factura en Alegra.')

        action = (conflict_action or '').strip().lower() or None
        if action and action not in ('release', 'swap'):
            raise AlegraIntegrationError('Acción de conflicto no válida.')

        owners = self._enrich_bill_owners(
            doc.empresa,
            self._factura_bill_owners(
                doc.empresa, bill_id, exclude_factura_pk=factura.pk,
            ),
        )
        other_factura = None
        if owners:
            if len(owners) > 1:
                raise AlegraIntegrationError(
                    f'El id {bill_id} está en varios radicados. '
                    'Resuelve el enlace manualmente en cada uno.'
                )
            other = owners[0]
            if not action:
                raise AlegraIntegrationError(
                    f'El id {bill_id} ya está asociado al radicado '
                    f'{other.get("factura_id")} ({other.get("nrofactura") or "sin número"}). '
                    'Usa liberar o intercambiar si ese pago aún no se envió.'
                )
            if other.get('payment_sent'):
                raise AlegraIntegrationError(
                    f'El radicado {other.get("factura_id")} ya tiene un pago enviado a Alegra. '
                    'No se puede liberar ni intercambiar ese enlace.'
                )
            try:
                other_factura = Facturas.objects.get(pk=other['factura_id'])
            except Facturas.DoesNotExist as exc:
                raise AlegraIntegrationError(
                    f'No se encontró el radicado {other.get("factura_id")}.'
                ) from exc

        client = AlegraMCPClient(doc.empresa)
        try:
            bill = client.get_bill(bill_id)
        except (AlegraClientError, AlegraConfigurationError) as exc:
            raise AlegraIntegrationError(
                f'No se pudo consultar el id {bill_id} en Alegra: {exc}'
            ) from exc
        if not isinstance(bill, dict) or not str(bill.get('id') or '').strip():
            raise AlegraIntegrationError(f'El id {bill_id} no existe en Alegra.')

        # Id a ceder al otro en un swap: el que este radicado "deja", aunque el
        # campo del radicado ya muestre el mismo id que se quiere aplicar
        # (caso típico: radicado=330, payload/enlace=329 → aplicar 330).
        swap_to_other = None
        if action == 'swap':
            _, factura_bill_id = parse_alegra_bill_id_for_api(
                getattr(factura, 'alegra_bill_id', None),
            )
            factura_bill_id = str(factura_bill_id or '').strip()
            mapping_bill_id = self._mapping_bill_id(doc.empresa, factura.pk)
            payload_bill_id = self._payload_bill_id(doc.payload)
            for candidate in (payload_bill_id, mapping_bill_id, factura_bill_id):
                cand = str(candidate or '').strip()
                if cand and cand != bill_id and re.fullmatch(r'\d+', cand):
                    swap_to_other = cand
                    break
            if not swap_to_other:
                raise AlegraIntegrationError(
                    'No hay un id distinto en este pago/enlace para intercambiar. '
                    'Usa liberar, o indica primero el id correcto en este radicado.'
                )

        with transaction.atomic():
            if other_factura is not None:
                # Liberar unique de alegra_bill_id antes de reasignar.
                self._clear_factura_bill_link(doc.empresa, other_factura)
                self._clear_factura_bill_link(doc.empresa, factura)
                if action == 'swap' and swap_to_other:
                    self._set_factura_bill_link(doc.empresa, other_factura, swap_to_other)
                self._set_factura_bill_link(doc.empresa, factura, bill_id)
            else:
                self._set_factura_bill_link(doc.empresa, factura, bill_id)

        if other_factura is not None:
            self._rebuild_open_expense_docs_for_factura(doc.empresa, other_factura)

        # Refrescar factura/pago por si quedaron stale en memoria
        factura.refresh_from_db()
        summary = self._rebuild_open_expense_docs_for_factura(
            doc.empresa, factura, prefer_doc=doc,
        )
        doc.refresh_from_db()
        if summary is None:
            # Rebuild falló o no tocó este doc: intentar directo
            summary = self._rebuild_open_expense_docs_for_factura(
                doc.empresa, factura, prefer_doc=doc,
            )
            doc.refresh_from_db()

        if doc.status != AlegraDocument.STATUS_VALID or self._payload_bill_id(doc.payload) != bill_id:
            # último intento explícito sobre este doc
            builder = ExpensePaymentBuilder(doc.empresa)
            try:
                built = builder.build(pago)
            except AlegraBuildError as exc:
                raise AlegraIntegrationError(
                    f'Se actualizó el enlace, pero no se pudo armar de nuevo el pago: {exc}'
                ) from exc
            built_list = built if isinstance(built, list) else [built]
            match = next((b for b in built_list if b.local_key == doc.local_key), None)
            if match is None and len(built_list) == 1:
                match = built_list[0]
            if match is None:
                raise AlegraIntegrationError(
                    'Se actualizó el enlace, pero no hay un payload que coincida con este documento.'
                )
            doc.payload = match.payload
            doc.alegra_operation = match.operation or doc.alegra_operation
            doc.transport = match.transport or doc.transport
            doc.status = AlegraDocument.STATUS_VALID
            doc.error = ''
            doc.save(update_fields=[
                'payload', 'alegra_operation', 'transport', 'status', 'error', 'updated_at',
            ])
            summary = self._document_summary(doc)

        if action == 'release':
            msg = (
                f'Se liberó el otro radicado y este pago quedó con id {bill_id}. '
                'Ya puedes enviarlo.'
            )
        elif action == 'swap':
            msg = (
                f'Se intercambiaron los enlaces: este quedó con {bill_id}'
                + (f' y el otro con {swap_to_other}' if swap_to_other else '')
                + '. Ya puedes enviarlo.'
            )
        else:
            msg = 'Enlace actualizado y pago armado de nuevo. Ya puedes enviarlo.'

        return {
            'document_id': doc.pk,
            'factura_id': factura.pk,
            'bill_id': bill_id,
            'status': doc.status,
            'conflict_action': action,
            'other_factura_id': other_factura.pk if other_factura else None,
            'swapped_bill_id': swap_to_other,
            'message': msg,
            'document': summary or self._document_summary(doc),
        }

    def _fetch_bill_cxp_category_id(self, client, *, bill_data, alegra_id):
        """
        CxP del bill: respuesta almacenada, journal embebido, GET /bills/{id}?fields=journal
        o GET /contacts/{provider.id}?fields=accounting (debtToPay).
        """
        data = bill_data if isinstance(bill_data, dict) else {}
        cached = data.get('__cxp_category_id')
        if cached is not None and str(cached).strip():
            return str(cached).strip()

        cxp_id = cxp_category_id_from_bill(data)
        if cxp_id:
            return cxp_id

        merged = dict(data)
        if alegra_id and client is not None:
            try:
                fresh = client.get_bill(alegra_id, fields='journal')
                if isinstance(fresh, dict):
                    merged.update(fresh)
                    cxp_id = cxp_category_id_from_bill(fresh)
                    if cxp_id:
                        return cxp_id
            except AlegraIntegrationError:
                pass

        if client is not None:
            provider_id = (merged.get('provider') or {}).get('id')
            if provider_id is not None and str(provider_id).strip():
                try:
                    contact = client.get_contact(provider_id, fields='accounting')
                    cxp_id = cxp_category_id_from_contact(contact)
                    if cxp_id:
                        return cxp_id
                except AlegraIntegrationError:
                    pass

        return ''

    def _capture_caja_bill_cxp(self, client, doc):
        """Persiste __cxp_category_id en la respuesta del bill para el journal de caja."""
        bill_data = doc.response if isinstance(doc.response, dict) else {}
        cxp_id = self._fetch_bill_cxp_category_id(
            client, bill_data=bill_data, alegra_id=doc.alegra_id,
        )
        if not cxp_id:
            return
        response = dict(bill_data)
        response['__cxp_category_id'] = cxp_id
        doc.response = response
        doc.save(update_fields=['response', 'updated_at'])

    @staticmethod
    def _caja_journal_local_key(batch_id, part=None):
        if part is None:
            return f'caja:journal:batch:{batch_id}'
        return f'caja:journal:batch:{batch_id}:part:{part}'

    @staticmethod
    def _caja_pending_bills_from_gastos(gastos):
        pending = []
        for gasto in sorted(gastos, key=lambda g: (g.fecha_gasto, g.pk)):
            pending.append({
                'gasto_id': gasto.pk,
                'reembolso_id': gasto.reembolso_id,
                'local_key': caja_bill_local_key(gasto.pk),
            })
        return pending

    def _find_sent_caja_bill_doc(self, empresa, *, local_key=None, gasto_id=None, batch=None):
        """Resuelve bill sent por local_key (actual/legacy) o por gasto_id."""
        local_key = str(local_key or '').strip()
        gasto_id = str(gasto_id or '').strip()
        if batch is not None and local_key:
            bill_doc = AlegraDocument.objects.filter(
                batch=batch,
                document_type='caja_bill',
                local_key=local_key,
                status=AlegraDocument.STATUS_SENT,
            ).first()
            if bill_doc and bill_doc.alegra_id:
                return bill_doc
        if local_key:
            bill_doc = AlegraDocument.objects.filter(
                empresa=empresa,
                document_type='caja_bill',
                local_key=local_key,
                status=AlegraDocument.STATUS_SENT,
            ).first()
            if bill_doc and bill_doc.alegra_id:
                return bill_doc
        if gasto_id:
            return find_sent_caja_bill_for_gasto(empresa, gasto_id)
        if local_key.startswith('caja:bill:'):
            parts = local_key.split(':')
            if parts and parts[-1].isdigit():
                return find_sent_caja_bill_for_gasto(empresa, parts[-1])
        return None

    def _count_sent_caja_bills(self, empresa, batch, pending_bills):
        ready = 0
        for ref in pending_bills or []:
            bill_doc = self._find_sent_caja_bill_doc(
                empresa,
                local_key=ref.get('local_key'),
                gasto_id=ref.get('gasto_id'),
                batch=batch,
            )
            if bill_doc and bill_doc.alegra_id:
                ready += 1
        return ready

    def _caja_journaled_bills_index(self, empresa, *, caja_id=None):
        """
        Bills ya cerrados en un journal enviado.
        Returns {local_key: journal_ref, ...} and {alegra_bill_id: journal_ref, ...}.
        """
        by_local_key = {}
        by_alegra_id = {}
        qs = AlegraDocument.objects.filter(
            empresa=empresa,
            document_type='caja_journal',
            status=AlegraDocument.STATUS_SENT,
        ).order_by('id')
        for journal in qs:
            payload = journal.payload if isinstance(journal.payload, dict) else {}
            local = payload.get('__local') if isinstance(payload.get('__local'), dict) else {}
            if caja_id is not None and local.get('caja_id') not in (None, '', caja_id, str(caja_id)):
                try:
                    if int(local.get('caja_id')) != int(caja_id):
                        continue
                except (TypeError, ValueError):
                    continue
            journal_ref = (
                (payload.get('reference') or '').strip()
                or journal.local_key
                or f'journal:{journal.pk}'
            )
            pending = local.get('pending_bills') or []
            found_any = False
            for ref in pending:
                local_key = (ref.get('local_key') or '').strip()
                if local_key and local_key not in by_local_key:
                    by_local_key[local_key] = journal_ref
                    found_any = True
                bill_id = ref.get('alegra_bill_id')
                if bill_id is not None and str(bill_id).strip():
                    by_alegra_id[str(bill_id).strip()] = journal_ref
                    found_any = True
            if found_any:
                continue
            for entry in payload.get('entries') or []:
                if not isinstance(entry, dict):
                    continue
                assoc = entry.get('associatedDocument') or {}
                if (assoc.get('resourceType') or '') != 'bill':
                    continue
                resource = assoc.get('idResource')
                if resource is None or str(resource).strip() in ('', '0'):
                    continue
                by_alegra_id[str(resource).strip()] = journal_ref
        return by_local_key, by_alegra_id

    def _next_caja_journal_part(self, batch):
        prefix = f'caja:journal:batch:{batch.pk}:part:'
        legacy = f'caja:journal:batch:{batch.pk}'
        existing = list(
            batch.documents.filter(document_type='caja_journal').values_list('local_key', flat=True)
        )
        max_part = 0
        for key in existing:
            key = str(key or '')
            if key.startswith(prefix):
                suffix = key[len(prefix):]
                try:
                    max_part = max(max_part, int(suffix))
                except (TypeError, ValueError):
                    continue
            elif key == legacy:
                max_part = max(max_part, 1)
        return max_part + 1

    def _discard_caja_journal_drafts(self, batch):
        """Invalida borradores de journal no enviados del lote (pending/valid/failed)."""
        drafts = batch.documents.filter(
            document_type='caja_journal',
            status__in=(
                AlegraDocument.STATUS_PENDING,
                AlegraDocument.STATUS_VALID,
                AlegraDocument.STATUS_FAILED,
            ),
        )
        for doc in drafts:
            doc.status = AlegraDocument.STATUS_INVALID
            doc.error = 'Reemplazado por una nueva selección de bills para el journal.'
            doc.save(update_fields=['status', 'error', 'updated_at'])

    def list_caja_journal_bills(self, batch_id):
        batch = AlegraSyncBatch.objects.select_related('empresa').get(pk=batch_id)
        if batch.document_type != AlegraSyncBatch.DOC_CAJA:
            raise AlegraConfigurationError('Este lote no es de tipo caja efectivo.')

        caja_id = (batch.summary or {}).get('caja_id') if isinstance(batch.summary, dict) else None
        by_local_key, by_alegra_id = self._caja_journaled_bills_index(
            batch.empresa, caja_id=caja_id,
        )

        bill_docs = list(
            batch.documents.filter(
                document_type='caja_bill',
                status=AlegraDocument.STATUS_SENT,
            ).exclude(alegra_id__isnull=True).exclude(alegra_id='').order_by('id')
        )
        gasto_ids = []
        for doc in bill_docs:
            try:
                gasto_ids.append(int(str(doc.source_pk)))
            except (TypeError, ValueError):
                continue
        gastos = {
            g.pk: g
            for g in gastos_caja.objects.filter(pk__in=gasto_ids).select_related('tercero')
        }

        rows = []
        available = 0
        used_count = 0
        for doc in bill_docs:
            try:
                gasto_id = int(str(doc.source_pk))
            except (TypeError, ValueError):
                gasto_id = None
            gasto = gastos.get(gasto_id) if gasto_id is not None else None
            local = (doc.payload or {}).get('__local') if isinstance((doc.payload or {}).get('__local'), dict) else {}
            alegra_id = str(doc.alegra_id or '').strip()
            journal_ref = by_local_key.get(doc.local_key) or by_alegra_id.get(alegra_id) or ''
            used = bool(journal_ref)
            if used:
                used_count += 1
            else:
                available += 1
            fecha = None
            if gasto and getattr(gasto, 'fecha_gasto', None):
                fecha = gasto.fecha_gasto.isoformat()
            valor = None
            if gasto is not None and getattr(gasto, 'valor', None) is not None:
                valor = int(gasto.valor)
            elif local.get('valor_esperado') is not None:
                try:
                    valor = int(float(local.get('valor_esperado')))
                except (TypeError, ValueError):
                    valor = None
            rows.append({
                'document_id': doc.pk,
                'local_key': doc.local_key,
                'bill_id': alegra_id,
                'gasto_id': gasto_id,
                'fecha': fecha,
                'tercero': _partner_display_name(getattr(gasto, 'tercero', None)) if gasto else '',
                'valor': valor,
                'used': used,
                'journal_ref': journal_ref,
            })

        rows.sort(key=lambda r: (r.get('fecha') or '', r.get('document_id') or 0))
        return {
            'batch_id': batch.pk,
            'empresa': batch.empresa_id,
            'caja_id': caja_id,
            'available': available,
            'used': used_count,
            'total': len(rows),
            'bills': rows,
        }

    def build_caja_journal_from_selection(self, batch_id, document_ids):
        batch = AlegraSyncBatch.objects.select_related('empresa').get(pk=batch_id)
        if batch.document_type != AlegraSyncBatch.DOC_CAJA:
            raise AlegraConfigurationError('Este lote no es de tipo caja efectivo.')

        ids = []
        for raw in document_ids or []:
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                raise AlegraConfigurationError(f'document_id inválido: {raw}')
        if not ids:
            raise AlegraConfigurationError('Selecciona al menos un bill para armar el journal.')

        bill_docs = list(
            batch.documents.filter(
                pk__in=ids,
                document_type='caja_bill',
            ).order_by('id')
        )
        if len(bill_docs) != len(set(ids)):
            raise AlegraConfigurationError('Uno o más document_ids no pertenecen a este lote de caja.')

        caja_id = (batch.summary or {}).get('caja_id') if isinstance(batch.summary, dict) else None
        by_local_key, by_alegra_id = self._caja_journaled_bills_index(
            batch.empresa, caja_id=caja_id,
        )

        selected = []
        for doc in bill_docs:
            if doc.status != AlegraDocument.STATUS_SENT or not doc.alegra_id:
                raise AlegraConfigurationError(
                    f'El bill {doc.pk} aún no está enviado a Alegra.'
                )
            alegra_id = str(doc.alegra_id).strip()
            if by_local_key.get(doc.local_key) or by_alegra_id.get(alegra_id):
                raise AlegraConfigurationError(
                    f'El bill Alegra {alegra_id} ya fue usado en un journal enviado.'
                )
            selected.append(doc)

        gasto_ids = []
        for doc in selected:
            try:
                gasto_ids.append(int(str(doc.source_pk)))
            except (TypeError, ValueError):
                raise AlegraConfigurationError(f'El bill {doc.pk} no tiene gasto_id válido.')

        gastos = list(
            gastos_caja.objects.filter(pk__in=gasto_ids).select_related(
                'reembolso',
                'reembolso__caja',
                'tercero',
                'concepto',
                'forma_pago',
                'cuenta_iva',
                'cuenta_rte',
            )
        )
        gastos_by_id = {g.pk: g for g in gastos}
        ordered_gastos = []
        for gid in gasto_ids:
            gasto = gastos_by_id.get(gid)
            if not gasto:
                raise AlegraBuildError(f'No se encontró el gasto {gid} para armar el journal.')
            ordered_gastos.append(gasto)

        if not caja_id:
            caja_id = getattr(ordered_gastos[0], 'forma_pago_id', None)
        if not caja_id:
            raise AlegraConfigurationError('No se pudo determinar la caja del lote.')

        from andinasoft.models import cuentas_pagos

        caja = cuentas_pagos.objects.filter(
            pk=caja_id, nit_empresa=batch.empresa, es_caja=True,
        ).first()
        if not caja:
            raise AlegraConfigurationError('Caja no encontrada para armar el journal.')

        self._discard_caja_journal_drafts(batch)
        part = self._next_caja_journal_part(batch)
        local_key = self._caja_journal_local_key(batch.pk, part=part)
        pending_bills = self._caja_pending_bills_from_gastos(ordered_gastos)

        payload = {
            '__local': {
                'awaiting_bills': False,
                'selection_part': part,
                'batch_id': batch.pk,
                'caja_id': caja.pk,
                'fecha_desde': batch.fecha_desde.isoformat(),
                'fecha_hasta': batch.fecha_hasta.isoformat(),
                'pending_bills': pending_bills,
                'bills_total': len(pending_bills),
                'bills_ready': len(pending_bills),
            },
        }
        doc = self._upsert_document(
            batch,
            batch.empresa,
            None,
            document_type='caja_journal',
            source_model=CajaLegalizationJournalBuilder.BATCH_SOURCE_MODEL,
            source_pk=f'{batch.pk}:part:{part}',
            local_key=local_key,
            payload=payload,
            operation='accounting__createJournal',
            transport=AlegraDocument.ALEGRA_REST,
            status=AlegraDocument.STATUS_PENDING,
            error='',
        )
        try:
            self._activate_caja_journal_doc(batch, doc)
        except (AlegraBuildError, AlegraConfigurationError, AlegraIntegrationError) as exc:
            doc.status = AlegraDocument.STATUS_FAILED
            doc.error = str(exc)
            doc.save(update_fields=['status', 'error', 'updated_at'])
            raise

        # Preserve selection metadata after activate overwrites payload.
        payload = dict(doc.payload or {})
        local = dict(payload.get('__local') or {})
        local.update({
            'selection_part': part,
            'batch_id': batch.pk,
            'caja_id': caja.pk,
            'fecha_desde': batch.fecha_desde.isoformat(),
            'fecha_hasta': batch.fecha_hasta.isoformat(),
            'awaiting_bills': False,
        })
        payload['__local'] = local
        if payload.get('reference'):
            payload['reference'] = f'LC-{(caja.cuentabanco or caja.pk)}-LOTE-{batch.pk}-P{part}'[:255]
        doc.payload = payload
        doc.save(update_fields=['payload', 'updated_at'])

        batch.total_documents = batch.documents.count()
        batch.save(update_fields=['total_documents', 'updated_at'])

        return self._batch_response(
            batch,
            [self._document_summary(d) for d in batch.documents.order_by('id')],
        )

    def _ensure_caja_batch_journal(
        self,
        *,
        batch,
        empresa,
        proyecto,
        caja_id,
        gastos,
        fecha_desde,
        fecha_hasta,
    ):
        """Legacy helper (tests). El preview ya no crea journal automático."""
        local_key = self._caja_journal_local_key(batch.pk)
        sent = AlegraDocument.objects.filter(
            empresa=empresa,
            document_type='caja_journal',
            local_key=local_key,
            status=AlegraDocument.STATUS_SENT,
        ).first()
        if sent:
            return {'existing_sent': sent}

        pending_bills = self._caja_pending_bills_from_gastos(gastos)
        bills_ready = self._count_sent_caja_bills(empresa, batch, pending_bills)
        payload = {
            '__local': {
                'awaiting_bills': True,
                'batch_id': batch.pk,
                'caja_id': caja_id,
                'fecha_desde': fecha_desde.isoformat(),
                'fecha_hasta': fecha_hasta.isoformat(),
                'pending_bills': pending_bills,
                'bills_total': len(pending_bills),
                'bills_ready': bills_ready,
            },
        }
        doc = self._upsert_document(
            batch,
            empresa,
            proyecto,
            document_type='caja_journal',
            source_model=CajaLegalizationJournalBuilder.BATCH_SOURCE_MODEL,
            source_pk=str(batch.pk),
            local_key=local_key,
            payload=payload,
            operation='accounting__createJournal',
            transport=AlegraDocument.ALEGRA_REST,
            status=AlegraDocument.STATUS_PENDING,
            error='',
        )
        return {'pending_journal': doc}

    def _built_document_from_journal(self, doc):
        from alegra_integration.builders import BuiltDocument

        return BuiltDocument(
            document_type=doc.document_type,
            operation=doc.alegra_operation,
            transport=doc.transport,
            source_model=doc.source_model,
            source_pk=doc.source_pk,
            local_key=doc.local_key,
            payload=doc.payload,
            empresa_id=doc.empresa_id,
        )

    def _activate_caja_journal_doc(self, batch, doc):
        """Construye el journal con CxP reales una vez enviados los bills de pending_bills."""
        payload = dict(doc.payload or {})
        local = payload.get('__local') if isinstance(payload.get('__local'), dict) else {}
        pending_bills = local.get('pending_bills') or []
        if not pending_bills:
            raise AlegraConfigurationError(
                f'El journal de caja {doc.local_key} no tiene gastos asociados.'
            )

        bills_ready = self._count_sent_caja_bills(doc.empresa, batch, pending_bills)
        if bills_ready < len(pending_bills):
            raise AlegraConfigurationError(
                f'Faltan bills enviados para el journal {doc.local_key}: '
                f'{bills_ready}/{len(pending_bills)} listos.'
            )

        caja_id = local.get('caja_id')
        if not caja_id:
            raise AlegraConfigurationError(
                f'El journal de caja {doc.local_key} no tiene caja_id en metadata local.'
            )

        from andinasoft.models import cuentas_pagos

        caja = cuentas_pagos.objects.get(pk=caja_id)
        gasto_ids = [ref.get('gasto_id') for ref in pending_bills if ref.get('gasto_id')]
        gastos = list(
            gastos_caja.objects.filter(pk__in=gasto_ids).select_related(
                'reembolso',
                'reembolso__caja',
                'tercero',
                'concepto',
                'forma_pago',
                'cuenta_iva',
                'cuenta_rte',
            )
        )
        gastos_by_id = {g.pk: g for g in gastos}
        ordered_gastos = [gastos_by_id[g_id] for g_id in gasto_ids if g_id in gastos_by_id]
        if len(ordered_gastos) != len(gasto_ids):
            raise AlegraBuildError('No se encontraron todos los gastos del lote para armar el journal.')

        fecha_desde = parse_date(str(local.get('fecha_desde') or '')) or batch.fecha_desde
        fecha_hasta = parse_date(str(local.get('fecha_hasta') or '')) or batch.fecha_hasta
        built = CajaLegalizationJournalBuilder(doc.empresa).build_batch(
            caja=caja,
            gastos=ordered_gastos,
            batch_id=batch.pk,
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
        )
        merged_local = dict(built.payload.get('__local') or {})
        for key in ('caja_id', 'fecha_desde', 'fecha_hasta', 'selection_part', 'batch_id', 'awaiting_bills'):
            if key in local:
                merged_local[key] = local[key]
        built.payload['__local'] = merged_local
        doc.payload = built.payload
        doc.alegra_operation = built.operation
        doc.transport = built.transport
        doc.source_model = built.source_model
        doc.source_pk = built.source_pk
        doc.error = ''
        doc.save(update_fields=[
            'payload', 'alegra_operation', 'transport', 'source_model', 'source_pk', 'error', 'updated_at',
        ])
        self._finalize_caja_journal_doc(doc)
        doc.status = AlegraDocument.STATUS_VALID
        doc.save(update_fields=['status', 'updated_at'])

    def _refresh_caja_journal_progress(self, batch):
        """Legacy no-op: el journal ya no se activa automáticamente al enviar bills."""
        return None

    def _resolve_cxp_for_caja_bill(self, bill_doc, *, client=None):
        """CxP del bill (respuesta POST/GET/contacto); fallback mapeos caja_cxp / default_cxp.

        Devuelve str o None si el bill no trae CxP y no hay mapeo de respaldo.
        """
        bill_data = bill_doc.response if isinstance(bill_doc.response, dict) else {}
        cxp_id = self._fetch_bill_cxp_category_id(
            client, bill_data=bill_data, alegra_id=bill_doc.alegra_id,
        )
        if cxp_id:
            return str(cxp_id).strip()
        resolver = MappingResolver(bill_doc.empresa)
        cxp_id = resolver.get(AlegraMapping.CATEGORY, local_code='caja_cxp', required=False)
        if not cxp_id:
            cxp_id = resolver.get(AlegraMapping.CATEGORY, local_code='default_cxp', required=False)
        if not cxp_id:
            return None
        return str(cxp_id).strip()

    @staticmethod
    def _caja_cxp_missing_message(*, empresa_id, gasto_id, bill_alegra_id, local_key, line_idx):
        parts = [
            f'Linea {line_idx + 1} del journal: el bill del gasto {gasto_id or "?"} '
            f'(Alegra id {bill_alegra_id or "?"}) no trajo cuenta CxP',
            f'y falta mapeo de respaldo caja_cxp/default_cxp para empresa {empresa_id}',
        ]
        if local_key:
            parts.append(f'(clave {local_key})')
        return ' '.join(parts) + '.'

    @staticmethod
    def _money_amount(value):
        try:
            return float(Decimal(str(value)).quantize(Decimal('0.01')))
        except (InvalidOperation, TypeError, ValueError):
            return None

    @classmethod
    def _bill_close_amount_from_data(cls, bill_data):
        """Saldo a cerrar en journal: balance (preferido) o total del bill Alegra."""
        if not isinstance(bill_data, dict):
            return None
        for key in ('balance', 'total'):
            amount = cls._money_amount(bill_data.get(key))
            if amount is not None:
                return amount
        return None

    def _bill_close_amount(self, bill_doc, *, client=None, fallback=None):
        """
        Monto del débito CxP al asociar el bill: debe igualar el saldo en Alegra.
        gasto.valor puede diferir por redondeo de IVA (ej. 11300 local vs 11299 en Alegra).
        """
        bill_data = bill_doc.response if isinstance(bill_doc.response, dict) else {}
        amount = self._bill_close_amount_from_data(bill_data)
        if amount is not None:
            return amount
        if client is not None and bill_doc.alegra_id:
            try:
                fresh = client.get_bill(bill_doc.alegra_id)
                amount = self._bill_close_amount_from_data(fresh)
                if amount is not None:
                    return amount
            except AlegraIntegrationError:
                pass
        fallback_amount = self._money_amount(fallback)
        return fallback_amount if fallback_amount is not None else 0.0

    @staticmethod
    def _rebalance_caja_journal_credits(entries, pending, debit_amounts):
        """Ajusta créditos caja para que sumen lo mismo que los débitos (tras alinear a bills)."""
        reemb_totals = {}
        orphan_total = 0.0
        for idx, ref in enumerate(pending):
            amount = float(debit_amounts[idx])
            reemb_id = ref.get('reembolso_id')
            if reemb_id not in (None, ''):
                key = str(reemb_id)
                reemb_totals[key] = reemb_totals.get(key, 0.0) + amount
            else:
                orphan_total += amount

        credit_entries = [e for e in entries[len(pending):] if float(e.get('credit') or 0) > 0]
        if not credit_entries:
            return sum(debit_amounts)

        used = set()
        for reemb_id in sorted(reemb_totals.keys(), key=lambda x: (len(x), x)):
            prefix = f'REEMB CAJA {reemb_id} '
            matched = None
            for entry in credit_entries:
                desc = entry.get('description') or ''
                if id(entry) in used:
                    continue
                if desc.startswith(prefix) or desc.startswith(f'REEMB CAJA {reemb_id}'):
                    matched = entry
                    break
            if matched is None:
                for entry in credit_entries:
                    if id(entry) not in used and (entry.get('description') or '').startswith('REEMB CAJA '):
                        matched = entry
                        break
            if matched is None:
                continue
            matched['credit'] = reemb_totals[reemb_id]
            matched['debit'] = 0
            used.add(id(matched))

        if orphan_total > 0:
            orphan_entry = None
            for entry in credit_entries:
                if id(entry) in used:
                    continue
                desc = entry.get('description') or ''
                if desc.startswith('CAJA ') and not desc.startswith('REEMB CAJA '):
                    orphan_entry = entry
                    break
            if orphan_entry is None:
                for entry in credit_entries:
                    if id(entry) not in used:
                        orphan_entry = entry
                        break
            if orphan_entry is not None:
                orphan_entry['credit'] = orphan_total
                orphan_entry['debit'] = 0
                used.add(id(orphan_entry))

        # Si quedó un solo crédito sin casar (un reembolso), usar total débitos.
        unused = [e for e in credit_entries if id(e) not in used]
        if len(credit_entries) == 1 and unused:
            unused[0]['credit'] = sum(debit_amounts)
            unused[0]['debit'] = 0

        return sum(debit_amounts)

    @classmethod
    def _bill_cost_center_id(cls, bill_doc, *, client=None):
        """Id de centro de costo del bill Alegra (si lo tiene)."""
        bill_data = bill_doc.response if isinstance(bill_doc.response, dict) else {}
        cc = bill_data.get('costCenter') if isinstance(bill_data, dict) else None
        if isinstance(cc, dict) and cc.get('id') is not None and str(cc.get('id')).strip():
            return str(cc['id']).strip()
        if isinstance(cc, (int, str)) and str(cc).strip():
            return str(cc).strip()
        if client is not None and bill_doc.alegra_id:
            try:
                fresh = client.get_bill(bill_doc.alegra_id)
                if isinstance(fresh, dict):
                    cc = fresh.get('costCenter')
                    if isinstance(cc, dict) and cc.get('id') is not None and str(cc.get('id')).strip():
                        return str(cc['id']).strip()
                    if isinstance(cc, (int, str)) and str(cc).strip():
                        return str(cc).strip()
            except AlegraIntegrationError:
                pass
        return None

    @staticmethod
    def _apply_associated_bill_cost_center(entry, bill_cost_center_id):
        """LED2096: la línea asociada debe tener el mismo CC del bill, o ninguno."""
        if bill_cost_center_id:
            entry['costCenter'] = {'id': bill_cost_center_id}
        else:
            entry.pop('costCenter', None)

    def _finalize_caja_journal_doc(self, doc):
        """Inyecta idResource, CxP y monto (saldo del bill) en cada línea del journal de caja."""
        payload = dict(doc.payload or {})
        local = payload.get('__local') if isinstance(payload.get('__local'), dict) else {}
        pending = local.get('pending_bills') or []
        if not pending:
            raise AlegraConfigurationError(
                f'El journal de caja {doc.local_key} no tiene referencias a bills pendientes.'
            )
        entries = list(payload.get('entries') or [])
        if len(entries) < len(pending):
            raise AlegraConfigurationError(
                f'El journal de caja {doc.local_key} tiene menos lineas ({len(entries)}) '
                f'que gastos ({len(pending)}).'
            )
        client = AlegraMCPClient(doc.empresa)
        missing = []
        debit_amounts = []
        for idx, ref in enumerate(pending):
            local_key = ref.get('local_key')
            bill_doc = self._find_sent_caja_bill_doc(
                doc.empresa,
                local_key=local_key,
                gasto_id=ref.get('gasto_id'),
            )
            if not bill_doc or not bill_doc.alegra_id:
                missing.append(local_key or f'gasto:{ref.get("gasto_id")}')
                continue
            try:
                bill_id = int(str(bill_doc.alegra_id).strip())
            except (TypeError, ValueError):
                missing.append(local_key)
                continue
            cxp_id = self._resolve_cxp_for_caja_bill(bill_doc, client=client)
            if not cxp_id:
                raise AlegraConfigurationError(
                    self._caja_cxp_missing_message(
                        empresa_id=doc.empresa.pk,
                        gasto_id=ref.get('gasto_id'),
                        bill_alegra_id=bill_doc.alegra_id,
                        local_key=local_key,
                        line_idx=idx,
                    )
                )
            fallback = entries[idx].get('debit') or ref.get('amount') or 0
            close_amount = self._bill_close_amount(
                bill_doc, client=client, fallback=fallback,
            )
            bill_cc = self._bill_cost_center_id(bill_doc, client=client)
            entries[idx]['id'] = cxp_id
            entries[idx]['debit'] = close_amount
            entries[idx]['credit'] = 0
            self._apply_associated_bill_cost_center(entries[idx], bill_cc)
            assoc = entries[idx].get('associatedDocument') or {}
            entries[idx]['associatedDocument'] = {
                'idResource': bill_id,
                'resourceType': assoc.get('resourceType') or 'bill',
            }
            debit_amounts.append(close_amount)
            ref['amount'] = close_amount
            ref['alegra_bill_id'] = bill_id
            if bill_cc:
                ref['cost_center_id'] = bill_cc
        if missing:
            raise AlegraConfigurationError(
                f'Faltan bills enviados para el journal {doc.local_key}: {", ".join(missing)}'
            )
        if len(debit_amounts) != len(pending):
            raise AlegraConfigurationError(
                f'No se pudieron alinear todos los débitos del journal {doc.local_key}.'
            )
        total_credito = self._rebalance_caja_journal_credits(entries, pending, debit_amounts)
        local['pending_bills'] = pending
        local['valor_credito_total'] = total_credito
        payload['__local'] = local
        payload['entries'] = entries
        doc.payload = payload
        doc.save(update_fields=['payload', 'updated_at'])

    def _extract_alegra_id(self, response):
        if isinstance(response, dict):
            for key in ('id', 'idPayment', 'idJournal'):
                if response.get(key):
                    return str(response[key])
            result = response.get('result')
            if result:
                found = self._extract_alegra_id(result)
                if found:
                    return found
            content = response.get('content')
            if isinstance(content, list):
                for item in content:
                    found = self._extract_alegra_id(item)
                    if found:
                        return found
            data = response.get('data')
            if data:
                found = self._extract_alegra_id(data)
                if found:
                    return found
        if isinstance(response, list):
            for item in response:
                found = self._extract_alegra_id(item)
                if found:
                    return found
        return None

    def _document_summary(self, doc):
        tracking = self._doc_tracking(doc)
        summary = {
            'id': doc.pk,
            'document_type': doc.document_type,
            'operation': doc.alegra_operation,
            'transport': doc.transport,
            'source_model': doc.source_model,
            'source_pk': doc.source_pk,
            'local_key': doc.local_key,
            'status': doc.status,
            'alegra_id': doc.alegra_id,
            'error': doc.error,
            'payload': doc.payload,
            'response': doc.response,
            'fecha': tracking.get('fecha'),
            'tercero': tracking.get('tercero'),
            'valor': tracking.get('valor'),
            'etiqueta': tracking.get('etiqueta'),
        }
        hint = self._document_status_hint(doc)
        if hint:
            summary['status_hint'] = hint
        return summary

    @staticmethod
    def _doc_tracking(doc):
        """
        Extrae fecha / tercero / valor / etiqueta para la tabla de preview.
        Preferencia: __local enriquecido; fallback desde payload Alegra.
        """
        payload = doc.payload if isinstance(getattr(doc, 'payload', None), dict) else {}
        local = payload.get('__local') if isinstance(payload.get('__local'), dict) else {}

        def _as_date(value):
            if value is None or value == '':
                return None
            if hasattr(value, 'isoformat'):
                try:
                    return value.isoformat()[:10]
                except Exception:
                    return str(value)[:10]
            return str(value)[:10]

        def _as_float(value):
            if value is None or value == '':
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        fecha = (
            local.get('fecha')
            or local.get('fecha_pago')
            or local.get('fecha_gasto')
            or payload.get('date')
            or local.get('fecha_desde')
        )
        fecha = _as_date(fecha)

        valor = local.get('valor')
        if valor is None:
            for key in ('total', 'amount', 'valor_esperado', 'valor_credito_total', 'valor_credito'):
                if local.get(key) is not None:
                    valor = local.get(key)
                    break
        if valor is None and isinstance(payload.get('amount'), (int, float, str)):
            valor = payload.get('amount')
        if valor is None and isinstance(payload.get('entries'), list):
            try:
                valor = sum(float((e or {}).get('debit') or 0) for e in payload['entries'] if isinstance(e, dict))
            except (TypeError, ValueError):
                valor = None
        if valor is None and isinstance(payload.get('bills'), list):
            try:
                valor = sum(float((b or {}).get('amount') or 0) for b in payload['bills'] if isinstance(b, dict))
            except (TypeError, ValueError):
                valor = None
        if valor is None:
            categories = payload.get('categories')
            purchases = payload.get('purchases') if isinstance(payload.get('purchases'), dict) else {}
            if not categories and purchases:
                categories = purchases.get('categories')
            if isinstance(categories, list):
                try:
                    total = 0.0
                    for row in categories:
                        if not isinstance(row, dict):
                            continue
                        qty = float(row.get('quantity') or 1)
                        price = float(row.get('price') or 0)
                        total += qty * price
                    valor = total if categories else None
                except (TypeError, ValueError):
                    valor = None
        valor = _as_float(valor)

        tercero = (
            local.get('tercero')
            or local.get('tercero_nombre')
            or local.get('proveedor')
            or local.get('asesor_nombre')
            or ''
        )
        if not tercero:
            asesor = local.get('asesor')
            if isinstance(asesor, dict):
                tercero = asesor.get('nombre') or ''
        if not tercero:
            desc = local.get('descripcion') or ''
            if desc:
                tercero = desc
        if not tercero:
            observations = payload.get('observations') or ''
            if observations:
                # Primera parte legible (sin IDs técnicos largos)
                tercero = str(observations).split(' · ')[0].strip()[:180]
        tercero = (str(tercero).strip() if tercero else '') or None

        etiqueta = local.get('etiqueta') or ''
        if not etiqueta and local.get('numrecibo'):
            etiqueta = f"Recibo {local.get('numrecibo')}"
        if not etiqueta and payload.get('reference'):
            etiqueta = str(payload.get('reference')).strip()
        if not etiqueta and getattr(doc, 'source_pk', None):
            etiqueta = f"#{doc.source_pk}"
        etiqueta = (str(etiqueta).strip() if etiqueta else '') or None

        return {
            'fecha': fecha,
            'tercero': tercero,
            'valor': valor,
            'etiqueta': etiqueta,
        }

    @staticmethod
    def _document_status_hint(doc):
        if doc.document_type != 'caja_journal':
            return ''
        if doc.status == AlegraDocument.STATUS_PENDING:
            return 'Selecciona bills y arma el journal'
        if doc.status == AlegraDocument.STATUS_VALID:
            return 'Journal listo para enviar'
        return ''

    def _batch_response(self, batch, documents):
        return {
            'batch': {
                'id': batch.pk,
                'empresa': batch.empresa_id,
                'proyecto': batch.proyecto_id,
                'document_type': batch.document_type,
                'fecha_desde': batch.fecha_desde.isoformat(),
                'fecha_hasta': batch.fecha_hasta.isoformat(),
                'status': batch.status,
                'summary': batch.summary,
                'total_documents': batch.total_documents,
                'success_count': batch.success_count,
                'error_count': batch.error_count,
                'created_by': (getattr(batch.created_by, 'username', None) or str(batch.created_by)) if batch.created_by_id else '',
            },
            'documents': documents,
        }
