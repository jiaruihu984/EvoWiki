create table if not exists memory_file (
  user_id    text not null,
  slug       text not null,
  kind       text not null check (kind in ('index', 'topic')),
  title      text not null default '',
  content    text not null,
  version    integer not null default 1 check (version >= 1),
  sha256     text not null,
  updated_by text not null check (updated_by in ('user', 'autodream', 'migration', 'forget')),
  updated_at timestamptz not null default now(),
  primary key (user_id, slug)
);

create index if not exists memory_file_user_kind_idx
  on memory_file (user_id, kind, updated_at desc);

create table if not exists memory_migration (
  user_id         text not null,
  vault_id        text not null,
  status          text not null check (status in ('previewed', 'completed', 'conflict', 'rolled_back')),
  source_version  text not null default '',
  target_baseline text not null default '',
  marker_sha256   text not null default '',
  preview_json    jsonb not null default '{}'::jsonb,
  updated_at      timestamptz not null default now(),
  primary key (user_id, vault_id)
);

create table if not exists memory_forget_gen (
  user_id    text primary key,
  gen        bigint not null default 0,
  updated_at timestamptz not null default now()
);

create table if not exists memory_autodream_state (
  user_id            text primary key,
  last_run_at        timestamptz,
  watermark_seq      bigint not null default 0,
  watermark_at       timestamptz,
  running_run_id     text,
  running_started_at timestamptz,
  last_status        text not null default 'idle',
  last_error         text not null default '',
  updated_at         timestamptz not null default now()
);

create table if not exists assistant_prepared_compact (
  session_id        text primary key,
  user_id           text not null,
  old_epoch         integer not null,
  up_to_message_id  text not null,
  session_version   integer not null,
  forget_generation bigint not null default 0,
  payload           jsonb not null,
  active_skills     jsonb not null default '[]'::jsonb,
  created_at        timestamptz not null default now()
);

create index if not exists assistant_prepared_compact_user_idx
  on assistant_prepared_compact (user_id, created_at desc);
