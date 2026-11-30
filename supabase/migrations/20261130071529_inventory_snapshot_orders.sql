create or replace function public.inventory_snapshot() returns jsonb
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
    'scheduled_receipts', (select coalesce(jsonb_agg(jsonb_build_object(
      'sku', l.sku, 'units', l.units, 'due_on', l.due_on) order by l.due_on,l.sku,p.id),'[]')
      from inventory.po_lines l join inventory.purchase_orders p on p.id = l.order_id
      where p.run_id = d.run_id and p.sent_on is not null and l.received_on is null and l.due_on is not null),
    'orders', (select coalesce(jsonb_agg(
      (to_jsonb(p) - 'payload') || jsonb_build_object('lines',
        (select jsonb_agg(to_jsonb(l) - 'order_id' order by l.sku)
          from inventory.po_lines l where l.order_id = p.id))
      order by p.created_on,p.supplier,p.id),'[]')
      from inventory.purchase_orders p where p.run_id = d.run_id),
    'supplier_message', (select to_jsonb(m) from inventory.supplier_messages m where m.scenario = d.scenario)
  ) from inventory.demo_state d where d.singleton;
$$;
