CREATE SCHEMA IF NOT EXISTS fishhelper;
CREATE SCHEMA IF NOT EXISTS fishhelper_graph;

CREATE TABLE IF NOT EXISTS fishhelper.tasks (
    id uuid PRIMARY KEY,
    request_id uuid UNIQUE NOT NULL,
    query text NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'running', 'waiting', 'completed', 'failed')),
    interrupt jsonb,
    answer jsonb,
    report jsonb,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS fishhelper_consume_tasks
    ON fishhelper.tasks (created_at, id) WHERE status IN ('queued', 'running');

ALTER TABLE fishhelper.tasks ADD COLUMN IF NOT EXISTS source_mode text CHECK (source_mode IN ('demo','live'));
ALTER TABLE fishhelper.tasks ADD COLUMN IF NOT EXISTS browser_platforms jsonb NOT NULL DEFAULT '[]';
ALTER TABLE fishhelper.tasks ADD COLUMN IF NOT EXISTS crawl_platforms jsonb NOT NULL DEFAULT '[]';
ALTER TABLE fishhelper.tasks ADD COLUMN IF NOT EXISTS render_search boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS fishhelper.samples (
    id text PRIMARY KEY,
    document jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS fishhelper.listing_snapshots (
    id text PRIMARY KEY,
    platform text NOT NULL CHECK (platform IN ('xianyu', '1688')),
    listing_id text NOT NULL,
    observed_at timestamptz NOT NULL,
    document jsonb NOT NULL
);

CREATE INDEX IF NOT EXISTS fishhelper_latest_listing_snapshots
    ON fishhelper.listing_snapshots (platform, listing_id, observed_at DESC, id DESC);

-- Store a pair once, with immutable evidence. Only current snapshots can activate it.
CREATE TABLE IF NOT EXISTS fishhelper.category_aliases (
    name_a text NOT NULL,
    name_b text NOT NULL,
    evidence_a text NOT NULL REFERENCES fishhelper.listing_snapshots(id) ON DELETE CASCADE,
    evidence_b text NOT NULL REFERENCES fishhelper.listing_snapshots(id) ON DELETE CASCADE,
    model text NOT NULL,
    similarity real NOT NULL CHECK (similarity BETWEEN 0 AND 1),
    verified_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (name_a, name_b),
    CHECK (name_a <> name_b AND evidence_a <> evidence_b)
);

CREATE TABLE IF NOT EXISTS fishhelper.listing_galleries (
    snapshot_id text PRIMARY KEY REFERENCES fishhelper.listing_snapshots(id) ON DELETE CASCADE,
    image_urls jsonb NOT NULL CHECK (jsonb_array_length(image_urls) BETWEEN 1 AND 10),
    collected_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS fishhelper.product_findings (
    snapshot_id text NOT NULL REFERENCES fishhelper.listing_snapshots(id),
    field_name text NOT NULL,
    evidence jsonb NOT NULL,
    task_id uuid NOT NULL REFERENCES fishhelper.tasks(id),
    PRIMARY KEY (snapshot_id, field_name)
);
CREATE INDEX IF NOT EXISTS fishhelper_findings_by_field ON fishhelper.product_findings(field_name);

CREATE TABLE IF NOT EXISTS fishhelper.embeddings (
    kind text NOT NULL CHECK (kind IN ('market', 'knowledge')),
    item_id text NOT NULL,
    model text NOT NULL,
    dimensions integer NOT NULL CHECK (dimensions > 0),
    embedding real[] NOT NULL CHECK (cardinality(embedding) = dimensions),
    PRIMARY KEY (kind, item_id, model, dimensions)
);

CREATE TABLE IF NOT EXISTS fishhelper.knowledge_documents (
    id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    title text NOT NULL,
    source_ref text NOT NULL,
    raw_text text NOT NULL,
    review_status text NOT NULL,
    PRIMARY KEY (id, version)
);

CREATE TABLE IF NOT EXISTS fishhelper.knowledge_chunks (
    document_id text NOT NULL,
    document_version integer NOT NULL,
    position integer NOT NULL,
    section text NOT NULL,
    guidance text NOT NULL,
    example_notes text NOT NULL,
    PRIMARY KEY (document_id, document_version, position),
    FOREIGN KEY (document_id, document_version)
        REFERENCES fishhelper.knowledge_documents (id, version)
);
