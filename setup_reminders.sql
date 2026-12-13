-- Run once in Supabase SQL Editor AFTER the updated Render deploy succeeds.
-- In Supabase Vault create two secrets first (names are case-sensitive):
-- famio_app_url = https://your-service.onrender.com (no trailing slash)
-- famio_cron_secret = same value as Render CRON_SECRET
-- No Telegram token or database password is needed here.
CREATE EXTENSION IF NOT EXISTS pg_cron;
CREATE EXTENSION IF NOT EXISTS pg_net;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM vault.decrypted_secrets WHERE name='famio_app_url') OR
     NOT EXISTS (SELECT 1 FROM vault.decrypted_secrets WHERE name='famio_cron_secret') THEN
    RAISE EXCEPTION 'Create famio_app_url and famio_cron_secret in Supabase Vault first';
  END IF;
  IF to_regclass('public.notification_outbox') IS NULL THEN
    RAISE EXCEPTION 'Deploy the updated Famio server first';
  END IF;
END $$;

-- A minute-level job wakes Render only when actual messages are due.
-- Re-running the named schedule updates it, rather than adding a second job.
SELECT cron.schedule('famio-notifications', '* * * * *', $job$
  SELECT net.http_post(
    url := rtrim((SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name='famio_app_url'), '/') || '/internal/notifications',
    headers := jsonb_build_object('Content-Type','application/json',
      'X-Famio-Cron-Secret',(SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name='famio_cron_secret')),
    body := '{}'::jsonb,
    timeout_milliseconds := 90000
  ) WHERE EXISTS (
    SELECT 1 FROM public.notification_outbox
    WHERE sent_at IS NULL AND cancelled_at IS NULL AND available_at<=now() AND expires_at>now()
  );
$job$);

-- Safe diagnostics (no secrets):
-- SELECT jobid,jobname,schedule,active FROM cron.job WHERE jobname='famio-notifications';
-- SELECT count(*) FILTER (WHERE sent_at IS NOT NULL) AS sent,
--        count(*) FILTER (WHERE sent_at IS NULL AND cancelled_at IS NULL AND expires_at>now()) AS pending,
--        count(*) FILTER (WHERE sent_at IS NULL AND cancelled_at IS NULL AND expires_at<=now()) AS expired
-- FROM public.notification_outbox;
-- Stop schedule: SELECT cron.unschedule('famio-notifications');
