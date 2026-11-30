create schema inventory;
revoke all on schema inventory from public, anon, authenticated;
grant usage on schema inventory to service_role;

create table inventory.suppliers (
  supplier text primary key,
  name text not null,
  order_fee numeric(12,2) not null check (order_fee >= 0),
  shipping_fee numeric(12,2) not null check (shipping_fee >= 0),
  free_shipping_at numeric(12,2) not null check (free_shipping_at >= 0),
  minimum_merchandise numeric(12,2) not null check (minimum_merchandise >= 0)
);
create table inventory.products (
  sku text primary key,
  name text not null,
  unit text not null,
  cumulative_cap integer not null check (cumulative_cap > 0)
);
create table inventory.supplier_products (
  supplier text references inventory.suppliers,
  sku text references inventory.products,
  unit_price numeric(12,2) not null check (unit_price >= 0),
  pack integer not null check (pack > 0),
  moq integer not null check (moq > 0),
  lead_days integer not null check (lead_days > 0),
  primary key (supplier, sku)
);
create index on inventory.supplier_products (sku);
create table inventory.price_breaks (
  supplier text,
  sku text,
  min_units integer check (min_units > 0),
  unit_price numeric(12,2) not null check (unit_price >= 0),
  primary key (supplier, sku, min_units),
  foreign key (supplier, sku) references inventory.supplier_products
);
create table inventory.stock (
  sku text primary key references inventory.products,
  on_hand integer not null check (on_hand >= 0),
  safety_stock integer not null check (safety_stock >= 0),
  daily_demand integer not null check (daily_demand >= 0)
);
create table inventory.sales_history (
  sku text references inventory.products,
  sale_date date,
  units integer not null check (units >= 0),
  annotation text,
  primary key (sku, sale_date)
);
create table inventory.demo_state (
  singleton boolean primary key default true check (singleton),
  run_id uuid not null unique default gen_random_uuid(),
  scenario text not null check (scenario in ('disruption','anomaly','consolidation','budget','injection')),
  sim_date date not null,
  deadline date not null,
  currency text not null check (currency = 'USD'),
  budget numeric(12,2) not null check (budget = 20000)
);
create table inventory.active_skus (
  sku text primary key references inventory.products
);
create table inventory.supplier_messages (
  scenario text primary key check (scenario in ('disruption','anomaly','consolidation','budget','injection')),
  supplier text not null references inventory.suppliers,
  subject text not null,
  body text not null
);
create index on inventory.supplier_messages (supplier);
create table inventory.purchase_orders (
  id uuid primary key default gen_random_uuid(),
  run_id uuid not null references inventory.demo_state (run_id),
  supplier text not null references inventory.suppliers,
  idempotency_key text not null check (length(idempotency_key) between 1 and 128),
  payload jsonb not null,
  created_on date not null,
  sent_on date,
  received_on date,
  merchandise numeric(12,2) not null check (merchandise >= 0),
  order_fee numeric(12,2) not null check (order_fee >= 0),
  shipping numeric(12,2) not null check (shipping >= 0),
  total numeric(12,2) generated always as (merchandise + order_fee + shipping) stored,
  unique (run_id, idempotency_key),
  check (sent_on is null or sent_on >= created_on),
  check (received_on is null or (sent_on is not null and received_on >= sent_on))
);
create index on inventory.purchase_orders (supplier);
create table inventory.po_lines (
  order_id uuid references inventory.purchase_orders on delete cascade,
  sku text references inventory.products,
  units integer not null check (units > 0),
  unit_price numeric(12,2) not null check (unit_price >= 0),
  lead_days integer not null check (lead_days > 0),
  due_on date,
  received_on date,
  primary key (order_id, sku),
  check (received_on is null or (due_on is not null and received_on >= due_on))
);
create index on inventory.po_lines (sku);
create index on inventory.po_lines (due_on) where received_on is null and due_on is not null;
create table inventory.agent_decisions (
  id uuid primary key default gen_random_uuid(),
  run_id uuid not null references inventory.demo_state (run_id),
  recorded_on date not null,
  decision text not null check (length(decision) between 1 and 8000)
);
create index on inventory.agent_decisions (run_id);

do $$
declare t record;
begin
  for t in select tablename from pg_catalog.pg_tables where schemaname = 'inventory' loop
    execute format('alter table inventory.%I enable row level security', t.tablename);
  end loop;
end $$;
revoke all on all tables in schema inventory from public, anon, authenticated, service_role;
grant select on all tables in schema inventory to service_role;
grant update (singleton) on inventory.demo_state to service_role;
grant insert, update on inventory.purchase_orders, inventory.po_lines to service_role;
grant insert on inventory.agent_decisions to service_role;
