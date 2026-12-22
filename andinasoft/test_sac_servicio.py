from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from crm.compromiso_tipos import TIPO_CITA_VISITA, errores_detalle, normalizar_detalle
from andinasoft.promesas_service import puede_avanzar_paso
from andinasoft.models import PromesaCumplimiento
from andinasoft.pqrs_service import fecha_vencimiento_sugerida, plazo_info
from andinasoft.sac_n8n_notify import EVENT_CREADO, build_compromiso_payload, notify_compromiso
from andinasoft.servicio_cliente_service import url_ficha


class PqrsPlazoTests(SimpleTestCase):
    def test_vencimiento_sugerido_15_dias(self):
        fecha = timezone.datetime(2026, 9, 1).date()
        self.assertEqual(fecha_vencimiento_sugerida(fecha).isoformat(), '2026-09-16')

    def test_plazo_vencida(self):
        info = plazo_info('2026-09-01', 'Abierta', today=timezone.datetime(2026, 9, 16).date())
        self.assertEqual(info['codigo'], 'vencida')

    def test_plazo_cerrado(self):
        info = plazo_info('2026-09-01', 'Cerrado', today=timezone.datetime(2026, 9, 16).date())
        self.assertEqual(info['codigo'], 'cerrado')


class HitoEscrituraTests(SimpleTestCase):
    def test_no_salta_pasos(self):
        self.assertFalse(puede_avanzar_paso(
            PromesaCumplimiento.PASO_PENDIENTE,
            PromesaCumplimiento.PASO_REGISTRO,
        ))
        self.assertTrue(puede_avanzar_paso(
            PromesaCumplimiento.PASO_PENDIENTE,
            PromesaCumplimiento.PASO_FIRMA_CLIENTE,
        ))

    def test_nadie_puede_saltar(self):
        self.assertFalse(puede_avanzar_paso(
            PromesaCumplimiento.PASO_PENDIENTE,
            PromesaCumplimiento.PASO_REGISTRO,
            es_superuser=True,
        ))
        self.assertFalse(puede_avanzar_paso(
            PromesaCumplimiento.PASO_FIRMA_CLIENTE,
            PromesaCumplimiento.PASO_FACTURADO,
            es_superuser=True,
        ))

    def test_registro_y_facturado_en_paralelo(self):
        from andinasoft.promesas_service import hechos_hasta, siguientes_pasos
        hechos = hechos_hasta(PromesaCumplimiento.PASO_FIRMA_EMPRESA)
        self.assertTrue(puede_avanzar_paso(None, PromesaCumplimiento.PASO_CARGA, hechos=hechos))
        self.assertTrue(puede_avanzar_paso(None, PromesaCumplimiento.PASO_REGISTRO, hechos=hechos))
        self.assertTrue(puede_avanzar_paso(None, PromesaCumplimiento.PASO_FACTURADO, hechos=hechos))
        self.assertIn(PromesaCumplimiento.PASO_REGISTRO, siguientes_pasos(hechos))
        self.assertIn(PromesaCumplimiento.PASO_FACTURADO, siguientes_pasos(hechos))
        hechos_reg = set(hechos)
        hechos_reg.add(PromesaCumplimiento.PASO_REGISTRO)
        self.assertTrue(puede_avanzar_paso(None, PromesaCumplimiento.PASO_FACTURADO, hechos=hechos_reg))
        self.assertTrue(puede_avanzar_paso(None, PromesaCumplimiento.PASO_CARGA, hechos=hechos_reg))

    def test_stepper_solo_siguiente_accionable(self):
        from andinasoft.promesas_service import pasos_escritura_ui, siguiente_paso
        linea, rama = pasos_escritura_ui(PromesaCumplimiento.PASO_PENDIENTE)
        self.assertEqual(linea[0]['codigo'], PromesaCumplimiento.PASO_FIRMA_CLIENTE)
        self.assertEqual([s['codigo'] for s in linea], [
            PromesaCumplimiento.PASO_FIRMA_CLIENTE,
            PromesaCumplimiento.PASO_FIRMA_EMPRESA,
        ])
        self.assertEqual([s['estado'] for s in linea], ['next', 'locked'])
        self.assertEqual([s['estado'] for s in rama], ['locked', 'locked', 'locked'])
        self.assertEqual(
            siguiente_paso(PromesaCumplimiento.PASO_FIRMA_CLIENTE),
            PromesaCumplimiento.PASO_FIRMA_EMPRESA,
        )
        self.assertEqual(
            siguiente_paso(PromesaCumplimiento.PASO_FACTURA_NOTARIA),
            PromesaCumplimiento.PASO_FIRMA_EMPRESA,
        )
        linea2, rama2 = pasos_escritura_ui(PromesaCumplimiento.PASO_FIRMA_EMPRESA)
        self.assertEqual([s['estado'] for s in linea2], ['done', 'done'])
        self.assertEqual([s['estado'] for s in rama2], ['next', 'next', 'next'])
        self.assertFalse(linea2[0]['interno'])
        self.assertTrue(rama2[0]['interno'])

    def test_factura_notaria_va_con_firma_cliente(self):
        from andinasoft.promesas_service import hechos_hasta, siguientes_pasos
        # Ya no es un paso aparte: tras la firma del cliente sigue la firma de la empresa.
        hechos = hechos_hasta(PromesaCumplimiento.PASO_FIRMA_CLIENTE)
        self.assertFalse(puede_avanzar_paso(
            None, PromesaCumplimiento.PASO_FACTURA_NOTARIA, hechos=hechos,
        ))
        self.assertTrue(puede_avanzar_paso(
            None, PromesaCumplimiento.PASO_FIRMA_EMPRESA, hechos=hechos,
        ))
        self.assertNotIn(PromesaCumplimiento.PASO_FACTURA_NOTARIA, siguientes_pasos(hechos))
        self.assertIn(PromesaCumplimiento.PASO_FIRMA_EMPRESA, siguientes_pasos(hechos))
        self.assertEqual(siguientes_pasos(set()), [PromesaCumplimiento.PASO_FIRMA_CLIENTE])

    def test_alerta_si_pasa_un_mes_sin_firma_empresa(self):
        from andinasoft.promesas_service import pipeline_escritura, seguimiento_firma_cliente
        hoy = timezone.datetime(2026, 10, 15).date()
        cump = SimpleNamespace(
            fecha_firma_cliente=timezone.datetime(2026, 9, 1).date(),
            fecha_factura_notaria=timezone.datetime(2026, 9, 2).date(),
            documento_factura_notaria='factura.pdf',
            fecha_firma_empresa=None,
            fecha_carga_escritura=None,
            documento_escritura='',
            fecha_registro=None,
            fecha_facturado=None,
            paso_escritura_actual=PromesaCumplimiento.PASO_FACTURA_NOTARIA,
        )
        dias, alerta = seguimiento_firma_cliente(pipeline_escritura(cump), hoy)
        self.assertEqual(dias, 44)
        self.assertTrue(alerta)
        cump.fecha_firma_empresa = timezone.datetime(2026, 9, 20).date()
        dias_ok, alerta_ok = seguimiento_firma_cliente(pipeline_escritura(cump), hoy)
        self.assertEqual(dias_ok, 44)
        self.assertFalse(alerta_ok)
        reciente = timezone.datetime(2026, 10, 1).date()
        cump.fecha_firma_cliente = reciente
        cump.fecha_firma_empresa = None
        dias_rec, alerta_rec = seguimiento_firma_cliente(pipeline_escritura(cump), hoy)
        self.assertEqual(dias_rec, 14)
        self.assertFalse(alerta_rec)

    def test_firma_cliente_pide_factura_y_sigue_firma_empresa(self):
        from andinasoft.promesas_service import pipeline_escritura
        vacio = SimpleNamespace(
            fecha_firma_cliente=None, fecha_factura_notaria=None, documento_factura_notaria='',
            fecha_firma_empresa=None, fecha_carga_escritura=None, documento_escritura='',
            fecha_registro=None, fecha_facturado=None, paso_escritura_actual=PromesaCumplimiento.PASO_PENDIENTE,
        )
        pipe0 = pipeline_escritura(vacio)
        self.assertEqual(pipe0['siguientes'][0]['codigo'], PromesaCumplimiento.PASO_FIRMA_CLIENTE)
        self.assertTrue(pipe0['siguientes'][0]['requiere_archivo'])
        self.assertEqual(pipe0['siguientes'][0]['archivo_label'], 'Factura notaria')
        self.assertTrue(pipe0['siguientes'][0]['archivo_opcional'])
        self.assertFalse(pipe0['falta_factura_notaria'])
        self.assertFalse(any(s.get('falta_factura') for s in pipe0['pasos_linea']))
        cump = SimpleNamespace(
            fecha_firma_cliente=timezone.datetime(2026, 9, 1).date(),
            fecha_factura_notaria=None,
            documento_factura_notaria='',
            fecha_firma_empresa=None,
            fecha_carga_escritura=None,
            documento_escritura='',
            fecha_registro=None,
            fecha_facturado=None,
            paso_escritura_actual=PromesaCumplimiento.PASO_FIRMA_CLIENTE,
        )
        pipe = pipeline_escritura(cump)
        self.assertNotIn('factura_pendiente', pipe)
        self.assertTrue(pipe['falta_factura_notaria'])
        firma = next(s for s in pipe['pasos_linea'] if s['codigo'] == PromesaCumplimiento.PASO_FIRMA_CLIENTE)
        self.assertEqual(firma['estado'], 'done')
        self.assertTrue(firma['falta_factura'])
        self.assertEqual(pipe['paso_siguiente'], PromesaCumplimiento.PASO_FIRMA_EMPRESA)
        self.assertFalse(pipe['siguientes'][0]['requiere_archivo'])
        self.assertTrue(puede_avanzar_paso(
            None, PromesaCumplimiento.PASO_FIRMA_EMPRESA, hechos=pipe['hechos'],
        ))

    def test_nombre_documento_factura_requiere_pdf(self):
        from andinasoft.promesas_service import nombre_documento_paso
        # La factura es opcional en la firma del cliente (historico sin facturas).
        self.assertEqual(nombre_documento_paso(PromesaCumplimiento.PASO_FIRMA_CLIENTE, None), '')
        with self.assertRaises(ValueError):
            nombre_documento_paso(PromesaCumplimiento.PASO_CARGA, None)
        with self.assertRaises(ValueError):
            nombre_documento_paso(
                PromesaCumplimiento.PASO_FIRMA_CLIENTE,
                SimpleNamespace(name='foto.jpg'),
            )
        nombre = nombre_documento_paso(
            PromesaCumplimiento.PASO_FIRMA_CLIENTE,
            SimpleNamespace(name='factura.pdf'),
        )
        self.assertTrue(nombre.startswith('Factura notaria_'))
        self.assertEqual(nombre_documento_paso(PromesaCumplimiento.PASO_FIRMA_EMPRESA, None), '')

    def test_falta_factura_notaria(self):
        from andinasoft.promesas_service import falta_factura_notaria
        base = dict(
            fecha_factura_notaria=None, fecha_firma_empresa=None, fecha_carga_escritura=None,
            documento_escritura='', fecha_registro=None, fecha_facturado=None,
            paso_escritura_actual=PromesaCumplimiento.PASO_FIRMA_CLIENTE,
        )
        firmado = SimpleNamespace(fecha_firma_cliente=timezone.datetime(2026, 9, 1).date(), documento_factura_notaria='', **base)
        self.assertTrue(falta_factura_notaria(firmado))
        con_factura = SimpleNamespace(fecha_firma_cliente=timezone.datetime(2026, 9, 1).date(), documento_factura_notaria='Factura notaria_x', **base)
        self.assertFalse(falta_factura_notaria(con_factura))
        sin_firma = SimpleNamespace(fecha_firma_cliente=None, documento_factura_notaria='',
                                    **dict(base, paso_escritura_actual=PromesaCumplimiento.PASO_PENDIENTE))
        self.assertFalse(falta_factura_notaria(sin_firma))
        self.assertFalse(falta_factura_notaria(None))

    def test_fechas_incompletas_no_registran(self):
        from andinasoft.promesas_service import registrar_fechas_firmadas
        with self.assertRaises(ValueError):
            registrar_fechas_firmadas('Oasis', 'ADJ-1', '2026-09-01', '', '2026-10-01', 'ana')

    def test_otrosi_exige_pdf(self):
        from andinasoft.promesas_service import registrar_otrosi
        with self.assertRaises(ValueError):
            registrar_otrosi('Oasis', 'ADJ-1', 'entrega', 'ana', fecha_entrega_nueva='2026-12-01')

    def test_novacion_exige_las_tres_fechas(self):
        from andinasoft.promesas_service import registrar_novacion
        with self.assertRaises(ValueError):
            registrar_novacion('Oasis', 'ADJ-1', '2026-03-01', '', '2026-10-01', 'ana')

    def test_texto_historial_novacion(self):
        import datetime
        from andinasoft.promesas_service import texto_historial_novacion
        texto = texto_historial_novacion(
            datetime.date(2024, 1, 15), datetime.date(2026, 3, 1),
            datetime.date(2025, 6, 1), datetime.date(2026, 12, 1),
            None, datetime.date(2027, 2, 1),
        )
        self.assertTrue(texto.startswith('Novacion.'))
        self.assertIn('Promesa 2024-01-15 -> 2026-03-01', texto)
        self.assertIn('Entrega 2025-06-01 -> 2026-12-01', texto)
        self.assertIn('Escritura sin fecha -> 2027-02-01', texto)
        self.assertLessEqual(len(texto), 255)

    def _corregir(self, cadena, fn, *args, **kwargs):
        """Corre una correccion sin BD; devuelve (promesa, texto del historial)."""
        import datetime
        from andinasoft import promesas_service as ps
        promesa = SimpleNamespace(
            fechapromesa=datetime.date(2024, 1, 15), fechaentrega=datetime.date(2027, 1, 1),
            fechaescritura=datetime.date(2027, 3, 1), entregado=True, save=MagicMock(),
        )
        with patch.object(ps, 'Promesas') as mp, patch.object(ps, 'timeline') as mt, \
                patch.object(ps, 'transaction'), patch.object(ps, '_cadena_otrosi', return_value=cadena):
            mp.objects.using.return_value.filter.return_value.first.return_value = promesa
            getattr(ps, fn)('Oasis', 'ADJ-1', *args, **kwargs)
            texto = mt.objects.using.return_value.create.call_args[1]['accion']
        return promesa, texto

    def _otrosi(self, pk, anterior, nueva):
        import datetime
        return SimpleNamespace(
            pk=pk, tipo='entrega', save=MagicMock(),
            fecha_promesa_anterior=None, fecha_promesa_nueva=None,
            fecha_escritura_anterior=None, fecha_escritura_nueva=None,
            fecha_entrega_anterior=datetime.date.fromisoformat(anterior),
            fecha_entrega_nueva=datetime.date.fromisoformat(nueva),
        )

    def test_corregir_pactada_sin_otrosi(self):
        promesa, texto = self._corregir(
            [], 'corregir_fechas_pactadas', '2024-01-15', '2027-01-10', '2027-03-01', 'ana', motivo='x' * 300)
        self.assertEqual(promesa.fechaentrega.isoformat(), '2027-01-10')
        self.assertTrue(promesa.entregado)
        self.assertIn('Entrega 2027-01-01 -> 2027-01-10', texto)
        self.assertNotIn('Escritura', texto)
        self.assertLessEqual(len(texto), 255)

    def test_corregir_pactada_con_otrosi_no_toca_la_vigente(self):
        o = self._otrosi(1, '2026-01-01', '2027-01-01')
        promesa, _ = self._corregir(
            [o], 'corregir_fechas_pactadas', '2024-01-15', '2026-01-10', '2027-03-01', 'ana', motivo='error')
        self.assertEqual(o.fecha_entrega_anterior.isoformat(), '2026-01-10')
        self.assertEqual(promesa.fechaentrega.isoformat(), '2027-01-01')
        promesa.save.assert_not_called()

    def test_corregir_ultimo_otrosi_cambia_la_vigente(self):
        o = self._otrosi(1, '2026-01-01', '2027-01-01')
        promesa, _ = self._corregir(
            [o], 'corregir_otrosi', '1', 'ana', fecha_entrega='2027-02-01', motivo='error')
        self.assertEqual(o.fecha_entrega_nueva.isoformat(), '2027-02-01')
        self.assertEqual(promesa.fechaentrega.isoformat(), '2027-02-01')
        self.assertTrue(promesa.entregado)

    def test_corregir_otrosi_intermedio_ajusta_el_siguiente(self):
        a = self._otrosi(1, '2025-01-01', '2026-01-01')
        b = self._otrosi(2, '2026-01-01', '2027-01-01')
        promesa, _ = self._corregir(
            [a, b], 'corregir_otrosi', '1', 'ana', fecha_entrega='2026-02-01', motivo='error')
        self.assertEqual(b.fecha_entrega_anterior.isoformat(), '2026-02-01')
        self.assertEqual(promesa.fechaentrega.isoformat(), '2027-01-01')
        promesa.save.assert_not_called()

    def test_correccion_exige_motivo_cambio_y_otrosi_del_negocio(self):
        o = self._otrosi(1, '2026-01-01', '2027-01-01')
        for pk, kwargs in (
            ('1', {'fecha_entrega': '2027-02-01'}),
            ('1', {'fecha_entrega': '2027-01-01', 'motivo': 'x'}),
            ('1', {'fecha_entrega': '', 'motivo': 'x'}),
            ('9', {'fecha_entrega': '2027-02-01', 'motivo': 'x'}),
        ):
            with self.assertRaises(ValueError):
                self._corregir([o], 'corregir_otrosi', pk, 'ana', **kwargs)
        o.save.assert_not_called()

    def test_entrega_bloqueada_sin_pactada(self):
        from andinasoft.promesas_service import entrega_ui
        ui = entrega_ui(None, False)
        self.assertEqual(ui[0]['estado'], 'next')
        self.assertEqual(ui[1]['estado'], 'locked')
        ui2 = entrega_ui(timezone.datetime(2026, 9, 1).date(), False)
        self.assertEqual(ui2[0]['estado'], 'done')
        self.assertEqual(ui2[1]['estado'], 'next')


class CitaDetalleTests(SimpleTestCase):
    def test_cita_requiere_lugar(self):
        detalle = normalizar_detalle(TIPO_CITA_VISITA, {'lugar_tipo': 'obra'})
        self.assertIn('lugar', errores_detalle(TIPO_CITA_VISITA, detalle))


class OrdenColasTests(SimpleTestCase):
    def test_mas_reciente_primero(self):
        import datetime
        from andinasoft.servicio_cliente_service import _ordenar_recientes, _ordenar_tramite
        items = [
            {'fecha': datetime.date(2026, 1, 2), 'acta_id': 1},
            {'fecha': datetime.date(2026, 9, 1), 'acta_id': 2},
            {'fecha': None, 'acta_id': 9},
        ]
        orden = _ordenar_recientes(items)
        self.assertEqual(orden[0]['acta_id'], 2)
        self.assertEqual(orden[-1]['acta_id'], 9)
        tramite = _ordenar_tramite([
            {'dias_firma': 40},
            {'dias_firma': 3},
            {'dias_firma': None},
        ])
        self.assertEqual(tramite[0]['dias_firma'], 3)
        self.assertIsNone(tramite[-1]['dias_firma'])

    def test_mismo_adj_una_sola_fila(self):
        import datetime
        from andinasoft.servicio_cliente_service import _agrupar_por_adj
        items = [
            {'tipo_item': 'entrega', 'chip': 'Entrega', 'chip_slug': 'entrega', 'titulo': 'Apto vencida',
             'cliente': 'Ana', 'proyecto': 'Oasis', 'adj': '10', 'fecha': datetime.date(2026, 8, 1), 'href': '/a'},
            {'tipo_item': 'escritura', 'chip': 'Escritura', 'chip_slug': 'escritura', 'titulo': 'Apto vencida',
             'cliente': 'Ana', 'proyecto': 'Oasis', 'adj': '10', 'fecha': datetime.date(2026, 9, 1), 'href': '/a'},
            {'tipo_item': 'compromiso', 'chip': 'Acta', 'chip_slug': 'acta', 'titulo': 'Llamar',
             'cliente': 'Ana', 'proyecto': 'Oasis', 'adj': '10', 'fecha': datetime.date(2026, 7, 1), 'href': '/a'},
            {'tipo_item': 'entrega', 'chip': 'Entrega', 'chip_slug': 'entrega', 'titulo': 'Otra',
             'cliente': 'Luis', 'proyecto': 'Oasis', 'adj': '20', 'fecha': datetime.date(2026, 1, 1), 'href': '/b'},
        ]
        filas = _agrupar_por_adj(items)
        self.assertEqual([f['adj'] for f in filas], ['10', '20'])
        self.assertEqual([b['chip'] for b in filas[0]['badges']], ['Escritura', 'Entrega', 'Acta'])
        self.assertEqual(filas[0]['fecha'], datetime.date(2026, 9, 1))


class DetalleKpiTests(SimpleTestCase):
    def test_busqueda_por_adj_o_nombre(self):
        from andinasoft.servicio_cliente_service import _coincide_busqueda, detalle_kpi_sac
        self.assertTrue(_coincide_busqueda({'adj': 'ADJ-10', 'cliente': 'Ana Ruiz'}, 'adj-10'))
        self.assertTrue(_coincide_busqueda({'adj': 'ADJ-10', 'cliente': 'Ana Ruiz'}, 'ruiz'))
        self.assertFalse(_coincide_busqueda({'adj': 'ADJ-10', 'cliente': 'Ana Ruiz'}, 'otro'))

        filas = [
            {'chip': 'Entrega', 'chip_slug': 'entrega', 'titulo': 'Apto 1', 'cliente': 'Ana Ruiz', 'proyecto': 'Oasis', 'adj': 'ADJ-%s' % i, 'fecha': None, 'href': '#'}
            for i in range(60)
        ]
        with patch('andinasoft.servicio_cliente_service.dashboard_sac', return_value={'fuentes': {'entregas_vencidas': filas}}):
            page = detalle_kpi_sac(None, 'entregas_vencidas', q='ana')
        self.assertEqual(page['total'], 60)
        self.assertEqual(len(page['items']), 50)
        self.assertTrue(page['has_more'])
        with patch('andinasoft.servicio_cliente_service.dashboard_sac', return_value={'fuentes': {'entregas_vencidas': filas}}):
            rest = detalle_kpi_sac(None, 'entregas_vencidas', q='ana', offset=50)
        self.assertEqual(len(rest['items']), 10)
        self.assertFalse(rest['has_more'])


class FichaUrlTests(SimpleTestCase):
    def test_url_ficha(self):
        self.assertEqual(
            url_ficha('123', 'Oasis', 'ADJ-1'),
            '/servicio_cliente/cliente/123?proyecto=Oasis&adj=ADJ-1',
        )


def _compromiso_stub():
    responsable = MagicMock()
    responsable.pk = 9
    responsable.username = 'gestor'
    responsable.email = 'gestor@test.co'
    responsable.get_full_name.return_value = 'Ana Gomez'
    cliente = SimpleNamespace(nombrecompleto='Juan Perez')
    acta = SimpleNamespace(
        pk=3,
        asunto='Reunion de prueba',
        cliente_id='100',
        proyecto_id='Oasis',
        adj='ADJ-1',
        cliente=cliente,
    )
    compromiso = SimpleNamespace(
        pk=11,
        tipo='envio_informacion',
        detalle={'items': ['brochure'], 'canal': 'whatsapp'},
        titulo='Enviar Brochure',
        fecha_compromiso=timezone.datetime(2026, 9, 20).date(),
        estado='Pendiente',
        prioridad='Media',
        responsable=responsable,
        acta=acta,
    )
    return compromiso


class SacN8nPayloadTests(SimpleTestCase):
    @patch('andinasoft.sac_n8n_notify._telefono_user', return_value='573001112233')
    def test_payload_incluye_tipo_y_recipient(self, _tel):
        payload = build_compromiso_payload(_compromiso_stub(), event=EVENT_CREADO, trigger='test')
        self.assertEqual(payload['event'], EVENT_CREADO)
        self.assertEqual(payload['compromiso']['tipo'], 'envio_informacion')
        self.assertIn('Brochure', payload['compromiso']['resumen'])
        self.assertEqual(payload['recipients'][0]['email'], 'gestor@test.co')
        self.assertEqual(payload['recipients'][0]['telefono'], '573001112233')
        self.assertIn('/servicio_cliente/cliente/100', payload['link_ficha'])

    @override_settings(
        N8N_SAC_NOTIFICATIONS_ENABLED=True,
        N8N_WEBHOOK_SAC_COMPROMISO='http://n8n.test/sac',
        EMAIL_HOST_USER='noreply@test.co',
    )
    @patch('andinasoft.sac_n8n_notify._telefono_user', return_value='')
    @patch('andinasoft.sac_n8n_notify.envio_email_template')
    @patch('andinasoft.sac_n8n_notify.requests.post')
    def test_notify_envia_correo_y_webhook(self, mock_post, mock_mail, _tel):
        mock_post.return_value.status_code = 200
        notify_compromiso(_compromiso_stub())
        mock_mail.assert_called_once()
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], 'http://n8n.test/sac')
        self.assertEqual(kwargs['json']['event'], EVENT_CREADO)
