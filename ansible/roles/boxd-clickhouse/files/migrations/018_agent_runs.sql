-- Coding agent run history: what happened in each machine's agent sessions, so listing runs
-- never wakes a machine and the history outlives it. The worker pulls these records from the
-- machine's boxd-agentd and writes them here. No prompt and no output: ids, the agent and model,
-- how a turn ended, its error (first 500 characters), times, steps and tokens. Kept 30 days.

CREATE TABLE IF NOT EXISTS agent_runs (
    org_id String,
    user_id String,
    vm_id String,
    vm_name String DEFAULT '',
    seq UInt64,
    -- session_started | turn_finished | session_ended
    kind LowCardinality(String),
    time DateTime64(3),
    session_id String,
    harness LowCardinality(String),
    harness_version String DEFAULT '',
    model String DEFAULT '',
    turn UInt64 DEFAULT 0,
    -- message | queued | by_agent (a run the agent started itself)
    started_by LowCardinality(String) DEFAULT '',
    -- done | interrupted | timeout | max_steps | max_tokens | refused | failed
    reason LowCardinality(String) DEFAULT '',
    error String DEFAULT '',
    started_at DateTime64(3) DEFAULT 0,
    steps UInt32 DEFAULT 0,
    input_tokens UInt64 DEFAULT 0,
    output_tokens UInt64 DEFAULT 0,
    cache_read_tokens UInt64 DEFAULT 0,
    cache_write_tokens UInt64 DEFAULT 0,
    -- session_ended: closed | failed
    state LowCardinality(String) DEFAULT '',
    region LowCardinality(String) DEFAULT '' COMMENT 'The region the machine runs in; empty outside a federation.',
    recorded_at DateTime64(3),
    INDEX idx_user user_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_session session_id TYPE bloom_filter GRANULARITY 4
) ENGINE = ReplacingMergeTree(recorded_at)
ORDER BY (org_id, vm_id, seq, time)
TTL toDateTime(time) + INTERVAL 30 DAY;
