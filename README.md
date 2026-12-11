# Famio
Render Web Service (Python). Build: `pip install -r requirements.txt`. Start: `gunicorn app:app`. Set DATABASE_URL (Supabase session pooler URI) and BOT_TOKEN in Render environment. Never commit secrets. Set the Telegram menu button to the Render HTTPS URL. Database tables are created at startup. PostgreSQL integration requires live testing.
