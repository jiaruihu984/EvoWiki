alter table source_chunk add column embedding_windowed boolean not null default false;
create index source_chunk_windowed_source_idx on source_chunk (source_id) where embedding_windowed;

-- Embedding state changes independently of chunk text. A separate version
-- keeps the lexical cache warm during indexing.
alter table source add column embedding_search_version bigint not null default 0;

create function source_embedding_coverage_updated() returns trigger language plpgsql as $$
begin
    update source set embedding_search_version = nextval('source_search_version_seq')
    where source_id in (
        select n.source_id from new_chunks n join old_chunks o using (chunk_id)
        where (n.embedding is null, n.embedder_id, n.model_version, n.dim, n.embedding_windowed)
             is distinct from
              (o.embedding is null, o.embedder_id, o.model_version, o.dim, o.embedding_windowed)
    );
    return null;
end $$;

create trigger source_embedding_coverage_update after update on source_chunk
referencing old table as old_chunks new table as new_chunks
for each statement execute function source_embedding_coverage_updated();
