create or replace function evowiki_memory_write_fence() returns trigger language plpgsql as $$
declare uid text;
begin
  if public.evowiki_forgetting() then return new; end if;
  if tg_table_name='assistant_entry' then
    if new.type not in ('assistant','tool','compaction','consolidation') then return new; end if;
    select user_id into uid from assistant_session where session_id=new.session_id;
  else uid:=new.user_id; end if;
  perform pg_advisory_xact_lock(hashtextextended('memory:user:' || uid, 0));
  if exists(select from forget_request where user_id=uid and state<>'committed') then
    raise exception 'memory writes paused while forgetting for user %',uid;
  end if;
  return new;
end $$;

create or replace function evowiki_memory_request_fence() returns trigger language plpgsql as $$
begin
  perform pg_advisory_xact_lock(hashtextextended('memory:user:' || new.user_id, 0));
  return new;
end $$;

create or replace function evowiki_memory_dependency_fence() returns trigger language plpgsql as $$
begin
  perform pg_advisory_xact_lock(hashtextextended('memory:user:' || new.user_id, 0));
  return new;
end $$;

create or replace function dream_object_dirty() returns trigger language plpgsql as $$
declare rid text; cid text;
begin
 perform pg_advisory_xact_lock(hashtextextended('memory:user:'||new.user_id, 0));
 if tg_table_name='harness_round' then rid := new.round_id;
 elsif tg_table_name='harness_change' then rid := new.round_id; cid := new.change_id;
 elsif tg_table_name='harness_experience' then
   rid := new.evidence->>'round_id'; cid := new.evidence->>'change_id';
 elsif tg_table_name in ('harness_observation','harness_fast_check') then
   cid := new.change_id;
   select round_id into rid from harness_change where change_id=cid;
 else rid := new.round_id;
 end if;
 update dream_summary set dirty=true where user_id=new.user_id and kind='object'
 and key in (select key from dream_source where user_id=new.user_id and kind='object'
             and source_id in ('round:'||rid,'change:'||cid));
 return new;
end $$;
