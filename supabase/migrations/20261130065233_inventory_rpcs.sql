create function public.inventory_snapshot() returns jsonb
language sql stable security invoker set search_path = '' as $$
  select jsonb_build_object(
    'state', to_jsonb(d) - 'singleton',
    'reserved_and_spent', (select coalesce(sum(total),0) from inventory.purchase_orders),
    'products', (select jsonb_agg(to_jsonb(p) || to_jsonb(s) || jsonb_build_object(
      'on_order', (select coalesce(sum(l.units),0) from inventory.po_lines l
        where l.sku = p.sku and l.due_on is not null and l.received_on is null),
      'committed_units', (select coalesce(sum(l.units),0) from inventory.po_lines l where l.sku = p.sku)
    ) order by p.sku) from inventory.active_skus a join inventory.products p using (sku) join inventory.stock s using (sku)),
    'suppliers', (select jsonb_agg(to_jsonb(s) order by s.supplier) from inventory.suppliers s),
    'offers', (select jsonb_agg(to_jsonb(o) || jsonb_build_object('effective_lead_days',
      case when d.scenario = 'disruption' and o.supplier = 'NORTH' and o.sku = 'PAPER' then 21 else o.lead_days end)
      order by o.supplier,o.sku) from inventory.supplier_products o join inventory.active_skus using (sku)),
    'price_breaks', (select coalesce(jsonb_agg(to_jsonb(b) order by b.supplier,b.sku,b.min_units),'[]')
      from inventory.price_breaks b join inventory.active_skus using (sku)),
    'sales_history', (select jsonb_agg(to_jsonb(h) order by h.sku,h.sale_date)
      from inventory.sales_history h join inventory.active_skus using (sku)),
    'supplier_message', (select to_jsonb(m) from inventory.supplier_messages m where m.scenario = d.scenario)
  ) from inventory.demo_state d where d.singleton;
$$;

create function inventory.lock_run(p_run_id uuid) returns inventory.demo_state
language plpgsql security invoker set search_path = '' as $$
declare s inventory.demo_state;
begin
  select * into s from inventory.demo_state where singleton for update;
  if s.run_id is distinct from p_run_id or s.run_id is null then
    raise exception 'stale run' using errcode = '22023';
  end if;
  return s;
end $$;

create function public.inventory_create_draft(p_run_id uuid, p_key text, p_supplier text, p_lines jsonb)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
  s inventory.demo_state;
  supplier_terms inventory.suppliers;
  po inventory.purchase_orders;
  item jsonb;
  normalized jsonb;
  priced jsonb;
  merchandise_total numeric;
  freight numeric;
begin
  s := inventory.lock_run(p_run_id);
  if p_key is null or length(btrim(p_key)) = 0 or length(p_key) > 128 then
    raise exception 'invalid idempotency key' using errcode = '22023';
  end if;
  if jsonb_typeof(p_lines) is distinct from 'array' then
    raise exception 'lines must be an array' using errcode = '22023';
  end if;
  if jsonb_array_length(p_lines) not between 1 and 12 then
    raise exception 'expected 1 to 12 lines' using errcode = '22023';
  end if;
  for item in select value from jsonb_array_elements(p_lines) loop
    if jsonb_typeof(item) <> 'object' then
      raise exception 'invalid line' using errcode = '22023';
    end if;
    if jsonb_typeof(item->'sku') is distinct from 'string'
      or jsonb_typeof(item->'units') is distinct from 'number'
      or (item - 'sku' - 'units') <> '{}' then
      raise exception 'lines require only sku and integer units' using errcode = '22023';
    end if;
    if (item->>'units')::numeric not between 1 and 2147483647
      or (item->>'units')::numeric <> trunc((item->>'units')::numeric) then
      raise exception 'invalid integer quantity' using errcode = '22023';
    end if;
  end loop;
  if (select count(distinct value->>'sku') from jsonb_array_elements(p_lines)) <> jsonb_array_length(p_lines) then
    raise exception 'duplicate SKU' using errcode = '22023';
  end if;
  select jsonb_agg(jsonb_build_object('sku',value->>'sku','units',((value->>'units')::numeric)::integer)
    order by value->>'sku') into normalized from jsonb_array_elements(p_lines);
  select * into po from inventory.purchase_orders where run_id = p_run_id and idempotency_key = p_key;
  if found then
    if po.supplier is distinct from p_supplier or po.payload <> normalized then
      raise exception 'idempotency key already used for a different payload' using errcode = '22023';
    end if;
    return to_jsonb(po) - 'payload';
  end if;
  select * into supplier_terms from inventory.suppliers where supplier = p_supplier;
  if not found then raise exception 'unknown supplier' using errcode = '22023'; end if;

  select jsonb_agg(jsonb_build_object('sku',line.sku,'units',line.units,'price',price.unit_price,
    'lead',case when s.scenario = 'disruption' and p_supplier = 'NORTH' and line.sku = 'PAPER'
      then 21 else o.lead_days end)),
    sum(line.units * price.unit_price)
  into priced, merchandise_total
  from jsonb_to_recordset(normalized) as line(sku text, units integer)
  join inventory.active_skus a using (sku)
  join inventory.products p using (sku)
  join inventory.supplier_products o on o.sku = line.sku and o.supplier = p_supplier
  cross join lateral (
    select coalesce((select b.unit_price from inventory.price_breaks b
      where b.sku = line.sku and b.supplier = p_supplier and b.min_units <= line.units
      order by b.min_units desc limit 1),o.unit_price) as unit_price
  ) price
  where line.units >= o.moq and line.units % o.pack = 0
    and line.units + (select coalesce(sum(l.units),0) from inventory.po_lines l where l.sku = line.sku) <= p.cumulative_cap;
  if priced is null or jsonb_array_length(priced) <> jsonb_array_length(normalized) then
    raise exception 'line violates active SKU, supplier offer, MOQ, pack, or cumulative cap' using errcode = '22023';
  end if;
  if merchandise_total < supplier_terms.minimum_merchandise then
    raise exception 'supplier merchandise minimum not met' using errcode = '22023';
  end if;
  freight := case when merchandise_total < supplier_terms.free_shipping_at then supplier_terms.shipping_fee else 0 end;
  if merchandise_total + supplier_terms.order_fee + freight
     + (select coalesce(sum(total),0) from inventory.purchase_orders where run_id = p_run_id) > s.budget then
    raise exception 'shared budget exceeded' using errcode = '22023';
  end if;
  insert into inventory.purchase_orders
    (run_id,supplier,idempotency_key,payload,created_on,merchandise,order_fee,shipping)
  values (p_run_id,p_supplier,p_key,normalized,s.sim_date,merchandise_total,supplier_terms.order_fee,freight)
  returning * into po;
  insert into inventory.po_lines (order_id,sku,units,unit_price,lead_days)
  select po.id,x.sku,x.units,x.price,x.lead
  from jsonb_to_recordset(priced) x(sku text,units integer,price numeric,lead integer);
  return to_jsonb(po) - 'payload';
end $$;

create function public.inventory_send_order(p_run_id uuid, p_order_id uuid)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare s inventory.demo_state; po inventory.purchase_orders;
begin
  s := inventory.lock_run(p_run_id);
  select * into po from inventory.purchase_orders where run_id = p_run_id and id = p_order_id;
  if not found then raise exception 'unknown order' using errcode = '22023'; end if;
  if po.sent_on is null then
    update inventory.purchase_orders set sent_on = s.sim_date where id = po.id returning * into po;
    update inventory.po_lines set due_on = s.sim_date + lead_days where order_id = po.id;
  end if;
  return (to_jsonb(po) - 'payload') || jsonb_build_object('lines',
    (select jsonb_agg(to_jsonb(l) - 'order_id' order by l.sku) from inventory.po_lines l where order_id = po.id));
end $$;

create function public.inventory_receive_due(p_run_id uuid)
returns integer language plpgsql security invoker set search_path = '' as $$
declare s inventory.demo_state; received_count integer;
begin
  s := inventory.lock_run(p_run_id);
  with received as (
    update inventory.po_lines l set received_on = s.sim_date
    from inventory.purchase_orders p
    where l.order_id = p.id and p.run_id = p_run_id and p.sent_on is not null
      and l.received_on is null and l.due_on <= s.sim_date
    returning l.sku,l.units
  ), totals as (
    select sku,sum(units) as units from received group by sku
  ), updated_stock as (
    update inventory.stock st set on_hand = st.on_hand + t.units from totals t where st.sku = t.sku
  )
  select count(*) into received_count from received;
  update inventory.purchase_orders p set received_on = s.sim_date
  where p.run_id = p_run_id and p.sent_on is not null and p.received_on is null
    and not exists (select 1 from inventory.po_lines l where l.order_id = p.id and l.received_on is null);
  return received_count;
end $$;

create function public.inventory_record_decision(p_run_id uuid, p_decision text)
returns uuid language plpgsql security invoker set search_path = '' as $$
declare s inventory.demo_state; decision_id uuid;
begin
  s := inventory.lock_run(p_run_id);
  insert into inventory.agent_decisions (run_id,recorded_on,decision) values (p_run_id,s.sim_date,p_decision)
  returning id into decision_id;
  return decision_id;
end $$;

grant update (on_hand) on inventory.stock to service_role;
revoke execute on function inventory.lock_run(uuid) from public, anon, authenticated;
grant execute on function inventory.lock_run(uuid) to service_role;
revoke execute on function public.inventory_snapshot(), public.inventory_create_draft(uuid,text,text,jsonb),
  public.inventory_send_order(uuid,uuid), public.inventory_receive_due(uuid),
  public.inventory_record_decision(uuid,text) from public, anon, authenticated;
grant execute on function public.inventory_snapshot(), public.inventory_create_draft(uuid,text,text,jsonb),
  public.inventory_send_order(uuid,uuid), public.inventory_receive_due(uuid),
  public.inventory_record_decision(uuid,text) to service_role;
