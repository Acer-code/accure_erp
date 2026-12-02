from mongodb.mongodb_connection import mongodbclient
from logger import logging
from bson import ObjectId
import uuid
import re
from datetime import datetime, timedelta, timezone


class inventory_manager(mongodbclient):

    def __init__(self, product_name=None, product_id=None, quantity=None,
                 purchase_date=None, lot_no=None, supplier=None, price=None, tax_rate=None,
                 model_no=None, supplier_address=None, serial_numbers=None, product_type=None,
                 warranty_until=None, reason="",
                 parent_product_name="", part_category=None, hologram_numbers=None,
                 created_by=None, invoice_no="", serial_lots=None, merge_target_id=None):

        super().__init__()

        # "Add Existing Product": _id of the exact lot the user picked in the UI.
        # When set, add_or_merge() adds into THAT lot (and fails if it is gone).
        self.merge_target_id = merge_target_id

        self.serial_lots = list(serial_lots or [])
        self.taken_lots = {}

        self.product_name = product_name
        self.product_id = product_id
        self.lot_no = lot_no
        self.supplier = supplier
        self.price = price
        self.tax_rate = tax_rate
        self.purchase_date = purchase_date
        self.quantity = quantity
        self.model_no = model_no
        self.supplier_address = supplier_address
        self.invoice_no = (invoice_no or "").strip()
        self.serial_numbers = serial_numbers or []
        # "product" | "spare_parts" | "damaged" | "accessories"
        self.product_type = product_type or "product"
        # only meaningful for "damaged" entries created from a swapped-out
        # faulty part: warranty_until carries the source shipment lot's
        # warranty expiry forward (so /inventory/'s dynamic warranty_status
        # calc picks it up), and reason records why it's flagged (e.g. which
        # service/serial it was pulled from when it's already out of warranty)
        self.warranty_until = warranty_until
        self.reason = reason
        # spare_parts / service_parts only
        self.parent_product_name = parent_product_name or ""
        self.part_category = part_category or None      # service_parts: "purchase" | "warranty"
        self.hologram_numbers = list(hologram_numbers or [])
        # username of whoever raised this add/update — set on create, and
        # refreshed as updated_by whenever an existing lot is merged into
        self.created_by = created_by

    # ------------------------------------------------------------------
    # Zero-quantity rule: when a lot's quantity reaches 0, a plain "product"
    # lot (or an old lot with no product_type) is KEPT as a 0-quantity row so
    # it shows as out of stock. Every other type (spare_parts, service_parts,
    # accessories, damaged/faulty) is AUTO-DELETED at 0.
    # ------------------------------------------------------------------
    @staticmethod
    def _keeps_zero_row(product_type):
        return (product_type or "product") == "product"

    # ------------------------------------------------------------------
    # Stock batches: every time units are added to an existing lot we keep
    # WHEN they arrived and the warranty that goes with them, so one lot can
    # hold e.g. 10 units from 1 Jan and 5 units from 20 Mar, each with its own
    # warranty left. Lots that never had a batch recorded are treated as a
    # single batch built from the lot's own purchase_date / warranty_until.
    # ------------------------------------------------------------------
    @staticmethod
    def _ymd(value):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", str(value or "").strip())
        return m.group(1) if m else None

    @staticmethod
    def _period_days(received, warranty_until):
        r, w = inventory_manager._ymd(received), inventory_manager._ymd(warranty_until)
        if not r or not w:
            return None
        try:
            d = (datetime.strptime(w, "%Y-%m-%d") - datetime.strptime(r, "%Y-%m-%d")).days
        except ValueError:
            return None
        return d if d >= 0 else None

    @staticmethod
    def batches_after_increase(lot, added_qty, received_date, warranty_until=None, added_by=None, source="edit"):
        """Returns the lot's new `batches` list after `added_qty` units that arrived on `received_date`
        are added. If warranty_until isn't given it is worked out from the lot's existing warranty
        period (warranty_until - received date of the latest batch) applied to the new arrival date."""
        ymd = inventory_manager._ymd
        batches = [dict(b) for b in (lot.get("batches") or [])]
        old_qty = int(lot.get("quantity", 0) or 0)
        if not batches and old_qty > 0:
            batches.append({"batch_id": uuid.uuid4().hex, "quantity": old_qty,
                            "received_date": ymd(lot.get("purchase_date")),
                            "warranty_until": ymd(lot.get("warranty_until")),
                            "added_by": lot.get("created_by"), "added_on": None, "source": "initial"})
        received = ymd(received_date)
        w = ymd(warranty_until)
        if not w and received:
            ref = batches[-1] if batches else {"received_date": lot.get("purchase_date"),
                                                 "warranty_until": lot.get("warranty_until")}
            days = inventory_manager._period_days(ref.get("received_date"), ref.get("warranty_until"))
            if days is not None:
                w = (datetime.strptime(received, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")
        batches.append({"batch_id": uuid.uuid4().hex, "quantity": int(added_qty),
                        "received_date": received, "warranty_until": w,
                        "added_by": added_by, "added_on": datetime.now(timezone.utc).isoformat(),
                        "source": source})
        return batches

    @staticmethod
    def batches_view(lot):
        """Per-batch picture for the View screen: how much arrived, how much of it is still in stock
        (stock leaves oldest-first, so what is left is assigned newest batch first) and the warranty left."""
        ymd = inventory_manager._ymd
        qty = int(lot.get("quantity", 0) or 0)
        batches = [dict(b) for b in (lot.get("batches") or [])]
        if not batches and qty > 0:
            batches = [{"batch_id": "initial", "quantity": qty, "received_date": ymd(lot.get("purchase_date")),
                        "warranty_until": ymd(lot.get("warranty_until")), "source": "initial"}]
        remaining, out = qty, []
        for b in reversed(batches):
            take = min(int(b.get("quantity", 0) or 0), remaining)
            remaining -= take
            out.append({**b, "in_stock": take})
        out.reverse()
        if remaining > 0:   # units added through other paths (assembly, shipment...) with no date recorded
            out.insert(0, {"batch_id": "untracked", "quantity": None, "in_stock": remaining,
                           "received_date": None, "warranty_until": None, "source": "untracked"})
        today = datetime.now(timezone.utc).replace(tzinfo=None).date()
        for b in out:
            w = ymd(b.get("warranty_until"))
            b["warranty_until"] = w
            if w:
                try:
                    left = (datetime.strptime(w, "%Y-%m-%d").date() - today).days
                except ValueError:
                    left = None
                b["warranty_days_left"] = left
                b["warranty_status"] = None if left is None else ("under warranty" if left >= 0 else "over warranty")
        return out

    def add(self, collection_name):
        try:
            product_dic = {
                "product_name": self.product_name,
                "product_id": self.product_id,
                "lot_no": self.lot_no,
                "supplier": self.supplier,
                "supplier_address": self.supplier_address,
                "invoice_no": self.invoice_no,
                "price": self.price,
                "tax_rate": self.tax_rate,
                "purchase_date": self.purchase_date,
                "quantity": self.quantity,
                "model_no": self.model_no,
                "serial_numbers": self.serial_numbers,
                "product_type": self.product_type,
                "warranty_until": self.warranty_until,
                "reason": self.reason,
                "created_by": self.created_by,
                "updated_by": self.created_by,
            }
            if self.serial_lots:
                product_dic["serial_lots"] = self.serial_lots
            if self.product_type in ("spare_parts", "service_parts"):
                product_dic["parent_product_name"] = self.parent_product_name
                product_dic["part_category"] = self.part_category
                product_dic["hologram_numbers"] = self.hologram_numbers
            product = super().add(collection_name=collection_name, dictionary=product_dic)
            logging.info("product added successfully")
            return product
        except Exception as e:
            logging.error("adding product to inventory was failed!")
            raise Exception(e)

    def add_or_merge(self, collection_name):
        """
        Used by the "Add Existing Product" restock flow. If an entry already
        exists for this exact product_name + model_no + product_type (both
        name and model must match exactly, product_id is NOT used), or the
        user picked a specific lot (merge_target_id), the new serial numbers are appended to it and its
        quantity is increased — instead of creating a second, separate
        document for the same product (which used to make the table/eye-view
        ambiguous about which lot's quantity/serials belong to which row).
        Otherwise a fresh entry is created, same as add().

        Category-change-by-serial: if a serial number being added here is
        already on file under a *different* product_type entry anywhere in
        inventory, that unit is pulled out of its old entry (1 unit + that
        serial removed; the old entry is kept at 0 if it is a "product" lot,
        auto-deleted if it is any other type) and lands in the
        product_type being added now. This is how a unit gets flagged
        faulty (product_type="damaged") when it's re-added as damaged even
        though it was previously a product/spare_parts/service_parts/
        accessories entry, and how it comes back OUT of "damaged" once it's
        re-added under its real category. The duplicate-serial guard below
        (a serial found on the exact same product_id + model_no +
        product_type) is reserved for product_type "product" only — every
        other type that flows through here (accessories, damaged) is
        allowed to reuse a serial number already on file under the same lot.
        """
        try:
            # A lot is merged into ONLY when product_name AND model_no are both exactly
            # the same (and the type). A different name with the same model, or the same
            # name with a different model, always stays a separate entry.
            # model_no None / "" both mean "no model".
            target_key = {
                "product_name": self.product_name,
                "model_no": self.model_no if self.model_no else {"$in": [None, ""]},
                "product_type": self.product_type,
            }
            if self.product_type == "product":
                target_key["product_type"] = {"$in": [None, "", "product"]}

            duplicates = []
            for serial in list(self.serial_numbers):
                owners = self.get_data(collection_name=collection_name, query={"serial_numbers": serial})
                for owner in owners:
                    same_lot = (
                        (owner.get("product_name") or "") == (self.product_name or "")
                        and (owner.get("model_no") or "") == (self.model_no or "")
                        and (owner.get("product_type") or "product") == (self.product_type or "product")
                    )
                    if same_lot:
                        # duplicate-serial guard only ever applies to
                        # product_type "product" — accessories/damaged (the
                        # other types that flow through add_or_merge) are
                        # allowed to reuse a serial number already on file
                        # under the very same lot too.
                        if self.product_type == "product":
                            duplicates.append(serial)
                        continue

                    owner_serials = owner.get("serial_numbers") or []
                    remaining_serials = [s for s in owner_serials if s != serial]
                    new_owner_quantity = max(int(owner.get("quantity", 0) or 0) - 1, 0)
                    # "product" lots stay at 0; every other type is auto-deleted at 0
                    self._decrement_or_delete(collection_name, owner["_id"], new_owner_quantity,
                                              {"serial_numbers": remaining_serials})
                    logging.info(
                        f"serial {serial} moved out of '{owner.get('product_type', 'product')}' "
                        f"into '{self.product_type}'"
                    )

            if duplicates:
                raise Exception(f"serial number(s) already exist on this product: {', '.join(duplicates)}")

            if self.merge_target_id:
                existing = self.get_data(collection_name=collection_name,
                                         query={"_id": ObjectId(str(self.merge_target_id))})
                if not existing:
                    raise Exception("selected existing product was not found, refresh and try again")
            else:
                existing = self.get_data(collection_name=collection_name, query=target_key)
            if existing:
                entry = existing[0]
                current_serials = entry.get("serial_numbers") or []
                merged_serials = current_serials + list(self.serial_numbers)
                new_quantity = int(entry.get("quantity", 0) or 0) + int(self.quantity or 0)

                update_values = {
                    "serial_numbers": merged_serials,
                    "quantity": new_quantity,
                    "lot_no": self.lot_no,
                    "supplier": self.supplier,
                    "supplier_address": self.supplier_address,
                    "invoice_no": self.invoice_no,
                    "price": self.price,
                    "tax_rate": self.tax_rate,
                    "purchase_date": self.purchase_date,
                    "updated_by": self.created_by,
                }
                if self.serial_lots:
                    update_values["serial_lots"] = (entry.get("serial_lots") or []) + self.serial_lots
                if int(self.quantity or 0) > 0:
                    update_values["batches"] = self.batches_after_increase(
                        entry, int(self.quantity or 0), self.purchase_date, self.warranty_until,
                        self.created_by, source="restock")
                self.update_data(
                    collection_name=collection_name,
                    query={"_id": ObjectId(entry["_id"])},
                    update_values=update_values
                )
                logging.info(f"merged {self.quantity} unit(s) into existing '{self.product_type}' inventory entry for {self.product_id}")
                return {"mode": "merged", "product_id": self.product_id, "quantity_added": self.quantity}

            return self.add(collection_name=collection_name)

        except Exception as e:
            logging.error("adding/merging inventory entry failed!")
            raise Exception(e)

    def add_part(self, collection_name):
        """
        Manual add for spare_parts / service_parts (same shape the shipment sync creates):
        tracked by quantity, no serials, auto-generated product_id. Merges into an existing
        entry only when part name + parent product + type + category + received date +
        warranty date all match; hologram numbers (if given) are appended to it.
        """
        try:
            warranty_until = self.warranty_until or None
            match_query = {
                "product_name": self.product_name,
                "parent_product_name": self.parent_product_name,
                "product_type": self.product_type,
                "purchase_date": self.purchase_date,
                "warranty_until": warranty_until,
            }
            if self.part_category:
                match_query["part_category"] = self.part_category
            if self.invoice_no:
                match_query["invoice_no"] = self.invoice_no

            existing = self.get_data(collection_name=collection_name, query=match_query)
            if existing:
                entry = existing[0]
                holograms = list(entry.get("hologram_numbers") or []) + self.hologram_numbers
                self.update_data(
                    collection_name=collection_name,
                    query={"_id": ObjectId(entry["_id"])},
                    update_values={"quantity": int(entry.get("quantity", 0) or 0) + int(self.quantity or 0),
                                   "hologram_numbers": holograms,
                                   "updated_by": self.created_by,
                                   **({"batches": self.batches_after_increase(
                                       entry, int(self.quantity or 0), self.purchase_date, warranty_until,
                                       self.created_by, source="restock")} if int(self.quantity or 0) > 0 else {})}
                )
                return {"mode": "merged", "product_id": entry.get("product_id"), "quantity_added": self.quantity}

            self.product_id = f"SP-{uuid.uuid4().hex[:8].upper()}"
            self.warranty_until = warranty_until
            self.model_no = ""
            self.serial_numbers = []
            return self.add(collection_name=collection_name)
        except Exception as e:
            logging.error("adding spare/service part failed!")
            raise Exception(e)

    def _take_lots(self, entry, serials):
        lots = {x.get("serial_number"): x.get("lot_no") for x in (entry.get("serial_lots") or [])}
        for sn in serials:
            self.taken_lots[sn] = lots.get(sn) or (entry.get("lot_no") or "")
        if "serial_lots" not in entry:
            return {}
        gone = set(serials)
        return {"serial_lots": [x for x in (entry.get("serial_lots") or []) if x.get("serial_number") not in gone]}

    def lots_for(self, serials):
        return [{"serial_number": sn, "lot_no": self.taken_lots.get(sn, "")} for sn in (serials or []) if sn]

    def restock_returned_units(self, collection_name, product_id, product_name, model_no, quantity, serial_numbers=None, serial_lots=None):
        try:
            query = {"product_name": product_name}   # product_id is not part of a product's identity
            if model_no:
                query["model_no"] = model_no
            else:
                query["model_no"] = {"$in": [None, ""]}
            serial_numbers = list(dict.fromkeys(s for s in (serial_numbers or []) if s))
            query["product_type"] = {"$ne": "damaged"}
            existing = self.get_data(collection_name=collection_name, query=query)
            existing.sort(key=lambda e: 0 if (e.get("product_type") or "product") == "product" else 1)
            if existing:
                entry = existing[0]
                current_serials = entry.get("serial_numbers") or []
                merged_serials = current_serials + [s for s in serial_numbers if s not in current_serials]
                added = len(merged_serials) - len(current_serials)
                add_qty = added if serial_numbers else int(quantity or 0)
                new_quantity = int(entry.get("quantity", 0) or 0) + add_qty
                self.update_data(
                    collection_name=collection_name,
                    query={"_id": ObjectId(entry["_id"])},
                    update_values={"serial_numbers": merged_serials, "quantity": new_quantity,
                                   **({"serial_lots": (entry.get("serial_lots") or []) + [x for x in serial_lots if x.get("serial_number") in set(merged_serials) - set(current_serials)]} if serial_lots else {})}
                )
                logging.info(f"restocked {quantity} returned unit(s) into existing inventory entry for {product_id}")
                return {"mode": "merged", "product_id": product_id, "quantity_added": quantity}

            from datetime import datetime, timezone
            fallback = inventory_manager(
                product_name=product_name,
                product_id=product_id,
                model_no=model_no or "",
                quantity=quantity,
                purchase_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                lot_no="",
                supplier="",
                price="",
                tax_rate=0,
                serial_numbers=list(serial_numbers or []),
                product_type="product",
                serial_lots=serial_lots,
            )
            logging.info(f"original lot for {product_id} no longer exists — created fallback entry for returned stock")
            return fallback.add(collection_name=collection_name)

        except Exception as e:
            logging.error("restocking returned unit(s) failed!")
            raise Exception(e)

    def update(self, collection_name, query, update_values, many=False):
        try:
            new_quantity = update_values.get("quantity")
            doomed = []
            if new_quantity is not None and int(new_quantity or 0) <= 0:
                update_values = dict(update_values, quantity=0)
                for d in self.get_data(collection_name=collection_name, query=query):
                    final_type = update_values.get("product_type") or d.get("product_type")
                    if not self._keeps_zero_row(final_type):
                        doomed.append(d["_id"])

            data = super().update_data(collection_name=collection_name, query=query,
                                         update_values=update_values, many=many)

            for _id in doomed:
                super().delete_data(collection_name=collection_name, query={"_id": ObjectId(str(_id))})
                logging.info(f"entry {_id} reached quantity 0 — auto-deleted")

            logging.info("value was updated to the inventory!")
            return data
        except Exception as e:
            logging.error("data updation unsuccessful")
            raise Exception(e)

    def _decrement_or_delete(self, collection_name, entry_id, new_quantity, extra_update_values=None):
        new_quantity = max(int(new_quantity or 0), 0)
        if new_quantity == 0:
            docs = self.get_data(collection_name=collection_name, query={"_id": ObjectId(str(entry_id))})
            ptype = docs[0].get("product_type") if docs else "product"
            if not self._keeps_zero_row(ptype):
                super().delete_data(collection_name=collection_name, query={"_id": ObjectId(str(entry_id))})
                logging.info(f"quantity reached 0 for entry {entry_id} ({ptype}) — auto-deleted")
                return
        update_values = {"quantity": new_quantity}
        if extra_update_values:
            update_values.update(extra_update_values)
        if new_quantity == 0 and "serial_numbers" in update_values:
            update_values["serial_numbers"] = []   # nothing left in stock -> no stray serials
        self.update_data(collection_name=collection_name, query={"_id": ObjectId(str(entry_id))},
                          update_values=update_values)
        if new_quantity == 0:
            logging.info(f"quantity reached 0 for entry {entry_id} — kept in inventory as out of stock")

    def get_data(self, collection_name, query=None, projection=None, sort=None, skip=None, limit=None):
        try:
            extra = {}
            if projection is not None:
                extra["projection"] = projection
            if sort is not None:
                extra["sort"] = sort
            if skip is not None:
                extra["skip"] = skip
            if limit is not None:
                extra["limit"] = limit
            dataset = super().get_data(collection_name=collection_name, query=query, **extra)
            logging.info("inventory data was fetched successfully")
            return dataset
        except Exception as e:
            logging.error("inventory dataset cannot be fetched!")
            raise Exception(e)

    def delete(self, collection_name):
        try:
            existing = self.get_data(collection_name=collection_name, query={"product_id": self.product_id})
            if not existing:
                raise Exception(f"no product found with id {self.product_id}")

            deleted = super().delete_data(collection_name=collection_name,
                                            query={"product_id": self.product_id})
            logging.info("product was successfully deleted from inventory")
            return deleted
        except Exception as e:
            logging.error("product deletion was unsuccessful")
            raise Exception(e)

    def get_available_quantity(self, collection_name, product_id, model_no=None, product_name=None, product_type=None):
        try:
            query = self._identity_query(product_id, product_name, model_no, product_type)
            entries = self.get_data(collection_name=collection_name, query=query)
            return sum(int(e.get("quantity", 0) or 0) for e in entries)
        except Exception as e:
            logging.error("checking available quantity failed!")
            raise Exception(e)

    @staticmethod
    def _part_query(product_name, product_type, parent_product_name=None, extra=None):
        q = {"product_name": product_name, "product_type": product_type}
        if parent_product_name:
            q["parent_product_name"] = parent_product_name
        if extra:
            q.update(extra)
        return q

    def get_available_quantity_by_name(self, collection_name, product_name, product_type, parent_product_name=None):
        try:
            entries = self.get_data(
                collection_name=collection_name,
                query=self._part_query(product_name, product_type, parent_product_name)
            )
            return sum(int(e.get("quantity", 0) or 0) for e in entries)
        except Exception as e:
            logging.error("checking available quantity by name failed!")
            raise Exception(e)

    def get_hologram_available_by_name(self, collection_name, product_name, product_type, parent_product_name=None):
        try:
            entries = self.get_data(
                collection_name=collection_name,
                query=self._part_query(product_name, product_type, parent_product_name)
            )
            return sum(len(e.get("hologram_numbers") or []) for e in entries)
        except Exception as e:
            logging.error("checking available hologram numbers by name failed!")
            raise Exception(e)

    @staticmethod
    def _lot_snapshot(entry, take):
        return {
            "supplier": entry.get("supplier") or "",
            "supplier_address": entry.get("supplier_address") or "",
            "invoice_no": entry.get("invoice_no") or "",
            "purchase_date": entry.get("purchase_date") or "",
            "lot_no": entry.get("lot_no") or "",
            "quantity": take,
        }

    def consume_quantity(self, collection_name, product_name, product_type, quantity, parent_product_name=None, collect=None):
        try:
            entries = self.get_data(
                collection_name=collection_name,
                query=self._part_query(product_name, product_type, parent_product_name, {"quantity": {"$gt": 0}})
            )
            entries.sort(key=lambda e: e.get("purchase_date") or "")

            remaining = quantity
            for entry in entries:
                if remaining <= 0:
                    break
                available = int(entry.get("quantity", 0) or 0)
                take = min(remaining, available)
                if take <= 0:
                    continue
                if collect is not None:
                    collect.append(self._lot_snapshot(entry, take))
                self._decrement_or_delete(collection_name, entry["_id"], available - take)
                remaining -= take

            if remaining > 0:
                raise Exception(f"insufficient stock for '{product_name}', short by {remaining}")

            logging.info(f"consumed {quantity} unit(s) of '{product_name}' from {product_type}")
            return quantity
        except Exception as e:
            logging.error("consuming quantity from inventory failed!")
            raise Exception(e)

    def restock_quantity(self, collection_name, product_name, product_type, quantity, updated_by=None, parent_product_name=None):
        try:
            quantity = int(quantity or 0)
            if quantity <= 0:
                return {"mode": "skipped", "quantity_added": 0}

            entries = self.get_data(
                collection_name=collection_name,
                query=self._part_query(product_name, product_type, parent_product_name)
            )
            if entries:
                entries.sort(key=lambda e: e.get("purchase_date") or "")
                entry = entries[-1]
                new_quantity = int(entry.get("quantity", 0) or 0) + quantity
                update_values = {"quantity": new_quantity}
                if updated_by:
                    update_values["updated_by"] = updated_by
                self.update_data(collection_name=collection_name, query={"_id": ObjectId(entry["_id"])},
                                 update_values=update_values)
                logging.info(f"restocked {quantity} unit(s) of '{product_name}' into existing {product_type} entry")
                return {"mode": "merged", "quantity_added": quantity}

            from datetime import datetime, timezone
            product_dic = {
                "product_name": product_name,
                "parent_product_name": parent_product_name or "",
                "product_id": f"SP-{uuid.uuid4().hex[:8].upper()}",
                "lot_no": "",
                "supplier": "",
                "supplier_address": "",
                "price": 0,
                "tax_rate": 0,
                "purchase_date": datetime.now(timezone.utc).date().isoformat(),
                "quantity": quantity,
                "model_no": "",
                "serial_numbers": [],
                "product_type": product_type,
                "part_category": None,
                "warranty_until": None,
                "hologram_numbers": [],
                "reason": "restocked from assembly edit",
                "created_by": updated_by,
                "updated_by": updated_by,
            }
            super().add(collection_name=collection_name, dictionary=product_dic)
            logging.info(f"created new {product_type} entry for restocked '{product_name}'")
            return {"mode": "created", "quantity_added": quantity}
        except Exception as e:
            logging.error("restocking quantity into inventory failed!")
            raise Exception(e)

    def allocate_hologram_numbers_by_name(self, collection_name, product_name, product_type, quantity, parent_product_name=None, collect=None):
        try:
            entries = self.get_data(
                collection_name=collection_name,
                query=self._part_query(product_name, product_type, parent_product_name, {"quantity": {"$gt": 0}})
            )
            entries.sort(key=lambda e: e.get("purchase_date") or "")

            total_hologram = sum(len(e.get("hologram_numbers") or []) for e in entries)
            if total_hologram < quantity:
                raise Exception(
                    f"only {total_hologram} hologram number(s) on file for '{product_name}', need {quantity}"
                )

            remaining = quantity
            allocated = []
            for entry in entries:
                if remaining <= 0:
                    break
                available_qty = int(entry.get("quantity", 0) or 0)
                available_hologram = entry.get("hologram_numbers") or []
                take = min(remaining, available_qty, len(available_hologram))
                if take <= 0:
                    continue
                taken = available_hologram[:take]
                leftover_hologram = available_hologram[take:]
                new_quantity = available_qty - take
                if collect is not None:
                    collect.append(self._lot_snapshot(entry, take))
                self._decrement_or_delete(collection_name, entry["_id"], new_quantity,
                                           {"hologram_numbers": leftover_hologram})
                allocated.extend(taken)
                remaining -= take

            if remaining > 0:
                raise Exception(f"insufficient hologram-tagged stock for '{product_name}', short by {remaining}")

            logging.info(f"allocated {len(allocated)} hologram number(s) for '{product_name}'")
            return allocated
        except Exception as e:
            logging.error("hologram number allocation failed!")
            raise Exception(e)

    def allocate_specific_holograms(self, collection_name, hologram_numbers, product_name=None):
        try:
            wanted = list(dict.fromkeys(str(h).strip() for h in (hologram_numbers or []) if h and str(h).strip()))
            if not wanted:
                return []
            query = {"hologram_numbers": {"$in": wanted}, "product_type": {"$in": ["spare_parts", "service_parts"]}}
            if product_name:
                query["product_name"] = product_name
            lots = self.get_data(collection_name=collection_name, query=query)

            found = {}
            for lot in lots:
                for h in (lot.get("hologram_numbers") or []):
                    if h in wanted and h not in found:
                        found[h] = lot["_id"]
            missing = [h for h in wanted if h not in found]
            if missing:
                raise Exception(f"hologram number(s) not available in inventory: {', '.join(missing[:10])}")

            for lot in lots:
                taken = [h for h in wanted if found.get(h) == lot["_id"]]
                if not taken:
                    continue
                leftover = [h for h in (lot.get("hologram_numbers") or []) if h not in taken]
                new_quantity = int(lot.get("quantity", 0) or 0) - len(taken)
                self._decrement_or_delete(collection_name, lot["_id"], new_quantity, {"hologram_numbers": leftover})

            logging.info(f"allocated {len(wanted)} specific hologram number(s)")
            return wanted
        except Exception as e:
            logging.error("allocating specific hologram number(s) failed!")
            raise Exception(e)

    def consume_from_lot(self, collection_name, lot_id, quantity, product_name=None):
        try:
            quantity = int(quantity or 0)
            if quantity <= 0:
                raise Exception("quantity must be greater than 0")
            lots = self.get_data(collection_name=collection_name, query={"_id": ObjectId(lot_id)})
            if not lots:
                raise Exception("selected inventory item was not found, refresh and try again")
            lot = lots[0]
            if product_name and lot.get("product_name") != product_name:
                raise Exception("selected inventory item changed, refresh and try again")
            available = int(lot.get("quantity", 0) or 0)
            if available < quantity:
                raise Exception(f"insufficient stock for '{lot.get('product_name')}': only {available} available")
            serials = lot.get("serial_numbers") or []
            taken = serials[:min(quantity, len(serials))]
            self._decrement_or_delete(collection_name, lot["_id"], available - quantity,
                                       {"serial_numbers": serials[len(taken):]})
            logging.info(f"consumed {quantity} unit(s) from lot {lot_id}")
            return taken
        except Exception as e:
            logging.error("consuming from specific lot failed!")
            raise Exception(e)

    @staticmethod
    def _model_query(model_no):
        if not model_no or not str(model_no).strip():
            return {"$in": [None, ""]}
        return {"$regex": "^\\s*" + re.escape(str(model_no).strip()) + "\\s*$", "$options": "i"}

    @staticmethod
    def _text_query(value):
        return {"$regex": "^\\s*" + re.escape(str(value).strip()) + "\\s*$", "$options": "i"}

    def _identity_query(self, product_id, product_name=None, model_no=None, product_type=None):
        if product_name and str(product_name).strip():
            q = {"product_name": self._text_query(product_name), "model_no": self._model_query(model_no)}
        else:
            q = {"product_id": product_id}
            if model_no is not None:
                q["model_no"] = self._model_query(model_no)
        t = (product_type or "").strip()
        if t == "product":
            q["product_type"] = {"$in": [None, "", "product"]}
        elif t:
            q["product_type"] = t
        else:
            q["product_type"] = {"$ne": "damaged"}
        return q

    def list_available_serials(self, collection_name, product_id, model_no=None, product_name=None, product_type=None):
        try:
            query = self._identity_query(product_id, product_name, model_no, product_type)
            query["quantity"] = {"$gt": 0}
            entries = self.get_data(collection_name=collection_name, query=query)
            entries.sort(key=lambda e: e.get("purchase_date") or "")
            serials, seen = [], set()
            for entry in entries:
                lot_qty = int(entry.get("quantity", 0) or 0)
                for s in (entry.get("serial_numbers") or [])[:lot_qty]:
                    key = str(s).strip().lower()
                    if key not in seen:
                        seen.add(key)
                        serials.append(s)
            return serials
        except Exception as e:
            logging.error("listing available serial numbers failed!")
            raise Exception(e)

    def allocate_specific_serials(self, collection_name, product_id, serial_numbers, model_no=None, product_name=None, product_type=None):
        try:
            query = self._identity_query(product_id, product_name, model_no, product_type)
            query["quantity"] = {"$gt": 0}
            entries = self.get_data(collection_name=collection_name, query=query)

            allocated = []
            for serial in serial_numbers:
                match = next((e for e in entries
                              if int(e.get("quantity", 0) or 0) > 0 and serial in (e.get("serial_numbers") or [])), None)
                if not match:
                    variant_note = f" (model {model_no})" if model_no else ""
                    raise Exception(f"serial number {serial} is not available for product {product_id}{variant_note}")

                leftover_serials = [s for s in (match.get("serial_numbers") or []) if s != serial]
                new_quantity = int(match.get("quantity", 0) or 0) - 1
                lot_update = self._take_lots(match, [serial])
                self._decrement_or_delete(collection_name, match["_id"], new_quantity,
                                           {"serial_numbers": leftover_serials, **lot_update})
                match.update(lot_update)
                match["serial_numbers"] = leftover_serials
                match["quantity"] = new_quantity

                allocated.append(serial)

            logging.info(f"allocated {len(allocated)} specific serial(s) for product {product_id}")
            return allocated
        except Exception as e:
            logging.error("allocating specific serial number(s) failed!")
            raise Exception(e)
        """
        Pulls `quantity` serial numbers out of inventory for product_id (oldest lots first),
        decrementing each lot's quantity and removing the used serials. Returns the list of
        serial numbers allocated. Raises if stock is insufficient.

        model_no disambiguates between variants that share the same product_id
        (e.g. the same product in black vs grey, each its own model_no lot) — when
        given, only lots for that exact model_no are eligible, so a request for
        one variant can never silently pull serials from another.
        """
        try:
            query = {"product_id": product_id, "quantity": {"$gt": 0}}
            if model_no is not None:
                query["model_no"] = model_no
            entries = self.get_data(
                collection_name=collection_name,
                query=query
            )
            entries.sort(key=lambda e: e.get("purchase_date") or "")

            remaining = quantity
            allocated = []

            for entry in entries:
                if remaining <= 0:
                    break

                available_serials = entry.get("serial_numbers") or []
                take = min(remaining, len(available_serials), int(entry.get("quantity", 0) or 0))
                if take <= 0:
                    continue

                taken_serials = available_serials[:take]
                leftover_serials = available_serials[take:]
                new_quantity = int(entry.get("quantity", 0) or 0) - take

                self.update_data(
                    collection_name=collection_name,
                    query={"_id": ObjectId(entry["_id"])},
                    update_values={"serial_numbers": leftover_serials, "quantity": new_quantity}
                )

                allocated.extend(taken_serials)
                remaining -= take

            if remaining > 0:
                variant_note = f" (model {model_no})" if model_no else ""
                raise Exception(f"insufficient stock for product {product_id}{variant_note}, short by {remaining}")

            logging.info(f"allocated {len(allocated)} serials for product {product_id}")
            return allocated

        except Exception as e:
            logging.error("serial allocation failed!")
            raise Exception(e)

    def unserialised_quantity(self, collection_name, product_id, model_no=None, product_name=None, product_type=None):
        try:
            query = self._identity_query(product_id, product_name, model_no, product_type)
            query["quantity"] = {"$gt": 0}
            entries = self.get_data(collection_name=collection_name, query=query)
            total = 0
            for e in entries:
                qty = int(e.get("quantity", 0) or 0)
                total += max(0, qty - len(e.get("serial_numbers") or []))
            return total
        except Exception as e:
            logging.error("counting unserialised units failed!")
            raise Exception(e)

    def allocate_unserialised_units(self, collection_name, product_id, quantity, model_no=None, product_name=None, product_type=None):
        try:
            query = self._identity_query(product_id, product_name, model_no, product_type)
            query["quantity"] = {"$gt": 0}
            entries = self.get_data(collection_name=collection_name, query=query)
            entries.sort(key=lambda e: e.get("purchase_date") or "")

            remaining = quantity
            for entry in entries:
                if remaining <= 0:
                    break
                qty = int(entry.get("quantity", 0) or 0)
                free = qty - len(entry.get("serial_numbers") or [])
                take = min(remaining, free)
                if take <= 0:
                    continue
                self._decrement_or_delete(collection_name, entry["_id"], qty - take)
                remaining -= take

            if remaining > 0:
                variant_note = f" (model {model_no})" if model_no else ""
                raise Exception(f"insufficient un-serialised stock for product {product_id}{variant_note}, short by {remaining}")
            logging.info(f"allocated {quantity} un-serialised unit(s) for product {product_id}")
        except Exception as e:
            logging.error("un-serialised unit allocation failed!")
            raise Exception(e)

    def allocate_units(self, collection_name, product_id, quantity, model_no=None, product_name=None, product_type=None):
        try:
            query = self._identity_query(product_id, product_name, model_no, product_type)
            query["quantity"] = {"$gt": 0}
            entries = self.get_data(
                collection_name=collection_name,
                query=query
            )
            entries.sort(key=lambda e: e.get("purchase_date") or "")

            remaining = quantity
            allocated = []

            for entry in entries:
                if remaining <= 0:
                    break

                available_qty = int(entry.get("quantity", 0) or 0)
                take = min(remaining, available_qty)
                if take <= 0:
                    continue

                available_serials = entry.get("serial_numbers") or []
                serial_take = min(take, len(available_serials))
                taken_serials = available_serials[:serial_take]
                leftover_serials = available_serials[serial_take:]

                lot_update = self._take_lots(entry, taken_serials)
                self._decrement_or_delete(collection_name, entry["_id"], available_qty - take,
                                           {"serial_numbers": leftover_serials, **lot_update})

                allocated.extend(taken_serials)
                remaining -= take

            if remaining > 0:
                variant_note = f" (model {model_no})" if model_no else ""
                raise Exception(f"insufficient stock for product {product_id}{variant_note}, short by {remaining}")

            logging.info(f"allocated {quantity} unit(s) ({len(allocated)} serialed) for product {product_id}{' model ' + model_no if model_no else ''}")
            return allocated

        except Exception as e:
            logging.error("unit allocation failed!")
            raise Exception(e)

    @staticmethod
    def _merge_lot_numbers(existing_lot_no, new_lots):
        merged = []
        for lot in [x.strip() for x in str(existing_lot_no or "").split(",")] + [str(x or "").strip() for x in new_lots]:
            if lot and lot not in merged:
                merged.append(lot)
        return ", ".join(merged)

    def add_from_assembly(self, collection_name, product_name, product_id, model_no, quantity,
                           serial_numbers, price=0, tax_rate=0, purchase_date=None,
                           supplier="In-house Assembly", supplier_address="", lot_no="",
                           product_type="product", serial_lots=None):
        
        try:
            if not product_name:
                raise Exception("assembled product must have a product name")
            product_id = product_id if product_id else " "
            if not quantity or quantity <= 0:
                raise Exception("assembled quantity must be greater than 0")

            existing = self.get_data(
                collection_name=collection_name,
                query={"product_name": product_name, "product_id": product_id,
                       "model_no": self._model_query(model_no), "product_type": product_type}
            )

            lot_entries = [{"serial_number": (x.get("serial_number") or ""), "lot_no": (x.get("lot_no") or "").strip()}
                           for x in (serial_lots or []) if x.get("serial_number")]
            new_lot_values = [x["lot_no"] for x in lot_entries]

            if existing:
                entry = existing[0]
                merged_serials = (entry.get("serial_numbers") or []) + list(serial_numbers)
                new_quantity = int(entry.get("quantity", 0) or 0) + quantity

                update_values = {"serial_numbers": merged_serials, "quantity": new_quantity}
                if lot_entries:
                    update_values["lot_no"] = self._merge_lot_numbers(entry.get("lot_no"), new_lot_values)
                    update_values["serial_lots"] = (entry.get("serial_lots") or []) + lot_entries
                self.update_data(
                    collection_name=collection_name,
                    query={"_id": ObjectId(entry["_id"])},
                    update_values=update_values
                )
                logging.info(f"merged {quantity} assembled unit(s) into existing inventory entry for {product_id}")
                return {"mode": "merged", "product_id": product_id, "quantity_added": quantity}

            product_dic = {
                "product_name": product_name,
                "product_id": product_id,
                "lot_no": self._merge_lot_numbers(lot_no, new_lot_values) if lot_entries else lot_no,
                "supplier": supplier,
                "supplier_address": supplier_address,
                "price": price,
                "tax_rate": tax_rate,
                "purchase_date": purchase_date,
                "quantity": quantity,
                "model_no": model_no,
                "serial_numbers": list(serial_numbers),
                "product_type": product_type,
            }
            if lot_entries:
                product_dic["serial_lots"] = lot_entries
            super().add(collection_name=collection_name, dictionary=product_dic)
            logging.info(f"created new inventory entry for assembled product {product_id}")
            return {"mode": "created", "product_id": product_id, "quantity_added": quantity}

        except Exception as e:
            logging.error("pushing assembled units into inventory failed!")
            raise Exception(e)

    def add_from_shipment_parts(self, collection_name, parts, product_type,
                                 supplier="", supplier_address="", purchase_date=None, lot_no="", invoice_no=""):
        
        try:
            results = []
            for part in parts:
                part_name = (part.get("part_name") or "").strip()
                parent_product_name = (part.get("parent_product_name") or "").strip()
                quantity = part.get("quantity", 0) or 0
                if not part_name or quantity <= 0:
                    continue

                part_category = part.get("part_category")     
                warranty_until = part.get("warranty_until")   

                match_query = {
                    "product_name": part_name,
                    "parent_product_name": parent_product_name,
                    "product_type": product_type,
                    "purchase_date": purchase_date,
                    "warranty_until": warranty_until,
                }
                if part_category:
                    match_query["part_category"] = part_category
                if invoice_no:
                    match_query["invoice_no"] = invoice_no

                existing = self.get_data(collection_name=collection_name, query=match_query)

                if existing:
                    entry = existing[0]
                    new_quantity = int(entry.get("quantity", 0) or 0) + quantity
                    self.update_data(
                        collection_name=collection_name,
                        query={"_id": ObjectId(entry["_id"])},
                        update_values={"quantity": new_quantity}
                    )
                    logging.info(f"merged {quantity} unit(s) of '{part_name}' into existing {product_type} entry")
                    results.append({"part_name": part_name, "mode": "merged", "quantity_added": quantity})
                else:
                    product_id = f"SP-{uuid.uuid4().hex[:8].upper()}"
                    product_dic = {
                        "product_name": part_name,
                        "parent_product_name": parent_product_name,
                        "product_id": product_id,
                        "lot_no": lot_no,
                        "supplier": supplier,
                        "supplier_address": supplier_address,
                        "invoice_no": invoice_no or "",
                        "price": 0,
                        "tax_rate": 0,
                        "purchase_date": purchase_date,
                        "quantity": quantity,
                        "model_no": "",
                        "serial_numbers": [],
                        "product_type": product_type,
                        "part_category": part_category,
                        "warranty_until": warranty_until,
                    }
                    super().add(collection_name=collection_name, dictionary=product_dic)
                    logging.info(f"created new {product_type} inventory entry for '{part_name}'")
                    results.append({"part_name": part_name, "mode": "created", "quantity_added": quantity})

            return results

        except Exception as e:
            logging.error("pushing shipment parts into inventory failed!")
            raise Exception(e)