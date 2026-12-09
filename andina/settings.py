import os
from dotenv import load_dotenv

load_dotenv()

OPENAI_API_KEY = os.getenv('OPENAI_API_KEY')

# Webhooks Alegra: usuario para `history_facturas` (opcional; si vacío se usa el primer usuario activo).
ALEGRA_WEBHOOK_HISTORY_USERNAME = os.getenv('ALEGRA_WEBHOOK_HISTORY_USERNAME', '').strip()
_ALEGRA_WH_UID = os.getenv('ALEGRA_WEBHOOK_HISTORY_USER_ID', '').strip()
ALEGRA_WEBHOOK_HISTORY_USER_ID = int(_ALEGRA_WH_UID) if _ALEGRA_WH_UID.isdigit() else None

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def env_bool(name, default=False):
    return os.getenv(name, str(default)).lower() in ('1', 'true', 'yes', 'on')


def env_list(name, default=''):
    raw = os.getenv(name, default)
    return [item.strip() for item in raw.split(',') if item.strip()]

SECRET_KEY = os.getenv('SECRET_KEY')

DEBUG = env_bool('DEBUG', False)
LIVE = env_bool('LIVE', False)
USE_S3_MEDIA = env_bool('USE_S3_MEDIA', False)
MAINTENANCE_MODE = env_bool('MAINTENANCE_MODE', False)

ALLOWED_HOSTS = env_list('ALLOWED_HOSTS', 'localhost,127.0.0.1')
CSRF_TRUSTED_ORIGINS = env_list(
    'CSRF_TRUSTED_ORIGINS',
    'http://localhost:8000,http://127.0.0.1:8000,https://app.somosandina.co,https://andinasoft.somosandina.co'
)

INSTALLED_APPS = [
    'material',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sites',
    'django.contrib.humanize',
    'storages',
    'registration',
    'crispy_forms',
    'tempus_dominus',
    'django_cron',
    'django_crontab',
    'mathfilters',
    'andinasoft',
    'buildingcontrol',
    'crm',
    'accounting',
    'finance',
    'api_auth',
    'mcp_server',
    'alegra_integration',
    'conciliacion_terceros',
    'chatwoot_panel',
    'telefonia',
    'novedades_nomina',
]

TEMPUS_DOMINUS_LOCALIZE = True
TEMPUS_DOMINUS_INCLUDE_ASSETS = True

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'accounting.cierre_caja_middleware.CajaCerradaMiddleware',
]

ROOT_URLCONF = 'andina.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'templates')],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'andina.wsgi.application'

# ─── Database ────────────────────────────────────────────────────────────────

DB_HOST     = os.getenv('DB_HOST')
DB_USER     = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_PORT     = os.getenv('DB_PORT', '3306')

MYSQL_OPTIONS = {
    'init_command': "SET NAMES utf8mb4 COLLATE utf8mb4_general_ci, sql_mode='STRICT_TRANS_TABLES,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION'",
    'connect_timeout': 5,
    'read_timeout': 30,
    'write_timeout': 30,
}

# Alttum tiene sql_mode diferente al resto — respetamos el original
MYSQL_OPTIONS_ALTTUM = {
    'init_command': "SET sql_mode='STRICT_TRANS_TABLES'",
    'connect_timeout': 5,
    'read_timeout': 30,
    'write_timeout': 30,
}

def make_db(name, options=None):
    return {
        'ENGINE': 'django.db.backends.mysql',
        'NAME': name,
        'USER': DB_USER,
        'PASSWORD': DB_PASSWORD,
        'HOST': DB_HOST,
        'PORT': DB_PORT,
        'OPTIONS': options or MYSQL_OPTIONS,
    }

DATABASES = {
    'default':            make_db(os.getenv('DB_NAME',         'developer_web')),
    'Sandville Beach':    make_db(os.getenv('DB_SANDVILLE',    'developer_sandville')),
    'Perla del Mar':      make_db(os.getenv('DB_PERLA',        'developer_sandvilledelmar')),
    'Sandville del Sol':  make_db(os.getenv('DB_SANDVILLESOL', 'developer_sandvilledelsol')),
    'Vegas de Venecia':   make_db(os.getenv('DB_VENECIA',      'developer_venecia')),
    'Tesoro Escondido':   make_db(os.getenv('DB_TESORO',       'developer_tesoro_escondido')),
    'Sotavento':          make_db(os.getenv('DB_SOTAVENTO',    'developer_sotavento')),
    'Carmelo Reservado':  make_db(os.getenv('DB_CARMELO',      'developer_carmeloreservado')),
    'Fractal':            make_db(os.getenv('DB_FRACTAL',      'developer_fractal')),
    'Alttum':             make_db(os.getenv('DB_ALTTUM',       'developer_alttum'), MYSQL_OPTIONS_ALTTUM),
    'Casas de Verano':    make_db(os.getenv('DB_CASASVERANO',  'developer_casasdeverano')),
    'Oasis':              make_db(os.getenv('DB_OASIS',        'developer_oasis')),
}

# ─── Auth ────────────────────────────────────────────────────────────────────

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# ─── Internacionalización ─────────────────────────────────────────────────────

LANGUAGE_CODE = 'es-co'
TIME_ZONE = 'America/Bogota'
USE_I18N = True
USE_L10N = True
USE_THOUSAND_SEPARATOR = True
USE_TZ = True
DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'

# ─── Static & Media ───────────────────────────────────────────────────────────

STATIC_URL = '/static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'static_files')
STATICFILES_DIRS = [os.path.join(BASE_DIR, 'static_pro', 'static')]

if DEBUG:
    STATICFILES_STORAGE = 'whitenoise.storage.CompressedStaticFilesStorage'
else:
    STATICFILES_STORAGE = 'andina.staticfiles_storage.NonStrictCompressedManifestStaticFilesStorage'

MEDIA_URL = '/media/'
MEDIA_ROOT = os.path.join(BASE_DIR, 'static_media')

AWS_ACCESS_KEY_ID = os.getenv('AWS_ACCESS_KEY_ID')
AWS_SECRET_ACCESS_KEY = os.getenv('AWS_SECRET_ACCESS_KEY')
AWS_STORAGE_BUCKET_NAME = os.getenv('AWS_STORAGE_BUCKET_NAME')
AWS_PUBLIC_BUCKET_NAME = os.getenv('AWS_PUBLIC_BUCKET_NAME', AWS_STORAGE_BUCKET_NAME)
AWS_S3_ENDPOINT_URL = os.getenv('AWS_S3_ENDPOINT_URL', 'https://storages.somosandina.co')
AWS_S3_REGION_NAME = os.getenv('AWS_S3_REGION_NAME', 'us-east-1')
AWS_S3_ADDRESSING_STYLE = os.getenv('AWS_S3_ADDRESSING_STYLE', 'path')
AWS_QUERYSTRING_AUTH = env_bool('AWS_QUERYSTRING_AUTH', True)
AWS_S3_SIGNATURE_VERSION = os.getenv('AWS_S3_SIGNATURE_VERSION', 's3v4')
AWS_QUERYSTRING_EXPIRE = int(os.getenv('AWS_QUERYSTRING_EXPIRE', 3600))
AWS_DEFAULT_ACL = None

if USE_S3_MEDIA:
    DEFAULT_FILE_STORAGE = 'andina.storage_backends.PrivateMediaStorage'

# ─── Cron ────────────────────────────────────────────────────────────────────

CRON_CLASSES = [
    'andinasoft.cron_jobs.job_cartera',
]

CRONJOBS = [
    ('*/5 * * * *', 'andinasoft.cron_jobs.ejemplo_job'),
    ('0 3 * * *', 'django.core.management.call_command', ['cleanup_tmp_files', '--hours', '24']),
]

# ─── Email ───────────────────────────────────────────────────────────────────

EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST          = os.getenv('EMAIL_HOST')
EMAIL_PORT          = int(os.getenv('EMAIL_PORT', 587))
EMAIL_USE_TLS       = os.getenv('EMAIL_USE_TLS', 'False') == 'True'
EMAIL_HOST_USER     = os.getenv('EMAIL_HOST_USER')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD')
# Sin timeout, un SMTP que no contesta deja la peticion colgada hasta que nginx da 504.
EMAIL_TIMEOUT       = int(os.getenv('EMAIL_TIMEOUT', 20))
DEFAULT_FROM_EMAIL  = os.getenv('DEFAULT_FROM_EMAIL')
SERVER_EMAIL        = os.getenv('SERVER_EMAIL', DEFAULT_FROM_EMAIL)

ADMINS = []
_admins_raw = os.getenv('ADMINS', '').strip()
if _admins_raw:
    for admin in _admins_raw.split(','):
        admin = admin.strip()
        if not admin:
            continue
        if ':' in admin:
            name, email = admin.split(':', 1)
            ADMINS.append((name.strip() or email.strip(), email.strip()))
        else:
            ADMINS.append((admin, admin))

# ─── Auth / Registration ──────────────────────────────────────────────────────

LOGIN_REDIRECT_URL = '/welcome'
CRISPY_ALLOWED_TEMPLATE_PACKS = 'bootstrap4'
CRISPY_TEMPLATE_PACK = 'bootstrap4'
ACCOUNT_ACTIVATION_DAYS = 7
REGISTRATION_AUTO_LOGIN = True
SITE_ID = 1

# ─── Panel de Chatwoot (Dashboard App) ───────────────────────────────────────

# Origen exacto de Chatwoot (https://chat.ejemplo.com): único sitio que puede embeber el panel.
CHATWOOT_ORIGIN = os.getenv('CHATWOOT_ORIGIN', '').strip().rstrip('/')
# La conexión del panel vence tras estos días sin uso.
CHATWOOT_PANEL_TOKEN_IDLE_DAYS = int(os.getenv('CHATWOOT_PANEL_TOKEN_IDLE_DAYS', '5'))
CHATWOOT_PANEL_RATE_LIMIT = int(os.getenv('CHATWOOT_PANEL_RATE_LIMIT', '120'))
# API de Chatwoot (solo servidor) para guardar la cédula en el contacto. Vacío = no escribe en Chatwoot.
CHATWOOT_API_URL = os.getenv('CHATWOOT_API_URL', '').strip().rstrip('/')
CHATWOOT_API_TOKEN = os.getenv('CHATWOOT_API_TOKEN', '').strip()
# Links de pago Wompi desde el panel. Llaves privadas por comercio: "alias=prv_prod_...;alias2=prv_prod_...".
# El alias se asigna a los proyectos en Admin → Panel de Chatwoot → Comercios Wompi. prv_test_ = sandbox.
WOMPI_LLAVES_PRIVADAS = os.getenv('WOMPI_LLAVES_PRIVADAS', '').strip()
WOMPI_LINK_VIGENCIA_HORAS = int(os.getenv('WOMPI_LINK_VIGENCIA_HORAS', '72'))
WOMPI_LINK_VALOR_MINIMO = int(os.getenv('WOMPI_LINK_VALOR_MINIMO', '1500'))
WOMPI_LINK_REDIRECT_URL = os.getenv('WOMPI_LINK_REDIRECT_URL', '').strip()

# ─── Telefonía: llamadas salientes desde el panel de Chatwoot (Twilio) ───────
# Ver docs/telefonia.md. Sin estos valores el botón Llamar avisa que falta configurar.
TWILIO_ACCOUNT_SID = os.getenv('TWILIO_ACCOUNT_SID', '').strip()
TWILIO_AUTH_TOKEN = os.getenv('TWILIO_AUTH_TOKEN', '').strip()  # valida la firma de los webhooks
TWILIO_API_KEY_SID = os.getenv('TWILIO_API_KEY_SID', '').strip()  # firma los tokens del softphone
TWILIO_API_KEY_SECRET = os.getenv('TWILIO_API_KEY_SECRET', '').strip()
TWILIO_TWIML_APP_SID = os.getenv('TWILIO_TWIML_APP_SID', '').strip()
TWILIO_VOICE_SDK_URL = os.getenv('TWILIO_VOICE_SDK_URL', '').strip()
# Número que ve el cliente (E.164, +57…): un número de Twilio o uno verificado en Twilio.
TELEFONIA_CALLER_ID = os.getenv('TELEFONIA_CALLER_ID', '').strip()
TELEFONIA_GRABAR = env_bool('TELEFONIA_GRABAR', False)
TELEFONIA_MAX_LLAMADAS_HORA = int(os.getenv('TELEFONIA_MAX_LLAMADAS_HORA', '40'))
TELEFONIA_DURACION_MAXIMA = int(os.getenv('TELEFONIA_DURACION_MAXIMA', '3600'))
# URL pública con la que Twilio llama a Andinasoft (para validar la firma). Vacío = ANDINA_PUBLIC_BASE_URL.
TELEFONIA_PUBLIC_BASE_URL = os.getenv('TELEFONIA_PUBLIC_BASE_URL', '').strip().rstrip('/')

# ─── Directorios ─────────────────────────────────────────────────────────────

if LIVE:
    DIR_DOCS      = MEDIA_ROOT + '/docs_andinasoft'
    DIR_EXPORT    = MEDIA_ROOT + '/tmp/'
    DIR_DOWNLOADS = MEDIA_URL + 'tmp/'
else:
    DIR_DOCS      = MEDIA_ROOT + '/'
    DIR_EXPORT    = MEDIA_ROOT + '/'
    DIR_DOWNLOADS = '/media/'

# ─── N8N Webhooks ─────────────────────────────────────────────────────────────

_n8n_base_default = 'https://n8n.2asoft.tech' if LIVE else 'http://localhost:5678'
N8N_BASE_URL = os.getenv('N8N_BASE_URL', _n8n_base_default).rstrip('/')
N8N_WEBHOOK_UPLOAD_MOVEMENTS = os.getenv(
    'N8N_WEBHOOK_UPLOAD_MOVEMENTS',
    f'{N8N_BASE_URL}/webhook/upload-movements'
)
N8N_WEBHOOK_WOMPI_COUNT = os.getenv(
    'N8N_WEBHOOK_WOMPI_COUNT',
    f'{N8N_BASE_URL}/webhook/wompi-count'
)
N8N_WEBHOOK_PLINK_COUNT = os.getenv(
    'N8N_WEBHOOK_PLINK_COUNT',
    f'{N8N_BASE_URL}/webhook/plink-count'
)
N8N_WEBHOOK_ALEGRA_GASTO_PENDIENTE_ASIGNACION = os.getenv(
    'N8N_WEBHOOK_ALEGRA_GASTO_PENDIENTE_ASIGNACION',
    f'{N8N_BASE_URL}/webhook/alegra-gasto-pendiente-asignacion',
)
N8N_WEBHOOK_ALEGRA_GASTO_PENDIENTE_APROBACION = os.getenv(
    'N8N_WEBHOOK_ALEGRA_GASTO_PENDIENTE_APROBACION',
    f'{N8N_BASE_URL}/webhook/alegra-gasto-pendiente-aprobacion',
)
N8N_ALEGRA_NOTIFICATIONS_ENABLED = env_bool('N8N_ALEGRA_NOTIFICATIONS_ENABLED', LIVE)
# Si True, intenta GET Alegra /bills/{id} antes del POST n8n para incluir soporte_pdf_url (más lento).
N8N_ALEGRA_ENSURE_SOPORTE_BEFORE_NOTIFY = env_bool('N8N_ALEGRA_ENSURE_SOPORTE_BEFORE_NOTIFY', False)
N8N_WEBHOOK_SAC_COMPROMISO = os.getenv(
    'N8N_WEBHOOK_SAC_COMPROMISO',
    f'{N8N_BASE_URL}/webhook/sac-compromiso',
)
N8N_SAC_NOTIFICATIONS_ENABLED = env_bool('N8N_SAC_NOTIFICATIONS_ENABLED', LIVE)
# Novaciones: por aprobar (aprobadores), devuelta / aprobada / rechazada (solicitante).
N8N_WEBHOOK_NOVACION = os.getenv(
    'N8N_WEBHOOK_NOVACION',
    f'{N8N_BASE_URL}/webhook/novacion',
)
N8N_NOVACION_NOTIFICATIONS_ENABLED = env_bool('N8N_NOVACION_NOTIFICATIONS_ENABLED', LIVE)
ANDINA_PUBLIC_BASE_URL = os.getenv('ANDINA_PUBLIC_BASE_URL', '').rstrip('/')
# Token para llamar webhooks n8n (upload movimientos, gastos Alegra, etc.): header Authorization
N8N_WEBHOOK_AUTH_TOKEN = os.getenv('N8N_WEBHOOK_AUTH_TOKEN', os.getenv('N8N_API_TOKEN', '')).strip()
N8N_WEBHOOK_AUTH_PREFIX = os.getenv('N8N_WEBHOOK_AUTH_PREFIX', 'Bearer').strip() or 'Bearer'
# Entrante: n8n → Andina (aprobar gasto). Alternativa: Authorization: Token <APIToken en Admin>
N8N_WEBHOOK_GASTO_APROBACION_SECRET = os.getenv('N8N_WEBHOOK_GASTO_APROBACION_SECRET', '').strip()
# Links de un clic (WhatsApp): firma HMAC; default = secret webhook o SECRET_KEY
GASTO_APROBACION_LINK_SECRET = os.getenv('GASTO_APROBACION_LINK_SECRET', '').strip()
GASTO_APROBACION_LINK_MAX_AGE = int(os.getenv('GASTO_APROBACION_LINK_MAX_AGE', str(72 * 3600)))
GASTO_APROBACION_ATRASO_HORAS = int(os.getenv('GASTO_APROBACION_ATRASO_HORAS', '24'))

# ─── Logging ──────────────────────────────────────────────────────────────────

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
        'django.request': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
        'django.db.backends': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
        'mcp_server': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'alegra_integration': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
