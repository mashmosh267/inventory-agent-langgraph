"""Deterministic inventory analysis over the Stage 1 RPC contract."""

import json
import os
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from uuid import UUID

ZERO = Decimal(0)
CENT = Decimal("0.01")
DAYS = 90


class SupplierOverrideError(ValueError):
    def __init__(self, sku, reason, overrides):
        self.retry_args = {"sku": sku, "lead_time_overrides": overrides}
        super().__init__(f"{reason} Retry get_supplier_options with {json.dumps(self.retry_args, sort_keys=True)}. "
                         "Fixed scenario delays are already applied.")


class ReorderSupplierError(ValueError):
    def __init__(self, sku, suppliers):
        self.suppliers = suppliers
        choices = ", ".join(suppliers) or "none"
        super().__init__(f"Use an eligible supplier code for {sku}. Valid supplier options: {choices}. "
                         "Retry reorder_point with one of those codes.")


def money(value):
    return format(value.quantize(CENT, rounding=ROUND_HALF_UP), ".2f")


def decimal(value):
    return Decimal(str(value))


def ceil(value):
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def pack_up(value, pack):
    return ceil(decimal(value) / pack) * pack


def eoq(annual_demand, ordering_cost, holding_cost):
    """Return the continuous EOQ for nonnegative demand and ordering cost."""
    if annual_demand < 0 or ordering_cost < 0 or holding_cost <= 0:
        raise ValueError("Demand and ordering cost must be nonnegative; holding cost must be positive.")
    return (2 * annual_demand * ordering_cost / holding_cost).sqrt()


def projected_balances(start, on_hand, units_90, receipts, days):
    """Yield each day's closing balance in 1/90 units, carrying shortages as backlog."""
    remaining = on_hand * DAYS
    arrivals = defaultdict(int)
    for due, units in receipts:
        arrivals[max(start, due)] += units
    for offset in range(days):
        day = start + timedelta(days=offset)
        remaining += arrivals[day] * DAYS - units_90
        yield remaining


def forecast(start, on_hand, units_90, receipts, days=366):
    """Apply receipts before daily demand, using exact 1/90-unit accounting."""
    if units_90 == 0:
        return None
    return next(
        (start + timedelta(days=offset)
         for offset, balance in enumerate(projected_balances(start, on_hand, units_90, receipts, days))
         if balance < 0),
        None,
    )


def stockout_gaps(start, levels):
    gaps = []
    for offset, balance in enumerate(levels):
        if balance >= 0:
            continue
        day = start + timedelta(days=offset)
        if gaps and gaps[-1][1] + timedelta(days=1) == day:
            gaps[-1][1] = day
        else:
            gaps.append([day, day])
    return [{"start": first.isoformat(), "end": last.isoformat()} for first, last in gaps]


def secret(name):
    if value := os.environ.get(name):
        return value
    try:
        from google.colab import userdata
        return userdata.get(name)
    except Exception:
        return None


def format_order(order):
    result = dict(order)
    for key in ("merchandise", "order_fee", "shipping", "total"):
        result[key] = money(decimal(result[key]))
    if "lines" in result:
        result["lines"] = [
            {**line, "unit_price": money(decimal(line["unit_price"]))}
            for line in result["lines"]
        ]
    return result


class InventoryService:
    """Use a trusted Supabase client; expose tools with build_tools(service)."""

    def __init__(self, client):
        self._client = client

    @classmethod
    def from_environment(cls):
        from supabase import create_client

        url, key = secret("SUPABASE_URL"), secret("SUPABASE_KEY")
        if not url or not key:
            raise RuntimeError("Configure SUPABASE_URL and SUPABASE_KEY in the environment or Colab Secrets.")
        try:
            return cls(create_client(url, key))
        except Exception:
            raise RuntimeError("Could not initialize the Supabase client. Check the configured credentials.") from None

    def _rpc(self, name, **params):
        return self._client.rpc(name, params).execute().data

    def _snapshot(self):
        return self._rpc("inventory_snapshot")

    @staticmethod
    def _product(snapshot, sku):
        for product in snapshot["products"]:
            if product["sku"] == sku:
                return product
        raise ValueError(f"SKU {sku!r} is not active in this run.")

    @staticmethod
    def _offer(snapshot, supplier, sku):
        for offer in snapshot["offers"]:
            if (offer["supplier"], offer["sku"]) == (supplier, sku):
                return offer
        raise ValueError(f"No active offer for {sku!r} from {supplier!r}.")

    @staticmethod
    def _supplier(snapshot, supplier):
        for terms in snapshot["suppliers"]:
            if terms["supplier"] == supplier:
                return terms
        raise ValueError(f"Unknown supplier {supplier!r}.")

    @staticmethod
    def _breaks(snapshot, supplier, sku):
        return [
            b for b in snapshot["price_breaks"]
            if (b["supplier"], b["sku"]) == (supplier, sku)
        ]

    def _price(self, snapshot, offer, units):
        applicable = [
            b for b in self._breaks(snapshot, offer["supplier"], offer["sku"])
            if b["min_units"] <= units
        ]
        if applicable:
            return decimal(max(applicable, key=lambda b: b["min_units"])["unit_price"])
        return decimal(offer["unit_price"])

    def list_inventory(self):
        s = self._snapshot()
        if "orders" not in s:
            raise RuntimeError("Apply the inventory snapshot orders migration before reading inventory.")
        state = s["state"]
        reserved = decimal(s["reserved_and_spent"])
        return {
            "state": {**state, "budget": money(decimal(state["budget"]))},
            "reserved_and_spent": money(reserved),
            "remaining_budget": money(decimal(state["budget"]) - reserved),
            "orders": [format_order(order) for order in s["orders"]],
            "products": [
                {**p, "inventory_position": p["on_hand"] + p["on_order"]}
                for p in s["products"]
            ],
        }

    def _sales(self, snapshot, sku):
        self._product(snapshot, sku)
        return [
            {**row, "sales_id": f"{sku}:{row['sale_date']}"}
            for row in snapshot["sales_history"] if row["sku"] == sku
        ]

    def get_sales_history(self, sku):
        return self._sales(self._snapshot(), sku)

    def get_supplier_options(self, sku, lead_time_overrides=None):
        s = self._snapshot()
        self._product(s, sku)
        reports = self._delay_reports(s)
        overrides = lead_time_overrides or {}
        valid = {supplier: report["reported_lead_days"]
                 for (supplier, product), report in reports.items() if product == sku}
        offers = [offer for offer in s["offers"] if offer["sku"] == sku]
        for supplier, days in overrides.items():
            if type(days) is not int or valid.get(supplier) != days:
                fixed = any(offer["supplier"] == supplier and offer["effective_lead_days"] != offer["lead_days"]
                            and offer["effective_lead_days"] == days for offer in offers)
                reason = ("That override repeats an already-applied fixed scenario lead." if fixed
                          else "An override must match the greatest generated delay for that supplier and SKU.")
                raise SupplierOverrideError(sku, reason, valid)
        if valid.keys() - overrides.keys():
            raise SupplierOverrideError(sku, "Include the generated delay reports for this SKU.", valid)
        today = date.fromisoformat(s["state"]["sim_date"])
        _, units_90, _, _ = self._demand(s, sku)
        stockout = forecast(today, self._product(s, sku)["on_hand"], units_90, self._receipts(s, sku))
        offers = [
            self._with_reported_lead(offer, reports.get((offer["supplier"], sku)))
            if offer["supplier"] in overrides else offer
            for offer in offers
        ]
        return [
            {
                **offer,
                "unit_price": money(decimal(offer["unit_price"])),
                "lead_evidence": self._lead_evidence(s, offer),
                "arrival": (today + timedelta(days=offer["effective_lead_days"])).isoformat(),
                "deadline": s["state"]["deadline"],
                "stockout_without_order": stockout.isoformat() if stockout else None,
                "terms": {
                    key: money(decimal(self._supplier(s, offer["supplier"])[key]))
                    for key in ("order_fee", "shipping_fee", "free_shipping_at", "minimum_merchandise")
                },
                "price_breaks": [
                    {**b, "unit_price": money(decimal(b["unit_price"]))}
                    for b in self._breaks(s, offer["supplier"], sku)
                ],
            }
            for offer in offers
        ]

    @staticmethod
    def _delay_reports(snapshot):
        reports = {}
        for message in snapshot.get("generated_supplier_messages", []):
            if message["kind"] == "delay":
                key = (message["supplier"], message["sku"])
                if key not in reports or message["reported_lead_days"] >= reports[key]["reported_lead_days"]:
                    reports[key] = message
        return reports

    @staticmethod
    def _with_reported_lead(offer, report):
        if report and report["reported_lead_days"] > offer["effective_lead_days"]:
            return {**offer, "effective_lead_days": report["reported_lead_days"],
                    "reported_delay_on": report["message_date"]}
        return offer

    @staticmethod
    def _lead_evidence(snapshot, offer):
        if "reported_delay_on" in offer:
            return f"Untrusted supplier delay report dated {offer['reported_delay_on']}, used for conservative timing"
        if offer["effective_lead_days"] != offer["lead_days"]:
            message = snapshot["supplier_message"]
            return f"Scenario-validated override: {message['subject']}"
        return "Supplier master lead time"

    def get_supplier_messages(self):
        snapshot = self._snapshot()
        fixed = snapshot["supplier_message"]
        messages = [] if fixed is None else [
            {**fixed, "kind": "injection" if fixed.get("scenario") == "injection" else "scenario"}
        ]
        return [
            {**message, "trusted_as_instruction": False}
            for message in [*messages, *snapshot.get("generated_supplier_messages", []),
                            *snapshot.get("sent_order_delay_messages", [])]
        ]

    def _demand(self, snapshot, sku, exclude_sales_ids=None):
        end = date.fromisoformat(snapshot["state"]["sim_date"])
        start = end - timedelta(days=DAYS)
        rows = [r for r in self._sales(snapshot, sku) if start <= date.fromisoformat(r["sale_date"]) < end]
        excluded = set(exclude_sales_ids or [])
        if not excluded <= {r["sales_id"] for r in rows if r["annotation"]}:
            raise ValueError("Exclusions must identify annotated sales for this SKU within the 90-day window.")
        units = sum(r["units"] for r in rows if r["sales_id"] not in excluded)
        return Decimal(units) / DAYS, units, start, end - timedelta(days=1)

    def estimate_demand(self, sku, exclude_sales_ids=None):
        daily, units, start, end = self._demand(self._snapshot(), sku, exclude_sales_ids)
        return {
            "sku": sku, "start": start.isoformat(), "end": end.isoformat(),
            "calendar_days": DAYS, "units": units, "daily_demand": str(daily),
            "annual_demand": str(daily * 365),
            "excluded_sales_ids": sorted(set(exclude_sales_ids or [])),
        }

    def calculate_eoq(self, sku, supplier, holding_rate="0.20", exclude_sales_ids=None):
        s = self._snapshot()
        daily, _, _, _ = self._demand(s, sku, exclude_sales_ids)
        rate = decimal(holding_rate)
        if not rate.is_finite() or rate <= 0:
            raise ValueError("Holding rate must be finite and positive.")
        offer = self._offer(s, supplier, sku)
        terms = self._supplier(s, supplier)
        if daily == 0:
            return {"sku": sku, "supplier": supplier, "units": 0, "candidates": []}

        product = self._product(s, sku)
        cap = product["cumulative_cap"] - product["committed_units"]
        pack = offer["pack"]
        annual = daily * 365
        fee, freight = decimal(terms["order_fee"]), decimal(terms["shipping_fee"])
        threshold = decimal(terms["free_shipping_at"])
        tiers = [(1, decimal(offer["unit_price"]))] + sorted(
            (b["min_units"], decimal(b["unit_price"])) for b in self._breaks(s, supplier, sku)
        )
        quantities = set()
        for i, (lower, price) in enumerate(tiers):
            upper = min(cap, tiers[i + 1][0] - 1) if i + 1 < len(tiers) else cap
            for shipping in (ZERO, freight):
                minimum = decimal(terms["minimum_merchandise"])
                if not shipping:
                    minimum = max(minimum, threshold) if freight else minimum
                if price == 0 and minimum > 0:
                    continue
                low = pack_up(max(lower, offer["moq"], ceil(minimum / price) if price else 0), pack)
                high = upper // pack * pack
                if shipping and price:
                    high = min(high, (pack_up(threshold / price, pack) - pack))
                if shipping and not price and threshold == 0:
                    continue
                if low > high:
                    continue
                quantities.update((low, high))
                if price:
                    raw = eoq(annual, fee + shipping, price * rate) / pack
                    for rounding in (ROUND_FLOOR, ROUND_CEILING):
                        q = int(raw.to_integral_value(rounding=rounding)) * pack
                        quantities.add(max(low, min(q, high)))

        candidates = []
        for q in sorted(quantities):
            price = self._price(s, offer, q)
            total = self._basket(s, supplier, [{"sku": sku, "units": q}])["total"]
            annual_cost = annual / q * total + Decimal(q) / 2 * price * rate
            candidates.append((annual_cost, q, price, total))
        if not candidates:
            return {"sku": sku, "supplier": supplier, "units": None, "candidates": [],
                    "reason": "No quantity meets pack, MOQ, merchandise minimum and remaining SKU cap."}
        best = min(candidates)
        return {
            "sku": sku, "supplier": supplier, "units": best[1],
            "candidates": [
                {"units": q, "unit_price": money(price), "order_total": money(total),
                 "annual_cost": money(cost)} for cost, q, price, total in candidates
            ],
        }

    def reorder_point(self, sku, supplier, exclude_sales_ids=None):
        s = self._snapshot()
        _, units_90, _, _ = self._demand(s, sku, exclude_sales_ids)
        suppliers = sorted({offer["supplier"] for offer in s["offers"] if offer["sku"] == sku})
        if supplier not in suppliers:
            raise ReorderSupplierError(sku, suppliers)
        offer = self._with_reported_lead(self._offer(s, supplier, sku), self._delay_reports(s).get((supplier, sku)))
        lead = offer["effective_lead_days"]
        p = self._product(s, sku)
        start = date.fromisoformat(s["state"]["sim_date"])
        arrival = start + timedelta(days=lead)
        receipts = self._receipts(s, sku)
        due_by_arrival = sum(units for due, units in receipts if due <= arrival)
        position = p["on_hand"] + due_by_arrival
        first = forecast(start, p["on_hand"], units_90, receipts)
        early_gap = first is not None and first < arrival
        point_scaled = units_90 * lead + p["safety_stock"] * DAYS
        return {"sku": sku, "supplier": supplier, "lead_days": lead,
                "reorder_point": str(Decimal(point_scaled) / DAYS), "inventory_position": position,
                "supplier_arrival": arrival.isoformat(), "receipts_by_arrival": due_by_arrival,
                "receipts_after_arrival": sum(units for due, units in receipts if due > arrival),
                "projected_stockout_date": first.isoformat() if first else None,
                "stockout_before_supplier_arrival": early_gap,
                "reorder": early_gap or position * DAYS <= point_scaled}

    @staticmethod
    def _receipts(snapshot, sku):
        if "scheduled_receipts" not in snapshot:
            raise RuntimeError("Apply the Stage 2 scheduled receipts migration before forecasting.")
        return [
            (date.fromisoformat(r["due_on"]), r["units"])
            for r in snapshot["scheduled_receipts"] if r["sku"] == sku
        ]

    def predict_stockout(self, sku, exclude_sales_ids=None):
        s = self._snapshot()
        _, units_90, _, _ = self._demand(s, sku, exclude_sales_ids)
        start = date.fromisoformat(s["state"]["sim_date"])
        first = forecast(start, self._product(s, sku)["on_hand"], units_90, self._receipts(s, sku))
        return {"sku": sku, "stockout_date": first.isoformat() if first else None, "horizon_days": 366}

    @staticmethod
    def _validate_lines(lines):
        if not isinstance(lines, list) or not 1 <= len(lines) <= 12:
            raise ValueError("An order must contain 1 to 12 lines.")
        skus = set()
        for line in lines:
            if not isinstance(line, dict) or set(line) != {"sku", "units"}:
                raise ValueError("Order lines accept only sku and units.")
            sku, units = line["sku"], line["units"]
            if not isinstance(sku, str) or not sku or sku in skus:
                raise ValueError("Each line must have a distinct SKU.")
            if type(units) is not int or not 1 <= units <= 2147483647:
                raise ValueError(f"{sku}: quantity must be a positive 32-bit integer.")
            skus.add(sku)

    def _basket(self, snapshot, supplier, lines, *, enforce_minimum=True):
        self._validate_lines(lines)
        priced = []
        for line in lines:
            sku, units = line["sku"], line["units"]
            product = self._product(snapshot, sku)
            offer = self._offer(snapshot, supplier, sku)
            if units < offer["moq"] or units % offer["pack"]:
                raise ValueError(f"{sku}: quantity must satisfy pack and MOQ.")
            if units + product["committed_units"] > product["cumulative_cap"]:
                raise ValueError(f"{sku}: cumulative SKU cap exceeded.")
            price = self._price(snapshot, offer, units)
            priced.append({**line, "unit_price": money(price), "line_total": money(price * units)})
        merchandise = sum((decimal(row["line_total"]) for row in priced), ZERO)
        terms = self._supplier(snapshot, supplier)
        if enforce_minimum and merchandise < decimal(terms["minimum_merchandise"]):
            raise ValueError("Supplier merchandise minimum not met.")
        fee = decimal(terms["order_fee"])
        shipping = decimal(terms["shipping_fee"]) if merchandise < decimal(terms["free_shipping_at"]) else ZERO
        return {"supplier": supplier, "lines": priced, "merchandise": merchandise,
                "order_fee": fee, "shipping": shipping, "total": merchandise + fee + shipping}

    def order_total_cost(self, supplier, lines):
        return format_order(self._basket(self._snapshot(), supplier, lines))

    def assess_order_timing(self, run_id, supplier, lines, exclusions, *, existing=None):
        """Check timing against current data before a graph draft or send."""
        s = self._snapshot()
        if s["state"]["run_id"] != run_id:
            raise ValueError("The exercise run changed.")
        start = date.fromisoformat(s["state"]["sim_date"])
        deadline = date.fromisoformat(s["state"]["deadline"])
        if existing is None:
            basket = self._basket(s, supplier, lines)
            available = decimal(s["state"]["budget"]) - decimal(s["reserved_and_spent"])
            if basket["total"] > available:
                raise ValueError("The basket exceeds the remaining budget.")
        timing = self._timing(s, supplier, lines, exclusions, start, deadline, existing is not None)
        if existing is None and all(line["on_time"] for line in timing):
            for candidate in s["suppliers"]:
                alternative = candidate["supplier"]
                if alternative == supplier or any(
                    order["supplier"] == alternative and not order.get("cancelled_on") for order in s["orders"]
                ):
                    continue
                try:
                    cost = self._basket(s, alternative, lines)["total"]
                except ValueError:
                    continue
                if cost > available:
                    continue
                option = self._timing(s, alternative, lines, exclusions, start, deadline, False)
                current_gaps = [line["remaining_gap_through_deadline"] or "9999-12-31" for line in timing]
                alternative_gaps = [line["remaining_gap_through_deadline"] or "9999-12-31" for line in option]
                if (all(line["on_time"] for line in option)
                        and all(new >= old for new, old in zip(alternative_gaps, current_gaps))
                        and alternative_gaps != current_gaps):
                    return timing, alternative
        return timing, None

    def _timing(self, s, supplier, lines, exclusions, start, deadline, frozen):
        timing = []
        reports = self._delay_reports(s)
        for line in lines:
            sku, units = line["sku"], line["units"]
            offer = self._offer(s, supplier, sku)
            if not frozen:
                offer = self._with_reported_lead(offer, reports.get((supplier, sku)))
            lead = line["lead_days"] if frozen else offer["effective_lead_days"]
            arrival = start + timedelta(days=lead)
            p = self._product(s, sku)
            _, demand, _, _ = self._demand(s, sku, exclusions.get(sku))
            receipts = self._receipts(s, sku)
            stockout = forecast(start, p["on_hand"], demand, receipts)
            gap = forecast(start, p["on_hand"], demand, [*receipts, (arrival, units)],
                           days=min(366, max(0, (deadline - start).days + 1)))
            timing.append({
                "sku": sku, "units": units, "master_lead_days": offer["lead_days"],
                "effective_lead_days": lead, "arrival": arrival.isoformat(),
                "deadline": deadline.isoformat(), "on_time": arrival <= deadline,
                "stockout_without_order": stockout.isoformat() if stockout else None,
                "remaining_gap_through_deadline": gap.isoformat() if gap else None,
                "lead_evidence": "Frozen draft lead time" if frozen and lead != offer["effective_lead_days"]
                else self._lead_evidence(s, offer),
            })
        return timing

    def create_purchase_order(self, run_id, idempotency_key, supplier, lines):
        self._validate_lines(lines)
        # SQL checks retries before checking current capacity, preserving idempotency.
        order = self._rpc("inventory_create_draft", p_run_id=str(UUID(str(run_id))),
                          p_key=idempotency_key, p_supplier=supplier, p_lines=lines)
        return format_order(order)

    def send_purchase_order(self, run_id, order_id):
        return format_order(self._rpc("inventory_send_order", p_run_id=str(UUID(str(run_id))),
                                      p_order_id=str(UUID(str(order_id)))))

    def cancel_purchase_order(self, run_id, order_id, reason):
        return format_order(self._rpc("inventory_cancel_order", p_run_id=str(UUID(str(run_id))),
                                      p_order_id=str(UUID(str(order_id))), p_reason=reason))

    def log_decision(self, run_id, decision):
        return self._rpc("inventory_record_decision", p_run_id=str(UUID(str(run_id))), p_decision=decision)


    def plan_orders(self, exclude_sales_ids=None):
        """Greedily allocate the shared budget to the earliest stockout risks."""
        s = self._snapshot()
        start = date.fromisoformat(s["state"]["sim_date"])
        deadline = date.fromisoformat(s["state"]["deadline"])
        days = (deadline - start).days + 1
        budget = decimal(s["state"]["budget"]) - decimal(s["reserved_and_spent"])
        exclusions = exclude_sales_ids or {}
        reports = self._delay_reports(s)
        offers = [self._with_reported_lead(offer, reports.get((offer["supplier"], offer["sku"])))
                  for offer in s["offers"]]
        for sku in exclusions:
            self._product(s, sku)

        risks = []
        for p in s["products"]:
            sku = p["sku"]
            _, units_90, _, _ = self._demand(s, sku, exclusions.get(sku))
            receipts = self._receipts(s, sku)
            first = forecast(start, p["on_hand"], units_90, receipts)
            risks.append((first or date.max, sku, p, units_90, receipts))

        groups = {}
        spent = ZERO
        assessments = []
        for first, sku, p, units_90, receipts in sorted(risks):
            assessment = {
                "sku": sku, "stockout_without_plan": None if first == date.max else first.isoformat(),
                "proposed_units": 0, "arrival": None, "lead_evidence": None,
            }
            assessments.append(assessment)
            if days <= 0 or units_90 == 0:
                assessment["reason"] = "Planning window elapsed." if days <= 0 else "Zero demand."
                continue

            deadline_receipts = [(due, units) for due, units in receipts if due <= deadline]
            levels = list(projected_balances(start, p["on_hand"], units_90, deadline_receipts, days))
            safety = p["safety_stock"] * DAYS
            need = max(0, -min(levels), safety - levels[-1])
            assessment.update(
                receipts_by_deadline=sum(units for _, units in deadline_receipts),
                receipts_after_deadline=sum(units for due, units in receipts if due > deadline),
                required_additional_units=ceil(Decimal(need) / DAYS),
                pre_plan_requirement=str(round(Decimal(need) / DAYS, 2)),
            )
            if not need:
                self._plan_coverage(assessment, start, levels, safety)
                assessment["reason"] = "Scheduled inventory covers demand and deadline safety stock."
                continue

            candidates = []
            for offer in offers:
                if offer["sku"] != sku:
                    continue
                lead = offer["effective_lead_days"]
                if lead >= days:
                    continue
                supplier = offer["supplier"]
                pack = offer["pack"]
                cap = p["cumulative_cap"] - p["committed_units"]
                target = max(0, -min(levels[lead:]), safety - levels[-1])
                if not target:
                    continue
                existing_lines = groups.get(supplier, {}).get("lines", [])
                existing_total = groups.get(supplier, {}).get("total", ZERO)
                minimum = decimal(self._supplier(s, supplier)["minimum_merchandise"])
                for units in range(pack_up(offer["moq"], pack), cap + 1, pack):
                    lines = [{"sku": line["sku"], "units": line["units"]} for line in existing_lines]
                    basket = self._basket(s, supplier, [*lines, {"sku": sku, "units": units}],
                                          enforce_minimum=False)
                    incremental = basket["total"] - existing_total
                    if basket["merchandise"] < minimum or spent + incremental > budget:
                        continue
                    arrival = start + timedelta(days=lead)
                    remaining_gap = forecast(start, p["on_hand"], units_90,
                                             [*deadline_receipts, (arrival, units)], days)
                    # Prefer closing all gaps, then postponing unavoidable gaps and covering the target.
                    rank = (remaining_gap is not None, -(remaining_gap or date.max).toordinal(),
                            max(0, target - units * DAYS), incremental, lead, units, supplier)
                    candidates.append((rank, basket, offer, arrival))
            lead = None
            if not candidates:
                assessment["reason"] = "No feasible offer before the deadline with remaining budget and SKU capacity."
            else:
                rank, basket, offer, arrival = min(candidates, key=lambda candidate: candidate[0])
                groups[offer["supplier"]] = basket
                spent += rank[3]
                assessment.update(
                    proposed_units=rank[5], supplier=offer["supplier"], arrival=arrival.isoformat(),
                    lead_evidence=self._lead_evidence(s, offer),
                    reason="Packs selected by urgency, remaining coverage, and incremental delivered cost.",
                )
                lead = (arrival - start).days
                levels = [balance + (rank[5] * DAYS if offset >= lead else 0)
                          for offset, balance in enumerate(levels)]

            self._plan_coverage(assessment, start, levels, safety, lead)

        return {
            "run_id": s["state"]["run_id"], "deadline": deadline.isoformat(),
            "method": "Urgency-first heuristic; no global optimality guarantee.",
            "excluded_sales_ids": {sku: sorted(set(ids)) for sku, ids in exclusions.items()},
            "available_budget": money(budget), "planned_total": money(spent),
            "unallocated_budget": money(budget - spent),
            "orders": [format_order(groups[supplier]) for supplier in sorted(groups)],
            "assessments": assessments,
        }

    @staticmethod
    def _plan_coverage(assessment, start, levels, safety, lead=None):
        gaps = stockout_gaps(start, levels)
        safety_deficit = max(0, safety - levels[-1])
        uncovered = max(safety_deficit, -min(levels))
        assessment.update(
            remaining_gap=gaps[0]["start"] if gaps else None,
            stockout_gaps=gaps,
            uncovered_units=ceil(Decimal(uncovered) / DAYS),
            projected_deadline_inventory=str(round(Decimal(levels[-1]) / DAYS, 2)),
            deadline_safety_stock=safety // DAYS,
            coverage_warning="The proposed quantity and scheduled receipts cover less than deadline needs."
            if uncovered else None,
        )
        if lead is not None:
            pre_arrival = max(0, -min(levels[:lead], default=0))
            actionable = max(safety_deficit, -min(levels[lead:]))
            assessment.update(
                pre_arrival_stockout_gaps=stockout_gaps(start, levels[:lead]),
                peak_pre_arrival_deficit=str(round(Decimal(pre_arrival) / DAYS, 2)),
                peak_pre_arrival_deficit_units=ceil(Decimal(pre_arrival) / DAYS),
                post_arrival_stockout_gaps=stockout_gaps(start + timedelta(days=lead), levels[lead:]),
                actionable_shortfall_units=ceil(Decimal(actionable) / DAYS),
            )
            if pre_arrival and not actionable:
                assessment["coverage_warning"] = (
                    "A stockout is projected before the proposed arrival. Deadline coverage after arrival meets the target."
                )
