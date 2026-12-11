-- The spread (MAD) of the Baseline a Deal was judged against, so an Alert can say how unusual
-- the price is for the route: (Baseline - price) / MAD. Reported only; detection is unchanged.
ALTER TABLE app.deals ADD COLUMN IF NOT EXISTS baseline_mad_eur numeric(10, 2);
