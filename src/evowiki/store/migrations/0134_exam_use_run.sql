alter table source_use add column exam_run text;
update source_use u set exam_run = 'legacy'
from source s where s.source_id = u.source_id and s.user_id = u.user_id
  and u.use = 'exam' and s.progress->'exam'->>'state' in ('extracting','failed','done');
