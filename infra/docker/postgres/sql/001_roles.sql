-- Roles (design §3.4, hard rule 5).
--   gt_writer      faults/ harness only: records ground truth
--   gt_reader      eval/scorer only: reads ground truth
--   firebreak_app  API, graph, agents: app/lg/memory schemas, nothing in ground_truth
CREATE ROLE gt_writer LOGIN PASSWORD :'gt_writer_pw';
CREATE ROLE gt_reader LOGIN PASSWORD :'gt_reader_pw';
CREATE ROLE firebreak_app LOGIN PASSWORD :'app_pw';

-- Nothing is reachable through PUBLIC.
REVOKE ALL ON DATABASE firebreak FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE firebreak TO gt_writer, gt_reader, firebreak_app;

CREATE SCHEMA app AUTHORIZATION firebreak_app;
CREATE SCHEMA lg AUTHORIZATION firebreak_app;
CREATE SCHEMA memory AUTHORIZATION firebreak_app;
