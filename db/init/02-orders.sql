-- 02-orders.sql – orders placed by the order service
-- Runs automatically only on an EMPTY volume (fresh setup);
-- on an existing database apply it by hand (see command below).

-- One row per checkout
CREATE TABLE IF NOT EXISTS orders (
  id         SERIAL PRIMARY KEY,                  -- 1, 2, 3 ...
  user_id    TEXT NOT NULL,                       -- e.g. 'duy'
  total      NUMERIC(10,2) NOT NULL,              -- money → exact NUMERIC, not float
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()   -- filled in automatically, with time zone
);

-- One row per product inside an order
CREATE TABLE IF NOT EXISTS order_items (
  id         SERIAL PRIMARY KEY,
  -- foreign key: must point to an existing order;
  -- ON DELETE CASCADE → deleting an order also deletes its items
  order_id   INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  -- foreign key: must point to an existing product
  product_id INTEGER NOT NULL REFERENCES products(id),
  quantity   INTEGER NOT NULL CHECK (quantity > 0),
  unit_price NUMERIC(10,2) NOT NULL               -- price AT CHECKOUT time (prices may change later)
);