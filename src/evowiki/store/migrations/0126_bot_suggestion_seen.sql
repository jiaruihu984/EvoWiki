alter table bot_suggestion add column seen boolean not null default false;
update bot_suggestion set seen = true where status in ('shown', 'accepted', 'not_interested', 'done');
