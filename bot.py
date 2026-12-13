"""Telegram transport and durable notification queue. Imported by app.py; no polling."""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.error import HTTPError
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)
UTC = timezone.utc

class TelegramError(Exception):
    def __init__(self, code, retry_after=0):
        super().__init__(f'Telegram API error {code}')
        self.code, self.retry_after = code, retry_after


def telegram(method, payload):
    token = os.environ.get('BOT_TOKEN', '')
    if not token:
        raise TelegramError(503)
    req = Request(f'https://api.telegram.org/bot{token}/{method}',
                  data=json.dumps(payload, ensure_ascii=False).encode(),
                  headers={'Content-Type': 'application/json'})
    try:
        with urlopen(req, timeout=7) as res:
            data = json.load(res)
    except HTTPError as exc:
        try:
            data = json.loads(exc.read())
        except (ValueError, OSError):
            data = {}
        raise TelegramError(exc.code, data.get('parameters', {}).get('retry_after', 0)) from None
    except (OSError, ValueError):
        raise TelegramError(503) from None
    if not data.get('ok'):
        raise TelegramError(data.get('error_code', 503), data.get('parameters', {}).get('retry_after', 0))
    return data.get('result')


def app_url():
    url = (os.environ.get('APP_URL') or os.environ.get('RENDER_EXTERNAL_URL') or '').rstrip('/')
    if not url.startswith('https://'):
        raise ValueError('APP_URL must be an HTTPS address')
    return url


def keyboard():
    return {'inline_keyboard': [[{'text': 'Открыть Famio', 'web_app': {'url': app_url()}}]]}


def send(chat_id, text):
    return telegram('sendMessage', {'chat_id': int(chat_id), 'text': text, 'reply_markup': keyboard()})


def configure_webhook():
    secret = os.environ.get('WEBHOOK_SECRET', '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', secret):
        raise ValueError('Set WEBHOOK_SECRET (letters, digits, underscore or hyphen)')
    telegram('setWebhook', {'url': app_url() + '/telegram/webhook', 'secret_token': secret,
                            'allowed_updates': ['message'], 'drop_pending_updates': False})
    telegram('setMyCommands', {'commands': [
        {'command': 'start', 'description': 'Начать'}, {'command': 'app', 'description': 'Открыть Famio'},
        {'command': 'help', 'description': 'Как пользоваться'}]})


def reply_for(update):
    msg = update.get('message') or {}
    chat = msg.get('chat') or {}
    text = msg.get('text')
    if chat.get('type') != 'private' or not isinstance(text, str) or not text.strip():
        return None
    command = text.split()[0].split('@')[0].lower()
    answers = {
        '/start': 'Привет! Это Famio — семейное пространство для домашних дел.\n\nСоздай семью или вступи по коду приглашения. Родители назначают задания, а дети выполняют их и получают монеты. Здесь я буду напоминать о сроках и важных событиях.\n\nНачнём?',
        '/app': 'Твои задания и семья — в приложении Famio.',
        '/help': '1. Открой Famio и создай семью или вступи по коду.\n2. Родители назначают задания и сроки.\n3. Отметь задание выполненным — родитель проверит его.\n4. Если ребёнок хочет выйти из семьи, родитель получит запрос.\n\nОставь чат с ботом открытым для уведомлений.'}
    return chat['id'], answers.get(command, 'Открой Famio, чтобы посмотреть дела семьи. Команда /help — инструкция.')


def task_schedule(now, due):
    """List (kind, scheduled time, expiry). Do not queue already-passed reminders."""
    result = [('assigned', now, now + timedelta(days=1))]
    if due is None:
        return result
    # An old assignment notice is not useful after the deadline.
    result[0] = ('assigned', now, min(due, now + timedelta(days=1)))
    for minutes in (60, 15):
        at = due - timedelta(minutes=minutes)
        if at > now:
            end = due - timedelta(minutes=15) if minutes == 60 else due
            result.append((f'before{minutes}', at, end))
    result.append(('overdue', due, due + timedelta(days=2)))
    return result


def queue(c, key, recipient, text, at=None, expires=None, task_id=None, family_code=None, leave_id=None):
    at = at or datetime.now(UTC)
    expires = expires or at + timedelta(days=3)
    c.execute('''INSERT INTO notification_outbox(event_key, recipient, message, available_at, expires_at, task_id, family_code, leave_id)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(event_key) DO NOTHING''',
              (key, str(recipient), text, at, expires, task_id, family_code, leave_id))


def queue_task(c, task, now, zone="UTC"):
    due = task['due_at']
    try: tz = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, TypeError): tz = UTC
    deadline = f'\nСрок: {due.astimezone(tz):%d.%m.%Y %H:%M %Z}.' if due else '\nСрок не установлен.' 
    texts = {'assigned': f'Новое задание: {task["title"]}.{deadline}\nНаграда: {task["reward"]} монет.',
             'before60': f'Скоро срок задания: {task["title"]}. Остался примерно час.{deadline}',
             'before15': f'До срока задания «{task["title"]}» осталось около 15 минут.{deadline}',
             'overdue': f'Срок задания «{task["title"]}» истёк. Открой Famio, чтобы завершить его.'}
    for kind, at, expires in task_schedule(now, due):
        queue(c, f'task:{task["id"]}:{kind}', task['assignee'], texts[kind], at, expires,
              task_id=task['id'], family_code=task['code'])


def cancel_task(c, task_id):
    c.execute('UPDATE notification_outbox SET cancelled_at=now() WHERE task_id=%s AND sent_at IS NULL AND cancelled_at IS NULL', (task_id,))


def retry_delay(attempts, retry_after=0):
    return max(int(retry_after or 0), min(3600, 60 * 2 ** min(attempts - 1, 6)))


def dispatch(db, limit=8):
    """Each message gets its own transaction and row lock. Retries survive restarts."""
    counts = {'sent': 0, 'retry': 0, 'cancelled': 0}
    for _ in range(limit):
        with db() as c:
            # Ignore overlapping cron invocations. Same lock as family operations prevents
            # a completed/removed task from being notified after its change commits.
            if not c.execute('SELECT pg_try_advisory_xact_lock(7348291) AS ok').fetchone()['ok']:
                break
            row = c.execute('''SELECT * FROM notification_outbox
                WHERE sent_at IS NULL AND cancelled_at IS NULL AND available_at<=now() AND expires_at>now()
                ORDER BY available_at,id LIMIT 1 FOR UPDATE SKIP LOCKED''').fetchone()
            if not row:
                break
            if row['task_id'] is not None and not c.execute("SELECT 1 FROM tasks WHERE id=%s AND status='new' AND assignee=%s", (row['task_id'],row['recipient'])).fetchone():
                c.execute('UPDATE notification_outbox SET cancelled_at=now() WHERE id=%s',(row['id'],))
                counts['cancelled'] += 1
                continue
            if row['leave_id'] is not None and not c.execute("SELECT 1 FROM leave_requests WHERE id=%s AND status='pending'",(row['leave_id'],)).fetchone():
                c.execute('UPDATE notification_outbox SET cancelled_at=now() WHERE id=%s',(row['id'],))
                counts['cancelled'] += 1
                continue
            if row['family_code'] is not None and not c.execute('SELECT 1 FROM members WHERE id=%s AND code=%s',(row['recipient'],row['family_code'])).fetchone():
                c.execute('UPDATE notification_outbox SET cancelled_at=now() WHERE id=%s',(row['id'],))
                counts['cancelled'] += 1
                continue
            try:
                send(row['recipient'],row['message'])
            except TelegramError as exc:
                attempts = row['attempts'] + 1
                # User may not have started the bot yet, or may have blocked it.
                delay = max(900 if exc.code in (400,403) else 0, retry_delay(attempts,exc.retry_after))
                c.execute('UPDATE notification_outbox SET attempts=%s, available_at=now()+%s, last_error=%s WHERE id=%s',
                          (attempts,timedelta(seconds=delay),str(exc),row['id']))
                counts['retry'] += 1
            else:
                c.execute('UPDATE notification_outbox SET sent_at=now(), last_error=NULL WHERE id=%s',(row['id'],))
                counts['sent'] += 1
    return counts
