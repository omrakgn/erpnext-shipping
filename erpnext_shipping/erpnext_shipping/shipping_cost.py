# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt
"""DPD (and other carrier) shipping-cost invoice import + rollup.

DPD sends an Excel invoice detail file where each row is one charge line for a
parcel (tracking) number. Corrections arrive later as extra rows (credit/reversal
invoices starting with "4", or negative amounts). The effective cost of a
tracking is therefore the SUM of every row for that parcel number.

Each row is stored as a Shipping Cost Entry (idempotent by parcel+invoice), matched
to a Shipment via its awb_number, and rolled up onto the Shipment and its linked
Delivery Notes (Shipping Details).
"""

import io
import json
import re
import xml.etree.ElementTree as ET

import frappe
from frappe import _
from frappe.utils import flt, getdate, now_datetime

# match_entry status -> Shipping Cost Entry.match_method label
MATCH_METHOD_LABELS = {
	"tracking": "Tracking",
	"dntrack": "DN Tracking",
	"order": "Order Number",
}

# FedEx invoices arrive as UBL/Peppol XML (one file per invoice).
FEDEX_NS = {
	"i": "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
	"cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
	"cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
}

# --- DPD Excel column headers (exact strings in the file) -------------------
COL_PARCEL = "Parcel Number"
COL_INVOICE = "Invoice Number"
COL_SCAN_DATE = "Scan Date"
COL_PRODUCT = "Product name"
COL_COUNTRY = "Country"
COL_CURRENCY = "Currency"
COL_TOTAL = "Total Net Amount"
COL_VAT = "VAT Rate"
COL_REFERENCE = "Reference 1"
COL_NAME = "Name"
COL_STREET = "Street + Home number"
COL_ZIP = "Receiver Zip code"
COL_CITY = "City"
COL_INV_WEIGHT = "Invoicing Weight"
COL_CORR_WEIGHT = "Corrected Weight"
COL_LENGTH = "Length"
COL_WIDTH = "Width"
COL_HEIGHT = "Height"
COL_GIRTH = "Girth"

# Surcharge / component columns kept in charge_breakdown JSON (for reference).
COMPONENT_COLUMNS = [
	"Product Net Amount",
	"Fuel Surcharge",
	"Security Surcharge",
	"Belgian Road Tax",
	"DPD 10 Surcharge",
	"DPD 12 Surcharge",
	"DPD 18 Surcharge",
	"Oversized/Overweight",
	"Heavy Weight parcels 20-31,5kg",
	"Island Surcharge",
	"Undeliverables",
	"Peak Surcharge",
	"Custom Clearance",
	"Missing docs",
	"LQ Charge",
	"Non EU surcharge for UK",
	"EDI Surcharge",
	"Relabeling Surcharge",
	"Saturday delivery",
	"Other surcharges 4",
	"Other surcharges 5",
]

# Base (non-surcharge) component; the rest of the known DPD columns are surcharges.
BASE_COMPONENT = "Product Net Amount"
SURCHARGE_COMPONENTS = [c for c in COMPONENT_COLUMNS if c != BASE_COMPONENT]
# Surcharges that point at a wrong declared weight/size (actionable).
WEIGHT_SURCHARGE_COMPONENTS = ("Oversized/Overweight", "Heavy Weight parcels 20-31,5kg")


def _surcharge_fields(breakdown, inv_weight, corr_weight):
	"""Derived surcharge flags/amount from a parsed charge breakdown + weights. Only
	the known DPD surcharge components are summed, so a FedEx breakdown (different
	keys) safely yields 0 rather than counting its base freight as a surcharge."""
	b = breakdown or {}
	surcharge = sum(flt(b.get(c)) for c in SURCHARGE_COMPONENTS)
	weight_sc = 1 if any(flt(b.get(c)) for c in WEIGHT_SURCHARGE_COMPONENTS) else 0
	reweigh = 1 if (corr_weight and abs(flt(corr_weight) - flt(inv_weight)) > 0.01) else 0
	return {
		"surcharge_amount": surcharge,
		"weight_surcharge": weight_sc,
		"reweigh": reweigh,
	}


def _s(v):
	"""Stringify a cell value without a trailing '.0' for whole numbers."""
	if v is None:
		return ""
	if isinstance(v, float) and v.is_integer():
		return str(int(v))
	return str(v).strip()


def _parse_date(v):
	if v is None or v == "":
		return None
	try:
		if hasattr(v, "date"):  # datetime/date from openpyxl
			return v.date() if hasattr(v, "hour") else v
		s = str(v).strip()
		# DPD format: dd.mm.yyyy
		if "." in s and len(s.split(".")) == 3:
			d, m, y = s.split(".")
			return getdate(f"{y}-{m}-{d}")
		return getdate(s)
	except Exception:
		return None


def _norm_parcel(v):
	"""Normalise a parcel number to a 14-digit, leading-zero string when numeric."""
	s = _s(v)
	if s.isdigit() and len(s) < 14:
		s = s.zfill(14)
	return s


# Imported carrier invoices are filed here so they stop piling up loose in the
# File manager's Home folder. Note this is the File doctype's folder, not a
# directory: Frappe keeps every private file flat under private/files/ on disk.
CARRIER_INVOICE_FOLDER = "Carrier Invoices"


def _get_file_doc(file_url: str):
	"""The File document for an uploaded file, looked up by url or by name."""
	if frappe.db.exists("File", {"file_url": file_url}):
		return frappe.get_doc("File", {"file_url": file_url})
	if frappe.db.exists("File", file_url):
		return frappe.get_doc("File", file_url)
	return None


def _carrier_invoice_folder() -> str:
	"""Name of the folder imported invoices live in, creating it on first use."""
	name = f"Home/{CARRIER_INVOICE_FOLDER}"
	if frappe.db.exists("File", name):
		return name

	folder = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": CARRIER_INVOICE_FOLDER,
			"is_folder": 1,
			"folder": "Home",
		}
	)
	folder.insert(ignore_permissions=True)
	return folder.name


def file_imported_invoice(file_url: str) -> str | None:
	"""Move an imported invoice into the Carrier Invoices folder.

	Cosmetic only - it changes where the File manager shows the file, never the
	path on disk - so a failure here must not fail the import that just
	succeeded.
	"""
	try:
		file_doc = _get_file_doc(file_url)
		if not file_doc or file_doc.get("is_folder"):
			return None
		folder = _carrier_invoice_folder()
		if file_doc.folder == folder:
			return folder
		file_doc.folder = folder
		file_doc.save(ignore_permissions=True)
		return folder
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Filing imported carrier invoice")
		return None


def _read_file_content(file_url: str) -> bytes:
	"""Return the binary content of an uploaded File by url or File name."""
	file_doc = _get_file_doc(file_url)
	if not file_doc:
		frappe.throw(_("Uploaded file not found: {0}").format(file_url))

	content = file_doc.get_content()
	# get_content() hands back str for files it recognises as text (.csv) and
	# bytes for binary ones (.xlsx, .zip). Every parser below expects bytes, so
	# normalise here rather than in each of them.
	if isinstance(content, str):
		content = content.encode("utf-8")
	return content


def find_shipment_by_parcel(parcel_number: str):
	"""Find the Shipment whose awb_number contains this parcel/tracking number.

	awb_number may be comma-joined (split shipments) and may or may not carry the
	DPD leading zero, so we compare on the leading-zero-stripped value too.
	"""
	pn = _norm_parcel(parcel_number)
	if not pn:
		return None
	stripped = pn.lstrip("0") or pn
	for needle in {pn, stripped}:
		rows = frappe.get_all(
			"Shipment",
			filters={"awb_number": ["like", f"%{needle}%"]},
			fields=["name", "awb_number"],
			limit=10,
		)
		for r in rows:
			awbs = [a.strip() for a in (r.awb_number or "").replace(";", ",").split(",")]
			for a in awbs:
				if a and (a == pn or (a.lstrip("0") or a) == stripped):
					return r.name
	return None


def build_po_no_dn_index() -> dict:
	"""Return {normalised po_no -> set(delivery_note names)} for the order-number
	fallback. po_no lives on the Sales Order; we reach the Delivery Note via
	Delivery Note Item.against_sales_order. We anchor on the Delivery Note (not the
	Shipment) because many marketplace orders ship without a Shipment document."""
	rows = frappe.db.sql(
		"""
		select so.po_no as po_no, dni.parent as dn
		from `tabSales Order` so
		join `tabDelivery Note Item` dni on dni.against_sales_order = so.name
		where ifnull(so.po_no, '') != '' and dni.docstatus < 2
		""",
		as_dict=True,
	)
	index = {}
	for r in rows:
		key = (r.po_no or "").strip().lower()
		if not key:
			continue
		index.setdefault(key, set()).add(r.dn)
	return index


def build_dn_own_po_no_index() -> dict:
	"""{normalised po_no -> set(delivery note names)} from the Delivery Note's own
	`po_no`, for notes none of whose rows points at a Sales Order (the item was
	changed on the note, so the order link is gone but the number is still on the
	header). Asked only when the Sales Order index has no answer, so a line that
	matched before still matches the same note."""
	rows = frappe.db.sql(
		"""
		select dn.po_no as po_no, dn.name as dn
		from `tabDelivery Note` dn
		where ifnull(dn.po_no, '') != '' and dn.docstatus < 2
			and not exists (
				select 1 from `tabDelivery Note Item` dni
				where dni.parent = dn.name and ifnull(dni.against_sales_order, '') != ''
			)
		""",
		as_dict=True,
	)
	index = {}
	for r in rows:
		key = (r.po_no or "").strip().lower()
		if not key:
			continue
		index.setdefault(key, set()).add(r.dn)
	return index


def _dn_tracking_fields():
	"""Configured Delivery Note fieldname(s) holding a tracking number — both the
	normal outbound field and the return field. Names differ between systems, so
	they come from Shipping Cost Settings."""
	defaults = {
		"dn_tracking_number_field": "custom_tracking_number",
		"dn_return_tracking_number_field": "custom_return_tracking_number",
	}
	try:
		s = frappe.get_cached_doc("Shipping Cost Settings")
	except Exception:
		return list(defaults.values())
	if not s.get("enable_dn_tracking_match"):
		return []
	fields = []
	for key, default in defaults.items():
		raw = s.get(key) or default
		fields += [f.strip() for f in raw.replace("\n", ",").split(",") if f.strip()]
	return list(dict.fromkeys(fields))  # de-dupe, keep order


def _tracking_keys(value):
	"""Normalised comparison keys for a tracking number (case- and leading-zero
	tolerant), so DPD/FedEx numbers match values typed manually on a Delivery Note."""
	v = (str(value) or "").strip().lower()
	if not v:
		return set()
	keys = set()
	# Ham + boşluk/tire temizlenmiş varyant (manuel girişte "0544 8801" gibi olabilir).
	for variant in (v, re.sub(r"[\s\-]", "", v)):
		if not variant:
			continue
		keys.add(variant)
		stripped = variant.lstrip("0")
		if stripped:
			keys.add(stripped)
	return keys


def build_dn_tracking_index():
	"""Return {normalised tracking -> set(delivery_note)} built from the configured
	Delivery Note tracking field(s). Lets us match invoice lines to deliveries whose
	tracking number was entered manually on the DN (no Shipment document)."""
	index = {}
	for field in _dn_tracking_fields():
		if not frappe.db.has_column("Delivery Note", field):
			continue
		for r in frappe.get_all(
			"Delivery Note",
			filters={field: ["is", "set"], "docstatus": ["<", 2]},
			fields=["name", field],
		):
			for key in _tracking_keys(r.get(field)):
				index.setdefault(key, set()).add(r.name)
	return index


def build_match_context():
	"""Build the lookup indexes used by match_entry once per import run."""
	return {
		"po": build_po_no_dn_index(),
		"po_dn": build_dn_own_po_no_index(),
		"track": build_dn_tracking_index(),
	}


def _disambiguate_dns(dns):
	"""Pick a single Delivery Note from candidates that share a tracking/order key.
	Shipping cost belongs to the outbound delivery, so prefer the one that is NOT a
	Sales Return (is_return=0) — e.g. the "Return Issued" send-out rather than the
	stock-return receipt. Returns None if still ambiguous."""
	dns = list(dns)
	if len(dns) == 1:
		return dns[0]
	non_return = [d for d in dns if not frappe.db.get_value("Delivery Note", d, "is_return")]
	if len(non_return) == 1:
		return non_return[0]
	return None


def _shipment_for_dn(dn):
	"""Return the single Shipment a Delivery Note is attached to, or None."""
	shs = frappe.get_all(
		"Shipment Delivery Note",
		filters={"delivery_note": dn, "parenttype": "Shipment"},
		pluck="parent",
	)
	shs = list(set(shs))
	return shs[0] if len(shs) == 1 else None


def _dn_for_shipment(shipment):
	return frappe.db.get_value(
		"Shipment Delivery Note",
		{"parent": shipment, "parenttype": "Shipment"},
		"delivery_note",
	)


def match_entry(parcel_number, reference_1, ctx=None):
	"""Match an invoice line to a Delivery Note (and Shipment if one exists).

	1) By tracking: parcel number in a Shipment's awb_number -> that Shipment
	   (and its Delivery Note). Status "tracking".
	2) By DN tracking field: parcel number == the configured Delivery Note tracking
	   field (manually entered, no Shipment needed). Status "dntrack".
	3) By order number: Reference 1 == Sales Order po_no, resolving to exactly one
	   Delivery Note (and its Shipment if any). Status "order".
	Multiple candidates in step 2/3 -> "ambiguous" (left unmatched).
	Returns (shipment_or_None, delivery_note_or_None, status).
	"""
	if ctx is None:
		ctx = build_match_context()

	# 1) Shipment awb_number
	shipment = find_shipment_by_parcel(parcel_number)
	if shipment:
		return shipment, _dn_for_shipment(shipment), "tracking"

	# 2) Delivery Note tracking field (configurable; normal + return)
	track_index = ctx.get("track") or {}
	for key in _tracking_keys(parcel_number):
		dns = track_index.get(key)
		if dns:
			dn = _disambiguate_dns(dns)
			if dn:
				return _shipment_for_dn(dn), dn, "dntrack"
			return None, None, "ambiguous"

	# 3) Order number -> Sales Order po_no
	ref = (reference_1 or "").strip()
	if ref:
		# po_no bazen "#1240" bazen "1240" olarak saklanır (Shopify sipariş adı).
		candidates = [ref.lower()]
		stripped = ref.lstrip("#").strip().lower()
		if stripped and stripped != ref.lower():
			candidates.append(stripped)
		# Önce sipariş üzerinden; yalnız orada yoksa irsaliyenin kendi numarası.
		for po_index in (ctx.get("po") or {}, ctx.get("po_dn") or {}):
			for key in candidates:
				dns = po_index.get(key)
				if dns:
					dn = _disambiguate_dns(dns)
					if dn:
						return _shipment_for_dn(dn), dn, "order"
					return None, None, "ambiguous"
	return None, None, "none"


def recompute_shipment_cost(shipment: str):
	"""Sum all Shipping Cost Entries for a Shipment and write the rollup onto the
	Shipment (Shipping Details). The Delivery Note total is handled separately by
	recompute_delivery_note_cost so orders without a Shipment still get their cost."""
	if not shipment:
		return
	agg = frappe.db.sql(
		"""select coalesce(sum(total_net_amount), 0), coalesce(sum(surcharge_amount), 0),
			max(weight_surcharge), max(reweigh)
		from `tabShipping Cost Entry` where shipment=%s""",
		shipment,
	)[0]
	total, surcharge = flt(agg[0]), flt(agg[1])
	currency = (
		frappe.db.get_value(
			"Shipping Cost Entry", {"shipment": shipment}, "currency"
		)
		or "EUR"
	)
	updates = {
		"custom_shipping_cost": total,
		"custom_surcharge_amount": surcharge,
		"custom_has_weight_surcharge": 1 if agg[2] else 0,
		"custom_shipping_cost_currency": currency,
		"custom_shipping_cost_updated": now_datetime(),
	}

	# Quote sapması + müşteri kargo bedeli + marj (alanlar migrate ile geldiyse).
	if frappe.db.has_column("Shipment", "custom_cost_variance"):
		quote = flt(frappe.db.get_value("Shipment", shipment, "shipment_amount"))
		variance = (total - quote) if quote > 0 else 0
		charge = 0
		if frappe.db.has_column("Delivery Note", "custom_customer_shipping_charge"):
			charge = flt(
				frappe.db.sql(
					"""select coalesce(sum(dn.custom_customer_shipping_charge), 0)
					from `tabShipment Delivery Note` sdn
					join `tabDelivery Note` dn on dn.name = sdn.delivery_note
					where sdn.parent = %s""",
					shipment,
				)[0][0]
			)
		updates.update(
			{
				"custom_cost_variance": variance,
				"custom_cost_variance_pct": (variance / quote * 100) if quote > 0 else 0,
				"custom_customer_shipping_charge": charge,
				"custom_shipping_margin": charge - total,
			}
		)

	frappe.db.set_value("Shipment", shipment, updates, update_modified=False)


def set_dn_customer_shipping_charge(doc, method=None):
	"""Delivery Note validate hook: when a shipping-charge account is configured in
	Shipment Settings, fill custom_customer_shipping_charge from the DN's Sales Taxes
	& Charges rows on that account. No-op (keeps the manual value) when unset — so this
	stays dormant until the user actually starts charging customers for shipping."""
	account = frappe.db.get_single_value("Shipment Settings", "customer_shipping_account_head")
	if not account:
		return
	doc.custom_customer_shipping_charge = sum(
		flt(t.tax_amount) for t in (doc.get("taxes") or []) if t.account_head == account
	)


def recompute_delivery_note_cost(delivery_note: str):
	"""Sum all Shipping Cost Entries linked to a Delivery Note and write the net
	total onto the DN's Shipping Details. Works whether or not a Shipment exists."""
	if not delivery_note:
		return
	if not frappe.db.has_column("Delivery Note", "custom_shipping_cost"):
		return
	total = flt(
		frappe.db.sql(
			"""select coalesce(sum(total_net_amount), 0)
			from `tabShipping Cost Entry` where delivery_note=%s""",
			delivery_note,
		)[0][0]
	)
	frappe.db.set_value(
		"Delivery Note", delivery_note, "custom_shipping_cost", total, update_modified=False
	)


# ---------------------------------------------------------------------------
# Shared import core (carrier-agnostic): match -> upsert -> rollup
# ---------------------------------------------------------------------------
def _new_stats():
	return {
		"created": 0,
		"updated": 0,
		"matched_tracking": 0,
		"matched_order": 0,
		"ambiguous": 0,
		"files": 0,
		"errors": [],
		"affected_shipments": set(),
		"affected_dns": set(),
		"unmatched": set(),
	}


# Alıcı alanları. Faturada olmayan, eşleşen siparişten tamamlanıyor (fill_receiver_from_order).
RECEIVER_FIELDS = ("receiver_name", "receiver_street", "receiver_zip", "receiver_city")

# SendCloud'un koli kaydından gelenler (sendcloud_invoices.parcel_fields). Bir kolinin
# her maliyet satırı taşır: SendCloud'un koli başı ücreti de, DPD'nin navlunu da.
SENDCLOUD_PARCEL_FIELDS = (
	"sendcloud_parcel_id",
	"sendcloud_weight",
	"sendcloud_length",
	"sendcloud_width",
	"sendcloud_height",
	"contract_id",
	"contract_type",
)


def _known_sendcloud_parcel(parcel_number) -> dict:
	"""SendCloud data another entry of the same parcel already carries, if any."""
	pn = _norm_parcel(parcel_number)
	if not pn or not frappe.db.has_column("Shipping Cost Entry", "sendcloud_parcel_id"):
		return {}
	kisa = pn.lstrip("0") or pn
	satir = frappe.db.sql(
		f"""select {", ".join(SENDCLOUD_PARCEL_FIELDS)} from `tabShipping Cost Entry`
		where parcel_number in (%s, %s) and ifnull(sendcloud_parcel_id, '') != '' limit 1""",
		(pn, kisa),
		as_dict=True,
	)
	return dict(satir[0]) if satir else {}


def _order_receiver(shipment, delivery_note) -> dict:
	"""Name and address the order was shipped to.

	The Shipment's delivery contact and address first, the same source the loss
	claim uses, so both screens name the same person. A Delivery Note without a
	Shipment: its contact and shipping address. On a dealer's note those are the end
	customer's (docs/bayi-son-musteri-ayrimi.md), which is who the parcel went to.
	"""
	from erpnext_shipping.erpnext_shipping.doctype.pickup_manifest.pickup_manifest import _clean_contact

	ad, adres = None, None
	if shipment:
		sh = (
			frappe.db.get_value(
				"Shipment",
				shipment,
				["delivery_contact_name", "delivery_customer", "delivery_company", "delivery_address_name"],
				as_dict=True,
			)
			or {}
		)
		ad = (
			_clean_contact(sh.get("delivery_contact_name"))
			or sh.get("delivery_customer")
			or sh.get("delivery_company")
		)
		adres = sh.get("delivery_address_name")
	if delivery_note and not (ad and adres):
		dn = (
			frappe.db.get_value(
				"Delivery Note",
				delivery_note,
				["contact_display", "customer_name", "shipping_address_name", "customer_address"],
				as_dict=True,
			)
			or {}
		)
		ad = ad or dn.get("contact_display") or dn.get("customer_name")
		adres = adres or dn.get("shipping_address_name") or dn.get("customer_address")

	sonuc = {"receiver_name": ad}
	if adres:
		a = (
			frappe.db.get_value(
				"Address", adres, ["address_line1", "address_line2", "pincode", "city"], as_dict=True
			)
			or {}
		)
		sonuc["receiver_street"] = ", ".join(p for p in (a.get("address_line1"), a.get("address_line2")) if p)
		sonuc["receiver_zip"] = a.get("pincode")
		sonuc["receiver_city"] = a.get("city")
	return sonuc


def fill_receiver_from_order(doc, link_changed=False):
	"""Complete the receiver from the matched order where the carrier's invoice is silent.

	SendCloud's invoice has no receiver name, FedEx's no street or zip; DPD's has
	everything. What the invoice says is never overwritten: it is what the carrier
	billed for. `receiver_from_order` remembers which fields came from the order,
	so a re-link replaces them and a re-import (which writes every receiver field
	from the invoice and clears the list) starts clean.
	"""
	siparisten = {f for f in (doc.get("receiver_from_order") or "").split(",") if f}
	if link_changed:
		for f in siparisten:
			doc.update({f: None})
		siparisten = set()

	bos = [f for f in RECEIVER_FIELDS if not (doc.get(f) or "").strip()]
	if bos and (doc.get("shipment") or doc.get("delivery_note")):
		kaynak = _order_receiver(doc.get("shipment"), doc.get("delivery_note"))
		for f in bos:
			if kaynak.get(f):
				doc.update({f: kaynak[f]})
				siparisten.add(f)

	doc.receiver_from_order = ",".join(f for f in RECEIVER_FIELDS if f in siparisten)
	faturadan = any((doc.get(f) or "").strip() and f not in siparisten for f in RECEIVER_FIELDS)
	if faturadan and siparisten:
		doc.receiver_source = "Invoice + Order"
	elif siparisten:
		doc.receiver_source = "Order"
	elif faturadan:
		doc.receiver_source = "Invoice"
	else:
		doc.receiver_source = None


# ---------------------------------------------------------------------------
# Paketteki ürünler ve maliyetin ürünlere bölünmesi
# ---------------------------------------------------------------------------
# docs/plans/kargo-maliyet-ekrani-ve-itiraz.md §4.2. Pay beyan edilen ağırlığa göre
# (kargo fiyatı ağırlığa bağlı); bir ürünün ağırlığı yoksa hepsi adede göre.
BASIS_WEIGHT = "Declared Weight"
BASIS_QTY = "Quantity"
SOURCE_PARCEL = "Parcel"
SOURCE_SHIPMENT = "Shipment"
SOURCE_SHIPMENT_ALL = "Shipment (all parcels)"
SOURCE_DN = "Delivery Note"
TEMPLATE_FIELD = "custom_shipment_parcel_template"
_KG_PER_UOM = {"kg": 1.0, "kilogram": 1.0, "kilo": 1.0, "gram": 0.001, "g": 0.001, "gm": 0.001}


def _item_info(item_code, cache):
	"""Item facts the split needs, read once per item per entry."""
	if item_code in cache:
		return cache[item_code]
	alanlar = ["item_name", "is_stock_item", "weight_per_unit", "weight_uom"]
	if frappe.db.has_column("Item", TEMPLATE_FIELD):
		alanlar.append(TEMPLATE_FIELD)
	info = frappe.db.get_value("Item", item_code, alanlar, as_dict=True)
	if info and not info.is_stock_item:
		info.bundle = frappe.db.get_value("Product Bundle", {"new_item_code": item_code}, "name")
	cache[item_code] = info
	return info


def _unit_weight(item_code, cache) -> float:
	"""Declared kg of one unit: its parcel template, else the item's own weight."""
	info = _item_info(item_code, cache) or {}
	sablon = info.get(TEMPLATE_FIELD)
	if sablon:
		w = flt(frappe.db.get_value("Shipment Parcel Template", sablon, "weight"))
		if w > 0:
			return w
	oran = _KG_PER_UOM.get((info.get("weight_uom") or "").strip().lower())
	if oran and flt(info.get("weight_per_unit")) > 0:
		return flt(info.get("weight_per_unit")) * oran
	return 0.0


def _expand(item_code, qty, cache, depth=0):
	"""Stock items behind one line: a bundle opens into its parts, a service line drops out."""
	info = _item_info(item_code, cache)
	if not info or depth > 3:
		return []
	if info.is_stock_item:
		return [(item_code, flt(qty))]
	if not info.get("bundle"):
		return []
	sonuc = []
	for p in frappe.get_all(
		"Product Bundle Item",
		filters={"parent": info.bundle, "parenttype": "Product Bundle"},
		fields=["item_code", "qty"],
		order_by="idx",
	):
		sonuc.extend(_expand(p.item_code, flt(qty) * flt(p.qty), cache, depth + 1))
	return sonuc


def _merge(pairs):
	"""[(item_code, qty)] -> same, one line per item, first-seen order."""
	toplam, sira = {}, []
	for code, qty in pairs:
		if code not in toplam:
			toplam[code] = 0.0
			sira.append(code)
		toplam[code] += flt(qty)
	return [(c, toplam[c]) for c in sira if toplam[c] > 0]


def _dn_items(delivery_note, cache):
	"""Stock items of a Delivery Note; a bundle line as the Packed Items it actually shipped."""
	paketler = {}
	for p in frappe.get_all(
		"Packed Item",
		filters={"parent": delivery_note, "parenttype": "Delivery Note"},
		fields=["parent_detail_docname", "item_code", "qty"],
		order_by="idx",
	):
		paketler.setdefault(p.parent_detail_docname, []).append(p)
	pairs = []
	for row in frappe.get_all(
		"Delivery Note Item",
		filters={"parent": delivery_note, "parenttype": "Delivery Note"},
		fields=["name", "item_code", "qty"],
		order_by="idx",
	):
		if row.name in paketler:
			for p in paketler[row.name]:
				pairs.extend(_expand(p.item_code, p.qty, cache))
		elif row.item_code:
			pairs.extend(_expand(row.item_code, row.qty, cache))
	return pairs


def _shipment_items(shipment, cache):
	"""Stock items of a Shipment: its per-parcel item table, else its Delivery Notes."""
	pairs = []
	for row in frappe.get_all(
		"Shipment Parcel Item",
		filters={"parent": shipment, "parenttype": "Shipment"},
		fields=["item_code", "qty"],
		order_by="idx",
	):
		if row.item_code:
			pairs.extend(_expand(row.item_code, row.qty or 1, cache))
	if pairs:
		return pairs
	for dn in frappe.get_all(
		"Shipment Delivery Note",
		filters={"parent": shipment, "parenttype": "Shipment"},
		pluck="delivery_note",
		order_by="idx",
	):
		if dn:
			pairs.extend(_dn_items(dn, cache))
	return pairs


def _shipment_parcels(shipment):
	"""(per-parcel tracking rows, parcel count) of a Shipment, from what is stored.

	The rows are `custom_tracking_details` (tracking number and SKUs per parcel),
	written when SendCloud labels the shipment. Nothing is fetched here: this runs
	on every save of a cost entry.
	"""
	satirlar = []
	ham = frappe.db.get_value("Shipment", shipment, "custom_tracking_details")
	if ham:
		try:
			satirlar = json.loads(ham) or []
		except (TypeError, ValueError):
			satirlar = []
	if satirlar:
		return satirlar, len(satirlar)
	adet = frappe.db.sql(
		"""select coalesce(sum(greatest(ifnull(`count`, 1), 1)), 0) from `tabShipment Parcel`
		where parent = %s and parenttype = 'Shipment'""",
		shipment,
	)[0][0]
	return [], int(adet or 0)


def _parcel_pairs(parcel_rows, parcel_number, cache):
	"""Items of the parcel this entry bills, from its SKUs; [] when unknown."""
	hedef = _norm_parcel(parcel_number)
	hedef = hedef.lstrip("0") or hedef
	for p in parcel_rows:
		tn = _norm_parcel(p.get("tracking_number"))
		if not tn or (tn.lstrip("0") or tn) != hedef:
			continue
		pairs = []
		for sku in (p.get("sku") or "").split(","):
			sku = sku.strip()
			if sku and _item_info(sku, cache):
				pairs.extend(_expand(sku, 1, cache))
		return pairs
	return []


def _entry_contents(entry, cache):
	"""(pairs, source): what was in the parcel this entry bills, and how sure we are."""
	shipment = entry.get("shipment")
	if shipment:
		parcels, adet = _shipment_parcels(shipment)
		pairs = _parcel_pairs(parcels, entry.get("parcel_number"), cache)
		if pairs:
			return pairs, SOURCE_PARCEL
		pairs = _shipment_items(shipment, cache)
		if pairs:
			return pairs, (SOURCE_SHIPMENT if adet <= 1 else SOURCE_SHIPMENT_ALL)
	if entry.get("delivery_note"):
		pairs = _dn_items(entry.get("delivery_note"), cache)
		if pairs:
			return pairs, SOURCE_DN
	return [], None


def cost_items(entry) -> dict:
	"""The entry's products and each one's share of its cost.

	Split by declared weight, because the carrier's price follows the weight: a
	mattress and a pillow in one parcel do not cost the same to ship. One product
	without a declared weight and the whole entry splits by quantity instead; a
	weight for some and not others would hand the whole cost to the ones that
	have it. The last cent goes to the largest share so the lines add up.

	A parcel the entry can name is split over its own contents. A multi-parcel
	shipment whose parcels cannot be told apart is split over the whole shipment:
	each parcel's line is then approximate, the product's total over all lines is
	still right.
	"""
	cache = {}
	pairs, kaynak = _entry_contents(entry, cache)
	pairs = _merge(pairs)
	if not pairs:
		return {"items": [], "allocation_basis": None, "contents_source": None, "contents_summary": None}

	toplam_tutar = flt(entry.get("total_net_amount"))
	satirlar = []
	for code, qty in pairs:
		info = _item_info(code, cache) or {}
		satirlar.append(
			{
				"item_code": code,
				"item_name": info.get("item_name"),
				"qty": qty,
				"unit_weight": _unit_weight(code, cache),
			}
		)

	if all(r["unit_weight"] > 0 for r in satirlar):
		basis = BASIS_WEIGHT
		tabanlar = [r["unit_weight"] * r["qty"] for r in satirlar]
	else:
		basis = BASIS_QTY
		tabanlar = [r["qty"] for r in satirlar]
	taban_toplam = sum(tabanlar)
	for r, t in zip(satirlar, tabanlar):
		oran = (t / taban_toplam) if taban_toplam > 0 else 1.0 / len(satirlar)
		r["share"] = flt(oran * 100, 2)
		r["amount"] = flt(toplam_tutar * oran, 2)
	fark = flt(toplam_tutar - sum(r["amount"] for r in satirlar), 2)
	if fark:
		en_buyuk = max(range(len(satirlar)), key=lambda i: tabanlar[i])
		satirlar[en_buyuk]["amount"] = flt(satirlar[en_buyuk]["amount"] + fark, 2)

	ozet = ", ".join(f"{r['item_code']} x{r['qty']:g}" for r in satirlar)
	return {
		"items": satirlar,
		"allocation_basis": basis,
		"contents_source": kaynak,
		"contents_summary": ozet[:140],
	}


def fill_cost_items(doc):
	"""Write the products and their shares onto a Shipping Cost Entry being saved."""
	sonuc = cost_items(doc)
	doc.set("items", sonuc["items"])
	doc.allocation_basis = sonuc["allocation_basis"]
	doc.contents_source = sonuc["contents_source"]
	doc.contents_summary = sonuc["contents_summary"]


def _upsert_cost_entry(values, ctx, stats, pdf=None):
	"""Match one parsed invoice line to a Shipment/Delivery Note and upsert it as a
	Shipping Cost Entry (idempotent by parcel+invoice). Updates the stats accumulator
	and optionally attaches the source invoice PDF."""
	parcel = values["parcel_number"]
	invoice = values.get("invoice_number") or ""
	name = f"{parcel}-{invoice}" if invoice else parcel

	shipment, delivery_note, status = match_entry(parcel, values.get("reference_1"), ctx)
	values = dict(values)
	# Alıcı her içe aktarmada faturadan baştan yazılıyor; faturanın boş bıraktığını
	# doğrulama siparişten tamamlıyor (fill_receiver_from_order).
	for f in RECEIVER_FIELDS:
		values.setdefault(f, "")
	values["receiver_from_order"] = ""
	# Kolinin SendCloud bilgisi başka bir satırla geldiyse (SendCloud'un koli başı
	# ücreti), taşıyıcının navlun satırı da taşısın.
	if not values.get("sendcloud_parcel_id"):
		values.update(_known_sendcloud_parcel(parcel))
	values["shipment"] = shipment
	values["delivery_note"] = delivery_note
	values["match_method"] = MATCH_METHOD_LABELS.get(status)

	# Some lines never name the carrier: a SendCloud label fee, or a surcharge
	# invoiced separately from the freight it belongs to. Take it from the matched
	# Shipment so carrier reporting still sees these costs.
	if not values.get("carrier") and shipment:
		values["carrier"] = frappe.db.get_value("Shipment", shipment, "carrier") or ""

	if shipment:
		stats["affected_shipments"].add(shipment)
	if delivery_note:
		stats["affected_dns"].add(delivery_note)
	if shipment or delivery_note:
		if status in ("tracking", "dntrack"):
			stats["matched_tracking"] += 1
		elif status == "order":
			stats["matched_order"] += 1
	else:
		stats["unmatched"].add(parcel)
		if status == "ambiguous":
			stats["ambiguous"] += 1

	if frappe.db.exists("Shipping Cost Entry", name):
		doc = frappe.get_doc("Shipping Cost Entry", name)
		doc.update(values)
		doc.save(ignore_permissions=True)
		stats["updated"] += 1
	else:
		doc = frappe.new_doc("Shipping Cost Entry")
		doc.update(values)
		doc.name = name
		doc.flags.name_set = True
		doc.insert(ignore_permissions=True)
		stats["created"] += 1

	if pdf:
		_attach_pdf(doc, pdf)
	return doc


def _attach_pdf(doc, pdf):
	"""Attach (filename, bytes) as a private File to the entry, skipping duplicates."""
	filename, data = pdf
	if not data:
		return
	exists = frappe.db.exists(
		"File",
		{
			"attached_to_doctype": "Shipping Cost Entry",
			"attached_to_name": doc.name,
			"file_name": filename,
		},
	)
	if exists:
		return
	frappe.get_doc(
		{
			"doctype": "File",
			"file_name": filename,
			"attached_to_doctype": "Shipping Cost Entry",
			"attached_to_name": doc.name,
			"is_private": 1,
			"content": data,
		}
	).insert(ignore_permissions=True)


def _finalize_import(stats):
	"""Recompute rollups for every affected DN and Shipment, then commit."""
	for dn in stats["affected_dns"]:
		recompute_delivery_note_cost(dn)
	for shipment in stats["affected_shipments"]:
		recompute_shipment_cost(shipment)
	frappe.db.commit()


def _stats_summary(stats):
	return {
		"created": stats["created"],
		"updated": stats["updated"],
		"files": stats["files"],
		"errors": stats["errors"],
		"matched_shipments": len(stats["affected_shipments"]),
		"matched_by_tracking": stats["matched_tracking"],
		"matched_by_order": stats["matched_order"],
		"ambiguous": stats["ambiguous"],
		"unmatched_parcels": len(stats["unmatched"]),
	}


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------
def _parse_dpd_into(content, source_file, carrier, ctx, stats):
	"""Parse a DPD invoice detail .xlsx and upsert each row."""
	import openpyxl

	wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
	ws = wb.active
	# DPD's export declares a bogus sheet dimension (<dimension ref="A1:A1"/>).
	# read_only mode trusts that declaration, so iter_rows would yield a single
	# cell and the header would look like just ("Invoice Number",) — every import
	# then failed with "Column 'Parcel Number' not found". Recompute the real
	# extent from the rows themselves.
	if hasattr(ws, "reset_dimensions"):
		ws.reset_dimensions()
	rows = ws.iter_rows(values_only=True)
	header = next(rows, None)
	if not header:
		raise ValueError(_("The uploaded file is empty."))
	idx = {str(h).strip(): i for i, h in enumerate(header) if h is not None}
	if COL_PARCEL not in idx:
		# List what we did see — if DPD renames a column again this says so outright.
		raise ValueError(
			_("Column '{0}' not found. Is this a DPD invoice detail file? Columns found: {1}").format(
				COL_PARCEL, ", ".join(sorted(idx)) or _("(none)")
			)
		)

	def cell(row, colname):
		i = idx.get(colname)
		return row[i] if (i is not None and i < len(row)) else None

	for row in rows:
		parcel = _norm_parcel(cell(row, COL_PARCEL))
		if not parcel:
			continue
		breakdown = {}
		for comp in COMPONENT_COLUMNS:
			val = cell(row, comp)
			if val not in (None, "", 0, "0"):
				breakdown[comp] = flt(val)
		values = {
			"parcel_number": parcel,
			"invoice_number": _s(cell(row, COL_INVOICE)),
			"carrier": carrier,
			"billed_via": carrier,
			"scan_date": _parse_date(cell(row, COL_SCAN_DATE)),
			"product_name": _s(cell(row, COL_PRODUCT)),
			"country": _s(cell(row, COL_COUNTRY)),
			"currency": _s(cell(row, COL_CURRENCY)) or "EUR",
			"total_net_amount": flt(cell(row, COL_TOTAL)),
			"vat_rate": flt(cell(row, COL_VAT)),
			"reference_1": _s(cell(row, COL_REFERENCE)),
			"receiver_name": _s(cell(row, COL_NAME)),
			"receiver_street": _s(cell(row, COL_STREET)),
			"receiver_zip": _s(cell(row, COL_ZIP)),
			"receiver_city": _s(cell(row, COL_CITY)),
			"invoicing_weight": flt(cell(row, COL_INV_WEIGHT)),
			"corrected_weight": flt(cell(row, COL_CORR_WEIGHT)),
			"length": flt(cell(row, COL_LENGTH)),
			"width": flt(cell(row, COL_WIDTH)),
			"height": flt(cell(row, COL_HEIGHT)),
			"girth": flt(cell(row, COL_GIRTH)),
			"charge_breakdown": json.dumps(breakdown, ensure_ascii=False),
			**_surcharge_fields(
				breakdown, flt(cell(row, COL_INV_WEIGHT)), flt(cell(row, COL_CORR_WEIGHT))
			),
			"source_file": source_file,
		}
		_upsert_cost_entry(values, ctx, stats)


# ---------------------------------------------------------------------------
# SendCloud CSV
# ---------------------------------------------------------------------------
# Both SendCloud invoice kinds export the same 19 columns; only `Type` differs.
# Shipping invoices carry `Shipments` (freight) + `Surcharge` lines; subscription
# invoices carry `Subscription - fee per parcel` + `Parcel Fee Refund`.
SC_TYPE_FREIGHT = "Shipments"
SC_TYPE_SURCHARGE = "Surcharge"

# Carriers recognised at the front of a freight description ("DPD Classic B2B").
SC_KNOWN_CARRIERS = (
	"PostNL",
	"Colissimo",
	"Sendcloud",
	"FedEx",
	"Correos",
	"Hermes",
	"Bpost",
	"DHL",
	"DPD",
	"GLS",
	"UPS",
)

# Surcharge descriptions that point at a wrong declared weight/size (actionable).
SC_WEIGHT_SURCHARGE_HINTS = ("heavy weight", "overschrijden afmetingen", "oversized", "overweight")


def _sendcloud_invoice_number(source_file):
	"""SendCloud CSVs carry no invoice number column - the file is named after it
	(e.g. `1-26-BE0061815.csv`)."""
	return (source_file or "").replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]


def _sendcloud_street(row):
	"""Street and house number from a SendCloud invoice line ("Leharkade 10, 2nd floor").

	The file has them (`To Address 1`, `To House Number`, `To Address 2`) but they
	were never read, so SendCloud entries had no street. The receiver's name is not
	in the file at all; it comes from the order.
	"""
	sokak = " ".join(p for p in (_s(row.get("To Address 1")), _s(row.get("To House Number"))) if p)
	return ", ".join(p for p in (sokak, _s(row.get("To Address 2"))) if p)


def _sendcloud_carrier(rows):
	"""Real carrier from the freight line ("DPD Classic B2B" -> "DPD").

	Subscription-only parcels have no freight line, so the carrier is unknown from
	the file; the entry still records billed_via=SendCloud and rolls up correctly.
	"""
	for row in rows:
		if _s(row.get("Type")) != SC_TYPE_FREIGHT:
			continue
		desc = _s(row.get("Description"))
		for carrier in SC_KNOWN_CARRIERS:
			if desc.lower().startswith(carrier.lower()):
				return carrier
		return desc.split(" ")[0] if desc else ""
	return ""


def _parse_sendcloud_into(content, source_file, ctx, stats):
	"""Parse a SendCloud invoice .csv; one Shipping Cost Entry per parcel.

	A parcel legitimately appears on more than one invoice: SendCloud bills the
	label fee (subscription) separately from the freight, and the freight itself
	may come from SendCloud or from our own carrier contract. Entries are keyed by
	parcel+invoice, so the Shipment/Delivery Note rollup sums them - which is the
	real total cost of that parcel.
	"""
	import csv

	# Callers may hand us bytes (zip member, raw upload) or str (Frappe's
	# File.get_content decodes text files); accept either, BOM included.
	if isinstance(content, bytes):
		text = content.decode("utf-8-sig", errors="replace")
	else:
		text = content.lstrip("﻿")

	reader = csv.DictReader(io.StringIO(text))
	if not reader.fieldnames or "Reference" not in reader.fieldnames:
		raise ValueError(
			_("Column 'Reference' not found. Is this a SendCloud invoice CSV? Columns found: {0}").format(
				", ".join(reader.fieldnames or []) or _("(none)")
			)
		)

	invoice_number = _sendcloud_invoice_number(source_file)

	# Group the lines by parcel; a parcel has one freight line plus N surcharges.
	groups = {}
	for row in reader:
		parcel = _norm_parcel(row.get("Reference"))
		if not parcel:
			continue
		groups.setdefault(parcel, []).append(row)

	for parcel, rows in groups.items():
		breakdown = {}
		total = 0.0
		surcharge = 0.0
		weight_surcharge = 0
		for row in rows:
			amount = flt(row.get("Amount"))
			total += amount
			desc = _s(row.get("Description")) or _s(row.get("Type")) or "Charge"
			# Same description can repeat on one parcel (two fuel surcharges).
			breakdown[desc] = flt(breakdown.get(desc)) + amount
			if _s(row.get("Type")) == SC_TYPE_SURCHARGE:
				surcharge += amount
				if any(h in desc.lower() for h in SC_WEIGHT_SURCHARGE_HINTS):
					weight_surcharge = 1

		first = rows[0]
		freight = next((r for r in rows if _s(r.get("Type")) == SC_TYPE_FREIGHT), None)

		values = {
			"parcel_number": parcel,
			"invoice_number": invoice_number,
			"carrier": _sendcloud_carrier(rows),
			"billed_via": "SendCloud",
			"sales_channel": _s(first.get("Integration")),
			"scan_date": _parse_date(first.get("Date")),
			"product_name": _s((freight or first).get("Description")),
			"country": _s(first.get("To Country")),
			"currency": "EUR",
			"total_net_amount": flt(total),
			"reference_1": _s(first.get("Order number")),
			"receiver_street": _sendcloud_street(first),
			"receiver_zip": _s(first.get("To Postal Code")),
			"receiver_city": _s(first.get("To City")),
			"charge_breakdown": json.dumps(breakdown, ensure_ascii=False),
			"surcharge_amount": flt(surcharge),
			"weight_surcharge": weight_surcharge,
			"source_file": source_file,
		}
		_upsert_cost_entry(values, ctx, stats)


def _fedex_text(el, path):
	x = el.find(path, FEDEX_NS)
	return x.text.strip() if (x is not None and x.text) else None


def _extract_embedded_pdf(root):
	"""Return (filename, bytes) of the embedded human-readable invoice PDF, or None."""
	import base64

	el = root.find(".//cbc:EmbeddedDocumentBinaryObject", FEDEX_NS)
	if el is None or not el.text:
		return None
	filename = el.get("filename") or "invoice.pdf"
	try:
		return (filename, base64.b64decode(el.text))
	except Exception:
		return None


def _parse_fedex_into(content, source_file, ctx, stats):
	"""Parse a FedEx UBL/Peppol XML invoice; one Shipping Cost Entry per InvoiceLine.

	The tracking (AWB) number is DocumentReference/ID[@schemeID='AAM']; the Item
	Description carries Collection date, Payweight and the receiver.
	"""
	root = ET.fromstring(content)
	invoice = _fedex_text(root, "cbc:ID")
	currency = _fedex_text(root, "cbc:DocumentCurrencyCode") or "EUR"
	issue = _fedex_text(root, "cbc:IssueDate")
	supplier = _fedex_text(root, "cac:AccountingSupplierParty/cac:Party/cac:PartyName/cbc:Name") or ""
	carrier = "FedEx" if "fedex" in supplier.lower() else (supplier or "FedEx")
	order_ref = _fedex_text(root, "cac:OrderReference/cbc:ID")
	if order_ref and order_ref.strip().lower() in ("no reference given", "not applicable", ""):
		order_ref = None
	pdf = _extract_embedded_pdf(root)

	for line in root.findall("cac:InvoiceLine", FEDEX_NS):
		awb = None
		for dr in line.findall("cac:DocumentReference/cbc:ID", FEDEX_NS):
			if dr.get("schemeID") == "AAM" and dr.text:
				awb = dr.text.strip()
		if not awb:
			awb = _fedex_text(line, "cac:Item/cbc:Name")
		if not awb:
			continue

		# Order number: FedEx satır-bazlı AccountingCost'ta taşır (ör. "#1240" =
		# Shopify sipariş adı). Yoksa fatura seviyesindeki OrderReference'a düş.
		line_ref = _fedex_text(line, "cbc:AccountingCost") or order_ref

		desc = _fedex_text(line, "cac:Item/cbc:Description") or ""
		m_coll = re.search(r"Collection:([0-9-]+)", desc)
		m_pw = re.search(r"Payweight:([0-9.]+)", desc)
		m_rcv = re.search(r"Receiver:([^;]*);[^;]*;([^;]*);([^;]*);", desc)

		charges = {}
		for ac in line.findall("cac:AllowanceCharge", FEDEX_NS):
			ind = _fedex_text(ac, "cbc:ChargeIndicator")
			reason = _fedex_text(ac, "cbc:AllowanceChargeReason") or "Charge"
			amt = flt(_fedex_text(ac, "cbc:Amount"))
			charges[reason] = amt if ind == "true" else -amt

		values = {
			"parcel_number": awb,
			"invoice_number": invoice or "",
			"carrier": carrier,
			"billed_via": carrier,
			"scan_date": _parse_date(m_coll.group(1) if m_coll else issue),
			"product_name": _fedex_text(line, "cac:Item/cac:SellersItemIdentification/cbc:ID") or "",
			"country": (m_rcv.group(3).strip() if m_rcv else ""),
			"currency": currency,
			"total_net_amount": flt(_fedex_text(line, "cbc:LineExtensionAmount")),
			"vat_rate": flt(_fedex_text(line, "cac:Item/cac:ClassifiedTaxCategory/cbc:Percent")),
			"reference_1": line_ref or "",
			"receiver_name": (m_rcv.group(1).strip() if m_rcv else ""),
			"receiver_city": (m_rcv.group(2).strip() if m_rcv else ""),
			"invoicing_weight": flt(m_pw.group(1)) if m_pw else 0,
			"charge_breakdown": json.dumps(charges, ensure_ascii=False),
			"source_file": source_file,
		}
		_upsert_cost_entry(values, ctx, stats, pdf=pdf)


def _process_content(content, filename, ctx, stats):
	"""Dispatch one file's content to the right parser by extension."""
	low = (filename or "").lower()
	if low.endswith((".xlsx", ".xls")):
		_parse_dpd_into(content, filename, "DPD", ctx, stats)
	elif low.endswith(".csv"):
		_parse_sendcloud_into(content, filename, ctx, stats)
	elif low.endswith(".xml"):
		_parse_fedex_into(content, filename, ctx, stats)
	else:
		# İçeriğe göre kaba tahmin: XML mi?
		head = content[:200]
		if isinstance(head, str):
			head = head.encode("utf-8", errors="replace")
		head = head.lstrip()
		if head.startswith(b"<?xml") or b"Invoice-2" in head:
			_parse_fedex_into(content, filename, ctx, stats)
		else:
			raise ValueError(_("Unsupported file type: {0}").format(filename))


# ---------------------------------------------------------------------------
# Public import entrypoints
# ---------------------------------------------------------------------------
@frappe.whitelist()
def import_invoice(file_url: str):
	"""Import a carrier invoice: DPD .xlsx, FedEx .xml, or a .zip of many such files.
	Auto-detects the format. Idempotent by parcel+invoice; rolls up costs onto the
	matched Shipment and Delivery Note."""
	content = _read_file_content(file_url)
	filename = file_url.rsplit("/", 1)[-1]
	stats = _new_stats()
	ctx = build_match_context()

	if filename.lower().endswith(".zip"):
		import zipfile

		with zipfile.ZipFile(io.BytesIO(content)) as zf:
			for member in zf.namelist():
				if member.endswith("/"):
					continue
				base = member.rsplit("/", 1)[-1]
				if base.startswith(".") or not base.lower().endswith((".xml", ".xlsx", ".xls", ".csv")):
					continue
				try:
					_process_content(zf.read(member), base, ctx, stats)
					stats["files"] += 1
				except Exception as e:
					stats["errors"].append(f"{base}: {e}")
	else:
		_process_content(content, filename, ctx, stats)
		stats["files"] += 1

	_finalize_import(stats)
	file_imported_invoice(file_url)
	return _stats_summary(stats)


@frappe.whitelist()
def import_dpd_invoice(file_url: str, carrier: str = "DPD"):
	"""Backward-compatible entrypoint for DPD .xlsx imports."""
	content = _read_file_content(file_url)
	stats = _new_stats()
	ctx = build_match_context()
	_parse_dpd_into(content, file_url.rsplit("/", 1)[-1], carrier, ctx, stats)
	stats["files"] = 1
	_finalize_import(stats)
	file_imported_invoice(file_url)
	return _stats_summary(stats)


@frappe.whitelist()
def rematch_unmatched():
	"""Re-run Shipment matching for all currently unmatched entries (e.g. after
	the Shipments/labels are synced). Returns how many got matched."""
	entries = frappe.get_all(
		"Shipping Cost Entry", filters={"matched": 0}, pluck="name"
	)
	matched = 0
	affected_shipments = set()
	affected_dns = set()
	ctx = build_match_context()
	for name in entries:
		doc = frappe.get_doc("Shipping Cost Entry", name)
		shipment, delivery_note, status = match_entry(doc.parcel_number, doc.reference_1, ctx)
		if shipment or delivery_note:
			doc.shipment = shipment
			doc.delivery_note = delivery_note
			doc.match_method = MATCH_METHOD_LABELS.get(status)
			doc.save(ignore_permissions=True)
			if shipment:
				affected_shipments.add(shipment)
			if delivery_note:
				affected_dns.add(delivery_note)
			matched += 1
	for dn in affected_dns:
		recompute_delivery_note_cost(dn)
	for shipment in affected_shipments:
		recompute_shipment_cost(shipment)
	frappe.db.commit()
	return {"matched": matched, "remaining": len(entries) - matched}
