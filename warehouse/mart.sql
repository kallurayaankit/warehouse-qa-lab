-- One row per customer, calendar date, order, and invoice respectively.
CREATE OR REPLACE TABLE mart.dim_customer AS
SELECT row_number() OVER (ORDER BY customer_id) AS customer_key, customer_id, segment
FROM stg.customers;

CREATE OR REPLACE TABLE mart.dim_date AS
SELECT CAST(strftime(order_date, '%Y%m%d') AS INTEGER) AS date_key,
       order_date AS full_date, year(order_date) AS year, month(order_date) AS month
FROM stg.orders GROUP BY order_date;

CREATE OR REPLACE TABLE mart.fact_order AS
SELECT o.order_id, c.customer_key, d.date_key,
       o.net_cents, o.tax_cents, o.total_cents
FROM stg.orders o
JOIN mart.dim_customer c USING (customer_id)
JOIN mart.dim_date d ON o.order_date = d.full_date;

CREATE OR REPLACE TABLE mart.fact_invoice AS
SELECT i.invoice_id, i.order_id, o.customer_key, o.date_key,
       i.billed_cents, i.paid_cents, i.outstanding_cents
FROM stg.invoices i JOIN mart.fact_order o USING (order_id);

CREATE OR REPLACE VIEW mart.daily_billing AS
SELECT d.full_date, c.segment, count(*) AS invoice_count,
       sum(i.billed_cents) AS billed_cents,
       sum(i.paid_cents) AS paid_cents,
       sum(i.outstanding_cents) AS outstanding_cents
FROM mart.fact_invoice i
JOIN mart.dim_customer c USING (customer_key)
JOIN mart.dim_date d USING (date_key)
GROUP BY d.full_date, c.segment;