create table inventory.unmet_demand (
  sku text,
  sale_date date,
  units integer not null check (units > 0),
  primary key (sku, sale_date),
  foreign key (sku, sale_date) references inventory.sales_history on delete cascade
);
alter table inventory.unmet_demand enable row level security;
revoke all on inventory.unmet_demand from public, anon, authenticated, service_role;

-- reset_demo already replaces sales_history with the original seed. The foreign
-- key removes shortages with their generated sales while preserving that seed.
create function inventory.advance_simulation(p_run_id uuid, p_days integer)
returns table (sim_date date, received_lines integer)
language plpgsql security invoker set search_path = '' as $$
declare
  run_state inventory.demo_state;
  sale_day date;
  target_date date;
  weekday integer;
begin
  if p_days is null or p_days <= 0 then
    raise exception 'clock advancement must be positive' using errcode = '22023';
  end if;
  run_state := inventory.lock_run(p_run_id);
  sale_day := run_state.sim_date;
  target_date := sale_day + p_days;
  received_lines := 0;

  loop
    received_lines := received_lines + public.inventory_receive_due(p_run_id);
    exit when sale_day = target_date;

    weekday := extract(isodow from sale_day)::integer;
    with demand as (
      select st.sku, st.on_hand, case
        -- Task 2 specifies a different daily sequence for PAPER (ISO Monday first).
        when st.sku = 'PAPER' then (array[22,20,20,22,24,12,20])[weekday]
        when st.daily_demand >= 7 then st.daily_demand + (array[-5,2,3,4,2,1,-7])[weekday]
        else greatest(0, st.daily_demand + (array[-2,1,1,2,0,0,-2])[weekday])
      end as requested
      from inventory.stock st
    ), recorded as (
      insert into inventory.sales_history (sku, sale_date, units)
      select sku, sale_day, least(on_hand, requested) from demand
      returning sku, units
    ), deducted as (
      update inventory.stock st set on_hand = st.on_hand - r.units
      from recorded r where st.sku = r.sku
    )
    insert into inventory.unmet_demand (sku, sale_date, units)
    select r.sku, sale_day, d.requested - r.units
    from recorded r join demand d using (sku)
    where r.units < d.requested;

    sale_day := sale_day + 1;
    update inventory.demo_state set sim_date = sale_day where singleton;
  end loop;
  sim_date := target_date;
  return next;
end $$;
revoke execute on function inventory.advance_simulation(uuid, integer)
  from public, anon, authenticated, service_role;

-- Preserve the date-only SQL interface for existing operator callers.
create or replace function inventory.advance_clock(p_run_id uuid, p_days integer)
returns date language sql security invoker set search_path = '' as $$
  select a.sim_date from inventory.advance_simulation(p_run_id, p_days) a;
$$;
