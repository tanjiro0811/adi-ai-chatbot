import os
import re
import time
import uuid
import logging
import threading
import requests
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from dataclasses import dataclass
from functools import wraps

# Third-party imports
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash
import wikipedia

# Configure logging — ERROR only, no INFO spam
logging.basicConfig(
    level=logging.ERROR,
    format='%(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

# Suppress Flask/Werkzeug access logs
logging.getLogger('werkzeug').setLevel(logging.ERROR)

# Load environment variables
load_dotenv("api.env")

# Initialize Flask app
app = Flask(__name__)

# Require SECRET_KEY
_secret_key = os.getenv('SECRET_KEY')
if not _secret_key:
    raise RuntimeError(
        "SECRET_KEY environment variable is not set! "
        "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
    )
app.secret_key = _secret_key

# Configure CORS
CORS(app,
     origins=["http://localhost:5000", "http://127.0.0.1:5000"],
     supports_credentials=True,
     allow_headers=['Content-Type', 'Authorization'],
     methods=['GET', 'POST', 'OPTIONS']
)

# Database setup
db_path = os.path.join(app.root_path, 'instance', 'users.db')
os.makedirs(os.path.dirname(db_path), exist_ok=True)
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)


@dataclass
class Config:
    """Configuration class for application settings"""
    GOOGLE_API_KEY: str = os.getenv("GOOGLE_API_KEY", "")
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")
    MAX_HISTORY_ENTRIES: int = 1000
    API_TIMEOUT: int = 10
    SESSION_TIMEOUT_HOURS: int = 24
    RATE_LIMIT_PER_MINUTE: int = 60
    MAX_MESSAGE_LENGTH: int = 9000


config = Config()

GROQ_AVAILABLE = bool(config.GROQ_API_KEY)
GENAI_AVAILABLE = bool(config.GOOGLE_API_KEY)

# Global data structures
conversation_history: List[Dict] = []
active_sessions: Dict[str, Dict] = {}
rate_limit_tracker: Dict[str, List[datetime]] = {}
user_contexts: Dict[str, Dict] = {}
history_lock = threading.Lock()
sessions_lock = threading.Lock()

# Email validation regex
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


# ── User model ────────────────────────────────────────────────────────────────

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password = db.Column(db.String(256), nullable=False)

    def set_password(self, password):
        self.password = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password, password)


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in'):
            if request.is_json:
                return jsonify({'success': False, 'error': 'Authentication required'}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


# ── Rate limiter ──────────────────────────────────────────────────────────────

class RateLimiter:
    @staticmethod
    def is_rate_limited(client_ip: str) -> bool:
        try:
            current_time = datetime.now()
            cutoff_time = current_time - timedelta(minutes=1)

            if client_ip not in rate_limit_tracker:
                rate_limit_tracker[client_ip] = []

            rate_limit_tracker[client_ip] = [
                ts for ts in rate_limit_tracker[client_ip] if ts > cutoff_time
            ]

            if len(rate_limit_tracker[client_ip]) >= config.RATE_LIMIT_PER_MINUTE:
                return True

            rate_limit_tracker[client_ip].append(current_time)
            return False

        except Exception as e:
            logger.error(f"Rate limiter error: {e}")
            return False


# ── Session manager ───────────────────────────────────────────────────────────

class SessionManager:
    @staticmethod
    def create_session(user_ip: str) -> str:
        try:
            session_id = str(uuid.uuid4())
            current_time = datetime.now()

            with sessions_lock:
                active_sessions[session_id] = {
                    'created': current_time.isoformat(),
                    'last_activity': current_time.isoformat(),
                    'user_ip': user_ip,
                    'message_count': 0
                }
                user_contexts[session_id] = {
                    'conversation_history': [],
                    'user_name': None,
                    'topics_discussed': [],
                    'mood': 'neutral',
                    'preferences': {},
                    'last_topic': None,
                    'interaction_count': 0
                }

            return session_id

        except Exception as e:
            logger.error(f"Session creation error: {e}")
            return f"session_{int(time.time())}"

    @staticmethod
    def update_session(session_id: str) -> bool:
        try:
            with sessions_lock:
                if session_id in active_sessions:
                    active_sessions[session_id]['last_activity'] = datetime.now().isoformat()
                    active_sessions[session_id]['message_count'] += 1
                    return True
            return False
        except Exception as e:
            logger.error(f"Session update error: {e}")
            return False

    @staticmethod
    def is_valid_session(session_id: str) -> bool:
        try:
            if not session_id or session_id not in active_sessions:
                return False

            session_data = active_sessions[session_id]
            last_activity = datetime.fromisoformat(session_data['last_activity'])
            cutoff_time = datetime.now() - timedelta(hours=config.SESSION_TIMEOUT_HOURS)

            return last_activity > cutoff_time

        except Exception as e:
            logger.error(f"Session validation error: {e}")
            return False


# ── History manager ───────────────────────────────────────────────────────────

class HistoryManager:
    @staticmethod
    def add_conversation(user_msg: str, bot_reply: str, session_id: str,
                         input_method: str = 'unknown', user_ip: str = 'unknown',
                         response_time: float = 0.0) -> Dict:
        try:
            timestamp = datetime.now()
            entry = {
                'id': str(uuid.uuid4()),
                'timestamp': timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                'date': timestamp.strftime('%Y-%m-%d'),
                'time': timestamp.strftime('%H:%M:%S'),
                'user': str(user_msg).strip(),
                'bot': str(bot_reply).strip(),
                'session_id': str(session_id),
                'input_method': str(input_method),
                'response_time': f"{response_time:.2f}s"
            }

            with history_lock:
                conversation_history.append(entry)
                if len(conversation_history) > config.MAX_HISTORY_ENTRIES:
                    conversation_history.pop(0)

            return entry

        except Exception as e:
            logger.error(f"Error adding conversation: {e}")
            return {}

    @staticmethod
    def get_recent_conversations(limit: int = 50) -> List[Dict]:
        try:
            with history_lock:
                recent = conversation_history[-limit:] if conversation_history else []
                return list(reversed(recent))
        except Exception as e:
            logger.error(f"Error getting history: {e}")
            return []

    @staticmethod
    def clear_history() -> bool:
        try:
            with history_lock:
                conversation_history.clear()
            return True
        except Exception as e:
            logger.error(f"Error clearing history: {e}")
            return False


# ── Conversation enhancer ─────────────────────────────────────────────────────

class ConversationEnhancer:
    @staticmethod
    def update_context(session_id: str, user_msg: str, bot_reply: str):
        try:
            if session_id not in user_contexts:
                user_contexts[session_id] = {
                    'conversation_history': [],
                    'user_name': None,
                    'topics_discussed': [],
                    'mood': 'neutral',
                    'preferences': {},
                    'last_topic': None,
                    'interaction_count': 0,
                }

            context = user_contexts[session_id]
            context['interaction_count'] += 1

            mood_keywords = {
                'positive': ['great', 'awesome', 'love', 'excited', 'happy'],
                'negative': ['sad', 'angry', 'frustrated', 'disappointed'],
                'neutral': ['okay', 'fine', 'alright']
            }

            user_lower = user_msg.lower()
            detected_mood = 'neutral'
            for mood, keywords in mood_keywords.items():
                if any(kw in user_lower for kw in keywords):
                    detected_mood = mood
                    break
            context['mood'] = detected_mood

            context['conversation_history'].append({
                'user': user_msg,
                'bot': bot_reply,
                'timestamp': datetime.now().isoformat(),
                'mood': detected_mood
            })

            if len(context['conversation_history']) > 10:
                context['conversation_history'] = context['conversation_history'][-10:]

            name_match = re.search(r'(?:my name is|call me|i am|i\'m)\s+(\w+)', user_msg.lower())
            if name_match:
                context['user_name'] = name_match.group(1).capitalize()

        except Exception as e:
            logger.error(f"Context update error: {e}")

    @staticmethod
    def get_enhanced_prompt(session_id: str, user_msg: str) -> str:
        try:
            if session_id not in user_contexts:
                return user_msg

            context = user_contexts[session_id]
            enhanced_parts = ["You are a helpful and friendly AI assistant. Be conversational and engaging."]

            if context.get('user_name'):
                enhanced_parts.append(f"The user's name is {context['user_name']}.")

            if context['conversation_history']:
                recent = context['conversation_history'][-3:]
                history_text = "Recent conversation:\n"
                for exchange in recent:
                    history_text += f"User: {exchange['user'][:100]}\nAssistant: {exchange['bot'][:100]}\n"
                enhanced_parts.append(history_text)

            enhanced_parts.append(f"\nCurrent message: {user_msg}")
            enhanced_parts.append("\nRespond naturally and helpfully.")

            return "\n".join(enhanced_parts)

        except Exception as e:
            logger.error(f"Enhanced prompt error: {e}")
            return user_msg


# ── Wikipedia service ─────────────────────────────────────────────────────────

class WikipediaService:
    def __init__(self):
        try:
            wikipedia.set_lang("en")
            wikipedia.set_rate_limiting(True)
            self.use_api_package = True
        except Exception as e:
            logger.error(f"Wikipedia init error: {e}")
            self.use_api_package = False

    def search_wikipedia(self, query: str) -> str:
        try:
            clean_query = self._clean_query(query)
            result = self._get_comprehensive_content(clean_query)
            return result if result else self._get_search_suggestions(clean_query)
        except Exception as e:
            logger.error(f"Wikipedia search error: {e}")
            return f"I couldn't find information about '{query}' on Wikipedia."

    def _clean_query(self, query: str) -> str:
        clean_query = query.strip()
        question_words = ['what is', 'who is', 'tell me about', 'explain', 'describe', 'define']
        for word in question_words:
            if clean_query.lower().startswith(word):
                clean_query = clean_query[len(word):].strip()
                break
        return clean_query

    def _get_comprehensive_content(self, query: str) -> Optional[str]:
        try:
            page = wikipedia.page(query, auto_suggest=True)
            return self._format_comprehensive_response(page)
        except wikipedia.DisambiguationError as e:
            return self._handle_disambiguation(query, e.options[:5])
        except Exception as e:
            logger.error(f"Wikipedia content error: {e}")
            return None

    def _format_comprehensive_response(self, page) -> str:
        try:
            content = page.content
            paragraphs = []
            for p in content.split('\n\n'):
                p = p.strip()
                if p and len(p) > 100 and not p.startswith('=='):
                    paragraphs.append(p)

            if not paragraphs:
                return None

            response_parts = [f"📚 **{page.title}**\n\n"]
            current_length = len(response_parts[0])
            target_length = 3500

            for para in paragraphs:
                if current_length + len(para) > 4000:
                    if current_length < 3000:
                        remaining = 4000 - current_length - 50
                        truncated = para[:remaining].rsplit('.', 1)[0] + '.'
                        response_parts.append(f"{truncated}\n\n")
                    break
                response_parts.append(f"{para}\n\n")
                current_length += len(para) + 2
                if current_length >= target_length:
                    break

            response_parts.append("🔗 *Source: Wikipedia*")
            return "".join(response_parts)

        except Exception as e:
            logger.error(f"Wikipedia format error: {e}")
            return None

    def _handle_disambiguation(self, query: str, options: List[str]) -> str:
        response_parts = [f"🔍 I found multiple topics for '{query}'. Here are the main ones:\n\n"]
        for i, option in enumerate(options[:5], 1):
            try:
                summary = wikipedia.summary(option, sentences=2, auto_suggest=False)
                response_parts.append(f"**{i}. {option}**\n{summary}\n\n")
            except Exception:
                response_parts.append(f"**{i}. {option}**\n\n")
        response_parts.append("💡 Please be more specific!")
        return "".join(response_parts)

    def _get_search_suggestions(self, query: str) -> str:
        try:
            search_results = wikipedia.search(query, results=5)
            if not search_results:
                return f"I couldn't find any Wikipedia articles about '{query}'."

            response_parts = [f"🔎 I found these Wikipedia articles related to '{query}':\n\n"]
            for i, result in enumerate(search_results, 1):
                try:
                    summary = wikipedia.summary(result, sentences=2, auto_suggest=False)
                    response_parts.append(f"**{i}. {result}**\n{summary}\n\n")
                except Exception:
                    response_parts.append(f"**{i}. {result}**\n\n")

            return "".join(response_parts)

        except Exception as e:
            logger.error(f"Wikipedia suggestions error: {e}")
            return f"I encountered an issue searching for '{query}'."

    @staticmethod
    def is_wikipedia_query(message: str) -> bool:
        wiki_patterns = [
            r'\b(what is|who is|tell me about|explain|describe|define)\b',
            r'\b(wikipedia|facts about|information about)\b',
        ]
        return any(re.search(pattern, message.lower()) for pattern in wiki_patterns)


wikipedia_service = WikipediaService()


# ── AI service (Groq primary → Gemini fallback) ───────────────────────────────

class AIService:
    """
    AI service with Groq (primary) and Gemini (fallback).

    Provider priority:
      1. Groq — Llama 3.3 70b, 6000 RPM free tier, very fast
      2. Gemini fallback chain — gemini-1.5-flash-8b → gemini-1.5-flash → gemini-2.0-flash
      3. Built-in fallback replies if all providers fail
    """

    GEMINI_MODEL_CHAIN = [
        "gemini-1.5-flash-8b",
        "gemini-1.5-flash",
        "gemini-2.0-flash",
    ]

    MAX_RETRIES = 3
    BASE_BACKOFF = 2.0
    MAX_BACKOFF = 30.0
    COOLDOWN_SECONDS = 60

    _ip_locks: Dict[str, threading.Semaphore] = {}
    _ip_locks_lock = threading.Lock()
    _rate_limited_until: Dict[str, datetime] = {}

    @classmethod
    def _get_ip_semaphore(cls, client_ip: str) -> threading.Semaphore:
        with cls._ip_locks_lock:
            if client_ip not in cls._ip_locks:
                cls._ip_locks[client_ip] = threading.Semaphore(1)
            return cls._ip_locks[client_ip]

    @classmethod
    def _is_cooling_down(cls, client_ip: str) -> bool:
        until = cls._rate_limited_until.get(client_ip)
        return bool(until and datetime.now() < until)

    @classmethod
    def _set_cooldown(cls, client_ip: str):
        cls._rate_limited_until[client_ip] = (
            datetime.now() + timedelta(seconds=cls.COOLDOWN_SECONDS)
        )

    @staticmethod
    def _call_groq(prompt: str) -> str:
        url = "https://api.groq.com/openai/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {config.GROQ_API_KEY}",
            "Content-Type": "application/json"
        }
        payload = {
            "model": "llama-3.3-70b-versatile",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1024,
            "temperature": 0.7
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=config.API_TIMEOUT)
        resp.raise_for_status()
        return resp.json()['choices'][0]['message']['content']

    @staticmethod
    def _call_gemini_model(model: str, prompt: str) -> str:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={config.GOOGLE_API_KEY}"
        )
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        resp = requests.post(url, json=payload, timeout=config.API_TIMEOUT)
        resp.raise_for_status()
        return resp.json()['candidates'][0]['content']['parts'][0]['text']

    @classmethod
    def _call_gemini_with_retry(cls, prompt: str, client_ip: str = "global") -> str:
        import random
        for model in cls.GEMINI_MODEL_CHAIN:
            backoff = cls.BASE_BACKOFF
            for attempt in range(1, cls.MAX_RETRIES + 1):
                try:
                    text = cls._call_gemini_model(model, prompt)
                    return text
                except requests.HTTPError as e:
                    status = e.response.status_code if e.response is not None else 0
                    if status == 429:
                        retry_after = e.response.headers.get("Retry-After") if e.response is not None else None
                        wait = float(retry_after) if retry_after else backoff
                        wait = min(wait * (0.8 + 0.4 * random.random()), cls.MAX_BACKOFF)
                        if attempt < cls.MAX_RETRIES:
                            time.sleep(wait)
                            backoff = min(backoff * 2, cls.MAX_BACKOFF)
                        else:
                            break
                    else:
                        break
                except Exception:
                    break
        raise RuntimeError("All Gemini models exhausted.")

    @classmethod
    def _call_ai(cls, prompt: str, client_ip: str = "global") -> tuple:
        semaphore = cls._get_ip_semaphore(client_ip)
        with semaphore:
            if GROQ_AVAILABLE:
                try:
                    text = cls._call_groq(prompt)
                    return text, "groq"
                except Exception as e:
                    logger.error(f"Groq error: {e} — falling back to Gemini...")

            if GENAI_AVAILABLE and not cls._is_cooling_down(client_ip):
                try:
                    text = cls._call_gemini_with_retry(prompt, client_ip)
                    return text, "gemini"
                except RuntimeError:
                    cls._set_cooldown(client_ip)

            raise RuntimeError("All AI providers failed.")

    @staticmethod
    def get_response(message: str, session_id: str, client_ip: str = "global") -> dict:
        try:
            if WikipediaService.is_wikipedia_query(message):
                wiki_response = wikipedia_service.search_wikipedia(message)
                return {'text': wiki_response, 'source': 'wikipedia', 'emoji': '🔍'}

            if any(kw in message.lower() for kw in
                   ['write code', 'generate code', 'python code', 'javascript code']):
                return AIService._get_ai_response(message, session_id, client_ip, is_code=True)

            return AIService._get_ai_response(message, session_id, client_ip)

        except Exception as e:
            logger.error(f"AI Service error: {e}")
            return {
                'text': "I'm having trouble processing your request. Could you try rephrasing that?",
                'source': 'error',
                'emoji': '⚠️'
            }

    @staticmethod
    def _get_ai_response(message: str, session_id: str, client_ip: str = "global", is_code: bool = False) -> dict:
        if not GROQ_AVAILABLE and not GENAI_AVAILABLE:
            return AIService._get_fallback_response(message, session_id)

        prompt = (
            f"""Generate clean, well-commented code for: {message}

Please provide:
1. Complete, functional code
2. Clear comments
3. Example usage

Format with markdown code blocks."""
            if is_code else
            ConversationEnhancer.get_enhanced_prompt(session_id, message)
        )

        try:
            text, source = AIService._call_ai(prompt, client_ip)
            emoji = '💻' if is_code else ('🚀' if source == 'groq' else '🤖')
            prefix = "**Code Generated**\n\n" if is_code else ""
            return {'text': f"{prefix}{text}", 'source': source, 'emoji': emoji}

        except RuntimeError:
            if AIService._is_cooling_down(client_ip):
                return {
                    'text': (
                        "⏳ AI services are temporarily unavailable. "
                        "Please wait about a minute and try again, or ask me a "
                        "factual question — I can still search Wikipedia for you!"
                    ),
                    'source': 'rate_limited',
                    'emoji': '⏳'
                }
            return AIService._get_fallback_response(message, session_id)

        except Exception as e:
            logger.error(f"AI response error: {e}")
            return AIService._get_fallback_response(message, session_id)

    @staticmethod
    def _get_fallback_response(message: str, session_id: str) -> dict:
        message_lower = message.lower()
        context = user_contexts.get(session_id, {})
        user_name = context.get('user_name', '')
        name_greeting = f" {user_name}" if user_name else ""

        if any(word in message_lower for word in ['hello', 'hi', 'hey', 'good morning', 'good evening']):
            return {'text': f"👋 Hello{name_greeting}! I'm your AI assistant. How can I help you today?", 'source': 'fallback', 'emoji': '👋'}
        elif any(word in message_lower for word in ['how are you', 'how r u']):
            return {'text': f"I'm doing great{name_greeting}! Ready to help. What would you like to know?", 'source': 'fallback', 'emoji': '😊'}
        elif any(word in message_lower for word in ['help', 'what can you do']):
            return {'text': "I can help you with:\n\n📚 Search Wikipedia for information\n💬 Answer questions\n🤔 General conversation\n\nWhat would you like to explore?", 'source': 'fallback', 'emoji': '💡'}
        elif any(word in message_lower for word in ['thank', 'thanks']):
            return {'text': f"You're welcome{name_greeting}! Happy to help anytime! 😊", 'source': 'fallback', 'emoji': '😊'}
        elif '?' in message:
            return {'text': "That's an interesting question! Try asking about specific topics and I'll search Wikipedia for accurate information.", 'source': 'fallback', 'emoji': '🤔'}
        else:
            return {'text': f"I understand{name_greeting}! Feel free to ask me anything, especially factual topics I can research for you.", 'source': 'fallback', 'emoji': '💬'}


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route('/')
def home():
    return render_template('home.html')


# Silently ignore Chrome DevTools probe — prevents noisy 500 errors
@app.route('/.well-known/appspecific/com.chrome.devtools.json')
def chrome_devtools():
    return jsonify({}), 200


@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'GET':
        return render_template('signup.html')

    try:
        data = request.get_json()
        username = data.get('username', '').strip()
        email = data.get('email', '').strip()
        password = data.get('password', '').strip()

        if not username or len(username) < 3:
            return jsonify({'success': False, 'message': 'Username must be at least 3 characters'}), 400

        if not email or not EMAIL_RE.match(email):
            return jsonify({'success': False, 'message': 'Invalid email address'}), 400

        if not password or len(password) < 8:
            return jsonify({'success': False, 'message': 'Password must be at least 8 characters'}), 400

        if User.query.filter_by(username=username).first():
            return jsonify({'success': False, 'message': 'Username already exists'}), 409

        if User.query.filter_by(email=email).first():
            return jsonify({'success': False, 'message': 'Email already exists'}), 409

        new_user = User(username=username, email=email)
        new_user.set_password(password)
        db.session.add(new_user)
        db.session.commit()

        return jsonify({'success': True, 'redirect_url': url_for('login')}), 201

    except Exception as e:
        db.session.rollback()
        logger.error(f"Signup error: {e}")
        return jsonify({'success': False, 'message': 'An error occurred during signup'}), 500


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'GET':
        return render_template('login.html')

    try:
        data = request.get_json()
        username = data.get('username', '').strip()
        password = data.get('password', '').strip()

        user = User.query.filter_by(username=username).first()

        if user and user.check_password(password):
            session['user_id'] = user.id
            session['username'] = user.username
            session['logged_in'] = True
            return jsonify({'success': True, 'redirect_url': url_for('welcome')}), 200

        return jsonify({'success': False, 'message': 'Invalid username or password'}), 401

    except Exception as e:
        logger.error(f"Login error: {e}")
        return jsonify({'success': False, 'message': 'Login failed. Please try again.'}), 500


@app.route('/welcome')
@login_required
def welcome():
    return render_template('welcome.html')


@app.route('/intex')
@login_required
def intex():
    return render_template('intex.html')


@app.route('/history')
@login_required
def history():
    return render_template('history.html')


@app.route('/api/chat', methods=['POST', 'OPTIONS'])
def chat():
    if request.method == 'OPTIONS':
        return jsonify({'status': 'ok'})

    try:
        start_time = time.time()
        client_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
        if client_ip and ',' in client_ip:
            client_ip = client_ip.split(',')[0].strip()

        if RateLimiter.is_rate_limited(client_ip):
            return jsonify({'success': False, 'error': 'Too many requests. Please wait a minute.'}), 429

        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'error': 'No data received'}), 400

        user_message = data.get('message', '').strip()
        session_id = data.get('session_id', '')
        input_method = data.get('input_method', 'text')

        if not user_message:
            return jsonify({'success': False, 'error': 'Message cannot be empty'}), 400

        if len(user_message) > config.MAX_MESSAGE_LENGTH:
            return jsonify({'success': False, 'error': f'Message too long. Maximum {config.MAX_MESSAGE_LENGTH} characters'}), 400

        if not session_id or not SessionManager.is_valid_session(session_id):
            session_id = SessionManager.create_session(client_ip)
        else:
            SessionManager.update_session(session_id)

        response_data = AIService.get_response(user_message, session_id, client_ip)
        bot_response = response_data['text']
        source = response_data.get('source', 'unknown')
        emoji = response_data.get('emoji', '💬')

        ConversationEnhancer.update_context(session_id, user_message, bot_response)
        response_time = time.time() - start_time

        HistoryManager.add_conversation(
            user_message, bot_response, session_id, input_method,
            client_ip, response_time
        )

        return jsonify({
            'success': True,
            'response': bot_response,
            'session_id': session_id,
            'timestamp': datetime.now().isoformat(),
            'response_time': f"{response_time:.2f}s",
            'source': source,
            'emoji': emoji
        })

    except Exception as e:
        logger.error(f"Chat error: {e}")
        return jsonify({'success': False, 'error': 'Something went wrong. Please try again.'}), 500


@app.route('/api/history', methods=['GET'])
@login_required
def get_history():
    try:
        limit = request.args.get('limit', default=100, type=int)
        limit = min(limit, 500)
        conversations = HistoryManager.get_recent_conversations(limit)
        return jsonify({'success': True, 'history': conversations, 'count': len(conversations)})
    except Exception as e:
        logger.error(f"History fetch error: {e}")
        return jsonify({'success': False, 'error': 'Failed to load history'}), 500


@app.route('/api/history/clear', methods=['POST'])
@login_required
def clear_history():
    try:
        HistoryManager.clear_history()
        return jsonify({'success': True, 'message': 'History cleared successfully'})
    except Exception as e:
        logger.error(f"History clear error: {e}")
        return jsonify({'success': False, 'error': 'Failed to clear history'}), 500


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('home'))


@app.route('/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.now().isoformat(),
        'api_configured': bool(config.GOOGLE_API_KEY),
        'groq_available': GROQ_AVAILABLE,
        'gemini_available': GENAI_AVAILABLE,
        'backend_url': 'http://localhost:5000'
    })


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == '__main__':
    with app.app_context():
        db.create_all()

    app.run(debug=True, host='0.0.0.0', port=5000, use_reloader=False)