-- The whole message queue is opened by the right 'swarm-all' only; '*' in the
-- write scopes no longer implies it. The admin token the installer issued
-- before that gets the right by name, so the owner keeps the view they had.
-- A new install has no token here yet: install.sh issues it with the right.
-- Idempotent: safe to re-run.

UPDATE agent_tokens
SET can_read_scopes = array_append(can_read_scopes, 'swarm-all')
WHERE agent = 'admin'
  AND '*' = ANY(can_write_scopes)
  AND NOT ('swarm-all' = ANY(can_read_scopes));
