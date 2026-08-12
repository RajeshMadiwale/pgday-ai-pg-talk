-- Community PostgreSQL extensions used by the collectors.
-- Server settings (log_lock_waits, deadlock_timeout, pg_stat_statements)
-- are passed on the command line in compose.yaml.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
