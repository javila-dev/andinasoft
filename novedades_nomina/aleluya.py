"""Cliente minimo de la API de Aleluya (antes Nominapp) para novedades de nomina.

Docs: https://docs.aleluya.com/docs/guides/register_novelties
Se autentica con Bearer (dura 8 h) y lo guarda en el cache de Django.
"""
import base64
import logging

import requests
from django.core.cache import cache

from apis.nominapp.nominapp_api import ALELUYA_API_TOKEN, ALELUYA_USER

logger = logging.getLogger(__name__)

BASE = 'https://api.aleluya.com/v1'
TIMEOUT = 30
_CACHE_TOKEN = 'aleluya:bearer'

# Mensajes de Aleluya traducidos a algo que entienda quien aprueba.
_ERRORES = {
    '0101': 'Aleluya no acepta este tipo de novedad para este empleado o en estas fechas.',
    '0102': 'Falta una fecha.',
    '0144': 'Las fechas se cruzan con otra novedad que ya está registrada en Aleluya para este empleado.',
}


class AleluyaError(Exception):
    def __init__(self, mensaje, status=None, detalle=''):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status
        self.detalle = detalle


def _mensaje_error(resp):
    try:
        cuerpo = resp.json()
    except ValueError:
        return f'Aleluya respondió con un error ({resp.status_code}).'
    errores = cuerpo.get('error') or cuerpo.get('errors') or []
    if isinstance(errores, dict):
        errores = [errores]
    textos = []
    for e in errores if isinstance(errores, list) else []:
        if not isinstance(e, dict):
            textos.append(str(e))
            continue
        codigo = str(e.get('code') or '')
        textos.append(_ERRORES.get(codigo) or e.get('message') or e.get('detail') or codigo)
    if textos:
        return ' '.join(t for t in textos if t)
    return cuerpo.get('message') or f'Aleluya respondió con un error ({resp.status_code}).'


def _token(renovar=False):
    if not renovar:
        tok = cache.get(_CACHE_TOKEN)
        if tok:
            return tok
    auth = base64.b64encode(f'{ALELUYA_USER}:{ALELUYA_API_TOKEN}'.encode()).decode()
    try:
        resp = requests.post(
            f'{BASE}/sessions',
            headers={'Authorization': f'Basic {auth}', 'Accept': 'application/json',
                     'Content-Type': 'application/json'},
            json={'auth_type': 'bearer'},
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise AleluyaError('No pudimos conectarnos con Aleluya. Inténtalo de nuevo en unos minutos.', detalle=str(exc))
    if resp.status_code >= 400:
        raise AleluyaError('Aleluya no aceptó las credenciales de la API.', resp.status_code, resp.text[:500])
    tok = (resp.json().get('data') or {}).get('api_access_token')
    if not tok:
        raise AleluyaError('Aleluya no entregó el token de acceso.', resp.status_code, resp.text[:500])
    cache.set(_CACHE_TOKEN, tok, 7 * 3600)
    return tok


def _llamar(metodo, ruta, **kwargs):
    resp = None
    for intento in range(2):
        headers = {'Accept': 'application/json', 'Authorization': f'Bearer {_token(renovar=intento == 1)}'}
        if 'json' in kwargs:
            headers['Content-Type'] = 'application/json'
        try:
            resp = requests.request(metodo, BASE + ruta, headers=headers, timeout=TIMEOUT, **kwargs)
        except requests.RequestException as exc:
            raise AleluyaError('No pudimos conectarnos con Aleluya. Inténtalo de nuevo en unos minutos.', detalle=str(exc))
        if resp.status_code != 401:
            break
    if resp.status_code >= 400:
        logger.warning('Aleluya %s %s -> %s %s', metodo, ruta, resp.status_code, resp.text[:500])
        raise AleluyaError(_mensaje_error(resp), resp.status_code, resp.text[:1000])
    return resp.json() if resp.content else {}


def _paginado(ruta, clave=None):
    """Recorre todas las paginas (Aleluya entrega maximo 50 por pagina)."""
    sep = '&' if '?' in ruta else '?'
    pagina, filas = 1, []
    while True:
        cuerpo = _llamar('GET', f'{ruta}{sep}per_page=50&page={pagina}')
        datos = cuerpo.get('data') or []
        if clave:
            datos = datos.get(clave) or []
        filas.extend(datos)
        total = (cuerpo.get('filters') or {}).get('total_records') or 0
        if not datos or len(filas) >= total:
            return filas
        pagina += 1


# --- Consultas ---------------------------------------------------------------

def empresas():
    return _llamar('GET', '/companies?filter=active').get('data') or []


def trabajadores(company_id):
    return _paginado(f'/{company_id}/workers?filter=active')


def periodo_actual(company_id):
    try:
        return _llamar('GET', f'/{company_id}/current_period').get('data') or {}
    except AleluyaError as exc:
        if exc.status == 404:
            raise AleluyaError('No hay una quincena abierta en Aleluya. Abre el periodo allá y vuelve a intentar.', 404)
        raise


def nomina_del_trabajador(company_id, period_id, worker_id):
    for nomina in _paginado(f'/{company_id}/payrolls?period_id={period_id}', clave='payrolls'):
        if nomina.get('worker_id') == worker_id:
            return nomina
    return None


def conceptos_horas(company_id, period_id):
    datos = _llamar('GET', f'/{company_id}/payroll_concepts?category=overtime&period_id={period_id}').get('data') or {}
    return {c['coded_name']: c['id'] for grupo in datos.values() if isinstance(grupo, list) for c in grupo}


def conceptos_ausencias(company_id, dia_inicial):
    datos = _llamar(
        'GET',
        f'/{company_id}/payroll_concepts?category=novelties&contract_category=employee'
        f'&novelty_initial_day={dia_inicial.isoformat()}',
    ).get('data') or {}
    return {c['coded_name']: c['id'] for grupo in datos.values() if isinstance(grupo, list) for c in grupo}


def horas_registradas(company_id, payroll_id):
    return _llamar('GET', f'/{company_id}/payrolls/{payroll_id}/overtime_items').get('data') or []


# --- Escritura ---------------------------------------------------------------

def guardar_horas(company_id, payroll_id, items):
    """items: [{'payroll_concept_id': uuid, 'quantity': horas}]. La cantidad REEMPLAZA la que haya."""
    return _llamar('PUT', f'/{company_id}/payrolls/{payroll_id}/overtime_items', json={'items': items})


def agregar_ausencia(company_id, payroll_id, concept_id, dia_inicial, dia_final):
    return _llamar('PUT', f'/{company_id}/payrolls/{payroll_id}/novelties', json={'novelties': [{
        'payroll_concept_id': concept_id,
        'initial_day': dia_inicial.isoformat(),
        'end_day': dia_final.isoformat(),
    }]})
