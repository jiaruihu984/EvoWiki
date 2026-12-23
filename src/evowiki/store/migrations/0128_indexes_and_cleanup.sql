create index if not exists llm_request_system_hash_idx on llm_request (system_hash);
create index if not exists llm_request_prompt_hash_idx on llm_request (prompt_hash);
create index if not exists agent_step_call_id_idx on agent_step (call_id);

create index if not exists bot_suggestion_trigger_id_idx on bot_suggestion (trigger_id);
create index if not exists agent_action_trigger_id_idx on agent_action (trigger_id);
create index if not exists bot_run_trigger_id_idx on bot_run (trigger_id);

create index if not exists wiki_event_user_type_idx on wiki_event (user_id, type);
create index if not exists aspect_event_user_type_idx on aspect_event (user_id, type);

drop table if exists content_active cascade;
drop table if exists segment_embedding cascade;
drop table if exists content_snapshot cascade;
drop table if exists extractor_version cascade;
