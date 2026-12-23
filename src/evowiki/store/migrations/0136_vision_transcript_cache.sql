create table if not exists vision_transcript (
  user_id           text not null,
  sha256            text not null,
  vision_model_key  text not null,
  prompt_version    text not null,
  visibility        text not null default 'chat',
  forget_generation bigint not null default 0,
  payload           jsonb not null,
  created_at        timestamptz not null default now(),
  last_accessed_at  timestamptz not null default now(),
  expires_at        timestamptz not null,
  primary key (user_id, sha256, vision_model_key, prompt_version, visibility, forget_generation)
);

create index if not exists ix_vision_transcript_expires
  on vision_transcript (expires_at);

create index if not exists ix_vision_transcript_user_sha_latest
  on vision_transcript (user_id, sha256, prompt_version, visibility, forget_generation, last_accessed_at desc);

create index if not exists ix_vision_transcript_user_fgen
  on vision_transcript (user_id, forget_generation);

create table if not exists vision_transcript_ref (
  user_id           text not null,
  source_id         text not null,
  page_key          integer not null,
  sha256            text not null,
  vision_model_key  text not null,
  prompt_version    text not null,
  visibility        text not null,
  forget_generation bigint not null,
  updated_at        timestamptz not null default now(),
  primary key (
    user_id, source_id, page_key,
    sha256, vision_model_key, prompt_version, visibility, forget_generation
  ),
  foreign key (user_id, sha256, vision_model_key, prompt_version, visibility, forget_generation)
    references vision_transcript (user_id, sha256, vision_model_key, prompt_version, visibility, forget_generation)
    on delete cascade
);

create index if not exists ix_vision_transcript_ref_source_page
  on vision_transcript_ref (user_id, source_id, page_key, updated_at desc);

create index if not exists ix_vision_transcript_ref_target
  on vision_transcript_ref (user_id, sha256, vision_model_key, prompt_version, visibility, forget_generation);

create table if not exists vision_transcript_evict_epoch (
  user_id    text not null,
  source_id  text not null default '',
  epoch      bigint not null default 0,
  updated_at timestamptz not null default now(),
  primary key (user_id, source_id)
);
