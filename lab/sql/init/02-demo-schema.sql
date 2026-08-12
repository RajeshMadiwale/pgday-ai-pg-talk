-- Minimal storefront used to produce a realistic lock convoy.
CREATE SCHEMA IF NOT EXISTS shop;

CREATE TABLE shop.inventory (
    sku         text PRIMARY KEY,
    reserved    integer     NOT NULL DEFAULT 0,
    on_hand     integer     NOT NULL DEFAULT 100,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO shop.inventory (sku, reserved, on_hand)
SELECT format('SKU-%s', g), 0, 500
FROM generate_series(1, 25) AS g;

CREATE TABLE shop.orders (
    id          bigserial PRIMARY KEY,
    sku         text        NOT NULL REFERENCES shop.inventory (sku),
    quantity    integer     NOT NULL,
    status      text        NOT NULL DEFAULT 'pending',
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- The only secondary index leads with sku. Nothing indexes status, which is
-- what the daily report filters on, so its plan really does end up as a
-- sequential scan. The advice the lab gives is therefore true, not staged.
CREATE INDEX orders_sku_created_idx ON shop.orders (sku, created_at DESC);

INSERT INTO shop.orders (sku, quantity, status, created_at)
SELECT format('SKU-%s', 1 + (g % 25)),
       1 + (g % 5),
       (ARRAY['pending', 'shipped', 'shipped', 'cancelled'])[1 + (g % 4)],
       now() - make_interval(secs => g * 7)
FROM generate_series(1, 60000) AS g;

-- Autovacuum is switched off on this table on purpose: the dead rows created
-- below must still be there when the demo runs, so the vacuum recommendation
-- is based on live statistics rather than on a hard-coded message.
ALTER TABLE shop.orders SET (autovacuum_enabled = false);

UPDATE shop.orders SET quantity = quantity WHERE id % 5 = 0;
ANALYZE shop.orders;

-- The statement the daily report runs. It filters on status, which no index
-- covers, and aggregates the recent window. Keep this in sync with
-- tools.REPORT_QUERY, which is the literal form the validator EXPLAINs.
CREATE FUNCTION shop.report_statement()
RETURNS text
LANGUAGE sql
IMMUTABLE
AS $$
SELECT $sql$SELECT o.sku, count(*) AS orders, coalesce(sum(o.quantity), 0) AS units
FROM shop.orders o
WHERE o.status = 'pending'
  AND o.created_at >= now() - interval '30 days'
GROUP BY o.sku
ORDER BY units DESC$sql$;
$$;

-- The slow-query incident: a real report that keeps re-running the statement
-- above for two and a half minutes. The runtime is deliberate so the stage
-- timing is deterministic, but the plan, the scan and the bloat are real.
CREATE FUNCTION shop.daily_sales_report()
RETURNS TABLE (sku text, orders bigint, units bigint)
LANGUAGE plpgsql
AS $$
DECLARE
    deadline timestamptz := clock_timestamp() + interval '150 seconds';
BEGIN
    WHILE clock_timestamp() < deadline LOOP
        PERFORM o.sku, count(*) AS orders, coalesce(sum(o.quantity), 0) AS units
        FROM shop.orders o
        WHERE o.status = 'pending'
          AND o.created_at >= now() - interval '30 days'
        GROUP BY o.sku;
        -- Yield between scans so the local model remains responsive while the
        -- real PostgreSQL statement stays active for deterministic stage timing.
        PERFORM pg_sleep(0.05);
    END LOOP;

    RETURN QUERY
    SELECT o.sku, count(*), coalesce(sum(o.quantity), 0)::bigint
    FROM shop.orders o
    WHERE o.status = 'pending'
      AND o.created_at >= now() - interval '30 days'
    GROUP BY o.sku
    ORDER BY 3 DESC;
END;
$$;
REVOKE ALL ON FUNCTION shop.report_statement() FROM PUBLIC;
REVOKE ALL ON FUNCTION shop.daily_sales_report() FROM PUBLIC;

-- Two application identities so the guardrail can reason about who holds the lock.
CREATE ROLE checkout_migrator LOGIN PASSWORD 'demo_migrator';
CREATE ROLE checkout_app      LOGIN PASSWORD 'demo_checkout';

GRANT USAGE ON SCHEMA shop TO checkout_migrator, checkout_app;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA shop TO checkout_migrator, checkout_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA shop TO checkout_migrator, checkout_app;
GRANT EXECUTE ON FUNCTION shop.daily_sales_report() TO checkout_app;
GRANT EXECUTE ON FUNCTION shop.report_statement() TO checkout_app;
