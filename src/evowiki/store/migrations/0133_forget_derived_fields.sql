do $$
begin
  lock table assistant_entry in share row exclusive mode;
  alter table assistant_entry disable trigger assistant_entry_append_only;
  -- An unrelated failed request may still hold the ordinary write fence.
  alter table assistant_entry disable trigger memory_entry_write_fence;

  -- 0115 indexes each entry's actual turn (the assistant message has its
  -- own message_id). Require both the old redaction shape and evidence that
  -- the same user's committed forget covered that turn. The per-turn audit
  -- also covers requests predating the durable frontier.
  with targets as (
    select e.entry_id, min(r.request_id) as rid
    from assistant_entry e
    join assistant_session s using (session_id)
    join memory_dependency d on d.user_id = s.user_id and d.owner = 'entry:' || e.entry_id
      and d.source = 'session:' || e.session_id and starts_with(d.target, 'turn:' || e.session_id || '/')
    join forget_request r on r.user_id = s.user_id and r.state = 'committed'
    where (
      (e.type = 'assistant' and e.payload->>'text' = '这条回答引用了已删除的会话内容，已移除'
        and e.payload ?| array['intermediate','sources'])
      or (e.type = 'tool' and e.payload->>'content' = '（引用了已删除的会话内容，已移除）'
        and e.payload->'args' = '{}'::jsonb and e.payload->>'summary' = ''
        and e.payload ?| array['visual','memory_delta','sources'])
    ) and (
      exists (select from forget_frontier f where f.request_id = r.request_id and f.node = d.target)
      or exists (select from forget_audit a where a.request_id = r.request_id
                 and a.step = 'memory_episode ' || substr(d.target, 6))
    )
    group by e.entry_id
  ), cleaned as (
    update assistant_entry e
    set payload = e.payload - case when e.type = 'assistant'
      then array['intermediate','sources'] else array['visual','memory_delta','sources'] end
    from targets t where e.entry_id = t.entry_id
    returning t.rid
  )
  insert into forget_audit(request_id, step, rows)
    select rid, 'migration:0133:derived_fields', count(*) from cleaned group by rid;

  alter table assistant_entry enable trigger memory_entry_write_fence;
  alter table assistant_entry enable trigger assistant_entry_append_only;
end $$;
