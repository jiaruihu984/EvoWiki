update usage_settings set models = (models - 'reasoning')
    || case when models ? 'assistant' then jsonb_build_object(
           'page', models -> 'assistant', 'background', models -> 'assistant',
           'rsi', models -> 'assistant')
       else '{}'::jsonb end
    || case when models ? 'reasoning' then jsonb_build_object(
           'page.reasoning', models -> 'reasoning', 'assistant.reasoning', models -> 'reasoning',
           'background.reasoning', models -> 'reasoning', 'rsi.reasoning', models -> 'reasoning')
       else '{}'::jsonb end
where models ? 'assistant' or models ? 'reasoning';
