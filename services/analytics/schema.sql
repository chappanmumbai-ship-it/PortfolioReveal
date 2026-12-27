CREATE TABLE IF NOT EXISTS fx_rates (
  rate_date date NOT NULL,
  base char(3) NOT NULL,
  quote char(3) NOT NULL,
  rate numeric(20, 10) NOT NULL,
  source text NOT NULL,
  PRIMARY KEY (rate_date, base, quote, source)
);

CREATE TABLE IF NOT EXISTS fund_constituents (
  fund_key text NOT NULL,
  as_of_date date NOT NULL,
  constituent_key text NOT NULL,
  constituent_name text NOT NULL,
  weight numeric(12, 8) NOT NULL,
  sector text,
  industry text,
  country char(2),
  currency char(3),
  PRIMARY KEY (fund_key, as_of_date, constituent_key)
);

CREATE TABLE IF NOT EXISTS analytics_limits (
  id uuid PRIMARY KEY,
  organisation_id uuid NOT NULL,
  portfolio_id uuid NOT NULL,
  metric text NOT NULL,
  dimension text NOT NULL,
  tag_key text,
  bucket_key text,
  operator text NOT NULL,
  threshold numeric(12, 8) NOT NULL,
  enabled boolean NOT NULL DEFAULT true,
  updated_at timestamptz NOT NULL DEFAULT now()
);
