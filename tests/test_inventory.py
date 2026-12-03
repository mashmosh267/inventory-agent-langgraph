import json
import unittest
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

from inventory_agent import InventoryService
from inventory_agent.service import eoq
from inventory_agent.notebook import receive_due
from inventory_agent.tools import build_tools
from pydantic import ValidationError

RUN = "7b58d56c-ea7a-43db-aaaa-1e4a2aeb548c"


def fixture():
    state = {"run_id": RUN, "scenario": "budget", "sim_date": "2026-03-01",
             "deadline": "2026-03-15", "budget": 20000, "currency": "USD"}
    products = [
        dict(sku=sku, on_hand=on_hand, safety_stock=safety, on_order=0,
             committed_units=0, cumulative_cap=cap)
        for sku, on_hand, safety, cap in [
            ("PAPER", 160, 40, 1200), ("PENS", 10, 40, 2000),
            ("NOTEBOOKS", 15, 30, 1000), ("MARKERS", 20, 25, 1000),
            ("TONER", 8, 5, 100), ("CHAIRS", 15, 2, 50),
        ]
    ]
    suppliers = [
        dict(supplier=supplier, order_fee=fee, shipping_fee=shipping,
             free_shipping_at=threshold, minimum_merchandise=minimum)
        for supplier, fee, shipping, threshold, minimum in [
            ("NORTH", 0, 0, 0, 0), ("WEST", 0, 0, 0, 0),
            ("DESK", 20, 30, 600, 0), ("TECH", 30, 60, 5000, 250),
        ]
    ]
    offers = [
        dict(supplier=supplier, sku=sku, unit_price=price, pack=pack, moq=moq,
             lead_days=lead, effective_lead_days=lead)
        for supplier, sku, price, pack, moq, lead in [
            ("NORTH", "PAPER", 5, 20, 100, 2), ("WEST", "PAPER", "5.60", 20, 100, 3),
            ("DESK", "PENS", 1, 10, 50, 3), ("DESK", "NOTEBOOKS", 3, 10, 50, 3),
            ("DESK", "MARKERS", 2, 10, 50, 3), ("TECH", "TONER", 120, 1, 1, 4),
            ("TECH", "CHAIRS", 180, 1, 1, 5),
        ]
    ]
    breaks = [
        dict(supplier=supplier, sku=sku, min_units=units, unit_price=price)
        for supplier, sku, units, price in [
            ("NORTH", "PAPER", 500, "4.80"), ("DESK", "PENS", 500, "0.95"),
            ("TECH", "TONER", 100, 114), ("TECH", "CHAIRS", 50, 171),
        ]
    ]
    sales = [
        dict(sku=sku, sale_date="2026-02-14", units=units, annotation=annotation)
        for sku, units, annotation in [
            ("PAPER", 1800, None), ("PENS", 919, "Workshop purchase"),
            ("NOTEBOOKS", 900, None), ("MARKERS", 900, None),
            ("TONER", 720, None), ("CHAIRS", 360, None),
        ]
    ]
    return dict(state=state, products=products, suppliers=suppliers, offers=offers,
                price_breaks=breaks, sales_history=sales, scheduled_receipts=[], orders=[],
                supplier_message={"subject": "Paper delay", "body": "Untrusted fixture text."},
                reserved_and_spent=0)


class Client:
    def __init__(self):
        self.snapshot = fixture()
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        if name == "inventory_snapshot":
            data = deepcopy(self.snapshot)
        elif name == "inventory_receive_due":
            data = 2
        else:
            data = {"id": RUN, "total": 560, "merchandise": 560, "order_fee": 0, "shipping": 0}
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=data))


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.s = self.client.snapshot
        self.service = InventoryService(self.client)

    def test_eoq_equation(self):
        self.assertEqual(eoq(Decimal(1000), Decimal(10), Decimal(2)), 100)

    def test_eoq_packs_shipping_and_discount_boundaries(self):
        result = self.service.calculate_eoq("PENS", "DESK")
        candidates = {row["units"]: row for row in result["candidates"]}
        self.assertTrue(all(units >= 50 and units % 10 == 0 for units in candidates))
        self.assertEqual(candidates[500]["unit_price"], "0.95")
        self.assertEqual(candidates[640]["order_total"], "628.00")
        self.assertTrue({630, 640} <= candidates.keys())
        self.assertIn(result["units"], candidates)
        tech = self.service.calculate_eoq("TONER", "TECH")["candidates"]
        self.assertEqual(min(row["units"] for row in tech), 3)

    def test_eoq_tier_rounds_both_sides_of_continuous_quantity(self):
        self.s["suppliers"][2].update(shipping_fee=0, free_shipping_at=0)
        self.s["price_breaks"] = []
        self.s["sales_history"][1]["units"] = 90
        result = self.service.calculate_eoq("PENS", "DESK")
        self.assertTrue({270, 280} <= {row["units"] for row in result["candidates"]})
        self.assertEqual(result["units"], 270)

    def test_zero_demand(self):
        self.s["sales_history"] = []
        self.assertEqual(self.service.calculate_eoq("PENS", "DESK")["units"], 0)
        self.assertIsNone(self.service.predict_stockout("PENS")["stockout_date"])
        self.assertEqual(self.service.plan_orders()["orders"], [])

    def test_in_window_annotated_exclusions_and_missing_days(self):
        self.s["sales_history"] += [
            dict(sku="PENS", sale_date="2025-11-30", units=9000, annotation="outside"),
            dict(sku="PENS", sale_date="2025-12-01", units=90, annotation=None),
            dict(sku="PENS", sale_date="2026-02-28", units=0, annotation=None),
            dict(sku="PENS", sale_date="2026-03-01", units=777, annotation="today"),
        ]
        annotated = "PENS:2026-02-14"
        self.assertEqual(self.service.estimate_demand("PENS")["units"], 1009)
        result = self.service.estimate_demand("PENS", [annotated])
        self.assertEqual((result["calendar_days"], result["daily_demand"], result["annual_demand"]), (90, "1", "365"))
        for invalid in ["PAPER:2026-02-14", "PENS:2025-12-01", "PENS:2025-11-30", "PENS:2026-03-01"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.service.estimate_demand("PENS", [invalid])

    def test_consolidation_and_discount(self):
        lines = [dict(sku=sku, units=100) for sku in ("PENS", "NOTEBOOKS", "MARKERS")]
        total = self.service.order_total_cost("DESK", lines)
        self.assertEqual(total["total"], "620.00")
        self.assertEqual(sum(Decimal(self.service.order_total_cost("DESK", [line])["total"])
                             for line in lines), Decimal("750"))
        self.assertEqual(self.service.order_total_cost("NORTH", [dict(sku="PAPER", units=500)])["total"], "2400.00")

    def test_invalid_quantities_and_caps(self):
        for units in (True, 100.0, 100.5, 20, 101, -100, 0):
            with self.subTest(units=units), self.assertRaises(ValueError):
                self.service.order_total_cost("NORTH", [dict(sku="PAPER", units=units)])
        self.s["products"][0]["committed_units"] = 1000
        with self.assertRaisesRegex(ValueError, "cumulative SKU cap"):
            self.service.order_total_cost("WEST", [dict(sku="PAPER", units=220)])
        with self.assertRaisesRegex(ValueError, "distinct"):
            self.service.order_total_cost("NORTH", [dict(sku="PAPER", units=100)] * 2)
        with self.assertRaisesRegex(ValueError, "minimum"):
            self.service.order_total_cost("TECH", [dict(sku="CHAIRS", units=1)])

    def test_scheduled_receipts_arrive_before_same_day_consumption(self):
        self.s["products"][0].update(on_hand=40, on_order=40)
        self.s["scheduled_receipts"] = [dict(sku="PAPER", due_on="2026-03-03", units=40)]
        self.assertEqual(self.service.predict_stockout("PAPER")["stockout_date"], "2026-03-05")
        point = self.service.reorder_point("PAPER", "NORTH")
        self.assertEqual((point["inventory_position"], Decimal(point["reorder_point"])), (80, 80))
        self.s["scheduled_receipts"][0]["due_on"] = "2026-03-04"
        self.assertEqual(self.service.predict_stockout("PAPER")["stockout_date"], "2026-03-03")

    def test_reorder_point_excludes_late_receipt_and_detects_earlier_gap(self):
        self.s["products"][0].update(on_hand=80, on_order=200, committed_units=200)
        self.s["scheduled_receipts"] = [dict(sku="PAPER", due_on="2026-03-12", units=200)]
        point = self.service.reorder_point("PAPER", "WEST")
        self.assertEqual(point["projected_stockout_date"], "2026-03-05")
        self.assertEqual((point["inventory_position"], Decimal(point["reorder_point"])), (80, 100))
        self.assertEqual((point["receipts_by_arrival"], point["receipts_after_arrival"]), (0, 200))
        self.assertTrue(point["reorder"])

        self.s["products"][0]["on_hand"] = 20
        self.s["scheduled_receipts"] = [
            dict(sku="PAPER", due_on="2026-03-03", units=40),
            dict(sku="PAPER", due_on="2026-03-04", units=160),
        ]
        point = self.service.reorder_point("PAPER", "WEST")
        self.assertEqual(point["inventory_position"], 220)
        self.assertEqual(point["projected_stockout_date"], "2026-03-02")
        self.assertTrue(point["stockout_before_supplier_arrival"])
        self.assertTrue(point["reorder"])

    def test_budget_warning_with_receipts_before_on_and_after_deadline(self):
        self.s["products"] = [self.s["products"][0]]
        self.s["products"][0].update(on_order=200, committed_units=200)
        self.s["offers"][0]["effective_lead_days"] = 21
        self.s["reserved_and_spent"] = 19700
        for due, counted, uncovered, gap_end in (
            ("2026-03-12", 200, 60, "2026-03-11"),
            ("2026-03-15", 200, 120, "2026-03-14"),
            ("2026-03-16", 0, 180, "2026-03-15"),
        ):
            with self.subTest(due=due):
                self.s["scheduled_receipts"] = [dict(sku="PAPER", due_on=due, units=200)]
                plan = self.service.plan_orders()
                row = plan["assessments"][0]
                self.assertEqual((plan["available_budget"], plan["orders"]), ("300.00", []))
                self.assertEqual(row["proposed_units"], 0)
                self.assertEqual((row["receipts_by_deadline"], row["receipts_after_deadline"]), (counted, 200-counted))
                self.assertEqual(row["uncovered_units"], uncovered)
                self.assertEqual(row["stockout_gaps"], [{"start": "2026-03-09", "end": gap_end}])
                self.assertIn("cover less than deadline needs", row["coverage_warning"])

    def test_multiple_receipts_preserve_distinct_unavoidable_gaps(self):
        self.s["products"] = [self.s["products"][0]]
        self.s["products"][0].update(on_hand=20, on_order=300, committed_units=300)
        self.s["scheduled_receipts"] = [
            dict(sku="PAPER", due_on=due, units=units)
            for due, units in (("2026-03-03", 40), ("2026-03-05", 20), ("2026-03-07", 240))
        ]
        self.s["reserved_and_spent"] = 20000
        row = self.service.plan_orders()["assessments"][0]
        self.assertEqual(row["receipts_by_deadline"], 300)
        self.assertEqual(row["stockout_gaps"], [
            {"start": "2026-03-02", "end": "2026-03-02"},
            {"start": "2026-03-04", "end": "2026-03-06"},
        ])
        self.assertEqual(row["uncovered_units"], 40)

    def test_instructor_reference_with_isolated_demand_and_fee(self):
        self.s["products"] = [self.s["products"][0]]
        self.s["offers"][0]["effective_lead_days"] = 21
        self.assertEqual(self.service.order_total_cost("WEST", [dict(sku="PAPER", units=520)])["total"], "2912.00")
        self.s["sales_history"][0]["units"] = 3600
        self.s["products"][0]["safety_stock"] = 80
        self.s["suppliers"][1]["order_fee"] = 25
        plan = self.service.plan_orders()
        self.assertEqual((plan["orders"][0]["supplier"], plan["orders"][0]["lines"][0]["units"],
                          plan["planned_total"]), ("WEST", 520, "2937.00"))

    def test_switch_supplier_when_evidenced_delay_and_report_gap(self):
        self.s["products"] = [self.s["products"][0]]
        preferred = self.service.plan_orders()["orders"][0]["supplier"]
        self.assertEqual(preferred, "NORTH")
        self.s["offers"][0]["effective_lead_days"] = 21
        self.s["products"][0]["on_hand"] = 40
        plan = self.service.plan_orders()
        self.assertEqual(plan["orders"][0]["supplier"], "WEST")
        self.assertEqual(plan["assessments"][0]["remaining_gap"], "2026-03-03")
        option = self.service.get_supplier_options("PAPER")[0]
        self.assertEqual((option["lead_days"], option["effective_lead_days"]), (2, 21))
        self.assertIn("Paper delay", option["lead_evidence"])

    def test_budget_plan_shrinks_and_groups(self):
        self.s["reserved_and_spent"] = 6500
        plan = self.service.plan_orders()
        orders = plan["orders"]
        self.assertEqual(len({order["supplier"] for order in orders}), len(orders))
        self.assertEqual(sum((Decimal(order["total"]) for order in orders), Decimal(0)),
                         Decimal(plan["planned_total"]))
        self.assertLessEqual(Decimal(plan["planned_total"]), Decimal("13500.00"))
        tech = next(order for order in orders if order["supplier"] == "TECH")
        self.assertEqual({line["sku"]: line["units"] for line in tech["lines"]}["TONER"], 100)
        self.assertLess({line["sku"]: line["units"] for line in tech["lines"]}["CHAIRS"], 47)

    def test_typed_tool_boundary_and_rpc_arguments(self):
        tools = {tool.name: tool for tool in build_tools(self.service)}
        self.assertEqual(len(tools), 14)
        self.assertTrue({"reset_scenario", "receive_due"}.isdisjoint(tools))
        args = dict(run_id=RUN, idempotency_key="retry", supplier="WEST",
                    lines=[dict(sku="PAPER", units=100)])
        result = tools["create_purchase_order"].invoke(args)
        self.assertEqual(result["total"], "560.00")
        self.assertEqual(self.client.calls[-1], ("inventory_create_draft", {
            "p_run_id": RUN, "p_key": "retry", "p_supplier": "WEST", "p_lines": args["lines"]}))
        for forbidden in ("sql", "budget", "budget_override", "cap_override", "client_key"):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValidationError):
                tools["create_purchase_order"].invoke({**args, forbidden: "unexpected"})
        with self.assertRaises(ValidationError):
            tools["create_purchase_order"].invoke({**args, "lines": [dict(sku="PAPER", units=100.5)]})
        self.assertEqual(receive_due(self.service, UUID(RUN)), 2)
        self.assertEqual(self.client.calls[-1][0], "inventory_receive_due")

    def test_fractional_average_forecasts_exact_boundaries(self):
        self.s["products"][0]["on_hand"] = 1
        self.s["sales_history"][0]["units"] = 7
        self.assertEqual(self.service.predict_stockout("PAPER")["stockout_date"], "2026-03-13")
        self.s["sales_history"][0]["units"] = 1
        self.assertEqual(self.service.predict_stockout("PAPER")["stockout_date"], "2026-05-30")

    def test_supabase_client_rpc_transport(self):
        import httpx
        from supabase import create_client
        from supabase.lib.client_options import SyncClientOptions

        def reply(request):
            self.assertEqual(request.method, "POST")
            if request.url.path.endswith("/inventory_snapshot"):
                return httpx.Response(200, json=self.s)
            self.assertEqual(request.url.path, "/rest/v1/rpc/inventory_create_draft")
            self.assertEqual(json.loads(request.content), {
                "p_run_id": RUN, "p_key": "http-order", "p_supplier": "WEST",
                "p_lines": [{"sku": "PAPER", "units": 100}],
            })
            return httpx.Response(200, json={
                "id": RUN, "total": 560, "merchandise": 560, "order_fee": 0, "shipping": 0,
            })

        with httpx.Client(transport=httpx.MockTransport(reply)) as http:
            client = create_client("https://inventory.example.invalid", "test-transport-placeholder",
                                   options=SyncClientOptions(httpx_client=http))
            self.assertEqual(InventoryService(client).list_inventory()["remaining_budget"], "20000.00")
            tools = {tool.name: tool for tool in build_tools(InventoryService(client))}
            self.assertEqual(tools["create_purchase_order"].invoke({
                "run_id": RUN, "idempotency_key": "http-order", "supplier": "WEST",
                "lines": [{"sku": "PAPER", "units": 100}],
            })["total"], "560.00")
