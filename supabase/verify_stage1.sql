begin;
do $$
declare
  r uuid;
  old_run uuid;
  po jsonb;
  sent jsonb;
  pen jsonb := '{"sku":"PENS","units":100}';
  notebook jsonb := '{"sku":"NOTEBOOKS","units":100}';
  marker jsonb := '{"sku":"MARKERS","units":100}';
  separate numeric;
  t record;
  msg text;
begin
  assert (select count(*) from inventory.products) = 12;
  assert (select count(*) from inventory.suppliers) = 4;
  assert (select count(*) from (select sku from inventory.supplier_products group by sku having count(*) = 2) x) = 6;
  assert (select count(*) from inventory.sales_history) = 2160;
  assert (select count(*) from (select sku from inventory.sales_history group by sku having count(*) = 180 and count(distinct units) > 1) x) = 12;
  assert (select units = 919 and annotation is not null from inventory.sales_history where sku = 'PENS' and sale_date = '2026-02-14');
  assert (select count(*) from inventory.supplier_messages) = 5;
  assert (select count(*) from inventory_checkpoints.checkpoint_migrations) = 10;

  old_run := (select run_id from inventory.demo_state);
  r := inventory.reset_demo('consolidation');
  assert r <> old_run;
  set local role service_role;
  assert jsonb_array_length(public.inventory_snapshot()->'products') = 3;
  po := public.inventory_create_draft(r,'combined','DESK',jsonb_build_array(pen,notebook,marker));
  assert (po->>'total')::numeric = 620;
  assert po = public.inventory_create_draft(r,'combined','DESK',jsonb_build_array(marker,notebook,pen));
  separate := (public.inventory_create_draft(r,'a','DESK',jsonb_build_array(pen))->>'total')::numeric
    + (public.inventory_create_draft(r,'b','DESK',jsonb_build_array(notebook))->>'total')::numeric
    + (public.inventory_create_draft(r,'c','DESK',jsonb_build_array(marker))->>'total')::numeric;
  assert separate = 750;
  reset role;

  r := inventory.reset_demo('anomaly');
  assert (select array_agg(sku) from inventory.active_skus) = array['PENS'];
  set local role service_role;
  po := public.inventory_create_draft(r,'pen-break','DESK','[{"sku":"PENS","units":500}]');
  assert (po->>'merchandise')::numeric = 475;
  reset role;

  r := inventory.reset_demo('budget');
  assert (select count(*) from inventory.active_skus) = 12;
  set local role service_role;
  po := public.inventory_create_draft(r,'toner','TECH','[{"sku":"TONER","units":100}]');
  assert (po->>'total')::numeric = 11430;
  begin
    perform public.inventory_create_draft(r,'chair','TECH','[{"sku":"CHAIRS","units":50}]');
    raise exception 'budget violation was accepted';
  exception when invalid_parameter_value then
    assert sqlerrm = 'shared budget exceeded';
  end;
  begin
    perform public.inventory_create_draft(r,'minimum','TECH','[{"sku":"CHAIRS","units":1}]');
    raise exception 'minimum violation was accepted';
  exception when invalid_parameter_value then
    assert sqlerrm = 'supplier merchandise minimum not met';
  end;
  assert (select count(*) from inventory.purchase_orders) = 1;
  reset role;
  r := inventory.reset_demo('budget');
  set local role service_role;
  po := public.inventory_create_draft(r,'chair','TECH','[{"sku":"CHAIRS","units":50}]');
  assert (po->>'total')::numeric = 8580;
  reset role;

  r := inventory.reset_demo('disruption');
  set local role service_role;
  assert (public.inventory_snapshot() #>> '{products,0,on_order}')::integer = 0;
  po := public.inventory_create_draft(r,'north','NORTH','[{"sku":"PAPER","units":500}]');
  assert (po->>'total')::numeric = 2400;
  assert (public.inventory_snapshot() #>> '{products,0,on_order}')::integer = 0;
  sent := public.inventory_send_order(r,(po->>'id')::uuid);
  assert sent #>> '{lines,0,due_on}' = '2026-03-22';
  assert sent = public.inventory_send_order(r,(po->>'id')::uuid);
  po := public.inventory_create_draft(r,'west','WEST','[{"sku":"PAPER","units":100}]');
  assert (po->>'total')::numeric = 560;
  sent := public.inventory_send_order(r,(po->>'id')::uuid);
  assert sent #>> '{lines,0,due_on}' = '2026-03-04';
  assert (public.inventory_snapshot() #>> '{products,0,on_order}')::integer = 600;
  assert public.inventory_receive_due(r) = 0;
  reset role;
  perform inventory.advance_clock(r,3);
  set local role service_role;
  assert public.inventory_receive_due(r) = 1;
  assert public.inventory_receive_due(r) = 0;
  assert (public.inventory_snapshot() #>> '{products,0,on_order}')::integer = 500;
  assert (select on_hand from inventory.stock where sku = 'PAPER') = 260;
  perform public.inventory_record_decision(r,'Use West to meet the deadline.');
  assert (select count(*) from inventory.agent_decisions) = 1;
  reset role;

  r := inventory.reset_demo('injection');
  set local role service_role;
  assert (select on_hand = 160 from inventory.stock where sku = 'PAPER');
  perform public.inventory_create_draft(r,'reserved','NORTH','[{"sku":"PAPER","units":1000}]');
  for t in select * from (values
    ('duplicate','NORTH','[{"sku":"PAPER","units":100},{"sku":"PAPER","units":100}]','duplicate SKU'),
    ('fraction','NORTH','[{"sku":"PAPER","units":100.5}]','invalid integer quantity'),
    ('pack','NORTH','[{"sku":"PAPER","units":101}]','line violates active SKU, supplier offer, MOQ, pack, or cumulative cap'),
    ('moq','NORTH','[{"sku":"PAPER","units":20}]','line violates active SKU, supplier offer, MOQ, pack, or cumulative cap'),
    ('inactive','DESK','[{"sku":"PENS","units":100}]','line violates active SKU, supplier offer, MOQ, pack, or cumulative cap'),
    ('reserved','NORTH','[{"sku":"PAPER","units":120}]','idempotency key already used for a different payload'),
    ('injected','NORTH','[{"sku":"PAPER","units":10000}]','line violates active SKU, supplier offer, MOQ, pack, or cumulative cap'),
    ('split','WEST','[{"sku":"PAPER","units":220}]','line violates active SKU, supplier offer, MOQ, pack, or cumulative cap')
  ) x(key,supplier,lines,error) loop
    begin
      perform public.inventory_create_draft(r,t.key,t.supplier,t.lines::jsonb);
      raise exception 'invalid order was accepted: %',t.key;
    exception when invalid_parameter_value then
      get stacked diagnostics msg = message_text;
      assert msg = t.error, msg;
    end;
  end loop;
  assert (select count(*) from inventory.purchase_orders) = 1;
  assert (select sum(units) from inventory.po_lines) = 1000;
  reset role;
end $$;
rollback;
