import json
import os
import re
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash
from app import db

# Database Models
class Reel(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    thumbnail = db.Column(db.String(500))
    video_url = db.Column(db.String(500))
    video_type = db.Column(db.String(20), default='auto')  # 'youtube', 'instagram', 'auto'
    card_layout = db.Column(db.String(20), default='standard')  # 'standard', 'portrait', 'landscape'
    sort_order = db.Column(db.Integer, default=0)
    is_visible = db.Column(db.Boolean, default=True)
    behind_thought = db.Column(db.Text)
    sources = db.Column(db.Text)  # JSON string of sources list
    extra_context = db.Column(db.Text)
    category_tag = db.Column(db.String(50))  # trending, new, must_watch, fan_favourite, exclusive, behind_scenes
    topic_tag = db.Column(db.String(100))  # Topic for grouping/playlist (e.g., "Vote Chori Issue")
    view_count = db.Column(db.Integer, default=0)  # For popularity tracking
    is_featured = db.Column(db.Boolean, default=False)  # For homepage featured reels
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    video_file_path = db.Column(db.String(500))  # Path for directly uploaded video files
    youtube_url = db.Column(db.String(500))       # "Watch on YouTube" link
    instagram_reel_url = db.Column(db.String(500)) # "Watch on Instagram" link

    def _auto_thumbnail(self):
        """Return a YouTube thumbnail URL computed from video_url (always, as a fallback source)."""
        url = self.video_url or ''
        if not url:
            return ''
        import re as _re
        yt_patterns = [
            r'(?:https?://)?(?:www\.)?youtube\.com/shorts/([A-Za-z0-9_-]+)',
            r'(?:https?://)?(?:www\.)?youtube\.com/watch\?v=([A-Za-z0-9_-]+)',
            r'(?:https?://)?youtu\.be/([A-Za-z0-9_-]+)',
            r'(?:https?://)?(?:www\.)?youtube\.com/embed/([A-Za-z0-9_-]+)',
        ]
        for pat in yt_patterns:
            m = _re.search(pat, url)
            if m:
                vid = m.group(1).split('?')[0]
                return f'https://img.youtube.com/vi/{vid}/hqdefault.jpg'
        return ''

    def to_dict(self):
        return {
            'id': self.id,
            'title': self.title,
            'thumbnail': self.thumbnail or '',
            'auto_thumbnail': self._auto_thumbnail(),
            'video_url': self.video_url or '',
            'video_file_path': self.video_file_path or '',
            'video_type': self.video_type or 'auto',
            'card_layout': self.card_layout or 'standard',
            'sort_order': self.sort_order or 0,
            'is_visible': self.is_visible if self.is_visible is not None else True,
            'behind_thought': self.behind_thought or '',
            'sources': json.loads(self.sources) if self.sources else [],
            'extra_context': self.extra_context or '',
            'category_tag': self.category_tag or '',
            'topic_tag': self.topic_tag or '',
            'view_count': self.view_count or 0,
            'is_featured': self.is_featured or False,
            'created_at': self.created_at.isoformat() if self.created_at else '',
            'youtube_url': self.youtube_url or '',
            'instagram_reel_url': self.instagram_reel_url or '',
        }

class Opinion(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    position = db.Column(db.Text)
    description = db.Column(db.Text)
    poll_question = db.Column(db.String(500))
    poll_options = db.Column(db.Text)  # JSON string of options list
    votes = db.Column(db.Text)  # JSON string of votes list
    topic_tag = db.Column(db.String(100))  # Topic tag for grouping/playlist
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'title': self.title,
            'position': self.position or '',
            'description': self.description or '',
            'poll_question': self.poll_question or '',
            'poll_options': json.loads(self.poll_options) if self.poll_options else [],
            'votes': json.loads(self.votes) if self.votes else [],
            'topic_tag': self.topic_tag or ''
        }

class Subscriber(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(20))
    place = db.Column(db.String(100))
    age = db.Column(db.String(20))
    subscribed_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'email': self.email,
            'phone': self.phone or '',
            'place': self.place or '',
            'age': self.age or '',
            'subscribed_at': self.subscribed_at.strftime('%Y-%m-%d %H:%M:%S') if self.subscribed_at else ''
        }

class SiteContent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    content_key = db.Column(db.String(50), unique=True, nullable=False)
    content_data = db.Column(db.Text)  # JSON string
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)

class SubscriptionTier(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    price = db.Column(db.Integer, nullable=False)  # Price in rupees
    period = db.Column(db.String(20), default='week')  # week, month, year
    description = db.Column(db.Text)
    icon = db.Column(db.String(50), default='fas fa-heart')  # Font Awesome icon class
    benefits = db.Column(db.Text)  # JSON string of benefits array
    is_popular = db.Column(db.Boolean, default=False)
    is_active = db.Column(db.Boolean, default=True)
    sort_order = db.Column(db.Integer, default=0)
    razorpay_plan_id = db.Column(db.String(100))  # Cached Razorpay Plan ID for autopay
    payment_link = db.Column(db.Text)             # Direct Razorpay auto-pay link
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'price': self.price,
            'period': self.period,
            'description': self.description or '',
            'icon': self.icon or 'fas fa-heart',
            'benefits': json.loads(self.benefits) if self.benefits else [],
            'is_popular': self.is_popular,
            'is_active': self.is_active,
            'sort_order': self.sort_order,
            'razorpay_plan_id': self.razorpay_plan_id or '',
            'payment_link': self.payment_link or ''
        }


class UserSubscription(db.Model):
    """Tracks Razorpay autopay subscriptions created by supporters."""
    __tablename__ = 'user_subscription'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200))
    email = db.Column(db.String(200))
    phone = db.Column(db.String(20))
    tier_id = db.Column(db.Integer, db.ForeignKey('subscription_tier.id', ondelete='SET NULL'), nullable=True)
    tier_name = db.Column(db.String(100))  # denormalised snapshot
    razorpay_subscription_id = db.Column(db.String(100), unique=True, nullable=False)
    razorpay_payment_id = db.Column(db.String(100))  # last successful payment
    status = db.Column(db.String(30), default='created')
    # Razorpay statuses: created | authenticated | active | pending | halted | cancelled | completed | expired
    amount_paise = db.Column(db.Integer)  # price in paise at time of subscription
    paid_count = db.Column(db.Integer, default=0)
    total_count = db.Column(db.Integer, default=120)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tier = db.relationship('SubscriptionTier', foreign_keys=[tier_id], lazy='joined')

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name or '',
            'email': self.email or '',
            'phone': self.phone or '',
            'tier_name': self.tier_name or '',
            'razorpay_subscription_id': self.razorpay_subscription_id,
            'razorpay_payment_id': self.razorpay_payment_id or '',
            'status': self.status,
            'amount_paise': self.amount_paise or 0,
            'amount_rupees': (self.amount_paise or 0) // 100,
            'paid_count': self.paid_count or 0,
            'total_count': self.total_count or 0,
            'created_at': self.created_at.strftime('%d %b %Y, %I:%M %p') if self.created_at else '',
            'updated_at': self.updated_at.strftime('%d %b %Y, %I:%M %p') if self.updated_at else '',
        }

class ColumnVisibility(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    table_name = db.Column(db.String(100), unique=True, nullable=False)
    hidden_columns = db.Column(db.Text)  # JSON string of hidden column names
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    @staticmethod
    def get_hidden_columns(table_name):
        """Get list of hidden columns for a table"""
        from utils import normalize_table_name, get_legacy_table_name_mapping
        # Normalize table name to handle legacy plural names
        normalized_table = normalize_table_name(table_name)
        
        # Try normalized name first
        visibility = ColumnVisibility.query.filter_by(table_name=normalized_table).first()
        
        # If not found, try to find a legacy plural name that maps to this table
        if not visibility:
            legacy_mapping = get_legacy_table_name_mapping()
            # Reverse lookup: find the plural name that maps to our normalized table
            for legacy_name, actual_name in legacy_mapping.items():
                if actual_name == normalized_table:
                    visibility = ColumnVisibility.query.filter_by(table_name=legacy_name).first()
                    if visibility:
                        break
        
        if visibility and visibility.hidden_columns:
            return json.loads(visibility.hidden_columns)
        return []
    
    @staticmethod
    def is_column_visible(table_name, column_name):
        """Check if a column should be visible"""
        from utils import normalize_table_name
        # Normalize table name to handle legacy plural names
        normalized_table = normalize_table_name(table_name)
        hidden_columns = ColumnVisibility.get_hidden_columns(normalized_table)
        return column_name not in hidden_columns
    
    @staticmethod
    def set_hidden_columns(table_name, columns):
        """Set hidden columns for a table"""
        from utils import normalize_table_name, get_legacy_table_name_mapping
        # Normalize table name to handle legacy plural names
        normalized_table = normalize_table_name(table_name)
        
        # Try to find existing record with normalized name first
        visibility = ColumnVisibility.query.filter_by(table_name=normalized_table).first()
        
        # If not found, check for legacy name and migrate it
        if not visibility:
            legacy_mapping = get_legacy_table_name_mapping()
            # Reverse lookup: find the plural name that maps to our normalized table
            for legacy_name, actual_name in legacy_mapping.items():
                if actual_name == normalized_table:
                    legacy_visibility = ColumnVisibility.query.filter_by(table_name=legacy_name).first()
                    if legacy_visibility:
                        # Migrate: update the legacy record to use the normalized name
                        legacy_visibility.table_name = normalized_table
                        visibility = legacy_visibility
                        break
        
        if visibility:
            visibility.hidden_columns = json.dumps(columns)
            visibility.updated_at = datetime.utcnow()
        else:
            visibility = ColumnVisibility(
                table_name=normalized_table,
                hidden_columns=json.dumps(columns)
            )
            db.session.add(visibility)
        db.session.commit()
    
    @staticmethod
    def get_all_table_settings():
        """Get all table column visibility settings"""
        settings = {}
        all_visibility = ColumnVisibility.query.all()
        for vis in all_visibility:
            settings[vis.table_name] = json.loads(vis.hidden_columns) if vis.hidden_columns else []
        return settings

class DataManager:
    """Simple JSON-based data management"""
    
    @staticmethod
    def load_json(filename):
        """Load data from JSON file"""
        try:
            with open(filename, 'r', encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except json.JSONDecodeError:
            return {}
    
    @staticmethod
    def save_json(filename, data):
        """Save data to JSON file"""
        os.makedirs(os.path.dirname(filename), exist_ok=True)
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    
    @staticmethod
    def get_content():
        """Get website content from database with error handling"""
        try:
            # Get reels from database
            reels = [reel.to_dict() for reel in Reel.query.all()]
            
            # Get opinions from database
            opinions = [opinion.to_dict() for opinion in Opinion.query.all()]
            
            # Get hero content
            hero_content = SiteContent.query.filter_by(content_key='hero').first()
            if hero_content:
                hero = json.loads(hero_content.content_data)
            else:
                hero = {
                    "name": "Kshitiz Jaiswal",
                    "tagline": "Unfiltered Commentator. The content here is selective, but the truth is never biased.",
                    "banner_url": "uploads/hero/banner.jpg",
                    "desktop_url": "uploads/hero/banner.jpg",
                    "mobile_url": "uploads/hero/banner.jpg"
                }
                # Save default hero content
                hero_record = SiteContent(content_key='hero', content_data=json.dumps(hero))
                db.session.add(hero_record)
                db.session.commit()
            
            # Get other content sections
            shows_content = SiteContent.query.filter_by(content_key='upcoming_shows').first()
            if shows_content:
                upcoming_shows = json.loads(shows_content.content_data)
            else:
                upcoming_shows = [
                    {
                        "title": "Weekly Truth Bombs",
                        "description": "Unfiltered takes on current events",
                        "image": "https://pixabay.com/get/g51d3a9b60f5b304d6d9a2109588df26fa955fdad29b549ed6f2d44cdb714ef5b54d4b04df2f46da1bd05dede83422e909ae5403a8c87771e7130a78714c2e5df_1280.jpg",
                        "coming_soon": True
                    }
                ]
                shows_record = SiteContent(content_key='upcoming_shows', content_data=json.dumps(upcoming_shows))
                db.session.add(shows_record)
                db.session.commit()
            
            resources_content = SiteContent.query.filter_by(content_key='resources').first()
            if resources_content:
                resources = json.loads(resources_content.content_data)
            else:
                resources = [
                    {
                        "title": "Critical Thinking Course",
                        "description": "Learn to think independently",
                        "image": "https://pixabay.com/get/g1607648249e3d2cc886480cc481c2224cb52f7fd6b06e51d63e7c2ee7d304d71973191ec7388dc286501651899d7fd130bc378c50e5ab80727d452f099c3f672_1280.jpg",
                        "link": "#",
                        "price": "₹999"
                    }
                ]
                resources_record = SiteContent(content_key='resources', content_data=json.dumps(resources))
                db.session.add(resources_record)
                db.session.commit()
            
            # If no content exists, create default reels and opinions
            if not reels and not opinions:
                DataManager._create_default_content()
                reels = [reel.to_dict() for reel in Reel.query.all()]
                opinions = [opinion.to_dict() for opinion in Opinion.query.all()]
            
            return {
                "hero": hero,
                "reels": reels,
                "opinions": opinions,
                "upcoming_shows": upcoming_shows,
                "resources": resources
            }
        except Exception as e:
            # Roll back the broken transaction so subsequent queries in this
            # request can still run against a clean session.
            try:
                db.session.rollback()
            except Exception:
                pass
            import logging
            logging.error(f"Database error in get_content: {e}")
            return {
                "hero": {
                    "name": "Kshitiz Jaiswal",
                    "tagline": "Unfiltered Commentator. The content here is selective, but the truth is never biased.",
                    "banner_url": "uploads/hero/banner.jpg",
                    "desktop_url": "uploads/hero/banner.jpg",
                    "mobile_url": "uploads/hero/banner.jpg"
                },
                "reels": [],
                "opinions": [],
                "upcoming_shows": [],
                "resources": []
            }
    
    @staticmethod
    def save_content(content):
        """Save website content to database (legacy method for backward compatibility)"""
        # This method is kept for backward compatibility but data is now in database
        pass
    
    @staticmethod
    def _create_default_content():
        """Create default reels and opinions"""
        # Create default reels
        reel1 = Reel(
            title="Truth Behind Politics",
            thumbnail="https://pixabay.com/get/g416b51f98122f2039f5011acd9ab0634dad0d9388d5e5136fdbb12b908571c7f30ddd4b7caec430021aa833d16610f9a40b70e217d2491c5babdacc30b1bf885_1280.jpg",
            video_url="",
            behind_thought="The real story behind what you see on screen",
            sources=json.dumps(["Source 1", "Source 2"]),
            extra_context="Additional context about this topic"
        )
        
        reel2 = Reel(
            title="Social Media Reality",
            thumbnail="https://pixabay.com/get/g744ad2f390fdc8ef676303ed990164beb2f42bd75e30c9376504557dd369681741e6caa14455f04e04495e627f9d70c4d63f6650267b54b0d1361e3783a94813_1280.jpg",
            video_url="",
            behind_thought="What happens behind the viral content",
            sources=json.dumps(["Research 1", "Study 2"]),
            extra_context="The deeper implications"
        )
        
        # Create default opinion
        opinion1 = Opinion(
            title="Climate Change Policy",
            position="Strong action needed now",
            description="My stance on environmental policies",
            poll_question="Do you support immediate climate action?",
            poll_options=json.dumps(["Yes, absolutely", "Gradual approach", "Not a priority"]),
            votes=json.dumps([0, 0, 0])
        )
        
        db.session.add_all([reel1, reel2, opinion1])
        db.session.commit()
    
    @staticmethod
    def add_subscriber(name, email, place, age, phone=''):
        """Add newsletter subscriber to database"""
        subscriber = Subscriber(
            name=name,
            email=email,
            phone=phone or '',
            place=place,
            age=age
        )
        db.session.add(subscriber)
        db.session.commit()
        return True
    
    @staticmethod
    def get_page_content():
        """Get page content from database with defaults"""
        # Default content to return if database fails
        default_content = {
            'reels_section_title': 'Beyond The Reel',
            'reels_section_subtitle': '"Reel to sirf ek hissa tha, kahani bahut badi hai."',
            'support_section_title': 'Friends of Kshitiz — Support Now',
            'support_section_subtitle': 'Aapki marzi, aapka support. Jitna chaho, utna.',
            'custom_support_button_text': 'Custom Supporter — Aapki marzi, aapka support. Jitna chaho, utna.',
            'custom_support_subtitle': 'Aapki marzi, aapka support. Jitna chaho, utna.',
            'support_stats_count': 127,
            'support_stats_amount': 2340
        }
        
        try:
            page_content_record = SiteContent.query.filter_by(content_key='page_content').first()
            
            if page_content_record:
                return json.loads(page_content_record.content_data)
            else:
                # Try to save default content to database
                try:
                    page_content_record = SiteContent(content_key='page_content', content_data=json.dumps(default_content))
                    db.session.add(page_content_record)
                    db.session.commit()
                except:
                    pass  # If save fails, just return defaults
                return default_content
        except:
            # If database fails, return defaults
            return default_content
    
    @staticmethod
    def save_page_content(content_dict):
        """Save page content to database"""
        try:
            page_content_record = SiteContent.query.filter_by(content_key='page_content').first()
            
            if page_content_record:
                page_content_record.content_data = json.dumps(content_dict)
                page_content_record.updated_at = datetime.utcnow()
            else:
                page_content_record = SiteContent(content_key='page_content', content_data=json.dumps(content_dict))
                db.session.add(page_content_record)
            
            db.session.commit()
        except Exception as e:
            raise Exception(f"Failed to save page content: {str(e)}")
    
    @staticmethod
    def vote_poll(opinion_id, option_index):
        """Record poll vote in database"""
        opinion = Opinion.query.get(opinion_id)
        if opinion:
            votes = json.loads(opinion.votes) if opinion.votes else []
            if 0 <= option_index < len(votes):
                votes[option_index] += 1
                opinion.votes = json.dumps(votes)
                db.session.commit()
                return True
        return False

class StudentReview(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    location = db.Column(db.String(100))
    rating = db.Column(db.Integer, default=5)
    review_text = db.Column(db.Text)
    profile_image = db.Column(db.String(500))
    review_type = db.Column(db.String(10), default='text')  # 'text' or 'video'
    video_path = db.Column(db.String(500))
    video_thumbnail = db.Column(db.String(500))
    is_enabled = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'location': self.location or '',
            'rating': self.rating or 5,
            'review_text': self.review_text or '',
            'profile_image': self.profile_image or '',
            'review_type': self.review_type or 'text',
            'video_path': self.video_path or '',
            'video_thumbnail': self.video_thumbnail or '',
            'is_enabled': self.is_enabled,
            'sort_order': self.sort_order,
        }


class Course(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    thumbnail = db.Column(db.String(500))
    preview_video_url = db.Column(db.String(500))
    preview_title = db.Column(db.String(300))
    preview_subtitle = db.Column(db.Text)
    course_features = db.Column(db.Text)  # JSON array of feature strings
    price = db.Column(db.Integer, nullable=False)  # Price in rupees (actual/discounted)
    original_price = db.Column(db.Integer, nullable=True)  # MRP / strikethrough price; None = no discount shown
    is_active = db.Column(db.Boolean, default=True)
    sort_order = db.Column(db.Integer, default=0)
    validity_days = db.Column(db.Integer, nullable=True)  # None = lifetime; >0 = days of access after purchase
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    modules = db.relationship('Module', backref='course', lazy=True, cascade='all, delete-orphan', order_by='Module.sort_order')
    
    def to_dict(self):
        return {
            'id': self.id,
            'title': self.title,
            'description': self.description or '',
            'thumbnail': self.thumbnail or '',
            'preview_video_url': self.preview_video_url or '',
            'price': self.price,
            'validity_days': self.validity_days,
            'is_active': self.is_active,
            'sort_order': self.sort_order,
            'modules': [module.to_dict() for module in self.modules]
        }

class Module(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('course.id'), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    sort_order = db.Column(db.Integer, default=0)
    is_visible = db.Column(db.Boolean, default=True, nullable=False)
    status = db.Column(db.String(20), default='published', nullable=False)  # 'draft' or 'published'
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    lessons = db.relationship('Lesson', backref='module', lazy=True, cascade='all, delete-orphan', order_by='Lesson.sort_order')
    
    def to_dict(self):
        return {
            'id': self.id,
            'course_id': self.course_id,
            'title': self.title,
            'description': self.description or '',
            'sort_order': self.sort_order,
            'is_visible': self.is_visible if self.is_visible is not None else True,
            'status': self.status or 'published',
            'lessons': [lesson.to_dict() for lesson in self.lessons]
        }

class Lesson(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    module_id = db.Column(db.Integer, db.ForeignKey('module.id'), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    video_url = db.Column(db.String(500))  # YouTube unlisted/private URL
    notes = db.Column(db.Text)  # Lesson notes/resources
    duration = db.Column(db.String(20))  # e.g., "15:30"
    sort_order = db.Column(db.Integer, default=0)
    is_visible = db.Column(db.Boolean, default=True, nullable=False)
    status = db.Column(db.String(20), default='published', nullable=False)  # 'draft' or 'published'
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    def to_dict(self):
        return {
            'id': self.id,
            'module_id': self.module_id,
            'title': self.title,
            'description': self.description or '',
            'video_url': self.video_url or '',
            'notes': self.notes or '',
            'duration': self.duration or '',
            'sort_order': self.sort_order,
            'is_visible': self.is_visible if self.is_visible is not None else True,
            'status': self.status or 'published',
        }

class UserCourseAccess(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    clerk_user_id = db.Column(db.String(100), nullable=True)
    course_id = db.Column(db.Integer, db.ForeignKey('course.id'), nullable=False)
    payment_id = db.Column(db.String(200))       # Razorpay payment ID
    order_id   = db.Column(db.String(200))       # Razorpay order ID
    payment_status = db.Column(db.String(50), default='success')  # success / manual / pending / failed
    amount_paid = db.Column(db.Integer)          # Amount paid in rupees
    granted_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime)
    # Guest purchase fields
    guest_name  = db.Column(db.String(200))
    guest_email = db.Column(db.String(200))
    guest_phone = db.Column(db.String(20))
    # Post-purchase tracking
    account_created  = db.Column(db.Boolean, default=False)  # Was a CourseUser auto-created?
    access_revoked   = db.Column(db.Boolean, default=False)  # Admin revoked access?

    course = db.relationship('Course', backref='user_accesses')

    def to_dict(self):
        return {
            'id': self.id,
            'clerk_user_id': self.clerk_user_id or '',
            'course_id': self.course_id,
            'payment_id': self.payment_id or '',
            'order_id': self.order_id or '',
            'payment_status': self.payment_status or 'success',
            'amount_paid': self.amount_paid,
            'granted_at': self.granted_at.isoformat() if self.granted_at else '',
            'expires_at': self.expires_at.isoformat() if self.expires_at else None,
            'guest_name': self.guest_name or '',
            'guest_email': self.guest_email or '',
            'guest_phone': self.guest_phone or '',
            'account_created': self.account_created or False,
            'access_revoked': self.access_revoked or False,
        }
    
    @staticmethod
    def has_access(clerk_user_id, course_id):
        """Check if a logged-in user has access to a course"""
        if not clerk_user_id:
            return False
        access = UserCourseAccess.query.filter_by(
            clerk_user_id=clerk_user_id,
            course_id=course_id
        ).first()
        if access and not access.access_revoked:
            if access.expires_at is None or access.expires_at > datetime.utcnow():
                return True
        return False

    @staticmethod
    def has_access_by_email(email, course_id):
        """Check if a guest (by email) has access to a course"""
        if not email:
            return False
        access = UserCourseAccess.query.filter(
            db.func.lower(UserCourseAccess.guest_email) == email.strip().lower(),
            UserCourseAccess.course_id == course_id,
        ).first()
        if access and not access.access_revoked:
            if access.expires_at is None or access.expires_at > datetime.utcnow():
                return True
        return False

    @staticmethod
    def get_user_courses(clerk_user_id):
        """Get all courses a user has access to"""
        if not clerk_user_id:
            return []
        accesses = UserCourseAccess.query.filter_by(clerk_user_id=clerk_user_id).all()
        valid_accesses = []
        for access in accesses:
            if not access.access_revoked and (access.expires_at is None or access.expires_at > datetime.utcnow()):
                valid_accesses.append(access)
        return valid_accesses

class CourseUser(db.Model):
    """Users auto-created on course purchase — login by email or phone"""
    __tablename__ = 'course_user'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    email = db.Column(db.String(200), unique=True, nullable=True)
    phone = db.Column(db.String(20), unique=True, nullable=True)
    password_hash = db.Column(db.String(256), nullable=False)
    must_change_password = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @staticmethod
    def generate_password(name=None, phone=None):
        """Generate a cryptographically secure random password."""
        import secrets as _sec
        import string as _str
        alphabet = _str.ascii_letters + _str.digits + '!@#$'
        while True:
            pwd = ''.join(_sec.choice(alphabet) for _ in range(10))
            if (any(c.isupper() for c in pwd) and
                    any(c.islower() for c in pwd) and
                    any(c.isdigit() for c in pwd)):
                return pwd

    @staticmethod
    def generate_username(email):
        """Derive a clean username from the part before @ in the email."""
        base = (email or '').split('@')[0]
        base = re.sub(r'[^a-zA-Z0-9._]', '', base).lower()
        return base or 'user'

    @staticmethod
    def get_by_identifier(identifier):
        """Find user by email or phone (flexible match)"""
        if not identifier:
            return None
        identifier = identifier.strip()
        user = CourseUser.query.filter(
            db.func.lower(CourseUser.email) == identifier.lower()
        ).first()
        if not user:
            digits = re.sub(r'[^0-9]', '', identifier)
            if digits:
                all_users = CourseUser.query.filter(CourseUser.phone.isnot(None)).all()
                for u in all_users:
                    u_digits = re.sub(r'[^0-9]', '', u.phone or '')
                    if u_digits and (u_digits == digits or u_digits[-10:] == digits[-10:]):
                        user = u
                        break
        return user

    def get_course_accesses(self):
        """Get all valid course accesses by email or phone"""
        accesses = []
        seen_ids = set()
        if self.email:
            for access in UserCourseAccess.query.filter_by(guest_email=self.email).all():
                if access.id not in seen_ids:
                    accesses.append(access)
                    seen_ids.add(access.id)
        if self.phone:
            for access in UserCourseAccess.query.filter_by(guest_phone=self.phone).all():
                if access.id not in seen_ids:
                    accesses.append(access)
                    seen_ids.add(access.id)
        return [a for a in accesses if a.expires_at is None or a.expires_at > datetime.utcnow()]

    def has_course_access(self, course_id):
        return any(a.course_id == course_id for a in self.get_course_accesses())

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'email': self.email or '',
            'phone': self.phone or '',
            'must_change_password': self.must_change_password,
            'created_at': self.created_at.isoformat() if self.created_at else ''
        }


class CoursePayment(db.Model):
    """Idempotency and recovery ledger for Razorpay course purchases."""
    __tablename__ = 'course_payment'

    id = db.Column(db.Integer, primary_key=True)
    request_key = db.Column(db.String(100), unique=True, nullable=False)
    active_order_key = db.Column(db.String(300), unique=True)
    order_id = db.Column(db.String(200), unique=True)
    payment_id = db.Column(db.String(200), unique=True)
    course_id = db.Column(db.Integer, db.ForeignKey('course.id'), nullable=False)
    clerk_user_id = db.Column(db.String(100))
    course_user_id = db.Column(db.Integer, db.ForeignKey('course_user.id'))
    buyer_name = db.Column(db.String(200), nullable=False)
    buyer_email = db.Column(db.String(200), nullable=False)
    buyer_phone = db.Column(db.String(20))
    amount = db.Column(db.Integer, nullable=False)
    currency = db.Column(db.String(3), nullable=False, default='INR')
    status = db.Column(db.String(30), nullable=False, default='creating')
    account_created = db.Column(db.Boolean, nullable=False, default=False)
    confirmation_email_sent = db.Column(db.Boolean, nullable=False, default=False)
    credentials_email_sent = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    paid_at = db.Column(db.DateTime)

    course = db.relationship('Course')
    course_user = db.relationship('CourseUser')


class SiteConfig(db.Model):
    """Key-value store for site-wide configuration flags"""
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Text)

    @staticmethod
    def get(key, default=None):
        try:
            config = SiteConfig.query.filter_by(key=key).first()
            return config.value if config else default
        except Exception:
            return default

    @staticmethod
    def set(key, value):
        try:
            config = SiteConfig.query.filter_by(key=key).first()
            if config:
                config.value = str(value)
            else:
                config = SiteConfig(key=key, value=str(value))
                db.session.add(config)
            db.session.commit()
        except Exception:
            db.session.rollback()


class AdminUser:
    """Simple admin authentication"""
    
    @staticmethod
    def verify_admin(username, password):
        """Verify admin credentials — checks SiteConfig overrides first, then env vars."""
        from werkzeug.security import check_password_hash
        try:
            stored_username = SiteConfig.get('admin_username_override')
            stored_hash     = SiteConfig.get('admin_password_hash')
        except Exception:
            stored_username = None
            stored_hash     = None

        actual_username = stored_username or os.environ.get('ADMIN_USERNAME', 'admin')
        if username != actual_username:
            return False

        if stored_hash:
            try:
                return check_password_hash(stored_hash, password)
            except Exception:
                pass

        # Fall back to ADMIN_PASSWORD env var only — no hardcoded default
        actual_password = os.environ.get('ADMIN_PASSWORD')
        if not actual_password:
            return False
        return password == actual_password
    
    @staticmethod
    def get_subscription_tiers():
        """Get all active subscription tiers"""
        return [tier.to_dict() for tier in SubscriptionTier.query.filter_by(is_active=True).order_by(SubscriptionTier.sort_order, SubscriptionTier.price).all()]
    
    @staticmethod
    def create_default_tiers():
        """Create default subscription tiers if none exist"""
        if SubscriptionTier.query.count() == 0:
            # Create default tiers based on current hardcoded values
            tier1 = SubscriptionTier(
                name="Chai Buddy",
                price=10,
                period="week",
                description="Support with a weekly chai and keep the conversations flowing",
                icon="fas fa-coffee",
                benefits=json.dumps(["Weekly newsletter access", "Community member status"]),
                is_popular=False,
                sort_order=1
            )
            
            tier2 = SubscriptionTier(
                name="True Friend",
                price=20,
                period="week",
                description="Show genuine support and be part of the inner circle",
                icon="fas fa-heart",
                benefits=json.dumps(["Everything in Chai Buddy", "Early access to content", "Behind-the-scenes updates"]),
                is_popular=True,
                sort_order=2
            )
            
            tier3 = SubscriptionTier(
                name="Super Supporter",
                price=50,
                period="week",
                description="Maximum support for the cause of unfiltered truth",
                icon="fas fa-star",
                benefits=json.dumps(["Everything in True Friend", "Monthly video calls", "Special mention in content"]),
                is_popular=False,
                sort_order=3
            )
            
            db.session.add_all([tier1, tier2, tier3])
            db.session.commit()
            return True
        return False

class SocialLink(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    platform = db.Column(db.String(50), nullable=False)
    url = db.Column(db.String(500))
    icon_class = db.Column(db.String(100))
    is_active = db.Column(db.Boolean, default=True)
    sort_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    def to_dict(self):
        return {
            'id': self.id,
            'platform': self.platform,
            'url': self.url or '#',
            'icon_class': self.icon_class or 'fab fa-link',
            'is_active': self.is_active,
            'sort_order': self.sort_order
        }
    
    @staticmethod
    def get_active_links():
        """Get all active social links ordered by sort_order"""
        return SocialLink.query.filter_by(is_active=True).order_by(SocialLink.sort_order).all()
    
    # Master list of all supported platforms (order, icon, brand colour)
    DEFAULT_PLATFORMS = [
        ('YouTube',     'fab fa-youtube',    '#FF0000', 1),
        ('Instagram',   'fab fa-instagram',  '#E1306C', 2),
        ('X (Twitter)', 'fab fa-x-twitter',  '#000000', 3),
        ('Facebook',    'fab fa-facebook',   '#1877F2', 4),
        ('LinkedIn',    'fab fa-linkedin',   '#0A66C2', 5),
        ('TikTok',      'fab fa-tiktok',     '#010101', 6),
        ('WhatsApp',    'fab fa-whatsapp',   '#25D366', 7),
        ('Telegram',    'fab fa-telegram',   '#0088CC', 8),
    ]

    @staticmethod
    def create_default_links():
        """Create all default social media links if the table is empty."""
        if SocialLink.query.count() == 0:
            links = [
                SocialLink(
                    platform=name, url='', icon_class=icon,
                    is_active=False, sort_order=order
                )
                for name, icon, _color, order in SocialLink.DEFAULT_PLATFORMS
            ]
            db.session.add_all(links)
            db.session.commit()
            return True
        return False

    @staticmethod
    def seed_missing_platforms():
        """Add any default platforms that don't yet exist in the DB."""
        existing = {lnk.platform.lower() for lnk in SocialLink.query.all()}
        added = False
        for name, icon, _color, order in SocialLink.DEFAULT_PLATFORMS:
            if name.lower() not in existing:
                db.session.add(SocialLink(
                    platform=name, url='', icon_class=icon,
                    is_active=False, sort_order=order
                ))
                added = True
        if added:
            db.session.commit()
        return added

class UserActivity(db.Model):
    """Track user activity and data usage across the website"""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.String(100))  # Clerk user ID or session ID for anonymous users
    user_email = db.Column(db.String(120))  # User email if available
    activity_type = db.Column(db.String(50), nullable=False)  # page_view, reel_view, poll_vote, download, etc.
    resource_type = db.Column(db.String(50))  # reel, opinion, course, lesson, etc.
    resource_id = db.Column(db.Integer)  # ID of the resource accessed
    ip_address = db.Column(db.String(45))  # IPv4 or IPv6
    user_agent = db.Column(db.Text)  # Browser/device information
    page_url = db.Column(db.String(500))  # URL accessed
    referrer = db.Column(db.String(500))  # Referrer URL
    session_id = db.Column(db.Text)  # Session identifier
    data_size = db.Column(db.Integer, default=0)  # Estimated data size in bytes
    duration = db.Column(db.Integer, default=0)  # Time spent in seconds
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    
    def to_dict(self):
        return {
            'id': self.id,
            'user_id': self.user_id or 'Anonymous',
            'user_email': self.user_email or 'N/A',
            'activity_type': self.activity_type,
            'resource_type': self.resource_type or 'N/A',
            'resource_id': self.resource_id or 0,
            'ip_address': self.ip_address or 'N/A',
            'page_url': self.page_url or 'N/A',
            'data_size': self.data_size or 0,
            'duration': self.duration or 0,
            'created_at': self.created_at.isoformat() if self.created_at else ''
        }
    
    @staticmethod
    def log_activity(user_id=None, user_email=None, activity_type='page_view', 
                    resource_type=None, resource_id=None, request_obj=None, 
                    data_size=0, duration=0):
        """Log user activity"""
        try:
            activity = UserActivity(
                user_id=user_id,
                user_email=user_email,
                activity_type=activity_type,
                resource_type=resource_type,
                resource_id=resource_id,
                ip_address=request_obj.remote_addr if request_obj else None,
                user_agent=request_obj.headers.get('User-Agent') if request_obj else None,
                page_url=request_obj.url if request_obj else None,
                referrer=request_obj.referrer if request_obj else None,
                session_id=request_obj.cookies.get('session') if request_obj else None,
                data_size=data_size,
                duration=duration
            )
            db.session.add(activity)
            db.session.commit()
            return True
        except Exception as e:
            db.session.rollback()
            print(f"Error logging activity: {e}")
            return False
    
    @staticmethod
    def get_user_stats(user_id=None, days=30):
        """Get user statistics for the last N days"""
        from datetime import timedelta
        from sqlalchemy import func
        
        cutoff_date = datetime.utcnow() - timedelta(days=days)
        query = UserActivity.query.filter(UserActivity.created_at >= cutoff_date)
        
        if user_id:
            query = query.filter_by(user_id=user_id)
        
        stats = {
            'total_activities': query.count(),
            'total_data_usage': db.session.query(func.sum(UserActivity.data_size)).filter(
                UserActivity.created_at >= cutoff_date,
                UserActivity.user_id == user_id if user_id else True
            ).scalar() or 0,
            'total_duration': db.session.query(func.sum(UserActivity.duration)).filter(
                UserActivity.created_at >= cutoff_date,
                UserActivity.user_id == user_id if user_id else True
            ).scalar() or 0,
            'page_views': query.filter_by(activity_type='page_view').count(),
            'reel_views': query.filter_by(activity_type='reel_view').count(),
            'poll_votes': query.filter_by(activity_type='poll_vote').count(),
        }
        
        return stats
    
    @staticmethod
    def get_top_users(limit=10, days=30):
        """Get top users by activity"""
        from datetime import timedelta
        from sqlalchemy import func
        
        cutoff_date = datetime.utcnow() - timedelta(days=days)
        
        top_users = db.session.query(
            UserActivity.user_id,
            UserActivity.user_email,
            func.count(UserActivity.id).label('activity_count'),
            func.sum(UserActivity.data_size).label('total_data'),
            func.sum(UserActivity.duration).label('total_time')
        ).filter(
            UserActivity.created_at >= cutoff_date,
            UserActivity.user_id.isnot(None)
        ).group_by(
            UserActivity.user_id,
            UserActivity.user_email
        ).order_by(
            func.count(UserActivity.id).desc()
        ).limit(limit).all()
        
        return [{
            'user_id': user.user_id,
            'user_email': user.user_email or 'N/A',
            'activity_count': user.activity_count,
            'total_data': user.total_data or 0,
            'total_time': user.total_time or 0
        } for user in top_users]
    
    @staticmethod
    def get_activity_by_type(days=30):
        """Get activity breakdown by type"""
        from datetime import timedelta
        from sqlalchemy import func
        
        cutoff_date = datetime.utcnow() - timedelta(days=days)
        
        activities = db.session.query(
            UserActivity.activity_type,
            func.count(UserActivity.id).label('count')
        ).filter(
            UserActivity.created_at >= cutoff_date
        ).group_by(
            UserActivity.activity_type
        ).all()
        
        return [{
            'activity_type': activity.activity_type,
            'count': activity.count
        } for activity in activities]


# ─────────────────────────────────────────────────────────────────────────────
# Chatbot Models
# ─────────────────────────────────────────────────────────────────────────────

class ChatbotFAQ(db.Model):
    """Custom FAQ / knowledge-base entry for the chatbot."""
    __tablename__ = 'chatbot_faq'

    id               = db.Column(db.Integer, primary_key=True)
    category         = db.Column(db.String(50), default='general')
    question_pattern = db.Column(db.Text, nullable=False)
    answer           = db.Column(db.Text, nullable=False)
    keywords         = db.Column(db.Text, default='[]')   # JSON list of strings
    quick_replies    = db.Column(db.Text, default='[]')   # JSON list of strings
    priority         = db.Column(db.Integer, default=0)
    is_active        = db.Column(db.Boolean, default=True)
    created_at       = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at       = db.Column(db.DateTime, default=datetime.utcnow)

    def kw_list(self):
        try:
            return json.loads(self.keywords or '[]')
        except Exception:
            return []

    def qr_list(self):
        try:
            return json.loads(self.quick_replies or '[]')
        except Exception:
            return []


class LessonProgress(db.Model):
    """Tracks per-user watch progress for every lesson."""
    __tablename__ = 'lesson_progress'

    id               = db.Column(db.Integer, primary_key=True)
    clerk_user_id    = db.Column(db.Text, nullable=False, index=True)
    course_id        = db.Column(db.Integer, db.ForeignKey('course.id'), nullable=False)
    module_id        = db.Column(db.Integer, db.ForeignKey('module.id'), nullable=False)
    lesson_id        = db.Column(db.Integer, db.ForeignKey('lesson.id'), nullable=False)
    watched_seconds  = db.Column(db.Float, default=0.0)
    duration_seconds = db.Column(db.Float, default=0.0)
    percent_complete = db.Column(db.Float, default=0.0)
    completed        = db.Column(db.Boolean, default=False)
    last_watched_at  = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('clerk_user_id', 'lesson_id', name='uq_user_lesson_progress'),
    )

    @staticmethod
    def get_or_create(clerk_user_id, course_id, module_id, lesson_id):
        prog = LessonProgress.query.filter_by(
            clerk_user_id=clerk_user_id, lesson_id=lesson_id).first()
        if not prog:
            prog = LessonProgress(
                clerk_user_id=clerk_user_id,
                course_id=course_id,
                module_id=module_id,
                lesson_id=lesson_id
            )
            db.session.add(prog)
        return prog

    @staticmethod
    def get_last_lesson(clerk_user_id, course_id):
        """Most recently watched lesson for this course."""
        return LessonProgress.query.filter_by(
            clerk_user_id=clerk_user_id,
            course_id=course_id
        ).order_by(LessonProgress.last_watched_at.desc()).first()

    @staticmethod
    def get_course_progress(clerk_user_id, course_id):
        """All lesson progress records for this course."""
        return LessonProgress.query.filter_by(
            clerk_user_id=clerk_user_id,
            course_id=course_id
        ).all()

    @staticmethod
    def course_overall_percent(clerk_user_id, course_id, total_lessons):
        """Overall completion % across all lessons in a course."""
        if not total_lessons:
            return 0
        records = LessonProgress.get_course_progress(clerk_user_id, course_id)
        completed = sum(1 for r in records if r.completed)
        return round(completed / total_lessons * 100)

    def to_dict(self):
        return {
            'lesson_id':        self.lesson_id,
            'module_id':        self.module_id,
            'course_id':        self.course_id,
            'watched_seconds':  self.watched_seconds,
            'duration_seconds': self.duration_seconds,
            'percent_complete': self.percent_complete,
            'completed':        self.completed,
            'last_watched_at':  self.last_watched_at.isoformat() if self.last_watched_at else None,
        }


class ChatbotInquiry(db.Model):
    """Lead / inquiry captured via the chatbot contact form."""
    __tablename__ = 'chatbot_inquiry'

    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(120))
    email      = db.Column(db.String(200))
    phone      = db.Column(db.String(30))
    message    = db.Column(db.Text)
    is_read    = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
