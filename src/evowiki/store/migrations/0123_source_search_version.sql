create sequence source_search_version_seq;
alter table source add column search_version bigint not null default nextval('source_search_version_seq');

create function source_search_inserted() returns trigger language plpgsql as $$
begin
    update source set search_version = nextval('source_search_version_seq')
    where source_id in (select distinct source_id from new_chunks);
    return null;
end $$;
create function source_search_deleted() returns trigger language plpgsql as $$
begin
    update source set search_version = nextval('source_search_version_seq')
    where source_id in (select distinct source_id from old_chunks);
    return null;
end $$;
create function source_search_updated() returns trigger language plpgsql as $$
begin
    update source set search_version = nextval('source_search_version_seq')
    where source_id in (
        select source_id from (
            (select chunk_id, source_id, section_id, ord, page, text from new_chunks
             except select chunk_id, source_id, section_id, ord, page, text from old_chunks)
            union
            (select chunk_id, source_id, section_id, ord, page, text from old_chunks
             except select chunk_id, source_id, section_id, ord, page, text from new_chunks)
        ) changed
    );
    return null;
end $$;
create trigger source_search_insert after insert on source_chunk
referencing new table as new_chunks for each statement execute function source_search_inserted();
create trigger source_search_delete after delete on source_chunk
referencing old table as old_chunks for each statement execute function source_search_deleted();
create trigger source_search_update after update on source_chunk
referencing old table as old_chunks new table as new_chunks
for each statement execute function source_search_updated();
