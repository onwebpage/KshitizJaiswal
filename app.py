import os
import logging
import traceback
import re
from collections import deque
from datetime import datetime
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import func, desc
from werkzeug.middleware.proxy_fix import ProxyFix

# Configure logging
logging.basicConfig(level=logging.DEBUG)

# In-memory error log — keeps last 100 errors for admin review
_error_log = deque(maxlen=100)

def log_app_error(error, context=''):
    """Store an error entry for admin error log viewing."""
    _error_log.appendleft({
        'timestamp': datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC'),
        'type': type(error).__name__,
        'message': str(error),
        'traceback': traceback.format_exc(),
        'context': context,
    })

class Base(DeclarativeBase):
    pass

db = SQLAlchemy(model_class=Base)

# Create the app
app = Flask(__name__)
_session_secret = os.environ.get("SESSION_SECRET")
if not _session_secret:
    raise RuntimeError("SESSION_SECRET environment variable is not set. Set it in Replit Secrets before starting the app.")
app.secret_key = _session_secret
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# Configure upload folder
app.config['UPLOAD_FOLDER'] = 'static/uploads'
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB max (for short video uploads)
app.config['TEMPLATES_AUTO_RELOAD'] = True

# Ensure upload directory exists
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs('data', exist_ok=True)
os.makedirs('instance', exist_ok=True)

# Configure the database
# Priority: external DATABASE_URL → Replit native PG (PGHOST) → SQLite fallback
def _build_replit_pg_url():
    host = os.environ.get("PGHOST")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER")
    password = os.environ.get("PGPASSWORD")
    dbname = os.environ.get("PGDATABASE")
    if host and user and dbname:
        if password:
            return f"postgresql://{user}:{password}@{host}:{port}/{dbname}"
        return f"postgresql://{user}@{host}:{port}/{dbname}"
    return None


class _CriticalSchemaMigrationError(RuntimeError):
    pass

def _is_external_db(url):
    """Return True when the URL is NOT Replit's internal helium database."""
    if not url:
        return False
    return "helium" not in url and "PGHOST" not in url

external_db_url = os.environ.get("DATABASE_URL", "")
# Render (and some other providers) give postgres:// — SQLAlchemy needs postgresql://
if external_db_url.startswith("postgres://"):
    external_db_url = external_db_url.replace("postgres://", "postgresql://", 1)
replit_pg_url = _build_replit_pg_url()
# Prefer DATABASE_URL (production data) over Replit's internal PG
database_url = external_db_url or replit_pg_url or None

use_sqlite = False

if database_url:
    try:
        import psycopg2
        # Build connection kwargs — external providers (Railway, Aiven, Neon, Supabase)
        # require sslmode=require; Replit's internal helium does not.
        is_external = _is_external_db(database_url)
        connect_kwargs = {"connect_timeout": 10}
        if is_external and "sslmode" not in database_url:
            connect_kwargs["sslmode"] = "require"

        test_conn = psycopg2.connect(database_url, **connect_kwargs)
        test_conn.close()

        engine_options = {
            "pool_recycle": 300,
            "pool_pre_ping": True,
            "pool_timeout": 10,
        }
        if is_external and "sslmode" not in database_url:
            engine_options["connect_args"] = {"sslmode": "require", "connect_timeout": 10}

        logging.info(f"Using PostgreSQL database ({'external' if is_external else 'Replit internal'})")
        app.config["SQLALCHEMY_DATABASE_URI"] = database_url
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options

    except Exception as e:
        logging.warning(f"PostgreSQL connection failed ({e}), falling back to SQLite")
        use_sqlite = True
else:
    use_sqlite = True

if use_sqlite:
    logging.info("Using SQLite database (Development fallback)")
    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance', 'app.db')
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {}

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Initialize the app with the extension
db.init_app(app)

with app.app_context():
    # Make sure to import the models here or their tables won't be created
    import models  # noqa: F401
    try:
        db.create_all()
        logging.info("Database tables created successfully")

        # ── Safe column migrations ────────────────────────────────────────────
        # Uses inspect() to check existence first — compatible with both
        # PostgreSQL (supports IF NOT EXISTS) and SQLite (does not).
        from sqlalchemy import text, inspect as sa_inspect

        def _has_column(table, column):
            try:
                insp = sa_inspect(db.engine)
                return column in [c['name'] for c in insp.get_columns(table)]
            except Exception:
                return False  # unknown → skip the migration

        def _add_column(table, column, col_type):
            """ADD COLUMN only if missing; silently skips on any error."""
            if _has_column(table, column):
                return
            try:
                db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"))
                db.session.commit()
                logging.info(f"Migration: added {table}.{column}")
            except Exception as _e:
                db.session.rollback()
                logging.warning(f"Migration skipped {table}.{column}: {_e}")

        def _make_course_access_clerk_id_nullable():
            """Rebuild the SQLite table transactionally, preserving every row and index."""
            if db.engine.dialect.name != "sqlite":
                return

            raw_connection = db.engine.raw_connection()
            cursor = raw_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=OFF")
                cursor.execute("BEGIN IMMEDIATE")
                schema_row = cursor.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='user_course_access'"
                ).fetchone()
                if not schema_row or not schema_row[0]:
                    raw_connection.rollback()
                    return

                columns = cursor.execute("PRAGMA table_info(user_course_access)").fetchall()
                clerk_column = next((column for column in columns if column[1] == "clerk_user_id"), None)
                if not clerk_column or not clerk_column[3]:
                    raw_connection.rollback()
                    return

                original_ddl = schema_row[0]
                table_match = re.match(
                    r'(?is)(\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)'
                    r'(?P<table>"[^"]+"|`[^`]+`|\[[^\]]+\]|[^\s(]+)',
                    original_ddl,
                )
                if not table_match:
                    raise _CriticalSchemaMigrationError(
                        "Could not safely parse the user_course_access SQLite schema."
                    )

                temp_table = "user_course_access_nullable_migration"
                if cursor.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (temp_table,),
                ).fetchone():
                    raise _CriticalSchemaMigrationError(
                        "A prior user_course_access migration table exists; refusing to overwrite it."
                    )

                rewritten_ddl = (
                    original_ddl[:table_match.start("table")]
                    + temp_table
                    + original_ddl[table_match.end("table"):]
                )
                rewritten_ddl, changed = re.subn(
                    r'(?i)(["`\[]?clerk_user_id["`\]]?\s+VARCHAR\s*\(\s*100\s*\))'
                    r'\s+NOT\s+NULL\b',
                    r'\1',
                    rewritten_ddl,
                    count=1,
                )
                if changed != 1:
                    raise _CriticalSchemaMigrationError(
                        "Could not safely make user_course_access.clerk_user_id nullable."
                    )

                objects = cursor.execute(
                    "SELECT type, sql FROM sqlite_master "
                    "WHERE tbl_name='user_course_access' "
                    "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
                ).fetchall()
                quoted_columns = [
                    '"' + column[1].replace('"', '""') + '"'
                    for column in columns
                ]
                column_sql = ", ".join(quoted_columns)
                before_count = cursor.execute(
                    "SELECT COUNT(*) FROM user_course_access"
                ).fetchone()[0]
                before_foreign_keys = cursor.execute(
                    "PRAGMA foreign_key_check(user_course_access)"
                ).fetchall()

                cursor.execute(rewritten_ddl)
                cursor.execute(
                    f"INSERT INTO {temp_table} ({column_sql}) "
                    f"SELECT {column_sql} FROM user_course_access"
                )
                after_count = cursor.execute(
                    f"SELECT COUNT(*) FROM {temp_table}"
                ).fetchone()[0]
                differences = " OR ".join(
                    f'old.{column} IS NOT new.{column}'
                    for column in quoted_columns
                )
                changed_rows = cursor.execute(
                    f"SELECT COUNT(*) FROM user_course_access AS old "
                    f"LEFT JOIN {temp_table} AS new ON old.id = new.id "
                    f"WHERE new.id IS NULL OR {differences}"
                ).fetchone()[0]
                if before_count != after_count or changed_rows:
                    raise _CriticalSchemaMigrationError(
                        "The user_course_access copy did not preserve all existing rows."
                    )

                cursor.execute("DROP TABLE user_course_access")
                cursor.execute(
                    f"ALTER TABLE {temp_table} RENAME TO user_course_access"
                )
                for _, object_sql in objects:
                    cursor.execute(object_sql)

                after_foreign_keys = cursor.execute(
                    "PRAGMA foreign_key_check(user_course_access)"
                ).fetchall()
                if before_foreign_keys != after_foreign_keys:
                    raise _CriticalSchemaMigrationError(
                        "The user_course_access migration changed foreign-key integrity."
                    )

                raw_connection.commit()
                logging.info(
                    "Migration: made user_course_access.clerk_user_id nullable "
                    "without changing existing enrollment rows"
                )
            except Exception as migration_error:
                raw_connection.rollback()
                logging.exception("Critical user_course_access SQLite migration failed")
                if isinstance(migration_error, _CriticalSchemaMigrationError):
                    raise
                raise _CriticalSchemaMigrationError(
                    "Could not safely migrate user_course_access.clerk_user_id."
                ) from migration_error
            finally:
                try:
                    cursor.execute("PRAGMA foreign_keys=ON")
                finally:
                    cursor.close()
                    raw_connection.close()

        # Add missing columns (safe for both PostgreSQL and SQLite)
        _add_column("user_course_access", "guest_name",           "VARCHAR(200)")
        _add_column("user_course_access", "guest_email",          "VARCHAR(200)")
        _add_column("user_course_access", "guest_phone",          "VARCHAR(20)")
        _add_column("user_course_access", "order_id",             "VARCHAR(200)")
        _add_column("user_course_access", "payment_status",       "VARCHAR(50) DEFAULT 'success'")
        _add_column("user_course_access", "account_created",      "BOOLEAN DEFAULT FALSE")
        _add_column("user_course_access", "access_revoked",       "BOOLEAN DEFAULT FALSE")
        _add_column("module",             "is_visible",           "BOOLEAN NOT NULL DEFAULT TRUE")
        _add_column("module",             "status",               "VARCHAR(20) NOT NULL DEFAULT 'published'")
        _add_column("lesson",             "is_visible",           "BOOLEAN NOT NULL DEFAULT TRUE")
        _add_column("lesson",             "status",               "VARCHAR(20) NOT NULL DEFAULT 'published'")
        _add_column("course",             "preview_video_url",    "VARCHAR(500)")
        _add_column("subscription_tier",  "razorpay_plan_id",     "VARCHAR(100)")
        _add_column("subscription_tier",  "payment_link",         "TEXT")
        _add_column("subscriber",         "phone",                "VARCHAR(20)")
        _add_column("reel",               "is_visible",           "BOOLEAN DEFAULT TRUE")
        _add_column("reel",               "video_type",           "VARCHAR(20) DEFAULT 'auto'")
        _add_column("reel",               "card_layout",          "VARCHAR(20) DEFAULT 'standard'")
        _add_column("course",             "created_at",           "TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
        _add_column("reel",               "created_at",           "TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
        _add_column("reel",               "sort_order",           "INTEGER DEFAULT 0")
        _add_column("reel",               "category_tag",         "VARCHAR(50)")
        _add_column("reel",               "topic_tag",            "VARCHAR(100)")
        _add_column("reel",               "view_count",           "INTEGER DEFAULT 0")
        _add_column("reel",               "is_featured",          "BOOLEAN DEFAULT FALSE")
        _add_column("reel",               "youtube_url",          "VARCHAR(500)")
        _add_column("reel",               "instagram_reel_url",   "VARCHAR(500)")
        _add_column("reel",               "video_file_path",      "VARCHAR(500)")
        _add_column("opinion",            "topic_tag",            "VARCHAR(100)")
        _add_column("subscriber",         "place",                "VARCHAR(100)")
        _add_column("subscriber",         "age",                  "VARCHAR(20)")
        _add_column("course",             "preview_title",        "VARCHAR(300)")
        _add_column("course",             "preview_subtitle",     "TEXT")
        _add_column("course",             "course_features",      "TEXT")
        _add_column("course",             "validity_days",        "INTEGER")
        _add_column("course",             "original_price",       "INTEGER")

        _make_course_access_clerk_id_nullable()

        # PostgreSQL-only migrations (silently ignored on SQLite)
        pg_only = [
            "ALTER TABLE user_course_access ALTER COLUMN clerk_user_id DROP NOT NULL",
            "ALTER TABLE user_activity ALTER COLUMN session_id TYPE TEXT",
        ]
        for sql in pg_only:
            try:
                db.session.execute(text(sql))
                db.session.commit()
            except Exception:
                db.session.rollback()

        # ── Seed default data on fresh databases ─────────────────────────────
        try:
            from models import SocialLink, AdminUser as _AdminUser, SiteConfig as _SiteConfig
            SocialLink.seed_missing_platforms()   # adds any missing platform rows
            _AdminUser.create_default_tiers()     # creates subscription tiers if none

            # Warn at startup if no admin credentials are configured
            _has_db_hash = bool(_SiteConfig.get('admin_password_hash'))
            _has_env_pw  = bool(os.environ.get('ADMIN_PASSWORD'))
            if not _has_db_hash and not _has_env_pw:
                logging.critical(
                    "ADMIN LOGIN IS DISABLED: neither admin_password_hash (DB) nor "
                    "ADMIN_PASSWORD (env var) is set. "
                    "Set the ADMIN_PASSWORD secret in Replit Secrets to enable admin access."
                )
            logging.info("Default data seeding complete")
        except Exception as _seed_err:
            logging.warning(f"Seeding skipped: {_seed_err}")

    except Exception as e:
        logging.error(f"Failed to create database tables: {e}")
        logging.warning("App will continue but database operations may fail")
        if isinstance(e, _CriticalSchemaMigrationError):
            raise

# ── CSRF token available in all templates ────────────────────────────────────
@app.context_processor
def inject_csrf():
    from flask_wtf.csrf import generate_csrf
    def csrf_token():
        return generate_csrf()
    return dict(csrf_token=csrf_token)

# Add context processor for Clerk publishable key and footer data
@app.context_processor
def inject_global_context():
    from models import Opinion, SocialLink, SiteContent
    from utils import slugify, is_column_visible
    from forms import NewsletterForm
    import json

    # Newsletter form for footer (available on every page)
    footer_newsletter_form = NewsletterForm()

    from utils import load_whatsapp_settings
    _wa = load_whatsapp_settings()
    whatsapp_support_phone = _wa['phone_digits']
    whatsapp_link = _wa['whatsapp_link']
    whatsapp_web_link = _wa['whatsapp_web_link']

    # Get top 5 archives for footer
    footer_archives = []
    try:
        topics_query = db.session.query(
            Opinion.topic_tag,
            func.max(Opinion.created_at).label('latest_date')
        ).filter(
            Opinion.topic_tag.isnot(None),
            Opinion.topic_tag != ''
        ).group_by(Opinion.topic_tag).order_by(desc('latest_date')).limit(5).all()
        
        for topic, latest_date in topics_query:
            footer_archives.append({
                'title': topic,
                'slug': slugify(topic),
                'year': latest_date.year if latest_date else ''
            })
    except Exception as e:
        logging.debug(f"Database not available for footer archives: {e}")
        db.session.rollback()

    # Get social links
    social_links = []
    try:
        social_links = [link.to_dict() for link in SocialLink.get_active_links()]
    except Exception as e:
        logging.debug(f"Database not available for social links: {e}")
        db.session.rollback()

    # Get footer stats (top 2 active stats for the footer bar)
    footer_stats = []
    try:
        from models import Subscriber, Reel
        stats_rec = SiteContent.query.filter_by(content_key='statistics_data').first()
        if stats_rec:
            import json as _json
            _sd = _json.loads(stats_rec.content_data)
            _active = sorted(
                [s for s in _sd.get('stats', []) if s.get('is_active', True)],
                key=lambda s: s.get('sort_order', 999)
            )
            _sup_cache = None
            for s in _active:
                if s.get('auto') == 'subscriber_count':
                    s['resolved_value'] = str(Subscriber.query.count())
                elif s.get('auto') == 'reel_count':
                    s['resolved_value'] = str(Reel.query.filter_by(is_visible=True).count())
                elif s.get('auto') == 'support_total':
                    if _sup_cache is None:
                        try:
                            from models import UserSubscription as _US
                            _rows = db.session.query(_US.amount_paise, _US.paid_count).filter(_US.status == 'active').all()
                            _tp = sum((r.amount_paise or 0) * (r.paid_count or 0) for r in _rows)
                            _sup_cache = '₹{:,}'.format(_tp // 100)
                        except Exception:
                            db.session.rollback()
                            _sup_cache = s.get('value', '₹0')
                    s['resolved_value'] = _sup_cache
                else:
                    s['resolved_value'] = s.get('value', '')
            footer_stats = _active[:3]
    except Exception as e:
        logging.debug(f"Could not load footer stats: {e}")
        db.session.rollback()

    return {
        'clerk_publishable_key': os.environ.get('CLERK_PUBLISHABLE_KEY', ''),
        'clerk_domain': 'your-domain.com',
        'footer_archives': footer_archives,
        'social_links': social_links,
        'is_column_visible': is_column_visible,
        'footer_newsletter_form': footer_newsletter_form,
        'whatsapp_support_phone': whatsapp_support_phone,
        'whatsapp_link': whatsapp_link,
        'whatsapp_web_link': whatsapp_web_link,
        'footer_stats': footer_stats,
    }

import re as _re
from markupsafe import Markup, escape as _escape

@app.template_filter('linkify')
def linkify_filter(text):
    """Convert plain-text URLs inside HTML content into clickable <a> tags."""
    if not text:
        return text
    _url_re = _re.compile(r'(?<!["\'=>])(https?://[^\s<>"\']+)')
    def _replace(m):
        url = m.group(1)
        return f'<a href="{url}" target="_blank" rel="noopener noreferrer" class="notes-url-link">{url}</a>'
    return Markup(_url_re.sub(_replace, str(text)))

@app.template_global()
def static_ver(filename):
    """Return a cache-busting query string based on the file's modification time."""
    import time
    try:
        path = os.path.join(app.static_folder, filename)
        return int(os.path.getmtime(path))
    except Exception:
        return int(time.time())

# Import routes after app and db creation
from routes import *
