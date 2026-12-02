# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import json
import re
from datetime import datetime

import frappe
import requests
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt
from frappe.utils.data import get_link_to_form
from requests.exceptions import HTTPError

from erpnext_shipping.erpnext_shipping.utils import show_error_alert

SENDCLOUD_PROVIDER = "SendCloud"
WEIGHT_DECIMALS = 3
CURRENCY_DECIMALS = 2

BASE_URL = "https://panel.sendcloud.sc/api"
FETCH_SHIPPING_OPTIONS_URL = f"{BASE_URL}/v3/fetch-shipping-options"
SHIPMENTS_URL = f"{BASE_URL}/v3/shipments"
SHIPMENTS_ANNOUNCE_URL = f"{BASE_URL}/v3/shipments/announce"
LABELS_URL = f"{BASE_URL}/v2/labels"
PARCELS_URL = f"{BASE_URL}/v2/parcels"
# Parselin tam durum merdiveni. Parcel nesnesi yalnız o anki durumu taşıyor; bu
# uç nokta geçmişe dönük çalışıyor ve webhook'a bağlı değil.
TRACKING_URL = f"{BASE_URL}/v2/tracking"
CONTRACTS_URL = f"{BASE_URL}/v3/contracts"
ORDERS_URL = f"{BASE_URL}/v3/orders"
CREATE_LABEL_SYNC_URL = f"{BASE_URL}/v3/orders/create-label-sync"
# İade ürünleri yalnız v2'de listeleniyor ve sayısal id ile çalışıyor.
SHIPPING_METHODS_URL = f"{BASE_URL}/v2/shipping_methods"

# SendCloud, tarihleri GÜN-AY-YIL ("21-07-2026 14:46:45") verir. frappe.get_datetime
# bunu belirsiz olduğunda AY-GÜN sanıp (gün<=12) yanlış tarihe çeviriyor -> teslim
# tarihi ve Transit Days bozuluyor. Bu yüzden burada kesin (gün-önce) parse edip
# tek tip ISO ("YYYY-MM-DD HH:MM:SS") string döndürüyoruz.
_SENDCLOUD_DT_FORMATS = ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")

# Bir daha hareket etmeyecek parça durumları. Etiket taşıyıcıya hiç ulaşmamış ya da
# geri çekilmiş; teslim edilmesi mümkün değil. Gönderi durumunu hesaplarken sayılmaz,
# yoksa tek ölü etiket bütün gönderiyi kalıcı olarak "In Progress"te tutar.
_DEAD_PARCEL_STATUSES = ("announcement failed", "cancelled", "cancellation requested")


def _is_dead_parcel(status):
	"""Bu parça durumundan teslimat çıkabilir mi?"""
	low = (status or "").strip().lower()
	for dead in _DEAD_PARCEL_STATUSES:
		if dead in low:
			return True
	return False


_BAND_IN_NAME = re.compile(r"(\d+(?:[.,]\d+)?)\s*-\s*(\d+(?:[.,]\d+)?)\s*kg", re.IGNORECASE)


def _looks_like_price_band(name, low, high):
	"""Adı kendi ağırlık aralığını tekrarlıyorsa sözleşme fiyat kademesidir.

	**Canlıda doğrulandı (2026-09-09).** Üç veri noktası ve desen üçünü de
	doğru ayırıyor:

	| Ürün | Adında aralık | Etiket |
	|---|---|---|
	| `355` DPD Shop Return | yok | kesildi |
	| `4606` FedEx Intl Economy Returns | yok | kesildi |
	| `2567` DPD Return 10-20kg | **var** | `Invalid shipment.id` |

	Bir ara bu süzgeç kaldırıldı, gerekçesi şuydu: "bir sözleşme kademesi
	kalem kalem fiyat dökümü taşımaz, `2567` taşıyor, demek ki gerçek ürün."
	**Gerekçe tersinden okunmuştu.** Bir fiyat kademesinin taşıdığı tek şey
	zaten fiyat dökümüdür; döküm, kademe olmanın kanıtı, aksinin değil.
	Kaldırıldıktan sonra ilk denemede `Invalid shipment.id` alındı.

	SendCloud bandı üründen ayıran bir alan vermiyor: ikisi de aynı alanlarla,
	aynı ülke listeleriyle, aynı fiyat dökümüyle geliyor. `contract` parametresi
	de yardımcı olmuyor, çünkü SendCloud onu yok sayıyor (otuz sözleşmenin
	hepsi aynı 57 ürünü döndürüyor). Geriye ad kalıyor.

	Elenenler sessizce düşmüyor: sebebi teklif listesinde yazılıyor.
	"""
	if not name:
		return False
	m = _BAND_IN_NAME.search(name)
	if not m:
		return False
	try:
		ad_low = float(m.group(1).replace(",", "."))
		ad_high = float(m.group(2).replace(",", "."))
	except ValueError:
		return False
	# Sınırlar 0.001 kayıklıkla geliyor (30.001-35.001 için ad "30-35kg").
	return abs(ad_low - flt(low)) <= 1 and abs(ad_high - flt(high)) <= 1


def _service_price(service):
	"""Sort key: cheapest first. Nameless price means last, not free."""
	return flt(service.get("total_price")) or float("inf")


def format_sendcloud_errors(errors):
	"""Readable text from SendCloud's error list, with the field that failed.

	SendCloud puts the offending field in `source.pointer`; without it the
	message is "This field cannot be blank." and gives no way to act on it.
	"""
	parts = []
	for err in errors or []:
		if not isinstance(err, dict):
			parts.append(str(err))
			continue
		pointer = (err.get("source") or {}).get("pointer") or ""
		detail = err.get("detail") or err.get("code") or str(err)
		parts.append(f"{pointer}: {detail}" if pointer else str(detail))
	return "\n".join(parts)


def parse_sendcloud_datetime(value):
	"""Parse a SendCloud date string (day-first) into an ISO 'YYYY-MM-DD HH:MM:SS'
	string. Returns None for empty; leaves already-ISO / unknown values as-is."""
	if not value:
		return None
	if isinstance(value, datetime):
		return value.strftime("%Y-%m-%d %H:%M:%S")
	text = str(value).strip()
	for fmt in _SENDCLOUD_DT_FORMATS:
		try:
			return datetime.strptime(text, fmt).strftime("%Y-%m-%d %H:%M:%S")
		except ValueError:
			continue
	return text

# shipping_option_code önekinden okunur carrier adı (örn. "dpd:classic/b2b" -> "DPD").
CARRIER_DISPLAY = {
	"dpd": "DPD",
	"fedex": "FedEx",
	"ups": "UPS",
	"dhl": "DHL",
	"dhl_express": "DHL Express",
	"gls": "GLS",
	"postnl": "PostNL",
	"bpost": "bpost",
	"colissimo": "Colissimo",
	"chronopost": "Chronopost",
	"sendcloud": "SendCloud",
}


def carrier_display_from_code(shipping_option_code):
	"""shipping_option_code önekinden okunur carrier adı döndür (yoksa None)."""
	if not shipping_option_code or ":" not in shipping_option_code:
		return None
	prefix = shipping_option_code.split(":")[0].strip().lower()
	return CARRIER_DISPLAY.get(prefix, prefix.upper())


class SendCloud(Document):
	pass


@frappe.whitelist()
def toggle_preferred_shipping_option(
	code, service_label=None, carrier=None, contract_id=None, contract_label=None
):
	"""Bir SendCloud shipping option kodunu favorilere ekle/çıkar.

	Fetch Shipping Rates penceresindeki yıldız butonundan çağrılır. SendCloud
	ayarları yalnızca System Manager'a açık olduğundan, kaydı izin atlayarak
	yapar (yalnızca favori listesini günceller).

	Sözleşme de kaydedilir: teklif listesi yalnız varsayılan sözleşmeyi getirdiği
	için, favoriye alınmış bir seçenek sözleşmesiyle birlikte saklanmazsa her
	seferinde elle seçilmek zorunda kalır.
	"""
	if not code:
		return {"preferred": False}

	settings = frappe.get_doc("SendCloud", "SendCloud")
	existing = next(
		(r for r in (settings.preferred_shipping_options or []) if r.shipping_option_code == code),
		None,
	)

	if existing:
		settings.remove(existing)
		preferred = False
	else:
		settings.append(
			"preferred_shipping_options",
			{
				"shipping_option_code": code,
				"service_label": service_label,
				"carrier": carrier,
				"contract_id": contract_id or "",
				"contract_label": contract_label or "",
			},
		)
		preferred = True

	settings.save(ignore_permissions=True)
	return {"preferred": preferred}


def sender_company_name(shipment=None):
	"""Kargo etiketine basilacak gonderici firma adi.

	Adres basligi bir cadde adi gibi gorunuyorsa firma adi oradan okunamiyor ve
	baska bir kaynak gerekiyor. Sira: gonderinin KENDI sirketi, sonra sitenin
	varsayilan sirketi, sonra tek sirket kaydi.

	Hicbiri yoksa **bos donuyor**. Eskiden burada sabit bir firma adi vardi ve o
	ad, baska bir kurulumda baskasinin kargo etiketine basilirdi. Eksik bir isim
	yanlis bir isimden iyidir: eksik olan fark edilir, yanlis olan edilmez.
	"""
	if shipment:
		company = frappe.db.get_value("Shipment", shipment, "pickup_company")
		if company:
			return company

	return (
		frappe.defaults.get_global_default("company")
		or frappe.db.get_value("Company", {}, "name", order_by="creation")
		or ""
	)


# Adres başlığı bunlardan birini taşıyorsa bir cadde adıdır, firma adı değil.
STREET_WORDS = ("straat", "laan", "weg", "street", "road", "avenue")


def person_name(contact):
	"""Etiketteki kişi adı. Boş soyad "Ad None" diye basılıyordu."""
	if not contact:
		return ""
	return " ".join(p for p in (contact.get("first_name"), contact.get("last_name")) if p).strip()


def return_contract_ids():
	"""İade ürünleri hangi sözleşmeler için sorulacak.

	Tercihli işaretlenmiş sözleşmeler varsa yalnız onlar, yoksa hepsi. Ayarda
	hiç sözleşme yoksa boş liste döner ve çağrı eskisi gibi sözleşmesiz yapılır;
	tek sözleşmeli hesaplarda o çalışıyor.
	"""
	settings = frappe.get_cached_doc("SendCloud", "SendCloud")
	tercihli = []
	tumu = []
	for row in settings.get("contract_options") or []:
		if not row.contract_id:
			continue
		cid = str(row.contract_id)
		if cid not in tumu:
			tumu.append(cid)
		if cint(row.is_preferred) and cid not in tercihli:
			tercihli.append(cid)
	return tercihli or tumu


def _carrier_key(ad):
	"""Karşılaştırma için taşıyıcı adı: yalnız küçük harfler.

	Sözleşme tablosunda `DPD`, `FedEx`, `GLS` yazıyor; ürünlerde `dpd`,
	`fedex`, `gls_eu`. Aynı taşıyıcı, üç farklı yazım.
	"""
	return "".join(ch for ch in str(ad or "").lower() if ch.isalpha())


def contract_for_carrier(carrier):
	"""(sözleşme_id, sebep) — bu taşıyıcının iade sözleşmesi.

	Sözleşme, ürünün taşıyıcısından bulunuyor; ürünü hangi isteğin döndürdüğünden
	değil. SendCloud sözleşme parametresine bakmadan bütün iade ürünlerini
	döndürüyor, dolayısıyla "isteğin sözleşmesi" ürün hakkında hiçbir şey
	söylemiyor.

	Önce **kullanılamaz olanlar** eleniyor: `validating` ya da `inactive` bir
	sözleşmeyle etiket kesilemiyor, dolayısıyla tercihli işaretlenmiş olsa bile
	aday değil.

	Kalanlar arasında tercihli olan kazanıyor. Tercihli yoksa ve birden çoksa
	**seçim yapılmıyor**: sözleşme boş gidiyor ve SendCloud kendi hata mesajıyla
	("multiple active contracts") hangi kararın verilmesi gerektiğini söylüyor.
	Rastgele birini seçmek, yanlış sözleşmeye fatura kesilmesi demek olurdu ve
	bu, hatadan daha kötü: hata görünür, yanlış fatura görünmez.
	"""
	anahtar = _carrier_key(carrier)
	if not anahtar:
		return None, None

	settings = frappe.get_cached_doc("SendCloud", "SendCloud")
	tercihli = []
	tumu = []
	elenen_durum = 0
	for row in settings.get("contract_options") or []:
		if not row.contract_id:
			continue
		satir_anahtar = _carrier_key(row.carrier)
		if not satir_anahtar:
			continue
		# `gls_eu` ile `GLS` aynı taşıyıcı; biri diğeriyle başlıyorsa eşleşiyor.
		if not (anahtar.startswith(satir_anahtar) or satir_anahtar.startswith(anahtar)):
			continue

		# `validating` ya da `inactive` bir sözleşmeyle etiket kesilemiyor.
		# Bunlar aday bile değil ve tercihli işaretlenmiş olmaları bir şeyi
		# değiştirmiyor: hesapta yedi DPD sözleşmesinden altısı `validating`
		# durumundaydı ve biri tercihli işaretliydi. O işaret bir seçim değil,
		# bir yanlışlık.
		#
		# Durum boşsa eleme yapılmıyor: alanı doldurmayan bir hesapta bütün
		# sözleşmeleri elemek, hiç sözleşme bulunamaması demek olurdu.
		durum = (row.state or "").strip().lower()
		if durum and durum != "active":
			elenen_durum += 1
			continue

		cid = str(row.contract_id)
		if cid not in tumu:
			tumu.append(cid)
		if cint(row.is_preferred) and cid not in tercihli:
			tercihli.append(cid)

	if len(tercihli) == 1:
		return tercihli[0], None
	if len(tercihli) > 1:
		return None, _("{0}: {1} contracts are marked preferred, so none was chosen").format(
			carrier, len(tercihli)
		)
	if len(tumu) == 1:
		return tumu[0], None
	if len(tumu) > 1:
		return None, _(
			"{0}: {1} active contracts and none marked preferred, so none was sent"
		).format(carrier, len(tumu))
	if elenen_durum:
		return None, _(
			"{0}: {1} contract(s) found but none is active yet"
		).format(carrier, elenen_durum)
	return None, None


def fetch_return_methods(api_key, api_secret):
	"""(yöntemler, hatalar) — hesabın iade ürünleri.

	**Tek çağrı.** Eskiden sözleşme başına bir çağrı yapılıyordu, gerekçesi
	SendCloud'un bir taşıyıcı için birden çok etkin sözleşme varken sözleşmesiz
	sorguyu reddettiğiydi:

	    "You have multiple active contracts for that carrier.
	     Please specify the contract in the query parameters."

	Ölçüldü (2026-09-09) ve bu endpoint için doğru değil: otuz sözleşmenin her
	biri **aynı 57 ürünü** döndürüyor, sözleşmesiz sorgu da aynısını. SendCloud
	`contract` parametresini burada yok sayıyor. Otuz çağrının yirmi dokuzu
	aynı yanıtı tekrar getiriyordu.

	Yine de sözleşmesiz sorgu bir gün reddedilirse akış durmasın: reddedilirse
	sözleşme başına sorulan eski yola düşülüyor.

	Ürünün sözleşmesi buradan çıkarılmıyor. Yanıt sözleşme hakkında hiçbir şey
	söylemediği için çıkarılamaz; doğru eşleştirme taşıyıcıdan yapılıyor,
	`contract_for_carrier`.
	"""
	yontemler = {}
	hatalar = []

	def _oku(params):
		response = requests.get(
			SHIPPING_METHODS_URL, params=params, auth=(api_key, api_secret), timeout=30
		)
		if response.status_code >= 400:
			return response.text[:200]
		for method in (response.json() or {}).get("shipping_methods", []):
			mid = str(method.get("id"))
			if mid and mid not in yontemler:
				yontemler[mid] = method
		return None

	try:
		hata = _oku({"is_return": "true"})
	except Exception as e:
		hata = str(e)[:200]

	if not hata:
		return list(yontemler.values()), hatalar

	# Sözleşmesiz sorgu reddedildi. Eski yol: sözleşme başına bir çağrı. Bir
	# sözleşme düşerse diğerleri devam ediyor ve düşen ayrıca bildiriliyor;
	# eksik bir liste sessizce eksik kalmamalı.
	for cid in return_contract_ids():
		try:
			alt_hata = _oku({"is_return": "true", "contract": cid})
		except Exception as e:
			alt_hata = str(e)[:200]
		if alt_hata:
			hatalar.append(f"{cid}: {alt_hata}")

	if not yontemler and not hatalar:
		hatalar.append(f"-: {hata}")

	return list(yontemler.values()), hatalar


@frappe.whitelist()
def sync_sendcloud_return_methods():
	"""Pull the account's return products in, leaving the choice to a person.

	SendCloud lists contract **price bands** — `DPD Return 6-8kg`, `DPD Classic
	10-20kg` — beside real products, and nothing in the data separates them: they
	carry the same fields and the same country lists. Buying a label against a
	band is refused with `Invalid shipment.id`, and the only way to find out is
	to try.

	So the list is fetched and nothing is inferred from it. Which products get
	offered is ticked here, the same way contracts are named here — a decision
	somebody made, written down where it can be read, rather than a rule guessed
	from the shape of a product name.
	"""
	utils = SendCloudUtils()
	methods, hatalar = fetch_return_methods(utils.api_key, utils.api_secret)
	if hatalar:
		frappe.msgprint(
			_("Some contracts could not be read, so the list may be short:<br><br>{0}").format(
				"<br>".join(hatalar)
			),
			title=_("Return products partly read"),
			indicator="orange",
		)
	if not methods:
		frappe.throw(
			_("SendCloud returned no return products. If the message mentions several active contracts, tick the one you use in <b>Contracts</b> below and try again."),
			title=_("No return products"),
		)

	settings = frappe.get_doc("SendCloud", "SendCloud")
	existing = {}
	for row in settings.return_options or []:
		if row.method_id:
			existing[str(row.method_id)] = row

	seen = set()
	added = 0
	for method in methods:
		key = str(method.get("id"))
		seen.add(key)
		row = existing.get(key)
		if not row:
			row = settings.append("return_options", {"method_id": key})
			added += 1
		row.carrier = method.get("carrier") or ""
		row.method_name = method.get("name") or ""
		row.weight_range = f"{flt(method.get('min_weight')):g}-{flt(method.get('max_weight')):g} kg"

		# Cikis ulkeleri. SendCloud bunu zaten gonderiyor ve etiket aninda
		# okunuyordu, ama saklanmiyordu: kullanici hangi urunun nereden iade
		# aldigini ancak etiket kesmeye calisip basarisiz olunca ogreniyordu.
		# Isaretleme karari burada veriliyor, bilgi de burada olmali.
		kodlar = []
		for entry in method.get("countries") or []:
			kod = (entry.get("iso_2") or "").upper()
			if kod and kod not in kodlar:
				kodlar.append(kod)
		row.from_countries = ", ".join(sorted(kodlar))

	# Hesaptan kalkan ürünler silinmiyor: işaretlenmiş bir ürün geçmiş bir
	# gönderide kullanılmış olabilir ve satırın kaybolması onu da götürür.
	stale = []
	for row in settings.return_options or []:
		if str(row.method_id) not in seen:
			stale.append(str(row.method_id))

	settings.save(ignore_permissions=True)
	return {"total": len(seen), "added": added, "stale": stale}


@frappe.whitelist()
def sync_sendcloud_contracts():
	"""Pull the account's contracts into SendCloud settings, keeping own names.

	The names live in ERPNext rather than at SendCloud because SendCloud has no
	field for them: its own ("broker") contracts come back nameless, so a carrier
	with three of them renders as three identical labels.
	"""
	settings = frappe.get_doc("SendCloud", "SendCloud")
	existing = {}
	for row in settings.contract_options or []:
		if row.contract_id:
			existing[str(row.contract_id)] = row

	seen = set()
	added = 0
	for c in SendCloudUtils().get_contracts(apply_own_labels=False):
		cid = str(c.get("id"))
		seen.add(cid)
		row = existing.get(cid)
		if not row:
			row = settings.append("contract_options", {"contract_id": cid})
			added += 1
		row.carrier = c.get("carrier_name") or ""
		row.contract_type = c.get("type") or ""
		row.state = c.get("state") or ""
		if not row.own_label:
			row.own_label = c.get("name") or ""

	# Hesaptan kalkmış sözleşmeleri silme — geçmiş gönderiler onlara atıfta
	# bulunuyor ve tazminat talebi eski bir etiket için açılabiliyor.
	stale = [str(r.contract_id) for r in (settings.contract_options or []) if str(r.contract_id) not in seen]

	settings.save(ignore_permissions=True)
	return {"total": len(seen), "added": added, "stale": stale}


class SendCloudUtils:
	def __init__(self):
		settings = frappe.get_single("SendCloud")
		self.api_key = settings.api_key
		self.api_secret = settings.get_password("api_secret")
		self.enabled = settings.enabled

		if not self.enabled:
			link = get_link_to_form("SendCloud", "SendCloud", _("SendCloud Settings"))
			frappe.throw(_("Please enable SendCloud Integration in {0}").format(link))

	def get_available_services(self, delivery_address, pickup_address, parcels: list[dict]):
		# Retrieve rates at SendCloud from specification stated.
		if not self.enabled or not self.api_key or not self.api_secret:
			return []

		max_weight = max(parcel.get("weight", 0) for parcel in parcels)
		max_length = max(parcel.get("length", 0) for parcel in parcels)
		max_width = max(parcel.get("width", 0) for parcel in parcels)
		max_height = max(parcel.get("height", 0) for parcel in parcels)

		to_country = delivery_address.country_code.upper()
		from_country = pickup_address.country_code.upper()

		payload = {
			"to_country_code": to_country,
			"from_country_code": from_country,
			"weight": {"value": max_weight, "unit": "kg"},
			"dimensions": {"length": max_length, "width": max_width, "height": max_height, "unit": "cm"},
		}

		try:
			response = requests.post(
				FETCH_SHIPPING_OPTIONS_URL,
				json=payload,
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json", "Content-Type": "application/json"},
			)

			response_data = response.json()

			if "error" in response_data:
				error_message = response_data["error"]["message"]
				frappe.throw(error_message, title=_("SendCloud"))

			if "data" not in response_data or not response_data["data"]:
				frappe.throw(_("No shipping options found for this destination."), title=_("Sendcloud"))

			available_services = []
			for service in response_data["data"]:
				available_service = self.get_service_dict(service, parcels)
				available_services.append(available_service)

			return available_services
		except Exception:
			show_error_alert("fetching SendCloud prices")

	def create_shipment(
		self,
		shipment,
		pickup_address,
		pickup_contact,
		delivery_address,
		delivery_contact,
		service_info,
		shipment_parcel,
	):
		if not self.enabled or not self.api_key or not self.api_secret:
			return []

		# Shipment item bilgilerini ve koli-bazlı ürün eşleştirmesini bir kez al
		shipment_doc = frappe.get_doc("Shipment", shipment)
		shipment_items_data = self.get_shipment_items(shipment_doc)
		parcel_item_map = self.get_parcel_item_map(shipment_doc)

		parcels = []
		for i, parcel in enumerate(json.loads(shipment_parcel), start=1):
			parcel_count = parcel.get("count", 1)
			for j in range(parcel_count):
				parcel_data = self.get_parcel(
					parcel,
					shipment,
					i,
					shipment_items_data,
					parcel_item_map,
				)
				parcels.append(parcel_data)

		house_number, address = self.extract_house_number(pickup_address.address_line1)

		# Müşteri tipini belirle (Şirket mi, Bireysel mi?)
		customer_name = person_name(delivery_contact)
		company_name = self.get_company_name(delivery_address, customer_name)

		# Teslimat adresi için house number extraction
		delivery_house_number, delivery_street = self.extract_house_number(delivery_address.address_line1)

		# to_address oluştur
		to_address = {
			"name": customer_name,
			"address_line_1": delivery_street or delivery_address.address_line1,
			"postal_code": delivery_address.pincode,
			"city": delivery_address.city,
			"country_code": delivery_address.country_code.upper(),
		}
		
		# House number varsa ekle
		if delivery_house_number:
			to_address["house_number"] = delivery_house_number
		
		# Opsiyonel alanları sadece doluysa ekle
		if company_name:
			to_address["company_name"] = company_name
		if delivery_contact.phone:
			to_address["phone_number"] = delivery_contact.phone
		if delivery_contact.email_id:
			to_address["email"] = delivery_contact.email_id

		# from_address oluştur
		from_address = {
			"name": person_name(pickup_contact),
			"address_line_1": address or pickup_address.address_line1,
			"house_number": house_number or " ",
			"postal_code": pickup_address.pincode,
			"city": pickup_address.city,
			"country_code": pickup_address.country_code.upper(),
		}
		
		from_company = self.sender_company(shipment, pickup_address, from_address["name"])
		if from_company:
			from_address["company_name"] = from_company
		
		if pickup_contact.phone:
			from_address["phone_number"] = pickup_contact.phone
		if pickup_contact.email_id:
			from_address["email"] = pickup_contact.email_id

		# Order number: Önce PO, yoksa SO, yoksa Shipment adı
		api_order_number = shipment
		if shipment_items_data and shipment_items_data.get("order_number"):
			api_order_number = shipment_items_data["order_number"]

		ship_with_properties = {"shipping_option_code": service_info["service_id"]}
		# Sözleşme seçimi (panel'deki "Enabled contract"): varsa açıkça gönder.
		# Shipment üzerindeki elle seçim teklifin sözleşmesini ezer — teklif uç
		# noktası yalnız varsayılan sözleşmeleri döndürdüğü için broker sözleşme
		# ("Sendcloud rates") ancak böyle seçilebiliyor.
		contract_override = frappe.db.get_value(
			"Shipment", shipment, "custom_sendcloud_contract_id"
		) if shipment else None
		contract = self._contract_property(
			ship_with_properties, contract_override or service_info.get("contract_id")
		)

		payload = {
			"order_number": api_order_number,
			"parcels": parcels,
			"to_address": to_address,
			"from_address": from_address,
			"ship_with": {
				"type": "shipping_option_code",
				"properties": ship_with_properties,
			},
		}
		
		# Brand ID ekle (SendCloud Settings'ten al)
		brand_id = self.get_brand_id()
		if brand_id:
			payload["brand_id"] = brand_id

		if service_info.get("multicollo"):
			# Multicollo Logic: All packages are processed in a single API call
			try:
				response = requests.post(
					SHIPMENTS_URL,
					json=payload,
					auth=(self.api_key, self.api_secret),
				)
				response_data = response.json()

				if "errors" in response_data and response_data["errors"]:
					frappe.log_error(
						message=json.dumps(response_data, indent=2, default=str),
						title="SendCloud Shipment Error (multicollo)",
					)
					frappe.msgprint(
						_("SendCloud rejected shipment {0}:").format(api_order_number)
						+ f"\n{format_sendcloud_errors(response_data['errors'])}",
						indicator="red",
						alert=True,
					)
					return None

				parcels_data = response_data.get("data", {}).get("parcels", [])
				if parcels_data:
					shipment_ids = [str(parcel["id"]) for parcel in parcels_data]
					tracking_numbers = [parcel.get("tracking_number") or "" for parcel in parcels_data]
					tracking_urls = [parcel.get("tracking_url") or "" for parcel in parcels_data]
					return {
						"service_provider": "SendCloud",
						"shipment_id": ", ".join(shipment_ids),
						"carrier": self.get_carrier(service_info["carrier"], post_or_get="post"),
						"carrier_service": service_info["service_name"],
						"shipment_amount": service_info.get("total_price") or 0,
						"awb_number": ", ".join(tracking_numbers),
						"tracking_url": ", ".join(tracking_urls),
						"contract_id": self._used_contract(contract, parcels_data),
					}
			except Exception:
				show_error_alert("creating SendCloud Shipment (multicollo)")
		else:
			# Non-Multicollo Logic: A separate API call is made for each package
			shipments_results = []
			for parcel in parcels:
				payload_single = payload.copy()
				payload_single["parcels"] = [parcel]
				try:
					response = requests.post(
						SHIPMENTS_ANNOUNCE_URL,
						json=payload_single,
						auth=(self.api_key, self.api_secret),
					)
					response_data = response.json()

					if "errors" in response_data and response_data["errors"]:
						frappe.log_error(
							message=json.dumps(response_data, indent=2, default=str),
							title="SendCloud Shipment Error (non-multicollo)",
						)
						# Koli numarasıyla söyle. Eskiden parcel.get("order_number")
						# yazılıyordu; parça sözlüğünde o anahtar yok, mesaj hep
						# "for parcel None" diyordu ve hangi kolinin reddedildiği
						# belli olmuyordu.
						frappe.msgprint(
							_("SendCloud rejected parcel {0} of {1}:").format(
								parcels.index(parcel) + 1, api_order_number
							)
							+ f"\n{format_sendcloud_errors(response_data['errors'])}",
							indicator="red",
							alert=True,
						)
						continue

					parcels_data = response_data.get("data", {}).get("parcels", [])
					if parcels_data:
						parcel_data = parcels_data[0]
						used_contract = self._used_contract(contract, parcels_data)
						shipments_results.append(
							{
								"shipment_id": str(parcel_data["id"]),
								"awb_number": parcel_data.get("tracking_number", ""),
								"tracking_url": parcel_data.get("tracking_url", ""),
								"carrier": self.get_carrier(service_info["carrier"], post_or_get="post"),
								"carrier_service": service_info["service_name"],
								"shipment_amount": service_info.get("total_price") or 0,
								"contract_id": used_contract,
							}
						)
				except Exception:
					show_error_alert(f"creating SendCloud Shipment for parcel {parcel.get('order_number')}")
			if shipments_results:
				combined_result = {
					"service_provider": "SendCloud",
					"shipment_id": ", ".join(
						item["shipment_id"] for item in shipments_results if item.get("shipment_id")
					),
					"carrier": shipments_results[0]["carrier"],
					"carrier_service": shipments_results[0]["carrier_service"],
					"shipment_amount": service_info.get("total_price") or 0,
					"awb_number": ", ".join(
						item["awb_number"] for item in shipments_results if item.get("awb_number")
					),
					"tracking_url": ", ".join(
						item["tracking_url"] for item in shipments_results if item.get("tracking_url")
					),
					"contract_id": shipments_results[0].get("contract_id"),
				}
				return combined_result

		return None

	def build_addresses(
		self, shipment, pickup_address, pickup_contact, delivery_address, delivery_contact, shipment_items_data
	):
		"""SendCloud to_address / from_address ve order_number'ı oluştur (create yollarında ortak)."""
		# Müşteri tipi (Şirket / Bireysel)
		customer_name = person_name(delivery_contact)
		company_name = self.get_company_name(delivery_address, customer_name)

		delivery_house_number, delivery_street = self.extract_house_number(delivery_address.address_line1)
		to_address = {
			"name": customer_name,
			"address_line_1": delivery_street or delivery_address.address_line1,
			"postal_code": delivery_address.pincode,
			"city": delivery_address.city,
			"country_code": delivery_address.country_code.upper(),
		}
		if delivery_house_number:
			to_address["house_number"] = delivery_house_number
		else:
			# Numara bulunamazsa alan hiç gönderilmiyordu ve SendCloud "This field
			# cannot be blank" diyordu — hangi alan, hangi adres, belli değil. Hata
			# aynı hata, ama artık düzeltilecek yeri söylüyor.
			frappe.throw(
				_(
					"No house number could be read from the delivery address {0}: "
					"'{1}'. SendCloud requires it. Put the number in Address Line 1 "
					"separated by a space, e.g. 'Musterstraße 12'."
				).format(
					delivery_address.get("name") or "",
					delivery_address.address_line1 or "",
				)
			)
		if company_name:
			to_address["company_name"] = company_name
		if delivery_contact.phone:
			to_address["phone_number"] = delivery_contact.phone
		if delivery_contact.email_id:
			to_address["email"] = delivery_contact.email_id

		house_number, address = self.extract_house_number(pickup_address.address_line1)
		from_address = {
			"name": person_name(pickup_contact),
			"address_line_1": address or pickup_address.address_line1,
			"house_number": house_number or " ",
			"postal_code": pickup_address.pincode,
			"city": pickup_address.city,
			"country_code": pickup_address.country_code.upper(),
		}
		from_company = self.sender_company(shipment, pickup_address, from_address["name"])
		if from_company:
			from_address["company_name"] = from_company
		if pickup_contact.phone:
			from_address["phone_number"] = pickup_contact.phone
		if pickup_contact.email_id:
			from_address["email"] = pickup_contact.email_id

		# Order number: Önce PO, yoksa SO, yoksa Shipment adı
		api_order_number = shipment
		if shipment_items_data and shipment_items_data.get("order_number"):
			api_order_number = shipment_items_data["order_number"]

		return to_address, from_address, api_order_number

	def create_shipment_per_parcel(
		self,
		shipment,
		pickup_address,
		pickup_contact,
		delivery_address,
		delivery_contact,
		shipment_parcel,
		parcel_services,
	):
		"""Her koliyi kendi seçilen SendCloud kargosuyla AYRI AYRI oluştur.

		parcel_services: {parcel_no: {"service_id","carrier","service_name","total_price"}}
		parcel_no, Shipment Parcel satırının sıra numarasıdır (1-based).
		"""
		if not self.enabled or not self.api_key or not self.api_secret:
			return None

		shipment_doc = frappe.get_doc("Shipment", shipment)
		shipment_items_data = self.get_shipment_items(shipment_doc)
		parcel_item_map = self.get_parcel_item_map(shipment_doc)
		to_address, from_address, api_order_number = self.build_addresses(
			shipment, pickup_address, pickup_contact, delivery_address, delivery_contact, shipment_items_data
		)

		base_payload = {
			"order_number": api_order_number,
			"to_address": to_address,
			"from_address": from_address,
		}
		brand_id = self.get_brand_id()
		if brand_id:
			base_payload["brand_id"] = brand_id

		results = []
		for i, parcel in enumerate(json.loads(shipment_parcel), start=1):
			service = parcel_services.get(str(i)) or parcel_services.get(i)
			if not service or not service.get("service_id"):
				continue  # Bu koli için kargo seçilmemiş, atla
			parcel_count = parcel.get("count", 1)
			for _j in range(parcel_count):
				parcel_data = self.get_parcel(parcel, shipment, i, shipment_items_data, parcel_item_map)
				ship_with_properties = {"shipping_option_code": service["service_id"]}
				# Koli satırında sözleşme seçilmemişse Shipment başlığındaki seçime düş.
				contract = self._contract_property(
					ship_with_properties,
					service.get("contract_id") or shipment_doc.get("custom_sendcloud_contract_id"),
				)

				payload = dict(base_payload)
				payload["parcels"] = [parcel_data]
				payload["ship_with"] = {
					"type": "shipping_option_code",
					"properties": ship_with_properties,
				}
				try:
					response = requests.post(
						SHIPMENTS_ANNOUNCE_URL, json=payload, auth=(self.api_key, self.api_secret)
					)
					response_data = response.json()

					if "errors" in response_data and response_data["errors"]:
						frappe.log_error(
							message=json.dumps(response_data, indent=2, default=str),
							title="SendCloud Per-Parcel Shipment Error",
						)
						errs = "; ".join(
							f"{e.get('code', 'N/A')}: {e.get('detail', 'N/A')}"
							for e in response_data["errors"]
						)
						frappe.msgprint(
							_("Parcel {0} ({1}) error: {2}").format(i, service.get("service_name"), errs),
							indicator="red",
							alert=True,
						)
						continue

					parcels_data = response_data.get("data", {}).get("parcels", [])
					if parcels_data:
						pd = parcels_data[0]
						results.append(
							{
								"shipment_id": str(pd["id"]),
								"awb_number": pd.get("tracking_number") or "",
								"tracking_url": pd.get("tracking_url") or "",
								"carrier": self.get_carrier(service["carrier"], post_or_get="post"),
								"carrier_service": service["service_name"],
								"shipment_amount": service.get("total_price") or 0,
								"contract_id": self._used_contract(contract, parcels_data),
							}
						)
				except Exception:
					show_error_alert(f"creating SendCloud per-parcel shipment {i}")

		if not results:
			return None

		carriers = sorted({r["carrier"] for r in results})
		services = sorted({r["carrier_service"] for r in results})
		# Koliler ayrı sözleşmelerle gidebilir; hepsini yaz, biri seçilmiş gibi
		# görünmesin. Koli bazındaki ayrıntı zaten parça satırlarında duruyor.
		contracts = sorted({str(r["contract_id"]) for r in results if r.get("contract_id")})
		return {
			"service_provider": "SendCloud",
			"shipment_id": ", ".join(r["shipment_id"] for r in results if r.get("shipment_id")),
			"carrier": ", ".join(carriers),
			"carrier_service": ", ".join(services),
			"shipment_amount": sum(flt(r.get("shipment_amount")) for r in results),
			"awb_number": ", ".join(r["awb_number"] for r in results if r.get("awb_number")),
			"tracking_url": ", ".join(r["tracking_url"] for r in results if r.get("tracking_url")),
			"contract_id": ", ".join(contracts),
		}

	# ------------------------------------------------------------------
	# İade etiketleri — ayrı bir API dünyası
	# ------------------------------------------------------------------
	#
	# İade ürünleri v2'de yaşıyor ve sayısal `id` ile çalışıyor; günlük teklif
	# akışı ise v3'te ve metin `code` kullanıyor. İkisi birbirinin yerine
	# geçmediği için iade kendi yolundan gidiyor — v3 tarafına dokunulmuyor.

	def get_return_services(self, pickup_address, parcels: list[dict]):
		"""Return products that can collect from this address, heaviest parcel first.

		SendCloud lists a return method against the countries it can be **sent
		from**, not sent to: `DPD Return 10-20kg` carries only Germany while our
		own addresses are Belgian. So the filter is the customer's country.

		Price does not come from the `price` field, which reads 0. The real amount
		is the sum of `price_breakdown` for that country — label plus fuel
		surcharges — and a quote that showed 0 would be a quote nobody could
		check against an invoice.
		"""
		if not self.enabled or not self.api_key or not self.api_secret:
			return []

		origin = (pickup_address.get("country_code") or "").upper()

		weight = 0
		count = 0
		for parcel in parcels:
			weight = max(weight, flt(parcel.get("weight", 0)))
			count += int(parcel.get("count", 1) or 1)

		chosen = self.get_return_options()
		if not chosen:
			frappe.msgprint(
				_("No return products are ticked in SendCloud Settings, so there is nothing to offer. Press <b>Sync Return Products</b> there and tick the ones you use."),
				title=_("No return products chosen"),
				indicator="orange",
			)
			return []

		methods, hatalar = fetch_return_methods(self.api_key, self.api_secret)
		if hatalar:
			# Sessizce boş dönmek, "iade ürünü yok" gibi okunuyordu ve sebebi
			# yalnızca hata kaydına bakan biri görebiliyordu.
			frappe.msgprint(
				_("SendCloud could not be read for some contracts:<br><br>{0}").format(
					"<br>".join(hatalar)
				),
				title=_("Return options may be incomplete"),
				indicator="orange",
			)
		if not methods:
			return []

		services = []
		# İşaretlenmiş bir ürün listede çıkmadığında sebebi görünmüyordu: ağırlık
		# mı tutmadı, servis noktası mı istiyor, bilinmiyordu. Boş bir liste her
		# şeyi aynı sessizlikle anlatıyor. Sebepler toplanıp aşağıda söyleniyor.
		elenen = []
		for method in methods:
			if str(method.get("id")) not in chosen:
				continue

			ad = method.get("name") or method.get("id")

			# Servis noktası isteyen ürünler burada seçilemez: hangi noktaya
			# bırakılacağını müşteri seçer, biz bilmiyoruz.
			if (method.get("service_point_input") or "none") != "none":
				elenen.append(_("{0}: the customer picks a drop-off point, which this screen cannot do").format(ad))
				continue

			low = flt(method.get("min_weight") or 0)
			high = flt(method.get("max_weight") or 0)
			if weight and high and not (low <= weight <= high):
				elenen.append(
					_("{0}: takes {1}-{2} kg, this parcel is {3} kg").format(
						ad, f"{low:g}", f"{high:g}", f"{weight:g}"
					)
				)
				continue

			# Ülke listesi. Bunun ne anlattığı **bilinmiyor** ve bu yüzden
			# artık eleme yapmıyor, yalnız uyarıyor.
			#
			# Bir süre "çıkış ülkesi, yani paketin alınacağı yer" diye okundu ve
			# listede olmayan ürünler eleniyordu. Canlı kayıt bunu çürüttü:
			#
			#   SHIPMENT-00995, 19.08.2026
			#   DPD Shop Return, alım yeri Almanya 89423
			#   takip 05448801222302, durum Booked
			#
			# `DPD Shop Return`'ün listesi `BE, NL`. Almanya listede yok ve
			# etiket yine de kesildi. Süzgeç o tarihte henüz yoktu.
			#
			# Ülke uyuşmazlığının etikete engel olduğu **doğrulanmış tek bir
			# vaka yok**. `Invalid shipment.id` hatalarının hepsi ağırlık bantlı
			# ürünlerde çıktı ve onlar ayrıca eleniyor.
			#
			# Bilinmeyen bir alandan tahmin yürütüp satın alınabilir bir ürünü
			# listeden çıkarmak, kesilebilecek bir etiketi engellemek demek.
			kodlar = []
			for entry in method.get("countries") or []:
				kod = (entry.get("iso_2") or "").upper()
				if kod:
					kodlar.append(kod)
			ulke_uyarisi = None
			if origin and kodlar and origin not in kodlar:
				ulke_uyarisi = _("{0} is not in this product's country list ({1})").format(
					origin, ", ".join(sorted(kodlar))
				)

			# Sözleşme fiyat kademesi. Satın alınamıyor: SendCloud etiket
			# isteğini `Invalid shipment.id` ile reddediyor ve bunu ancak
			# denerken söylüyor. Teklif listesinin işi satın alınabilecek olanı
			# göstermek.
			if _looks_like_price_band(method.get("name"), low, high):
				elenen.append(
					_("{0}: this is a contract price band, not a product that can be bought").format(ad)
				)
				continue

			# Fiyat müşterinin ülkesinin satırından okunuyor; o satır yoksa fiyat
			# **boş** bırakılıyor. Fiyatın var olması ürünün satın alınabilir
			# olduğunu GÖSTERMİYOR: kademeler de tam fiyat dökümü taşıyor ve
			# bir kez o dökümü kanıt sanıp süzgeci kaldırmak, ilk denemede
			# `Invalid shipment.id` ile döndü. `countries` alanının neyi anlattığı belirsiz —
			# BE listeleyen bir ürün reddedilirken BE listeleyen bir başkası kabul
			# edildi — ve belirsiz bir alandan türetilmiş bir tutar, faturayla
			# karşılaştırıldığında tutmayan bir tutardır.
			price = None
			for entry in method.get("countries") or []:
				if (entry.get("iso_2") or "").upper() != origin:
					continue
				price = 0
				for part in entry.get("price_breakdown") or []:
					price += flt(part.get("value"))
				break

			service = frappe._dict()
			service.service_provider = SENDCLOUD_PROVIDER
			service.carrier = (method.get("carrier") or "").upper()
			service.carrier_code = method.get("carrier")
			service.service_name = f"{method.get('name')} ({low:g}-{high:g} kg)"
			service.service_id = str(method.get("id"))
			service.is_return = True
			if ulke_uyarisi:
				service.note = ulke_uyarisi
			# Sözleşme ürünün taşıyıcısından çözülüyor. Eskiden ürünü hangi
			# isteğin döndürdüğü yazılıyordu ve o, DPD ürününe FedEx sözleşmesi
			# bağlıyordu.
			sozlesme, sozlesme_sebep = contract_for_carrier(method.get("carrier"))
			service.contract_id = sozlesme
			if sozlesme_sebep:
				elenen.append(_("{0}: {1}").format(ad, sozlesme_sebep))
			service.total_price = None if price is None else price * (count or 1)
			service.currency = "EUR"
			services.append(service)

		if elenen:
			frappe.msgprint(
				_("Ticked return products that were left out:<br><br>{0}").format("<br>".join(elenen)),
				title=_("Some return products do not fit"),
				indicator="orange" if not services else "blue",
			)

		services.sort(key=_service_price)
		return services

	def get_return_options(self):
		"""Ids of the return products somebody ticked, as strings."""
		chosen = set()
		settings = frappe.get_single("SendCloud")
		for row in settings.get("return_options") or []:
			if row.enabled and row.method_id:
				chosen.add(str(row.method_id))
		return chosen

	def create_return_shipment(
		self,
		shipment,
		pickup_address,
		pickup_contact,
		delivery_address,
		delivery_contact,
		service_info,
		shipment_parcel,
	):
		"""Buy a return label: the customer sends, we receive.

		On a return parcel the plain address fields are the **recipient** — us —
		and the customer goes in the `from_*` fields. That is the opposite of an
		ordinary parcel and SendCloud enforces it: without `from_*` it refuses the
		call outright.

		Made in two steps anyway. The parcel is created **without** a label and
		its addresses are read back; the label is bought only once SendCloud
		agrees the parcel leaves the customer and arrives at us. A return built
		the wrong way round is a parcel posted to the customer at our expense,
		and nobody finds out until it turns up on their doorstep.
		"""
		our_number, our_street = self.extract_house_number(delivery_address.address_line1)
		their_number, their_street = self.extract_house_number(pickup_address.address_line1)
		if not their_number:
			frappe.throw(
				_("No house number could be read from the customer address {0}. A return label needs one.").format(
					pickup_address.address_line1
				)
			)
		if not our_number:
			frappe.throw(
				_("No house number could be read from the return address {0}.").format(
					delivery_address.address_line1
				)
			)

		rows = json.loads(shipment_parcel) if isinstance(shipment_parcel, str) else shipment_parcel

		# Bir satır birden çok özdeş koli anlatabiliyor (`count`). Giden tarafta
		# bu zaten açılıyor; iade tarafında açılmıyordu ve iki kolilik bir iade
		# için tek etiket kesiliyordu. İkinci koli müşterinin elinde kalıyor.
		boxes = []
		for row in rows or []:
			# Sayaç adı `_` OLAMAZ: bu metotta `_` frappe'nin çeviri
			# fonksiyonu ve bir döngü değişkeni onu metodun tamamı boyunca
			# yerel bir int'e çevirir. Her `_("...")` çağrısı patlar.
			for kopya in range(max(1, cint(row.get("count", 1)))):
				boxes.append(row)
		if not boxes:
			boxes = [{}]

		their_name = f"{pickup_contact.first_name or ''} {pickup_contact.last_name or ''}".strip()
		our_name = frappe.defaults.get_global_default("company") or delivery_address.get("address_title")

		def _body(box, index):
			body = {
				# Alıcı: biz.
				"name": our_name,
				"company_name": our_name,
				"address": our_street or delivery_address.address_line1,
				"house_number": our_number,
				"city": delivery_address.city,
				"postal_code": delivery_address.pincode,
				"country": (delivery_address.country_code or "").upper(),
				# Gönderen: müşteri.
				"from_name": their_name or pickup_address.get("address_title") or shipment,
				"from_address_1": their_street or pickup_address.address_line1,
				"from_house_number": their_number,
				"from_city": pickup_address.city,
				"from_postal_code": pickup_address.pincode,
				"from_country": (pickup_address.country_code or "").upper(),
				# Giden taraftaki biçimin aynısı. Aynı numarayla iki koli
				# açılırsa SendCloud'da hangisinin hangisi olduğu okunmuyor.
				"order_number": f"{shipment}-{index}",
				# Kolinin KENDİ ağırlığı. Eskiden en ağır kolininki alınıp tek
				# koli açılıyordu; iki koli varsa hafif olanın ağırlığı hiç
				# kullanılmıyordu.
				"weight": f"{flt(box.get('weight', 0)) or 1:.3f}",
				"is_return": True,
				"request_label": False,
				"shipment": {"id": int(service_info["service_id"])},
			}
			if contract_id:
				body["contract"] = contract_id
			# SendCloud iade kolisinde gönderenin e-postasını zorunlu tutuyor
			# ("from_email: This field is required", 2026-10-23). Müşterinin
			# e-postası yoksa bizim iade kişimizinki: etiket kesilsin, SendCloud'un
			# bildirimi de bize gelsin.
			sender_email = pickup_contact.get("email_id") or (
				delivery_contact.get("email_id") if delivery_contact else None
			)
			if sender_email:
				body["from_email"] = sender_email
			if pickup_contact.get("phone"):
				body["from_telephone"] = pickup_contact.phone
			if delivery_contact and delivery_contact.get("email_id"):
				body["email"] = delivery_contact.email_id
			if delivery_contact and delivery_contact.get("phone"):
				body["telephone"] = delivery_contact.phone
			return body

		# Sözleşme. Bir taşıyıcı için birden çok etkin sözleşme varsa SendCloud
		# hangisinin kullanılacağını söylemeden etiket kesmiyor ve hatayı
		# `contract` alanı üzerinden veriyor. Sıra: gönderide elle seçilmiş
		# sözleşme, sonra teklifin geldiği sözleşme.
		raw_contract = (
			frappe.db.get_value("Shipment", shipment, "custom_sendcloud_contract_id")
			or service_info.get("contract_id")
		)
		contract_id = None
		if raw_contract:
			try:
				contract_id = int(raw_contract)
			except (TypeError, ValueError):
				frappe.log_error(
					title="SendCloud return: contract id not a number",
					message=f"Shipment {shipment}, contract {raw_contract!r}",
				)

		# --- 1. aşama: koliler etiketsiz açılıyor ve yönleri doğrulanıyor ----
		#
		# Hepsi önce açılıyor, etiket sonra alınıyor. Ters kurulmuş bir iade,
		# bizim paramızla müşteriye geri postalanan bir kolidir ve kimse
		# kapısına gelene kadar öğrenmez. İki kolide bunu koli koli yapsaydık,
		# ikinci koli reddedildiğinde birincinin etiketi çoktan satın alınmış
		# olurdu.
		created_list = []
		for i, box in enumerate(boxes, start=1):
			body = _body(box, i)
			context = _("Return product {0} ({1}), {2} kg, from {3} to {4}, contract {5}.").format(
				service_info.get("service_name") or "",
				service_info.get("service_id"),
				body["weight"],
				body["from_country"] or "?",
				body["country"] or "?",
				contract_id or _("account default"),
			)
			created = self._post_parcel({"parcel": body}, context=context)
			created_list.append(created)

			arrives = ((created.get("country") or {}).get("iso_2") or "").upper()
			leaves = (created.get("from_country") or "").upper()
			wrong = None
			if arrives and arrives != (delivery_address.country_code or "").upper():
				wrong = _("arriving in {0}, not {1}").format(
					arrives, (delivery_address.country_code or "").upper()
				)
			elif leaves and leaves != (pickup_address.country_code or "").upper():
				wrong = _("leaving from {0}, not {1}").format(
					leaves, (pickup_address.country_code or "").upper()
				)
			if wrong:
				ids = ", ".join(str(c.get("id")) for c in created_list if c.get("id"))
				frappe.throw(
					_("SendCloud built the return {0}. No label was bought; parcel(s) {1} can be cancelled in SendCloud.").format(
						wrong, ids
					),
					title=_("Return built the wrong way round"),
				)

		# --- 2. aşama: etiketler alınıyor -----------------------------------
		results = []
		for index, created in enumerate(created_list, start=1):
			parcel_id = created.get("id")
			try:
				labelled = self._put_parcel({"parcel": {"id": parcel_id, "request_label": True}})
			except Exception:
				# Önceki koliler için etiket alınmışsa onlar duruyor. Hangileri
				# olduğu söylenmezse depo elinde kaç etiket olduğunu bilemez.
				bought = ", ".join(r["awb_number"] for r in results if r.get("awb_number"))
				frappe.throw(
					_("Label for parcel {0} of {1} failed. Labels already bought: {2}. Parcel {3} is open in SendCloud and can be cancelled.").format(
						index, len(created_list), bought or _("none"), parcel_id
					),
					title=_("Return label incomplete"),
				)
			results.append(
				{
					"shipment_id": str(parcel_id),
					"awb_number": labelled.get("tracking_number") or created.get("tracking_number") or "",
					"tracking_url": labelled.get("tracking_url") or created.get("tracking_url") or "",
				}
			)

		# Giden taraftaki çok kolili birleştirmenin aynısı: `Shipment` tek bir
		# takip numarası alanı taşıyor, koliler virgülle yan yana yazılıyor.
		return {
			"service_provider": SENDCLOUD_PROVIDER,
			"carrier": service_info.get("carrier"),
			"carrier_service": service_info.get("service_name"),
			"shipment_id": ", ".join(r["shipment_id"] for r in results if r.get("shipment_id")),
			"awb_number": ", ".join(r["awb_number"] for r in results if r.get("awb_number")),
			"tracking_url": ", ".join(r["tracking_url"] for r in results if r.get("tracking_url")),
			"shipment_amount": flt(service_info.get("total_price")) * len(results),
		}

	def _post_parcel(self, payload, context=None):
		response = requests.post(
			PARCELS_URL, json=payload, auth=(self.api_key, self.api_secret), timeout=60
		)
		return self._parcel_or_throw(response, context, payload)

	def _put_parcel(self, payload):
		response = requests.put(
			PARCELS_URL, json=payload, auth=(self.api_key, self.api_secret), timeout=60
		)
		return self._parcel_or_throw(response)

	def _parcel_or_throw(self, response, context=None, payload=None):
		"""The parcel, or a stop that says what was refused.

		The bare SendCloud message ("shipment: Invalid shipment.id") named neither
		the product nor the parcel, and every refusal had to be rebuilt by hand in
		the console (SHIPMENT-01248, 2026-10-23). `context` says what was asked
		for; the request goes to the Error Log without the customer's e-mail and
		phone.
		"""
		try:
			data = response.json()
		except ValueError:
			frappe.throw(_("SendCloud returned {0}: {1}").format(response.status_code, response.text[:300]))

		if response.status_code >= 400 or data.get("error"):
			message = (data.get("error") or {}).get("message") or response.text[:300]
			if not context:
				frappe.throw(_("SendCloud: {0}").format(message), title=_("Return label failed"))
			kayit = dict((payload or {}).get("parcel") or {})
			for alan in ("from_email", "from_telephone", "email", "telephone"):
				kayit.pop(alan, None)
			frappe.log_error(
				title="SendCloud return label refused",
				message=f"{context}\n\n{message}\n\n{json.dumps(kayit, indent=1, default=str)}",
			)
			text = _("SendCloud: {0}").format(message) + "<br><br>" + context
			if "shipment.id" in message:
				text += "<br><br>" + _(
					"SendCloud does not sell this return product for this parcel. Choose another one, or a product marked \"Regular shipment\" further down the list."
				)
			frappe.throw(text, title=_("Return label failed"))

		return data.get("parcel") or {}

	def recipient_problem(self, parcel_ids, delivery_address):
		"""None when every parcel is addressed to `delivery_address`, else what SendCloud holds instead.

		Read back from SendCloud's own record of the parcel: a return booked as an
		ordinary shipment must arrive at us. A parcel that cannot be read is not
		counted as a problem; the check must not invent one.
		"""
		want_country = (delivery_address.get("country_code") or "").upper()
		want_zip = re.sub(r"\s+", "", delivery_address.get("pincode") or "").upper()
		for parcel_id in str(parcel_ids or "").split(","):
			parcel_id = parcel_id.strip()
			if not parcel_id:
				continue
			try:
				response = requests.get(
					f"{PARCELS_URL}/{parcel_id}", auth=(self.api_key, self.api_secret), timeout=30
				)
				parcel = (response.json() or {}).get("parcel") or {}
			except Exception:  # noqa: BLE001, S112 - okunamayan koli sorun sayılmaz
				continue
			country = ((parcel.get("country") or {}).get("iso_2") or "").upper()
			postcode = re.sub(r"\s+", "", parcel.get("postal_code") or "").upper()
			if (country and want_country and country != want_country) or (
				postcode and want_zip and postcode != want_zip
			):
				return _("parcel {0} is addressed to {1} {2}, not to {3} {4}").format(
					parcel_id, postcode, country, want_zip, want_country
				)
		return None

	def get_tracking_history(self, tracking_number):
		"""Full status ladder for a tracking number, or None.

		Returns {"expected": date, "statuses": [{"at", "parent_status", "message"}]}.
		"""
		if not tracking_number or not self.api_key:
			return None
		try:
			response = requests.get(
				f"{TRACKING_URL}/{tracking_number}",
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json"},
				timeout=30,
			)
			if not response.ok:
				return None
			data = response.json()
		except Exception:
			return None

		statuses = []
		for s in data.get("statuses") or []:
			statuses.append({
				"at": (s.get("carrier_update_timestamp") or "")[:19],
				"parent_status": s.get("parent_status") or "",
				"message": s.get("carrier_message") or "",
			})
		return {
			"expected": data.get("expected_delivery_date"),
			"is_return": data.get("is_return"),
			"statuses": statuses,
		}

	def get_label(self, shipment_id):
		# Retrieve shipment label from SendCloud
		shipment_id_list = shipment_id.split(", ")
		label_urls = []

		for ship_id in shipment_id_list:
			try:
				response = requests.get(
					f"{LABELS_URL}/{ship_id}",
					auth=(self.api_key, self.api_secret),
					headers={"Accept": "application/json"},
				)
				response.raise_for_status()
				data = response.json()
				label_url = data.get("label", {}).get("label_printer")
				if label_url:
					label_urls.append(label_url)
				else:
					frappe.msgprint(
						msg=_(
							"Please make sure Shipment (ID: {0}), exists and is a complete Shipment on SendCloud."
						).format(ship_id),
						title=_("Label Not Found"),
					)
			except Exception:
				show_error_alert("printing SendCloud Label")

		return label_urls

	def download_label(self, label_url: str):
		"""Download label from SendCloud."""
		try:
			resp = requests.get(label_url, auth=(self.api_key, self.api_secret))
			resp.raise_for_status()
			return resp.content
		except HTTPError:
			frappe.msgprint(
				_("An error occurred while downloading label from SendCloud"), indicator="orange", alert=True
			)

	def get_tracking_data(self, shipment_id):
		# return SendCloud tracking data (combined + per-parcel details)
		shipment_id_list = shipment_id.split(", ")
		awb_number, tracking_status, tracking_urls = [], [], []
		parcels = []
		delivered_times = []
		missing_parcel_ids = []
		forbidden_parcel_ids = []

		for ship_id in shipment_id_list:
			try:
				response = requests.get(
					f"{PARCELS_URL}/{ship_id}",
					auth=(self.api_key, self.api_secret),
					headers={"Accept": "application/json"},
				)
				# Parcel SendCloud'dan silinmişse (ör. carrier tarafından) 404 döner;
				# beklenen bir durum: loglama, ama "silinmiş" olarak raporla.
				if response.status_code == 404:
					missing_parcel_ids.append(ship_id)
					continue
				# 403 = kimlik doğrulandı ama erişim reddedildi (token değişmiş ya da
				# parcel başka bir alt hesapta). "Silinmiş" DEĞİL — bu döngüde sessizce
				# atla; bir sonraki denemede erişim gelirse normal güncellenir.
				if response.status_code == 403:
					forbidden_parcel_ids.append(ship_id)
					continue
				response.raise_for_status()
				tracking_data = response.json()
			except Exception:
				show_error_alert("updating SendCloud Shipment")
				continue

			parcel_data = tracking_data.get("parcel", {})

			tracking_url = parcel_data.get("tracking_url")
			if tracking_url:
				tracking_urls.append(tracking_url)

			tracking_number = parcel_data.get("tracking_number")
			if tracking_number:
				awb_number.append(tracking_number)

			status_message = (parcel_data.get("status") or {}).get("message")
			if status_message:
				tracking_status.append(status_message)

			# Parçadaki ürün SKU'ları
			skus = [it.get("sku") for it in (parcel_data.get("parcel_items") or []) if it.get("sku")]

			# Teslim zamanı: parça Delivered ise son güncelleme zamanı (date_updated).
			# SendCloud gün-önce formatı verdiği için ISO'ya normalize et (aksi halde
			# gün<=12 teslimlerde tarih AY-GÜN olarak yanlış okunuyor).
			delivered_at = None
			if status_message == "Delivered":
				delivered_at = parse_sendcloud_datetime(parcel_data.get("date_updated"))
				if delivered_at:
					delivered_times.append(delivered_at)

			parcels.append(
				{
					"parcel_id": str(parcel_data.get("id") or ship_id),
					"sku": ", ".join(skus),
					"carrier": (parcel_data.get("carrier") or {}).get("name")
					or (parcel_data.get("carrier") or {}).get("code"),
					"tracking_number": tracking_number or "",
					"tracking_url": tracking_url or "",
					"status": status_message or "",
					"delivered_at": delivered_at,
				}
			)

		# Shipment geneli: tüm CANLI parçalar Delivered ise teslim zamanı = en geç
		# parça zamanı.
		#
		# Ölü parçalar hesaba katılmaz. Etiketi taşıyıcıya hiç bildirilememiş bir
		# parça ("Announcement failed") asla Delivered olmayacak; sayılırsa müşteri
		# paketini almış olsa bile gönderi sonsuza kadar "In Progress" kalır — ve
		# hiçbir yerde hata görünmez, çünkü teknik olarak hâlâ bir parça teslim
		# edilmemiştir. Genelde yeniden oluşturulmuş bir etiketin ölü ilk denemesi
		# olur ve işi asıl taşıyan ikinci parçadır.
		live_parcels = [p for p in parcels if not _is_dead_parcel(p["status"])]
		all_delivered = bool(live_parcels) and all(p["status"] == "Delivered" for p in live_parcels)
		shipment_delivered_at = max(delivered_times) if (all_delivered and delivered_times) else None

		return {
			"awb_number": ", ".join(awb_number),
			"tracking_status": ", ".join(tracking_status),
			"tracking_status_info": ", ".join(tracking_status),
			"tracking_url": ", ".join(tracking_urls),
			"parcels": parcels,
			"delivered_at": shipment_delivered_at,
			# Bulunamayan (silinmiş) parça id'leri. Hiç parça kalmadıysa etiket
			# tamamen silinmiş demektir; çağıran taraf Shipment'ı işaretleyebilir.
			"missing_parcel_ids": missing_parcel_ids,
			"all_parcels_missing": bool(missing_parcel_ids) and not parcels,
			# 403 vb. yüzünden hiçbir parça okunamadıysa: çağıran taraf mevcut
			# awb/durumu boş değerlerle EZMESİN, bu döngüyü atlasın.
			"forbidden_parcel_ids": forbidden_parcel_ids,
			"no_data": not parcels and not missing_parcel_ids,
		}

	def total_parcel_price(self, parcel_price, parcels: list[dict]):
		count = 0
		for parcel in parcels:
			count += parcel.get("count")
		return flt(parcel_price) * count

	def _contract_property(self, properties, contract_id):
		"""Put the chosen contract into a ship_with `properties` dict.

		The key is `contract_id`, not `contract`. SendCloud v3 drops properties it
		does not recognise without raising, so the wrong key produced a label on
		the carrier default contract and nothing anywhere said so — the only
		visible trace was a tracking number with the wrong prefix.

		Returns the id actually sent (or None), for the response check below.
		"""
		if not contract_id:
			return None
		try:
			contract_id = int(contract_id)
		except (TypeError, ValueError):
			pass
		properties["contract_id"] = contract_id
		return contract_id

	def _used_contract(self, requested, parcels_data):
		"""The contract SendCloud actually shipped on; warns if it is not `requested`.

		Which contract carried the parcel decides where a compensation claim is
		filed (own contract → carrier, broker → SendCloud), so a swap has to
		surface at label time rather than weeks later when the claim is rejected.

		Falls back to `requested` when the response carries no contract, so the
		caller never records a guess as fact.
		"""
		used = None
		for parcel in parcels_data or []:
			value = parcel.get("contract")
			if isinstance(value, dict):
				value = value.get("id")
			if value is None:
				continue
			used = value
			if requested and str(value) != str(requested):
				frappe.msgprint(
					_("SendCloud used contract {0} instead of the selected {1} for parcel {2}.").format(
						frappe.bold(value), frappe.bold(requested), parcel.get("tracking_number") or parcel.get("id")
					),
					indicator="orange",
					alert=True,
				)
		return used or requested

	def _contract_index(self):
		"""{contract_id: {name, type}} — cached; the contract list is small and stable.

		The rate response does not always carry the contract type, and a label
		response carries only the id, so both are looked up here.
		"""
		if getattr(self, "_contract_cache", None) is None:
			self._contract_cache = {}
			for c in self.get_contracts():
				if c.get("id"):
					self._contract_cache[c["id"]] = {"name": c.get("name"), "type": c.get("type")}
		return self._contract_cache

	def _contract_types(self):
		"""{contract_id: type}."""
		types = {}
		for cid, info in self._contract_index().items():
			types[cid] = info.get("type")
		return types

	def contract_fields(self, contract_id):
		"""Shipment fields recording which contract carried the parcels.

		Written on every label, not only on a manual pick: once the account
		default is a broker contract the field would otherwise stay empty and
		claim routing would have nothing to go on.
		"""
		if not contract_id:
			return {}
		try:
			key = int(contract_id)
		except (TypeError, ValueError):
			key = contract_id
		info = self._contract_index().get(key) or {}
		label = info.get("name") or str(contract_id)
		if info.get("type"):
			label = f"{label} — {info['type']}"
		return {
			"custom_sendcloud_contract": label,
			"custom_sendcloud_contract_id": str(contract_id),
		}

	def get_service_dict(self, service, parcels: list[dict]):
		"""Returns a dictionary with service info."""
		available_service = frappe._dict()
		available_service.service_provider = "SendCloud"
		available_service.carrier = (service.get("carrier") or {}).get("name")
		available_service.carrier_code = (service.get("carrier") or {}).get("code")
		available_service.service_name = (service.get("product") or {}).get("name")
		available_service.service_id = service.get("code")
		available_service.multicollo = (service.get("functionalities") or {}).get("multicollo", False)

		# Sözleşme (panel'deki "Enabled contract" karşılığı)
		contract = service.get("contract") or {}
		available_service.contract_id = contract.get("id")
		# Teklif yanıtı SendCloud'un kendi sözleşmeleri için isim döndürmüyor, bu
		# yüzden ham değer kullanılırsa sütun boş kalır ve hangi sözleşmeyle fiyat
		# verildiği görünmez. Sözleşme listesindeki adı kullan — orada bizim kendi
		# verdiğimiz isim de var.
		indexed = self._contract_index().get(contract.get("id")) or {}
		available_service.contract_name = indexed.get("name") or contract.get("name")
		# direct = kendi sözleşmemiz, taşıyıcı bize fatura keser ve tazminat talebi
		# ona açılır. broker = SendCloud'un sözleşmesi, fatura da talep de SendCloud'a.
		# Aynı taşıyıcı iki türlü de gönderilebildiği için taşıyıcı adına bakmak yetmez.
		available_service.contract_type = contract.get("type") or self._contract_types().get(
			contract.get("id")
		)

		quotes = service.get("quotes", [])
		if quotes:
			price_data = (quotes[0].get("price") or {}).get("total") or {}
			available_service.total_price = self.total_parcel_price(
				float(price_data.get("value", 0)), parcels
			)
			available_service.currency = price_data.get("currency")
		else:
			# Bazı taşıyıcılar (örn. kendi sözleşmenizle FedEx) API'den fiyat (quote)
			# döndürmez. Bu seçeneklerle de gönderi yapılabildiği için listede
			# tutuyoruz; fiyat alanı boş gösterilir.
			available_service.total_price = None
			available_service.currency = None

		return available_service

	def get_carrier(self, carrier_name, post_or_get=None):
		# make 'sendcloud' => 'SendCloud' while displaying rates
		# reverse the same while creating shipment
		if carrier_name in ("sendcloud", "SendCloud"):
			return "SendCloud" if post_or_get == "get" else "sendcloud"
		else:
			return carrier_name.upper() if post_or_get == "get" else carrier_name.lower()

	def _own_contract_labels(self):
		"""{contract_id: {own_label, is_preferred}} — SendCloud ayarlarındaki isimler."""
		if getattr(self, "_own_label_cache", None) is None:
			self._own_label_cache = {}
			settings = frappe.get_cached_doc("SendCloud", "SendCloud")
			for row in settings.get("contract_options") or []:
				if row.contract_id:
					self._own_label_cache[str(row.contract_id)] = {
						"own_label": (row.own_label or "").strip(),
						"is_preferred": bool(row.is_preferred),
					}
		return self._own_label_cache

	def get_contracts(self, carrier_code=None, apply_own_labels=True):
		"""Hesaptaki aktif kontratları döndür (panel'deki 'Enabled contract' listesi).

		Returns: [{id, name, carrier_code, carrier_name, is_default, type, state,
		is_preferred}]

		`apply_own_labels=False` yalnız senkron içindir — kendi isimlerimizi
		SendCloud'dan gelmiş gibi geri yazmamak için.
		"""
		if not self.enabled or not self.api_key or not self.api_secret:
			return []
		try:
			response = requests.get(
				CONTRACTS_URL, auth=(self.api_key, self.api_secret), headers={"Accept": "application/json"}
			)
			response.raise_for_status()
			data = response.json().get("data", [])
		except Exception:
			show_error_alert("fetching SendCloud contracts")
			return []

		contracts = []
		for c in data:
			carrier = c.get("carrier") or {}
			if carrier_code and carrier.get("code") != carrier_code:
				continue

			# Okunur etiket. SendCloud kendi sözleşmeleri için `name` döndürmüyor;
			# panel "DPD — Sendcloud rates" diye gösteriyor. Aynı dili kullanıyoruz,
			# yoksa listede "DPD broker (104790)" yazıyor ve panelde seçtiği
			# sözleşmeyi arayan kullanıcı onu tanıyamıyor.
			# Id kalıyor: bir taşıyıcının birden fazla broker sözleşmesi olabiliyor
			# (DPD'de üç tane) ve isimsiz geldikleri için etiketleri birbirinin aynı
			# olurdu. Hangisiyle gönderildiği tazminat talebini belirlediğinden
			# ayırt edilebilir olmaları şart.
			ctype = c.get("type") or "contract"
			carrier_label = carrier.get("name") or ""
			own = self._own_contract_labels().get(str(c.get("id"))) or {}

			if apply_own_labels and own.get("own_label"):
				# Kendi ismini verdiyse yalnız o kullanılır. SendCloud'un ürettiği
				# ad ("DPD — Sendcloud rates") zaten bir isim değil, tarif; ikisi
				# yan yana yazılınca aynı şey iki kez okunuyor.
				name = f"{own['own_label']} ({c.get('id')})"
			elif c.get("name"):
				name = f"{c['name']} ({c.get('id')})"
			elif ctype == "broker":
				name = f"{carrier_label} — Sendcloud rates ({c.get('id')})"
			elif ctype == "direct":
				name = f"{carrier_label} — own contract ({c.get('id')})"
			else:
				name = f"{carrier_label} {ctype} ({c.get('id')})"

			state = c.get("state")
			if state and state != "active":
				name = f"{name} [{state}]"

			contracts.append(
				{
					"id": c.get("id"),
					"name": name,
					"carrier_code": carrier.get("code"),
					"carrier_name": carrier.get("name"),
					"is_default": c.get("is_default_per_carrier"),
					"type": ctype,
					"state": state,
					"is_preferred": bool(own.get("is_preferred")) if apply_own_labels else False,
				}
			)
		return contracts

	def get_contract_options(self, carrier_code=None):
		"""Contracts formatted for a picker: the ones you marked first, default noted."""
		rows = []
		for c in self.get_contracts(carrier_code=carrier_code):
			label = c["name"]
			if c.get("is_default"):
				label += " " + _("(account default)")
			rows.append(
				{
					"id": c["id"],
					"label": ("★ " + label) if c.get("is_preferred") else label,
					"type": c.get("type"),
					"carrier": c.get("carrier_name"),
					"state": c.get("state"),
					"is_preferred": c.get("is_preferred"),
				}
			)
		# Önce işaretlediklerin; sonra broker olanlar — teklif listesinde hiç
		# görünmeyen ve bu yüzden elle seçilmesi gereken sözleşmeler bunlar.
		rows.sort(
			key=lambda r: (
				not r.get("is_preferred"),
				r.get("type") != "broker",
				str(r.get("carrier") or ""),
			)
		)
		return rows

	def get_preferred_codes(self):
		"""SendCloud Settings'teki favori (yıldızlı) shipping option kodları."""
		settings = frappe.get_single("SendCloud")
		return {
			row.shipping_option_code
			for row in (settings.get("preferred_shipping_options") or [])
			if row.shipping_option_code
		}

	def get_preferred_contracts(self):
		"""{shipping_option_code: {contract_id, contract_label}} for starred options.

		A starred option that remembers its contract can be shipped straight from
		the rate list. Without it the rate list would keep offering only the
		account default and the contract would have to be picked by hand every
		time — which is what made a broker contract impractical to use.
		"""
		settings = frappe.get_single("SendCloud")
		out = {}
		for row in settings.get("preferred_shipping_options") or []:
			if row.shipping_option_code and row.get("contract_id"):
				out[row.shipping_option_code] = {
					"contract_id": row.get("contract_id"),
					"contract_label": row.get("contract_label") or "",
				}
		return out

	def only_show_preferred(self):
		"""Sadece favori seçenekler gösterilsin mi?"""
		return bool(frappe.db.get_single_value("SendCloud", "only_show_preferred"))

	def get_brand_id(self):
		"""SendCloud Settings'ten brand_id al"""
		try:
			settings = frappe.get_single("SendCloud")
			brand_id = settings.get("brand_id")
			if brand_id:
				return int(brand_id)
		except Exception:
			pass
		return None

	def find_order_by_number(self, order_number):
		"""SendCloud incoming order'ı order_number (ERPNext po_no) ile bul.

		Pazaryeri entegrasyonlarından (Amazon/Bol/Shopify) gelen siparişleri arar.
		Bulursa order dict döner, yoksa None.
		"""
		if not self.enabled or not self.api_key or not self.api_secret:
			return None
		try:
			response = requests.get(
				ORDERS_URL,
				params={"order_number": order_number},
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json"},
			)
			response.raise_for_status()
			data = response.json().get("data", [])
		except Exception:
			show_error_alert("finding SendCloud order")
			return None

		exact = self._exact_matches(data, order_number)
		if exact:
			return exact[0]
		return data[0] if data else None

	def find_orders_by_number(self, order_number):
		"""Aynı numaraya sahip TÜM siparişleri döndür.

		Bir sipariş ebat/ağırlık nedeniyle birkaç gönderiye bölündüğünde SendCloud'da
		aynı numarayla birden çok sipariş kaydı oluşuyor. Bu bir veri hatası değil,
		çalışma biçimi — dolayısıyla "ilkini al" yanlış cevap verir ve uyarı vermek de
		her sevkiyatta gürültü olur. Hangisinin sevk edileceğini soran taraf seçer.
		"""
		if not self.enabled or not self.api_key or not self.api_secret:
			return []
		try:
			response = requests.get(
				ORDERS_URL,
				params={"order_number": order_number},
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json"},
			)
			response.raise_for_status()
			data = response.json().get("data", [])
		except Exception:
			show_error_alert("finding SendCloud orders")
			return []
		return self._exact_matches(data, order_number) or data

	def _exact_matches(self, data, order_number):
		out = []
		for order in data or []:
			if str(order.get("order_number")) == str(order_number):
				out.append(order)
		return out

	def describe_order(self, order):
		"""Seçim listesinde gösterilecek özet: kimlik, durum, ürünler."""
		details = order.get("order_details") or {}
		integration = details.get("integration") or {}
		lines = []
		for it in (details.get("order_items") or order.get("order_items") or []):
			name = it.get("name") or it.get("description") or it.get("sku") or ""
			qty = it.get("quantity") or it.get("qty") or 1
			if name:
				lines.append(f"{qty}x {name}")
		return {
			"order_id": order.get("order_id") or order.get("id"),
			"status": (order.get("status") or {}).get("message")
			if isinstance(order.get("status"), dict)
			else order.get("status"),
			"integration": integration.get("name") or integration.get("id"),
			"items": ", ".join(lines)[:160],
		}

	def find_parcel_by_order_number(self, order_number):
		"""order_number ile eşleşen, İPTAL EDİLMEMİŞ en güncel parcel'ı (label) bul.

		Label SendCloud'da (panel/pazaryeri) oluşturulur; ERPNext bununla tracking
		bilgisini çeker. Aynı order için birden çok parcel olabilir (iptaller dahil);
		Cancelled olmayan en güncel (en büyük id) olanı seçeriz.
		"""
		if not self.enabled or not self.api_key or not self.api_secret:
			return None
		try:
			response = requests.get(
				PARCELS_URL,
				params={"order_number": order_number},
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json"},
			)
			response.raise_for_status()
			parcels = response.json().get("parcels", [])
		except Exception:
			show_error_alert("finding SendCloud parcel by order number")
			return None

		if not parcels:
			return None
		active = [p for p in parcels if (p.get("status") or {}).get("message") != "Cancelled"]
		pool = active or parcels
		return max(pool, key=lambda p: p.get("id") or 0)

	def find_parcels_by_order_number(self, order_number):
		"""order_number ile eşleşen, İPTAL EDİLMEMİŞ TÜM parcel'ları (label) döndür.

		Bir gönderi SendCloud'da boyut/ağırlık nedeniyle birden çok pakete (label)
		bölünebilir; hepsi aynı order_number'a bağlıdır. Tek label yerine hepsini
		döndürürüz ki ERPNext bütün parçaların tracking'ini çeksin.
		Sonuç id'ye göre artan sıralı. Hiç aktif yoksa (tümü Cancelled) boş liste.
		"""
		if not self.enabled or not self.api_key or not self.api_secret:
			return []
		try:
			response = requests.get(
				PARCELS_URL,
				params={"order_number": order_number},
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json"},
			)
			response.raise_for_status()
			parcels = response.json().get("parcels", [])
		except Exception:
			show_error_alert("finding SendCloud parcels by order number")
			return []

		active = [p for p in parcels if (p.get("status") or {}).get("message") != "Cancelled"]
		return sorted(active, key=lambda p: p.get("id") or 0)

	def get_order_integration_id(self, order):
		"""Order dict'inden integration id'yi güvenli biçimde çıkar."""
		integration = (order.get("order_details") or {}).get("integration") or {}
		integration_id = integration.get("id") or order.get("integration_id")
		return integration_id

	def update_order_measurements(self, order_id, weight=None, dimensions=None):
		"""Order'ın ağırlık/ölçü bilgilerini ERPNext değerleriyle güncelle (PATCH).

		Ship an Order (create-label) çağrısı parça ağırlığı/ölçüsünü desteklemediği
		için, label oluşturmadan ÖNCE order bu bilgilerle güncellenir.
		"""
		measurement = {}
		if weight:
			measurement["weight"] = {"value": flt(weight, WEIGHT_DECIMALS), "unit": "kg"}
		# NOT: SendCloud order measurement'ı "dimension" (TEKİL) anahtarı bekliyor
		# (order_items[].measurement.dimension ile aynı yapı), "dimensions" değil.
		if dimensions and any(flt(dimensions.get(k)) for k in ("length", "width", "height")):
			measurement["dimension"] = {
				"length": flt(dimensions.get("length") or 0),
				"width": flt(dimensions.get("width") or 0),
				"height": flt(dimensions.get("height") or 0),
				"unit": "cm",
			}
		if not measurement:
			return True

		payload = {"shipping_details": {"measurement": measurement}}
		try:
			response = requests.patch(
				f"{ORDERS_URL}/{order_id}",
				json=payload,
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json", "Content-Type": "application/json"},
			)
			if response.status_code >= 400:
				frappe.log_error(
					message=f"PATCH {ORDERS_URL}/{order_id}\n{json.dumps(payload)}\n\n{response.text}",
					title="SendCloud Order Update Error",
				)
				return False
			return True
		except Exception:
			show_error_alert("updating SendCloud order measurements")
			return False

	def update_order_details(self, order_id, order, item_weights=None, notes=None):
		"""Order'ın order_details'ını güncelle: notes (Delivery notes) + order_items
		birim ağırlıkları (Unit weight).

		- notes: SendCloud'daki "Delivery notes" alanı = order_details.notes (string).
		- item_weights: {sku: birim_ağırlık_kg}. Her order_item'ın measurement.weight'i
		  ERPNext birim ağırlığıyla güncellenir (SKU=item_code ile eşleşir).

		Measurement (parcel weight/dimension) PATCH'inden AYRI tutulur ki kanıtlanmış
		o akış bu deneysel alanlardan etkilenmesin.
		"""
		order_details = {}
		if notes is not None:
			order_details["notes"] = notes

		if item_weights:
			existing_items = (order.get("order_details") or {}).get("order_items") or []
			new_items, changed = [], False
			for it in existing_items:
				it = dict(it)
				unit_w = item_weights.get(it.get("sku"))
				if unit_w:
					meas = dict(it.get("measurement") or {})
					meas["weight"] = {"value": flt(unit_w, WEIGHT_DECIMALS), "unit": "kg"}
					it["measurement"] = meas
					changed = True
				new_items.append(it)
			if changed:
				order_details["order_items"] = new_items

		if not order_details:
			return True

		payload = {"order_details": order_details}
		try:
			response = requests.patch(
				f"{ORDERS_URL}/{order_id}",
				json=payload,
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json", "Content-Type": "application/json"},
			)
			if response.status_code >= 400:
				frappe.log_error(
					message=f"PATCH {ORDERS_URL}/{order_id}\n{json.dumps(payload, default=str)}\n\n{response.text}",
					title="SendCloud Order Details Update Error",
				)
				return False
			return True
		except Exception:
			show_error_alert("updating SendCloud order details")
			return False

	def ship_order(
		self,
		order,
		shipping_option_code=None,
		contract_id=None,
		weight=None,
		dimensions=None,
		item_weights=None,
		notes=None,
	):
		"""Mevcut bir SendCloud order'ı ERPNext bilgileriyle sevk et (label oluştur).

		Akış: (1) order ağırlık/ölçüsünü güncelle, (2) create-label-sync ile label
		oluştur (Shipping method = shipping_option_code, Enabled contract = contract_id).
		Pazaryeri (Amazon/Bol/Shopify) bağı korunur; teslim feedback'i SendCloud'dan akar.

		Returns: shipment_info dict (label_file base64 dahil) ya da None.
		"""
		if not self.enabled or not self.api_key or not self.api_secret:
			return None

		order_id = order.get("id")
		order_number = order.get("order_number")
		integration_id = self.get_order_integration_id(order)
		if not integration_id:
			frappe.throw(_("Could not determine the SendCloud integration for this order."))

		# 1) Parcel weight/dimension (shipping_details.measurement) — kanıtlanmış akış
		self.update_order_measurements(order_id, weight=weight, dimensions=dimensions)
		# 1b) Delivery notes + Unit weight (order_details) — ayrı/best-effort PATCH
		self.update_order_details(order_id, order, item_weights=item_weights, notes=notes)

		# 2) Label oluştur (create-label-sync)
		# NOT: ship_with, Shipments API ile aynı yapıda olmalı: {type, properties}.
		# contract, properties içinde "contract_id" anahtarıyla (integer) gönderilir.
		# Bu endpoint top-level "label" kabul etmiyor (varsayılan PDF döner).
		#
		# Sipariş referansı `order_id` — belgeye göre "an external order ID assigned
		# by the shop system", yani pazaryerinin kimliği (Shopify'da
		# "gid://shopify/Order/..."). SendCloud'un kendi `id`'si BURAYA GİRMEZ:
		# denendi, 404 döndü.
		reference = order.get("order_id")
		if not reference:
			frappe.throw(
				_("The SendCloud order has no external order id, so the label cannot be requested for it.")
			)

		payload = {
			"integration_id": int(integration_id),
			"order": {"order_id": str(reference)},
		}
		if shipping_option_code:
			properties = {"shipping_option_code": shipping_option_code}
			contract_id = self._contract_property(properties, contract_id)
			payload["ship_with"] = {"type": "shipping_option_code", "properties": properties}
		brand_id = self.get_brand_id()
		if brand_id:
			payload["brand_id"] = brand_id

		try:
			response = requests.post(
				CREATE_LABEL_SYNC_URL,
				json=payload,
				auth=(self.api_key, self.api_secret),
				headers={"Accept": "application/json", "Content-Type": "application/json"},
			)
			response_data = response.json()
		except Exception:
			show_error_alert("shipping SendCloud order")
			return None

		# Sipariş SendCloud'da birkaç gönderiye bölünmüşse ("1 of 2", "2 of 2"),
		# parçaların hepsi aynı order_number'ı VE aynı harici order_id'yi taşıyor.
		# Ship an Order yalnız bu ikisiyle seçim yapabiliyor, dolayısıyla tek bir
		# parçayı hedeflemenin yolu yok — kodla çözülebilecek bir şey değil.
		# Kullanıcı bunu "multiple_orders_found" diye görmemeli; ne yapacağını
		# görmeli.
		if "multiple_orders_found" in json.dumps(response_data, default=str):
			frappe.throw(
				_(
					"Order {0} is split into several shipments in SendCloud, and its parts all "
					"carry the same order number and order id — the Ship an Order API cannot "
					"pick one of them.<br><br>"
					"Either print the labels in SendCloud and press <b>Sync SendCloud Label</b>, "
					"or build them here with <b>Fetch Shipping Rates</b>."
				).format(frappe.bold(order.get("order_number") or reference)),
				title=_("Split order"),
			)

		if response.status_code >= 400 or (isinstance(response_data, dict) and response_data.get("errors")):
			frappe.log_error(
				message=f"POST {CREATE_LABEL_SYNC_URL}\n{json.dumps(payload)}\n\n"
				+ json.dumps(response_data, indent=2, default=str),
				title="SendCloud Ship an Order Error",
			)
			errors = response_data.get("errors") if isinstance(response_data, dict) else None
			if errors:
				parts = []
				for e in errors:
					if isinstance(e, dict):
						pointer = (e.get("source") or {}).get("pointer", "")
						parts.append(f"{pointer + ': ' if pointer else ''}{e.get('detail', e)}")
					else:
						parts.append(str(e))
				msg = "; ".join(parts)
			else:
				msg = json.dumps(response_data, default=str)[:500]
			frappe.throw(_("SendCloud Ship an Order failed: {0}").format(msg))

		# Yanıt çeşitli biçimlerde gelebilir: {"data": {...}}, {"data": [ {...} ]},
		# ya da JSON:API {"data": [{"attributes": {...}}]}. Hepsini normalize et.
		data = response_data.get("data") if isinstance(response_data, dict) else response_data
		if data is None:
			data = response_data
		if isinstance(data, list):
			data = data[0] if data else {}
		if not isinstance(data, dict):
			data = {}
		if isinstance(data.get("attributes"), dict):
			data = data["attributes"]

		parcel = data.get("parcel")
		if not isinstance(parcel, dict):
			parcel = data
		parcel_id = parcel.get("parcel_id") or parcel.get("id")
		label = parcel.get("label") or data.get("label") or {}
		used_contract = self._used_contract(contract_id, [parcel])

		# Hiç parcel_id bulunamazsa yanıtı logla ki yapıyı görebilelim
		if not parcel_id:
			frappe.log_error(
				message=json.dumps(response_data, indent=2, default=str),
				title="SendCloud Ship an Order - unparsed response",
			)

		# Gerçek carrier'ı belirle: yanıttaki carrier > option kodu öneki > "SendCloud".
		# (Ship an Order yanıtı genelde carrier döndürmüyor; o yüzden koddan türetiyoruz.)
		carrier = parcel.get("carrier") or {}
		carrier_name = (
			carrier.get("name")
			or carrier_display_from_code(shipping_option_code)
			or carrier.get("code")
			or "SendCloud"
		)
		return {
			"service_provider": "SendCloud",
			"shipment_id": str(parcel_id) if parcel_id else "",
			"awb_number": parcel.get("tracking_number") or "",
			"tracking_url": parcel.get("tracking_url") or "",
			"carrier": carrier_name,
			"carrier_service": (parcel.get("shipment") or {}).get("name") or shipping_option_code or "",
			"label_file": label.get("file"),
			"label_mime_type": label.get("mime_type"),
			"contract_id": used_contract,
		}

	def get_parcel(self, parcel, shipment, index, shipment_items_data=None, parcel_item_map=None):
		"""Parcel verilerini SendCloud API formatında hazırla.

		`index`, Shipment Parcel tablosundaki koli sıra numarasıdır (1-based) ve
		`parcel_item_map`'teki 'Parcel No' ile eşleşir.
		"""
		parcel_data = {
			"dimensions": {
				"length": parcel.get("length", 0),
				"width": parcel.get("width", 0),
				"height": parcel.get("height", 0),
				"unit": "cm",
			},
			"weight": {"value": flt(parcel.get("weight", 0), WEIGHT_DECIMALS), "unit": "kg"},
			"order_number": f"{shipment}-{index}",
		}

		# 1) Koli-bazlı eşleştirme aktifse: her koliye SADECE kendi ürün/adetleri
		if parcel_item_map:
			if index in parcel_item_map and shipment_items_data:
				item_info = shipment_items_data.get("item_info") or {}
				currency = shipment_items_data.get("currency", "EUR")
				parcel_items, label_notes = self.build_parcel_items_from_map(
					parcel_item_map[index], item_info, currency
				)
				if parcel_items:
					parcel_data["parcel_items"] = parcel_items
					if label_notes:
						parcel_data["label_notes"] = label_notes
			# Elle girilen koli değeri (Value of Goods) varsa SendCloud'a onu beyan et
			self._apply_parcel_value(parcel_data, parcel, shipment)
			# Eşleştirme modunda haritada olmayan koli ürünsüz kalır
			return parcel_data

		# 2) Eşleştirme yoksa: eski davranış (tüm ürünler her koliye)
		if shipment_items_data and shipment_items_data.get("parcel_items"):
			# Kopya alınıyor: aynı liste bütün kolilere veriliyor ve aşağıdaki
			# değer ölçeklemesi onu yerinde değiştiriyor. Kopyalanmazsa ilk
			# kolinin ölçeklemesi diğerlerine de sızar.
			import copy

			parcel_data["parcel_items"] = copy.deepcopy(shipment_items_data["parcel_items"])

			# Label notes (SKU bilgileri)
			if shipment_items_data.get("label_notes"):
				parcel_data["label_notes"] = shipment_items_data["label_notes"]

			# Bu dalda eskiden HİÇ çağrılmıyordu: eşleştirme tablosu boş olan
			# gönderilerde elle girilen değer sessizce yok sayılıyordu.
			self._apply_parcel_value(parcel_data, parcel, shipment)

		return parcel_data

	def _apply_parcel_value(self, parcel_data, parcel, shipment=None):
		"""Kolinin SendCloud'a beyan edilen toplam değerini elle girilen değere eşitle.

		Sıra:

		1. **Koli satırındaki `custom_value_of_goods`.** En özel bilgi; hangi
		   kolinin ne kadar değer taşıdığını yazan kişi orada yazmış.
		2. **Gönderi başlığındaki `value_of_goods`.** Koli başına eşit
		   bölünüyor.
		3. Hiçbiri yoksa kalem fiyatları olduğu gibi gidiyor.

		İkinci basamak eksikti ve kullanıcı başlıktaki alanı doldurduğunda değer
		sessizce yok sayılıyordu; SendCloud'a stok maliyeti gidiyordu.

		Koli içinde dağıtım **oranlı**: kalem fiyatları hedefe göre ölçekleniyor,
		böylece pahalı ürün pahalı kalıyor. Hepsi sıfırsa adete bölünüyor.
		"""
		target = flt(parcel.get("custom_value_of_goods"), CURRENCY_DECIMALS)
		if target <= 0 and shipment:
			target = self._header_value_share(shipment)
		items = parcel_data.get("parcel_items") or []
		if target <= 0 or not items:
			return
		# Fiyatlar BİRİM başına; SendCloud'un gördüğü toplam = Σ(birim_fiyat × adet).
		current = sum(
			flt(it.get("price", {}).get("value", 0)) * (int(it.get("quantity") or 1)) for it in items
		)
		if abs(current - target) < 0.005:
			return
		if current > 0:
			factor = target / current
			for it in items:
				it["price"]["value"] = flt(it["price"]["value"] * factor, CURRENCY_DECIMALS)
		else:
			# Tüm fiyatlar 0 → hedefi adete göre birim başına dağıt.
			total_qty = sum(int(it.get("quantity") or 0) for it in items) or len(items)
			per_unit = flt(target / total_qty, CURRENCY_DECIMALS)
			for it in items:
				it["price"]["value"] = per_unit

	def _header_value_share(self, shipment):
		"""Gönderi başlığındaki `value_of_goods`'un bir koliye düşen payı.

		Koli başına **eşit** bölünüyor. Başlıktaki değer bütün gönderi için
		girilmiş tek bir sayı ve hangi kolinin ne kadarını taşıdığını söylemiyor;
		oranlı bölmek için gereken bilgi orada yok. Eşit bölmek toplamı doğru
		tutuyor, ki gümrük beyanında önemli olan da toplam.

		**Koli satırlarından biri kendi değerini yazmışsa başlık hiç
		kullanılmıyor.** İkisini karıştırmak, aynı değeri iki kez beyan etmeye
		yol açardı.
		"""
		try:
			doc = frappe.get_cached_doc("Shipment", shipment) if isinstance(shipment, str) else shipment
		except frappe.DoesNotExistError:
			return 0

		satirlar = doc.get("shipment_parcel") or []
		for row in satirlar:
			if flt(row.get("custom_value_of_goods")) > 0:
				return 0

		toplam = flt(doc.get("value_of_goods"), CURRENCY_DECIMALS)
		if toplam <= 0:
			return 0

		koli = 0
		for row in satirlar:
			koli += max(1, cint(row.get("count") or 1))
		if koli <= 0:
			koli = 1

		return flt(toplam / koli, CURRENCY_DECIMALS)

	def get_parcel_item_map(self, shipment_doc):
		"""custom_parcel_items child tablosundan koli -> {item_code: qty} haritası çıkar.

		Returns: {parcel_no(int): {item_code: qty}}. Tablo boşsa boş dict döner
		ve eski (tüm ürünler her koliye) davranışı devreye girer.
		"""
		parcel_item_map = {}
		for row in shipment_doc.get("custom_parcel_items") or []:
			if not row.get("item_code") or not row.get("parcel_no"):
				continue
			qty = flt(row.qty)
			if qty <= 0:
				continue
			parcel_no = int(row.parcel_no)
			parcel_item_map.setdefault(parcel_no, {})
			parcel_item_map[parcel_no][row.item_code] = (
				parcel_item_map[parcel_no].get(row.item_code, 0) + qty
			)
		return parcel_item_map

	def build_parcel_items_from_map(self, items_qty: dict, item_info: dict, currency="EUR"):
		"""Bir koli için {item_code: qty} -> (SendCloud parcel_items, label_notes).

		Birim fiyat/ağırlık DN'den türetilen `item_info`'dan alınır ve atanan
		adetle çarpılır; DN'de yoksa Item master'dan fallback yapılır.
		"""
		parcel_items = []
		label_notes = []

		for item_code, qty in items_qty.items():
			info = item_info.get(item_code) or self.get_item_info_fallback(item_code, currency)
			qty_int = int(qty)

			unit_weight = flt(info.get("unit_weight", 0))
			item = {
				"description": (info.get("description") or item_code)[:200],
				"quantity": qty_int,
				"price": {
					# Ağırlıkla aynı: SendCloud value'yu da quantity ile çarpar, bu yüzden
					# BİRİM fiyat gönder (satır toplamı değil).
					"value": flt(info.get("unit_price", 0), CURRENCY_DECIMALS),
					"currency": info.get("currency") or currency,
				},
				"weight": {
					# SendCloud koli içeriğini weight × quantity ile hesaplar; bu yüzden
					# BİRİM ağırlık gönder (satır toplamı DEĞİL), yoksa qty ile çift sayılır.
					"value": flt(unit_weight, WEIGHT_DECIMALS) if unit_weight > 0 else 0.1,
					"unit": "kg",
				},
				"sku": item_code[:50],
			}
			if info.get("hs_code"):
				item["hs_code"] = info["hs_code"][:20]
			if info.get("origin_country"):
				item["origin_country"] = info["origin_country"]
			parcel_items.append(item)

			# Label notes: SKU[adet], max 50 karakter
			note = f"{item_code}[{qty_int}]"
			if len(note) > 50:
				note = f"{item_code[:45]}[{qty_int}]"
			label_notes.append(note)

		return parcel_items, label_notes

	def get_item_info_fallback(self, item_code, currency="EUR"):
		"""DN'de bulunamayan ürün için Item master'dan birim bilgi al."""
		info = {"description": item_code, "unit_price": 0, "unit_weight": 0, "currency": currency}
		try:
			item_doc = frappe.get_cached_doc("Item", item_code)
			info["description"] = item_doc.item_name or item_code
			info["unit_price"] = flt(item_doc.get("standard_rate") or 0)
			info["unit_weight"] = flt(item_doc.get("weight_per_unit") or 0)
			if item_doc.customs_tariff_number:
				info["hs_code"] = item_doc.customs_tariff_number
			if item_doc.country_of_origin:
				country_code = frappe.db.get_value("Country", item_doc.country_of_origin, "code")
				if country_code:
					info["origin_country"] = country_code.upper()
		except Exception:
			pass
		return info

	def _items_from_parcel_table(self, shipment_doc, shipment_name):
		"""İrsaliyesiz gönderiler için kalem bilgisi: `custom_parcel_items`.

		Fiyat ve ağırlık o tabloda yok, ürün kartından alınıyor. Fiyat için
		`valuation_rate` kullanılıyor, satış fiyatı değil: bu yol satış olmayan
		hareketler için var (LVB'ye stok transferi, iade gönderisi) ve oradaki
		değer maliyet değeridir. Satış fiyatı yazmak, gümrük beyanına olmayan
		bir satışı yazmak olurdu.

		Tablo da boşsa `None` dönüyor ve gönderi kalemsiz gidiyor; eskisi gibi.
		Kalem bilgisi zorunlu değil, ama elde varken göndermemek için sebep yok.
		"""
		satirlar = shipment_doc.get("custom_parcel_items") or []
		if not satirlar:
			return None

		items_dict = {}
		sku_qty = {}
		total_value = 0
		currency = frappe.db.get_value("Company", shipment_doc.get("delivery_company")
		                               or shipment_doc.get("pickup_company"), "default_currency") or "EUR"

		for row in satirlar:
			if not row.item_code:
				continue
			adet = int(flt(row.qty) or 0)
			if adet <= 0:
				continue

			sku = row.item_code
			if sku in items_dict:
				items_dict[sku]["quantity"] += adet
				sku_qty[sku] = sku_qty.get(sku, 0) + adet
				total_value += items_dict[sku]["price"]["value"] * adet
				continue

			item_doc = frappe.get_cached_doc("Item", sku)
			birim_agirlik = flt(item_doc.weight_per_unit or 0)
			birim_fiyat = flt(item_doc.valuation_rate or 0)
			if not birim_fiyat:
				# Ürün kartında değer yoksa depo bakiyesinden ortalama alınıyor.
				# Gümrük beyanında sıfır değer, gönderinin durdurulma sebebi.
				bakiye = frappe.db.sql(
					"""SELECT SUM(stock_value) / NULLIF(SUM(actual_qty), 0)
					   FROM `tabBin` WHERE item_code = %s AND actual_qty > 0""",
					(sku,),
				)
				birim_fiyat = flt(bakiye[0][0]) if bakiye and bakiye[0][0] else 0

			items_dict[sku] = {
				"description": (row.item_name or item_doc.item_name or sku)[:200],
				"quantity": adet,
				"price": {"value": flt(birim_fiyat, CURRENCY_DECIMALS), "currency": currency},
				"weight": {
					"value": flt(birim_agirlik, WEIGHT_DECIMALS) if birim_agirlik > 0 else 0.1,
					"unit": "kg",
				},
				"sku": sku[:50],
			}
			if item_doc.customs_tariff_number:
				items_dict[sku]["hs_code"] = item_doc.customs_tariff_number[:20]
			if item_doc.country_of_origin:
				kod = frappe.db.get_value("Country", item_doc.country_of_origin, "code")
				if kod:
					items_dict[sku]["origin_country"] = kod.upper()

			sku_qty[sku] = adet
			total_value += birim_fiyat * adet

		if not items_dict:
			return None

		notlar = []
		for sku, adet in sku_qty.items():
			notlar.append(f"{sku}[{adet}]")

		item_info = {}
		for sku, kalem in items_dict.items():
			item_info[sku] = {
				"unit_price": kalem["price"]["value"],
				"unit_weight": kalem["weight"]["value"],
				"description": kalem["description"],
				"hs_code": kalem.get("hs_code"),
				"origin_country": kalem.get("origin_country"),
			}

		return {
			"parcel_items": list(items_dict.values()),
			"order_number": shipment_name,
			"label_notes": notlar,
			"total_value": flt(total_value, CURRENCY_DECIMALS),
			"item_info": item_info,
			"currency": currency,
		}

	def get_shipment_items(self, shipment):
		"""
		Shipment'a bağlı Delivery Note'lardan item bilgilerini al.
		SendCloud API formatında parcel_items listesi döndürür.

		`shipment` parametresi Shipment adı (str) ya da doc olabilir.

		Returns:
			dict: {
				"parcel_items": [...],          # tüm ürünler (eşleştirme yoksa fallback)
				"order_number": "PO veya SO numarası",
				"label_notes": ["SKU[qty]", ...],
				"total_value": toplam değer,
				"item_info": {item_code: {unit_price, unit_weight, ...}},  # koli eşleştirmesi için
				"currency": "EUR"
			}
		"""
		items_dict = {}  # SKU bazlı birleştirme için
		sku_qty_dict = {}  # Label notes için SKU -> toplam adet
		order_number = None
		total_value = 0
		default_currency = "EUR"
		shipment_name = shipment if isinstance(shipment, str) else shipment.name

		try:
			shipment_doc = frappe.get_doc("Shipment", shipment) if isinstance(shipment, str) else shipment

			# Shipment'a bağlı Delivery Note'ları kontrol et
			delivery_notes = shipment_doc.get("shipment_delivery_note", [])

			if not delivery_notes:
				# İrsaliye yok. Eskiden burada `None` dönülüyordu ve gönderiye
				# **hiç kalem bilgisi gitmiyordu**, gönderinin kendi kalem
				# tablosu (`custom_parcel_items`) dolu olsa bile: `get_parcel`
				# o tabloyu yalnız bu veri doluysa okuyor.
				#
				# Her gönderinin bir irsaliyesi olmuyor. Bol'un LVB deposuna
				# yapılan stok transferi bir `Stock Entry`, satış değil; iade
				# gönderisi de irsaliyesiz kuruluyor. İkisinde de kalem bilgisi
				# elde var, sadece başka bir yerde.
				return self._items_from_parcel_table(shipment_doc, shipment_name)

			seen_dns = set()
			for dn_row in delivery_notes:
				# Aynı DN birden fazla listelense bile bir kez işle (adet katlanmasın)
				if not dn_row.delivery_note or dn_row.delivery_note in seen_dns:
					continue
				seen_dns.add(dn_row.delivery_note)

				delivery_note = frappe.get_doc("Delivery Note", dn_row.delivery_note)
				default_currency = delivery_note.currency or "EUR"
				
				# Sales Order'dan PO numarasını al
				if not order_number:
					for item in delivery_note.items:
						if item.against_sales_order:
							so = frappe.get_doc("Sales Order", item.against_sales_order)
							# Öncelik: Customer's Purchase Order (po_no), yoksa Sales Order adı
							if so.po_no:
								order_number = so.po_no
							else:
								order_number = so.name
							break
					# Hiçbir satır siparişe bağlı değil (ürün irsaliyede değiştirildi):
					# irsaliyenin kendi numarası.
					if not order_number and (delivery_note.get("po_no") or "").strip():
						order_number = delivery_note.po_no.strip()

				for item in delivery_note.items:
					if not item.item_code:
						continue
						
					item_doc = frappe.get_cached_doc("Item", item.item_code)
					sku = item.item_code

					# Aynı SKU'ları birleştir
					if sku in items_dict:
						# Aynı SKU: yalnızca adeti topla. Birim fiyat/ağırlık sabit kalır
						# (SendCloud value ve weight'i quantity ile çarpıyor).
						items_dict[sku]["quantity"] += int(item.qty)
						sku_qty_dict[sku] += int(item.qty)
					else:
						# BİRİM ağırlık (SendCloud weight × quantity yaptığından satır toplamı
						# DEĞİL). DN satırının weight_per_unit'i, yoksa total/qty, yoksa Item.
						per_unit_weight = flt(item.weight_per_unit or 0)
						if not per_unit_weight and item.qty:
							per_unit_weight = flt(item.total_weight or 0) / flt(item.qty)
						if not per_unit_weight:
							per_unit_weight = flt(item_doc.weight_per_unit or 0)

						# BİRİM fiyat (satır toplamı değil — SendCloud value × quantity yapar).
						per_unit_price = flt(item.rate or 0)
						if not per_unit_price and item.qty:
							per_unit_price = flt(item.amount or 0) / flt(item.qty)

						items_dict[sku] = {
							"description": (item.item_name or item.item_code or "Product")[:200],
							"quantity": int(item.qty),
							"price": {
								"value": flt(per_unit_price, CURRENCY_DECIMALS),
								"currency": default_currency
							},
							"weight": {
								"value": flt(per_unit_weight, WEIGHT_DECIMALS) if per_unit_weight > 0 else 0.1,
								"unit": "kg"
							},
							"sku": sku[:50]
						}
						
						# HS Code ve Origin Country
						if item_doc.customs_tariff_number:
							items_dict[sku]["hs_code"] = item_doc.customs_tariff_number[:20]
						if item_doc.country_of_origin:
							country_code = frappe.db.get_value("Country", item_doc.country_of_origin, "code")
							if country_code:
								items_dict[sku]["origin_country"] = country_code.upper()
						
						sku_qty_dict[sku] = int(item.qty)
					
					total_value += item.amount

			if not items_dict:
				return None

			# Label notes oluştur - SKU[toplam adet] formatında
			label_notes = []
			for sku, qty in sku_qty_dict.items():
				note = f"{sku}[{qty}]"
				# Max 50 karakter limiti
				if len(note) > 50:
					note = f"{sku[:45]}[{qty}]"
				label_notes.append(note)

			# item_info: koli-bazlı eşleştirme için birim fiyat/ağırlık türet
			item_info = {}
			for code, data in items_dict.items():
				dn_qty = data["quantity"] or 1
				item_info[code] = {
					"description": data["description"],
					# data.price ve data.weight artık BİRİM başına (satır toplamı değil) -> bölme yok.
					"unit_price": flt(data["price"]["value"]),
					"unit_weight": flt(data["weight"]["value"]),
					"currency": default_currency,
					"hs_code": data.get("hs_code"),
					"origin_country": data.get("origin_country"),
					"dn_qty": data["quantity"],
				}

			return {
				"parcel_items": list(items_dict.values()),
				"order_number": order_number,
				"label_notes": label_notes if label_notes else None,
				"total_value": total_value,
				"item_info": item_info,
				"currency": default_currency,
			}

		except Exception as e:
			frappe.log_error(
				message=f"Error getting shipment items for {shipment_name}: {str(e)}",
				title="SendCloud - Get Shipment Items Error"
			)
			return None

	def extract_house_number(self, address):
		pattern = r"\b\d+[/-]?\w*(?:-\d+\w*)?\b"
		match = re.search(pattern, address)
		if match:
			house_number = match.group(0)
			cleaned_address = re.sub(pattern, "", address).strip()
			return house_number, cleaned_address
		else:
			return None, None

	def sender_company(self, shipment, pickup_address, name):
		"""Gönderenin şirket satırı.

		Kendi depomuzdan ya da tedarikçiden çıkan gönderide adres başlığı firmanın
		adı; cadde adı gibi görünüyorsa gönderinin şirketi. Müşteriden alınan
		gönderide (iade) başlık müşterinin kaydıdır, firma adı değil: alıcı
		tarafındaki kural uygulanıyor. SHIPMENT-01248'in etiketinde gönderen
		"Duaa Kanjo Duaa Kanjo-ORD-20260908-BC450A" diye basılmıştı (2026-10-23).
		"""
		pickup_type = frappe.db.get_value("Shipment", shipment, "pickup_from_type") if shipment else None
		if pickup_type == "Customer":
			return self.get_company_name(pickup_address, name)
		title = pickup_address.get("address_title")
		if title and not any(word in title.lower() for word in STREET_WORDS):
			return title
		return sender_company_name(shipment)

	def get_company_name(self, address, person):
		"""
		Etiketin şirket satırı: yalnız bir şirketin kendi adresinde, yoksa boş.

		- Adres bir şahıs müşteriye bağlıysa boş. Bir son müşterinin adresi hem
		  bayiye hem şahıs kaydına bağlı olabiliyor; şahıs bağı adresin kimin
		  olduğunu söylüyor.
		- Yalnız şirket müşterisine bağlıysa şirketin adı, ama yalnız adres
		  başlığında o ad geçiyorsa. Bayinin son müşteri adresleri yalnız bayiye
		  bağlı ve başlıkları "Ad Soyad-ORD-..." (Portal); eskiden başlık olduğu
		  gibi şirket adı yapılıyor, bayi siparişlerinin etiketinde alıcının
		  şirketi diye "Duaa Kanjo-ORD-20260908-BC450A" yazıyordu.
		"""
		try:
			title = (address.get("address_title") or "").strip()
			customers = []
			if address.get("name"):
				customers = frappe.get_all(
					"Dynamic Link",
					filters={"link_doctype": "Customer", "parenttype": "Address", "parent": address.get("name")},
					pluck="link_name",
				)
			if not customers and title and frappe.db.exists("Customer", title):
				customers = [title]

			companies = []
			for customer in customers:
				row = frappe.db.get_value("Customer", customer, ["customer_type", "customer_name"], as_dict=True)
				if not row:
					continue
				if row.customer_type != "Company":
					return ""
				companies.append(row.customer_name or customer)

			person = (person or "").strip().lower()
			for company in companies:
				if company.lower() in title.lower() and company.lower() != person:
					return company
			return ""

		except Exception as e:
			frappe.log_error(
				message=f"Error determining company name: {str(e)}",
				title="SendCloud - Get Company Name Error"
			)
			# Hata durumunda güvenli tarafta kal, boş döndür
			return ""

@frappe.whitelist()
def get_sendcloud_contracts(carrier_code=None):
	"""Contract list for the Shipment picker.

	SendCloud only offers each carrier default contract through the rate
	endpoint, so a broker contract has to be chosen by hand.
	"""
	return SendCloudUtils().get_contract_options(carrier_code=carrier_code)
