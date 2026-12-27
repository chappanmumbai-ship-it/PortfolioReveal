CREATE TABLE IF NOT EXISTS organisations (
  id uuid PRIMARY KEY,
  name text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS users (
  id uuid PRIMARY KEY,
  email text NOT NULL UNIQUE,
  password_hash text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS memberships (
  organisation_id uuid NOT NULL REFERENCES organisations(id),
  user_id uuid NOT NULL REFERENCES users(id),
  role text NOT NULL,
  PRIMARY KEY (organisation_id, user_id)
);

CREATE TABLE IF NOT EXISTS portfolios (
  id uuid PRIMARY KEY,
  organisation_id uuid NOT NULL REFERENCES organisations(id),
  name text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('leaf', 'tree')),
  base_currency char(3) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS portfolio_members (
  parent_id uuid NOT NULL REFERENCES portfolios(id),
  child_id uuid NOT NULL REFERENCES portfolios(id),
  member_weight numeric(12, 8) NOT NULL DEFAULT 1,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (parent_id, child_id)
);

CREATE TABLE IF NOT EXISTS custody_accounts (
  id uuid PRIMARY KEY,
  portfolio_id uuid NOT NULL REFERENCES portfolios(id),
  label text NOT NULL,
  broker_name text NOT NULL DEFAULT '',
  market_code char(2) NOT NULL,
  account_mask text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ingestion_jobs (
  id uuid PRIMARY KEY,
  organisation_id uuid NOT NULL REFERENCES organisations(id),
  portfolio_id uuid NOT NULL REFERENCES portfolios(id),
  account_id uuid REFERENCES custody_accounts(id),
  status text NOT NULL,
  filename text NOT NULL,
  media_type text NOT NULL,
  storage_key text NOT NULL,
  detected_format text,
  as_of_date date,
  confidence numeric(4, 3),
  error_code text,
  error_detail text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS proposed_positions (
  id uuid PRIMARY KEY,
  job_id uuid NOT NULL REFERENCES ingestion_jobs(id),
  line_no int NOT NULL,
  symbol text,
  exchange text,
  isin text,
  cusip text,
  sedol text,
  name text,
  quantity numeric(28, 10),
  native_currency char(3),
  average_cost numeric(24, 8),
  price numeric(24, 8),
  market_value numeric(24, 8),
  asset_class_hint text,
  sector_hint text,
  confidence numeric(4, 3) NOT NULL,
  warnings text[] NOT NULL DEFAULT '{}',
  source_ref jsonb NOT NULL DEFAULT '{}'::jsonb,
  user_edited boolean NOT NULL DEFAULT false
);

CREATE TABLE IF NOT EXISTS proposed_tags (
  proposal_id uuid NOT NULL REFERENCES proposed_positions(id) ON DELETE CASCADE,
  tag_key text NOT NULL,
  tag_value text NOT NULL,
  PRIMARY KEY (proposal_id, tag_key)
);

CREATE TABLE IF NOT EXISTS position_versions (
  id uuid PRIMARY KEY,
  account_id uuid NOT NULL REFERENCES custody_accounts(id),
  as_of_date date NOT NULL,
  version int NOT NULL,
  loaded_at timestamptz NOT NULL DEFAULT now(),
  ingestion_job_id uuid NOT NULL REFERENCES ingestion_jobs(id),
  is_latest boolean NOT NULL,
  created_by uuid NOT NULL,
  UNIQUE (account_id, as_of_date, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS position_versions_latest
  ON position_versions (account_id, as_of_date)
  WHERE is_latest;

CREATE TABLE IF NOT EXISTS positions (
  id uuid PRIMARY KEY,
  version_id uuid NOT NULL REFERENCES position_versions(id),
  line_no int NOT NULL,
  raw_symbol text,
  raw_exchange text,
  raw_isin text,
  raw_cusip text,
  raw_sedol text,
  raw_name text,
  quantity numeric(28, 10) NOT NULL,
  native_currency char(3) NOT NULL,
  average_cost numeric(24, 8),
  price numeric(24, 8),
  market_value numeric(24, 8),
  asset_class_hint text,
  sector_hint text,
  resolution_status text NOT NULL,
  holding_key text NOT NULL,
  source_ref jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS position_tags (
  position_id uuid NOT NULL REFERENCES positions(id),
  tag_key text NOT NULL,
  tag_value text NOT NULL,
  PRIMARY KEY (position_id, tag_key)
);

CREATE TABLE IF NOT EXISTS holding_tag_overlays (
  id uuid PRIMARY KEY,
  organisation_id uuid NOT NULL REFERENCES organisations(id),
  account_id uuid NOT NULL REFERENCES custody_accounts(id),
  holding_key text NOT NULL,
  tag_key text NOT NULL,
  tag_value text NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  updated_by uuid NOT NULL,
  UNIQUE (account_id, holding_key, tag_key)
);

CREATE TABLE IF NOT EXISTS audit_events (
  id uuid PRIMARY KEY,
  organisation_id uuid NOT NULL,
  actor_id uuid NOT NULL,
  action text NOT NULL,
  subject_id uuid,
  at timestamptz NOT NULL DEFAULT now(),
  metadata jsonb NOT NULL DEFAULT '{}'::jsonb
);
