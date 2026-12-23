alter table memory_autodream_state
  add column if not exists watermark_session_id text not null default '';
