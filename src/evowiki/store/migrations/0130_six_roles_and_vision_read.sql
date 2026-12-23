alter table usage_record drop constraint if exists usage_record_grp_check;
alter table usage_record add constraint usage_record_grp_check
  check (grp in (
    'page', 'assistant', 'planner', 'vision',
    'curator', 'diagnostic', 'review', 'other', 'proactive', 'rsi'
  ));

alter table source_page_read drop constraint if exists source_page_read_by_check;
alter table source_page_read add constraint source_page_read_by_check
  check (by in ('local', 'claude', 'vision'));
