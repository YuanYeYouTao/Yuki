-- #865 cross review: a grant's operations by index vs a full JSON scan.
-- Rerun on a fresh migrated database (yuki init-db), never on production data:
--   cp yuki.db scale.db && sqlite3 scale.db < grant_index_scale.sql
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i < 200000)
INSERT INTO external_agent_operations(id,instance_id,session_id,actor_person_id,work_id,source_json,action,payload_hash,command_json,created_at)
SELECT 'op-'||i,'inst','s','p','w-'||(i%5000),
  CASE WHEN i%4000=0 THEN json_object('grant_id','g-'||(i%3),'work_id','w-'||(i%5000))
       ELSE json_object('work_id','w-'||(i%5000),'origin','tool','brief',hex(randomblob(40))) END,
  'prompt','h','{}','2026-12-17' FROM n;
ANALYZE;
EXPLAIN QUERY PLAN SELECT id FROM external_agent_operations WHERE json_extract(source_json,'$.grant_id')='g-1' AND action IN ('prompt','queue');
.timer on
SELECT count(*) FROM external_agent_operations WHERE json_extract(source_json,'$.grant_id')='g-1' AND action IN ('prompt','queue');
SELECT count(*) FROM external_agent_operations NOT INDEXED WHERE json_extract(source_json,'$.grant_id')='g-1' AND action IN ('prompt','queue');
