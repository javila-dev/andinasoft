"""andina URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/3.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.conf.urls import url
from django.views.generic.base import TemplateView
from andinasoft import views, ajax_request
from andinasoft import views_usuarios
from andinasoft import cartera_gestor_views
from andinasoft import documento_fechas_views
from andinasoft import servicio_cliente_views
from andinasoft import novaciones_views
from andinasoft import gtt_views
from buildingcontrol import views as building_views, pdf as building_pdf
from crm import views as crm_views
from accounting import views as account_views
from mcp_server import urls as mcp_urls

urlpatterns = [

    path('mcp/', include(mcp_urls)),
    path('chatwoot/', include('chatwoot_panel.urls')),
    path('telefonia/', include('telefonia.urls')),
    path('nomina/novedades/', include('novedades_nomina.urls')),
    path('admin/', admin.site.urls),
    path('welcome',views.welcome,name='welcome'),
    path('pago_exitoso',views.pago_exitoso,name='pago exitoso'),
    path('pago_proceso',views.pago_proceso,name='pago proceso'),
    path('',views.welcome,name='welcome'),
    path('finance/',include('finance.urls')),
    path('ajax/getavatars',views.get_avatars),
    path('user/change_avatar/<avatar>',views.cambiar_avatar),
    url(r'^$', TemplateView.as_view(template_name='base.html'), name='home'),
    path('advisersarea/landing',views.advisersarea),
    path('accounts/', include('registration.backends.default.urls')),
    path('reg_asesor',views.registro_asesor, name='registrar asesor'),
    path('buildingcontrol/',include(building_views.urls)),
    path('accounting/',include(account_views.urls)),
    path('andinasoftajx/',include(views.Ajax_URL)),
    path('fractal',views.landing_fractal),
    path('crm/',include(crm_views.urls)),
    path('ajax_request/',include(ajax_request.urls)),
    path('reports/',include(building_pdf.urls)),
    *views_usuarios.usuarios_urls,
    path('reg_asesor/success',views.registro_exitoso, name='reg_asesor_exitoso'),
    path('comercial/lista_asesores/<proyecto>',views.lista_asesores,name='lista asesores'),
    path('comercial/lista_asesores_general/<proyecto>',views.lista_asesores_general,name='lista general asesores'),
    path('comercial/gtt',gtt_views.lista_gtt,name='gtt lista'),
    path('comercial/gtt/nuevo/<proyecto>',gtt_views.formulario_gtt,name='gtt nuevo'),
    path('comercial/gtt/<proyecto>/<int:pk>/editar',gtt_views.formulario_gtt,name='gtt editar'),
    path('comercial/gtt/<proyecto>/<int:pk>/accion',gtt_views.accion_gtt,name='gtt accion'),
    path('comercial/gtt/<proyecto>/asesores',gtt_views.buscar_asesores_gtt,name='gtt buscar asesores'),
    path('comercial/gtt/<proyecto>/traslapes',gtt_views.traslapes_gtt,name='gtt traslapes'),
    path('comercial/gtt/<proyecto>',gtt_views.lista_gtt_proyecto,name='gtt lista proyecto'),
    path('downloads/gtt/<proyecto>/<int:gtt>',gtt_views.pdf_gtt),
    path('downloads/gtt/<proyecto>/<desde>/<hasta>',views.printComisiones),
    path('adjudicaciones/<proyecto>',views.lista_adjudicaciones,name='lista adjudicaciones'),
    path('adjudicaciones/<proyecto>/<adj>/',views.detalle_adjudicacion,name='detalle adjudicacion'),
    path('nuevo_recaudo/<proyecto>/<adj>',views.nuevo_recaudo,name='nuevo recaudo'),
    path('api/receipts/validate',views.api_validate_recaudo,name='api_validate_recaudo'),
    path('api/receipts/create',views.api_crear_recaudo,name='api_crear_recaudo'),
    path('api/formas-pago',views.api_formas_pago,name='api_formas_pago'),
    path('api/adjudicaciones',views.api_adjudicaciones,name='api_adjudicaciones'),
    path('api/terceros',views.api_terceros,name='api_terceros'),
    path('reg_cliente',views.registrar_cliente,name='registro cliente'),
    path('reg_cliente/success',views.registro_exitoso,name='registro cliente exitoso'),
    path('tesoreria/lista_recaudos',views.lista_recaudos,name='lista recaudos'),
    path('contabilidad/informes/recaudos_terceros',views.recaudos_por_tercero,name='recaudos por tercero'),
    path('venta/seleccionar_proyecto',views.seleccionar_proyecto, name='seleccionar proyecto'),
    path('venta/inventario/<proyecto>',views.inventario_comercial,name='inventario comercial'),
    path('venta/<proyecto>/<inmueble>',views.nueva_venta,name='nueva venta'),
    path('comercial/ventas_sin_aprobar/<proyecto>',views.ventas_sin_aprobar,name='ventassinaprobar'),
    path('projectselector/<redireccion>',views.proyecto_popup,name='selector de proyecto'),
    path('comercial/acciones_venta/<proyecto>/<contrato>',views.acciones_venta,name='acciones venta'),
    path('operaciones/adjudicar_contrato/<proyecto>/<contrato>',views.adjudicar_venta,name='adjudicar venta'),
    path('operaciones/por_adjudicar/<proyecto>',views.ventas_aprobadas,name='ventas sin adjudicar'),
    path('tesoreria/recaudos_nr/<proyecto>',views.recaudos_noradicados,name='recaudos no radicados'),
    path('desistidos/<proyecto>',views.lista_desistidos,name='desistidos'),
    path('operaciones/reestructuraciones/<proyecto>/<adj>',views.reestructuraciones,name='reestructuraciones'),
    path('operaciones/comisiones/<proyecto>',views.comisiones,name='comisiones'),
    path('operaciones/inventario_administrativo/<proyecto>',views.inventario_admin,name='inventario administrativo'),
    path('cartera/ver_presupuesto/<proyecto>',views.ver_presupuesto,name='ver presupuesto'),
    path('cartera/ver_presupuesto/<proyecto>/<periodo>',views.presupuesto_cartera,name='pptomes'),
    path('cartera/edades_cartera/<proyecto>',views.edades_cartera),
    path('cartera/dashboard',cartera_gestor_views.cartera_dashboard,name='cartera dashboard'),
    path('cartera/dashboard/<proyecto>',cartera_gestor_views.cartera_dashboard,name='cartera dashboard proyecto'),
    path('cartera/linea_tiempo/<proyecto>/<adj>',cartera_gestor_views.cartera_linea_tiempo,name='cartera linea tiempo'),
    path('cartera/carta/<proyecto>/<adj>/<int:checkpoint_id>',cartera_gestor_views.cartera_descargar_carta,name='cartera carta cobro'),
    path('cartera/carta_soporte/<proyecto>/<adj>/<int:envio_id>',cartera_gestor_views.cartera_soporte_carta,name='cartera carta soporte'),
    path('cartera/estado_cuenta/<proyecto>/<adj>',cartera_gestor_views.cartera_estado_cuenta,name='cartera estado cuenta'),
    path('cartera/asignar_gestor/<proyecto>',cartera_gestor_views.cartera_asignar_gestor,name='cartera asignar gestor'),
    path('cartera/config_cartas',cartera_gestor_views.cartera_config_cartas,name='cartera config cartas'),
    path('cartera/reasignar/<proyecto>/<adj>',cartera_gestor_views.cartera_reasignar_adj,name='cartera reasignar adj'),
    path('cartera/otrosi',views.reestructuraciones_cartera),
    path('cartera/reporteov',views.cartera_month_results),
    path('comercial/detalle_comisiones/<proyecto>',views.detalle_comisiones,name='detalle comisiones'),
    path('correspondencia/facturas/nueva',views.radicar_factura,name='radicar factura'),
    path('correspondencia/facturas/todas',views.lista_facturas,name='lista facturas'),
    path('correspondencia/facturas/causar',views.causar_facturas,name='causar factura'),
    path('correspondencia/facturas/pagar',views.pagar_facturas,name='pagar factura'),
    path('correspondencia/facturas/pagos_efectuados',views.lista_pagos,name='lista pagos'),
    path('contabilidad/interfaces/<proyecto>',views.interfaces_contabilidad,name='interfaz recibos'),
    path('operaciones/descuentos_condicionados/<proyecto>',views.descuentos_condicionados,name='descuentos condicionados'),
    path('operaciones/promesas/<proyecto>',views.promesas,name='promesas'),
    path('operaciones/extraccion-fechas/<proyecto>', documento_fechas_views.extraccion_fechas_documentos, name='extraccion fechas documentos'),
    path('configuracion/integraciones-llm', documento_fechas_views.integraciones_llm, name='integraciones llm'),
    path('operaciones/informes/<proyecto>',views.informe_mes,name='informes'),
    path('contabilidad/informes/gastos/cargar',views.informe_gastos,name='gastos'),
    path('contabilidad/gastos/detalle/<empresa>/<año>/<mes>',views.detalle_gastos,name='detalle gastos'),
    path('contabilidad/informes/gastos',views.general_gastos,name='general gastos'),
    path('contabilidad/informes/gastos/asociar_cuentas/<empresa>',views.asociar_cuentas,name='asociar cuentas'),
    path('contabilidad/informes/gastos/asociar_cc/<empresa>',views.asociar_cc,name='asociar cc'),
    path('operaciones/cambio_fechas/<proyecto>/<adj>',views.mover_fechas,name='mover fechas'),
    path('operaciones/parametros/<proyecto>',views.parametros,name='parametros'),
    path('graphs/recaudos/<proyecto>',views.graphs,name='grafica recaudos'),
    path('graphs/ventas/<proyecto>',views.graph_ventas_anuales),
    path('graphs/recaudos/comparativo/<proyecto>',views.graph_rcdo_com_año),
    path('graphs/cartera/year/<proyecto>',views.graph_cartera_anual),
    path('operaciones/buscar_cliente',views.buscar_cliente,name='buscar cliente'),
    path('blank_request',views.blank_request),
    path('operaciones/novaciones', novaciones_views.novaciones_lista, name='novaciones'),
    path('operaciones/novaciones/ventas_destino', novaciones_views.novacion_ventas_destino, name='novacion ventas destino'),
    path('operaciones/novaciones/lotes_libres', novaciones_views.novacion_lotes_libres, name='novacion lotes libres'),
    path('operaciones/novaciones/nueva/<proyecto>/<adj>', novaciones_views.novacion_nueva, name='novacion nueva'),
    path('operaciones/novaciones/<int:pk>', novaciones_views.novacion_detalle, name='novacion detalle'),
    path('servicio_cliente/dashboard', servicio_cliente_views.sac_dashboard, name='sac dashboard'),
    path('servicio_cliente/dashboard/detalle', servicio_cliente_views.sac_dashboard_detalle, name='sac dashboard detalle'),
    path('servicio_cliente/cliente/<str:cliente_id>', servicio_cliente_views.sac_ficha_cliente, name='sac ficha cliente'),
    path('servicio_cliente/pqrs/<proyecto>', servicio_cliente_views.pqrs_lista, name='lista pqrs'),
    path('servicio_cliente/pqrs/<proyecto>/nueva', servicio_cliente_views.pqrs_radicar, name='pqrs radicar'),
    path('servicio_cliente/pqrs/<proyecto>/<int:radicado_id>', servicio_cliente_views.pqrs_detalle, name='pqrs detalle'),
    path('servicio_cliente/escritura/<proyecto>/<adj>', servicio_cliente_views.marcar_hito_view, name='sac marcar hito'),
    path('servicio_cliente/promesa/<proyecto>/<adj>', servicio_cliente_views.actualizar_promesa_view, name='sac actualizar promesa'),
    path('tesoreria/adjudicaciones/<proyecto>',views.lista_adj_recaudos),
    path('tesoreria/interfaces_tesoreria',views.interfaces_bancarias),
    path('cartera/reporte_year/<proyecto>/<año>',views.reporte_cartera),
    path('simulador',views.simulador),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
handler403 = 'andinasoft.views.handler403'
handler500 = 'andinasoft.views.handler500'
