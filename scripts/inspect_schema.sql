-- Run against the selected TEST database in pgAdmin. No application rows are read.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '30s';

SELECT current_database() AS database, version() AS server_version,
       current_setting('transaction_read_only') AS read_only;

SELECT version_num FROM public.alembic_version;

SELECT table_name, ordinal_position, column_name, data_type,
       character_maximum_length, numeric_precision, numeric_scale,
       is_nullable, column_default, is_identity
FROM information_schema.columns
WHERE table_schema = 'public'
ORDER BY table_name, ordinal_position;

SELECT t.relname AS table_name, c.conname AS constraint_name, c.contype AS kind,
       c.convalidated AS validated, pg_get_constraintdef(c.oid) AS definition
FROM pg_constraint c
JOIN pg_class t ON t.oid = c.conrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE n.nspname = 'public'
ORDER BY t.relname, c.conname;

SELECT tablename AS table_name, indexname, indexdef
FROM pg_indexes WHERE schemaname = 'public'
ORDER BY tablename, indexname;

ROLLBACK;
