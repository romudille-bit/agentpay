-- route_picks: the provider each paid verified_route call recommended.
--
-- The prober reads the last week of these and pays each one, so a pick a buyer
-- received carries delivery evidence by the next sweep. No payer is stored.
-- Written in batches by the gateway (held in memory, flushed with the rollup
-- loop); read only through the gateway's secret-gated /v1/prober/picks.
--
-- Apply once in the Supabase SQL Editor. No read policy: the picks are the
-- paid answer, so only the gateway's secret key may read them.

CREATE TABLE IF NOT EXISTS route_picks (
    id          bigserial   PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now(),
    need        text        NOT NULL DEFAULT '',
    url         text        NOT NULL,
    pick        jsonb       NOT NULL DEFAULT '{}'::jsonb   -- name, pay_to, price_usd, network, call shape
);

CREATE INDEX IF NOT EXISTS route_picks_created_at_idx ON route_picks (created_at DESC);

ALTER TABLE route_picks ENABLE ROW LEVEL SECURITY;
