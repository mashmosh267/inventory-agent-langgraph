-- LangGraph PostgresSaver 3.2.1 MIGRATIONS 0-9, final schema.
-- https://github.com/langchain-ai/langgraph/blob/main/libs/checkpoint-postgres/langgraph/checkpoint/postgres/base.py
-- Indexes are created transactionally because the tables are new.
create schema inventory_checkpoints;
revoke all on schema inventory_checkpoints from public, anon, authenticated, service_role;

create table inventory_checkpoints.checkpoint_migrations (v integer primary key);
create table inventory_checkpoints.checkpoints (
  thread_id text not null,
  checkpoint_ns text not null default '',
  checkpoint_id text not null,
  parent_checkpoint_id text,
  type text,
  checkpoint jsonb not null,
  metadata jsonb not null default '{}',
  primary key (thread_id, checkpoint_ns, checkpoint_id)
);
create table inventory_checkpoints.checkpoint_blobs (
  thread_id text not null,
  checkpoint_ns text not null default '',
  channel text not null,
  version text not null,
  type text not null,
  blob bytea,
  primary key (thread_id, checkpoint_ns, channel, version)
);
create table inventory_checkpoints.checkpoint_writes (
  thread_id text not null,
  checkpoint_ns text not null default '',
  checkpoint_id text not null,
  task_id text not null,
  idx integer not null,
  channel text not null,
  type text,
  blob bytea not null,
  task_path text not null default '',
  primary key (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
create index checkpoints_thread_id_idx on inventory_checkpoints.checkpoints (thread_id);
create index checkpoint_blobs_thread_id_idx on inventory_checkpoints.checkpoint_blobs (thread_id);
create index checkpoint_writes_thread_id_idx on inventory_checkpoints.checkpoint_writes (thread_id);
insert into inventory_checkpoints.checkpoint_migrations select generate_series(0,9);

alter table inventory_checkpoints.checkpoint_migrations enable row level security;
alter table inventory_checkpoints.checkpoints enable row level security;
alter table inventory_checkpoints.checkpoint_blobs enable row level security;
alter table inventory_checkpoints.checkpoint_writes enable row level security;
revoke all on all tables in schema inventory_checkpoints from public, anon, authenticated, service_role;
