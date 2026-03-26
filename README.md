# 🤖 AI Chatbot with Wikipedia Integration

A conversational AI chatbot built with Flask that combines multiple AI providers (Groq + Google Gemini) with Wikipedia search, user authentication, conversation history, and intelligent context awareness.

---

## ✨ Features

### 🎯 Multi-Provider AI Engine

The chatbot uses a **tiered AI provider system** with automatic fallback:

| Priority | Provider | Model | Notes |
|----------|----------|-------|-------|
| 1st | **Groq** | Llama 3.3 70b Versatile | Primary — very fast, 6000 RPM free tier |
| 2nd | **Google Gemini** | gemini-1.5-flash-8b → gemini-1.5-flash → gemini-2.0-flash | Fallback chain with exponential backoff + jitter |
| 3rd | **Wikipedia** | REST API | For factual / informational queries |
| 4th | **Built-in replies** | — | Hardcoded responses when all providers fail |

- Groq is tried first on every request; if it fails, the system automatically falls back to Gemini.
- Gemini uses a **3-model chain** (flash-8b → flash → 2.0-flash) with up to 3 retries per model and exponential backoff.
- After repeated Gemini failures, a **60-second cooldown** is applied per IP before retrying.
- Per-IP **threading semaphores** prevent concurrent AI calls from the same user from hammering the API.

### 🔍 Intelligent Query Routing

Messages are automatically routed to the best handler:

- **Wikipedia queries** — detected via regex patterns (`what is`, `who is`, `tell me about`, `explain`, `define`, `facts about`, etc.) → Wikipedia search
- **Code generation** — detected via keywords (`write code`, `generate code`, `python code`, `javascript code`) → AI with a structured code prompt
- **General conversation** — everything else → AI with context-enhanced prompt

### 📚 Wikipedia Service

- Full-page content retrieval (up to ~3500 chars, clean paragraphs only)
- **Disambiguation handling** — when a query matches multiple topics, shows the top 5 options with brief summaries and asks the user to be more specific
- **Search suggestions** — falls back to `wikipedia.search()` if a direct page lookup fails
- Smart query cleaning — strips leading question words (`what is`, `who is`, `tell me about`, etc.) before searching
- Rate limiting enabled on the Wikipedia library level

### 💬 Conversation Context

Each session maintains a context object including:

- **User name** — auto-extracted from phrases like `"My name is X"`, `"Call me X"`, `"I am X"`, `"I'm X"`
- **Mood detection** — classifies each message as positive / negative / neutral based on keywords
- **Conversation history** — last 10 exchanges, used to build an enhanced prompt for the AI
- **Interaction counter** — tracks total number of messages in the session
- The enhanced prompt injects the user's name, last 3 exchanges, and the current message before calling the AI

### 🔐 User Authentication

- **Sign up** — username (min 3 chars), email (regex-validated), password (min 8 chars); duplicate username/email rejected with 409
- **Login** — session set with `user_id`, `username`, `logged_in` flags
- **Login required decorator** — protects chat, history, welcome, and intex routes; returns 401 JSON for API calls, redirects for page requests
- **Logout** — clears the entire Flask session
- Passwords hashed with Werkzeug's `generate_password_hash` / `check_password_hash`

### 🛡️ Rate Limiting

- **60 requests per minute per IP address** (sliding window, in-memory)
- Old timestamps cleaned up on each check
- Returns `429 Too Many Requests` with a user-friendly message when exceeded
- Separate per-IP semaphores limit concurrent AI calls to 1 per IP at a time

### 📋 Session Management

- UUID-based session IDs generated per chat session (separate from the Flask auth session)
- Tracks: creation time, last activity, originating IP, message count
- **24-hour inactivity timeout** — sessions older than 24 hours are invalidated and a new one is created automatically
- Thread-safe with a `threading.Lock`

### 📊 Conversation History

- Stored in an in-memory list (thread-safe with `threading.Lock`)
- Up to **1,000 entries** retained; oldest entry dropped when the limit is reached
- Each entry records: UUID, timestamp, date, time, user message, bot reply, session ID, input method, user IP, response time
- API endpoint returns most-recent-first (up to 500 entries per request)
- One-click clear via `/api/history/clear`

### 🖥️ Pages & Routes

| Route | Auth Required | Description |
|-------|---------------|-------------|
| `/` | No | Landing / home page |
| `/signup` | No | Registration page + POST handler |
| `/login` | No | Login page + POST handler |
| `/logout` | No | Clears session, redirects to home |
| `/welcome` | Yes | 3D animated splash screen after login |
| `/intex` | Yes | Main chat interface |
| `/history` | Yes | Conversation history page |
| `/api/chat` | No* | POST — send a message, get a response |
| `/api/history` | Yes | GET — fetch recent conversations |
| `/api/history/clear` | Yes | POST — wipe history |
| `/health` | No | System health check (JSON) |

*`/api/chat` does not require Flask login but does enforce rate limiting and session validation.

### 🏥 Health Check

`GET /health` returns:

```json
{
  "status": "healthy",
  "timestamp": "...",
  "api_configured": true,
  "groq_available": true,
  "gemini_available": true,
  "backend_url": "http://localhost:5000"
}
```

---

## 🚀 Quick Start

### Prerequisites

- Python 3.8+
- pip
- At least one API key: **Groq** (recommended) and/or **Google Gemini**

### Installation

```bash
# 1. Clone the repo
git clone <your-repo-url>
cd ai-chatbot

# 2. Install dependencies
pip install -r requirements.txt

# 3. Create api.env in the project root
GROQ_API_KEY=your_groq_api_key_here
GOOGLE_API_KEY=your_gemini_api_key_here
SECRET_KEY=your_flask_secret_key_here

# 4. Run — database is created automatically
python app.py
```

Open [http://localhost:5000](http://localhost:5000).

### Getting API Keys

| Key | Where to get it |
|-----|-----------------|
| `GROQ_API_KEY` | [console.groq.com](https://console.groq.com) — free tier, no credit card needed |
| `GOOGLE_API_KEY` | [Google AI Studio](https://aistudio.google.com) — free tier available |
| `SECRET_KEY` | Generate locally: `python -c "import secrets; print(secrets.token_hex(32))"` |

> The app works with just one AI key. Groq is preferred for speed. Without any AI key, the bot falls back to Wikipedia + built-in replies only.

---

## 📖 Usage Guide

### Query Types

**Factual / Wikipedia queries** (auto-detected):
```
What is machine learning?
Who is Ada Lovelace?
Tell me about the Roman Empire
Explain quantum entanglement
```

**Code generation** (auto-detected):
```
Write Python code to parse a CSV file
Generate JavaScript code for a countdown timer
Python code to send an HTTP request
```

**General conversation**:
```
Hello!
What can you help me with?
My name is Riya
How are you?
```

### Context Awareness Example

```
You:  My name is Arjun
Bot:  Nice to meet you, Arjun! How can I help you?

You:  What's my name?
Bot:  Your name is Arjun!
```

---

## 🏗️ Project Structure

```
ai-chatbot/
│
├── app.py                  # Main Flask application (all backend logic)
├── api.env                 # API keys & secret (never commit this)
├── requirements.txt        # Python dependencies
│
├── instance/
│   └── users.db            # SQLite database (auto-created)
│
├── templates/
│   ├── home.html           # Landing page
│   ├── signup.html         # Registration page
│   ├── login.html          # Login page
│   ├── welcome.html        # 3D animated splash screen
│   ├── intex.html          # Main chat interface
│   ├── history.html        # Conversation history viewer
│
└── static/
    ├── css/styles.css      # Application styles
    └── js/chat.js          # Frontend JavaScript
```

---

## ⚙️ Configuration

All settings are in the `Config` dataclass at the top of `app.py`:

| Setting | Default | Description |
|---------|---------|-------------|
| `GROQ_API_KEY` | `""` | Groq API key (primary AI) |
| `GOOGLE_API_KEY` | `""` | Google Gemini API key (fallback AI) |
| `MAX_HISTORY_ENTRIES` | `1000` | Max in-memory conversation entries |
| `API_TIMEOUT` | `10` | HTTP timeout in seconds for AI calls |
| `SESSION_TIMEOUT_HOURS` | `24` | Chat session inactivity timeout |
| `RATE_LIMIT_PER_MINUTE` | `60` | Max requests per minute per IP |
| `MAX_MESSAGE_LENGTH` | `9000` | Max characters per user message |

---

## 🔧 API Reference

### `POST /api/chat`

**Request body:**
```json
{
  "message": "What is Python?",
  "session_id": "optional-existing-session-id",
  "input_method": "text"
}
```

**Response:**
```json
{
  "success": true,
  "response": "Python is a high-level programming language...",
  "session_id": "uuid-here",
  "timestamp": "2025-01-01T10:00:00",
  "response_time": "0.43s",
  "source": "wikipedia",
  "emoji": "🔍"
}
```

Possible `source` values: `groq`, `gemini`, `wikipedia`, `fallback`, `rate_limited`, `error`

### `GET /api/history?limit=100`

Returns up to 500 conversation entries, most recent first.

### `POST /api/history/clear`

Clears all in-memory conversation history. Requires login.

---

## 🐛 Troubleshooting

| Problem | Likely cause | Fix |
|---------|-------------|-----|
| "Running without AI — Wikipedia only" | No API keys set | Add `GROQ_API_KEY` or `GOOGLE_API_KEY` to `api.env` |
| `RuntimeError: SECRET_KEY ... is not set` | Missing env var | Add `SECRET_KEY=...` to `api.env` |
| 429 Too Many Requests | Rate limit hit | Wait 60 seconds before sending more messages |
| Session expired / logged out | 24-hour inactivity | Log in again; adjust `SESSION_TIMEOUT_HOURS` if needed |
| `No such table: user` | Corrupt or missing DB | Delete `instance/` folder and restart `python app.py` |
| Gemini returns ⏳ cooldown message | Repeated 429s from Gemini | Wait ~60 seconds; or add/switch to a Groq key |

---

## 🚀 Deployment

### Local Development

```bash
python app.py
# Runs on http://0.0.0.0:5000 with debug=True
```

### Production

```bash
# Install Gunicorn
pip install gunicorn

# Set env vars (don't use api.env in production)
export SECRET_KEY='strong-random-key'
export GROQ_API_KEY='your-key'
export GOOGLE_API_KEY='your-key'

# Run with 4 workers
gunicorn -w 4 -b 0.0.0.0:5000 app:app
```

**Security checklist before going live:**
- [ ] Change `SECRET_KEY` to a strong random value
- [ ] Set `DEBUG=False` (already off in Gunicorn)
- [ ] Enable HTTPS (use Let's Encrypt)
- [ ] Update CORS origins in `app.py` to your production domain
- [ ] Never commit `api.env` to version control (add it to `.gitignore`)
- [ ] Set up a cron job or external monitor to hit `/health` regularly

---

## 🔒 Security Notes

- Passwords are never stored in plain text — Werkzeug hashing is used
- CORS is restricted to `localhost:5000` and `127.0.0.1:5000` by default
- Session cookies are managed by Flask's secure signed session mechanism
- Rate limiting prevents abuse at the IP level
- All database operations use SQLAlchemy with parameterized queries (no raw SQL)
- Chrome DevTools probe (`/.well-known/appspecific/com.chrome.devtools.json`) is silently handled to prevent noisy errors

---

## 📦 Dependencies

```
flask
flask-cors
flask-sqlalchemy
python-dotenv
werkzeug
wikipedia
requests
```

---

## 📈 Roadmap

- [ ] Multi-language support
- [ ] Voice input / output
- [ ] Image analysis
- [ ] File upload support
- [ ] Admin dashboard
- [ ] User profiles with per-user history persistence
- [ ] Export conversations to PDF / CSV
- [ ] API rate plans

---

## 🙏 Acknowledgments

- [Groq](https://groq.com) — Ultra-fast Llama inference
- [Google Gemini](https://ai.google.dev) — Fallback AI
- [Wikipedia API](https://pypi.org/project/wikipedia/) — Factual information
- [Flask](https://flask.palletsprojects.com) — Web framework
- [SQLAlchemy](https://www.sqlalchemy.org) — Database ORM


## 📝 License

MIT License — see `LICENSE` for details.
