create or replace function evowiki_index_memory_entry(sid text, eid text, n bigint, typ text, p jsonb)
returns void language plpgsql as $$
declare uid text; mid text; dst text; ref text; x jsonb;
begin
  select user_id into uid from assistant_session where session_id=sid;
  if uid is null then return; end if;
  delete from memory_dependency where user_id=uid and owner='entry:' || eid;
  if typ='user' then mid:=p->>'message_id';
  elsif typ='assistant' then
    select payload->>'message_id' into mid from assistant_entry
      where session_id=sid and seq<n and type='user' order by seq desc limit 1;
  else mid:=p->>'message_id'; end if;
  if mid is null then return; end if;
  dst:='turn:' || sid || '/' || mid;
  if typ in ('user','assistant') then
    insert into memory_dependency values(uid,'message:' || sid || '/' || (p->>'message_id'),dst,'entry:' || eid)
      on conflict do nothing;
  end if;
  insert into memory_dependency values(uid,'session:' || sid,dst,'entry:' || eid)
    on conflict do nothing;
  insert into memory_dependency values(uid,dst,'ep:' || sid || '/' || mid,'entry:' || eid)
    on conflict do nothing;
  if typ in ('user','assistant') then
    insert into memory_dependency values(uid,dst,'message:' || sid || '/' || (p->>'message_id'),'entry:' || eid)
      on conflict do nothing;
  end if;
  if typ='assistant' then
    for x in select value from jsonb_array_elements(coalesce(p->'recalled','[]')) loop
      if x->>'deleted'='true' then continue; end if;
      if x->>'id' is not null then
        insert into memory_dependency values(uid,x->>'id',dst,'entry:' || eid) on conflict do nothing;
      end if;
      for ref in select jsonb_array_elements_text(coalesce(x->'source_nodes','[]')) loop
        insert into memory_dependency values(uid,ref,dst,'entry:' || eid) on conflict do nothing;
      end loop;
    end loop;
  elsif typ='tool' and p->>'name' in ('search_memory','read_past_turn','read_memory') then
    for ref in select jsonb_array_elements_text(coalesce(p->'memory_ids','[]')) loop
      insert into memory_dependency values(uid,ref,dst,'entry:' || eid) on conflict do nothing;
    end loop;
    ref:=p->'args'->>'memory_id';
    if ref is not null then
      insert into memory_dependency values(uid,ref,dst,'entry:' || eid) on conflict do nothing;
    end if;
    if p->'args'->>'session_id' is not null and p->'args'->>'message_id' is not null then
      ref:='ep:' || (p->'args'->>'session_id') || '/' || (p->'args'->>'message_id');
      insert into memory_dependency values(uid,ref,dst,'entry:' || eid) on conflict do nothing;
    end if;
    for ref in select jsonb_array_elements_text(coalesce(p->'sources_sessions','[]')) loop
      insert into memory_dependency values(uid,'session:' || ref,dst,'entry:' || eid) on conflict do nothing;
    end loop;
  end if;
  if typ='tool' then
    for ref in select jsonb_array_elements_text(coalesce(p->'source_nodes','[]')) loop
      insert into memory_dependency values(uid,ref,dst,'entry:' || eid) on conflict do nothing;
    end loop;
  end if;
end $$;


do $$
begin
  lock table assistant_entry in share row exclusive mode;
  perform evowiki_index_memory_entry(session_id,entry_id,seq,type,payload)
    from assistant_entry where type='tool' and payload->>'name'='read_memory' order by session_id,seq;

  -- the copies an earlier redaction left in rows it had already emptied (as 0133)
  alter table assistant_entry disable trigger assistant_entry_append_only;
  alter table assistant_entry disable trigger memory_entry_write_fence;
  update assistant_entry set payload = payload - 'prefix_messages'
    where type='assistant' and payload->>'text'='这条回答引用了已删除的会话内容，已移除' and payload ? 'prefix_messages';
  update assistant_entry set payload = payload - 'sources_sessions'
    where type='tool' and payload->>'content'='（引用了已删除的会话内容，已移除）' and payload->'args'='{}'::jsonb
      and payload ? 'sources_sessions';
  alter table assistant_entry enable trigger memory_entry_write_fence;
  alter table assistant_entry enable trigger assistant_entry_append_only;
end $$;

create or replace function dream_session_dirty() returns trigger language plpgsql as $$
begin
  if new.type in ('assistant','rating','compaction') then
    update dream_summary d set dirty=true from assistant_session s
      where s.session_id=new.session_id and d.user_id=s.user_id and (d.kind,d.key) in
      (select kind,key from dream_source where user_id=s.user_id and source_id='session:'||new.session_id);
  end if;
  return new;
end $$;
create or replace function dream_item_dirty() returns trigger language plpgsql as $$
begin
  update dream_summary set dirty=true where user_id=old.user_id and (kind,key) in
    (select kind,key from dream_source where user_id=old.user_id and source_id='item:'||old.item_id);
  return old;
end $$;
drop table dream_pending;
drop table memory_conflict;
drop table memory_conflict_scan;
delete from memory_dependency where source like 'dream:anchor:%' or target like 'dream:anchor:%';
delete from dream_source where kind='anchor';
delete from dream_summary where kind='anchor';

-- cards of the removed fact and conflict flows that still waited for his answer: nothing can run them
update agent_action set status = 'rejected', decided_at = now()
  where status = 'proposed' and kind in ('profile_fact','profile_forget','memory_conflict_resolve');
