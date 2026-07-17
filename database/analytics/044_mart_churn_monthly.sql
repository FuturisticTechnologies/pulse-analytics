-- ===========================================================================
-- gold.mart_churn_monthly - monthly churn for a NON-CONTRACTUAL business.
--
-- Nobody cancels. A customer simply stops buying, so churn is a judgement:
--   a customer has churned once they have gone longer than their segment's
--   expected repurchase window since their last completed order.
--
-- Rules (full reasoning in docs/kpi-definitions.md, section "Churn"):
--   * Segment  = the customer's highest-spend product category (ties broken
--                alphabetically). Customers with no revenue are excluded.
--   * Window   = gold.churn_window_by_segment.window_days for that segment,
--                falling back to 90 days for an unlisted segment.
--   * Churn date = last completed order date + window. A customer is counted
--                as churned in the calendar month their churn date falls in.
--   * Anchored to gold.analysis_window.as_of_date: a churn date after the
--                as-of date has not happened yet, so it is not counted, and no
--                month after the as-of month is produced.
--   * Churn is counted ONCE, at the churn date. A customer who later returns
--                is not netted back out; they are simply active again. This
--                is stated rather than hidden because it is one of the
--                judgement calls.
--   * Churn rate = churned in the month / customers active at the start of the
--                month. Active at start = first order before the month and not
--                yet churned by the month's start.
--   * Revenue at risk = the net revenue the churned customers generated in the
--                365 days up to their last order, i.e. the annual value that
--                walked out of the door.
--
-- Grain: one row per activity_month x segment. segment = 'All' is the rollup.
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- The per-segment repurchase windows. Judgement calls, not measurements:
-- review them against the observed gap between purchases before trusting a
-- single number. Changing a window here changes the churn definition, so the
-- change belongs in docs/kpi-definitions.md too.
-- ---------------------------------------------------------------------------
DROP TABLE IF EXISTS gold.churn_window_by_segment;
CREATE TABLE gold.churn_window_by_segment AS
SELECT * FROM (VALUES
    ('Grocery',         30,  'Weekly top-up cadence; a month without a basket is a lapse.'),
    ('Beauty',          60,  'Replenishment cycle of roughly two months.'),
    ('Apparel',        120,  'Seasonal buying; a full season without a purchase is a lapse.'),
    ('Home & Kitchen', 180,  'Occasional replacement purchases every few months.'),
    ('Sports',         180,  'Gear and seasonal purchases; semi-annual cadence.'),
    ('Electronics',    365,  'Annual upgrade cycle.')
) AS t(segment, window_days, rationale);

DROP TABLE IF EXISTS gold.mart_churn_monthly;
CREATE TABLE gold.mart_churn_monthly AS
WITH win AS (
    SELECT * FROM gold.analysis_window
),
orders AS (
    SELECT
        o.customer_key,
        CAST(o.order_date AS DATE)                              AS order_date,
        o.net_amount
    FROM gold.fact_orders o
    WHERE o.is_revenue
),
customer_span AS (
    SELECT
        customer_key,
        MIN(order_date)                                         AS first_order_date,
        MAX(order_date)                                         AS last_order_date
    FROM orders
    GROUP BY customer_key
),
-- Segment = highest-spend category. ROW_NUMBER keeps the tie-break deterministic.
favourite AS (
    SELECT customer_key, category AS segment
    FROM (
        SELECT
            s.customer_key,
            p.category,
            ROW_NUMBER() OVER (PARTITION BY s.customer_key
                               ORDER BY SUM(s.net_amount) DESC, p.category) AS rn
        FROM gold.fact_sales s
        JOIN gold.dim_product p ON p.product_key = s.product_key
        WHERE s.is_revenue
        GROUP BY s.customer_key, p.category
    ) t
    WHERE rn = 1
),
-- Annual value that the customer generated in the 365 days to their last order.
trailing_value AS (
    SELECT
        cs.customer_key,
        ROUND(SUM(o.net_amount), 2)                             AS revenue_12m
    FROM customer_span cs
    JOIN orders o ON o.customer_key = cs.customer_key
    WHERE o.order_date <= cs.last_order_date
      AND o.order_date >  cs.last_order_date - 365
    GROUP BY cs.customer_key
),
customers AS (
    SELECT
        cs.customer_key,
        cs.first_order_date,
        cs.last_order_date,
        COALESCE(f.segment, 'Unassigned')                       AS segment,
        COALESCE(w.window_days, 90)                             AS window_days,
        CAST(cs.last_order_date AS DATE)
            + COALESCE(w.window_days, 90)                       AS churn_date,
        COALESCE(tv.revenue_12m, 0)                             AS revenue_12m
    FROM customer_span cs
    LEFT JOIN favourite f
           ON f.customer_key = cs.customer_key
    LEFT JOIN gold.churn_window_by_segment w
           ON w.segment = COALESCE(f.segment, 'Unassigned')
    LEFT JOIN trailing_value tv
           ON tv.customer_key = cs.customer_key
),
-- A churn event only exists once it has happened by the analysis date.
churn_events AS (
    SELECT
        c.*,
        CASE WHEN c.churn_date <= w.as_of_date THEN c.churn_date END AS churn_event_date
    FROM customers c
    CROSS JOIN win w
),
-- Months that have trading activity, up to and including the as-of month.
months AS (
    SELECT DISTINCT
        CAST(DATE_TRUNC('month', CAST(o.order_date AS TIMESTAMP)) AS DATE) AS activity_month,
        CAST(DATE_TRUNC('month', CAST(o.order_date AS TIMESTAMP)) + INTERVAL '1 month' AS DATE)
                                                                          AS next_month
    FROM orders o
    CROSS JOIN win w
    WHERE o.order_date <= w.as_of_date
),
segments AS (
    SELECT DISTINCT segment FROM customers
),
grid AS (
    SELECT m.activity_month, m.next_month, s.segment
    FROM months m
    CROSS JOIN segments s
),
per_segment AS (
    SELECT
        g.activity_month,
        g.segment,
        COUNT(c.customer_key) FILTER (
            WHERE c.first_order_date < g.activity_month
              AND (c.churn_event_date IS NULL OR c.churn_event_date >= g.activity_month)
        )                                                       AS base_customers,
        COUNT(c.customer_key) FILTER (
            WHERE c.first_order_date < g.activity_month
              AND c.churn_event_date >= g.activity_month
              AND c.churn_event_date <  g.next_month
        )                                                       AS churned_customers,
        COALESCE(SUM(c.revenue_12m) FILTER (
            WHERE c.first_order_date < g.activity_month
              AND c.churn_event_date >= g.activity_month
              AND c.churn_event_date <  g.next_month
        ), 0)                                                   AS revenue_at_risk
    FROM grid g
    LEFT JOIN churn_events c
           ON c.segment = g.segment
    GROUP BY g.activity_month, g.segment
),
-- Rollup across segments. Rates are recomputed from the summed counts, never
-- averaged, so the 'All' rate is the true blended rate.
all_segments AS (
    SELECT
        activity_month,
        'All'                                                   AS segment,
        SUM(base_customers)                                     AS base_customers,
        SUM(churned_customers)                                  AS churned_customers,
        SUM(revenue_at_risk)                                    AS revenue_at_risk
    FROM per_segment
    GROUP BY activity_month
),
combined AS (
    SELECT * FROM per_segment
    UNION ALL
    SELECT * FROM all_segments
)
SELECT
    activity_month,
    segment,
    CAST(base_customers AS INTEGER)                             AS base_customers,
    CAST(churned_customers AS INTEGER)                          AS churned_customers,
    CAST(base_customers - churned_customers AS INTEGER)         AS retained_customers,
    ROUND(CAST(revenue_at_risk AS DOUBLE PRECISION), 2)         AS revenue_at_risk,
    CASE WHEN base_customers > 0
         THEN ROUND(CAST(churned_customers AS DOUBLE PRECISION) / base_customers * 100, 2)
         ELSE NULL END                                          AS churn_rate_pct,
    CASE WHEN base_customers > 0
         THEN ROUND(CAST(base_customers - churned_customers AS DOUBLE PRECISION)
                    / base_customers * 100, 2)
         ELSE NULL END                                          AS retention_rate_pct
FROM combined
ORDER BY activity_month, segment;
