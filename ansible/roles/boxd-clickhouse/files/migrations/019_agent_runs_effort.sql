-- The reasoning effort a coding agent session was started with, '' for the agent's own default
-- and for every row from before.

ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS effort LowCardinality(String) DEFAULT '' AFTER model;
