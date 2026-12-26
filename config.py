import os
from dotenv import load_dotenv

load_dotenv()

class Config:
    # Flask Configuration
    SECRET_KEY = os.environ['FLASK_SECRET_KEY']
    
    # Session Configuration
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'None'
    PERMANENT_SESSION_LIFETIME = 3600  # 1 hour
    
    # Supabase Configuration (Main)
    SUPABASE_URL = os.getenv('SUPABASE_URL')
    SUPABASE_KEY = os.getenv('SUPABASE_KEY')
    
    # DGMTS Static Supabase — still used by /api/dgmts-static/send-mail (unchanged).
    DGMTS_STATIC_SUPABASE_URL = os.getenv('DGMTS_STATIC_SUPABASE_URL')
    DGMTS_STATIC_SUPABASE_KEY = os.getenv('DGMTS_STATIC_SUPABASE_KEY') or os.getenv(
        'DGMTS_STATIC_SUPABASE_PASSWORD'
    )  # some .env files used the wrong name; value is the anon/service key

    # Migration only: local Postgres for /api/dgmts-static/data, /media, /functions/notify-subscribers
    STATIC_DB_HOST = os.getenv('STATIC_DB_HOST', '127.0.0.1')
    STATIC_DB_PORT = int(os.getenv('STATIC_DB_PORT', '5432'))
    STATIC_DB_NAME = os.getenv('STATIC_DB_NAME', 'dgmts_static_db')
    STATIC_DB_USER = os.getenv('STATIC_DB_USER', 'dgmts_static_user')
    STATIC_DB_PASSWORD = os.getenv('STATIC_DB_PASSWORD')

    # Public base URL of this Flask app (used for public media URLs, no trailing slash)
    STATIC_APP_PUBLIC_BASE = os.getenv('STATIC_APP_PUBLIC_BASE', 'https://imsite.dullesgeotechnical.com')

    # Imsite instrumentation DB — local copy of Supabase xmhiocoinswgxvqokuzd (dgmts_db).
    # Used by /api/imsite/* CRUD. App services may still use SUPABASE_* until full cutover.
    IMSITE_DB_HOST = os.getenv('IMSITE_DB_HOST', '127.0.0.1')
    IMSITE_DB_PORT = int(os.getenv('IMSITE_DB_PORT', '5432'))
    IMSITE_DB_NAME = os.getenv('IMSITE_DB_NAME', 'dgmts_db')
    IMSITE_DB_USER = os.getenv('IMSITE_DB_USER', 'dgmts_user')
    IMSITE_DB_PASSWORD = os.getenv('IMSITE_DB_PASSWORD')


    # On-disk store for public uploaded images (replaces Supabase Storage buckets)
    STATIC_MEDIA_DIR = os.getenv('STATIC_MEDIA_DIR', 'static_media')

    BLOG_BASE_URL = os.getenv('BLOG_BASE_URL', 'https://dullesgeotechnical.com/blog')
    ADMIN_EMAIL = os.getenv('ADMIN_EMAIL', 'info@dullesgeotechnical.com')
    
    # JWT Configuration
    JWT_SECRET = os.environ['FLASK_SECRET_KEY']
    JWT_ALGORITHM = 'HS256'
    JWT_EXP_DELTA_SECONDS = 3600
    
    # Email Configuration - Using Gmail SMTP
    SMTP_SERVER = 'smtp.gmail.com'
    SMTP_PORT = 465
    EMAIL_USERNAME = os.environ['EMAIL_USERNAME']
    EMAIL_PASSWORD = os.environ['EMAIL_PASSWORD']
    
    # Microsoft 365 configuration (commented out for now)
    # SMTP_SERVER = os.getenv('SMTP_SERVER', 'smtp.office365.com')
    # SMTP_PORT = int(os.getenv('SMTP_PORT', '587'))
    # EMAIL_USERNAME = os.getenv('EMAIL_USERNAME', 'instrumentation@dullesgeotechnical.com')
    # EMAIL_PASSWORD = os.getenv('EMAIL_PASSWORD', 'DGMTS@14155')
    
    # Microsoft Graph mail (certificate-based, sends as the DGMTS notifications mailbox).
    # Off until GRAPH_MAIL_ENABLED=true; when on, EVERY backend email goes through it. See services/graph_mailer.py.
    GRAPH_MAIL_ENABLED = os.getenv('GRAPH_MAIL_ENABLED', 'false').lower() == 'true'
    GRAPH_MAIL_TENANT_ID = os.getenv('GRAPH_MAIL_TENANT_ID')
    GRAPH_MAIL_CLIENT_ID = os.getenv('GRAPH_MAIL_CLIENT_ID')
    GRAPH_MAIL_SENDER = os.getenv('GRAPH_MAIL_SENDER', 'notification@dullesgeotechnical.com')
    GRAPH_MAIL_SENDER_NAME = os.getenv('GRAPH_MAIL_SENDER_NAME', 'DGMTS Notifications')
    GRAPH_MAIL_KEY_PATH = os.getenv('GRAPH_MAIL_KEY_PATH', '/etc/dgmts-notifications/dgmts-notifications.key')
    GRAPH_MAIL_CERT_PATH = os.getenv('GRAPH_MAIL_CERT_PATH', '/etc/dgmts-notifications/dgmts-notifications.crt')
    GRAPH_MAIL_CERT_THUMBPRINT = os.getenv('GRAPH_MAIL_CERT_THUMBPRINT', '')   # empty: computed from the .crt
    GRAPH_MAIL_SAVE_TO_SENT = os.getenv('GRAPH_MAIL_SAVE_TO_SENT', 'false').lower() == 'true'
    # If Graph fails, also try the old SMTP mailboxes? Default NO, so mail never leaves from another address.
    GRAPH_MAIL_FALLBACK_SMTP = os.getenv('GRAPH_MAIL_FALLBACK_SMTP', 'false').lower() == 'true'
    GRAPH_MAIL_ALERT_EMAILS = os.getenv('GRAPH_MAIL_ALERT_EMAILS', '')           # empty: ADMIN_EMAIL
    GRAPH_MAIL_MAX_ATTEMPTS = int(os.getenv('GRAPH_MAIL_MAX_ATTEMPTS', '3'))

    # Sensor API Configuration
    SENSOR_API_BASE = "https://loadsensing.wocs3.com/30846/dataserver/api/v1/data/nodes"
    SENSOR_USERNAME = "admin"
    SENSOR_PASSWORD = "oNg9ahy3m"
    SENSOR_NODES = [142939, 143969]
    
    # Mapping from node_id to instrument_id for tiltmeters
    NODE_TO_INSTRUMENT_ID = {142939: "TILT-142939", 143969: "TILT-143969"}
    
    # Rock Seismograph Configuration (keeping for backward compatibility)
    ROCK_SEISMOGRAPH_INSTRUMENTS = {
        'ROCKSMG-1': {
            'name': 'Rock Seismograph',
            'project_id': 25304,
            'project_name': 'Yellow Line ANC'
        },
        'ROCKSMG-2': {
            'name': 'Rock Seismograph',
            'project_id': 25304,
            'project_name': 'Yellow Line ANC'
        }
    }
    
    # Syscom API Configuration
    SYSCOM_API_KEY = os.getenv('SYSCOM_API_KEY')
    
    # Authorize.net Configuration
    AUTHORIZE_NET_API_LOGIN_ID = os.getenv('AUTHORIZE_NET_API_LOGIN_ID')
    AUTHORIZE_NET_TRANSACTION_KEY = os.getenv('AUTHORIZE_NET_TRANSACTION_KEY')
    AUTHORIZE_NET_SANDBOX = os.getenv('AUTHORIZE_NET_SANDBOX', 'false').lower() == 'true'  # Default to production
    
    # ------------------------------------------------------------------
    # Inventory & Purchase Management module (fully isolated, additive).
    # Nothing above this block references these fields. Safe to remove the
    # whole block + the inventory blueprint registration to disable the module.
    # ------------------------------------------------------------------

    # Toggle the entire Inventory module without a code change.
    INVENTORY_MODULE_ENABLED = os.getenv('INVENTORY_MODULE_ENABLED', 'true').lower() == 'true'

    # Inventory DB: lives in the SAME Postgres instance as the static DB, but in
    # a dedicated `inventory` schema reached through its own role + pool.
    INVENTORY_DB_HOST = os.getenv('INVENTORY_DB_HOST', os.getenv('STATIC_DB_HOST', '127.0.0.1'))
    INVENTORY_DB_PORT = int(os.getenv('INVENTORY_DB_PORT', os.getenv('STATIC_DB_PORT', '5432')))
    INVENTORY_DB_NAME = os.getenv('INVENTORY_DB_NAME', os.getenv('STATIC_DB_NAME', 'dgmts_static_db'))
    INVENTORY_DB_USER = os.getenv('INVENTORY_DB_USER', 'dgmts_inventory_user')
    INVENTORY_DB_PASSWORD = os.getenv('INVENTORY_DB_PASSWORD')
    INVENTORY_DB_SCHEMA = os.getenv('INVENTORY_DB_SCHEMA', 'inventory')

    # Microsoft SSO directory API — used to validate the frontend's bearer token
    # (GET {base}/user/me) and to sync the employee/department directory cache.
    INVENTORY_MS_API_BASE_URL = os.getenv(
        'INVENTORY_MS_API_BASE_URL', 'https://ms.dullesgeotechnical.com/api/v2'
    )
    # Optional fallback bearer for server-side directory sync when no user token.
    INVENTORY_MS_FALLBACK_BEARER = os.getenv('INVENTORY_MS_FALLBACK_BEARER')

    # Emails allowed full inventory-admin access (Roles tab + admin-only APIs).
    # Comma-separated; mirrors the frontend allowlist.
    INVENTORY_ADMIN_EMAILS = [
        e.strip().lower()
        for e in os.getenv(
            'INVENTORY_ADMIN_EMAILS',
            'admin@gmail.com,iaziz@dullesgeotechnical.com,qhaider@dullesgeotechnical.com',
        ).split(',')
        if e.strip()
    ]

    # Signed token secret for PO email-action links (approve/reject via email).
    INVENTORY_PO_EMAIL_ACTION_SECRET = os.getenv('INVENTORY_PO_EMAIL_ACTION_SECRET')

    # Shared secret for trusted server-to-server calls from the Next.js backend
    # (email-action routes have no user MS token). Sent as X-Inventory-Internal-Secret.
    INVENTORY_INTERNAL_SECRET = (
        os.getenv('INVENTORY_INTERNAL_SECRET')
        or os.getenv('INVENTORY_PO_EMAIL_ACTION_SECRET')
    )

    # Public base URL of the Inventory frontend (for links inside emails).
    INVENTORY_APP_PUBLIC_BASE = os.getenv(
        'INVENTORY_APP_PUBLIC_BASE', 'https://dgmts-imsite.dullesgeotechnical.com'
    )

    # Public origin of THIS backend; used for approve/reject/order-placed links
    # inside PO emails (those links now hit the backend directly).
    INVENTORY_API_PUBLIC_BASE = os.getenv(
        'INVENTORY_API_PUBLIC_BASE', 'https://imsite.dullesgeotechnical.com'
    )

    # Optional comma-separated override for the accounts "order placed" recipients.
    ORDER_PLACED_NOTIFY_EMAILS = os.getenv('ORDER_PLACED_NOTIFY_EMAILS', '')
    # Consumable Inventory: who is emailed when an item reaches its minimum quantity.
    INVENTORY_LOW_STOCK_NOTIFY_EMAILS = os.getenv(
        'INVENTORY_LOW_STOCK_NOTIFY_EMAILS',
        'iaziz@dullesgeotechnical.com,qhaider@dullesgeotechnical.com',
    )

    # Inventory SMTP (custom mail system) — isolated from the module above.
    INVENTORY_SMTP_HOST = os.getenv('INVENTORY_SMTP_HOST')
    INVENTORY_SMTP_PORT = int(os.getenv('INVENTORY_SMTP_PORT', '465'))
    INVENTORY_SMTP_USE_SSL = os.getenv('INVENTORY_SMTP_USE_SSL', 'true').lower() == 'true'
    INVENTORY_SMTP_USERNAME = os.getenv('INVENTORY_SMTP_USERNAME')
    INVENTORY_SMTP_PASSWORD = os.getenv('INVENTORY_SMTP_PASSWORD')
    INVENTORY_SMTP_FROM = os.getenv('INVENTORY_SMTP_FROM') or os.getenv('INVENTORY_SMTP_USERNAME')

    # ------------------------------------------------------------------
    # Projects Directory module (isolated, mirrors the inventory module).
    # Lives in a dedicated `projects` schema of the same Postgres database,
    # reached through its own role + pool. Routes: /api/projects/*
    # ------------------------------------------------------------------
    PROJECTS_MODULE_ENABLED = os.getenv('PROJECTS_MODULE_ENABLED', 'true').lower() == 'true'
    PROJECTS_DB_HOST = os.getenv('PROJECTS_DB_HOST', os.getenv('STATIC_DB_HOST', '127.0.0.1'))
    PROJECTS_DB_PORT = int(os.getenv('PROJECTS_DB_PORT', os.getenv('STATIC_DB_PORT', '5432')))
    PROJECTS_DB_NAME = os.getenv('PROJECTS_DB_NAME', os.getenv('STATIC_DB_NAME', 'dgmts_static_db'))
    PROJECTS_DB_USER = os.getenv('PROJECTS_DB_USER', 'dgmts_projects_user')
    PROJECTS_DB_PASSWORD = os.getenv('PROJECTS_DB_PASSWORD')
    PROJECTS_DB_SCHEMA = os.getenv('PROJECTS_DB_SCHEMA', 'projects')

    # Company login API used to validate the frontend bearer (GET {base}/user/me).
    PROJECTS_MS_API_BASE_URL = os.getenv(
        'PROJECTS_MS_API_BASE_URL',
        os.getenv('INVENTORY_MS_API_BASE_URL', 'https://ms.dullesgeotechnical.com/api/v2'),
    )

    # Always-admin emails for the Projects app (full access + Access page).
    PROJECTS_ADMIN_EMAILS = [
        e.strip().lower()
        for e in os.getenv(
            'PROJECTS_ADMIN_EMAILS',
            'dgmts.project@gmail.com,iaziz@dullesgeotechnical.com,qhaider@dullesgeotechnical.com',
        ).split(',')
        if e.strip()
    ]

    # Temporary "super user" sign-in for the Projects app, used only while the
    # company login cannot yet return to the app. Disabled unless ALL THREE of
    # username/hash/secret are set. Remove them from .env to switch it off.
    PROJECTS_SUPERUSER_USERNAME = os.getenv('PROJECTS_SUPERUSER_USERNAME', 'superuser')
    PROJECTS_SUPERUSER_PASSWORD_HASH = os.getenv('PROJECTS_SUPERUSER_PASSWORD_HASH')
    PROJECTS_SUPERUSER_SECRET = os.getenv('PROJECTS_SUPERUSER_SECRET')
    PROJECTS_SUPERUSER_HOURS = int(os.getenv('PROJECTS_SUPERUSER_HOURS', '8'))

    # Temporary super-user sign-in for the Inventory module (see inventory/superuser.py).
    # Disabled unless BOTH the hash and the secret are set. Acts as INVENTORY_SUPERUSER_EMAIL,
    # which should be one of INVENTORY_ADMIN_EMAILS.
    INVENTORY_SUPERUSER_USERNAME = os.getenv('INVENTORY_SUPERUSER_USERNAME', 'superuser')
    INVENTORY_SUPERUSER_PASSWORD_HASH = os.getenv('INVENTORY_SUPERUSER_PASSWORD_HASH')
    INVENTORY_SUPERUSER_SECRET = os.getenv('INVENTORY_SUPERUSER_SECRET')
    INVENTORY_SUPERUSER_HOURS = int(os.getenv('INVENTORY_SUPERUSER_HOURS', '8'))
    INVENTORY_SUPERUSER_EMAIL = os.getenv('INVENTORY_SUPERUSER_EMAIL', 'admin@gmail.com')

    # ------------------------------------------------------------------
    # Task Manager module (isolated; own schema, role, pool and routes).
    # ------------------------------------------------------------------
    TASKS_MODULE_ENABLED = os.getenv('TASKS_MODULE_ENABLED', 'true').lower() == 'true'
    TASKS_DB_HOST = os.getenv('TASKS_DB_HOST', os.getenv('STATIC_DB_HOST', '127.0.0.1'))
    TASKS_DB_PORT = int(os.getenv('TASKS_DB_PORT', os.getenv('STATIC_DB_PORT', '5432')))
    TASKS_DB_NAME = os.getenv('TASKS_DB_NAME', os.getenv('STATIC_DB_NAME', 'dgmts_static_db'))
    TASKS_DB_USER = os.getenv('TASKS_DB_USER', 'dgmts_tasks_user')
    # Same password as the inventory role unless TASKS_DB_PASSWORD is set (the role itself stays separate).
    TASKS_DB_PASSWORD = os.getenv('TASKS_DB_PASSWORD', os.getenv('INVENTORY_DB_PASSWORD'))
    TASKS_DB_SCHEMA = os.getenv('TASKS_DB_SCHEMA', 'tasks')

    # Company login: the app sends the MS token; we confirm it with MS /user/me.
    TASKS_MS_API_BASE_URL = os.getenv(
        'TASKS_MS_API_BASE_URL',
        os.getenv('INVENTORY_MS_API_BASE_URL', 'https://ms.dullesgeotechnical.com/api/v2'),
    )
    # Signs the session token handed out by the login-id/password sign-in.
    TASKS_SESSION_SECRET = os.getenv('TASKS_SESSION_SECRET')
    TASKS_SESSION_DAYS = int(os.getenv('TASKS_SESSION_DAYS', '7'))
    # When true, only accounts created by an admin (admin + test users) may use the
    # password form; directory employees must come in through the company login.
    TASKS_PASSWORD_LOGIN_ADMIN_ONLY = os.getenv('TASKS_PASSWORD_LOGIN_ADMIN_ONLY', 'false').lower() == 'true'
    # Company-login accounts that get the Admin tab (comma separated emails).
    TASKS_ADMIN_EMAILS = [
        e.strip().lower()
        for e in os.getenv(
            'TASKS_ADMIN_EMAILS',
            'admin@gmail.com,iaziz@dullesgeotechnical.com,qhaider@dullesgeotechnical.com',
        ).split(',')
        if e.strip()
    ]

    # Public URL of the static Task Manager site (used for links inside emails).
    TASKS_APP_PUBLIC_BASE = os.getenv('TASKS_APP_PUBLIC_BASE', 'https://tasks.dullesgeotechnical.com')
    TASKS_COMPANY_TIMEZONE = os.getenv('TASKS_COMPANY_TIMEZONE', 'America/New_York')

    # Outgoing mail: uses the same SMTP account as the inventory module unless TASKS_SMTP_* is set.
    TASKS_SMTP_HOST = os.getenv('TASKS_SMTP_HOST', os.getenv('INVENTORY_SMTP_HOST'))
    TASKS_SMTP_PORT = int(os.getenv('TASKS_SMTP_PORT', os.getenv('INVENTORY_SMTP_PORT', '465')))
    TASKS_SMTP_USE_SSL = os.getenv('TASKS_SMTP_USE_SSL', os.getenv('INVENTORY_SMTP_USE_SSL', 'true')).lower() == 'true'
    TASKS_SMTP_USERNAME = os.getenv('TASKS_SMTP_USERNAME', os.getenv('INVENTORY_SMTP_USERNAME'))
    TASKS_SMTP_PASSWORD = os.getenv('TASKS_SMTP_PASSWORD', os.getenv('INVENTORY_SMTP_PASSWORD'))
    TASKS_SMTP_FROM = (
        os.getenv('TASKS_SMTP_FROM') or os.getenv('INVENTORY_SMTP_FROM')
        or TASKS_SMTP_USERNAME
    )

    # Employee directory feed. Empty = read the inventory module's directory table directly (no HTTP,
    # so it also works from a request on a single gunicorn worker). Set a URL to use a different feed.
    TASKS_EMPLOYEES_SOURCE_URL = os.getenv('TASKS_EMPLOYEES_SOURCE_URL', '')

    # Background jobs inside the Flask process: send queued emails, hourly employee
    # sync, 8am due-date digest. Only one gunicorn worker runs them.
    TASKS_JOBS_ENABLED = os.getenv('TASKS_JOBS_ENABLED', 'true').lower() == 'true'
    TASKS_OUTBOX_INTERVAL_SECONDS = int(os.getenv('TASKS_OUTBOX_INTERVAL_SECONDS', '30'))
    TASKS_EMPLOYEE_SYNC_MINUTES = int(os.getenv('TASKS_EMPLOYEE_SYNC_MINUTES', '60'))

    # Files attached to project notes are stored in the database (bytea).
    PROJECTS_MAX_FILE_MB = int(os.getenv('PROJECTS_MAX_FILE_MB', '25'))

    # ------------------------------------------------------------------
    # SharePoint documents module (isolated): the file ledger, extracted text, directories and search.
    # Routes: /api/sharepoint/*. Reads the `sharepoint` schema through its own role.
    # ------------------------------------------------------------------
    SHAREPOINT_MODULE_ENABLED = os.getenv('SHAREPOINT_MODULE_ENABLED', 'true').lower() == 'true'
    SHAREPOINT_DB_HOST = os.getenv('SHAREPOINT_DB_HOST', os.getenv('STATIC_DB_HOST', '127.0.0.1'))
    SHAREPOINT_DB_PORT = int(os.getenv('SHAREPOINT_DB_PORT', os.getenv('STATIC_DB_PORT', '5432')))
    SHAREPOINT_DB_NAME = os.getenv('SHAREPOINT_DB_NAME', os.getenv('STATIC_DB_NAME', 'dgmts_static_db'))
    SHAREPOINT_DB_USER = os.getenv('SHAREPOINT_DB_USER', 'dgmts_sharepoint_user')
    SHAREPOINT_DB_PASSWORD = os.getenv('SHAREPOINT_DB_PASSWORD')
    SHAREPOINT_DB_SCHEMA = os.getenv('SHAREPOINT_DB_SCHEMA', 'sharepoint')
    # Areas people may browse and search. Others (Support, Guests, personal folders...) stay hidden
    # until they are added here on purpose.
    SHAREPOINT_PUBLIC_AREAS = [a.strip() for a in os.getenv(
        'SHAREPOINT_PUBLIC_AREAS', 'projects,proposals').split(',') if a.strip()]

    # Projects chatbot: the Anthropic key stays here; the frontend only talks to
    # the /api/projects/chat/v1/messages pass-through (needs the Chat permission).
    PROJECTS_ANTHROPIC_API_KEY = os.getenv('PROJECTS_ANTHROPIC_API_KEY') or os.getenv('ANTHROPIC_API_KEY')
    PROJECTS_CHAT_MODEL = os.getenv('PROJECTS_CHAT_MODEL', 'claude-sonnet-5-5')
    PROJECTS_CHAT_MAX_TOKENS = int(os.getenv('PROJECTS_CHAT_MAX_TOKENS', '4096'))

    # Reset tokens storage (in production, use Redis or database)
    RESET_TOKENS = {}
    
    # FTP Server Files Configuration
    FTP_SERVER_FILES_PATH = os.getenv('FTP_SERVER_FILES_PATH', 'ftp-server-files')

    # Access-control software (iCCard3000.mdb) exported JSON files.
    # The RDP-side script uploads t_d_SwipeRecord.json and t_a_Attendence.json here via SFTP.
    ACCESS_SOFTWARE_FILES_PATH = os.getenv('ACCESS_SOFTWARE_FILES_PATH', 'access-software-files')