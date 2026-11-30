-- Expected: 16 tables with RLS, 5 service-only invoker RPCs, zero indexed-FK gaps.
with demo_tables as (
  select c.oid, c.relrowsecurity from pg_class c join pg_namespace n on n.oid = c.relnamespace
  where n.nspname in ('inventory','inventory_checkpoints') and c.relkind = 'r'
), functions as (
  select p.oid,n.nspname,p.proname,p.prosecdef,p.proconfig
  from pg_proc p join pg_namespace n on n.oid = p.pronamespace
  where n.nspname = 'inventory' or (n.nspname = 'public' and left(p.proname,10) = 'inventory_')
)
select
  (select count(*) from demo_tables) as tables,
  (select count(*) from demo_tables where not relrowsecurity) as rls_gaps,
  (select count(*) from demo_tables t cross join (values ('anon'),('authenticated')) r(role_name)
    where has_table_privilege(r.role_name,t.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
      or has_any_column_privilege(r.role_name,t.oid,'SELECT,INSERT,UPDATE,REFERENCES')) as client_table_grants,
  (select count(*) from functions where nspname = 'public') as public_rpcs,
  (select count(*) from functions where prosecdef or not coalesce('search_path=""' = any(proconfig),false)) as unsafe_function_settings,
  (select count(*) from functions f cross join (values ('anon'),('authenticated')) r(role_name)
    where has_function_privilege(r.role_name,f.oid,'EXECUTE')) as client_function_grants,
  (select count(*) from functions where nspname = 'public' and not has_function_privilege('service_role',oid,'EXECUTE')) as service_rpc_grant_gaps,
  (select count(*) from functions where nspname = 'inventory' and proname in ('reset_demo','advance_clock')
    and has_function_privilege('service_role',oid,'EXECUTE')) as service_operator_grants,
  (select count(*) from pg_constraint c join demo_tables t on t.oid = c.conrelid
    where c.contype = 'f' and not exists (
      select 1 from pg_index i where i.indrelid = t.oid and i.indisvalid and i.indpred is null
        and i.indnkeyatts >= cardinality(c.conkey)
        and array(select i.indkey[k] from generate_series(0,cardinality(c.conkey)-1) k) = c.conkey
    )) as unindexed_foreign_keys,
  (select count(*) from pg_indexes where schemaname in ('inventory','inventory_checkpoints')) as indexes,
  (select count(*) from inventory.purchase_orders) as persisted_orders,
  (select count(*) from inventory.agent_decisions) as persisted_decisions;
