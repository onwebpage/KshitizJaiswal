from flask import render_template, request, jsonify, redirect, url_for, flash, session, abort
from app import app, db, _error_log, log_app_error
from models import DataManager, AdminUser, SiteContent, Reel, Opinion, Subscriber, SubscriptionTier, UserSubscription, Course, Module, Lesson, UserCourseAccess, SocialLink, ColumnVisibility, UserActivity, SiteConfig, CourseUser, CoursePayment, StudentReview, LessonProgress
from forms import NewsletterForm, PollVoteForm, AdminLoginForm, ReelForm, OpinionForm, HeroContentForm, PaymentSettingsForm, SubscriptionTierForm, CourseForm, ModuleForm, LessonForm, SocialLinkForm
from utils import save_uploaded_file, save_video_file, calculate_poll_percentages, get_youtube_embed_url, get_video_info, slugify, load_whatsapp_settings
from clerk_auth import clerk_auth_required, get_clerk_user, get_clerk_user_id
import razorpay
import os
import json
import hmac
import hashlib
import logging
import re
import uuid
from datetime import datetime, timedelta
from collections import deque

# ── Admin Security ────────────────────────────────────────────────────────────
_LOCKOUT_MAX      = 5          # max failed attempts before lockout
_LOCKOUT_DURATION = 15 * 60   # lockout duration in seconds (15 min)
_SESSION_TIMEOUT  = 30 * 60   # admin session idle timeout (30 min)

# {ip: {'count': int, 'lockout_until': datetime or None}}
_login_attempts: dict = {}

# Rolling log of last 20 login events for admin review
_login_log: deque = deque(maxlen=20)


def _client_ip():
    """Best-effort client IP (respects X-Forwarded-For from ProxyFix)."""
    return request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()


def _is_locked_out(ip):
    """Return (locked: bool, seconds_remaining: int)."""
    rec = _login_attempts.get(ip)
    if not rec or not rec.get('lockout_until'):
        return False, 0
    remaining = (rec['lockout_until'] - datetime.utcnow()).total_seconds()
    if remaining > 0:
        return True, int(remaining)
    # lockout expired — reset
    _login_attempts[ip] = {'count': 0, 'lockout_until': None}
    return False, 0


def _record_attempt(ip, success, username=''):
    """Record a login attempt and apply lockout if threshold reached."""
    now = datetime.utcnow()
    _login_log.appendleft({
        'time':    now.strftime('%d %b %Y %H:%M UTC'),
        'ip':      ip,
        'status':  'success' if success else 'failed',
        'username': username,
    })
    if success:
        _login_attempts[ip] = {'count': 0, 'lockout_until': None}
        return
    rec = _login_attempts.setdefault(ip, {'count': 0, 'lockout_until': None})
    rec['count'] += 1
    if rec['count'] >= _LOCKOUT_MAX:
        rec['lockout_until'] = now + timedelta(seconds=_LOCKOUT_DURATION)
        logging.warning(f"Admin login: IP {ip} locked out after {rec['count']} failed attempts.")


@app.before_request
def admin_session_timeout():
    """Auto-logout admin after SESSION_TIMEOUT seconds of inactivity."""
    if 'admin_logged_in' not in session:
        return
    last = session.get('admin_last_activity')
    now  = datetime.utcnow().timestamp()
    if last and (now - last) > _SESSION_TIMEOUT:
        session.pop('admin_logged_in', None)
        session.pop('admin_last_activity', None)
        flash('Your session expired due to inactivity. Please log in again.', 'warning')
        return redirect(url_for('admin_login'))
    session['admin_last_activity'] = now


@app.before_request
def require_initial_course_password_change():
    """Keep first-time course users on the password change page until they update it."""
    user_id = session.get('course_user_id')
    if not user_id or request.path.startswith('/admin/'):
        return
    if request.endpoint in ('change_password', 'user_logout', 'payment_success', 'static'):
        return
    user = db.session.get(CourseUser, user_id)
    if user and user.must_change_password:
        return redirect(url_for('change_password'))


# Initialize Razorpay client
razorpay_client = razorpay.Client(auth=(
    os.environ.get('RAZORPAY_KEY_ID', 'rzp_test_dummy_key'),
    os.environ.get('RAZORPAY_KEY_SECRET', 'dummy_secret')
))


def get_razorpay_client():
    """Return a Razorpay client using env-var credentials (preferred) or DB settings."""
    env_key_id = os.environ.get('RAZORPAY_KEY_ID', '')
    env_key_secret = os.environ.get('RAZORPAY_KEY_SECRET', '')
    if env_key_id and env_key_secret:
        return razorpay.Client(auth=(env_key_id, env_key_secret))
    try:
        payment_content = SiteContent.query.filter_by(content_key='payment_settings').first()
        if payment_content:
            ps = json.loads(payment_content.content_data)
            k, s = ps.get('razorpay_key_id', ''), ps.get('razorpay_key_secret', '')
            if k and s:
                return razorpay.Client(auth=(k, s))
    except Exception:
        pass
    return razorpay_client

def get_course_user_id():
    """Return the logged-in CourseUser's ID from session, or None."""
    return session.get('course_user_id')


def get_progress_user_id():
    """Return a unified identifier for progress tracking.
    Clerk users → their clerk_user_id.
    CourseUsers  → 'cu_<id>' so both share the same LessonProgress column.
    Returns None if not authenticated at all.
    """
    cid = get_clerk_user_id()
    if cid:
        return cid
    uid = session.get('course_user_id')
    if uid:
        return f'cu_{uid}'
    return None


def get_course_user():
    """Return the logged-in CourseUser object, or None."""
    uid = session.get('course_user_id')
    if uid:
        try:
            return CourseUser.query.get(uid)
        except Exception:
            pass
    return None


@app.context_processor
def inject_section_visibility():
    """Inject section visibility flags and site settings into all templates"""
    import json
    try:
        section_vis = {
            'hero': SiteConfig.get('section_hero_visible', 'true').lower() != 'false',
            'reels': SiteConfig.get('section_reels_visible', 'true').lower() != 'false',
            'support': SiteConfig.get('section_support_visible', 'true').lower() != 'false',
            'statistics': SiteConfig.get('section_statistics_visible', 'true').lower() != 'false',
            'testimonials': SiteConfig.get('section_testimonials_visible', 'true').lower() != 'false',
            'newsletter': SiteConfig.get('section_newsletter_visible', 'true').lower() != 'false',
            'courses': SiteConfig.get('section_courses_visible', 'true').lower() != 'false',
            'footer': SiteConfig.get('section_footer_visible', 'true').lower() != 'false',
        }
    except Exception:
        db.session.rollback()
        section_vis = {k: True for k in ['hero', 'reels', 'support', 'statistics', 'testimonials', 'newsletter', 'courses', 'footer']}

    try:
        settings_record = SiteContent.query.filter_by(content_key='site_settings').first()
        site_settings = json.loads(settings_record.content_data) if settings_record else {}
    except Exception:
        db.session.rollback()
        site_settings = {}

    # WhatsApp support phone and mobile-compatible chat links
    _wa = load_whatsapp_settings()
    wa_support_phone = _wa['phone_digits']
    whatsapp_link = _wa['whatsapp_link']
    whatsapp_web_link = _wa['whatsapp_web_link']

    # Announcement banner
    try:
        announcement_active = SiteConfig.get('announcement_active', '0') == '1'
        if announcement_active:
            _ann_text = SiteConfig.get('announcement_text', '')
            _ann_id   = str(abs(hash(_ann_text)) % 1000000) if _ann_text else 'x'
            announcement = {
                'active':    True,
                'text':      _ann_text,
                'link_url':  SiteConfig.get('announcement_link_url', ''),
                'link_text': SiteConfig.get('announcement_link_text', 'Learn More'),
                'style':     SiteConfig.get('announcement_style', 'info'),
                'id':        _ann_id,
            }
        else:
            announcement = None
    except Exception:
        db.session.rollback()
        announcement = None

    # SEO config — keyed by Flask endpoint name
    try:
        _seo_pages = ['index', 'reels_library', 'polls_archive', 'courses', 'upcoming_shows', 'contact']
        seo_config = {p: {
            'title':       SiteConfig.get(f'seo_{p}_title', ''),
            'description': SiteConfig.get(f'seo_{p}_description', ''),
        } for p in _seo_pages}
        seo_config['og_image']        = SiteConfig.get('seo_og_image', '')
        seo_config['twitter_handle']  = SiteConfig.get('seo_twitter_handle', '')
    except Exception:
        db.session.rollback()
        seo_config = {}

    # Newsletter footer content — used in base.html footer
    try:
        _nl_rec = SiteContent.query.filter_by(content_key='page_content').first()
        _nl_pc  = json.loads(_nl_rec.content_data) if _nl_rec else {}
    except Exception:
        db.session.rollback()
        _nl_pc = {}
    newsletter_footer = {
        'title':        _nl_pc.get('newsletter_section_title', '') or 'Join the Inner Circle',
        'subtitle':     _nl_pc.get('newsletter_section_subtitle', '') or 'Get unfiltered commentary and exclusive updates straight to your inbox. No spam, ever.',
        'button_text':  _nl_pc.get('newsletter_button_text', '') or 'Subscribe',
        'privacy_text': _nl_pc.get('newsletter_privacy_text', '') or '',
    }

    return {
        'section_vis': section_vis,
        'site_settings': site_settings,
        'course_user': get_course_user(),
        'wa_support_phone': wa_support_phone,
        'whatsapp_link': whatsapp_link,
        'whatsapp_web_link': whatsapp_web_link,
        'announcement': announcement,
        'seo_config': seo_config,
        'newsletter_footer': newsletter_footer,
    }


@app.route('/')
def index():
    """Homepage"""
    # Track page view
    try:
        user_id = get_clerk_user_id()
        user = get_clerk_user()
        user_email = user.get('email_addresses', [{}])[0].get('email_address') if user else None
        UserActivity.log_activity(
            user_id=user_id,
            user_email=user_email,
            activity_type='page_view',
            resource_type='homepage',
            request_obj=request,
            data_size=5000  # Estimated page size in bytes
        )
    except Exception:
        pass  # Skip activity logging if database unavailable
    
    content = DataManager.get_content()
    newsletter_form = NewsletterForm()
    poll_form = PollVoteForm()
    
    # Show only top 10 featured/visible reels on homepage ordered by sort_order
    try:
        featured_reels = Reel.query.filter_by(is_featured=True, is_visible=True).order_by(
            Reel.sort_order.asc(), Reel.created_at.desc()).limit(10).all()
        if not featured_reels:
            featured_reels = Reel.query.filter_by(is_visible=True).order_by(
                Reel.sort_order.asc(), Reel.created_at.desc()).limit(10).all()
        content['reels'] = [reel.to_dict() for reel in featured_reels]
    except Exception as e:
        import logging
        logging.error(f"Database error fetching featured reels: {e}")
        # content['reels'] already set by DataManager.get_content()

    # Calculate poll percentages
    for opinion in content['opinions']:
        opinion['percentages'] = calculate_poll_percentages(opinion['votes'])
        opinion['total_votes'] = sum(opinion['votes'])
    
    # Get subscription tiers from database
    try:
        AdminUser.create_default_tiers()  # Create default tiers if none exist
        subscription_tiers = AdminUser.get_subscription_tiers()
    except Exception as e:
        import logging
        logging.error(f"Database error fetching subscription tiers: {e}")
        subscription_tiers = []
    
    # Get Razorpay key — env var takes priority, fallback to DB admin setting
    import json
    razorpay_key = os.environ.get('RAZORPAY_KEY_ID', '')
    if not razorpay_key:
        try:
            payment_content = SiteContent.query.filter_by(content_key='payment_settings').first()
            if payment_content:
                payment_settings = json.loads(payment_content.content_data)
                db_key = payment_settings.get('razorpay_key_id', '')
                if db_key:
                    razorpay_key = db_key
        except Exception as e:
            import logging
            logging.error(f"Database error fetching payment settings: {e}")
    
    # Get page content
    page_content = DataManager.get_page_content()
    
    # Get featured courses for homepage teaser (up to 3)
    try:
        featured_courses = Course.query.filter_by(is_active=True).order_by(Course.sort_order, Course.id).limit(3).all()
        homepage_courses = []
        for c in featured_courses:
            cd = c.to_dict()
            cd['module_count'] = len(c.modules)
            cd['lesson_count'] = sum([len(m.lessons) for m in c.modules])
            homepage_courses.append(cd)
    except Exception:
        homepage_courses = []

    # Ensure the DB session is clean before stats query — a failed
    # commit earlier in this request (e.g. inside DataManager) can leave
    # PostgreSQL in "transaction aborted" state, causing every subsequent
    # query to silently fail or return None.
    try:
        db.session.rollback()
    except Exception:
        pass

    # Load statistics section data
    DEFAULT_STATS_DATA = {
        'title': 'By the Numbers',
        'subtitle': 'The reach keeps growing — thanks to you.',
        'stats': [
            {'icon': 'fas fa-users',      'label': 'Followers',        'value': '0',     'auto': '',                 'is_active': True,  'sort_order': 1},
            {'icon': 'fas fa-bell',       'label': 'Subscribers',      'value': '0',     'auto': 'subscriber_count', 'is_active': True,  'sort_order': 2},
            {'icon': 'fas fa-eye',        'label': 'Total Views',      'value': '0',     'auto': '',                 'is_active': True,  'sort_order': 3},
            {'icon': 'fas fa-heart',      'label': 'Likes',            'value': '0',     'auto': '',                 'is_active': True,  'sort_order': 4},
            {'icon': 'fas fa-film',       'label': 'Reels Published',  'value': '0',     'auto': 'reel_count',       'is_active': True,  'sort_order': 5},
            {'icon': 'fas fa-percentage', 'label': 'Engagement Rate',  'value': '0%',    'auto': '',                 'is_active': True,  'sort_order': 6},
            {'icon': 'fas fa-rupee-sign', 'label': 'Total Support',    'value': '₹0',    'auto': 'support_total',    'is_active': True,  'sort_order': 7},
        ]
    }
    try:
        stats_record = SiteContent.query.filter_by(content_key='statistics_data').first()
        stats_data = json.loads(stats_record.content_data) if stats_record else DEFAULT_STATS_DATA
        if 'stats' not in stats_data:
            stats_data['stats'] = DEFAULT_STATS_DATA['stats']
        # Resolve auto values and filter to only active stats for frontend display
        _support_total_cache = None
        active_stats = []
        for idx, stat in enumerate(sorted(stats_data['stats'], key=lambda s: s.get('sort_order', 9999))):
            if not stat.get('is_active', True):
                continue
            if stat.get('auto') == 'subscriber_count':
                stat['resolved_value'] = str(Subscriber.query.count())
            elif stat.get('auto') == 'reel_count':
                stat['resolved_value'] = str(Reel.query.filter_by(is_visible=True).count())
            elif stat.get('auto') == 'support_total':
                if _support_total_cache is None:
                    try:
                        from sqlalchemy import func as _func
                        rows = db.session.query(
                            UserSubscription.amount_paise,
                            UserSubscription.paid_count
                        ).filter(UserSubscription.status == 'active').all()
                        total_paise = sum((r.amount_paise or 0) * (r.paid_count or 0) for r in rows)
                        _support_total_cache = '₹{:,}'.format(total_paise // 100)
                    except Exception:
                        _support_total_cache = stat.get('value', '₹0')
                stat['resolved_value'] = _support_total_cache
            else:
                stat['resolved_value'] = stat.get('value', '')
            active_stats.append(stat)
        stats_data = dict(stats_data)
        stats_data['stats'] = active_stats
    except Exception as _stats_exc:
        logging.error(f"Stats load error: {_stats_exc}")
        stats_data = DEFAULT_STATS_DATA
        for stat in stats_data['stats']:
            stat['resolved_value'] = stat.get('value', '')

    # Load support trust bar data
    _DEFAULT_TRUST_BAR = {
        'enabled': True,
        'items': [
            {'icon': 'fas fa-users',      'value': '127+',  'label': 'Supporters',               'is_active': True},
            {'icon': 'fas fa-rupee-sign', 'value': '₹2340', 'label': 'raised this month',        'is_active': True},
            {'icon': 'fas fa-shield-alt', 'value': '',      'label': '100% Secure via Razorpay', 'is_active': True},
            {'icon': 'fas fa-lock',       'value': '',      'label': 'No hidden charges',         'is_active': True},
        ]
    }
    try:
        _tb_rec = SiteContent.query.filter_by(content_key='support_trust_bar').first()
        support_trust_bar = json.loads(_tb_rec.content_data) if _tb_rec else _DEFAULT_TRUST_BAR
    except Exception:
        support_trust_bar = _DEFAULT_TRUST_BAR

    return render_template('index.html',
                         content=content,
                         newsletter_form=newsletter_form,
                         poll_form=poll_form,
                         subscription_tiers=subscription_tiers,
                         razorpay_key=razorpay_key,
                         page_content=page_content,
                         homepage_courses=homepage_courses,
                         stats_data=stats_data,
                         support_trust_bar=support_trust_bar,
                         testimonials_list=_get_testimonials_list())

@app.route('/reels')
def reels_library():
    """Showcase page with search, platform, category and sort filters"""
    from utils import get_video_info

    search   = request.args.get('search', '').strip()
    platform = request.args.get('platform', '')   # 'instagram' | 'youtube' | ''
    category = request.args.get('category', '')
    sort_by  = request.args.get('sort', 'latest') # 'latest' | 'oldest' | 'popular'

    def _resolve_platform(r):
        vtype = r.get('video_type', 'auto') or 'auto'
        if vtype in ('youtube', 'youtube_short'):
            return 'youtube'
        if vtype == 'instagram':
            return 'instagram'
        if vtype == 'direct':
            layout = r.get('card_layout', 'portrait') or 'portrait'
            return 'instagram' if layout == 'portrait' else 'youtube'
        url = r.get('video_url', '') or ''
        if url:
            info = get_video_info(url, 'auto')
            t = info.get('video_type', 'unknown')
            if t in ('youtube', 'youtube_short'):
                return 'youtube'
            if t == 'instagram':
                return 'instagram'
        return 'unknown'

    # Base query — always filter by visibility
    base_q = Reel.query.filter_by(is_visible=True)

    if search:
        base_q = base_q.filter(Reel.title.ilike(f'%{search}%'))
    if category:
        base_q = base_q.filter(Reel.category_tag == category)

    if sort_by == 'oldest':
        base_q = base_q.order_by(Reel.created_at.asc())
    elif sort_by == 'popular':
        base_q = base_q.order_by(Reel.view_count.desc())
    else:
        base_q = base_q.order_by(Reel.created_at.desc())

    all_reels = base_q.all()

    instagram_featured = []
    youtube_featured   = []
    is_filtered = bool(search or platform or category or sort_by != 'latest')
    limit = None if is_filtered else 6   # no limit when filtering

    for reel in all_reels:
        r = reel.to_dict()
        p = _resolve_platform(r)
        r['platform'] = p
        if platform and p != platform:
            continue
        if p == 'instagram':
            if limit is None or len(instagram_featured) < limit:
                instagram_featured.append(r)
        elif p == 'youtube':
            if limit is None or len(youtube_featured) < limit:
                youtube_featured.append(r)
        if limit and len(instagram_featured) >= limit and len(youtube_featured) >= limit:
            break

    # Totals (unfiltered, for badge counts)
    instagram_total = Reel.query.filter(
        Reel.is_visible == True,
        db.or_(
            Reel.video_type == 'instagram',
            db.and_(Reel.video_type == 'direct', db.or_(Reel.card_layout == 'portrait', Reel.card_layout == None))
        )
    ).count()
    youtube_total = Reel.query.filter(
        Reel.is_visible == True,
        db.or_(
            Reel.video_type.in_(['youtube', 'youtube_short']),
            db.and_(Reel.video_type == 'direct', Reel.card_layout.in_(['standard', 'landscape']))
        )
    ).count()

    # Available category tags for filter dropdown
    all_categories = db.session.query(Reel.category_tag).filter(
        Reel.is_visible == True,
        Reel.category_tag != None,
        Reel.category_tag != ''
    ).distinct().all()
    categories = [c[0] for c in all_categories]

    return render_template('reels_library.html',
                           instagram_featured=instagram_featured,
                           youtube_featured=youtube_featured,
                           instagram_total=instagram_total,
                           youtube_total=youtube_total,
                           categories=categories,
                           current_search=search,
                           current_platform=platform,
                           current_category=category,
                           current_sort=sort_by,
                           is_filtered=is_filtered)


@app.route('/reels/instagram')
def instagram_reels():
    """All Instagram reels — dedicated page"""
    search = request.args.get('search', '')
    sort_by = request.args.get('sort', 'latest')
    category = request.args.get('category', '')
    topic = request.args.get('topic', '')
    page = request.args.get('page', 1, type=int)
    per_page = 18

    query = Reel.query.filter(Reel.video_type == 'instagram', Reel.is_visible == True)
    if search:
        query = query.filter(Reel.title.ilike(f'%{search}%'))
    if category:
        query = query.filter(Reel.category_tag == category)
    if topic:
        query = query.filter(Reel.topic_tag == topic)
    if sort_by == 'oldest':
        query = query.order_by(Reel.created_at.asc())
    elif sort_by == 'popular':
        query = query.order_by(Reel.view_count.desc())
    else:
        query = query.order_by(Reel.created_at.desc())

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    reels = [r.to_dict() for r in pagination.items]

    topics = db.session.query(Reel.topic_tag).filter(
        Reel.video_type == 'instagram',
        Reel.topic_tag != None, Reel.topic_tag != ''
    ).distinct().all()
    categories = db.session.query(Reel.category_tag).filter(
        Reel.video_type == 'instagram',
        Reel.category_tag != None, Reel.category_tag != ''
    ).distinct().all()

    return render_template('instagram_reels.html',
                           reels=reels,
                           pagination=pagination,
                           topics=[t[0] for t in topics],
                           categories=[c[0] for c in categories],
                           current_search=search,
                           current_sort=sort_by,
                           current_category=category,
                           current_topic=topic)


@app.route('/reels/youtube')
def youtube_reels():
    """All YouTube videos — dedicated page"""
    search = request.args.get('search', '')
    sort_by = request.args.get('sort', 'latest')
    category = request.args.get('category', '')
    topic = request.args.get('topic', '')
    page = request.args.get('page', 1, type=int)
    per_page = 18

    query = Reel.query.filter(Reel.video_type.in_(['youtube', 'youtube_short']), Reel.is_visible == True)
    if search:
        query = query.filter(Reel.title.ilike(f'%{search}%'))
    if category:
        query = query.filter(Reel.category_tag == category)
    if topic:
        query = query.filter(Reel.topic_tag == topic)
    if sort_by == 'oldest':
        query = query.order_by(Reel.created_at.asc())
    elif sort_by == 'popular':
        query = query.order_by(Reel.view_count.desc())
    else:
        query = query.order_by(Reel.created_at.desc())

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    reels = [r.to_dict() for r in pagination.items]

    topics = db.session.query(Reel.topic_tag).filter(
        Reel.video_type.in_(['youtube', 'youtube_short']),
        Reel.topic_tag != None, Reel.topic_tag != ''
    ).distinct().all()
    categories = db.session.query(Reel.category_tag).filter(
        Reel.video_type.in_(['youtube', 'youtube_short']),
        Reel.category_tag != None, Reel.category_tag != ''
    ).distinct().all()

    return render_template('youtube_reels.html',
                           reels=reels,
                           pagination=pagination,
                           topics=[t[0] for t in topics],
                           categories=[c[0] for c in categories],
                           current_search=search,
                           current_sort=sort_by,
                           current_category=category,
                           current_topic=topic)

@app.route('/reel/<int:reel_id>')
def reel_detail(reel_id):
    """Reel detail page"""
    reel = Reel.query.get_or_404(reel_id)
    
    # Track reel view
    user_id = get_clerk_user_id()
    user = get_clerk_user()
    user_email = user.get('email_addresses', [{}])[0].get('email_address') if user else None
    UserActivity.log_activity(
        user_id=user_id,
        user_email=user_email,
        activity_type='reel_view',
        resource_type='reel',
        resource_id=reel_id,
        request_obj=request,
        data_size=10000  # Estimated size for reel page
    )
    
    # Increment view count
    if reel.view_count is None:
        reel.view_count = 0
    reel.view_count += 1
    db.session.commit()
    
    # Get reel data
    reel_data = reel.to_dict()

    # Process video URL — get embed URL, original URL, and type
    if reel_data.get('video_url'):
        vinfo = get_video_info(reel_data['video_url'], reel_data.get('video_type', 'auto'))
        reel_data['embed_url'] = vinfo['embed_url']
        reel_data['original_url'] = vinfo['original_url']
        reel_data['detected_type'] = vinfo['video_type']
        reel_data['is_instagram'] = vinfo['video_type'] == 'instagram'
    else:
        reel_data['embed_url'] = None
        reel_data['original_url'] = ''
        reel_data['detected_type'] = 'unknown'
        reel_data['is_instagram'] = False

    # Get related reels from same topic
    related_reels = []
    if reel.topic_tag:
        related_reels = Reel.query.filter(
            Reel.topic_tag == reel.topic_tag,
            Reel.id != reel_id
        ).order_by(Reel.created_at.desc()).limit(6).all()
        related_reels = [r.to_dict() for r in related_reels]
    
    return render_template('reel_detail.html', reel=reel_data, related_reels=related_reels)

_DEFAULT_CONTACT_PAGE_CONFIG = {
    "heading": "Follow The Journey",
    "subtitle": "Stay updated with latest content",
}

_DEFAULT_CONTACT_STATS = [
    {"id": 1, "icon": "fas fa-clock",      "icon_color": "text-primary", "title": "24-48 Hours",   "description": "Average Response Time", "sort_order": 0, "is_enabled": True},
    {"id": 2, "icon": "fas fa-shield-alt", "icon_color": "text-success", "title": "Confidential",  "description": "Your Privacy Matters",  "sort_order": 1, "is_enabled": True},
    {"id": 3, "icon": "fas fa-heart",      "icon_color": "text-danger",  "title": "Genuine",       "description": "Real Conversations",    "sort_order": 2, "is_enabled": True},
]

def _get_contact_page_config():
    rec = SiteContent.query.filter_by(content_key='contact_page_config').first()
    if not rec:
        rec = SiteContent(content_key='contact_page_config', content_data=json.dumps(_DEFAULT_CONTACT_PAGE_CONFIG))
        db.session.add(rec)
        db.session.commit()
        return dict(_DEFAULT_CONTACT_PAGE_CONFIG)
    return json.loads(rec.content_data)

def _get_contact_stats(enabled_only=False):
    rec = SiteContent.query.filter_by(content_key='contact_stats').first()
    if not rec:
        stats = [dict(s) for s in _DEFAULT_CONTACT_STATS]
        rec = SiteContent(content_key='contact_stats', content_data=json.dumps(stats))
        db.session.add(rec)
        db.session.commit()
    else:
        stats = json.loads(rec.content_data)
    if enabled_only:
        stats = [s for s in stats if s.get('is_enabled', True)]
    stats.sort(key=lambda s: s.get('sort_order', 0))
    return stats

_DEFAULT_CONTACT_CARDS = [
    {"id": 1, "icon": "fas fa-question-circle", "title": "General Questions",
     "description": "Man me kuch hai? toh pouch loh…",
     "email": "ask@kshitizjaiswal.in", "sort_order": 0, "is_enabled": True},
    {"id": 2, "icon": "fas fa-search", "title": "Sources & Research",
     "description": "Tumeh doubt hai meri reel ke sources peh?",
     "email": "sources@kshitizjaiswal.in", "sort_order": 1, "is_enabled": True},
    {"id": 3, "icon": "fas fa-handshake", "title": "Collaboration",
     "description": "Kernah collaborate Ya Chatteh ho aau mei?",
     "email": "invite@kshitizjaiswal.in", "sort_order": 2, "is_enabled": True},
    {"id": 4, "icon": "fas fa-comment-alt", "title": "Feedback & Tips",
     "description": "Chahteh ho keru suddhar? ya dena hai raaz?",
     "email": "feedback@kshitizjaiswal.in", "sort_order": 3, "is_enabled": True},
]

def _get_contact_cards(enabled_only=False):
    """Load contact cards from DB, seeding defaults on first run."""
    rec = SiteContent.query.filter_by(content_key='contact_cards').first()
    if not rec:
        cards = _DEFAULT_CONTACT_CARDS[:]
        rec = SiteContent(content_key='contact_cards', content_data=json.dumps(cards))
        db.session.add(rec)
        db.session.commit()
    else:
        cards = json.loads(rec.content_data)
    if enabled_only:
        cards = [c for c in cards if c.get('is_enabled', True)]
    cards.sort(key=lambda c: c.get('sort_order', 0))
    return cards

@app.route('/contact')
def contact():
    """Contact page"""
    cards = _get_contact_cards(enabled_only=True)
    page_config = _get_contact_page_config()
    contact_stats = _get_contact_stats(enabled_only=True)
    platform_colors = {
        name.lower(): color
        for name, _icon, color, _order in SocialLink.DEFAULT_PLATFORMS
    }
    social_links = SocialLink.get_active_links()
    return render_template('contact.html', cards=cards,
                           page_config=page_config,
                           contact_stats=contact_stats,
                           social_links=social_links,
                           platform_colors=platform_colors)

# ── Admin: Contact Page Settings (heading / subtitle) ────────────────────────

@app.route('/admin/contact-page-settings', methods=['GET', 'POST'])
def admin_contact_page_settings():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    if request.method == 'POST':
        config = {
            'heading':  request.form.get('heading', 'Follow The Journey').strip(),
            'subtitle': request.form.get('subtitle', '').strip(),
        }
        rec = SiteContent.query.filter_by(content_key='contact_page_config').first()
        if rec:
            rec.content_data = json.dumps(config)
        else:
            db.session.add(SiteContent(content_key='contact_page_config', content_data=json.dumps(config)))
        db.session.commit()
        flash('Contact page settings saved!', 'success')
        return redirect(url_for('admin_contact_page_settings'))
    config = _get_contact_page_config()
    return render_template('admin/contact_page_settings.html', config=config)

# ── Admin: Contact Stats ──────────────────────────────────────────────────────

@app.route('/admin/contact-stats')
def admin_contact_stats():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    stats = _get_contact_stats()
    return render_template('admin/contact_stats.html', stats=stats)

@app.route('/admin/contact-stats/add', methods=['GET', 'POST'])
def admin_add_contact_stat():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    if request.method == 'POST':
        rec = SiteContent.query.filter_by(content_key='contact_stats').first()
        stats = json.loads(rec.content_data) if rec else []
        max_id = max((s.get('id', 0) for s in stats), default=0)
        stats.append({
            'id': max_id + 1,
            'icon':        request.form.get('icon', 'fas fa-star').strip(),
            'icon_color':  request.form.get('icon_color', 'text-primary').strip(),
            'title':       request.form.get('title', '').strip(),
            'description': request.form.get('description', '').strip(),
            'sort_order':  len(stats),
            'is_enabled':  request.form.get('is_enabled') == '1',
        })
        if rec:
            rec.content_data = json.dumps(stats)
        else:
            db.session.add(SiteContent(content_key='contact_stats', content_data=json.dumps(stats)))
        db.session.commit()
        flash('Stat item added!', 'success')
        return redirect(url_for('admin_contact_stats'))
    return render_template('admin/contact_stat_form.html', stat=None, title='Add Stat Item')

@app.route('/admin/contact-stats/edit/<int:stat_id>', methods=['GET', 'POST'])
def admin_edit_contact_stat(stat_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    rec = SiteContent.query.filter_by(content_key='contact_stats').first()
    stats = json.loads(rec.content_data) if rec else []
    stat = next((s for s in stats if s.get('id') == stat_id), None)
    if stat is None:
        flash('Stat item not found.', 'error')
        return redirect(url_for('admin_contact_stats'))
    if request.method == 'POST':
        stat['icon']        = request.form.get('icon', stat['icon']).strip()
        stat['icon_color']  = request.form.get('icon_color', stat.get('icon_color', 'text-primary')).strip()
        stat['title']       = request.form.get('title', stat['title']).strip()
        stat['description'] = request.form.get('description', stat['description']).strip()
        stat['is_enabled']  = request.form.get('is_enabled') == '1'
        rec.content_data = json.dumps(stats)
        db.session.commit()
        flash('Stat item updated!', 'success')
        return redirect(url_for('admin_contact_stats'))
    return render_template('admin/contact_stat_form.html', stat=stat, title='Edit Stat Item')

@app.route('/admin/contact-stats/delete/<int:stat_id>')
def admin_delete_contact_stat(stat_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    rec = SiteContent.query.filter_by(content_key='contact_stats').first()
    if rec:
        stats = [s for s in json.loads(rec.content_data) if s.get('id') != stat_id]
        rec.content_data = json.dumps(stats)
        db.session.commit()
        flash('Stat item deleted.', 'success')
    return redirect(url_for('admin_contact_stats'))

@app.route('/admin/contact-stats/toggle/<int:stat_id>')
def admin_toggle_contact_stat(stat_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    rec = SiteContent.query.filter_by(content_key='contact_stats').first()
    if rec:
        stats = json.loads(rec.content_data)
        for s in stats:
            if s.get('id') == stat_id:
                s['is_enabled'] = not s.get('is_enabled', True)
                break
        rec.content_data = json.dumps(stats)
        db.session.commit()
    return redirect(url_for('admin_contact_stats'))

@app.route('/admin/contact-stats/reorder', methods=['POST'])
def admin_reorder_contact_stats():
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    order = data.get('order', [])
    rec = SiteContent.query.filter_by(content_key='contact_stats').first()
    if rec and order:
        stats = json.loads(rec.content_data)
        pos_map = {int(sid): idx for idx, sid in enumerate(order)}
        for s in stats:
            s['sort_order'] = pos_map.get(s.get('id'), 999)
        stats.sort(key=lambda s: s['sort_order'])
        rec.content_data = json.dumps(stats)
        db.session.commit()
    return jsonify({'success': True})

# ── Admin: Social Links reorder (AJAX) ───────────────────────────────────────

@app.route('/admin/social-links/reorder', methods=['POST'])
def admin_reorder_social_links():
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    order = data.get('order', [])
    if order:
        for idx, link_id in enumerate(order):
            lnk = SocialLink.query.get(int(link_id))
            if lnk:
                lnk.sort_order = idx
        db.session.commit()
    return jsonify({'success': True})

# ── Admin: Contact Cards ──────────────────────────────────────────────────────

@app.route('/admin/contact-cards')
def admin_contact_cards():
    """Admin: manage contact cards"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    cards = _get_contact_cards()
    return render_template('admin/contact_cards.html', cards=cards)

@app.route('/admin/contact-cards/add', methods=['GET', 'POST'])
def admin_add_contact_card():
    """Admin: add a new contact card"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    if request.method == 'POST':
        rec = SiteContent.query.filter_by(content_key='contact_cards').first()
        cards = json.loads(rec.content_data) if rec else []
        max_id = max((c.get('id', 0) for c in cards), default=0)
        new_card = {
            'id': max_id + 1,
            'icon': request.form.get('icon', 'fas fa-envelope').strip(),
            'title': request.form.get('title', '').strip(),
            'description': request.form.get('description', '').strip(),
            'email': request.form.get('email', '').strip(),
            'sort_order': len(cards),
            'is_enabled': request.form.get('is_enabled') == '1',
        }
        cards.append(new_card)
        if rec:
            rec.content_data = json.dumps(cards)
        else:
            rec = SiteContent(content_key='contact_cards', content_data=json.dumps(cards))
            db.session.add(rec)
        db.session.commit()
        flash('Contact card added successfully!', 'success')
        return redirect(url_for('admin_contact_cards'))
    return render_template('admin/contact_card_form.html', card=None, title='Add Contact Card')

@app.route('/admin/contact-cards/edit/<int:card_id>', methods=['GET', 'POST'])
def admin_edit_contact_card(card_id):
    """Admin: edit an existing contact card"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    rec = SiteContent.query.filter_by(content_key='contact_cards').first()
    cards = json.loads(rec.content_data) if rec else []
    card = next((c for c in cards if c.get('id') == card_id), None)
    if card is None:
        flash('Contact card not found.', 'error')
        return redirect(url_for('admin_contact_cards'))
    if request.method == 'POST':
        card['icon'] = request.form.get('icon', card['icon']).strip()
        card['title'] = request.form.get('title', card['title']).strip()
        card['description'] = request.form.get('description', card['description']).strip()
        card['email'] = request.form.get('email', card['email']).strip()
        card['is_enabled'] = request.form.get('is_enabled') == '1'
        rec.content_data = json.dumps(cards)
        db.session.commit()
        flash('Contact card updated successfully!', 'success')
        return redirect(url_for('admin_contact_cards'))
    return render_template('admin/contact_card_form.html', card=card, title='Edit Contact Card')

@app.route('/admin/contact-cards/delete/<int:card_id>')
def admin_delete_contact_card(card_id):
    """Admin: delete a contact card"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    rec = SiteContent.query.filter_by(content_key='contact_cards').first()
    if rec:
        cards = json.loads(rec.content_data)
        cards = [c for c in cards if c.get('id') != card_id]
        rec.content_data = json.dumps(cards)
        db.session.commit()
        flash('Contact card deleted.', 'success')
    return redirect(url_for('admin_contact_cards'))

@app.route('/admin/contact-cards/toggle/<int:card_id>')
def admin_toggle_contact_card(card_id):
    """Admin: toggle enabled/disabled for a contact card"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    rec = SiteContent.query.filter_by(content_key='contact_cards').first()
    if rec:
        cards = json.loads(rec.content_data)
        for c in cards:
            if c.get('id') == card_id:
                c['is_enabled'] = not c.get('is_enabled', True)
                break
        rec.content_data = json.dumps(cards)
        db.session.commit()
    return redirect(url_for('admin_contact_cards'))

@app.route('/admin/contact-cards/reorder', methods=['POST'])
def admin_reorder_contact_cards():
    """Admin: save drag-and-drop order (AJAX JSON: {order: [id, id, ...]})"""
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    order = data.get('order', [])
    rec = SiteContent.query.filter_by(content_key='contact_cards').first()
    if rec and order:
        cards = json.loads(rec.content_data)
        id_to_pos = {int(card_id): idx for idx, card_id in enumerate(order)}
        for c in cards:
            c['sort_order'] = id_to_pos.get(c.get('id'), 999)
        cards.sort(key=lambda c: c['sort_order'])
        rec.content_data = json.dumps(cards)
        db.session.commit()
    return jsonify({'success': True})

@app.route('/resources')
def resources():
    """Learning & Resources page"""
    # already imported - SiteContent
    import json
    
    # Get resources from database
    resources_content = SiteContent.query.filter_by(content_key='resources').first()
    resources = json.loads(resources_content.content_data) if resources_content else []
    
    return render_template('resources.html', resources=resources)

@app.route('/resource/<slug>')
def resource_detail(slug):
    """Individual resource detail page"""
    import json
    
    # Get resources from database
    resources_content = SiteContent.query.filter_by(content_key='resources').first()
    resources = json.loads(resources_content.content_data) if resources_content else []
    
    # Find resource by slug
    resource = None
    for r in resources:
        resource_slug = r['link'].split('/')[-1] if r['link'] else ''
        if resource_slug == slug:
            resource = r
            break
    
    if not resource:
        abort(404)
    
    return render_template('resource_detail.html', resource=resource)

@app.route('/upcoming-shows')
def upcoming_shows():
    """Upcoming Shows page"""
    import json
    
    # Get upcoming shows from database
    shows_content = SiteContent.query.filter_by(content_key='upcoming_shows').first()
    shows = json.loads(shows_content.content_data) if shows_content else []
    
    return render_template('upcoming_shows.html', shows=shows)

@app.route('/newsletter', methods=['POST'])
def newsletter_subscribe():
    """Newsletter subscription — supports both form POST and AJAX (JSON) requests"""
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or \
              request.headers.get('Accept', '').startswith('application/json')

    form = NewsletterForm()

    if form.validate_on_submit():
        try:
            phone = request.form.get('phone', '').strip()
            DataManager.add_subscriber(
                form.name.data,
                form.email.data,
                form.place.data or '',
                form.age.data or 0,
                phone=phone
            )
            # Send welcome/thank-you email to subscriber (background — non-blocking)
            try:
                import threading
                from utils import send_subscription_welcome_email
                _em, _nm = form.email.data, form.name.data
                threading.Thread(target=send_subscription_welcome_email, args=(_em, _nm), daemon=True).start()
            except Exception as _mail_err:
                logging.warning(f"Welcome email thread start failed (non-fatal): {_mail_err}")

            if is_ajax:
                return jsonify({'success': True, 'message': 'Successfully subscribed to newsletter!'})
            flash('Successfully subscribed to newsletter!', 'success')
            return redirect(url_for('index') + '?subscribed=1#newsletter')
        except Exception as e:
            logging.error(f"Newsletter subscribe error: {e}")
            if is_ajax:
                return jsonify({'success': False, 'message': 'You may already be subscribed, or an error occurred.'})
            flash('Error subscribing to newsletter. Please try again.', 'error')
    else:
        errors = '; '.join([f for field in form for f in field.errors])
        if is_ajax:
            return jsonify({'success': False, 'message': errors or 'Please fill all fields correctly.'})
        flash('Please fill all fields correctly.', 'error')

    return redirect(url_for('index') + '#newsletter')

@app.route('/vote', methods=['POST'])
def vote_poll():
    """Handle poll voting"""
    form = PollVoteForm()
    
    if form.validate_on_submit():
        # Track poll vote
        user_id = get_clerk_user_id()
        user = get_clerk_user()
        user_email = user.get('email_addresses', [{}])[0].get('email_address') if user else None
        UserActivity.log_activity(
            user_id=user_id,
            user_email=user_email,
            activity_type='poll_vote',
            resource_type='opinion',
            resource_id=form.opinion_id.data,
            request_obj=request,
            data_size=500  # Small data for vote
        )
        
        success = DataManager.vote_poll(form.opinion_id.data, form.option_index.data)
        if success:
            return jsonify({'status': 'success', 'message': 'Vote recorded!'})
        else:
            return jsonify({'status': 'error', 'message': 'Invalid vote'})
    
    return jsonify({'status': 'error', 'message': 'Invalid request'})

@app.route('/polls')
def polls_archive():
    """Poll Archive Page with Search and Filters"""
    # Get filter parameters
    search = request.args.get('search', '')
    sort_by = request.args.get('sort', 'latest')
    topic = request.args.get('topic', '')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    page = request.args.get('page', 1, type=int)
    per_page = 12
    
    # Base query
    query = Opinion.query
    
    # Apply search filter
    if search:
        query = query.filter(
            db.or_(
                Opinion.title.ilike(f'%{search}%'),
                Opinion.description.ilike(f'%{search}%'),
                Opinion.poll_question.ilike(f'%{search}%')
            )
        )
    
    # Apply topic filter
    if topic:
        query = query.filter_by(topic_tag=topic)
    
    # Apply date range filter
    if date_from:
        from datetime import datetime
        date_from_obj = datetime.strptime(date_from, '%Y-%m-%d')
        query = query.filter(Opinion.created_at >= date_from_obj)
    
    if date_to:
        from datetime import datetime
        date_to_obj = datetime.strptime(date_to, '%Y-%m-%d')
        query = query.filter(Opinion.created_at <= date_to_obj)
    
    # Apply sorting
    if sort_by == 'oldest':
        query = query.order_by(Opinion.created_at.asc())
    elif sort_by == 'popular':
        # Sort by total votes (calculate from votes JSON)
        opinions_list = query.all()
        opinions_list.sort(key=lambda x: sum(json.loads(x.votes) if x.votes else []), reverse=True)
        # Handle pagination manually for popular sort
        total = len(opinions_list)
        start = (page - 1) * per_page
        end = start + per_page
        opinions = opinions_list[start:end]
        
        # Format opinions
        formatted_opinions = []
        for opinion in opinions:
            formatted_opinion = opinion.to_dict()
            formatted_opinion['formatted_date'] = opinion.created_at.strftime("%B %d, %Y")
            formatted_opinion['short_description'] = (opinion.description[:100] + '...' 
                                                     if opinion.description and len(opinion.description) > 100 
                                                     else opinion.description or '')
            formatted_opinions.append(formatted_opinion)
        
        # Get topics for filter
        topics = db.session.query(Opinion.topic_tag).filter(Opinion.topic_tag != None, Opinion.topic_tag != '').distinct().all()
        topic_list = [t[0] for t in topics]
        
        return render_template('polls_archive.html',
                             opinions=formatted_opinions,
                             current_search=search,
                             current_sort=sort_by,
                             current_topic=topic,
                             current_date_from=date_from,
                             current_date_to=date_to,
                             topics=topic_list,
                             page=page,
                             total_pages=(total + per_page - 1) // per_page)
    else:  # latest
        query = query.order_by(Opinion.created_at.desc())
    
    # Paginate if not already handled
    if sort_by != 'popular':
        pagination = query.paginate(page=page, per_page=per_page, error_out=False)
        opinions = pagination.items
        total_pages = pagination.pages
        
        # Format opinions
        formatted_opinions = []
        for opinion in opinions:
            formatted_opinion = opinion.to_dict()
            formatted_opinion['formatted_date'] = opinion.created_at.strftime("%B %d, %Y")
            formatted_opinion['short_description'] = (opinion.description[:100] + '...' 
                                                     if opinion.description and len(opinion.description) > 100 
                                                     else opinion.description or '')
            formatted_opinions.append(formatted_opinion)
    
    # Get topics for filter
    topics = db.session.query(Opinion.topic_tag).filter(Opinion.topic_tag != None, Opinion.topic_tag != '').distinct().all()
    topic_list = [t[0] for t in topics]
    
    return render_template('polls_archive.html',
                         opinions=formatted_opinions,
                         current_search=search,
                         current_sort=sort_by,
                         current_topic=topic,
                         current_date_from=date_from,
                         current_date_to=date_to,
                         topics=topic_list,
                         page=page,
                         total_pages=total_pages if sort_by != 'popular' else (len(opinions_list) + per_page - 1) // per_page)

@app.route('/poll/<int:poll_id>')
def poll_detail(poll_id):
    """Individual Poll Detail Page with Related Polls"""
    opinion = Opinion.query.get_or_404(poll_id)
    poll_form = PollVoteForm()
    
    # Convert to dict and calculate percentages
    formatted_opinion = opinion.to_dict()
    from utils import calculate_poll_percentages
    formatted_opinion['percentages'] = calculate_poll_percentages(formatted_opinion['votes'])
    formatted_opinion['total_votes'] = sum(formatted_opinion['votes'])
    formatted_opinion['formatted_date'] = opinion.created_at.strftime("%B %d, %Y")
    
    # Get related polls from same topic
    related_polls = []
    if opinion.topic_tag:
        related_polls_query = Opinion.query.filter(
            Opinion.topic_tag == opinion.topic_tag,
            Opinion.id != poll_id
        ).order_by(Opinion.created_at.desc()).limit(6).all()
        
        for related in related_polls_query:
            related_dict = related.to_dict()
            related_dict['formatted_date'] = related.created_at.strftime("%B %d, %Y")
            related_dict['total_votes'] = sum(json.loads(related.votes) if related.votes else [])
            related_polls.append(related_dict)
    
    return render_template('poll_detail.html', opinion=formatted_opinion, poll_form=poll_form, related_polls=related_polls)

@app.route('/create_payment', methods=['POST'])
def create_payment():
    """Create Razorpay payment order for support payments"""
    try:
        import json
        payment_content = SiteContent.query.filter_by(content_key='payment_settings').first()

        env_key_id = os.environ.get('RAZORPAY_KEY_ID', '')
        env_key_secret = os.environ.get('RAZORPAY_KEY_SECRET', '')
        if env_key_id and env_key_secret:
            dynamic_client = razorpay.Client(auth=(env_key_id, env_key_secret))
        elif payment_content:
            payment_settings = json.loads(payment_content.content_data)
            razorpay_key_id = payment_settings.get('razorpay_key_id')
            razorpay_key_secret = payment_settings.get('razorpay_key_secret')
            if razorpay_key_id and razorpay_key_secret:
                dynamic_client = razorpay.Client(auth=(razorpay_key_id, razorpay_key_secret))
            else:
                dynamic_client = razorpay_client
        else:
            dynamic_client = razorpay_client

        key_in_use = env_key_id[:12] if env_key_id else 'DB/fallback'
        logging.info(f"[RAZORPAY] create_payment using key: {key_in_use}...")

        data = request.json or {}
        amount = int(data.get('amount', 10)) * 100  # Convert to paise
        buyer_name = data.get('name', '')
        buyer_email = data.get('email', '')
        buyer_phone = data.get('phone', '')

        # FIX: receipt must be unique — include timestamp so duplicate amounts don't collide
        import time
        receipt = f'sup_{int(time.time())}_{amount // 100}'

        order_data = {
            'amount': amount,
            'currency': 'INR',
            'receipt': receipt,
            'payment_capture': 1,
            'notes': {
                'type': 'support',
                'buyer_name': buyer_name,
                'buyer_email': buyer_email,
                'buyer_phone': buyer_phone
            }
        }

        logging.info(f"[RAZORPAY] Creating support order: amount={amount} paise (₹{amount//100}), receipt={receipt}, buyer={buyer_email or buyer_name}")
        order = dynamic_client.order.create(data=order_data)
        logging.info(f"[RAZORPAY] Support order created: order_id={order['id']}, amount={order['amount']}, status={order['status']}")

        return jsonify({
            'status': 'success',
            'order_id': order['id'],
            'amount': order['amount'],
            'currency': order['currency']
        })

    except Exception as e:
        logging.error(f"[RAZORPAY] create_payment FAILED: {type(e).__name__}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': str(e)})

@app.route('/admin/subscribers')
def admin_subscribers():
    """Admin subscribers management"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    subscribers = [s.to_dict() for s in Subscriber.query.order_by(Subscriber.subscribed_at.desc()).all()]
    return render_template('admin/subscribers.html', subscribers=subscribers)

@app.route('/admin/subscribers/<int:subscriber_id>/delete', methods=['POST'])
def admin_delete_subscriber(subscriber_id):
    """Delete a subscriber"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    sub = Subscriber.query.get_or_404(subscriber_id)
    db.session.delete(sub)
    db.session.commit()
    flash('Subscriber deleted.', 'success')
    return redirect(url_for('admin_subscribers'))

@app.route('/admin')
def admin_dashboard():
    """Admin dashboard"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    content = DataManager.get_content()
    subscribers = [s.to_dict() for s in Subscriber.query.all()]
    reels_section_visible = SiteConfig.get('reels_section_visible', 'true') == 'true'

    # Build real recent activities from DB
    recent_activities = []
    try:
        for r in Reel.query.order_by(Reel.created_at.desc()).limit(5).all():
            if r.created_at:
                recent_activities.append({
                    'icon': 'fa-video', 'color': 'primary',
                    'text': f'Reel added: <strong>{r.title[:50]}</strong>',
                    'timestamp': r.created_at,
                })
        for s in Subscriber.query.order_by(Subscriber.subscribed_at.desc()).limit(5).all():
            if s.subscribed_at:
                recent_activities.append({
                    'icon': 'fa-user-plus', 'color': 'success',
                    'text': f'New subscriber: <strong>{s.name}</strong>',
                    'timestamp': s.subscribed_at,
                })
        for o in Opinion.query.order_by(Opinion.created_at.desc()).limit(3).all():
            if o.created_at:
                recent_activities.append({
                    'icon': 'fa-poll', 'color': 'info',
                    'text': f'Opinion created: <strong>{o.title[:50]}</strong>',
                    'timestamp': o.created_at,
                })
        for c in Course.query.order_by(Course.created_at.desc()).limit(3).all():
            if c.created_at:
                recent_activities.append({
                    'icon': 'fa-book', 'color': 'warning',
                    'text': f'Course added: <strong>{c.title[:50]}</strong>',
                    'timestamp': c.created_at,
                })
        recent_activities.sort(key=lambda x: x['timestamp'], reverse=True)
        recent_activities = recent_activities[:10]
    except Exception as _e:
        logging.warning(f'Dashboard recent activities query error: {_e}')
        db.session.rollback()
        recent_activities = []

    return render_template('admin/dashboard.html',
                           content=content,
                           subscribers=subscribers,
                           reels_section_visible=reels_section_visible,
                           recent_activities=recent_activities)

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    """Admin login with brute-force protection"""
    if 'admin_logged_in' in session:
        return redirect(url_for('admin_dashboard'))

    form = AdminLoginForm()
    ip   = _client_ip()

    # Check lockout before processing
    locked, secs = _is_locked_out(ip)
    if locked:
        mins = secs // 60
        flash(f'Too many failed attempts. Try again in {mins} minute(s).', 'error')
        return render_template('admin/login.html', form=form, locked=True, lockout_secs=secs)

    if form.validate_on_submit():
        username = form.username.data.strip()
        if AdminUser.verify_admin(username, form.password.data):
            _record_attempt(ip, success=True, username=username)
            session['admin_logged_in'] = True
            session['admin_last_activity'] = datetime.utcnow().timestamp()
            flash('Successfully logged in!', 'success')
            return redirect(url_for('admin_dashboard'))
        else:
            _record_attempt(ip, success=False, username=username)
            locked, secs = _is_locked_out(ip)
            rec = _login_attempts.get(ip, {})
            remaining_attempts = max(0, _LOCKOUT_MAX - rec.get('count', 0))
            if locked:
                mins = secs // 60
                flash(f'Too many failed attempts. Account locked for {mins} minute(s).', 'error')
            else:
                flash(f'Invalid credentials! {remaining_attempts} attempt(s) remaining before lockout.', 'error')

    return render_template('admin/login.html', form=form, locked=False, lockout_secs=0)

@app.route('/admin/logout')
def admin_logout():
    """Admin logout"""
    session.pop('admin_logged_in', None)
    flash('Successfully logged out!', 'success')
    return redirect(url_for('index'))

@app.route('/admin/fetch-video-meta')
def admin_fetch_video_meta():
    """Fetch title, thumbnail, and description from a YouTube/Instagram URL."""
    if 'admin_logged_in' not in session:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401

    url = request.args.get('url', '').strip()
    if not url:
        return jsonify({'success': False, 'error': 'No URL provided'})

    import re as _re
    import requests as _req

    headers = {
        'User-Agent': (
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
            'AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/120.0.0.0 Safari/537.36'
        )
    }

    title = ''
    thumbnail = ''
    description = ''

    def _og(html, prop):
        """Extract og/meta tag content — handles both property= and name= variants."""
        m = _re.search(
            r'<meta[^>]+(?:property|name)=["\']' + _re.escape(prop) + r'["\'][^>]+content=["\'](.*?)["\']',
            html, _re.IGNORECASE
        ) or _re.search(
            r'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:property|name)=["\']' + _re.escape(prop) + r'["\']',
            html, _re.IGNORECASE
        )
        return m.group(1).strip() if m else ''

    try:
        # ── YouTube ──────────────────────────────────────────────────
        yt_id = None
        for pat in [
            r'youtube\.com/shorts/([A-Za-z0-9_-]{11})',
            r'youtube\.com/watch\?(?:.*&)?v=([A-Za-z0-9_-]{11})',
            r'youtu\.be/([A-Za-z0-9_-]{11})',
        ]:
            m = _re.search(pat, url)
            if m:
                yt_id = m.group(1)
                break

        if yt_id:
            # oEmbed → reliable title + thumbnail
            oembed = _req.get(
                f'https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={yt_id}&format=json',
                timeout=8
            )
            if oembed.status_code == 200:
                od = oembed.json()
                title = od.get('title', '')
                thumbnail = od.get('thumbnail_url', '')

            # Fall back to maxresdefault if oEmbed thumbnail missing
            if not thumbnail:
                thumbnail = f'https://img.youtube.com/vi/{yt_id}/maxresdefault.jpg'

            # Fetch page for og:description
            page = _req.get(
                f'https://www.youtube.com/watch?v={yt_id}',
                headers=headers, timeout=8
            )
            if page.status_code == 200:
                description = _og(page.text, 'og:description')
                if not title:
                    title = _og(page.text, 'og:title')

        # ── Instagram ────────────────────────────────────────────────
        elif 'instagram.com' in url:
            ig_m = _re.search(r'instagram\.com/(?:p|reel)/([A-Za-z0-9_-]+)', url)

            # 1) Try noembed.com (aggregator — works without app token)
            try:
                nb = _req.get(
                    f'https://noembed.com/embed?url={url}',
                    headers=headers, timeout=8
                )
                if nb.status_code == 200:
                    nd = nb.json()
                    if not nd.get('error'):
                        title = nd.get('title', '')
                        thumbnail = nd.get('thumbnail_url', '')
            except Exception:
                pass

            # 2) Try official Instagram oEmbed
            if not title:
                try:
                    oembed = _req.get(
                        f'https://www.instagram.com/oembed/?url={url}',
                        headers=headers, timeout=8
                    )
                    if oembed.status_code == 200:
                        od = oembed.json()
                        title = od.get('title', '')
                        thumbnail = od.get('thumbnail_url', '')
                except Exception:
                    pass

            # 3) Page scrape (best-effort — Instagram often 429s servers)
            if not title:
                try:
                    page = _req.get(url, headers=headers, timeout=8)
                    if page.status_code == 200:
                        title = _og(page.text, 'og:title')
                        if not thumbnail:
                            thumbnail = _og(page.text, 'og:image')
                        description = _og(page.text, 'og:description')
                except Exception:
                    pass

            # 4) Auto-fill title from shortcode so admin at least has a placeholder
            if not title and ig_m:
                shortcode = ig_m.group(1)
                title = f'Instagram Reel ({shortcode})'

        # ── Generic fallback ─────────────────────────────────────────
        else:
            page = _req.get(url, headers=headers, timeout=8)
            if page.status_code == 200:
                title = _og(page.text, 'og:title')
                thumbnail = _og(page.text, 'og:image')
                description = _og(page.text, 'og:description')

        if not title and not thumbnail:
            return jsonify({'success': False, 'error': 'Could not fetch metadata. Instagram requires login — please enter the title manually and upload a thumbnail screenshot.'})

        return jsonify({
            'success': True,
            'title': title,
            'thumbnail': thumbnail,
            'description': description,
            'partial': not thumbnail,
        })

    except Exception as exc:
        return jsonify({'success': False, 'error': f'Request failed: {exc}'})


@app.route('/admin/reel/add', methods=['GET', 'POST'])
def admin_add_reel():
    """Add new reel"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    form = ReelForm()
    
    if form.validate_on_submit():
        # already imported - Reel, db
        import json
        
        # Handle thumbnail upload
        thumbnail_url = None
        if form.thumbnail.data:
            thumbnail_url = save_uploaded_file(form.thumbnail.data, 'reels')
        
        # Process sources
        sources = [s.strip() for s in (form.sources.data or '').split('\n') if s.strip()]
        
        # Handle thumbnail URL fallback
        if not thumbnail_url and form.thumbnail_url.data:
            thumbnail_url = form.thumbnail_url.data

        # Handle direct video file upload
        video_file_path = ''
        if form.video_type.data == 'direct' and form.video_file.data and form.video_file.data.filename:
            vpath, _, verr = save_video_file(form.video_file.data, 'reels')
            if vpath:
                video_file_path = vpath

        new_reel = Reel(
            title=form.title.data,
            thumbnail=thumbnail_url or '',
            video_url=form.video_url.data or '',
            video_file_path=video_file_path,
            video_type=form.video_type.data or 'instagram',
            card_layout=form.card_layout.data or 'portrait',
            sort_order=form.sort_order.data or 0,
            behind_thought=form.behind_thought.data or '',
            sources=json.dumps(sources),
            extra_context=form.extra_context.data or '',
            category_tag=form.category_tag.data or '',
            topic_tag=form.topic_tag.data or '',
            is_featured=bool(int(form.is_featured.data)),
            is_visible=bool(int(form.is_visible.data)),
            view_count=0,
            youtube_url=form.youtube_url.data or '',
            instagram_reel_url=form.instagram_reel_url.data or '',
        )
        
        db.session.add(new_reel)
        db.session.commit()
        
        flash('Reel added successfully!', 'success')
        _action = request.form.get('_action', 'save')
        if _action == 'save_and_add':
            return redirect(url_for('admin_add_reel'))
        elif _action == 'save_and_stay':
            return redirect(url_for('admin_edit_reel', reel_id=new_reel.id))
        return redirect(url_for('admin_content_manager') + '#reels')
    
    return render_template('admin/reel_form.html', form=form, title='Add New Reel')

@app.route('/admin/opinion/add', methods=['GET', 'POST'])
def admin_add_opinion():
    """Add new opinion"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    form = OpinionForm()
    
    if form.validate_on_submit():
        # already imported - Opinion, db
        import json
        
        poll_options = [form.poll_option1.data, form.poll_option2.data]
        if form.poll_option3.data:
            poll_options.append(form.poll_option3.data)
        
        new_opinion = Opinion(
            title=form.title.data,
            position=form.position.data,
            description=form.description.data or '',
            topic_tag=form.topic_tag.data or '',
            poll_question=form.poll_question.data,
            poll_options=json.dumps(poll_options),
            votes=json.dumps([0] * len(poll_options))
        )
        
        db.session.add(new_opinion)
        db.session.commit()
        
        flash('Opinion added successfully!', 'success')
        return redirect(url_for('admin_dashboard'))
    
    return render_template('admin/opinion_form.html', form=form, title='Add New Opinion')

# Edit and Delete Routes
@app.route('/admin/reel/<int:reel_id>/edit', methods=['GET', 'POST'])
def admin_edit_reel(reel_id):
    """Edit reel"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - Reel, db
    import json
    
    reel = Reel.query.get_or_404(reel_id)
    form = ReelForm()
    
    if form.validate_on_submit():
        # Handle thumbnail upload
        if form.thumbnail.data:
            reel.thumbnail = save_uploaded_file(form.thumbnail.data, 'reels') or reel.thumbnail
        
        # Process sources
        sources = [s.strip() for s in (form.sources.data or '').split('\n') if s.strip()]
        
        # Handle thumbnail URL — always allow URL field to override existing thumbnail
        if not form.thumbnail.data and form.thumbnail_url.data:
            reel.thumbnail = form.thumbnail_url.data

        # Handle direct video file upload
        if form.video_type.data == 'direct' and form.video_file.data and form.video_file.data.filename:
            vpath, _, verr = save_video_file(form.video_file.data, 'reels')
            if vpath:
                reel.video_file_path = vpath
        elif form.video_type.data != 'direct':
            reel.video_file_path = ''

        reel.title = form.title.data
        reel.video_url = form.video_url.data or ''
        reel.video_type = form.video_type.data or 'instagram'
        reel.card_layout = form.card_layout.data or 'portrait'
        reel.sort_order = form.sort_order.data or 0
        reel.behind_thought = form.behind_thought.data or ''
        reel.sources = json.dumps(sources)
        reel.extra_context = form.extra_context.data or ''
        reel.category_tag = form.category_tag.data or ''
        reel.topic_tag = form.topic_tag.data or ''
        reel.is_featured = bool(int(form.is_featured.data))
        reel.is_visible = bool(int(form.is_visible.data))
        reel.youtube_url = form.youtube_url.data or ''
        reel.instagram_reel_url = form.instagram_reel_url.data or ''
        
        db.session.commit()
        
        flash('Reel updated successfully!', 'success')
        _action = request.form.get('_action', 'save')
        if _action == 'save_and_add':
            return redirect(url_for('admin_add_reel'))
        elif _action == 'save_and_stay':
            return redirect(url_for('admin_edit_reel', reel_id=reel_id))
        return redirect(url_for('admin_content_manager') + '#reels')
    
    # Pre-populate form with existing data
    if request.method == 'GET':
        form.title.data = reel.title
        form.video_url.data = reel.video_url
        form.video_type.data = reel.video_type or 'auto'
        form.card_layout.data = reel.card_layout or 'standard'
        form.sort_order.data = reel.sort_order or 0
        form.behind_thought.data = reel.behind_thought
        form.sources.data = '\n'.join(json.loads(reel.sources) if reel.sources else [])
        form.extra_context.data = reel.extra_context
        form.category_tag.data = reel.category_tag or ''
        form.topic_tag.data = reel.topic_tag or ''
        form.is_featured.data = '1' if reel.is_featured else '0'
        form.is_visible.data = '0' if reel.is_visible is False else '1'
        form.youtube_url.data = reel.youtube_url or ''
        form.instagram_reel_url.data = reel.instagram_reel_url or ''
    
    return render_template('admin/reel_form.html', form=form, title='Edit Reel', reel=reel)

@app.route('/admin/reel/<int:reel_id>/delete', methods=['POST'])
def admin_delete_reel(reel_id):
    """Delete reel"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    reel = Reel.query.get_or_404(reel_id)
    db.session.delete(reel)
    db.session.commit()
    flash('Reel deleted successfully!', 'success')
    return redirect(url_for('admin_content_manager') + '#reels')


@app.route('/admin/reel/<int:reel_id>/toggle-visible', methods=['POST'])
def admin_toggle_reel_visible(reel_id):
    """Toggle per-reel visibility"""
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    reel = Reel.query.get_or_404(reel_id)
    reel.is_visible = not reel.is_visible
    db.session.commit()
    return jsonify({'is_visible': reel.is_visible, 'id': reel.id})


@app.route('/admin/reels/reorder', methods=['POST'])
def admin_reorder_reels():
    """Save new sort order for reels (array of IDs in desired order)"""
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    data = request.get_json(silent=True) or {}
    ordered_ids = data.get('ids', [])
    for idx, reel_id in enumerate(ordered_ids):
        Reel.query.filter_by(id=int(reel_id)).update({'sort_order': idx})
    db.session.commit()
    return jsonify({'status': 'ok', 'count': len(ordered_ids)})


@app.route('/admin/reels/toggle-section', methods=['POST'])
def admin_toggle_reels_section():
    """Toggle whole reels section on/off on homepage (legacy — now uses section_reels_visible)"""
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    current = SiteConfig.get('section_reels_visible', 'true')
    new_val = 'false' if current.lower() == 'true' else 'true'
    SiteConfig.set('section_reels_visible', new_val)
    return jsonify({'reels_section_visible': new_val == 'true'})


@app.route('/admin/section-visibility', methods=['GET', 'POST'])
def admin_section_visibility():
    """Admin page: Show/Hide toggles for all major website sections"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    SECTIONS = [
        {'key': 'hero',         'label': 'Hero Banner',        'icon': 'fas fa-image',          'desc': 'The top banner with name, tagline and CTA buttons.'},
        {'key': 'reels',        'label': 'Reels Section',       'icon': 'fas fa-film',           'desc': 'Scrolling reel cards on the homepage.'},
        {'key': 'support',      'label': 'Support Section',     'icon': 'fas fa-heart',          'desc': 'Subscription tiers and donation area.'},
        {'key': 'statistics',   'label': 'Statistics Bar',      'icon': 'fas fa-chart-bar',      'desc': 'Key numbers — views, followers, supporters.'},
        {'key': 'testimonials', 'label': 'Testimonials',        'icon': 'fas fa-quote-left',     'desc': 'What viewers say about the commentary.'},
        {'key': 'newsletter',   'label': 'Newsletter Section',  'icon': 'fas fa-envelope',       'desc': 'Email signup CTA on the homepage.'},
        {'key': 'courses',      'label': 'Courses Teaser',      'icon': 'fas fa-graduation-cap', 'desc': 'Featured courses preview on the homepage.'},
        {'key': 'footer',       'label': 'Footer',              'icon': 'fas fa-layer-group',    'desc': 'Site-wide footer with links and social icons.'},
    ]

    if request.method == 'POST':
        for s in SECTIONS:
            val = 'true' if request.form.get(f"section_{s['key']}_visible") else 'false'
            SiteConfig.set(f"section_{s['key']}_visible", val)
        flash('Section visibility settings saved!', 'success')
        return redirect(url_for('admin_section_visibility'))

    visibility = {}
    for s in SECTIONS:
        visibility[s['key']] = SiteConfig.get(f"section_{s['key']}_visible", 'true').lower() != 'false'

    # Sub-items for expandable panels — unified format {id, label, is_on, toggle_url, key_field}
    def _norm(id_, label, is_on, url, key):
        return {'id': id_, 'label': label, 'is_on': bool(is_on), 'toggle_url': url, 'key_field': key}

    try:
        sub_reels = [_norm(r.id, r.title, r.is_visible,
                           f'/admin/reel/{r.id}/toggle-visible', 'is_visible')
                     for r in Reel.query.order_by(Reel.sort_order).all()]
    except Exception:
        sub_reels = []
    try:
        sub_tiers = [_norm(t.id, t.name, t.is_active,
                           f'/admin/sv/toggle/tier/{t.id}', 'is_active')
                     for t in SubscriptionTier.query.order_by(SubscriptionTier.sort_order).all()]
    except Exception:
        sub_tiers = []
    try:
        sub_testimonials = [_norm(i, t.get('name', f'Testimonial {i+1}'), t.get('is_visible', True),
                                  f'/admin/sv/toggle/testimonial/{i}', 'is_visible')
                            for i, t in enumerate(_get_testimonials_list())]
    except Exception:
        sub_testimonials = []
    try:
        sub_courses = [_norm(c.id, c.title, c.is_active,
                             f'/admin/sv/toggle/course/{c.id}', 'is_active')
                       for c in Course.query.order_by(Course.sort_order).all()]
    except Exception:
        sub_courses = []

    sub_items = {
        'reels':        sub_reels,
        'support':      sub_tiers,
        'testimonials': sub_testimonials,
        'courses':      sub_courses,
    }

    return render_template('admin/section_visibility.html',
                           sections=SECTIONS, visibility=visibility,
                           sub_items=sub_items)


@app.route('/admin/section-visibility/toggle/<section>', methods=['POST'])
def admin_toggle_section(section):
    """AJAX toggle for a single section — returns new state as JSON"""
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    allowed = ['hero', 'reels', 'support', 'statistics', 'testimonials', 'newsletter', 'courses', 'footer']
    if section not in allowed:
        return jsonify({'error': 'Invalid section'}), 400
    current = SiteConfig.get(f'section_{section}_visible', 'true')
    new_val = 'false' if current.lower() == 'true' else 'true'
    SiteConfig.set(f'section_{section}_visible', new_val)
    return jsonify({'visible': new_val == 'true', 'section': section})


@app.route('/admin/statistics-section', methods=['GET', 'POST'])
def admin_statistics_section():
    """Admin: Manage statistics section data and visibility"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    from datetime import datetime as _dt

    DEFAULT_STATS = {
        'title': 'By the Numbers',
        'subtitle': 'The reach keeps growing — thanks to you.',
        'stats': [
            {'icon': 'fas fa-users',      'label': 'Followers',       'value': '0',   'auto': '',                 'is_active': True,  'sort_order': 1},
            {'icon': 'fas fa-bell',       'label': 'Subscribers',     'value': '0',   'auto': 'subscriber_count', 'is_active': True,  'sort_order': 2},
            {'icon': 'fas fa-eye',        'label': 'Total Views',     'value': '0',   'auto': '',                 'is_active': True,  'sort_order': 3},
            {'icon': 'fas fa-heart',      'label': 'Likes',           'value': '0',   'auto': '',                 'is_active': True,  'sort_order': 4},
            {'icon': 'fas fa-film',       'label': 'Reels Published', 'value': '0',   'auto': 'reel_count',       'is_active': True,  'sort_order': 5},
            {'icon': 'fas fa-percentage', 'label': 'Engagement Rate', 'value': '0%',  'auto': '',                 'is_active': True,  'sort_order': 6},
            {'icon': 'fas fa-rupee-sign', 'label': 'Total Support',   'value': '₹0',  'auto': 'support_total',    'is_active': True,  'sort_order': 7},
        ]
    }

    # Live DB values for display / auto-sync
    try:
        live_subscriber_count = Subscriber.query.count()
    except Exception:
        live_subscriber_count = 0
    try:
        live_reel_count = Reel.query.filter_by(is_visible=True).count()
    except Exception:
        live_reel_count = 0
    try:
        _rows = db.session.query(
            UserSubscription.amount_paise,
            UserSubscription.paid_count
        ).filter(UserSubscription.status == 'active').all()
        _total_paise = sum((r.amount_paise or 0) * (r.paid_count or 0) for r in _rows)
        live_support_total = '₹{:,}'.format(_total_paise // 100)
        live_active_supporters = len(_rows)
    except Exception:
        live_support_total = '₹0'
        live_active_supporters = 0

    if request.method == 'POST':
        title    = request.form.get('title', 'By the Numbers').strip()
        subtitle = request.form.get('subtitle', '').strip()

        stats = []
        idx = 0
        while True:
            icon = request.form.get(f'stat_icon_{idx}')
            if icon is None:
                break
            label  = request.form.get(f'stat_label_{idx}', '').strip()
            value  = request.form.get(f'stat_value_{idx}', '').strip()
            auto   = request.form.get(f'stat_auto_{idx}', '')
            active = request.form.get(f'stat_active_{idx}', '0') == '1'
            if icon.strip() or label:
                stats.append({
                    'icon': icon.strip(),
                    'label': label,
                    'value': value,
                    'auto': auto,
                    'is_active': active,
                    'sort_order': idx + 1,
                })
            idx += 1

        data = {'title': title, 'subtitle': subtitle, 'stats': stats}
        record = SiteContent.query.filter_by(content_key='statistics_data').first()
        if record:
            record.content_data = json.dumps(data)
            record.updated_at   = _dt.utcnow()
        else:
            record = SiteContent(content_key='statistics_data', content_data=json.dumps(data))
            db.session.add(record)
        db.session.commit()
        flash('Statistics section saved — changes are now live on the website.', 'success')
        return redirect(url_for('admin_statistics_section'))

    record = SiteContent.query.filter_by(content_key='statistics_data').first()
    data   = json.loads(record.content_data) if record else DEFAULT_STATS
    if 'stats' not in data:
        data['stats'] = DEFAULT_STATS['stats']

    # Sort by sort_order for admin display
    data['stats'] = sorted(data['stats'], key=lambda s: s.get('sort_order', 999))

    # Back-fill missing fields on old records
    for i, s in enumerate(data['stats']):
        s.setdefault('is_active', True)
        s.setdefault('sort_order', i + 1)

    is_visible = SiteConfig.get('section_statistics_visible', 'true').lower() != 'false'

    enabled_count  = sum(1 for s in data['stats'] if s.get('is_active', True))
    disabled_count = len(data['stats']) - enabled_count

    return render_template('admin/statistics_section.html',
                           data=data,
                           is_visible=is_visible,
                           live_subscriber_count=live_subscriber_count,
                           live_reel_count=live_reel_count,
                           live_support_total=live_support_total,
                           live_active_supporters=live_active_supporters,
                           enabled_count=enabled_count,
                           disabled_count=disabled_count)


@app.route('/admin/statistics-section/toggle-visibility', methods=['POST'])
def admin_toggle_statistics_visibility():
    """Toggle the entire statistics section visibility."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    current = SiteConfig.get('section_statistics_visible', 'true')
    new_val = 'false' if current.lower() == 'true' else 'true'
    SiteConfig.set('section_statistics_visible', new_val)
    status = 'visible' if new_val == 'true' else 'hidden'
    flash(f'Statistics section is now {status} on the website.', 'success')
    return redirect(url_for('admin_statistics_section'))


@app.route('/admin/stat/toggle', methods=['POST'])
def admin_toggle_stat():
    """Toggle a single stat item's is_active flag."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    from datetime import datetime as _dt
    stat_idx = request.form.get('stat_idx', type=int)
    record = SiteContent.query.filter_by(content_key='statistics_data').first()
    if record and stat_idx is not None:
        data  = json.loads(record.content_data)
        stats = data.get('stats', [])
        if 0 <= stat_idx < len(stats):
            stats[stat_idx]['is_active'] = not stats[stat_idx].get('is_active', True)
            record.content_data = json.dumps(data)
            record.updated_at   = _dt.utcnow()
            db.session.commit()
            label  = stats[stat_idx].get('label', 'Stat')
            status = 'enabled' if stats[stat_idx]['is_active'] else 'disabled'
            flash(f'"{label}" {status} — changes are live on the website.', 'success')
    return redirect(url_for('admin_statistics_section'))


@app.route('/admin/opinion/<int:opinion_id>/edit', methods=['GET', 'POST'])
def admin_edit_opinion(opinion_id):
    """Edit opinion"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - Opinion, db
    import json
    
    opinion = Opinion.query.get_or_404(opinion_id)
    form = OpinionForm()
    
    if form.validate_on_submit():
        poll_options = [form.poll_option1.data, form.poll_option2.data]
        if form.poll_option3.data:
            poll_options.append(form.poll_option3.data)
        
        # Preserve existing votes if options haven't changed significantly
        current_votes = json.loads(opinion.votes) if opinion.votes else []
        current_options = json.loads(opinion.poll_options) if opinion.poll_options else []
        
        # Keep existing votes or reset if options changed
        if len(poll_options) == len(current_options):
            new_votes = current_votes
        else:
            new_votes = [0] * len(poll_options)
        
        opinion.title = form.title.data
        opinion.position = form.position.data
        opinion.description = form.description.data or ''
        opinion.topic_tag = form.topic_tag.data or ''
        opinion.poll_question = form.poll_question.data
        opinion.poll_options = json.dumps(poll_options)
        opinion.votes = json.dumps(new_votes)
        
        db.session.commit()
        
        flash('Opinion updated successfully!', 'success')
        return redirect(url_for('admin_dashboard'))
    
    # Pre-populate form with existing data
    if request.method == 'GET':
        form.title.data = opinion.title
        form.position.data = opinion.position
        form.description.data = opinion.description
        form.topic_tag.data = opinion.topic_tag
        form.poll_question.data = opinion.poll_question
        
        poll_options = json.loads(opinion.poll_options) if opinion.poll_options else []
        if len(poll_options) >= 1:
            form.poll_option1.data = poll_options[0]
        if len(poll_options) >= 2:
            form.poll_option2.data = poll_options[1]
        if len(poll_options) >= 3:
            form.poll_option3.data = poll_options[2]
    
    return render_template('admin/opinion_form.html', form=form, title='Edit Opinion', opinion=opinion)

@app.route('/admin/opinion/<int:opinion_id>/delete', methods=['POST'])
def admin_delete_opinion(opinion_id):
    """Delete opinion"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - Opinion, db
    
    opinion = Opinion.query.get_or_404(opinion_id)
    db.session.delete(opinion)
    db.session.commit()
    
    flash('Opinion deleted successfully!', 'success')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/opinion/<int:opinion_id>/results')
def admin_opinion_results(opinion_id):
    """View poll results"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - Opinion
    import json
    
    opinion = Opinion.query.get_or_404(opinion_id)
    poll_options = json.loads(opinion.poll_options) if opinion.poll_options else []
    votes = json.loads(opinion.votes) if opinion.votes else []
    
    total_votes = sum(votes)
    results = []
    for i, option in enumerate(poll_options):
        vote_count = votes[i] if i < len(votes) else 0
        percentage = (vote_count / total_votes * 100) if total_votes > 0 else 0
        results.append({
            'option': option,
            'votes': vote_count,
            'percentage': round(percentage, 1)
        })
    
    return render_template('admin/poll_results.html', opinion=opinion, results=results, total_votes=total_votes)

@app.route('/admin/hero-content', methods=['GET', 'POST'])
def admin_hero_content():
    """Manage hero section content"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SiteContent, db
    import json
    
    form = HeroContentForm()
    
    # Get current hero content
    hero_content = SiteContent.query.filter_by(content_key='hero').first()
    current_hero = json.loads(hero_content.content_data) if hero_content else {
        "name": "Kshitiz Jaiswal",
        "tagline": "Unfiltered Commentator. The content here is selective, but the truth is never biased.",
        "banner_url": "https://pixabay.com/get/g533a6aa47eba4823795ce2e25fdfdbeab9c4946d039afcc8be299199aea4607bcead5e63e650f3598d32b8af6f69fa29cd392bcfe2db7bc9db577a352240b008_1280.jpg"
    }
    
    if form.validate_on_submit():
        # Keep existing URLs as fallback if no new file is uploaded
        existing_desktop = current_hero.get('desktop_url', '')
        existing_mobile  = current_hero.get('mobile_url', '')
        existing_banner  = current_hero.get('banner_url', '')

        # Handle desktop image upload
        desktop_url = save_uploaded_file(form.desktop_image.data, 'hero') or existing_desktop

        # Handle mobile image upload
        mobile_url = save_uploaded_file(form.mobile_image.data, 'hero') or existing_mobile

        # Handle legacy banner image upload
        banner_uploaded = save_uploaded_file(form.banner_image.data, 'hero')
        banner_url = banner_uploaded or existing_banner
        # If no desktop/mobile set yet, promote banner to both
        if banner_uploaded:
            if not desktop_url:
                desktop_url = banner_uploaded
            if not mobile_url:
                mobile_url = banner_uploaded

        # Update hero content
        updated_hero = {
            "name": form.name.data,
            "tagline": form.tagline.data,
            "banner_url": banner_url,
            "desktop_url": desktop_url,
            "mobile_url": mobile_url
        }

        if hero_content:
            hero_content.content_data = json.dumps(updated_hero)
        else:
            hero_content = SiteContent(content_key='hero', content_data=json.dumps(updated_hero))
            db.session.add(hero_content)

        db.session.commit()
        flash('Hero content updated successfully!', 'success')
        return redirect(url_for('admin_hero_content'))

    # Pre-populate text fields; file inputs cannot be pre-populated
    if request.method == 'GET':
        form.name.data = current_hero.get('name', '')
        form.tagline.data = current_hero.get('tagline', '')
    
    return render_template('admin/hero_form.html', form=form, title='Hero Content', current_hero=current_hero)

@app.route('/admin/payment-settings', methods=['GET', 'POST'])
def admin_payment_settings():
    """Manage Razorpay payment settings"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SiteContent, db
    import json
    
    form = PaymentSettingsForm()
    
    # Get current payment settings
    payment_content = SiteContent.query.filter_by(content_key='payment_settings').first()
    current_settings = json.loads(payment_content.content_data) if payment_content else {
        "razorpay_key_id": "",
        "razorpay_key_secret": ""
    }
    
    if form.validate_on_submit():
        # Update payment settings
        updated_settings = {
            "razorpay_key_id": form.razorpay_key_id.data,
            "razorpay_key_secret": form.razorpay_key_secret.data
        }
        
        if payment_content:
            payment_content.content_data = json.dumps(updated_settings)
        else:
            payment_content = SiteContent(content_key='payment_settings', content_data=json.dumps(updated_settings))
            db.session.add(payment_content)
        
        db.session.commit()
        flash('Payment settings updated successfully!', 'success')
        return redirect(url_for('admin_payment_settings'))
    
    # Pre-populate form with current data (hide secret for security)
    if request.method == 'GET':
        form.razorpay_key_id.data = current_settings.get('razorpay_key_id', '')
        # Don't pre-populate secret for security
    
    return render_template('admin/payment_form.html', form=form, title='Payment Settings')

@app.route('/admin/subscription-tiers')
def admin_subscription_tiers():
    """Manage subscription tiers"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SubscriptionTier
    # Create default tiers if none exist
    AdminUser.create_default_tiers()
    
    tiers = SubscriptionTier.query.order_by(SubscriptionTier.sort_order, SubscriptionTier.price).all()
    return render_template('admin/subscription_tiers.html', tiers=tiers)

@app.route('/admin/subscription-tier/add', methods=['GET', 'POST'])
def admin_add_subscription_tier():
    """Add new subscription tier"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    form = SubscriptionTierForm()
    
    if form.validate_on_submit():
        # already imported - SubscriptionTier, db
        import json
        
        # Collect benefits
        benefits = []
        if form.benefit1.data: benefits.append(form.benefit1.data)
        if form.benefit2.data: benefits.append(form.benefit2.data)
        if form.benefit3.data: benefits.append(form.benefit3.data)
        if form.benefit4.data: benefits.append(form.benefit4.data)
        
        # Clear other popular tiers if this one is marked as popular
        if form.is_popular.data == '1':
            SubscriptionTier.query.update({'is_popular': False})
        
        new_tier = SubscriptionTier(
            name=form.name.data,
            price=form.price.data,
            period=form.period.data,
            description=form.description.data,
            icon=form.icon.data or 'fas fa-heart',
            benefits=json.dumps(benefits),
            is_popular=(form.is_popular.data == '1'),
            sort_order=form.sort_order.data,
            payment_link=form.payment_link.data.strip() or None
        )
        
        db.session.add(new_tier)
        db.session.commit()
        
        flash('Subscription tier added successfully!', 'success')
        return redirect(url_for('admin_subscription_tiers'))
    
    return render_template('admin/subscription_tier_form.html', form=form, title='Add Subscription Tier')

@app.route('/admin/subscription-tier/<int:tier_id>/edit', methods=['GET', 'POST'])
def admin_edit_subscription_tier(tier_id):
    """Edit subscription tier"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SubscriptionTier, db
    import json
    
    tier = SubscriptionTier.query.get_or_404(tier_id)
    form = SubscriptionTierForm(obj=tier)
    
    if form.validate_on_submit():
        # Collect benefits
        benefits = []
        if form.benefit1.data: benefits.append(form.benefit1.data)
        if form.benefit2.data: benefits.append(form.benefit2.data)
        if form.benefit3.data: benefits.append(form.benefit3.data)
        if form.benefit4.data: benefits.append(form.benefit4.data)
        
        # Clear other popular tiers if this one is marked as popular
        if form.is_popular.data == '1' and not tier.is_popular:
            SubscriptionTier.query.filter(SubscriptionTier.id != tier_id).update({'is_popular': False})
        
        # If price or period changed, invalidate the cached Razorpay plan so a new one is created next time
        if tier.price != form.price.data or tier.period != form.period.data:
            tier.razorpay_plan_id = None

        # Update tier
        tier.name = form.name.data
        tier.price = form.price.data
        tier.period = form.period.data
        tier.description = form.description.data
        tier.icon = form.icon.data or 'fas fa-heart'
        tier.benefits = json.dumps(benefits)
        tier.is_popular = (form.is_popular.data == '1')
        tier.sort_order = form.sort_order.data
        tier.payment_link = form.payment_link.data.strip() or None

        db.session.commit()
        
        flash('Subscription tier updated successfully!', 'success')
        return redirect(url_for('admin_subscription_tiers'))
    
    # Pre-populate form
    if request.method == 'GET':
        benefits = json.loads(tier.benefits) if tier.benefits else []
        form.benefit1.data = benefits[0] if len(benefits) > 0 else ''
        form.benefit2.data = benefits[1] if len(benefits) > 1 else ''
        form.benefit3.data = benefits[2] if len(benefits) > 2 else ''
        form.benefit4.data = benefits[3] if len(benefits) > 3 else ''
        form.is_popular.data = '1' if tier.is_popular else '0'
    
    return render_template('admin/subscription_tier_form.html', form=form, title='Edit Subscription Tier', tier=tier)

@app.route('/admin/subscription-tier/<int:tier_id>/delete', methods=['POST'])
def admin_delete_subscription_tier(tier_id):
    """Delete subscription tier"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SubscriptionTier, db
    
    tier = SubscriptionTier.query.get_or_404(tier_id)
    tier_name = tier.name
    
    db.session.delete(tier)
    db.session.commit()
    
    flash(f'Subscription tier "{tier_name}" deleted successfully!', 'success')
    return redirect(url_for('admin_subscription_tiers'))

@app.route('/admin/subscription-tier/<int:tier_id>/toggle', methods=['POST'])
def admin_toggle_subscription_tier(tier_id):
    """Toggle subscription tier active status"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SubscriptionTier, db
    
    tier = SubscriptionTier.query.get_or_404(tier_id)
    tier.is_active = not tier.is_active
    
    db.session.commit()
    
    status = "activated" if tier.is_active else "deactivated"
    flash(f'Subscription tier "{tier.name}" {status} successfully!', 'success')
    return redirect(url_for('admin_subscription_tiers'))

@app.route('/admin/social-links')
def admin_social_links():
    """Manage social media links"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    SocialLink.create_default_links()
    SocialLink.seed_missing_platforms()
    links = SocialLink.query.order_by(SocialLink.sort_order).all()

    # Brand colour map for the admin UI (keyed by lowercase platform name)
    platform_colors = {
        name.lower(): color
        for name, _icon, color, _order in SocialLink.DEFAULT_PLATFORMS
    }

    return render_template('admin/social_links.html', links=links, platform_colors=platform_colors)

@app.route('/admin/social-link/add', methods=['GET', 'POST'])
def admin_add_social_link():
    """Add new social link"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    form = SocialLinkForm()
    
    if form.validate_on_submit():
        link = SocialLink(
            platform=form.platform.data,
            url=form.url.data,
            icon_class=form.icon_class.data,
            is_active=form.is_active.data == '1',
            sort_order=form.sort_order.data
        )
        
        db.session.add(link)
        db.session.commit()
        
        flash(f'Social link "{link.platform}" added successfully!', 'success')
        return redirect(url_for('admin_social_links'))
    
    return render_template('admin/social_link_form.html', form=form, title='Add Social Link')

@app.route('/admin/social-link/<int:link_id>/edit', methods=['GET', 'POST'])
def admin_edit_social_link(link_id):
    """Edit social link"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    link = SocialLink.query.get_or_404(link_id)
    form = SocialLinkForm()
    
    if form.validate_on_submit():
        link.platform = form.platform.data
        link.url = form.url.data
        link.icon_class = form.icon_class.data
        link.is_active = form.is_active.data == '1'
        link.sort_order = form.sort_order.data
        
        db.session.commit()
        
        flash(f'Social link "{link.platform}" updated successfully!', 'success')
        return redirect(url_for('admin_social_links'))
    
    if request.method == 'GET':
        form.platform.data = link.platform
        form.url.data = link.url
        form.icon_class.data = link.icon_class
        form.is_active.data = '1' if link.is_active else '0'
        form.sort_order.data = link.sort_order
    
    return render_template('admin/social_link_form.html', form=form, title='Edit Social Link', link=link)

@app.route('/admin/social-link/<int:link_id>/delete', methods=['POST'])
def admin_delete_social_link(link_id):
    """Delete social link"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    link = SocialLink.query.get_or_404(link_id)
    platform = link.platform
    
    db.session.delete(link)
    db.session.commit()
    
    flash(f'Social link "{platform}" deleted successfully!', 'success')
    return redirect(url_for('admin_social_links'))

@app.route('/admin/social-link/<int:link_id>/toggle', methods=['POST'])
def admin_toggle_social_link(link_id):
    """Toggle social link active status"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    link = SocialLink.query.get_or_404(link_id)
    link.is_active = not link.is_active
    
    db.session.commit()
    
    status = "enabled" if link.is_active else "disabled"
    flash(f'{link.platform} {status} — changes are live on the website.', 'success')
    return redirect(url_for('admin_social_links'))

@app.route('/admin/social-link/<int:link_id>/update-url', methods=['POST'])
def admin_update_social_url(link_id):
    """Inline URL update — no full edit form needed."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    link = SocialLink.query.get_or_404(link_id)
    url = request.form.get('url', '').strip()
    link.url = url
    db.session.commit()

    flash(f'{link.platform} URL saved successfully!', 'success')
    return redirect(url_for('admin_social_links'))

@app.route('/admin/social-links/save-all', methods=['POST'])
def admin_save_all_social_links():
    """Save all social link URLs and visibility states in one shot."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    links = SocialLink.query.all()
    for link in links:
        url_val    = request.form.get(f'url_{link.id}', '').strip()
        is_active  = request.form.get(f'active_{link.id}') == '1'
        link.url       = url_val
        link.is_active = is_active

    db.session.commit()
    flash('All social media links saved successfully!', 'success')
    return redirect(url_for('admin_social_links'))

@app.route('/admin/resources')
def admin_resources():
    """Manage Learning Resources"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SiteContent
    import json
    
    resources_content = SiteContent.query.filter_by(content_key='resources').first()
    resources = json.loads(resources_content.content_data) if resources_content else []
    
    return render_template('admin/resources.html', resources=resources)

@app.route('/admin/resource/add', methods=['GET', 'POST'])
def admin_add_resource():
    """Add new learning resource"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    from forms import ResourceForm
    # already imported - SiteContent
    import json
    
    form = ResourceForm()
    
    if form.validate_on_submit():
        # Get current resources
        resources_content = SiteContent.query.filter_by(content_key='resources').first()
        resources = json.loads(resources_content.content_data) if resources_content else []
        
        # Handle image upload
        uploaded_image = save_uploaded_file(form.image.data, 'resources')

        # Add new resource
        new_resource = {
            'title': form.title.data,
            'description': form.description.data,
            'price': form.price.data,
            'link': form.link.data,
            'image': uploaded_image or 'https://pixabay.com/get/g1607648249e3d2cc886480cc481c2224cb52f7fd6b06e51d63e7c2ee7d304d71973191ec7388dc286501651899d7fd130bc378c50e5ab80727d452f099c3f672_1280.jpg'
        }
        resources.append(new_resource)
        
        # Save to database
        if resources_content:
            resources_content.content_data = json.dumps(resources)
        else:
            resources_content = SiteContent(content_key='resources', content_data=json.dumps(resources))
            db.session.add(resources_content)
        
        db.session.commit()
        flash('Learning resource added successfully!', 'success')
        return redirect(url_for('admin_resources'))
    
    return render_template('admin/resource_form.html', form=form, title='Add Learning Resource')

@app.route('/admin/resource/edit/<int:resource_index>', methods=['GET', 'POST'])
def admin_edit_resource(resource_index):
    """Edit learning resource"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    from forms import ResourceForm
    # already imported - SiteContent
    import json
    
    # Get current resources
    resources_content = SiteContent.query.filter_by(content_key='resources').first()
    resources = json.loads(resources_content.content_data) if resources_content else []
    
    if resource_index >= len(resources):
        flash('Resource not found!', 'error')
        return redirect(url_for('admin_resources'))
    
    resource = resources[resource_index]
    form = ResourceForm()
    
    if form.validate_on_submit():
        # Handle image upload — keep existing if no new file uploaded
        uploaded_image = save_uploaded_file(form.image.data, 'resources')

        resources[resource_index] = {
            'title': form.title.data,
            'description': form.description.data,
            'price': form.price.data,
            'link': form.link.data,
            'image': uploaded_image or resource.get('image', '')
        }
        
        resources_content.content_data = json.dumps(resources)
        db.session.commit()
        
        flash('Learning resource updated successfully!', 'success')
        return redirect(url_for('admin_resources'))
    
    # Populate form with current data (image is FileField — do not set .data)
    form.title.data = resource.get('title', '')
    form.description.data = resource.get('description', '')
    form.price.data = resource.get('price', '')
    form.link.data = resource.get('link', '')
    current_image = resource.get('image', '')
    
    return render_template('admin/resource_form.html', form=form, title='Edit Learning Resource',
                           resource=resource, current_image=current_image)

@app.route('/admin/resource/delete/<int:resource_index>')
def admin_delete_resource(resource_index):
    """Delete learning resource"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SiteContent
    import json
    
    # Get current resources
    resources_content = SiteContent.query.filter_by(content_key='resources').first()
    resources = json.loads(resources_content.content_data) if resources_content else []
    
    if resource_index < len(resources):
        resource_title = resources[resource_index].get('title', 'Resource')
        del resources[resource_index]
        
        # Save to database
        resources_content.content_data = json.dumps(resources)
        db.session.commit()
        
        flash(f'Learning resource "{resource_title}" deleted successfully!', 'success')
    else:
        flash('Resource not found!', 'error')
    
    return redirect(url_for('admin_resources'))

@app.route('/admin/shows')
def admin_shows():
    """Manage Upcoming Shows"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SiteContent
    import json
    
    shows_content = SiteContent.query.filter_by(content_key='upcoming_shows').first()
    shows = json.loads(shows_content.content_data) if shows_content else []
    
    return render_template('admin/shows.html', shows=shows)

@app.route('/admin/show/add', methods=['GET', 'POST'])
def admin_add_show():
    """Add new upcoming show"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    from forms import ShowForm
    # already imported - SiteContent
    import json
    
    form = ShowForm()
    
    if form.validate_on_submit():
        # Get current shows
        shows_content = SiteContent.query.filter_by(content_key='upcoming_shows').first()
        shows = json.loads(shows_content.content_data) if shows_content else []
        
        # Handle image upload
        uploaded_image = save_uploaded_file(form.image.data, 'shows')

        # Add new show
        new_show = {
            'title': form.title.data,
            'description': form.description.data,
            'image': uploaded_image or 'https://pixabay.com/get/g51d3a9b60f5b304d6d9a2109588df26fa955fdad29b549ed6f2d44cdb714ef5b54d4b04df2f46da1bd05dede83422e909ae5403a8c87771e7130a78714c2e5df_1280.jpg',
            'coming_soon': bool(int(form.coming_soon.data)),
            'banner_type': form.banner_type.data or 'youtube',
            'notify_link': form.notify_link.data
        }
        shows.append(new_show)
        
        # Save to database
        if shows_content:
            shows_content.content_data = json.dumps(shows)
        else:
            shows_content = SiteContent(content_key='upcoming_shows', content_data=json.dumps(shows))
            db.session.add(shows_content)
        
        db.session.commit()
        flash('Upcoming show added successfully!', 'success')
        return redirect(url_for('admin_shows'))
    
    return render_template('admin/show_form.html', form=form, title='Add Upcoming Show')

@app.route('/admin/show/edit/<int:show_index>', methods=['GET', 'POST'])
def admin_edit_show(show_index):
    """Edit upcoming show"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    from forms import ShowForm
    # already imported - SiteContent
    import json
    
    # Get current shows
    shows_content = SiteContent.query.filter_by(content_key='upcoming_shows').first()
    shows = json.loads(shows_content.content_data) if shows_content else []
    
    if show_index >= len(shows):
        flash('Show not found!', 'error')
        return redirect(url_for('admin_shows'))
    
    show = shows[show_index]
    form = ShowForm()
    
    if form.validate_on_submit():
        # Handle image upload — keep existing if no new file uploaded
        uploaded_image = save_uploaded_file(form.image.data, 'shows')

        shows[show_index] = {
            'title': form.title.data,
            'description': form.description.data,
            'image': uploaded_image or show.get('image', ''),
            'coming_soon': bool(int(form.coming_soon.data)),
            'banner_type': form.banner_type.data or 'youtube',
            'notify_link': form.notify_link.data
        }
        
        shows_content.content_data = json.dumps(shows)
        db.session.commit()
        
        flash('Upcoming show updated successfully!', 'success')
        return redirect(url_for('admin_shows'))
    
    # Populate form with current data (image is FileField — do not set .data)
    form.title.data = show.get('title', '')
    form.description.data = show.get('description', '')
    form.coming_soon.data = '1' if show.get('coming_soon', True) else '0'
    form.banner_type.data = show.get('banner_type', 'youtube')
    form.notify_link.data = show.get('notify_link', '')
    current_image = show.get('image', '')
    
    return render_template('admin/show_form.html', form=form, title='Edit Upcoming Show',
                           show=show, current_image=current_image)

@app.route('/admin/show/delete/<int:show_index>')
def admin_delete_show(show_index):
    """Delete upcoming show"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # already imported - SiteContent
    import json
    
    # Get current shows
    shows_content = SiteContent.query.filter_by(content_key='upcoming_shows').first()
    shows = json.loads(shows_content.content_data) if shows_content else []
    
    if show_index < len(shows):
        show_title = shows[show_index].get('title', 'Show')
        del shows[show_index]
        
        # Save to database
        shows_content.content_data = json.dumps(shows)
        db.session.commit()
        
        flash(f'Upcoming show "{show_title}" deleted successfully!', 'success')
    else:
        flash('Show not found!', 'error')
    
    return redirect(url_for('admin_shows'))

# Admin Course Management Routes
def _get_curriculum_settings():
    """Return curriculum display settings dict with defaults."""
    record = SiteContent.query.filter_by(content_key='curriculum_display').first()
    defaults = {
        'display_mode': 'full',
        'show_video_duration': True,
    }
    if record:
        try:
            stored = json.loads(record.content_data)
            defaults.update(stored)
        except Exception:
            pass
    return defaults

@app.route('/admin/courses')
def admin_courses():
    """Admin courses listing"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    content = DataManager.get_content()
    subscribers = [s.to_dict() for s in Subscriber.query.all()]
    courses = Course.query.order_by(Course.sort_order, Course.id).all()
    curriculum_settings = _get_curriculum_settings()
    return render_template('admin/courses.html', courses=courses, content=content, subscribers=subscribers, curriculum_settings=curriculum_settings)

@app.route('/admin/curriculum-settings', methods=['POST'])
def admin_save_curriculum_settings():
    """Save curriculum display settings"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    display_mode = request.form.get('display_mode', 'full')
    show_video_duration = request.form.get('show_video_duration') == 'on'
    
    settings = {
        'display_mode': display_mode,
        'show_video_duration': show_video_duration,
    }
    
    record = SiteContent.query.filter_by(content_key='curriculum_display').first()
    if record:
        record.content_data = json.dumps(settings)
    else:
        record = SiteContent(content_key='curriculum_display', content_data=json.dumps(settings))
        db.session.add(record)
    db.session.commit()
    
    flash('Curriculum display settings saved successfully.', 'success')
    return redirect(url_for('admin_courses'))

@app.route('/admin/course/add', methods=['GET', 'POST'])
def admin_add_course():
    """Add new course"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    form = CourseForm()
    
    if form.validate_on_submit():
        thumbnail_path = ''
        if form.thumbnail.data:
            thumbnail_path = save_uploaded_file(form.thumbnail.data, 'courses')
        elif form.thumbnail_url.data:
            thumbnail_path = form.thumbnail_url.data
        
        import json as _json
        features_raw = form.course_features.data or ''
        features_list = [l.strip() for l in features_raw.splitlines() if l.strip()]
        _vd = form.validity_days.data
        course = Course(
            title=form.title.data,
            description=form.description.data,
            thumbnail=thumbnail_path,
            preview_video_url=form.preview_video_url.data or '',
            preview_title=form.preview_title.data or '',
            preview_subtitle=form.preview_subtitle.data or '',
            course_features=_json.dumps(features_list),
            price=form.price.data,
            original_price=form.original_price.data if form.original_price.data else None,
            validity_days=_vd if _vd and _vd > 0 else None,
            is_active=bool(int(form.is_active.data)),
            sort_order=form.sort_order.data
        )
        db.session.add(course)
        db.session.commit()
        
        flash(f'Course "{course.title}" added successfully!', 'success')
        _action = request.form.get('_action', 'save')
        if _action == 'save_and_add':
            return redirect(url_for('admin_add_course'))
        elif _action == 'save_and_stay':
            return redirect(url_for('admin_edit_course', course_id=course.id))
        return redirect(url_for('admin_courses'))
    
    return render_template('admin/course_form.html', form=form, title='Add New Course')

@app.route('/admin/course/<int:course_id>/edit', methods=['GET', 'POST'])
def admin_edit_course(course_id):
    """Edit course"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    course = Course.query.get_or_404(course_id)
    form = CourseForm()
    
    if form.validate_on_submit():
        if form.thumbnail.data:
            course.thumbnail = save_uploaded_file(form.thumbnail.data, 'courses') or course.thumbnail
        elif form.thumbnail_url.data:
            course.thumbnail = form.thumbnail_url.data
        
        import json as _json
        features_raw = form.course_features.data or ''
        features_list = [l.strip() for l in features_raw.splitlines() if l.strip()]
        _vd = form.validity_days.data
        course.title = form.title.data
        course.description = form.description.data
        course.preview_video_url = form.preview_video_url.data or ''
        course.preview_title = form.preview_title.data or ''
        course.preview_subtitle = form.preview_subtitle.data or ''
        course.course_features = _json.dumps(features_list)
        course.price = form.price.data
        course.original_price = form.original_price.data if form.original_price.data else None
        course.validity_days = _vd if _vd and _vd > 0 else None
        course.is_active = bool(int(form.is_active.data))
        course.sort_order = form.sort_order.data
        
        db.session.commit()
        flash(f'Course "{course.title}" updated successfully!', 'success')
        _action = request.form.get('_action', 'save')
        if _action == 'save_and_add':
            return redirect(url_for('admin_add_course'))
        elif _action == 'save_and_stay':
            return redirect(url_for('admin_edit_course', course_id=course_id))
        return redirect(url_for('admin_courses'))
    
    import json as _json
    form.title.data = course.title
    form.description.data = course.description
    form.preview_video_url.data = course.preview_video_url or ''
    form.preview_title.data = course.preview_title or ''
    form.preview_subtitle.data = course.preview_subtitle or ''
    try:
        _feats = _json.loads(course.course_features) if course.course_features else []
    except Exception:
        _feats = []
    form.course_features.data = '\n'.join(_feats)
    form.price.data = course.price
    form.original_price.data = course.original_price
    form.validity_days.data = course.validity_days
    form.is_active.data = '1' if course.is_active else '0'
    form.sort_order.data = course.sort_order
    
    return render_template('admin/course_form.html', form=form, course=course, title='Edit Course')

@app.route('/admin/course/<int:course_id>/delete', methods=['POST'])
def admin_delete_course(course_id):
    """Delete course"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    course = Course.query.get_or_404(course_id)
    course_title = course.title
    
    db.session.delete(course)
    db.session.commit()
    
    flash(f'Course "{course_title}" deleted successfully!', 'success')
    return redirect(url_for('admin_courses'))

@app.route('/admin/modules')
def admin_modules():
    """Admin modules listing"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    content = DataManager.get_content()
    subscribers = [s.to_dict() for s in Subscriber.query.all()]
    modules = Module.query.order_by(Module.course_id, Module.sort_order).all()
    return render_template('admin/modules.html', modules=modules, content=content, subscribers=subscribers)

@app.route('/admin/module/add', methods=['GET', 'POST'])
def admin_add_module():
    """Add new module"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    # Course pre-selection from builder link (?course_id=N)
    preselect_course_id = request.args.get('course_id', type=int)

    form = ModuleForm()
    form.course_id.choices = [(c.id, c.title) for c in Course.query.order_by(Course.title).all()]

    if form.validate_on_submit():
        module = Module(
            title=form.title.data,
            description=form.description.data,
            course_id=form.course_id.data,
            sort_order=form.sort_order.data
        )
        db.session.add(module)
        db.session.commit()
        flash(f'Module "{module.title}" added successfully!', 'success')
        # Go back to the builder if we came from one
        return redirect(url_for('admin_course_builder', course_id=module.course_id))

    # Pre-select course on GET
    if preselect_course_id and not form.is_submitted():
        form.course_id.data = preselect_course_id

    back_url = url_for('admin_course_builder', course_id=preselect_course_id) if preselect_course_id else url_for('admin_modules')
    return render_template('admin/module_form.html', form=form, title='Add New Module', back_url=back_url)

@app.route('/admin/module/<int:module_id>/edit', methods=['GET', 'POST'])
def admin_edit_module(module_id):
    """Edit module"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    module = Module.query.get_or_404(module_id)
    form = ModuleForm()
    form.course_id.choices = [(c.id, c.title) for c in Course.query.order_by(Course.title).all()]
    
    if form.validate_on_submit():
        module.title = form.title.data
        module.description = form.description.data
        module.course_id = form.course_id.data
        module.sort_order = form.sort_order.data
        
        db.session.commit()
        flash(f'Module "{module.title}" updated successfully!', 'success')
        return redirect(url_for('admin_modules'))
    
    form.title.data = module.title
    form.description.data = module.description
    form.course_id.data = module.course_id
    form.sort_order.data = module.sort_order
    
    return render_template('admin/module_form.html', form=form, module=module, title='Edit Module')

@app.route('/admin/module/<int:module_id>/delete', methods=['POST'])
def admin_delete_module(module_id):
    """Delete module"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    module = Module.query.get_or_404(module_id)
    module_title = module.title

    # Delete LessonProgress records for every lesson in this module first
    # to avoid FK constraint errors (LessonProgress refs both module_id and lesson_id)
    lesson_ids = [l.id for l in module.lessons]
    if lesson_ids:
        LessonProgress.query.filter(LessonProgress.lesson_id.in_(lesson_ids)).delete(synchronize_session=False)
    LessonProgress.query.filter_by(module_id=module_id).delete(synchronize_session=False)

    db.session.delete(module)
    db.session.commit()
    
    flash(f'Module "{module_title}" deleted successfully!', 'success')
    return redirect(url_for('admin_modules'))

@app.route('/admin/lessons')
def admin_lessons():
    """Admin lessons listing"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    content = DataManager.get_content()
    subscribers = [s.to_dict() for s in Subscriber.query.all()]
    lessons = Lesson.query.join(Module).order_by(Module.course_id, Module.sort_order, Lesson.sort_order).all()
    return render_template('admin/lessons.html', lessons=lessons, content=content, subscribers=subscribers)

@app.route('/admin/lesson/add', methods=['GET', 'POST'])
def admin_add_lesson():
    """Add new lesson"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    # Pre-selection from builder link (?module_id=N&course_id=N)
    preselect_module_id = request.args.get('module_id', type=int)
    preselect_course_id = request.args.get('course_id', type=int)

    form = LessonForm()
    # If a course is pre-selected, show only that course's modules; otherwise show all
    if preselect_course_id:
        modules_q = Module.query.filter_by(course_id=preselect_course_id).order_by(Module.sort_order).all()
        form.module_id.choices = [(m.id, m.title) for m in modules_q]
    else:
        form.module_id.choices = [(m.id, f"{m.course.title} - {m.title}") for m in Module.query.join(Course).order_by(Course.title, Module.sort_order).all()]

    if form.validate_on_submit():
        lesson = Lesson(
            title=form.title.data,
            description=form.description.data,
            module_id=form.module_id.data,
            video_url=form.video_url.data,
            notes=form.notes.data,
            duration=form.duration.data,
            sort_order=form.sort_order.data
        )
        db.session.add(lesson)
        db.session.commit()
        flash(f'Lesson "{lesson.title}" added successfully!', 'success')
        # Go back to builder for the right course
        _back_course_id = preselect_course_id or (Module.query.get(lesson.module_id).course_id if lesson.module_id else None)
        if _back_course_id:
            return redirect(url_for('admin_course_builder', course_id=_back_course_id))
        return redirect(url_for('admin_lessons'))

    # Pre-select module on GET
    if not form.is_submitted():
        if preselect_module_id:
            form.module_id.data = preselect_module_id

    back_url = url_for('admin_course_builder', course_id=preselect_course_id) if preselect_course_id else url_for('admin_lessons')
    return render_template('admin/lesson_form.html', form=form, title='Add New Lesson', back_url=back_url)

@app.route('/admin/lesson/<int:lesson_id>/edit', methods=['GET', 'POST'])
def admin_edit_lesson(lesson_id):
    """Edit lesson"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    lesson = Lesson.query.get_or_404(lesson_id)
    form = LessonForm()
    form.module_id.choices = [(m.id, f"{m.course.title} - {m.title}") for m in Module.query.join(Course).order_by(Course.title, Module.sort_order).all()]
    
    if form.validate_on_submit():
        lesson.title = form.title.data
        lesson.description = form.description.data
        lesson.module_id = form.module_id.data
        lesson.video_url = form.video_url.data
        lesson.notes = form.notes.data
        lesson.duration = form.duration.data
        lesson.sort_order = form.sort_order.data
        
        db.session.commit()
        flash(f'Lesson "{lesson.title}" updated successfully!', 'success')
        return redirect(url_for('admin_lessons'))
    
    form.title.data = lesson.title
    form.description.data = lesson.description
    form.module_id.data = lesson.module_id
    form.video_url.data = lesson.video_url
    form.notes.data = lesson.notes
    form.duration.data = lesson.duration
    form.sort_order.data = lesson.sort_order
    
    return render_template('admin/lesson_form.html', form=form, lesson=lesson, title='Edit Lesson')

@app.route('/admin/lesson/<int:lesson_id>/delete', methods=['POST'])
def admin_delete_lesson(lesson_id):
    """Delete lesson"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    lesson = Lesson.query.get_or_404(lesson_id)
    lesson_title = lesson.title

    # Delete related progress records first to avoid FK constraint errors
    LessonProgress.query.filter_by(lesson_id=lesson_id).delete()

    db.session.delete(lesson)
    db.session.commit()
    
    flash(f'Lesson "{lesson_title}" deleted successfully!', 'success')
    return redirect(url_for('admin_lessons'))

# ── Course Builder ────────────────────────────────────────────────────────────

@app.route('/admin/course/<int:course_id>/builder')
def admin_course_builder(course_id):
    """Drag-drop course builder with module/lesson visibility and status controls"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    course = Course.query.get_or_404(course_id)
    modules = Module.query.filter_by(course_id=course_id).order_by(Module.sort_order).all()
    return render_template('admin/course_builder.html', course=course, modules=modules)

# ── AJAX: Reorder ─────────────────────────────────────────────────────────────

@app.route('/admin/api/modules/reorder', methods=['POST'])
def admin_api_reorder_modules():
    """Reorder modules via drag-drop. Body: {course_id, order: [id, ...]}"""
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json()
    order = data.get('order', [])
    for idx, module_id in enumerate(order):
        Module.query.filter_by(id=module_id).update({'sort_order': idx})
    db.session.commit()
    return jsonify({'ok': True})

@app.route('/admin/api/lessons/reorder', methods=['POST'])
def admin_api_reorder_lessons():
    """Reorder lessons within a module. Body: {module_id, order: [id, ...]}"""
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json()
    order = data.get('order', [])
    for idx, lesson_id in enumerate(order):
        Lesson.query.filter_by(id=lesson_id).update({'sort_order': idx})
    db.session.commit()
    return jsonify({'ok': True})

# ── AJAX: Toggle visibility ───────────────────────────────────────────────────

@app.route('/admin/module/<int:module_id>/toggle-visibility', methods=['POST'])
def admin_toggle_module_visibility(module_id):
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    module = Module.query.get_or_404(module_id)
    module.is_visible = not module.is_visible
    db.session.commit()
    return jsonify({'ok': True, 'is_visible': module.is_visible})

@app.route('/admin/lesson/<int:lesson_id>/toggle-visibility', methods=['POST'])
def admin_toggle_lesson_visibility(lesson_id):
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    lesson = Lesson.query.get_or_404(lesson_id)
    lesson.is_visible = not lesson.is_visible
    db.session.commit()
    return jsonify({'ok': True, 'is_visible': lesson.is_visible})

# ── AJAX: Toggle status (draft / published) ───────────────────────────────────

@app.route('/admin/module/<int:module_id>/toggle-status', methods=['POST'])
def admin_toggle_module_status(module_id):
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    module = Module.query.get_or_404(module_id)
    module.status = 'draft' if module.status == 'published' else 'published'
    db.session.commit()
    return jsonify({'ok': True, 'status': module.status})

@app.route('/admin/lesson/<int:lesson_id>/toggle-status', methods=['POST'])
def admin_toggle_lesson_status(lesson_id):
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    lesson = Lesson.query.get_or_404(lesson_id)
    lesson.status = 'draft' if lesson.status == 'published' else 'published'
    db.session.commit()
    return jsonify({'ok': True, 'status': lesson.status})

# NEW ADMIN FEATURES

@app.route('/admin/analytics')
def admin_analytics():
    """Analytics Dashboard"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    from sqlalchemy import func
    from datetime import datetime, timedelta

    def _safe(fn, default):
        try:
            return fn()
        except Exception as _e:
            logging.warning(f"Analytics query skipped: {_e}")
            db.session.rollback()
            return default

    total_reels              = _safe(lambda: Reel.query.count(), 0)
    total_opinions           = _safe(lambda: Opinion.query.count(), 0)
    total_subscribers        = _safe(lambda: Subscriber.query.count(), 0)
    total_courses            = _safe(lambda: Course.query.count(), 0)
    total_course_enrollments = _safe(lambda: UserCourseAccess.query.count(), 0)

    top_reels = _safe(
        lambda: [r.to_dict() for r in Reel.query.order_by(Reel.view_count.desc()).limit(10).all()],
        []
    )

    thirty_days_ago   = datetime.utcnow() - timedelta(days=30)
    recent_subscribers = _safe(
        lambda: Subscriber.query.filter(Subscriber.subscribed_at >= thirty_days_ago).count(),
        0
    )

    def _total_votes():
        opinions = Opinion.query.all()
        return sum(sum(json.loads(op.votes) if op.votes else []) for op in opinions)
    total_votes = _safe(_total_votes, 0)

    topic_distribution = _safe(
        lambda: db.session.query(
            Opinion.topic_tag,
            func.count(Opinion.id).label('count')
        ).filter(Opinion.topic_tag.isnot(None), Opinion.topic_tag != '').group_by(Opinion.topic_tag).all(),
        []
    )

    category_distribution = _safe(
        lambda: db.session.query(
            Reel.category_tag,
            func.count(Reel.id).label('count')
        ).filter(Reel.category_tag.isnot(None), Reel.category_tag != '').group_by(Reel.category_tag).all(),
        []
    )

    return render_template('admin/analytics.html',
                         total_reels=total_reels,
                         total_opinions=total_opinions,
                         total_subscribers=total_subscribers,
                         total_courses=total_courses,
                         total_course_enrollments=total_course_enrollments,
                         top_reels=top_reels,
                         recent_subscribers=recent_subscribers,
                         total_votes=total_votes,
                         topic_distribution=topic_distribution,
                         category_distribution=category_distribution)

@app.route('/admin/users')
def admin_users():
    """User Management - View course enrollments"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    enrollments = UserCourseAccess.query.join(Course).order_by(UserCourseAccess.granted_at.desc()).all()
    
    enrollment_data = []
    for enrollment in enrollments:
        enrollment_data.append({
            'id':           enrollment.id,
            'clerk_user_id': enrollment.clerk_user_id or '',
            'guest_name':   enrollment.guest_name or '',
            'guest_email':  enrollment.guest_email or '',
            'guest_phone':  enrollment.guest_phone or '',
            'course_title': enrollment.course.title,
            'amount_paid':  enrollment.amount_paid,
            'payment_id':   enrollment.payment_id or '',
            'granted_at':   enrollment.granted_at.strftime('%Y-%m-%d %H:%M'),
            'expires_at':   enrollment.expires_at.strftime('%Y-%m-%d') if enrollment.expires_at else 'Lifetime'
        })

    return render_template('admin/users.html', enrollments=enrollment_data)


@app.route('/admin/course-users')
def admin_course_users():
    """Manage CourseUsers — view, reset password, resend credentials."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    search = request.args.get('search', '').strip()
    query = CourseUser.query.order_by(CourseUser.created_at.desc())
    if search:
        like = f'%{search}%'
        query = query.filter(
            db.or_(
                CourseUser.name.ilike(like),
                CourseUser.email.ilike(like),
                CourseUser.phone.ilike(like),
            )
        )
    users = query.all()
    courses = Course.query.filter_by(is_active=True).order_by(Course.sort_order).all()
    return render_template('admin/course_users.html', users=users, search=search, courses=courses)


@app.route('/admin/course-users/create', methods=['POST'])
def admin_create_course_user():
    """Admin: manually create a CourseUser and optionally grant course access + email credentials."""
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if 'admin_logged_in' not in session:
        if is_ajax:
            return jsonify({'success': False, 'error': 'Not authenticated'}), 401
        return redirect(url_for('admin_login'))

    name = request.form.get('name', '').strip()
    email_input = request.form.get('email', '').strip()
    phone = request.form.get('phone', '').strip() or None
    course_id_values = request.form.getlist('course_ids')
    send_email_flag = request.form.get('send_email') == '1'

    def creation_error(message, status=400):
        if is_ajax:
            return jsonify({'success': False, 'error': message}), status
        flash(message, 'warning' if status == 400 else 'danger')
        return redirect(url_for('admin_course_users'))

    if not name:
        return creation_error('Full name is required.')
    if len(name) > 200:
        return creation_error('Full name must be 200 characters or fewer.')
    if not email_input:
        return creation_error('Email address is required.')

    try:
        from email_validator import EmailNotValidError, validate_email
        email = validate_email(email_input, check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        return creation_error('Enter a valid email address.')
    if len(email) > 200:
        return creation_error('Email address must be 200 characters or fewer.')
    if phone and len(phone) > 20:
        return creation_error('Phone number must be 20 characters or fewer.')
    if phone:
        digit_count = sum('0' <= character <= '9' for character in phone)
        if digit_count < 7 or digit_count > 15:
            return creation_error('Enter a valid phone number with 7 to 15 digits.')

    if CourseUser.query.filter(db.func.lower(CourseUser.email) == email).first():
        return creation_error(f'A user with email {email} already exists.')
    if phone and CourseUser.get_by_identifier(phone):
        return creation_error('A user with this phone number already exists.')

    try:
        course_ids = list(dict.fromkeys(int(value) for value in course_id_values))
    except (TypeError, ValueError):
        return creation_error('One or more selected courses are invalid.')
    if not course_ids:
        return creation_error('Select at least one course to grant access.')

    courses = Course.query.filter(
        Course.id.in_(course_ids),
        Course.is_active.is_(True),
    ).all()
    if len(courses) != len(course_ids):
        return creation_error('One or more selected courses are no longer available. Refresh and try again.')

    # Commit the account and all selected course grants together to avoid partial creation.
    try:
        password = CourseUser.generate_password()
        user = CourseUser(name=name, email=email, phone=phone, must_change_password=True)
        user.set_password(password)
        db.session.add(user)
        from datetime import timedelta as _td
        for course in courses:
            expires_at = (
                datetime.utcnow() + _td(days=course.validity_days)
                if course.validity_days and course.validity_days > 0
                else None
            )
            db.session.add(UserCourseAccess(
                course_id=course.id,
                clerk_user_id=None,
                guest_email=email,
                guest_phone=phone,
                guest_name=name,
                payment_status='manual',
                account_created=True,
                access_revoked=False,
                expires_at=expires_at,
            ))
        db.session.commit()
    except Exception as ex:
        db.session.rollback()
        from sqlalchemy.exc import IntegrityError
        if isinstance(ex, IntegrityError):
            logging.warning('admin_create_course_user: unique constraint rejected a duplicate account')
            return creation_error(
                'A user with this email or phone number already exists.',
                409,
            )
        logging.exception('admin_create_course_user database transaction failed')
        return creation_error(
            'The user and course access could not be saved. No account was created; please try again.',
            500,
        )

    new_user_id = user.id
    created_at_str = user.created_at.strftime('%d %b %Y %H:%M') if user.created_at else '—'

    email_sent = False
    email_status = 'Credentials email was not requested.'
    if send_email_flag:
        try:
            from utils import send_email_credentials
            login_url = url_for('user_login', _external=True)
            email_sent = bool(send_email_credentials(
                email=email,
                name=name,
                login_id=email,
                password=password,
                login_url=login_url,
            ))
            if email_sent:
                email_status = 'Login credentials were emailed successfully.'
            else:
                email_status = 'Account created, but the credentials email could not be delivered. Share the generated password securely.'
                logging.error('admin_create_course_user: credential email delivery failed for user_id=%s', new_user_id)
        except Exception:
            email_status = 'Account created, but the credentials email could not be delivered. Share the generated password securely.'
            logging.exception('admin_create_course_user: credential email raised an exception for user_id=%s', new_user_id)

    if is_ajax:
        return jsonify({
            'success': True,
            'user_id': new_user_id,
            'name': name,
            'login_id': email,
            'password': password,
            'email_status': email_status,
            'email_sent': email_sent,
            'email_requested': send_email_flag,
            'created_at': created_at_str,
        })

    from markupsafe import escape
    flash(
        f'User <strong>{escape(name)}</strong> created. '
        f'Login ID: <strong>{escape(email)}</strong> | '
        f'Password: <strong>{escape(password)}</strong>. '
        + email_status,
        'warning' if send_email_flag and not email_sent else 'success'
    )
    return redirect(url_for('admin_course_users'))


@app.route('/admin/course-user/<int:user_id>/reset-password', methods=['POST'])
def admin_reset_course_user_password(user_id):
    """Reset a CourseUser's password, show it to admin, optionally email them."""
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if 'admin_logged_in' not in session:
        if is_ajax:
            return jsonify({'success': False, 'error': 'Not authenticated'}), 401
        return redirect(url_for('admin_login'))

    new_password     = request.form.get('new_password', '').strip()
    confirm_password = request.form.get('confirm_password', '').strip()

    if not new_password:
        msg = 'New password is required.'
        if is_ajax:
            return jsonify({'success': False, 'error': msg}), 400
        flash(msg, 'warning')
        return redirect(url_for('admin_course_users'))

    if new_password != confirm_password:
        msg = 'Passwords do not match.'
        if is_ajax:
            return jsonify({'success': False, 'error': msg}), 400
        flash(msg, 'warning')
        return redirect(url_for('admin_course_users'))

    if len(new_password) < 6:
        msg = 'Password must be at least 6 characters.'
        if is_ajax:
            return jsonify({'success': False, 'error': msg}), 400
        flash(msg, 'warning')
        return redirect(url_for('admin_course_users'))

    try:
        user = CourseUser.query.get_or_404(user_id)
        _uname    = user.name
        _login_id = user.email or user.phone

        user.set_password(new_password)
        user.must_change_password = False
        db.session.commit()
    except Exception as ex:
        db.session.rollback()
        logging.error(f'admin_reset_course_user_password DB error: {ex}')
        msg = f'Database error resetting password: {ex}'
        if is_ajax:
            return jsonify({'success': False, 'error': msg}), 500
        flash(msg, 'danger')
        return redirect(url_for('admin_course_users'))

    if is_ajax:
        return jsonify({
            'success': True,
            'name': _uname,
            'login_id': _login_id,
        })

    flash(f'Password reset successfully for {_uname} (Login ID: {_login_id}).', 'success')
    return redirect(url_for('admin_course_users', search=request.args.get('search', '')))


@app.route('/admin/course-user/<int:user_id>/delete', methods=['POST'])
def admin_delete_course_user(user_id):
    """Admin: permanently delete a CourseUser login account."""
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if 'admin_logged_in' not in session:
        if is_ajax:
            return jsonify({'success': False, 'error': 'Not authenticated'}), 401
        return redirect(url_for('admin_login'))
    try:
        user = CourseUser.query.get_or_404(user_id)
        _name = user.name
        db.session.delete(user)
        db.session.commit()
    except Exception as ex:
        db.session.rollback()
        logging.error(f'admin_delete_course_user DB error: {ex}')
        msg = f'Database error deleting user: {ex}'
        if is_ajax:
            return jsonify({'success': False, 'error': msg}), 500
        flash(msg, 'danger')
        return redirect(url_for('admin_course_users'))
    if is_ajax:
        return jsonify({'success': True, 'name': _name})
    flash(f'User "{_name}" deleted successfully.', 'success')
    return redirect(url_for('admin_course_users'))


@app.route('/admin/course-user/<int:user_id>/set-validity', methods=['POST'])
def admin_set_course_user_validity(user_id):
    """Admin: set course access expiry (N days from today) for all access records of a CourseUser."""
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if 'admin_logged_in' not in session:
        if is_ajax:
            return jsonify({'success': False, 'error': 'Not authenticated'}), 401
        return redirect(url_for('admin_login'))

    days_str = request.form.get('days', '').strip()
    try:
        days = int(days_str)
        if days < 1:
            raise ValueError('Must be at least 1 day.')
    except (ValueError, TypeError):
        msg = 'Please enter a valid number of days (minimum 1).'
        if is_ajax:
            return jsonify({'success': False, 'error': msg}), 400
        flash(msg, 'warning')
        return redirect(url_for('admin_course_users'))

    try:
        from datetime import timedelta
        user = CourseUser.query.get_or_404(user_id)
        new_expiry = datetime.utcnow() + timedelta(days=days)

        accesses = []
        seen_ids = set()
        if user.email:
            for a in UserCourseAccess.query.filter_by(guest_email=user.email).all():
                if a.id not in seen_ids:
                    accesses.append(a)
                    seen_ids.add(a.id)
        if user.phone:
            for a in UserCourseAccess.query.filter_by(guest_phone=user.phone).all():
                if a.id not in seen_ids:
                    accesses.append(a)
                    seen_ids.add(a.id)

        if not accesses:
            msg = 'No course access records found for this user. Grant them course access first.'
            if is_ajax:
                return jsonify({'success': False, 'error': msg}), 404
            flash(msg, 'warning')
            return redirect(url_for('admin_course_users'))

        for a in accesses:
            a.expires_at = new_expiry
        db.session.commit()

        expiry_str = new_expiry.strftime('%d %b %Y')
        _name = user.name
        _count = len(accesses)
    except Exception as ex:
        db.session.rollback()
        logging.error(f'admin_set_course_user_validity DB error: {ex}')
        msg = f'Database error: {ex}'
        if is_ajax:
            return jsonify({'success': False, 'error': msg}), 500
        flash(msg, 'danger')
        return redirect(url_for('admin_course_users'))

    if is_ajax:
        return jsonify({'success': True, 'name': _name, 'days': days, 'expires_at': expiry_str, 'count': _count})
    flash(f'Access validity set to {expiry_str} for {_name} ({_count} record(s) updated).', 'success')
    return redirect(url_for('admin_course_users'))


@app.route('/admin/inner-circle')
def admin_inner_circle():
    """Inner Circle Members — view, search, filter"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    search = request.args.get('search', '').strip()
    sort = request.args.get('sort', 'newest')

    query = Subscriber.query
    if search:
        like = f'%{search}%'
        query = query.filter(
            db.or_(
                Subscriber.name.ilike(like),
                Subscriber.email.ilike(like),
                Subscriber.place.ilike(like),
                Subscriber.phone.ilike(like)
            )
        )
    if sort == 'oldest':
        query = query.order_by(Subscriber.subscribed_at.asc())
    elif sort == 'name':
        query = query.order_by(Subscriber.name.asc())
    else:
        query = query.order_by(Subscriber.subscribed_at.desc())

    members = query.all()
    total = Subscriber.query.count()
    return render_template('admin/inner_circle.html',
                           members=members,
                           total=total,
                           search=search,
                           sort=sort)


@app.route('/admin/inner-circle/<int:member_id>/delete', methods=['POST'])
def admin_inner_circle_delete(member_id):
    """Delete an Inner Circle member"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    member = Subscriber.query.get_or_404(member_id)
    db.session.delete(member)
    db.session.commit()
    flash(f'Member "{member.name}" has been removed.', 'success')
    return redirect(url_for('admin_inner_circle'))


@app.route('/admin/inner-circle/export')
def admin_inner_circle_export():
    """Export Inner Circle members as CSV"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    import csv, io
    members = Subscriber.query.order_by(Subscriber.subscribed_at.desc()).all()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['ID', 'Name', 'Email', 'Phone', 'City', 'Age', 'Joined At'])
    for m in members:
        writer.writerow([
            m.id, m.name, m.email,
            m.phone or '',
            m.place or '',
            m.age or '',
            m.subscribed_at.strftime('%Y-%m-%d %H:%M:%S') if m.subscribed_at else ''
        ])
    output.seek(0)
    from flask import Response
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': 'attachment; filename=inner_circle_members.csv'}
    )


@app.route('/admin/bulk-operations')
def admin_bulk_operations():
    """Bulk Operations Interface"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    reels = Reel.query.all()
    opinions = Opinion.query.all()
    
    return render_template('admin/bulk_operations.html',
                         reels=[r.to_dict() for r in reels],
                         opinions=[o.to_dict() for o in opinions])

@app.route('/admin/bulk-delete-reels', methods=['POST'])
def admin_bulk_delete_reels():
    """Bulk delete reels"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    reel_ids = request.form.getlist('reel_ids[]')
    if reel_ids:
        Reel.query.filter(Reel.id.in_(reel_ids)).delete(synchronize_session=False)
        db.session.commit()
        flash(f'{len(reel_ids)} reels deleted successfully!', 'success')
    
    return redirect(url_for('admin_bulk_operations'))

@app.route('/admin/bulk-feature-reels', methods=['POST'])
def admin_bulk_feature_reels():
    """Bulk feature/unfeature reels"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    reel_ids = request.form.getlist('reel_ids[]')
    action = request.form.get('action', 'feature')
    
    if reel_ids:
        reels = Reel.query.filter(Reel.id.in_(reel_ids)).all()
        for reel in reels:
            reel.is_featured = (action == 'feature')
        db.session.commit()
        flash(f'{len(reel_ids)} reels updated successfully!', 'success')
    
    return redirect(url_for('admin_bulk_operations'))

@app.route('/admin/site-settings', methods=['GET', 'POST'])
def admin_site_settings():
    """Site Settings"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    if request.method == 'POST':
        instagram_visible = request.form.get('instagram_visible') == 'on'
        settings = {
            'site_title': request.form.get('site_title', 'Kshitiz Jaiswal'),
            'site_tagline': request.form.get('site_tagline', 'Unfiltered Commentator'),
            'contact_email': request.form.get('contact_email', ''),
            'social_facebook': request.form.get('social_facebook', ''),
            'social_twitter': request.form.get('social_twitter', ''),
            'social_instagram': request.form.get('social_instagram', ''),
            'social_youtube': request.form.get('social_youtube', ''),
            'instagram_visible': instagram_visible,
            'meta_description': request.form.get('meta_description', ''),
            'meta_keywords': request.form.get('meta_keywords', ''),
            'google_analytics_id': request.form.get('google_analytics_id', ''),
            'facebook_pixel_id': request.form.get('facebook_pixel_id', ''),
            'clarity_id': request.form.get('clarity_id', ''),
            'footer_description': request.form.get('footer_description', ''),
            'footer_copyright': request.form.get('footer_copyright', ''),
        }

        # Sync the Instagram SocialLink is_active with the toggle
        try:
            ig_link = SocialLink.query.filter(
                SocialLink.platform.ilike('instagram')
            ).first()
            if ig_link:
                ig_link.is_active = instagram_visible
                ig_instagram_url = request.form.get('social_instagram', '').strip()
                if ig_instagram_url:
                    ig_link.url = ig_instagram_url
        except Exception as _e:
            logging.warning(f"Could not update Instagram SocialLink: {_e}")

        settings_record = SiteContent.query.filter_by(content_key='site_settings').first()
        if settings_record:
            settings_record.content_data = json.dumps(settings)
            settings_record.updated_at = datetime.utcnow()
        else:
            settings_record = SiteContent(content_key='site_settings', content_data=json.dumps(settings))
            db.session.add(settings_record)
        
        db.session.commit()
        flash('Site settings updated successfully!', 'success')
        return redirect(url_for('admin_site_settings'))
    
    # Load current settings
    settings_record = SiteContent.query.filter_by(content_key='site_settings').first()
    if settings_record:
        settings = json.loads(settings_record.content_data)
    else:
        settings = {}

    # Read Instagram visibility from SocialLink (source of truth)
    instagram_visible = False
    try:
        ig_link = SocialLink.query.filter(
            SocialLink.platform.ilike('instagram')
        ).first()
        instagram_visible = ig_link.is_active if ig_link else False
    except Exception:
        instagram_visible = settings.get('instagram_visible', False)

    return render_template('admin/site_settings.html', settings=settings,
                           instagram_visible=instagram_visible)

@app.route('/admin/page-content', methods=['GET', 'POST'])
def admin_page_content():
    """Manage page content sections"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    from forms import PageContentForm
    
    form = PageContentForm()
    
    if form.validate_on_submit():
        content_data = {
            'reels_section_title': form.reels_section_title.data,
            'reels_section_subtitle': form.reels_section_subtitle.data,
            'support_section_title': form.support_section_title.data,
            'support_section_subtitle': form.support_section_subtitle.data,
            'custom_support_button_text': form.custom_support_button_text.data,
            'custom_support_subtitle': form.custom_support_subtitle.data,
            'support_stats_count': form.support_stats_count.data,
            'support_stats_amount': form.support_stats_amount.data
        }
        
        try:
            DataManager.save_page_content(content_data)
            flash('Page content updated successfully!', 'success')
        except Exception as e:
            flash(f'Error saving page content: {str(e)}. Please check your database connection.', 'error')
        
        return redirect(url_for('admin_page_content'))
    
    # Pre-populate form with current data
    if request.method == 'GET':
        current_content = DataManager.get_page_content()
        form.reels_section_title.data = current_content.get('reels_section_title', '')
        form.reels_section_subtitle.data = current_content.get('reels_section_subtitle', '')
        form.support_section_title.data = current_content.get('support_section_title', '')
        form.support_section_subtitle.data = current_content.get('support_section_subtitle', '')
        form.custom_support_button_text.data = current_content.get('custom_support_button_text', '')
        form.custom_support_subtitle.data = current_content.get('custom_support_subtitle', '')
        form.support_stats_count.data = current_content.get('support_stats_count', 0)
        form.support_stats_amount.data = current_content.get('support_stats_amount', 0)
    
    return render_template('admin/page_content.html', form=form, title='Page Content')


@app.route('/admin/content-manager', methods=['GET', 'POST'])
def admin_content_manager():
    """Unified Content Manager — edit all homepage sections from one place"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    from datetime import datetime as _dt

    if request.method == 'POST':
        action = request.form.get('action', '')
        pc = DataManager.get_page_content()

        if action == 'reels':
            pc.update({
                'reels_section_title':    request.form.get('reels_section_title', '').strip(),
                'reels_section_subtitle': request.form.get('reels_section_subtitle', '').strip(),
                'reels_button_text':      request.form.get('reels_button_text', '').strip(),
            })
            DataManager.save_page_content(pc)
            SiteConfig.set('section_reels_visible', 'true' if request.form.get('section_reels_visible') else 'false')
            flash('Reels section saved!', 'success')
            return redirect(url_for('admin_content_manager') + '#reels')

        elif action == 'support':
            pc.update({
                'support_section_title':      request.form.get('support_section_title', '').strip(),
                'support_section_subtitle':   request.form.get('support_section_subtitle', '').strip(),
                'custom_support_button_text': request.form.get('custom_support_button_text', '').strip(),
                'custom_support_subtitle':    request.form.get('custom_support_subtitle', '').strip(),
            })
            DataManager.save_page_content(pc)
            SiteConfig.set('section_support_visible', 'true' if request.form.get('section_support_visible') else 'false')

            # Save trust bar items
            trust_items = []
            tb_idx = 0
            while True:
                tb_icon = request.form.get(f'tb_icon_{tb_idx}')
                if tb_icon is None:
                    break
                tb_value   = request.form.get(f'tb_value_{tb_idx}', '').strip()
                tb_label   = request.form.get(f'tb_label_{tb_idx}', '').strip()
                tb_active  = request.form.get(f'tb_active_{tb_idx}') == '1'
                if tb_icon.strip() or tb_label:
                    trust_items.append({'icon': tb_icon.strip(), 'value': tb_value, 'label': tb_label, 'is_active': tb_active})
                tb_idx += 1
            tb_enabled = request.form.get('trust_bar_enabled') == '1'
            tb_data = {'enabled': tb_enabled, 'items': trust_items}
            tb_rec = SiteContent.query.filter_by(content_key='support_trust_bar').first()
            if tb_rec:
                tb_rec.content_data = json.dumps(tb_data)
            else:
                tb_rec = SiteContent(content_key='support_trust_bar', content_data=json.dumps(tb_data))
                db.session.add(tb_rec)
            db.session.commit()

            flash('Support section saved!', 'success')
            return redirect(url_for('admin_content_manager') + '#support')

        elif action == 'statistics':
            title    = request.form.get('stats_title', 'By the Numbers').strip()
            subtitle = request.form.get('stats_subtitle', '').strip()
            stats = []
            idx = 0
            while True:
                icon = request.form.get(f'stat_icon_{idx}')
                if icon is None:
                    break
                label   = request.form.get(f'stat_label_{idx}', '').strip()
                value   = request.form.get(f'stat_value_{idx}', '').strip()
                auto    = request.form.get(f'stat_auto_{idx}', '').strip()
                visible = request.form.get(f'stat_visible_{idx}', '1')
                if icon.strip() or label:
                    stats.append({'icon': icon.strip(), 'label': label, 'value': value, 'auto': auto, 'is_active': visible == '1'})
                idx += 1
            data   = {'title': title, 'subtitle': subtitle, 'stats': stats}
            record = SiteContent.query.filter_by(content_key='statistics_data').first()
            if record:
                record.content_data = json.dumps(data)
                record.updated_at   = _dt.utcnow()
            else:
                record = SiteContent(content_key='statistics_data', content_data=json.dumps(data))
                db.session.add(record)
            db.session.commit()
            SiteConfig.set('section_statistics_visible', 'true' if request.form.get('section_statistics_visible') else 'false')
            flash('Statistics section saved!', 'success')
            return redirect(url_for('admin_content_manager') + '#statistics')

        elif action == 'testimonials':
            pc.update({
                'testimonials_section_title':    request.form.get('testimonials_section_title', '').strip(),
                'testimonials_section_subtitle': request.form.get('testimonials_section_subtitle', '').strip(),
                'testimonial1_text': request.form.get('testimonial1_text', '').strip(),
                'testimonial1_name': request.form.get('testimonial1_name', '').strip(),
                'testimonial1_role': request.form.get('testimonial1_role', '').strip(),
                'testimonial2_text': request.form.get('testimonial2_text', '').strip(),
                'testimonial2_name': request.form.get('testimonial2_name', '').strip(),
                'testimonial2_role': request.form.get('testimonial2_role', '').strip(),
                'testimonial3_text': request.form.get('testimonial3_text', '').strip(),
                'testimonial3_name': request.form.get('testimonial3_name', '').strip(),
                'testimonial3_role': request.form.get('testimonial3_role', '').strip(),
            })
            DataManager.save_page_content(pc)
            SiteConfig.set('section_testimonials_visible', 'true' if request.form.get('section_testimonials_visible') else 'false')
            flash('Testimonials section saved!', 'success')
            return redirect(url_for('admin_content_manager') + '#testimonials')

        elif action == 'courses':
            pc.update({
                'courses_section_title':    request.form.get('courses_section_title', '').strip(),
                'courses_section_subtitle': request.form.get('courses_section_subtitle', '').strip(),
                'courses_button_text':      request.form.get('courses_button_text', '').strip(),
            })
            DataManager.save_page_content(pc)
            SiteConfig.set('section_courses_visible', 'true' if request.form.get('section_courses_visible') else 'false')
            flash('Courses section saved!', 'success')
            return redirect(url_for('admin_content_manager') + '#courses')

        elif action == 'newsletter':
            pc.update({
                'newsletter_section_title':    request.form.get('newsletter_section_title', '').strip(),
                'newsletter_section_subtitle': request.form.get('newsletter_section_subtitle', '').strip(),
                'newsletter_button_text':      request.form.get('newsletter_button_text', '').strip(),
                'newsletter_privacy_text':     request.form.get('newsletter_privacy_text', '').strip(),
            })
            DataManager.save_page_content(pc)
            SiteConfig.set('section_newsletter_visible', 'true' if request.form.get('section_newsletter_visible') else 'false')
            flash('Newsletter section saved!', 'success')
            return redirect(url_for('admin_content_manager') + '#newsletter')

        flash('Unknown action.', 'error')
        return redirect(url_for('admin_content_manager'))

    # GET — load all data
    pc = DataManager.get_page_content()

    stats_record = SiteContent.query.filter_by(content_key='statistics_data').first()
    stats_data   = json.loads(stats_record.content_data) if stats_record else {
        'title': 'By the Numbers', 'subtitle': 'The reach keeps growing — thanks to you.', 'stats': []
    }
    if 'stats' not in stats_data:
        stats_data['stats'] = []

    try:
        live_subscriber_count = Subscriber.query.count()
    except Exception:
        live_subscriber_count = 0
    try:
        live_reel_count = Reel.query.filter_by(is_visible=True).count()
    except Exception:
        live_reel_count = 0

    visibility = {
        s: SiteConfig.get(f'section_{s}_visible', 'true').lower() != 'false'
        for s in ['reels', 'support', 'statistics', 'testimonials', 'courses', 'newsletter']
    }
    subscription_tiers = SubscriptionTier.query.order_by(SubscriptionTier.sort_order).all()

    _DEFAULT_TRUST_BAR = {
        'enabled': True,
        'items': [
            {'icon': 'fas fa-users',      'value': '127+',  'label': 'Supporters',               'is_active': True},
            {'icon': 'fas fa-rupee-sign', 'value': '₹2340', 'label': 'raised this month',        'is_active': True},
            {'icon': 'fas fa-shield-alt', 'value': '',      'label': '100% Secure via Razorpay', 'is_active': True},
            {'icon': 'fas fa-lock',       'value': '',      'label': 'No hidden charges',         'is_active': True},
        ]
    }
    try:
        _tb_rec = SiteContent.query.filter_by(content_key='support_trust_bar').first()
        trust_bar_data = json.loads(_tb_rec.content_data) if _tb_rec else _DEFAULT_TRUST_BAR
    except Exception:
        trust_bar_data = _DEFAULT_TRUST_BAR

    return render_template('admin/content_manager.html',
                           pc=pc,
                           stats_data=stats_data,
                           visibility=visibility,
                           subscription_tiers=subscription_tiers,
                           live_subscriber_count=live_subscriber_count,
                           live_reel_count=live_reel_count,
                           trust_bar_data=trust_bar_data)


@app.route('/admin/column-visibility', methods=['GET', 'POST'])
def admin_column_visibility():
    """Column Visibility Settings"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    from models import ColumnVisibility
    from utils import get_table_columns, get_all_database_tables, get_readable_table_name
    
    if request.method == 'POST':
        table_name = request.form.get('table_name')
        hidden_columns = request.form.getlist('hidden_columns')
        
        if table_name:
            ColumnVisibility.set_hidden_columns(table_name, hidden_columns)
            readable_name = get_readable_table_name(table_name)
            flash(f'Column visibility settings updated for {readable_name}!', 'success')
            return redirect(url_for('admin_column_visibility'))
    
    # Get all database tables dynamically
    all_tables = get_all_database_tables()
    
    # Build tables dictionary with readable names
    tables = {}
    for table_name in all_tables:
        tables[table_name] = get_readable_table_name(table_name)
    
    # Get current visibility settings for all tables
    table_settings = {}
    for table_key, table_label in tables.items():
        all_columns = get_table_columns(table_key)
        hidden_columns = ColumnVisibility.get_hidden_columns(table_key)
        table_settings[table_key] = {
            'label': table_label,
            'all_columns': all_columns,
            'hidden_columns': hidden_columns
        }
    
    return render_template('admin/column_visibility.html', 
                         tables=tables,
                         table_settings=table_settings)

@app.route('/admin/email-broadcast', methods=['GET', 'POST'])
def admin_email_broadcast():
    """Email Broadcast to Subscribers"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    if request.method == 'POST':
        subject   = request.form.get('subject', '').strip()
        message   = request.form.get('message', '').strip()
        html_body = request.form.get('html_body', '').strip()

        if not subject or not message:
            flash('Subject and message are required.', 'error')
            return redirect(url_for('admin_email_broadcast'))

        subscribers = Subscriber.query.all()
        subscriber_emails = [s.email for s in subscribers if s.email]

        if not subscriber_emails:
            flash('No subscribers found to send to.', 'warning')
            return redirect(url_for('admin_email_broadcast'))

        import resend as _resend
        from utils import _get_resend_from
        resend_api_key = os.environ.get('RESEND_API_KEY', '').strip()
        from_email, from_name = _get_resend_from()

        if not resend_api_key:
            flash(
                f'Resend API key not configured. Please add RESEND_API_KEY in Secrets. '
                f'Email would have been sent to {len(subscriber_emails)} subscribers.',
                'warning'
            )
            return redirect(url_for('admin_email_broadcast'))

        if not from_email:
            flash(
                f'From email not configured. Please set it in Email Settings. '
                f'Email would have been sent to {len(subscriber_emails)} subscribers.',
                'warning'
            )
            return redirect(url_for('admin_email_broadcast'))

        # Use designer HTML if available, else build a simple fallback
        if not html_body:
            html_body = (
                f'<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">'
                f'<h2 style="color:#8B0000;">{subject}</h2>'
                f'<div style="white-space:pre-wrap;line-height:1.7;color:#333;">{message}</div>'
                f'<hr style="margin-top:30px;border:none;border-top:1px solid #eee;">'
                f'<p style="color:#999;font-size:12px;margin-top:12px;">'
                f'You are receiving this because you subscribed to Kshitiz Jaiswal\'s newsletter.'
                f'</p></div>'
            )

        _resend.api_key = resend_api_key
        sent = 0
        failed = 0
        for addr in subscriber_emails:
            try:
                _resend.Emails.send({
                    "from": f"{from_name} <{from_email}>",
                    "to": [addr],
                    "subject": subject,
                    "html": html_body,
                    "text": message,
                })
                sent += 1
            except Exception as _e:
                logging.warning(f'Resend: email to {addr} failed: {_e}')
                failed += 1

        if failed:
            flash(f'Sent to {sent} subscribers. {failed} failed — check logs.', 'warning')
        else:
            flash(f'Email sent successfully to {sent} subscribers via Resend! ✅', 'success')

        return redirect(url_for('admin_email_broadcast'))

    subscriber_count = Subscriber.query.count()
    return render_template('admin/email_broadcast.html', subscriber_count=subscriber_count)

@app.route('/admin/activity-logs')
def admin_activity_logs():
    """Activity Logs - Track admin actions"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    activities = []

    def _fetch(fn):
        try:
            return fn()
        except Exception as _e:
            logging.warning(f"Activity log query skipped: {_e}")
            db.session.rollback()
            return []

    for reel in _fetch(lambda: Reel.query.order_by(Reel.created_at.desc()).limit(10).all()):
        if reel.created_at:
            activities.append({
                'type': 'reel', 'action': 'created', 'title': reel.title,
                'timestamp': reel.created_at, 'icon': 'fa-video', 'color': 'primary'
            })

    for opinion in _fetch(lambda: Opinion.query.order_by(Opinion.created_at.desc()).limit(10).all()):
        if opinion.created_at:
            activities.append({
                'type': 'opinion', 'action': 'created', 'title': opinion.title,
                'timestamp': opinion.created_at, 'icon': 'fa-poll', 'color': 'success'
            })

    for subscriber in _fetch(lambda: Subscriber.query.order_by(Subscriber.subscribed_at.desc()).limit(10).all()):
        if subscriber.subscribed_at:
            activities.append({
                'type': 'subscriber', 'action': 'joined', 'title': subscriber.name,
                'timestamp': subscriber.subscribed_at, 'icon': 'fa-user-plus', 'color': 'info'
            })

    for course in _fetch(lambda: Course.query.order_by(Course.created_at.desc()).limit(10).all()):
        if course.created_at:
            activities.append({
                'type': 'course', 'action': 'created', 'title': course.title,
                'timestamp': course.created_at, 'icon': 'fa-book', 'color': 'warning'
            })

    activities.sort(key=lambda x: x['timestamp'], reverse=True)
    return render_template('admin/activity_logs.html', activities=activities[:50])

@app.route('/admin/error-logs')
def admin_error_logs():
    """Admin error log viewer"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    return render_template('admin/error_logs.html', errors=list(_error_log))

@app.route('/admin/error-logs/clear', methods=['POST'])
def admin_error_logs_clear():
    """Clear admin error log"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    _error_log.clear()
    flash('Error log cleared.', 'success')
    return redirect(url_for('admin_error_logs'))

@app.route('/admin/database-export')
def admin_database_export():
    """Database Export Tools"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    return render_template('admin/database_export.html')

@app.route('/admin/export-data/<data_type>')
def admin_export_data(data_type):
    """Export data as JSON"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    from flask import Response
    
    data = {}
    filename = f'{data_type}_export.json'
    
    if data_type == 'reels':
        data = {'reels': [r.to_dict() for r in Reel.query.all()]}
    elif data_type == 'opinions':
        data = {'opinions': [o.to_dict() for o in Opinion.query.all()]}
    elif data_type == 'subscribers':
        data = {'subscribers': [s.to_dict() for s in Subscriber.query.all()]}
    elif data_type == 'courses':
        courses = Course.query.all()
        data = {'courses': [c.to_dict() for c in courses]}
    elif data_type == 'all':
        data = {
            'reels': [r.to_dict() for r in Reel.query.all()],
            'opinions': [o.to_dict() for o in Opinion.query.all()],
            'subscribers': [s.to_dict() for s in Subscriber.query.all()],
            'courses': [c.to_dict() for c in Course.query.all()],
            'subscription_tiers': [t.to_dict() for t in SubscriptionTier.query.all()]
        }
        filename = 'full_database_export.json'
    
    return Response(
        json.dumps(data, indent=2, ensure_ascii=False),
        mimetype='application/json',
        headers={'Content-Disposition': f'attachment;filename={filename}'}
    )

@app.route('/admin/media-library')
def admin_media_library():
    """Media Library - View all uploaded files"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    import os
    
    media_files = []
    upload_folder = app.config['UPLOAD_FOLDER']
    
    # Scan upload directories
    for root, dirs, files in os.walk(upload_folder):
        for file in files:
            if file.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', '.webp', '.mp4', '.mov')):
                file_path = os.path.join(root, file)
                relative_path = os.path.relpath(file_path, 'static')
                file_size = os.path.getsize(file_path)
                
                media_files.append({
                    'name': file,
                    'path': relative_path,
                    'url': url_for('static', filename=relative_path),
                    'size': round(file_size / 1024, 2),  # KB
                    'type': 'image' if file.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', '.webp')) else 'video'
                })
    
    # Sort by name
    media_files.sort(key=lambda x: x['name'])
    
    return render_template('admin/media_library.html', media_files=media_files)

@app.route('/admin/user-data-usage')
def admin_user_data_usage():
    """View user data usage statistics"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # Get time range from request
    days = request.args.get('days', 30, type=int)
    
    # Get top users by activity
    top_users = UserActivity.get_top_users(limit=50, days=days)
    
    # Get activity breakdown by type
    activity_breakdown = UserActivity.get_activity_by_type(days=days)
    
    # Get overall stats
    from datetime import timedelta
    from sqlalchemy import func
    cutoff_date = datetime.utcnow() - timedelta(days=days)
    
    total_activities = UserActivity.query.filter(UserActivity.created_at >= cutoff_date).count()
    total_unique_users = db.session.query(
        func.count(func.distinct(
            func.coalesce(UserActivity.user_id, UserActivity.ip_address)
        ))
    ).filter(UserActivity.created_at >= cutoff_date).scalar() or 0
    total_data_usage = db.session.query(func.sum(UserActivity.data_size)).filter(
        UserActivity.created_at >= cutoff_date
    ).scalar() or 0
    total_time = db.session.query(func.sum(UserActivity.duration)).filter(
        UserActivity.created_at >= cutoff_date
    ).scalar() or 0
    
    # Format data size
    def format_bytes(bytes):
        for unit in ['B', 'KB', 'MB', 'GB']:
            if bytes < 1024.0:
                return f"{bytes:.2f} {unit}"
            bytes /= 1024.0
        return f"{bytes:.2f} TB"
    
    # Format time
    def format_time(seconds):
        if seconds < 60:
            return f"{seconds}s"
        elif seconds < 3600:
            return f"{seconds // 60}m {seconds % 60}s"
        else:
            hours = seconds // 3600
            minutes = (seconds % 3600) // 60
            return f"{hours}h {minutes}m"
    
    stats = {
        'total_activities': total_activities,
        'total_unique_users': total_unique_users,
        'total_data_usage': format_bytes(total_data_usage),
        'total_time': format_time(total_time),
        'days': days
    }
    
    # Add formatted data to top users
    for user in top_users:
        user['total_data_formatted'] = format_bytes(user['total_data'])
        user['total_time_formatted'] = format_time(user['total_time'])
    
    return render_template('admin/user_data_usage.html', 
                         top_users=top_users,
                         activity_breakdown=activity_breakdown,
                         stats=stats)

@app.route('/admin/user-activity/<user_id>')
def admin_user_activity_detail(user_id):
    """View detailed activity for a specific user"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    
    # Get time range from request
    days = request.args.get('days', 30, type=int)
    
    # Get user stats
    user_stats = UserActivity.get_user_stats(user_id=user_id, days=days)
    
    # Get recent activities
    from datetime import timedelta
    cutoff_date = datetime.utcnow() - timedelta(days=days)
    
    recent_activities = UserActivity.query.filter(
        UserActivity.user_id == user_id,
        UserActivity.created_at >= cutoff_date
    ).order_by(UserActivity.created_at.desc()).limit(100).all()
    
    activities = [activity.to_dict() for activity in recent_activities]
    
    # Get user info from first activity
    user_email = recent_activities[0].user_email if recent_activities else 'N/A'
    
    # Format data size
    def format_bytes(bytes):
        for unit in ['B', 'KB', 'MB', 'GB']:
            if bytes < 1024.0:
                return f"{bytes:.2f} {unit}"
            bytes /= 1024.0
        return f"{bytes:.2f} TB"
    
    user_stats['total_data_formatted'] = format_bytes(user_stats['total_data_usage'])
    
    return render_template('admin/user_activity_detail.html',
                         user_id=user_id,
                         user_email=user_email,
                         user_stats=user_stats,
                         activities=activities,
                         days=days)

# Static pages routes
def _load_legal_page(content_key):
    """Load legal page data from DB. Returns dict or None."""
    try:
        import json as _json
        rec = SiteContent.query.filter_by(content_key=content_key).first()
        if rec:
            data = _json.loads(rec.content_data)
            if data.get('content'):
                return data
    except Exception:
        pass
    return None

@app.route('/privacy-policy')
def privacy_policy():
    """Privacy Policy page"""
    db_content = _load_legal_page('legal_privacy_policy')
    return render_template('privacy_policy.html', db_content=db_content)

@app.route('/terms-of-service')
def terms_of_service():
    """Terms of Service page"""
    db_content = _load_legal_page('legal_terms_of_service')
    return render_template('terms_of_service.html', db_content=db_content)

@app.route('/disclaimer')
def disclaimer():
    """Disclaimer page"""
    db_content = _load_legal_page('legal_disclaimer')
    return render_template('disclaimer.html', db_content=db_content)

@app.route('/cookies-policy')
def cookies_policy():
    """Cookies Policy page"""
    db_content = _load_legal_page('legal_cookies_policy')
    return render_template('cookies_policy.html', db_content=db_content)

@app.route('/refund-policy')
def refund_policy():
    """Refund and Cancellation Policy page"""
    db_content = _load_legal_page('legal_refund_policy')
    return render_template('refund_policy.html', db_content=db_content)

@app.route('/return-policy')
def return_policy():
    """Return Policy page"""
    return render_template('return_policy.html')

@app.route('/shipping-policy')
def shipping_policy():
    """Shipping Policy page"""
    return render_template('shipping_policy.html')

# Clerk authentication routes
@app.route('/login')
def clerk_login():
    """Clerk login page"""
    from urllib.parse import urljoin
    
    # Get next URL from query parameter or session
    next_url = request.args.get('next') or session.pop('next_url', None)
    if not next_url:
        next_url = url_for('index', _external=True)
    elif not next_url.startswith('http'):
        # If it's a relative URL, convert to absolute using current host
        next_url = urljoin(request.host_url, next_url)
    return render_template('clerk_login.html', next_url=next_url)

@app.route('/signup')
def clerk_signup():
    """Clerk signup page"""
    after_signup_url = url_for('index', _external=True)
    return render_template('clerk_signup.html', after_signup_url=after_signup_url)

@app.route('/clerk/callback')
def clerk_callback():
    """Callback route after Clerk authentication"""
    next_url = session.pop('next_url', url_for('index'))
    return redirect(next_url)


@app.route('/user/login', methods=['GET', 'POST'])
def user_login():
    """Course user login — by email or mobile number"""
    if get_course_user():
        return redirect(url_for('my_courses'))

    error = None
    next_url = request.args.get('next', '')

    if request.method == 'POST':
        identifier = request.form.get('identifier', '').strip()
        password = request.form.get('password', '').strip()

        if not identifier or not password:
            error = 'Please enter your login ID and password.'
        else:
            user = CourseUser.get_by_identifier(identifier)
            if user and user.check_password(password):
                session['course_user_id'] = user.id
                first = user.name.split()[0]
                flash(f'Welcome back, {first}!', 'success')
                if user.must_change_password:
                    flash('Please change your auto-generated password for security.', 'warning')
                    return redirect(url_for('change_password'))
                return redirect(next_url or url_for('my_courses'))
            else:
                error = 'Invalid login ID or password. Please try again.'

    return render_template('user_login.html', error=error, next_url=next_url)


@app.route('/user/google-callback')
def user_google_callback():
    """Handle Google OAuth callback via Clerk — find matching CourseUser by email and log in"""
    try:
        import httpx as _httpx
        from clerk_backend_api import Clerk as _Clerk
        from clerk_backend_api.security import authenticate_request as _auth_req
        from clerk_backend_api.security.types import AuthenticateRequestOptions as _AuthOpts

        _secret = os.environ.get('CLERK_SECRET_KEY')
        if not _secret:
            flash('Authentication service not configured.', 'danger')
            return redirect(url_for('user_login'))

        _sdk = _Clerk(bearer_auth=_secret)
        _httpx_req = _httpx.Request(
            method=request.method,
            url=request.url,
            headers=dict(request.headers)
        )
        _state = _sdk.authenticate_request(
            _httpx_req,
            _AuthOpts(authorized_parties=[request.host_url.rstrip('/')])
        )

        if not _state.is_signed_in:
            flash('Google sign-in failed. Please try again.', 'danger')
            return redirect(url_for('user_login'))

        _clerk_uid = _state.payload.get('sub') if hasattr(_state, 'payload') and _state.payload else None
        if not _clerk_uid:
            flash('Could not retrieve account info. Please try again.', 'danger')
            return redirect(url_for('user_login'))

        _clerk_user = _sdk.users.get(user_id=_clerk_uid)
        _email = None
        if hasattr(_clerk_user, 'email_addresses') and _clerk_user.email_addresses:
            _email = _clerk_user.email_addresses[0].email_address

        if not _email:
            flash('No email found on your Google account.', 'danger')
            return redirect(url_for('user_login'))

        course_user = CourseUser.get_by_identifier(_email)
        if not course_user:
            flash(f'No course account found for {_email}. Please purchase a course first.', 'warning')
            return redirect(url_for('courses'))

        session['course_user_id'] = course_user.id
        first = course_user.name.split()[0] if course_user.name else 'there'
        flash(f'Welcome back, {first}!', 'success')
        return redirect(url_for('my_courses'))

    except Exception as _e:
        print(f'Google callback error: {_e}')
        flash('Google sign-in failed. Please try email login instead.', 'danger')
        return redirect(url_for('user_login'))


@app.route('/user/logout')
def user_logout():
    """Course user logout"""
    session.pop('course_user_id', None)
    flash('You have been signed out.', 'info')
    return redirect(url_for('index'))


@app.route('/api/user/status')
def api_user_status():
    """API: Return current authentication status for the JS purchase flow"""
    clerk_user_id = get_clerk_user_id()
    course_user = get_course_user()

    if clerk_user_id:
        name = ''
        email = ''
        try:
            from clerk_auth import get_clerk_user as _gcku
            cu = _gcku()
            if cu:
                name = f"{cu.first_name or ''} {cu.last_name or ''}".strip()
                if getattr(cu, 'email_addresses', None):
                    email = cu.email_addresses[0].email_address
        except Exception:
            pass
        return jsonify({'logged_in': True, 'auth_type': 'clerk',
                        'name': name, 'email': email, 'phone': ''})

    if course_user:
        return jsonify({'logged_in': True, 'auth_type': 'course_user',
                        'name': course_user.name,
                        'email': course_user.email or '',
                        'phone': course_user.phone or ''})

    return jsonify({'logged_in': False, 'auth_type': None,
                    'name': '', 'email': '', 'phone': ''})


@app.route('/user/change-password', methods=['GET', 'POST'])
def change_password():
    """Change password for course user"""
    course_user = get_course_user()
    if not course_user:
        flash('Please sign in first.', 'warning')
        return redirect(url_for('user_login'))

    error = None

    if request.method == 'POST':
        current_password = request.form.get('current_password', '').strip()
        new_password = request.form.get('new_password', '').strip()
        confirm_password = request.form.get('confirm_password', '').strip()
        forced_change = bool(course_user.must_change_password)

        if not new_password or not confirm_password:
            error = 'Enter and confirm your new password.'
        elif not forced_change and not current_password:
            error = 'Enter your current password.'
        elif not forced_change and not course_user.check_password(current_password):
            error = 'Current password is incorrect.'
        elif len(new_password) < 6:
            error = 'New password must be at least 6 characters.'
        elif new_password != confirm_password:
            error = 'New passwords do not match.'
        else:
            course_user.set_password(new_password)
            course_user.must_change_password = False
            db.session.commit()
            flash('Password changed successfully!', 'success')
            return redirect(url_for('my_courses'))

    return render_template('change_password.html', error=error, course_user=course_user)

@app.errorhandler(404)
def not_found_error(error):
    return render_template('404.html'), 404

@app.errorhandler(500)
def internal_error(error):
    return render_template('500.html'), 500

@app.route('/archives')
def archives():
    """Archives page with all poll groups and search"""
    search_query = request.args.get('search', '').strip()
    
    # Get all unique topic tags from opinions (polls)
    topics_query = db.session.query(
        Opinion.topic_tag,
        db.func.count(Opinion.id).label('count'),
        db.func.max(Opinion.created_at).label('latest_date')
    ).filter(
        Opinion.topic_tag.isnot(None),
        Opinion.topic_tag != ''
    ).group_by(Opinion.topic_tag)
    
    # Apply search filter if provided
    if search_query:
        topics_query = topics_query.filter(Opinion.topic_tag.ilike(f'%{search_query}%'))
    
    topics = topics_query.order_by(db.desc('latest_date')).all()
    
    # Format archives data
    archives_list = []
    for topic, count, latest_date in topics:
        # Create SEO-friendly slug using proper slugify function
        slug = slugify(topic)
        year = latest_date.year if latest_date else ''
        
        archives_list.append({
            'title': topic,
            'slug': slug,
            'year': year,
            'count': count,
            'latest_date': latest_date
        })
    
    return render_template('archives.html', archives=archives_list, search_query=search_query)

@app.route('/archives/<slug>')
def archive_detail(slug):
    """Individual archive group page with SEO-friendly URL"""
    # Get all topics and match by slug
    all_topics = db.session.query(Opinion.topic_tag).filter(
        Opinion.topic_tag.isnot(None),
        Opinion.topic_tag != ''
    ).distinct().all()
    
    # Find the topic that matches this slug
    actual_topic = None
    for (topic,) in all_topics:
        if slugify(topic) == slug:
            actual_topic = topic
            break
    
    if not actual_topic:
        abort(404)
    
    # Get opinions for this exact topic
    opinions = Opinion.query.filter(Opinion.topic_tag == actual_topic).order_by(Opinion.created_at.desc()).all()
    
    if not opinions:
        abort(404)
    
    opinions_data = []
    for opinion in opinions:
        opinion_dict = opinion.to_dict()
        opinion_dict['percentages'] = calculate_poll_percentages(opinion_dict['votes'])
        opinion_dict['total_votes'] = sum(opinion_dict['votes'])
        opinions_data.append(opinion_dict)
    
    return render_template('archive_detail.html', 
                         topic=actual_topic, 
                         slug=slug,
                         opinions=opinions_data)

@app.route('/poll-groups')
def poll_groups():
    """Poll Groups/Playlists Library Page"""
    # Get all topics with polls grouped
    topics_query = db.session.query(
        Opinion.topic_tag,
        db.func.count(Opinion.id).label('poll_count'),
        db.func.sum(db.func.length(Opinion.votes)).label('total_engagement'),
        db.func.max(Opinion.created_at).label('latest_poll_date')
    ).filter(
        Opinion.topic_tag != None,
        Opinion.topic_tag != ''
    ).group_by(Opinion.topic_tag).all()
    
    # Format groups data
    groups = []
    for topic in topics_query:
        # Get latest poll from this group
        latest_poll = Opinion.query.filter_by(topic_tag=topic.topic_tag).order_by(Opinion.created_at.desc()).first()
        
        # Calculate total votes for this group
        group_polls = Opinion.query.filter_by(topic_tag=topic.topic_tag).all()
        total_votes = sum([sum(json.loads(poll.votes) if poll.votes else []) for poll in group_polls])
        
        groups.append({
            'topic': topic.topic_tag,
            'poll_count': topic.poll_count,
            'total_votes': total_votes,
            'latest_poll_date': topic.latest_poll_date.strftime("%B %d, %Y") if topic.latest_poll_date else '',
            'latest_poll_title': latest_poll.title if latest_poll else ''
        })
    
    # Sort by latest activity
    groups.sort(key=lambda x: x['latest_poll_date'], reverse=True)
    
    return render_template('poll_groups.html', groups=groups)

@app.route('/poll-group/<string:topic>')
def poll_group_detail(topic):
    """Poll Group Detail Page - Timeline of polls in a topic"""
    # Get all polls in this topic
    polls = Opinion.query.filter_by(topic_tag=topic).order_by(Opinion.created_at.desc()).all()
    
    if not polls:
        abort(404)
    
    # Format polls for display
    formatted_polls = []
    total_group_votes = 0
    
    for poll in polls:
        poll_dict = poll.to_dict()
        poll_dict['formatted_date'] = poll.created_at.strftime("%B %d, %Y")
        poll_votes = sum(json.loads(poll.votes) if poll.votes else [])
        poll_dict['total_votes'] = poll_votes
        total_group_votes += poll_votes
        poll_dict['percentages'] = calculate_poll_percentages(json.loads(poll.votes) if poll.votes else [])
        formatted_polls.append(poll_dict)
    
    # Group analytics
    analytics = {
        'total_polls': len(polls),
        'total_votes': total_group_votes,
        'avg_votes_per_poll': total_group_votes // len(polls) if len(polls) > 0 else 0,
        'date_range': f"{polls[-1].created_at.strftime('%B %Y')} - {polls[0].created_at.strftime('%B %Y')}" if len(polls) > 1 else polls[0].created_at.strftime('%B %Y')
    }
    
    return render_template('poll_group_detail.html', 
                         topic=topic, 
                         polls=formatted_polls, 
                         analytics=analytics)

# ─── Watch Progress API ───────────────────────────────────────────────────────

@app.route('/api/progress/save', methods=['POST'])
def api_save_progress():
    """Auto-save lesson watch progress for logged-in users (Clerk or CourseUser)."""
    clerk_user_id = get_progress_user_id()
    if not clerk_user_id:
        return jsonify({'ok': False, 'error': 'not authenticated'}), 401

    data = request.get_json(silent=True) or {}
    course_id  = data.get('course_id')
    module_id  = data.get('module_id')
    lesson_id  = data.get('lesson_id')
    watched    = float(data.get('watched_seconds', 0) or 0)
    duration   = float(data.get('duration_seconds', 0) or 0)

    if not all([course_id, module_id, lesson_id]):
        return jsonify({'ok': False, 'error': 'missing fields'}), 400

    # Validate lesson belongs to the claimed module and course (prevents cross-course corruption)
    lesson_obj = Lesson.query.get(lesson_id)
    if not lesson_obj or lesson_obj.module_id != int(module_id):
        return jsonify({'ok': False, 'error': 'invalid lesson/module'}), 400
    module_obj = Module.query.get(module_id)
    if not module_obj or module_obj.course_id != int(course_id):
        return jsonify({'ok': False, 'error': 'invalid module/course'}), 400

    percent   = round(watched / duration * 100, 1) if duration > 0 else 0
    completed = percent >= 90

    try:
        prog = LessonProgress.get_or_create(clerk_user_id, course_id, module_id, lesson_id)
        if watched > (prog.watched_seconds or 0) or completed:
            prog.watched_seconds = watched
        prog.duration_seconds = duration
        prog.percent_complete  = max(prog.percent_complete or 0, percent)
        prog.completed         = prog.completed or completed
        prog.last_watched_at   = datetime.utcnow()
        db.session.commit()
        return jsonify({'ok': True, 'completed': prog.completed, 'percent': prog.percent_complete})
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/progress/lesson/<int:lesson_id>')
def api_get_lesson_progress(lesson_id):
    """Return saved progress for a specific lesson (for seek-on-load)."""
    clerk_user_id = get_progress_user_id()
    if not clerk_user_id:
        return jsonify({'watched_seconds': 0, 'percent_complete': 0, 'completed': False})
    prog = LessonProgress.query.filter_by(
        clerk_user_id=clerk_user_id, lesson_id=lesson_id).first()
    if not prog:
        return jsonify({'watched_seconds': 0, 'percent_complete': 0, 'completed': False})
    return jsonify(prog.to_dict())


@app.route('/api/progress/course/<int:course_id>')
def api_get_course_progress(course_id):
    """Return overall course progress for the current user."""
    clerk_user_id = get_progress_user_id()
    if not clerk_user_id:
        return jsonify({'overall_pct': 0, 'completed_lesson_ids': [], 'total_lessons': 0, 'completed_count': 0})
    course = Course.query.get_or_404(course_id)
    total_lessons = sum(len(m.lessons) for m in course.modules)
    records = LessonProgress.get_course_progress(clerk_user_id, course_id)
    completed_ids = [r.lesson_id for r in records if r.completed]
    overall_pct = LessonProgress.course_overall_percent(clerk_user_id, course_id, total_lessons)
    return jsonify({
        'overall_pct': overall_pct,
        'completed_lesson_ids': completed_ids,
        'total_lessons': total_lessons,
        'completed_count': len(completed_ids)
    })


# ─── Courses ──────────────────────────────────────────────────────────────────

@app.route('/courses')
def courses():
    """Courses listing page"""
    all_courses = Course.query.filter_by(is_active=True).order_by(Course.sort_order, Course.id).all()
    
    clerk_user_id = get_clerk_user_id()
    user_course_ids = []
    if clerk_user_id:
        user_accesses = UserCourseAccess.get_user_courses(clerk_user_id)
        user_course_ids = [access.course_id for access in user_accesses]
    
    courses_data = []
    for course in all_courses:
        course_dict = course.to_dict()
        course_dict['has_access'] = course.id in user_course_ids
        course_dict['module_count'] = len(course.modules)
        course_dict['lesson_count'] = sum([len(module.lessons) for module in course.modules])
        courses_data.append(course_dict)
    
    razorpay_key = os.environ.get('RAZORPAY_KEY_ID', '')
    if not razorpay_key:
        payment_content = SiteContent.query.filter_by(content_key='payment_settings').first()
        if payment_content:
            payment_settings = json.loads(payment_content.content_data)
            db_key = payment_settings.get('razorpay_key_id', '')
            if db_key:
                razorpay_key = db_key
    
    return render_template('courses.html', courses=courses_data, razorpay_key=razorpay_key)

@app.route('/my-courses')
def my_courses():
    """My Courses page - shows courses the user has purchased"""
    clerk_user_id = get_clerk_user_id()
    course_user = get_course_user()

    if not clerk_user_id and not course_user:
        flash('Please sign in to view your courses.', 'warning')
        return redirect(url_for('user_login', next=request.url))

    my_courses_data = []
    seen_course_ids = set()

    if clerk_user_id:
        for access in UserCourseAccess.get_user_courses(clerk_user_id):
            course = Course.query.get(access.course_id)
            if course and course.is_active and course.id not in seen_course_ids:
                total_lessons = sum(len(m.lessons) for m in course.modules)
                overall_pct   = LessonProgress.course_overall_percent(clerk_user_id, course.id, total_lessons)
                last_prog     = LessonProgress.get_last_lesson(clerk_user_id, course.id)
                last_lesson   = Lesson.query.get(last_prog.lesson_id) if last_prog else None
                course_dict   = course.to_dict()
                course_dict['has_access']       = True
                course_dict['module_count']     = len(course.modules)
                course_dict['lesson_count']     = total_lessons
                course_dict['purchased_at']     = access.granted_at.strftime('%B %d, %Y') if access.granted_at else ''
                course_dict['overall_pct']      = overall_pct
                course_dict['last_lesson_title']= last_lesson.title if last_lesson else None
                course_dict['last_lesson_id']   = last_prog.lesson_id if last_prog else None
                course_dict['last_watched_at']  = last_prog.last_watched_at.strftime('%b %d, %Y %I:%M %p') if last_prog else None
                my_courses_data.append(course_dict)
                seen_course_ids.add(course.id)

    if course_user:
        cu_progress_id = f'cu_{course_user.id}'
        for access in course_user.get_course_accesses():
            if access.course_id not in seen_course_ids:
                course = Course.query.get(access.course_id)
                if course and course.is_active:
                    total_lessons = sum(len(m.lessons) for m in course.modules)
                    cu_pct        = LessonProgress.course_overall_percent(cu_progress_id, course.id, total_lessons)
                    cu_last       = LessonProgress.get_last_lesson(cu_progress_id, course.id)
                    cu_last_les   = Lesson.query.get(cu_last.lesson_id) if cu_last else None
                    course_dict   = course.to_dict()
                    course_dict['has_access']        = True
                    course_dict['module_count']      = len(course.modules)
                    course_dict['lesson_count']      = total_lessons
                    course_dict['purchased_at']      = access.granted_at.strftime('%B %d, %Y') if access.granted_at else ''
                    course_dict['overall_pct']       = cu_pct
                    course_dict['last_lesson_title'] = cu_last_les.title if cu_last_les else None
                    course_dict['last_lesson_id']    = cu_last.lesson_id if cu_last else None
                    course_dict['last_watched_at']   = cu_last.last_watched_at.strftime('%b %d, %Y %I:%M %p') if cu_last else None
                    my_courses_data.append(course_dict)
                    seen_course_ids.add(access.course_id)

    return render_template('my_courses.html', courses=my_courses_data)

@app.route('/course/<int:course_id>')
def course_detail(course_id):
    """Course detail page with modules and lessons"""
    course = Course.query.get_or_404(course_id)
    
    if not course.is_active:
        abort(404)
    
    clerk_user_id = get_clerk_user_id()
    
    # Free courses (price = 0) are accessible to everyone without login
    if course.price == 0:
        has_access = True
    else:
        has_access = False
        if clerk_user_id:
            has_access = UserCourseAccess.has_access(clerk_user_id, course_id)
        if not has_access:
            _cu = get_course_user()
            if _cu:
                has_access = _cu.has_course_access(course_id)

    course_data = course.to_dict()
    course_data['has_access'] = has_access
    course_data['module_count'] = len(course.modules)
    course_data['lesson_count'] = sum(len(m.lessons) for m in course.modules)
    course_data['preview_title'] = course.preview_title or ''
    course_data['preview_subtitle'] = course.preview_subtitle or ''

    # Parse course features for sidebar bullets
    access_feature = (
        f'{course.validity_days}-day access'
        if course.validity_days and course.validity_days > 0
        else 'Lifetime access'
    )
    _default_features = [access_feature, 'Mobile & desktop friendly', 'Certificate of completion', 'Learn at your own pace']
    try:
        _parsed = json.loads(course.course_features) if course.course_features else []
        course_features_list = _parsed if _parsed else _default_features
    except Exception:
        course_features_list = _default_features

    # Fetch student reviews for this course page
    student_reviews = StudentReview.query.filter_by(is_enabled=True).order_by(StudentReview.sort_order, StudentReview.id).all()

    razorpay_key = os.environ.get('RAZORPAY_KEY_ID', '')
    if not razorpay_key:
        payment_content = SiteContent.query.filter_by(content_key='payment_settings').first()
        if payment_content:
            payment_settings = json.loads(payment_content.content_data)
            db_key = payment_settings.get('razorpay_key_id', '')
            if db_key:
                razorpay_key = db_key
    
    curriculum_settings = _get_curriculum_settings()
    testimonials = [t for t in _get_testimonials_list() if t.get('is_visible', True)]

    is_logged_in = bool(clerk_user_id or get_course_user())

    # Resume learning: find the last-watched lesson for this user
    resume_lesson_id = None
    resume_label = 'Start Learning'
    if clerk_user_id and has_access:
        last = LessonProgress.get_last_lesson(clerk_user_id, course_id)
        if last:
            resume_lesson_id = last.lesson_id
            resume_label = 'Resume Learning' if not last.completed else 'Continue Learning'

    return render_template('course_detail.html', course=course_data, razorpay_key=razorpay_key,
                           curriculum_settings=curriculum_settings, testimonials=testimonials,
                           is_logged_in=is_logged_in, course_features=course_features_list,
                           student_reviews=student_reviews,
                           resume_lesson_id=resume_lesson_id,
                           resume_label=resume_label)

@app.route('/course/<int:course_id>/start')
def course_start(course_id):
    """Redirect to the first lesson or resume from last-watched lesson."""
    course = Course.query.get_or_404(course_id)
    if not course.is_active:
        abort(404)

    clerk_user_id = get_clerk_user_id()
    has_access = course.price == 0
    if not has_access:
        if clerk_user_id:
            has_access = UserCourseAccess.has_access(clerk_user_id, course_id)
        if not has_access:
            _cu = get_course_user()
            if _cu:
                has_access = _cu.has_course_access(course_id)
    if not has_access:
        flash('Please purchase this course to access lessons.', 'warning')
        return redirect(url_for('course_detail', course_id=course_id))

    # Build ordered list of all visible lessons
    all_lessons = []
    for mod in Module.query.filter_by(course_id=course_id).order_by(Module.sort_order).all():
        for les in Lesson.query.filter_by(module_id=mod.id).order_by(Lesson.sort_order).all():
            all_lessons.append(les)

    if not all_lessons:
        flash('No lessons available yet.', 'info')
        return redirect(url_for('course_detail', course_id=course_id))

    # Resume: for Clerk users, find the last-watched non-completed lesson
    if clerk_user_id:
        completed_ids = {
            r.lesson_id for r in LessonProgress.get_course_progress(clerk_user_id, course_id)
            if r.completed
        }
        last = LessonProgress.get_last_lesson(clerk_user_id, course_id)
        if last:
            if not last.completed:
                return redirect(url_for('lesson_view', course_id=course_id, lesson_id=last.lesson_id))
            # Last lesson was completed — find next incomplete lesson in order
            for les in all_lessons:
                if les.id not in completed_ids:
                    return redirect(url_for('lesson_view', course_id=course_id, lesson_id=les.id))
            # All lessons completed — go back to the last one
            return redirect(url_for('lesson_view', course_id=course_id, lesson_id=all_lessons[-1].id))

    return redirect(url_for('lesson_view', course_id=course_id, lesson_id=all_lessons[0].id))


@app.route('/course/<int:course_id>/lesson/<int:lesson_id>')
def lesson_view(course_id, lesson_id):
    """Lesson viewing page with embedded video"""
    course = Course.query.get_or_404(course_id)
    lesson = Lesson.query.get_or_404(lesson_id)
    
    if not course.is_active:
        abort(404)
    
    clerk_user_id = get_clerk_user_id()

    # Free courses (price = 0) are accessible to everyone without login
    if course.price == 0:
        has_access = True
    else:
        has_access = False
        if clerk_user_id:
            has_access = UserCourseAccess.has_access(clerk_user_id, course_id)
        if not has_access:
            _cu = get_course_user()
            if _cu:
                has_access = _cu.has_course_access(course_id)

        if not has_access:
            if not clerk_user_id and not get_course_user():
                flash('Please sign in to access this course.', 'warning')
                return redirect(url_for('user_login', next=request.url))
            flash('You need to purchase this course to access lessons.', 'warning')
            return redirect(url_for('course_detail', course_id=course_id))
    
    lesson_data = lesson.to_dict()
    # Removed YouTube embed URL conversion - now using custom video player with direct video files
    # lesson_data['embed_url'] = get_youtube_embed_url(lesson.video_url) if lesson.video_url else None
    
    module = Module.query.get(lesson.module_id)
    course_data = course.to_dict()
    
    current_lesson_index = None
    prev_lesson = None
    next_lesson = None
    
    all_lessons = []
    for mod in course.modules:
        for les in mod.lessons:
            all_lessons.append(les)
    
    for idx, les in enumerate(all_lessons):
        if les.id == lesson_id:
            current_lesson_index = idx
            if idx > 0:
                prev_lesson = all_lessons[idx - 1]
            if idx < len(all_lessons) - 1:
                next_lesson = all_lessons[idx + 1]
            break
    
    # Fetch saved progress for this lesson (resume seek position)
    progress_user_id = get_progress_user_id()
    lesson_progress = None
    completed_lesson_ids = set()
    overall_pct = 0
    if progress_user_id:
        prog = LessonProgress.query.filter_by(
            clerk_user_id=progress_user_id, lesson_id=lesson_id).first()
        if prog:
            lesson_progress = prog.to_dict()
        # Overall course progress for sidebar display
        records = LessonProgress.get_course_progress(progress_user_id, course_id)
        completed_lesson_ids = {r.lesson_id for r in records if r.completed}
        total_lessons = len(all_lessons)
        overall_pct = LessonProgress.course_overall_percent(progress_user_id, course_id, total_lessons)

    return render_template('lesson_view.html',
                         course=course_data,
                         module=module.to_dict(),
                         lesson=lesson_data,
                         prev_lesson=prev_lesson.to_dict() if prev_lesson else None,
                         next_lesson=next_lesson.to_dict() if next_lesson else None,
                         lesson_progress=lesson_progress,
                         completed_lesson_ids=completed_lesson_ids,
                         overall_pct=overall_pct,
                         progress_user_id=progress_user_id or '')

def _complete_course_payment(order_entity, payment_entity, establish_session=False):
    """Idempotently record a provider-confirmed course payment and grant access."""
    order_id = order_entity.get('id')
    payment_id = payment_entity.get('id')
    notes = order_entity.get('notes') or {}
    try:
        course_id = int(notes.get('course_id'))
    except (TypeError, ValueError):
        raise ValueError("The provider order is not linked to a course.")

    course = Course.query.get(course_id)
    if not course:
        raise ValueError("The course associated with this payment is unavailable.")

    try:
        order_amount = int(order_entity.get('amount'))
        payment_amount = int(payment_entity.get('amount'))
    except (TypeError, ValueError):
        raise ValueError("The provider returned an invalid payment amount.")
    try:
        noted_amount = int(notes['amount_paise']) if notes.get('amount_paise') else None
    except (TypeError, ValueError):
        raise ValueError("The provider order contains an invalid amount.")
    if (order_amount <= 0 or order_amount % 100 != 0
            or payment_amount != order_amount
            or (noted_amount is not None and noted_amount != order_amount)
            or order_entity.get('currency') != 'INR'
            or payment_entity.get('currency') != 'INR'
            or payment_entity.get('order_id') != order_id
            or payment_entity.get('status') != 'captured'):
        raise ValueError("The provider payment does not match the course order.")
    if not order_id or not payment_id:
        raise ValueError("The provider payment is missing its order identifiers.")

    buyer_email = (notes.get('buyer_email') or '').strip().lower()
    buyer_name = (notes.get('buyer_name') or '').strip()
    buyer_phone = (notes.get('buyer_phone') or '').strip()
    clerk_user_id = (notes.get('clerk_user_id') or '').strip() or None
    if not buyer_email or '@' not in buyer_email or not buyer_name:
        raise ValueError("The provider order is missing required buyer details.")

    payment_record = CoursePayment.query.filter_by(order_id=order_id).first()
    existing_payment = CoursePayment.query.filter_by(payment_id=payment_id).first()
    if existing_payment and existing_payment.order_id != order_id:
        raise ValueError("The provider payment is already associated with another order.")
    if payment_record:
        if (payment_record.course_id != course_id
                or payment_record.amount != order_amount
                or payment_record.buyer_email.lower() != buyer_email):
            raise ValueError("The provider order does not match its stored purchase.")
        if payment_record.payment_id and payment_record.payment_id != payment_id:
            raise ValueError("The provider order was already completed by another payment.")
    else:
        payment_record = CoursePayment(
            request_key='recovered:' + hashlib.sha256(order_id.encode('utf-8')).hexdigest(),
            order_id=order_id,
            course_id=course_id,
            clerk_user_id=clerk_user_id,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            buyer_phone=buyer_phone or None,
            amount=order_amount,
            currency='INR',
            status='pending',
        )
        db.session.add(payment_record)

    if existing_payment and existing_payment is not payment_record:
        raise ValueError("The provider payment is already associated with another purchase.")

    course_user = None
    if not clerk_user_id:
        raw_course_user_id = notes.get('course_user_id')
        if raw_course_user_id:
            try:
                course_user = db.session.get(CourseUser, int(raw_course_user_id))
            except (TypeError, ValueError):
                course_user = None
        if not course_user:
            course_user = CourseUser.get_by_identifier(buyer_email)
        if not course_user and buyer_phone:
            course_user = CourseUser.get_by_identifier(buyer_phone)
        if course_user and not course_user.email:
            course_user.email = buyer_email

    created_password = None
    account_created = False
    if not clerk_user_id and not course_user:
        created_password = CourseUser.generate_password()
        course_user = CourseUser(
            name=buyer_name,
            email=buyer_email,
            phone=buyer_phone or None,
            must_change_password=True,
        )
        course_user.set_password(created_password)
        db.session.add(course_user)
        db.session.flush()
        account_created = True

    payment_record.clerk_user_id = clerk_user_id
    payment_record.course_user_id = course_user.id if course_user else None
    payment_record.active_order_key = None
    payment_record.payment_id = payment_id
    payment_record.status = 'paid'
    payment_record.account_created = payment_record.account_created or account_created
    payment_record.paid_at = payment_record.paid_at or datetime.utcnow()
    payment_record.buyer_name = buyer_name
    payment_record.buyer_email = buyer_email
    payment_record.buyer_phone = buyer_phone or None

    access = UserCourseAccess.query.filter(
        db.or_(
            UserCourseAccess.order_id == order_id,
            UserCourseAccess.payment_id == payment_id,
        )
    ).first()
    if access and access.course_id != course_id:
        raise ValueError("The provider payment is already linked to a different course.")
    if access and access.payment_id and access.payment_id != payment_id:
        raise ValueError("The provider order was already completed by another payment.")

    if not access:
        if clerk_user_id:
            existing_access = UserCourseAccess.query.filter_by(
                clerk_user_id=clerk_user_id,
                course_id=course_id,
                access_revoked=False,
            ).first()
        else:
            identity_filters = [
                db.func.lower(UserCourseAccess.guest_email) == buyer_email,
            ]
            if buyer_phone:
                identity_filters.append(UserCourseAccess.guest_phone == buyer_phone)
            existing_access = UserCourseAccess.query.filter(
                UserCourseAccess.course_id == course_id,
                UserCourseAccess.access_revoked.is_(False),
                db.or_(*identity_filters),
            ).first()
        if not existing_access:
            expires_at = None
            if course.validity_days and course.validity_days > 0:
                expires_at = datetime.utcnow() + timedelta(days=course.validity_days)
            access = UserCourseAccess(
                clerk_user_id=clerk_user_id,
                course_id=course_id,
                payment_id=payment_id,
                order_id=order_id,
                payment_status='success',
                amount_paid=order_amount // 100,
                guest_name=buyer_name,
                guest_email=buyer_email,
                guest_phone=buyer_phone or None,
                account_created=account_created,
                access_revoked=False,
                expires_at=expires_at,
            )
            db.session.add(access)
    elif course_user:
        access.guest_name = buyer_name
        access.guest_email = buyer_email
        access.guest_phone = buyer_phone or None
        access.account_created = access.account_created or account_created

    db.session.commit()

    if (establish_session and course_user
            and (account_created or get_course_user_id() == course_user.id)):
        session['course_user_id'] = course_user.id

    confirmation_email_sent = bool(payment_record.confirmation_email_sent)
    credentials_email_sent = bool(payment_record.credentials_email_sent)
    try:
        from utils import send_course_purchase_confirmation, send_email_credentials

        if not confirmation_email_sent:
            confirmation_email_sent = bool(send_course_purchase_confirmation(
                email=buyer_email,
                name=buyer_name,
                course_title=course.title,
                amount_paid=order_amount // 100,
                my_courses_url=url_for('my_courses', _external=True),
                login_url=url_for('user_login', _external=True),
            ))
            if confirmation_email_sent:
                payment_record.confirmation_email_sent = True
                db.session.commit()

        if created_password:
            credentials_email_sent = bool(send_email_credentials(
                email=buyer_email,
                name=buyer_name,
                login_id=buyer_email,
                password=created_password,
                login_url=url_for('user_login', _external=True),
            ))
            if credentials_email_sent:
                payment_record.credentials_email_sent = True
                db.session.commit()
        if not confirmation_email_sent or (created_password and not credentials_email_sent):
            logging.error("Course payment recorded, but one or more purchase emails failed.")
    except Exception:
        db.session.rollback()
        logging.exception("Course payment email delivery failed after the purchase was committed.")

    return {
        'course_id': course.id,
        'course_title': course.title,
        'access_url': url_for('course_detail', course_id=course.id),
        'confirmation_email_sent': confirmation_email_sent,
        'credentials_email_sent': credentials_email_sent,
        'account_created': payment_record.account_created,
    }


@app.route('/course/<int:course_id>/purchase', methods=['POST'])
def purchase_course(course_id):
    """Create or reuse an idempotent Razorpay order for a course."""
    course = Course.query.get_or_404(course_id)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'Please check the purchase details and try again.'}), 400

    clerk_user_id = get_clerk_user_id()
    course_user = get_course_user()
    buyer_name = str(data.get('name') or '').strip()
    buyer_email = str(data.get('email') or '').strip().lower()
    buyer_phone = str(data.get('phone') or '').strip()
    if course_user and not clerk_user_id:
        buyer_name = course_user.name or buyer_name
        buyer_email = (course_user.email or buyer_email).lower()
        buyer_phone = course_user.phone or buyer_phone

    if (not buyer_name or len(buyer_name) > 200 or len(buyer_email) > 200
            or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', buyer_email)):
        return jsonify({'success': False, 'message': 'Please provide a valid name and email address.'}), 400
    if len(buyer_phone) > 20:
        return jsonify({'success': False, 'message': 'Please provide a valid phone number.'}), 400

    request_key = str(data.get('request_key') or '')
    if not re.fullmatch(r'[A-Za-z0-9._:-]{8,100}', request_key):
        return jsonify({'success': False, 'message': 'Please refresh the page and try again.'}), 400

    existing_user = course_user if not clerk_user_id else None
    if not existing_user:
        existing_user = CourseUser.get_by_identifier(buyer_email)
    if not existing_user and not clerk_user_id and buyer_phone:
        existing_user = CourseUser.get_by_identifier(buyer_phone)
    if existing_user and not course_user and not clerk_user_id:
        return jsonify({
            'success': False,
            'message': 'This contact belongs to an existing course account. Please sign in before purchasing.',
        }), 409
    if existing_user and not course_user and existing_user.email:
        buyer_email = existing_user.email.strip().lower()
        buyer_name = existing_user.name or buyer_name
        buyer_phone = existing_user.phone or buyer_phone

    if clerk_user_id and UserCourseAccess.has_access(clerk_user_id, course_id):
        return jsonify({'success': False, 'message': 'You already have access to this course.'}), 409
    if existing_user and existing_user.has_course_access(course_id):
        return jsonify({'success': False, 'message': 'You already have access to this course.'}), 409
    if UserCourseAccess.has_access_by_email(buyer_email, course_id):
        return jsonify({'success': False, 'message': 'This email already has access to this course. Please sign in.'}), 409

    amount = int(course.price) * 100
    stored_course_user_id = existing_user.id if existing_user and not clerk_user_id else None
    active_order_key = (
        f'clerk:{clerk_user_id}:{course_id}'
        if clerk_user_id
        else f'buyer:{buyer_email}:{course_id}'
    )
    active_order = CoursePayment.query.filter_by(active_order_key=active_order_key).first()
    if active_order:
        if active_order.order_id:
            return jsonify({
                'success': True,
                'order_id': active_order.order_id,
                'amount': amount,
                'course_id': course_id,
            })
        return jsonify({'success': False, 'message': 'Your payment order is still being prepared. Please try again shortly.'}), 409

    payment_record = CoursePayment.query.filter_by(request_key=request_key).first()
    if payment_record:
        if (payment_record.course_id != course_id
                or payment_record.amount != amount
                or payment_record.buyer_email.lower() != buyer_email
                or payment_record.clerk_user_id != clerk_user_id):
            return jsonify({'success': False, 'message': 'This purchase request has already been used.'}), 409
        if payment_record.order_id:
            return jsonify({
                'success': True,
                'order_id': payment_record.order_id,
                'amount': amount,
                'course_id': course_id,
            })
        if payment_record.status == 'creating':
            return jsonify({'success': False, 'message': 'Your payment order is still being prepared. Please try again shortly.'}), 409
        payment_record.status = 'creating'
        payment_record.active_order_key = active_order_key
    else:
        payment_record = CoursePayment(
            request_key=request_key,
            active_order_key=active_order_key,
            course_id=course_id,
            clerk_user_id=clerk_user_id,
            course_user_id=stored_course_user_id,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            buyer_phone=buyer_phone or None,
            amount=amount,
            currency='INR',
            status='creating',
        )
        db.session.add(payment_record)

    try:
        db.session.commit()
        client = get_razorpay_client()
        order = client.order.create(data={
            'amount': amount,
            'currency': 'INR',
            'receipt': f'crs_{course_id}_{uuid.uuid4().hex[:16]}',
            'payment_capture': 1,
            'notes': {
                'course_id': str(course_id),
                'course_title': course.title[:250],
                'amount_paise': str(amount),
                'buyer_name': buyer_name,
                'buyer_email': buyer_email,
                'buyer_phone': buyer_phone,
                'clerk_user_id': clerk_user_id or '',
                'course_user_id': str(stored_course_user_id or ''),
            },
        })
        payment_record.order_id = order['id']
        payment_record.status = 'pending'
        db.session.commit()
        logging.info("Razorpay course order created for course_id=%s", course_id)
        return jsonify({
            'success': True,
            'order_id': order['id'],
            'amount': amount,
            'course_id': course_id,
        })
    except Exception:
        db.session.rollback()
        try:
            failed_record = CoursePayment.query.filter_by(request_key=request_key).first()
            if failed_record and not failed_record.order_id:
                failed_record.status = 'failed'
                failed_record.active_order_key = None
                db.session.commit()
        except Exception:
            db.session.rollback()
            logging.exception("Could not update the failed course-order record.")
        logging.exception("Razorpay course order creation failed for course_id=%s", course_id)
        return jsonify({'success': False, 'message': 'We could not start your payment. Please try again.'}), 502


@app.route('/course/payment/verify', methods=['POST'])
def verify_course_payment():
    """Verify a captured Razorpay payment before granting course access."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'Payment could not be verified. Please contact support if charged.'}), 400

    payment_id = str(data.get('razorpay_payment_id') or '').strip()
    order_id = str(data.get('razorpay_order_id') or '').strip()
    signature = str(data.get('razorpay_signature') or '').strip()
    if not payment_id or not order_id or not signature:
        return jsonify({'success': False, 'message': 'Payment could not be verified. Please contact support if charged.'}), 400

    try:
        client = get_razorpay_client()
        client.utility.verify_payment_signature({
            'razorpay_order_id': order_id,
            'razorpay_payment_id': payment_id,
            'razorpay_signature': signature,
        })
        order_entity = client.order.fetch(order_id)
        payment_entity = client.payment.fetch(payment_id)
        purchase = _complete_course_payment(
            order_entity,
            payment_entity,
            establish_session=True,
        )
        session['verified_course_payment'] = purchase
        return jsonify({
            'success': True,
            'message': 'Payment confirmed. Your course access is ready.',
            'redirect_url': url_for('payment_success', type='course'),
            'confirmation_email_sent': purchase['confirmation_email_sent'],
            'credentials_email_sent': purchase['credentials_email_sent'],
        })
    except razorpay.errors.SignatureVerificationError:
        logging.warning("Razorpay course payment signature verification failed.")
        return jsonify({'success': False, 'message': 'Payment verification failed. Please contact support if charged.'}), 400
    except ValueError:
        db.session.rollback()
        logging.warning("Razorpay course payment did not match a valid captured course order.")
        return jsonify({'success': False, 'message': 'Payment is not confirmed yet. Please wait or contact support if charged.'}), 409
    except Exception:
        logging.exception("Razorpay course payment verification failed.")
        db.session.rollback()
        return jsonify({'success': False, 'message': 'We could not confirm the payment yet. Please contact support if charged.'}), 500


@app.route('/payment/success')
def payment_success():
    """Dedicated payment success page"""
    payment_type = request.args.get('type', '')
    purchase = session.get('verified_course_payment') if payment_type == 'course' else None
    if payment_type == 'course' and not purchase:
        return redirect(url_for('courses'))
    is_logged_in = bool(get_clerk_user_id() or get_course_user())
    access_url = purchase.get('access_url', '') if purchase else request.args.get('redirect', '')
    if purchase and not is_logged_in:
        access_url = url_for('user_login', next=url_for('my_courses'))
    return render_template('payment_success.html',
        payment_type=payment_type,
        message='Your payment is confirmed and access is available.' if purchase else request.args.get('message', ''),
        course_title=purchase.get('course_title', '') if purchase else request.args.get('course_title', ''),
        redirect_url=access_url,
        confirmation_email_sent=purchase.get('confirmation_email_sent', False) if purchase else False,
        credentials_email_sent=purchase.get('credentials_email_sent', False) if purchase else False,
        account_created=purchase.get('account_created', False) if purchase else False,
        is_logged_in=is_logged_in
    )

@app.route('/payment/failed')
def payment_failed():
    """Dedicated payment failed page"""
    return render_template('payment_failed.html',
        message=request.args.get('message', '')
    )

@app.route('/admin/whatsapp-settings', methods=['GET', 'POST'])
def admin_whatsapp_settings():
    """Manage WhatsApp + Email credential delivery settings"""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    import json

    wa_content = SiteContent.query.filter_by(content_key='whatsapp_settings').first()
    current_wa = json.loads(wa_content.content_data) if wa_content else {
        'enabled': False, 'phone_number_id': '', 'access_token': '', 'support_phone': ''
    }

    email_content = SiteContent.query.filter_by(content_key='email_settings').first()
    current_email = json.loads(email_content.content_data) if email_content else {
        'enabled': False, 'smtp_host': '', 'smtp_port': '587',
        'smtp_user': '', 'smtp_password': '', 'from_name': 'Kshitiz Jaiswal Courses', 'from_email': ''
    }

    if request.method == 'POST':
        action = request.form.get('action', 'whatsapp')

        if action == 'whatsapp':
            new_token = request.form.get('access_token', '').strip()
            updated_wa = {
                'enabled': request.form.get('enabled') == 'on',
                'phone_number_id': request.form.get('phone_number_id', '').strip(),
                'access_token': new_token if new_token else current_wa.get('access_token', ''),
                'support_phone': request.form.get('support_phone', '').strip(),
                'whatsapp_link': request.form.get('whatsapp_link', '').strip(),
            }
            if wa_content:
                wa_content.content_data = json.dumps(updated_wa)
            else:
                wa_content = SiteContent(content_key='whatsapp_settings', content_data=json.dumps(updated_wa))
                db.session.add(wa_content)
            db.session.commit()
            flash('WhatsApp settings updated!', 'success')
            current_wa = updated_wa

        elif action == 'email':
            new_smtp_pwd = request.form.get('smtp_password', '').strip()
            updated_email = {
                'enabled': request.form.get('email_enabled') == 'on',
                'smtp_host': request.form.get('smtp_host', '').strip(),
                'smtp_port': request.form.get('smtp_port', '587').strip(),
                'smtp_user': request.form.get('smtp_user', '').strip(),
                'smtp_password': new_smtp_pwd if new_smtp_pwd else current_email.get('smtp_password', ''),
                'from_name': request.form.get('from_name', 'Kshitiz Jaiswal Courses').strip(),
                'from_email': request.form.get('from_email', '').strip(),
            }
            if email_content:
                email_content.content_data = json.dumps(updated_email)
            else:
                email_content = SiteContent(content_key='email_settings', content_data=json.dumps(updated_email))
                db.session.add(email_content)
            db.session.commit()
            flash('Email settings updated!', 'success')
            current_email = updated_email

    course_user_count = CourseUser.query.count()
    return render_template('admin/whatsapp_settings.html',
                           settings=current_wa,
                           email_settings=current_email,
                           course_user_count=course_user_count)


@app.route('/support/payment/verify', methods=['POST'])
def verify_support_payment():
    """Verify Razorpay signature for support/donation payments"""
    try:
        data = request.get_json() or {}
        payment_id = data.get('razorpay_payment_id', '')
        order_id = data.get('razorpay_order_id', '')
        signature = data.get('razorpay_signature', '')

        if not all([payment_id, order_id, signature]):
            logging.warning(f"[RAZORPAY] verify_support_payment: missing fields — payment_id={bool(payment_id)}, order_id={bool(order_id)}, signature={bool(signature)}")
            return jsonify({'success': False, 'message': 'Missing payment details'}), 400

        logging.info(f"[RAZORPAY] verify_support_payment: order_id={order_id}, payment_id={payment_id}")

        client = get_razorpay_client()
        params_dict = {
            'razorpay_order_id': order_id,
            'razorpay_payment_id': payment_id,
            'razorpay_signature': signature
        }
        client.utility.verify_payment_signature(params_dict)
        logging.info(f"[RAZORPAY] Support payment signature verified OK: order_id={order_id}, payment_id={payment_id}")

        UserActivity.log_activity(
            activity_type='support_payment',
            resource_type='support',
            resource_id=None,
            request_obj=request
        )

        return jsonify({'success': True, 'message': 'Thank you for your support!'})

    except razorpay.errors.SignatureVerificationError:
        logging.warning(f"[RAZORPAY] Support payment signature MISMATCH: order_id={order_id}, payment_id={payment_id}")
        return jsonify({'success': False, 'message': 'Payment verification failed'}), 400
    except Exception as e:
        logging.error(f"[RAZORPAY] verify_support_payment FAILED: {type(e).__name__}: {e}", exc_info=True)
        return jsonify({'success': False, 'message': str(e)}), 500


# ─────────────────────────────────────────────────────────────────────────────
# AUTOPAY — Razorpay Subscriptions
# ─────────────────────────────────────────────────────────────────────────────

_PERIOD_MAP = {'week': 'weekly', 'month': 'monthly', 'year': 'yearly'}
_TOTAL_COUNT_MAP = {'week': 260, 'month': 120, 'year': 10}  # ~5yr / 10yr / 10yr


@app.route('/create_subscription', methods=['POST'])
def create_subscription():
    """Create a Razorpay recurring subscription (AutoPay) for a support tier."""
    try:
        data = request.get_json() or {}
        tier_id = data.get('tier_id')
        name = (data.get('name') or '').strip()
        email = (data.get('email') or '').strip()
        phone = (data.get('phone') or '').strip()

        tier = SubscriptionTier.query.get(tier_id)
        if not tier or not tier.is_active:
            return jsonify({'status': 'error', 'message': 'Invalid or inactive subscription tier'}), 400

        client = get_razorpay_client()
        rz_period = _PERIOD_MAP.get(tier.period, 'monthly')
        total_count = _TOTAL_COUNT_MAP.get(tier.period, 120)
        amount_paise = tier.price * 100

        # Create (or reuse) a Razorpay Plan for this tier
        if not tier.razorpay_plan_id:
            plan_payload = {
                'period': rz_period,
                'interval': 1,
                'item': {
                    'name': f'{tier.name} – {tier.period.capitalize()} AutoPay',
                    'amount': amount_paise,
                    'currency': 'INR',
                    'description': (tier.description or tier.name)[:255],
                },
                'notes': {'tier_id': str(tier.id)},
            }
            plan = client.plan.create(data=plan_payload)
            tier.razorpay_plan_id = plan['id']
            db.session.commit()
            logging.info(f"Created Razorpay plan {plan['id']} for tier {tier.id}")

        # Build subscription
        sub_payload = {
            'plan_id': tier.razorpay_plan_id,
            'total_count': total_count,
            'quantity': 1,
            'customer_notify': 1,
            'notes': {
                'tier_name': tier.name,
                'subscriber_name': name,
                'subscriber_email': email,
                'subscriber_phone': phone,
            },
        }
        subscription = client.subscription.create(data=sub_payload)

        # Persist a pending record so webhooks can update it later
        record = UserSubscription(
            name=name or None,
            email=email or None,
            phone=phone or None,
            tier_id=tier.id,
            tier_name=tier.name,
            razorpay_subscription_id=subscription['id'],
            status='created',
            amount_paise=amount_paise,
            total_count=total_count,
            paid_count=0,
        )
        db.session.add(record)
        db.session.commit()
        logging.info(f"Created UserSubscription {record.id} → Razorpay {subscription['id']}")

        return jsonify({
            'status': 'success',
            'subscription_id': subscription['id'],
            'tier_name': tier.name,
            'amount': amount_paise,
            'period': tier.period,
        })

    except Exception as e:
        logging.error(f"create_subscription error: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': str(e)}), 500


@app.route('/subscription/verify', methods=['POST'])
def verify_subscription_payment():
    """Verify Razorpay signature after the user completes AutoPay mandate setup."""
    try:
        data = request.get_json() or {}
        payment_id = data.get('razorpay_payment_id', '')
        subscription_id = data.get('razorpay_subscription_id', '')
        signature = data.get('razorpay_signature', '')

        if not all([payment_id, subscription_id, signature]):
            return jsonify({'success': False, 'message': 'Missing payment details'}), 400

        client = get_razorpay_client()

        # Verify HMAC signature (subscription flow uses payment_id + subscription_id)
        params = {
            'razorpay_payment_id': payment_id,
            'razorpay_subscription_id': subscription_id,
            'razorpay_signature': signature,
        }
        client.utility.verify_payment_signature(params)

        # Update our record
        sub = UserSubscription.query.filter_by(
            razorpay_subscription_id=subscription_id
        ).first()
        if sub:
            sub.razorpay_payment_id = payment_id
            sub.status = 'authenticated'
            sub.paid_count = max(sub.paid_count or 0, 1)
            sub.updated_at = datetime.utcnow()
            db.session.commit()
            logging.info(f"Subscription {subscription_id} authenticated (payment {payment_id})")

        UserActivity.log_activity(
            activity_type='autopay_subscription',
            resource_type='subscription',
            resource_id=None,
            request_obj=request
        )

        return jsonify({'success': True, 'message': 'AutoPay activated! Thank you for your recurring support.'})

    except razorpay.errors.SignatureVerificationError:
        logging.warning(f"Subscription verify: signature mismatch for {subscription_id}")
        return jsonify({'success': False, 'message': 'Payment verification failed'}), 400
    except Exception as e:
        logging.error(f"verify_subscription error: {e}", exc_info=True)
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/razorpay/webhook', methods=['POST'])
def razorpay_webhook():
    """
    Handle Razorpay webhook events for subscriptions and payments.
    Set RAZORPAY_WEBHOOK_SECRET in Replit Secrets to enable signature verification.
    """
    webhook_secret = os.environ.get('RAZORPAY_WEBHOOK_SECRET', '')
    raw_body = request.get_data(as_text=True)
    signature = request.headers.get('X-Razorpay-Signature', '')

    # Reject all webhook requests unless RAZORPAY_WEBHOOK_SECRET is configured
    if not webhook_secret:
        logging.error("Razorpay webhook: RAZORPAY_WEBHOOK_SECRET is not set — rejecting request to prevent unsigned payload acceptance")
        return jsonify({'error': 'Webhook secret not configured'}), 503

    if not signature:
        logging.warning("Razorpay webhook: missing signature header")
        return jsonify({'error': 'Missing signature'}), 400
    expected = hmac.new(
        webhook_secret.encode('utf-8'),
        raw_body.encode('utf-8'),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        logging.warning("Razorpay webhook: signature mismatch — rejected")
        return jsonify({'error': 'Invalid signature'}), 400

    try:
        payload = json.loads(raw_body)
        event = payload.get('event', '')
        logging.info(f"Razorpay webhook received: {event}")

        event_payload = payload.get('payload', {})

        if event == 'subscription.charged':
            # Recurring charge succeeded
            sub_entity = event_payload.get('subscription', {}).get('entity', {})
            pay_entity = event_payload.get('payment', {}).get('entity', {})
            sub_id = sub_entity.get('id', '')
            payment_id = pay_entity.get('id', '')
            paid_count = sub_entity.get('paid_count', 0)

            sub = UserSubscription.query.filter_by(razorpay_subscription_id=sub_id).first()
            if sub:
                sub.razorpay_payment_id = payment_id
                sub.status = 'active'
                sub.paid_count = paid_count or (sub.paid_count or 0) + 1
                sub.updated_at = datetime.utcnow()
                db.session.commit()
                logging.info(f"Subscription {sub_id}: charged (payment {payment_id}, count={sub.paid_count})")

        elif event == 'subscription.activated':
            sub_entity = event_payload.get('subscription', {}).get('entity', {})
            sub_id = sub_entity.get('id', '')
            sub = UserSubscription.query.filter_by(razorpay_subscription_id=sub_id).first()
            if sub:
                sub.status = 'active'
                sub.updated_at = datetime.utcnow()
                db.session.commit()
                logging.info(f"Subscription {sub_id}: activated")

        elif event == 'subscription.halted':
            sub_entity = event_payload.get('subscription', {}).get('entity', {})
            sub_id = sub_entity.get('id', '')
            sub = UserSubscription.query.filter_by(razorpay_subscription_id=sub_id).first()
            if sub:
                sub.status = 'halted'
                sub.updated_at = datetime.utcnow()
                db.session.commit()
                logging.warning(f"Subscription {sub_id}: halted (payment failure)")

        elif event == 'subscription.cancelled':
            sub_entity = event_payload.get('subscription', {}).get('entity', {})
            sub_id = sub_entity.get('id', '')
            sub = UserSubscription.query.filter_by(razorpay_subscription_id=sub_id).first()
            if sub:
                sub.status = 'cancelled'
                sub.updated_at = datetime.utcnow()
                db.session.commit()
                logging.info(f"Subscription {sub_id}: cancelled")

        elif event in ('subscription.completed', 'subscription.expired'):
            sub_entity = event_payload.get('subscription', {}).get('entity', {})
            sub_id = sub_entity.get('id', '')
            terminal_status = 'completed' if event == 'subscription.completed' else 'expired'
            sub = UserSubscription.query.filter_by(razorpay_subscription_id=sub_id).first()
            if sub:
                sub.status = terminal_status
                sub.updated_at = datetime.utcnow()
                db.session.commit()
                logging.info(f"Subscription {sub_id}: {terminal_status}")

        elif event == 'payment.captured':
            pay_entity = event_payload.get('payment', {}).get('entity', {})
            payment_id = pay_entity.get('id', '')
            order_id = pay_entity.get('order_id', '')
            if not payment_id or not order_id:
                return jsonify({'error': 'Invalid webhook event'}), 400

            client = get_razorpay_client()
            order_entity = client.order.fetch(order_id)
            order_notes = order_entity.get('notes') or {}
            if not order_notes.get('course_id'):
                logging.info("Captured Razorpay payment is not a course order.")
            else:
                payment_entity = client.payment.fetch(payment_id)
                _complete_course_payment(order_entity, payment_entity)
                logging.info("Captured course payment reconciled for order_id=%s", order_id)

        elif event == 'payment.failed':
            pay_entity = event_payload.get('payment', {}).get('entity', {})
            payment_id = pay_entity.get('id', '')
            order_id = pay_entity.get('order_id', '')
            method = pay_entity.get('method', '')
            error_code = pay_entity.get('error_code', '')
            error_desc = pay_entity.get('error_description', '')
            error_reason = pay_entity.get('error_reason', '')
            error_source = pay_entity.get('error_source', '')
            error_step = pay_entity.get('error_step', '')
            amount = pay_entity.get('amount', 0)
            logging.warning(
                f"[RAZORPAY] payment.failed: payment_id={payment_id}, order_id={order_id}, "
                f"method={method}, amount={amount} paise, "
                f"error_code={error_code}, error_desc={error_desc}, "
                f"error_reason={error_reason}, error_source={error_source}, error_step={error_step}"
            )
            # Update subscription if this is a subscription payment failure
            sub_id = pay_entity.get('subscription_id', '')
            if sub_id:
                sub = UserSubscription.query.filter_by(razorpay_subscription_id=sub_id).first()
                if sub and sub.status == 'active':
                    sub.status = 'pending'
                    sub.updated_at = datetime.utcnow()
                    db.session.commit()

        return jsonify({'status': 'ok'}), 200

    except Exception:
        db.session.rollback()
        logging.exception("Razorpay webhook processing failed.")
        return jsonify({'error': 'Webhook processing failed'}), 500


@app.route('/admin/subscriptions')
def admin_subscriptions():
    """View and manage AutoPay subscriptions."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    status_filter = request.args.get('status', '')
    q = UserSubscription.query.order_by(UserSubscription.created_at.desc())
    if status_filter:
        q = q.filter(UserSubscription.status == status_filter)

    subscriptions = q.all()

    # Summary counts
    counts = {}
    for s in ['created', 'authenticated', 'active', 'pending', 'halted', 'cancelled', 'completed', 'expired']:
        counts[s] = UserSubscription.query.filter_by(status=s).count()
    counts['total'] = UserSubscription.query.count()
    counts['active_revenue'] = sum(
        (sub.amount_paise or 0) // 100
        for sub in UserSubscription.query.filter_by(status='active').all()
    )

    return render_template(
        'admin/subscriptions.html',
        subscriptions=subscriptions,
        counts=counts,
        status_filter=status_filter,
    )


@app.route('/admin/subscription/<int:sub_id>/cancel', methods=['POST'])
def admin_cancel_subscription(sub_id):
    """Cancel a Razorpay subscription via admin panel."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    sub = UserSubscription.query.get_or_404(sub_id)

    if sub.status in ('cancelled', 'completed', 'expired'):
        flash(f'Subscription is already {sub.status}.', 'warning')
        return redirect(url_for('admin_subscriptions'))

    try:
        client = get_razorpay_client()
        client.subscription.cancel(sub.razorpay_subscription_id, {'cancel_at_cycle_end': 0})
        sub.status = 'cancelled'
        sub.updated_at = datetime.utcnow()
        db.session.commit()
        flash(f'Subscription {sub.razorpay_subscription_id} cancelled successfully.', 'success')
        logging.info(f"Admin cancelled subscription {sub.razorpay_subscription_id}")
    except Exception as e:
        logging.error(f"Admin cancel subscription error: {e}")
        flash(f'Failed to cancel: {e}', 'error')

    return redirect(url_for('admin_subscriptions'))



# ── SEO MANAGER ────────────────────────────────────────────────────────────────

@app.route('/admin/seo', methods=['GET', 'POST'])
def admin_seo():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    pages = [
        {'key': 'index',          'label': 'Home Page',              'url': '/'},
        {'key': 'reels_library',  'label': 'Beyond the Reels',       'url': '/reels'},
        {'key': 'polls_archive',  'label': 'Kshitiz Ki Rai (Polls)', 'url': '/polls'},
        {'key': 'courses',        'label': 'Courses',                'url': '/courses'},
        {'key': 'upcoming_shows', 'label': 'Upcoming Shows',         'url': '/upcoming-shows'},
        {'key': 'contact',        'label': 'Contact',                'url': '/contact'},
    ]

    if request.method == 'POST':
        for page in pages:
            key   = page['key']
            title = request.form.get(f'seo_{key}_title', '').strip()
            desc  = request.form.get(f'seo_{key}_description', '').strip()
            SiteConfig.set(f'seo_{key}_title', title)
            SiteConfig.set(f'seo_{key}_description', desc)

        og_image       = request.form.get('seo_og_image', '').strip()
        twitter_handle = request.form.get('seo_twitter_handle', '').strip()
        SiteConfig.set('seo_og_image', og_image)
        SiteConfig.set('seo_twitter_handle', twitter_handle)

        flash('SEO settings saved successfully!', 'success')
        return redirect(url_for('admin_seo'))

    seo_data = {}
    for page in pages:
        key = page['key']
        seo_data[f'seo_{key}_title']       = SiteConfig.get(f'seo_{key}_title', '')
        seo_data[f'seo_{key}_description'] = SiteConfig.get(f'seo_{key}_description', '')
    seo_data['seo_og_image']       = SiteConfig.get('seo_og_image', '')
    seo_data['seo_twitter_handle'] = SiteConfig.get('seo_twitter_handle', '')

    return render_template('admin/seo_manager.html', pages=pages, seo_data=seo_data, title='SEO Manager')


# ── TESTIMONIALS MANAGER ───────────────────────────────────────────────────────

def _save_testimonial_video(video_file):
    """Save an uploaded video file; return relative path or None."""
    if not video_file or not video_file.filename:
        return None
    ext = video_file.filename.rsplit('.', 1)[-1].lower() if '.' in video_file.filename else ''
    if ext not in {'mp4', 'webm', 'mov', 'avi'}:
        return None
    import time as _time
    fname = secure_filename(f"t_{int(_time.time())}_{video_file.filename}")
    upload_dir = os.path.join('static', 'uploads', 'testimonials')
    os.makedirs(upload_dir, exist_ok=True)
    video_file.save(os.path.join(upload_dir, fname))
    return f"uploads/testimonials/{fname}"

def _delete_testimonial_video(video_path):
    """Delete a testimonial video file from disk if it exists."""
    if not video_path:
        return
    full_path = os.path.join('static', video_path)
    try:
        if os.path.isfile(full_path):
            os.remove(full_path)
    except Exception:
        pass

def _get_testimonials_list():
    import json
    rec = SiteContent.query.filter_by(content_key='testimonials_list').first()
    try:
        return json.loads(rec.content_data) if rec else []
    except Exception:
        return []

def _save_testimonials_list(testimonials):
    import json
    rec = SiteContent.query.filter_by(content_key='testimonials_list').first()
    data = json.dumps(testimonials)
    if rec:
        rec.content_data = data
    else:
        db.session.add(SiteContent(content_key='testimonials_list', content_data=data))
    db.session.commit()

@app.route('/admin/testimonials')
def admin_testimonials():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    return render_template('admin/testimonials.html',
                           testimonials=_get_testimonials_list(),
                           title='Testimonials Manager')

@app.route('/admin/testimonial/add', methods=['GET', 'POST'])
def admin_add_testimonial():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    from forms import TestimonialForm
    form = TestimonialForm()
    if form.validate_on_submit():
        video_path = _save_testimonial_video(request.files.get('video_file')) or ''
        testimonials = _get_testimonials_list()
        testimonials.append({
            'name':       form.name.data.strip(),
            'role':       form.role.data.strip(),
            'text':       (form.text.data or '').strip(),
            'video_url':  (form.video_url.data or '').strip(),
            'video_path': video_path,
            'rating':     int(form.rating.data),
            'is_visible': form.is_visible.data == '1',
            'sort_order': form.sort_order.data or 0,
        })
        testimonials.sort(key=lambda x: x.get('sort_order', 0))
        _save_testimonials_list(testimonials)
        flash(f'Testimonial by "{form.name.data}" added!', 'success')
        return redirect(url_for('admin_testimonials'))
    return render_template('admin/testimonial_form.html', form=form, title='Add Testimonial', current_video=None)

@app.route('/admin/testimonial/<int:idx>/edit', methods=['GET', 'POST'])
def admin_edit_testimonial(idx):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    from forms import TestimonialForm
    testimonials = _get_testimonials_list()
    if idx >= len(testimonials):
        flash('Testimonial not found.', 'error')
        return redirect(url_for('admin_testimonials'))
    t = testimonials[idx]
    form = TestimonialForm()
    if form.validate_on_submit():
        current_video_path = t.get('video_path', '')
        if request.form.get('remove_video') == '1' and current_video_path:
            _delete_testimonial_video(current_video_path)
            current_video_path = ''
        new_video = _save_testimonial_video(request.files.get('video_file'))
        if new_video:
            _delete_testimonial_video(current_video_path)
            current_video_path = new_video
        testimonials[idx] = {
            'name':       form.name.data.strip(),
            'role':       form.role.data.strip(),
            'text':       (form.text.data or '').strip(),
            'video_url':  (form.video_url.data or '').strip(),
            'video_path': current_video_path,
            'rating':     int(form.rating.data),
            'is_visible': form.is_visible.data == '1',
            'sort_order': form.sort_order.data or 0,
        }
        _save_testimonials_list(testimonials)
        flash('Testimonial updated!', 'success')
        return redirect(url_for('admin_testimonials'))
    if not form.is_submitted():
        form.name.data       = t.get('name', '')
        form.role.data       = t.get('role', '')
        form.text.data       = t.get('text', '')
        form.video_url.data  = t.get('video_url', '')
        form.rating.data     = str(t.get('rating', 5))
        form.is_visible.data = '1' if t.get('is_visible', True) else '0'
        form.sort_order.data = t.get('sort_order', 0)
    return render_template('admin/testimonial_form.html', form=form, title='Edit Testimonial',
                           idx=idx, current_video=t.get('video_path', ''))

@app.route('/admin/testimonial/<int:idx>/delete', methods=['POST'])
def admin_delete_testimonial(idx):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    testimonials = _get_testimonials_list()
    if idx < len(testimonials):
        name = testimonials[idx].get('name', 'Testimonial')
        _delete_testimonial_video(testimonials[idx].get('video_path', ''))
        del testimonials[idx]
        _save_testimonials_list(testimonials)
        flash(f'Testimonial by "{name}" deleted.', 'success')
    else:
        flash('Testimonial not found.', 'error')
    return redirect(url_for('admin_testimonials'))

# ── STUDENT REVIEWS MANAGER ─────────────────────────────────────────────────

@app.route('/admin/student-reviews')
def admin_student_reviews():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    reviews = StudentReview.query.order_by(StudentReview.sort_order, StudentReview.id).all()
    return render_template('admin/student_reviews.html', reviews=reviews, title='Student Reviews')

@app.route('/admin/student-review/add', methods=['GET', 'POST'])
def admin_add_student_review():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        if not name:
            flash('Reviewer name is required.', 'error')
            return redirect(url_for('admin_add_student_review'))

        review_type = request.form.get('review_type', 'text')
        review = StudentReview(
            name=name,
            location=request.form.get('location', '').strip(),
            rating=int(request.form.get('rating', 5)),
            review_text=request.form.get('review_text', '').strip() if review_type == 'text' else '',
            review_type=review_type,
            is_enabled=request.form.get('is_enabled') == '1',
            sort_order=int(request.form.get('sort_order', 0) or 0),
        )

        # Profile image
        if 'profile_image' in request.files and request.files['profile_image'].filename:
            review.profile_image = save_uploaded_file(request.files['profile_image'], 'reviews') or review.profile_image

        # Video upload
        if review_type == 'video' and 'video_file' in request.files and request.files['video_file'].filename:
            vpath, tpath, err = save_video_file(request.files['video_file'], 'reviews')
            if err:
                flash(f'Video error: {err}', 'error')
                return redirect(url_for('admin_add_student_review'))
            review.video_path = vpath
            review.video_thumbnail = tpath

        # Custom video thumbnail (overrides auto-generated one if provided)
        if 'video_thumbnail_file' in request.files and request.files['video_thumbnail_file'].filename:
            custom_thumb = save_uploaded_file(request.files['video_thumbnail_file'], 'reviews')
            if custom_thumb:
                review.video_thumbnail = custom_thumb

        db.session.add(review)
        db.session.commit()
        flash(f'Review by "{name}" added!', 'success')
        return redirect(url_for('admin_student_reviews'))

    count = StudentReview.query.count()
    return render_template('admin/student_review_form.html', review=None, title='Add Student Review', next_order=count)

@app.route('/admin/student-review/<int:review_id>/edit', methods=['GET', 'POST'])
def admin_edit_student_review(review_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    review = StudentReview.query.get_or_404(review_id)
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        if not name:
            flash('Reviewer name is required.', 'error')
            return redirect(url_for('admin_edit_student_review', review_id=review_id))

        review_type = request.form.get('review_type', 'text')
        review.name = name
        review.location = request.form.get('location', '').strip()
        review.rating = int(request.form.get('rating', 5))
        review.review_type = review_type
        review.review_text = request.form.get('review_text', '').strip() if review_type == 'text' else ''
        review.is_enabled = request.form.get('is_enabled') == '1'
        review.sort_order = int(request.form.get('sort_order', 0) or 0)

        # Profile image
        if 'profile_image' in request.files and request.files['profile_image'].filename:
            review.profile_image = save_uploaded_file(request.files['profile_image'], 'reviews') or review.profile_image

        # Video upload (only replace if new file provided)
        if review_type == 'video' and 'video_file' in request.files and request.files['video_file'].filename:
            vpath, tpath, err = save_video_file(request.files['video_file'], 'reviews')
            if err:
                flash(f'Video error: {err}', 'error')
                return redirect(url_for('admin_edit_student_review', review_id=review_id))
            review.video_path = vpath
            review.video_thumbnail = tpath
        elif review_type == 'text':
            review.video_path = None
            review.video_thumbnail = None

        # Custom video thumbnail (overrides auto-generated one if provided)
        if review_type == 'video' and 'video_thumbnail_file' in request.files and request.files['video_thumbnail_file'].filename:
            custom_thumb = save_uploaded_file(request.files['video_thumbnail_file'], 'reviews')
            if custom_thumb:
                review.video_thumbnail = custom_thumb

        db.session.commit()
        flash(f'Review by "{name}" updated!', 'success')
        return redirect(url_for('admin_student_reviews'))

    return render_template('admin/student_review_form.html', review=review, title='Edit Student Review')

@app.route('/admin/student-review/<int:review_id>/delete', methods=['POST'])
def admin_delete_student_review(review_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    review = StudentReview.query.get_or_404(review_id)
    name = review.name
    db.session.delete(review)
    db.session.commit()
    flash(f'Review by "{name}" deleted.', 'success')
    return redirect(url_for('admin_student_reviews'))

@app.route('/admin/student-review/<int:review_id>/toggle', methods=['POST'])
def admin_toggle_student_review(review_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    review = StudentReview.query.get_or_404(review_id)
    review.is_enabled = not review.is_enabled
    db.session.commit()
    state = 'enabled' if review.is_enabled else 'disabled'
    flash(f'Review by "{review.name}" {state}.', 'success')
    return redirect(url_for('admin_student_reviews'))

@app.route('/admin/student-reviews/reorder', methods=['POST'])
def admin_reorder_student_reviews():
    if 'admin_logged_in' not in session:
        return ('', 401)
    order = request.json or []
    for pos, rid in enumerate(order):
        r = StudentReview.query.get(rid)
        if r:
            r.sort_order = pos
    db.session.commit()
    return ('', 204)

# ── END STUDENT REVIEWS ──────────────────────────────────────────────────────

@app.route('/admin/testimonial/<int:idx>/toggle', methods=['POST'])
def admin_toggle_testimonial(idx):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    testimonials = _get_testimonials_list()
    if idx < len(testimonials):
        testimonials[idx]['is_visible'] = not testimonials[idx].get('is_visible', True)
        _save_testimonials_list(testimonials)
        status = 'visible' if testimonials[idx]['is_visible'] else 'hidden'
        flash(f'Testimonial is now {status}.', 'success')
    return redirect(url_for('admin_testimonials'))


# ── SECTION VISIBILITY: JSON item-toggle endpoints ─────────────────────────────

@app.route('/admin/sv/toggle/tier/<int:tier_id>', methods=['POST'])
def sv_toggle_tier(tier_id):
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    tier = SubscriptionTier.query.get_or_404(tier_id)
    tier.is_active = not tier.is_active
    db.session.commit()
    return jsonify({'id': tier_id, 'is_active': tier.is_active})

@app.route('/admin/sv/toggle/testimonial/<int:idx>', methods=['POST'])
def sv_toggle_testimonial(idx):
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    testimonials = _get_testimonials_list()
    if idx >= len(testimonials):
        return jsonify({'error': 'Not found'}), 404
    testimonials[idx]['is_visible'] = not testimonials[idx].get('is_visible', True)
    _save_testimonials_list(testimonials)
    return jsonify({'idx': idx, 'is_visible': testimonials[idx]['is_visible']})

@app.route('/admin/sv/toggle/course/<int:course_id>', methods=['POST'])
def sv_toggle_course(course_id):
    if 'admin_logged_in' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    course = Course.query.get_or_404(course_id)
    course.is_active = not course.is_active
    db.session.commit()
    return jsonify({'id': course_id, 'is_active': course.is_active})

# ── ANNOUNCEMENT BANNER ────────────────────────────────────────────────────────

@app.route('/admin/announcement', methods=['GET', 'POST'])
def admin_announcement():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    from forms import AnnouncementForm
    form = AnnouncementForm()
    if form.validate_on_submit():
        SiteConfig.set('announcement_active',   form.is_active.data)
        SiteConfig.set('announcement_text',     form.text.data.strip())
        SiteConfig.set('announcement_link_url', form.link_url.data.strip() if form.link_url.data else '')
        SiteConfig.set('announcement_link_text', form.link_text.data.strip() or 'Learn More')
        SiteConfig.set('announcement_style',    form.style.data)
        status = 'activated and saved' if form.is_active.data == '1' else 'saved (inactive)'
        flash(f'Announcement banner {status}!', 'success')
        return redirect(url_for('admin_announcement'))
    if not form.is_submitted():
        form.is_active.data  = SiteConfig.get('announcement_active', '0')
        form.text.data       = SiteConfig.get('announcement_text', '')
        form.link_url.data   = SiteConfig.get('announcement_link_url', '')
        form.link_text.data  = SiteConfig.get('announcement_link_text', 'Learn More')
        form.style.data      = SiteConfig.get('announcement_style', 'info')
    return render_template('admin/announcement.html', form=form, title='Announcement Banner')


# ── ADMIN ACCOUNT SETTINGS ─────────────────────────────────────────────────────

@app.route('/admin/account', methods=['GET', 'POST'])
def admin_account():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    from forms import AdminAccountForm
    from werkzeug.security import check_password_hash, generate_password_hash
    form = AdminAccountForm()

    stored_username = SiteConfig.get('admin_username_override') or os.environ.get('ADMIN_USERNAME', 'admin')

    if form.validate_on_submit():
        # Verify current password against whichever credential store is active
        stored_hash = SiteConfig.get('admin_password_hash')
        if stored_hash:
            try:
                valid = check_password_hash(stored_hash, form.current_password.data)
            except Exception:
                valid = False
        else:
            env_pw = os.environ.get('ADMIN_PASSWORD')
            valid = bool(env_pw) and form.current_password.data == env_pw

        if not valid:
            flash('Current password is incorrect.', 'error')
            return render_template('admin/account_settings.html', form=form,
                                   title='Account Settings', current_username=stored_username)

        # Validate password confirmation
        if form.new_password.data and form.new_password.data != form.confirm_password.data:
            flash('New passwords do not match.', 'error')
            return render_template('admin/account_settings.html', form=form,
                                   title='Account Settings', current_username=stored_username,
                                   login_log=list(_login_log))

        # Password strength: min 8 chars
        if form.new_password.data and len(form.new_password.data) < 8:
            flash('New password must be at least 8 characters long.', 'error')
            return render_template('admin/account_settings.html', form=form,
                                   title='Account Settings', current_username=stored_username,
                                   login_log=list(_login_log))

        SiteConfig.set('admin_username_override', form.new_username.data.strip())
        if form.new_password.data:
            SiteConfig.set('admin_password_hash', generate_password_hash(form.new_password.data))
            flash('Username and password updated successfully! Use your new credentials next time you log in.', 'success')
        else:
            flash('Username updated. Password unchanged.', 'success')
        return redirect(url_for('admin_account'))

    if not form.is_submitted():
        form.new_username.data = stored_username

    return render_template('admin/account_settings.html', form=form,
                           title='Account Settings', current_username=stored_username,
                           login_log=list(_login_log))


# ─── Course Purchases Admin ─────────────────────────────────────────────────

@app.route('/admin/course-purchases')
def admin_course_purchases():
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    from sqlalchemy import func as _func

    search      = request.args.get('search', '').strip()
    course_filter = request.args.get('course', '').strip()
    status_filter = request.args.get('status', '').strip()

    query = UserCourseAccess.query.join(Course)

    if search:
        like = f'%{search}%'
        query = query.filter(db.or_(
            UserCourseAccess.guest_name.ilike(like),
            UserCourseAccess.guest_email.ilike(like),
            UserCourseAccess.guest_phone.ilike(like),
            UserCourseAccess.payment_id.ilike(like),
            UserCourseAccess.order_id.ilike(like),
        ))

    if course_filter:
        query = query.filter(UserCourseAccess.course_id == course_filter)

    if status_filter == 'revoked':
        query = query.filter(UserCourseAccess.access_revoked == True)
    elif status_filter == 'active':
        query = query.filter(UserCourseAccess.access_revoked == False)
    elif status_filter == 'manual':
        query = query.filter(UserCourseAccess.payment_status == 'manual')

    purchases = query.order_by(UserCourseAccess.granted_at.desc()).all()

    all_courses = Course.query.filter_by(is_active=True).order_by(Course.title).all()

    total_revenue = db.session.query(
        _func.sum(UserCourseAccess.amount_paid)
    ).filter(UserCourseAccess.access_revoked == False).scalar() or 0

    counts = {
        'total':   UserCourseAccess.query.count(),
        'active':  UserCourseAccess.query.filter_by(access_revoked=False).count(),
        'revoked': UserCourseAccess.query.filter_by(access_revoked=True).count(),
        'manual':  UserCourseAccess.query.filter_by(payment_status='manual').count(),
        'accounts_created': UserCourseAccess.query.filter_by(account_created=True).count(),
    }

    from datetime import datetime as _dt_now
    return render_template(
        'admin/course_purchases.html',
        purchases=purchases,
        all_courses=all_courses,
        counts=counts,
        total_revenue=total_revenue,
        search=search,
        course_filter=course_filter,
        status_filter=status_filter,
        now=_dt_now.utcnow(),
    )


@app.route('/admin/course-purchases/reconcile', methods=['POST'])
def admin_reconcile_course_purchase():
    """Recover a captured Razorpay course payment without creating another charge."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    order_id = request.form.get('order_id', '').strip()
    if not order_id or len(order_id) > 200 or not re.fullmatch(r'[A-Za-z0-9_-]+', order_id):
        flash('Enter a valid Razorpay order ID.', 'error')
        return redirect(url_for('admin_course_purchases'))

    try:
        client = get_razorpay_client()
        order_entity = client.order.fetch(order_id)
        if not (order_entity.get('notes') or {}).get('course_id'):
            flash('That order is not linked to a course purchase.', 'error')
            return redirect(url_for('admin_course_purchases'))

        payments = client.order.payments(order_id)
        items = payments.get('items', []) if isinstance(payments, dict) else []
        captured = [item for item in items if item.get('status') == 'captured']
        if len(captured) != 1:
            flash('No single captured payment was found. No access changes were made.', 'warning')
            return redirect(url_for('admin_course_purchases'))

        payment_entity = client.payment.fetch(captured[0].get('id'))
        purchase = _complete_course_payment(order_entity, payment_entity)
        emails_sent = (
            purchase['confirmation_email_sent']
            and (not purchase['account_created'] or purchase['credentials_email_sent'])
        )
        if emails_sent:
            flash('Captured payment verified. Course access is active and required emails were sent.', 'success')
        else:
            flash('Captured payment verified and course access is active, but one or more emails could not be sent.', 'warning')
    except Exception:
        db.session.rollback()
        logging.exception("Admin course-payment reconciliation failed.")
        flash('The payment could not be verified. No new charge was made; check the order ID and try again.', 'error')

    return redirect(url_for('admin_course_purchases'))


@app.route('/admin/course-purchase/<int:purchase_id>/revoke', methods=['POST'])
def admin_revoke_course_access(purchase_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    access = UserCourseAccess.query.get_or_404(purchase_id)
    access.access_revoked = True
    db.session.commit()
    flash(f'Access revoked for {access.guest_name or access.guest_email}.', 'warning')
    return redirect(url_for('admin_course_purchases',
                            search=request.args.get('search',''),
                            course=request.args.get('course',''),
                            status=request.args.get('status','')))


@app.route('/admin/course-purchase/<int:purchase_id>/restore', methods=['POST'])
def admin_restore_course_access(purchase_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    access = UserCourseAccess.query.get_or_404(purchase_id)
    access.access_revoked = False
    db.session.commit()
    flash(f'Access restored for {access.guest_name or access.guest_email}.', 'success')
    return redirect(url_for('admin_course_purchases',
                            search=request.args.get('search',''),
                            course=request.args.get('course',''),
                            status=request.args.get('status','')))


@app.route('/admin/course-purchase/<int:purchase_id>/set-expiry', methods=['POST'])
def admin_set_course_expiry(purchase_id):
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))
    access = UserCourseAccess.query.get_or_404(purchase_id)
    expires_val = request.form.get('expires_at', '').strip()
    if expires_val:
        try:
            from datetime import datetime as _dt
            access.expires_at = _dt.strptime(expires_val, '%Y-%m-%d')
            flash(f'Access expiry set to {expires_val} for {access.guest_name or access.guest_email or "user"}.', 'success')
        except ValueError:
            flash('Invalid date format.', 'error')
    else:
        access.expires_at = None
        flash(f'Expiry removed — lifetime access granted to {access.guest_name or access.guest_email or "user"}.', 'success')
    db.session.commit()
    return redirect(url_for('admin_course_purchases',
                            search=request.args.get('search',''),
                            course=request.args.get('course',''),
                            status=request.args.get('status','')))


@app.route('/admin/course-purchase/<int:purchase_id>/resend-email', methods=['POST'])
def admin_resend_course_email(purchase_id):
    """Manually resend purchase confirmation email to a buyer."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    access = UserCourseAccess.query.get_or_404(purchase_id)
    to_email = access.guest_email
    if not to_email:
        flash('No email address on record for this buyer — cannot send email.', 'error')
        return redirect(url_for('admin_course_purchases'))

    try:
        from utils import send_course_purchase_confirmation
        ok = send_course_purchase_confirmation(
            email=to_email,
            name=access.guest_name or 'Student',
            course_title=access.course.title,
            amount_paid=access.amount_paid,
            my_courses_url=url_for('my_courses', _external=True),
            login_url=url_for('user_login', _external=True),
        )
        if ok:
            flash(f'Confirmation email sent to {to_email}.', 'success')
        else:
            flash(f'Email failed — check SMTP settings in admin panel.', 'error')
    except Exception as e:
        logging.error(f'admin_resend_course_email error: {e}')
        flash(f'Email error: {e}', 'error')

    return redirect(url_for('admin_course_purchases',
                            search=request.args.get('search',''),
                            course=request.args.get('course',''),
                            status=request.args.get('status','')))


# ── Admin: Legal Pages Editor ─────────────────────────────────────────────────
@app.route('/admin/legal-pages', methods=['GET', 'POST'])
def admin_legal_pages():
    """Admin editor for all legal pages."""
    if 'admin_logged_in' not in session:
        return redirect(url_for('admin_login'))

    import json as _json

    LEGAL_PAGES = [
        {
            'key': 'privacy_policy',
            'label': 'Privacy Policy',
            'icon': 'fas fa-shield-alt',
            'route': 'privacy_policy',
            'default_title': 'Privacy Policy',
            'default_subtitle': 'Your privacy is important to us.',
        },
        {
            'key': 'terms_of_service',
            'label': 'Terms of Service',
            'icon': 'fas fa-file-contract',
            'route': 'terms_of_service',
            'default_title': 'Terms & Conditions',
            'default_subtitle': 'Please read these terms carefully.',
        },
        {
            'key': 'disclaimer',
            'label': 'Disclaimer',
            'icon': 'fas fa-exclamation-triangle',
            'route': 'disclaimer',
            'default_title': 'Disclaimer',
            'default_subtitle': 'Important information about this website.',
        },
        {
            'key': 'cookies_policy',
            'label': 'Cookies Policy',
            'icon': 'fas fa-cookie-bite',
            'route': 'cookies_policy',
            'default_title': 'Cookies Policy',
            'default_subtitle': 'How we use cookies on this platform.',
        },
        {
            'key': 'refund_policy',
            'label': 'Refund Policy',
            'icon': 'fas fa-undo',
            'route': 'refund_policy',
            'default_title': 'Refund & Cancellation Policy',
            'default_subtitle': 'Understanding our refund and cancellation process.',
        },
    ]

    if request.method == 'POST':
        page_key = request.form.get('page_key', '').strip()
        valid_keys = [p['key'] for p in LEGAL_PAGES]
        if page_key not in valid_keys:
            flash('Invalid page key.', 'error')
            return redirect(url_for('admin_legal_pages'))

        data = {
            'title':        request.form.get('title', '').strip(),
            'subtitle':     request.form.get('subtitle', '').strip(),
            'last_updated': request.form.get('last_updated', '').strip(),
            'content':      request.form.get('content', '').strip(),
        }
        content_key = f'legal_{page_key}'
        try:
            rec = SiteContent.query.filter_by(content_key=content_key).first()
            if rec:
                rec.content_data = _json.dumps(data)
                rec.updated_at = datetime.utcnow()
            else:
                rec = SiteContent(content_key=content_key, content_data=_json.dumps(data))
                db.session.add(rec)
            db.session.commit()
            flash(f'Legal page saved successfully!', 'success')
        except Exception as _e:
            db.session.rollback()
            logging.error(f'admin_legal_pages save error: {_e}')
            flash(f'Save failed: {_e}', 'error')

        return redirect(url_for('admin_legal_pages') + f'?tab={page_key}')

    # GET — load all pages from DB
    pages_data = {}
    for page in LEGAL_PAGES:
        rec = SiteContent.query.filter_by(content_key=f'legal_{page["key"]}').first()
        if rec:
            try:
                pages_data[page['key']] = _json.loads(rec.content_data)
            except Exception:
                pages_data[page['key']] = {}
        else:
            pages_data[page['key']] = {}

    active_tab = request.args.get('tab', 'privacy_policy')
    if active_tab not in [p['key'] for p in LEGAL_PAGES]:
        active_tab = 'privacy_policy'

    return render_template(
        'admin/legal_pages.html',
        pages=LEGAL_PAGES,
        pages_data=pages_data,
        active_tab=active_tab,
    )
