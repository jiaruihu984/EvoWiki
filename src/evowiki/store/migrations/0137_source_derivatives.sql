alter table source_item add column grading_revision integer not null default 0;
alter table source_item_mark add column grading_revision integer not null default 0;
alter table source_item_mark add column source_id text;
update source_item_mark m set source_id = i.source_id
from source_item i where m.user_id = i.user_id and m.item_id = i.item_id;
create index source_item_mark_source on source_item_mark (user_id, source_id, item_id);

-- Previously removed materials no longer appear in the forget picker. Only remove
-- derivatives attributable to a deleted source. Leave unidentifiable legacy marks alone.
delete from source_item_mark m using source s
where m.user_id = s.user_id and m.source_id = s.source_id and s.deleted_at is not null;
delete from source_item i using source s
where i.user_id = s.user_id and i.source_id = s.source_id and s.deleted_at is not null;

with detached as (
    delete from vision_transcript_ref r using source s
    where r.user_id = s.user_id and r.source_id = s.source_id and s.deleted_at is not null
    returning r.*
)
delete from vision_transcript t using detached d
where (t.user_id, t.sha256, t.vision_model_key, t.prompt_version, t.visibility, t.forget_generation)
    = (d.user_id, d.sha256, d.vision_model_key, d.prompt_version, d.visibility, d.forget_generation)
  and not exists (
    select 1 from vision_transcript_ref r
    left join source s on s.user_id = r.user_id and s.source_id = r.source_id
    where (r.user_id, r.sha256, r.vision_model_key, r.prompt_version, r.visibility, r.forget_generation)
        = (t.user_id, t.sha256, t.vision_model_key, t.prompt_version, t.visibility, t.forget_generation)
      and s.deleted_at is null
  );
