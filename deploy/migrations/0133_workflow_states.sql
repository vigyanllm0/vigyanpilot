-- 0129: GOI workflow workspace (server-side Gene of Interest state)
--
-- One row per signed-in user: the selected gene of interest + provenance trail
-- shared across Primer design, BLAST, MSA and the cloning simulator.

CREATE TABLE IF NOT EXISTS workflow_states (
    user_email TEXT PRIMARY KEY,
    name TEXT DEFAULT '',
    symbol TEXT DEFAULT '',
    accession TEXT DEFAULT '',
    organism TEXT DEFAULT '',
    sequence TEXT DEFAULT '',
    source_tool TEXT DEFAULT '',
    provenance TEXT DEFAULT '[]',
    updated_at DOUBLE PRECISION DEFAULT 0
);
