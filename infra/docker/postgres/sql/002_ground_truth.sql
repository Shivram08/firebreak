-- Ground truth (design §3.4). Owned by the admin role so neither client role
-- can alter grants; firebreak_app gets nothing here.
CREATE SCHEMA ground_truth;
REVOKE ALL ON SCHEMA ground_truth FROM PUBLIC;

CREATE TABLE ground_truth.faults (
    run_id           text        NOT NULL,
    fault_id         text        NOT NULL,
    class            text        NOT NULL,
    target           text        NOT NULL,
    mechanism        text        NOT NULL,
    params           jsonb       NOT NULL DEFAULT '{}'::jsonb,
    injected_at      timestamptz NOT NULL,
    cleared_at       timestamptz,
    expected_actions text[]      NOT NULL,
    remediable       boolean     NOT NULL,
    slices           text[]      NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, fault_id, injected_at)
);

GRANT USAGE ON SCHEMA ground_truth TO gt_writer, gt_reader;
GRANT SELECT, INSERT ON ground_truth.faults TO gt_writer;
-- The writer may only stamp cleared_at, never rewrite a label.
GRANT UPDATE (cleared_at) ON ground_truth.faults TO gt_writer;
GRANT SELECT ON ground_truth.faults TO gt_reader;
