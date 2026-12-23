do $$
declare
  stale constant text[] := array[
    'H1.card',
    'H5.assistant.read_keep_calls',
    'H5.assistant.read_stub_over',
    'H5.deep.keep_reads',
    'H5.deep.stub_over',
    'H8.deep.spec.plan',
    'H10.assistant.turn.thinking',
    'H10.assistant.turn.tier',
    'H10.deep.plan.thinking',
    'H10.deep.plan.tier',
    'H10.deep.write.thinking',
    'H10.deep.write.tier',
    'H10.forge.code.thinking',
    'H10.forge.code.tier',
    'H3.assistant.forget_about_me',
    'H3.assistant.read_memory_conflicts',
    'H3.assistant.read_rules',
    'H3.assistant.remember_about_me',
    'H3.assistant.remember_preference',
    'H3.assistant.resolve_memory_conflict'];
  reason constant text := '0139：这一项设置对应的步骤或工具已经没有了，已移除';
  r record;
  v integer;
begin
  -- he had turned a remembering tool off: the one tool that replaced them stays off
  for r in select distinct on (user_id) * from harness_value h
            where key in ('H3.assistant.remember_about_me', 'H3.assistant.remember_preference')
              and value = 'false'::jsonb
              and not exists (select 1 from harness_value x
                               where x.user_id = h.user_id and x.key = 'H3.assistant.remember')
            order by user_id, key
  loop
    select coalesce(max(version), 0) + 1 into v from harness_version where user_id = r.user_id;
    insert into harness_version (user_id, version, key, before, after, source, why, created_at)
    values (r.user_id, v, 'H3.assistant.remember', null, r.value, r.source, reason, now());
    insert into harness_value (user_id, key, value, source, version, updated_at)
    values (r.user_id, 'H3.assistant.remember', r.value, r.source, v, now());
  end loop;
  -- a hook step named a model tier; it names a role now, and `read_rules` is `read_memory`
  for r in select h.*, (
              select jsonb_agg((e.step - 'tier') || jsonb_build_object(
                       'area', coalesce(e.step->>'area', case e.step->>'tier'
                                 when 'fast' then 'background'
                                 else replace(split_part(h.key, '.', 2), 'deep', 'page') end),
                       'tools', coalesce((select jsonb_agg(case when t.name = 'read_rules' then 'read_memory' else t.name end
                                                           order by t.n)
                                            from jsonb_array_elements_text(e.step->'tools') with ordinality t(name, n)
                                           where t.name <> 'read_rules' or not e.step->'tools' ? 'read_memory'),
                                          '[]'::jsonb)) order by e.n)
                from jsonb_array_elements(h.value) with ordinality e(step, n)) as steps
             from harness_value h
            where (key like 'H9.%' or key like 'H11.%') and jsonb_typeof(value) = 'array'
              and jsonb_path_exists(value, '$[*] ? (exists(@.tier) || exists(@.tools[*] ? (@ == "read_rules")))')
            order by user_id, key for update of h
  loop
    select coalesce(max(version), 0) + 1 into v from harness_version where user_id = r.user_id;
    insert into harness_version (user_id, version, key, before, after, source, why, created_at)
    values (r.user_id, v, r.key, r.value, r.steps, r.source, '0139：步骤按角色选模型，不再按档位', now());
    update harness_value set value = r.steps, version = v, updated_at = now()
     where user_id = r.user_id and key = r.key;
  end loop;
  for r in select * from harness_value where key = any(stale) order by user_id, key for update
  loop
    select coalesce(max(version), 0) + 1 into v from harness_version where user_id = r.user_id;
    insert into harness_version (user_id, version, key, before, after, source, why, created_at)
    values (r.user_id, v, r.key, r.value, null, 'rollback', reason, now());
    delete from harness_value where user_id = r.user_id and key = r.key;
    raise notice '0139 %: harness setting % removed (was %)', r.user_id, r.key,
      left(r.value #>> '{}', 80);
  end loop;
end $$;
