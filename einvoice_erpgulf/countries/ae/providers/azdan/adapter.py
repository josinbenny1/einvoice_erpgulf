"""AZDAN - UAE Accredited Service Provider (Peppol access point).

Base URL: https://peppol-dev.azdanapps.com  (test, tester account from AZDAN)
          https://peppol.azdanapps.com      (production)
Docs:     <base url>/portal/api-docs  (Tenant Console > Developers)

AZDAN takes the PINT-AE UBL document itself inside a small JSON envelope
(inputType "xml"), validates it, sends it to the buyer over Peppol and
reports the Tax Data Document (TDD) to the FTA.

Provider Settings for this adapter:
  Auth Type       api_key
  API Key         a key from Tenant Console > Developers > API keys
  Participant ID  the company's Peppol ID, 0235:<10-digit TIN>
  TRN             Sandbox / Pre-Production only: the VAT TRN of AZDAN's test
                  company, sent in place of the Company's Tax ID. Production
                  always sends the Company's Tax ID.
  Environment     Production sends "environment": "production"; anything
                  else sends "test"
  Base URL        optional; defaults to the address of that environment
  Webhook Secret  the signing secret of the webhook (see below)

Webhooks: AZDAN has no API to create one. Create it in Tenant Console >
Developers > Webhooks with the Webhook URL shown on Provider Settings, then
paste its signing secret into Webhook Secret. Without a webhook the 5-minute
status sync still follows outgoing invoices; incoming invoices need it.
"""

import hashlib
import hmac
import json
import time

import frappe
import requests
from frappe import _
from frappe.utils import now_datetime
from frappe.utils.file_manager import save_file
from lxml import etree

from einvoice_erpgulf.core.base import BaseAdapter

PROVIDER = "AZDAN Business Analytics FZCO"
PRODUCTION_URL = "https://peppol.azdanapps.com"
TEST_URL = "https://peppol-dev.azdanapps.com"
API = "/api/v1/integrations/peppol"
TIMEOUT = 60
# Gateway errors (AZDAN's side, usually over in seconds) are tried again.
RETRY_STATUSES = (502, 503, 504)
RETRY_WAITS_SEC = (2, 5)  # before the 2nd and the 3rd try

# AZDAN transaction status -> our custom_reporting_status.
# "delivered" is the buyer's side only; the FTA side is the TDD, read apart
# (see get_status_from_document_status). "reported_to_fta" is what AZDAN uses
# when nothing goes to a buyer (the predefined 0235:99000000xx endpoints).
STATUS_MAP = {
	"queued": "pending",
	"sending": "pending",
	"delivered": "delivered",
	"reported_to_fta": "reported",
	"failed": "failed",
}
# TODO confirm on the test environment: tdd.status "sent" is taken to mean the
# TDD reached the FTA's access point. The tdd.reported webhook (outcome
# accepted / rejected) is the FTA's own answer and overrides it.
TDD_REPORTED = ("sent", "delivered", "accepted", "reported")

RECEIVED_EVENTS = ("document.received", "ap.inbound.received")
WEBHOOK_TOLERANCE_SEC = 300

NS = {
	"cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
	"cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
}


def _json_or_text(r):
	try:
		return r.json()
	except Exception:
		return r.text


def _answer(r):
	"""The body of a send / validate answer. A 5xx without AZDAN's own error
	JSON (a gateway page) becomes one clear, logged message."""
	body = _json_or_text(r)
	if r.status_code >= 500 and not (isinstance(body, dict) and isinstance(body.get("error"), dict)):
		message = (
			"AZDAN is temporarily unavailable (HTTP {0} after {1} tries). Nothing is wrong with "
			"the document; try again in a few minutes."
		).format(r.status_code, len(RETRY_WAITS_SEC) + 1)
		frappe.log_error(f"{message}\n\n{r.request.method} {r.url}\n\n{str(body)[:1000]}", "AZDAN Unavailable")
		body = {"error": {"code": "AZDAN_UNAVAILABLE", "message": message}}
	return body


def _parse_xml(xml):
	if isinstance(xml, str):
		xml = xml.encode("utf-8")
	return etree.fromstring(xml, etree.XMLParser(resolve_entities=False, no_network=True))


def _secret_of(settings):
	try:
		value = settings.get_password("webhook_secret", raise_exception=False)
	except Exception:
		value = None
	return value or settings.get("webhook_secret")


def _error_text(body):
	"""AZDAN's error JSON as one readable line: code, message and the first
	few rules / fields that failed."""
	if not isinstance(body, dict) or not isinstance(body.get("error"), dict):
		return str(body)[:300]
	err = body["error"]
	parts = [f"{err.get('code') or ''}: {err.get('message') or ''}".strip(": ")]
	if err.get("retryAfterSeconds"):
		parts.append(f"retry in {err['retryAfterSeconds']} s")
	details = err.get("details") if isinstance(err.get("details"), list) else []
	for row in (details + (err.get("issues") or []))[:5]:
		if not isinstance(row, dict):
			continue
		where = row.get("xpath") or "/".join(str(p) for p in row.get("path") or [])
		parts.append(" ".join(x for x in (row.get("code"), row.get("message"), where and f"[{where}]") if x))
	return " | ".join(p for p in parts if p)


class AzdanAdapter(BaseAdapter):
	AUTO_FETCH_DOCUMENTS_ON_SUBMIT = False  # 202: delivery continues in the background
	# "delivered" is not final here: the status sync goes on until the TDD is reported.
	FINAL_REPORTING_STATUSES = ("reported", "rejected", "failed")

	# ---------------------------------------------------------- auth
	def _environment(self):
		env = (self.settings.get("custom_environment") or "").strip().lower()
		return "production" if env == "production" else "test"

	def get_base_url(self):
		url = super().get_base_url()
		return url or (PRODUCTION_URL if self._environment() == "production" else TEST_URL)

	def get_auth_headers(self, extra=None):
		key = (self.settings.get_password("api_key", raise_exception=False) or "").strip()
		if not key:
			frappe.throw(_("Enter the AZDAN API Key on E-Invoice Provider Settings (Auth Type api_key)."))
		headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
		headers.update(extra or {})
		return headers

	def _request(self, method, path, **kwargs):
		# A file download may answer 302 to a private link on another host;
		# requests follows it and drops the Authorization header there.
		# A send is safe to repeat: its Idempotency-Key makes AZDAN return the
		# first transaction instead of sending twice.
		url = f"{self.get_base_url()}{API}{path}"
		headers = self.get_auth_headers(kwargs.pop("headers", None))
		for wait in (*RETRY_WAITS_SEC, None):
			try:
				r = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
			except requests.ConnectionError:
				if wait is None:
					raise
				r = None
			if wait is None or (r is not None and r.status_code not in RETRY_STATUSES):
				return r
			time.sleep(wait)

	def verify_auth(self):
		"""GET /key: what the key is and may do. Nothing is sent."""
		ok, message, body = False, "", None
		try:
			r = self._request("GET", "/key")
			body = _json_or_text(r)
			if not r.ok:
				message = f"AZDAN refused the API key ({r.status_code}): {_error_text(body)}"
			else:
				key = body.get("key") or {}
				permissions = body.get("permissions") or {}
				credits = body.get("credits") or {}
				participant = (self.settings.participant_id or "").strip()
				if permissions.get("available") is False:
					message = "API key OK, but its access profile is not available on this account."
				elif (body.get("appliesTo") or {}).get("archived"):
					message = "API key OK, but its workspace is archived: it reads and sends nothing."
				elif credits.get("sending") == "stopped" and self._environment() == "production":
					# A test document uses no credits, so this only stops production.
					message = "API key OK, but sending is stopped: the account has no documents left."
				elif ":" not in participant:
					message = (
						"API key OK, but Participant ID (Peppol) is empty. Enter the sender's Peppol ID, "
						"0235:<10-digit TIN>. On the test environment that is the AZDAN test company of "
						"your tester account, not your own TIN."
					)
				else:
					ok = True
					message = "API key {0} OK ({1}, {2}). Sender {3}.".format(
						key.get("prefix") or "",
						self._environment(),
						", ".join(permissions.get("operations") or []) or permissions.get("name") or "no operations listed",
						participant,
					)
					if credits.get("documentsLeft") is not None:
						message += f" Documents left: {credits['documentsLeft']}."
		except Exception as e:
			frappe.log_error(frappe.get_traceback(), "AZDAN Verify Error")
			message = str(e)

		self.settings.db_set("last_test_status", "Passed" if ok else "Failed")
		self.settings.db_set("last_test_on", now_datetime())
		return {"status": "success" if ok else "error", "message": message, "response": body}

	# ---------------------------------------------------------- send
	def _pint_ae(self, doc):
		"""The PINT-AE document. The builder is the one written for A-Cube
		(same country, same rules); it calls nothing on A-Cube's API.
		TODO move build_pint_ae to the UAE profile and call it from both."""
		from einvoice_erpgulf.countries.ae.providers.acube.adapter import ACubeAdapter

		xml = ACubeAdapter(self.settings, self.profile).build_pint_ae(doc)
		return self._apply_test_trn(xml, doc)

	@staticmethod
	def _our_party_tag(doc):
		"""We are the seller, except on a self-billed Purchase Invoice."""
		return "AccountingCustomerParty" if doc.doctype == "Purchase Invoice" else "AccountingSupplierParty"

	def _apply_test_trn(self, xml, doc):
		"""Sandbox / Pre-Production: our party carries the TRN on Provider
		Settings (AZDAN's test company) in place of the Company's Tax ID. Its
		EndpointID is the Participant ID already (BaseAdapter.build_ubl).
		Production is left as built, with the Company's Tax ID."""
		trn = (self.settings.get("trn") or "").strip()
		if self._environment() == "production" or not trn:
			return xml
		root = _parse_xml(xml)
		party = root.find(f"cac:{self._our_party_tag(doc)}/cac:Party", NS)
		if party is None:
			return xml
		node = party.find("cac:PartyTaxScheme/cbc:CompanyID", NS)
		if node is None:  # the Company has no Tax ID
			scheme = etree.Element("{%s}PartyTaxScheme" % NS["cac"])
			node = etree.SubElement(scheme, "{%s}CompanyID" % NS["cbc"])
			tax_scheme = etree.SubElement(scheme, "{%s}TaxScheme" % NS["cac"])
			etree.SubElement(tax_scheme, "{%s}ID" % NS["cbc"]).text = "VAT"
			legal = party.find("cac:PartyLegalEntity", NS)
			party.insert(party.index(legal), scheme) if legal is not None else party.append(scheme)
		node.text = trn
		return etree.tostring(root, xml_declaration=True, encoding="UTF-8")

	@staticmethod
	def _endpoint(root, party_tag):
		node = root.find(f"cac:{party_tag}/cac:Party/cbc:EndpointID", NS)
		if node is None or not (node.text or "").strip() or not node.get("schemeID"):
			return None
		return f"{node.get('schemeID')}:{node.text.strip()}"

	@staticmethod
	def _document_type(doc):
		if doc.doctype == "Purchase Invoice":  # issued by us, the buyer
			return "selfBillingCreditNote" if doc.get("is_return") else "selfBillingInvoice"
		return "creditNote" if doc.get("is_return") else "invoice"

	def _envelope(self, doc):
		"""(request body, parsed document) for POST /validate and POST /invoices."""
		xml = self._pint_ae(doc)
		root = _parse_xml(xml)
		seller = self._endpoint(root, "AccountingSupplierParty")
		buyer = self._endpoint(root, "AccountingCustomerParty")
		# Self-billing: the buyer (us) is the Peppol sender, the seller the receiver.
		sender, receiver = (buyer, seller) if doc.doctype == "Purchase Invoice" else (seller, buyer)
		if not sender or not receiver:
			frappe.throw(_("{0}: the Peppol ID (EndpointID) of the {1} is missing in the document.").format(
				doc.name, _("sender") if not sender else _("receiver")
			))

		return {
			"inputType": "xml",
			"environment": self._environment(),
			"documentType": self._document_type(doc),
			"senderPeppolId": sender,
			"receiverPeppolId": receiver,
			"xml": xml.decode("utf-8") if isinstance(xml, bytes) else xml,
		}, root

	def submit_invoice(self, doctype, doc, json_data=None):
		body, _root = self._envelope(doc)
		self.save_outgoing_payload(doc, body)

		# One key per document: a repeat after a timeout or 5xx returns the
		# first transaction instead of sending twice.
		r = self._request("POST", "/invoices", json=body, headers={"Idempotency-Key": doc.name[:120]})
		return r.status_code, _answer(r)

	def _local_warnings(self, root, doc):
		"""What AZDAN's validator cannot know is wrong."""
		warnings = []
		party = root.find(f"cac:{self._our_party_tag(doc)}/cac:Party", NS)
		licence = party.find("cac:PartyLegalEntity/cbc:CompanyID", NS) if party is not None else None
		if licence is None or licence.text == party.findtext("cbc:EndpointID", namespaces=NS):
			warnings.append(_("Company {0} has no Trade License Number: the TIN is sent as its trade licence.").format(doc.company))
		elif not licence.get("schemeAgencyName"):
			warnings.append(_("Company {0} has no Legal Registration Authority for its trade licence.").format(doc.company))
		return warnings

	def validate_invoice(self, doctype, doc):
		"""POST /validate: AZDAN checks the document as it would on a send.
		Nothing is sent, stored at AZDAN or attached to the invoice."""
		body, root = self._envelope(doc)
		r = self._request("POST", "/validate", json=body)
		answer = _answer(r)
		valid = r.ok and isinstance(answer, dict) and answer.get("valid") is True
		if valid:
			message = _("{0} is valid for AZDAN ({1}).").format(doc.name, body["environment"])
		else:
			message = _("AZDAN refused {0} ({1}): {2}").format(doc.name, r.status_code, _error_text(answer))
		return {
			"http_status": r.status_code,
			"valid": valid,
			"message": message,
			"sender": body["senderPeppolId"],
			"receiver": body["receiverPeppolId"],
			"local_warnings": self._local_warnings(root, doc),
			"response": answer,
		}

	def parse_submit_response(self, status_code, response_data):
		"""202 with transactionId and status "queued". On 422 AP_CORE_REJECTED a
		failed transaction exists too; its id is kept so the status can be read."""
		body = response_data if isinstance(response_data, dict) else {}
		error = body.get("error") if isinstance(body.get("error"), dict) else {}
		details = error.get("details") if isinstance(error.get("details"), dict) else {}
		document_id = body.get("transactionId") or details.get("transactionId")
		success = status_code in (200, 201, 202) and bool(body.get("transactionId"))
		raw = str(body.get("status") or "").lower()
		return {
			"document_id": document_id,
			"reporting_status": STATUS_MAP.get(raw, "pending") if success else "failed",
			"exchange_status": raw or error.get("code"),
			"success": success,
		}

	# ---------------------------------------------------------- status
	def _document_id(self, doc):
		document_id = doc.get("custom_document_id")
		if not document_id:
			frappe.throw(_("Document ID not found on {0}. Send it to AZDAN first.").format(doc.name))
		return document_id

	def get_document_status(self, doctype, doc):
		"""The transaction and, once delivered, its TDD under "tdd" (404 until
		AZDAN has generated one, which is normal for a short while)."""
		document_id = self._document_id(doc)
		r = self._request("GET", f"/transactions/{document_id}")
		body = _json_or_text(r)
		if r.ok and isinstance(body, dict) and self._raw_status(body) == "delivered":
			t = self._request("GET", f"/transactions/{document_id}/tdd")
			tdd = _json_or_text(t) if t.ok else None
			if isinstance(tdd, dict):
				body["tdd"] = tdd.get("tdd") or tdd
		return {"http_status": r.status_code, "response": body}

	@staticmethod
	def _raw_status(body):
		txn = body.get("transaction") if isinstance(body.get("transaction"), dict) else body
		return str(txn.get("status") or "").lower()

	def get_status_from_document_status(self, body):
		if not isinstance(body, dict) or body.get("error"):
			return None
		raw = self._raw_status(body)
		if raw == "delivered":
			tdd = body.get("tdd") if isinstance(body.get("tdd"), dict) else {}
			if str(tdd.get("status") or "").lower() in TDD_REPORTED:
				return "reported"
		return STATUS_MAP.get(raw)

	# ---------------------------------------------------------- documents
	def _download(self, document_id, kind):
		r = self._request("GET", f"/transactions/{document_id}/files/{kind}", headers={"Accept": "*/*"})
		if not r.ok:
			frappe.throw(_("AZDAN {0} download failed ({1}): {2}").format(kind, r.status_code, _error_text(_json_or_text(r))))
		return r

	def get_document_xml(self, doctype, doc):
		return self._download(self._document_id(doc), "invoice-xml").text

	def get_document_pdf(self, doctype, doc):
		return self._download(self._document_id(doc), "invoice-pdf").content

	# ---------------------------------------------------------- webhooks
	def get_webhook_listener_url(self):
		return frappe.utils.get_url(
			"/api/method/einvoice_erpgulf.countries.ae.providers.azdan.adapter.azdan_webhook_listener"
		)

	def _webhook_help(self):
		return {
			"message": (
				"AZDAN has no API for webhooks. In the AZDAN Tenant Console open Developers > Webhooks, "
				"add the URL below, then paste the webhook's signing secret into Webhook Secret here."
			),
			"webhook_url": self.get_webhook_listener_url(),
			"signing_secret_saved": bool(_secret_of(self.settings)),
		}

	def register_webhook(self):
		return self._webhook_help()

	def get_subscription(self):
		return self._webhook_help()

	def get_participant_details(self):
		"""AZDAN has no participant lookup in its API: participants are managed
		in the Tenant Console. The button shows what the settings row sends as."""
		return {
			"message": "AZDAN has no participant lookup API. Participants are managed in the AZDAN Tenant Console.",
			"participant_id": self.settings.participant_id,
			"environment": self._environment(),
		}

	def get_webhook_deliveries(self):
		return {"message": "AZDAN deliveries are logged by azdan_webhook_listener (E-Invoice Webhook Log)."}

	# ---------------------------------------------------------- incoming
	def fetch_incoming_xml(self, transaction_id):
		return self._download(transaction_id, "invoice-xml").text

	def parse_incoming_invoice(self, invoice_json):
		"""The file we store is {"azdan_transaction_id", "document_type", "ubl_xml"}."""
		xml = (invoice_json or {}).get("ubl_xml") if isinstance(invoice_json, dict) else None
		if not xml:
			return {}

		root = _parse_xml(xml)
		if etree.QName(root).localname not in ("Invoice", "CreditNote"):  # wrapped in an SBD
			for node in root.iter():
				if isinstance(node.tag, str) and etree.QName(node).localname in ("Invoice", "CreditNote"):
					root = node
					break

		def text(node, path):
			found = node.find(path, NS)
			return found.text.strip() if found is not None and found.text else None

		party = root.find("cac:AccountingSupplierParty/cac:Party", NS)
		supplier_name = vat_number = None
		if party is not None:
			supplier_name = (text(party, "cac:PartyLegalEntity/cbc:RegistrationName")
							 or text(party, "cac:PartyName/cbc:Name"))
			vat_number = text(party, "cac:PartyTaxScheme/cbc:CompanyID")

		lines = []
		for line in root.findall("cac:InvoiceLine", NS) + root.findall("cac:CreditNoteLine", NS):
			qty_node = line.find("cbc:InvoicedQuantity", NS)
			if qty_node is None:
				qty_node = line.find("cbc:CreditedQuantity", NS)
			unit = qty_node.get("unitCode") if qty_node is not None else None
			name = text(line, "cac:Item/cbc:Name")
			vat = text(line, "cac:Item/cac:ClassifiedTaxCategory/cbc:Percent")
			category = text(line, "cac:Item/cac:ClassifiedTaxCategory/cbc:ID")
			if not vat and category in ("Z", "E", "O"):  # zero-rated, exempt, out of scope
				vat = "0"
			lines.append({
				"item_code": text(line, "cac:Item/cac:SellersItemIdentification/cbc:ID"),
				"tax_category": category,
				"name": name,
				"description": text(line, "cac:Item/cbc:Description") or name,
				"qty": float(qty_node.text) if qty_node is not None and qty_node.text else 1.0,
				"uom": unit if unit and frappe.db.exists("UOM", unit) else "Nos",
				"rate": float(text(line, "cac:Price/cbc:PriceAmount") or 0),
				"amount": float(text(line, "cbc:LineExtensionAmount") or 0),
				"vat_rate": float(vat) if vat else 5.0,
			})

		return {
			"supplier_name": supplier_name,
			"vat_number": vat_number,
			"posting_date": text(root, "cbc:IssueDate"),
			"due_date": text(root, "cbc:DueDate") or text(root, "cac:PaymentMeans/cbc:PaymentDueDate"),
			"currency": text(root, "cbc:DocumentCurrencyCode") or "AED",
			"document_id": invoice_json.get("azdan_transaction_id") or text(root, "cbc:ID"),
			"invoice_number": text(root, "cbc:ID"),
			"grand_total": float(
				text(root, "cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount")
				or text(root, "cac:LegalMonetaryTotal/cbc:PayableAmount") or 0
			) or None,
			"conversion_rate": None,
			"payment_means_code": text(root, "cac:PaymentMeans/cbc:PaymentMeansCode"),
			"lines": lines,
		}


# ============================================================== webhook
def _settings_for_signature(raw, header):
	"""Name of the enabled AZDAN row whose signing secret made this signature.
	X-Azdan-Signature is "t=<unix seconds>,v1=<hex>": HMAC-SHA256 of
	"<t>.<body as received>". A second v1 is sent for 24 h after a rotation."""
	parts = [p.strip().split("=", 1) for p in (header or "").split(",") if "=" in p]
	t = next((v for k, v in parts if k == "t"), None)
	sent = [v for k, v in parts if k == "v1"]
	if not t or not t.isdigit() or not sent or abs(time.time() - int(t)) > WEBHOOK_TOLERANCE_SEC:
		return None

	signed = t.encode() + b"." + raw
	for name in frappe.get_all("E-Invoice Provider Settings", filters={"provider": PROVIDER, "enabled": 1}, pluck="name"):
		secret = _secret_of(frappe.get_doc("E-Invoice Provider Settings", name))
		if not secret:
			continue
		expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
		if any(hmac.compare_digest(expected, v) for v in sent):
			return name
	return None


def _event_fields(data):
	"""(event, transaction id) from a version 2 delivery (eventType,
	transactionId at the top) or a version 1 one (type, payload)."""
	inner = data.get("data") or data.get("payload") or {}
	if not isinstance(inner, dict):
		inner = {}
	event = data.get("eventType") or data.get("type") or inner.get("event") or ""
	transaction_id = (
		data.get("transactionId")
		or inner.get("platformTransactionId")
		or inner.get("transactionId")
		or data.get("apTransactionId")
	)
	return event, transaction_id


def _event_id(data):
	"""AZDAN's id of this event: the same on every repeat of the delivery."""
	return (frappe.get_request_header("X-Azdan-Event-Id") or data.get("eventId") or "").strip() or None


def _already_handled(event_id):
	"""A delivery of this event is queued or done. A failed one may run again."""
	return bool(frappe.db.exists(
		"E-Invoice Webhook Log", {"event_id": event_id, "processing_status": ["in", ("queued", "processed")]}
	))


def _is_inbound(event_type, data):
	document = data.get("document") if isinstance(data.get("document"), dict) else {}
	return event_type in RECEIVED_EVENTS or str(document.get("direction") or "").lower() == "inbound"


def _mark(log_name, processing_status, error=None):
	"""Write the outcome on the log row. Never raises: the job must not fail
	because its own note could not be written."""
	if not log_name:
		return
	try:
		frappe.db.set_value(
			"E-Invoice Webhook Log", log_name, {"processing_status": processing_status, "error": error},
			update_modified=False,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "AZDAN Webhook Log Error")


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: frappe-semgrep-rules.rules.security.guest-whitelisted-method
def azdan_webhook_listener():
	"""AZDAN calls this when a transaction changes. The signature is checked
	against the Webhook Secret of every enabled AZDAN row; anything else is
	logged and refused. Work is queued so AZDAN gets its 2xx within 10 s.
	AZDAN delivers at least once: a repeat of an event id that is queued or
	done is logged as "duplicate" and not queued again."""
	raw = frappe.request.get_data() or b""
	try:
		data = json.loads(raw) if raw else {}
	except Exception:
		data = {}
	if not isinstance(data, dict):
		data = {}

	settings_name = _settings_for_signature(raw, frappe.get_request_header("X-Azdan-Signature"))
	event, transaction_id = _event_fields(data)
	event_id = _event_id(data)

	if not settings_name:
		processing_status = None
	elif not transaction_id:
		processing_status = "skipped"  # nothing to act on, e.g. "Send test event"
	elif event_id and _already_handled(event_id):
		processing_status = "duplicate"
	else:
		processing_status = "queued"

	log_name = None
	try:
		log_name = frappe.get_doc({
			"doctype": "E-Invoice Webhook Log",
			"webhook_response": raw.decode("utf-8", "replace"),
			"document_id": transaction_id,
			"event_type": event,
			"event_id": event_id,
			"status": "accepted" if settings_name else "rejected: bad signature",
			"processing_status": processing_status,
		}).insert(ignore_permissions=True).name
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	except Exception:
		frappe.log_error(frappe.get_traceback(), "AZDAN Webhook Log Error")

	if not settings_name:
		frappe.local.response.http_status_code = 401
		return {"acknowledged": False}

	if processing_status == "queued":
		_enqueue(settings_name, event, transaction_id, data, log_name)
	return {"acknowledged": True}


def _enqueue(settings_name, event_type, transaction_id, data, log_name, now=False):
	# Not "event=": that is frappe.enqueue's own argument and never reaches the job.
	frappe.enqueue(
		"einvoice_erpgulf.countries.ae.providers.azdan.adapter.process_webhook",
		queue="short",
		now=now,
		settings_name=settings_name,
		event_type=event_type,
		transaction_id=transaction_id,
		data=data,
		log_name=log_name,
	)


def process_webhook(settings_name, event_type, transaction_id, data, log_name=None):
	"""Background job. Every step can run twice without harm. The outcome is
	written on the Webhook Log row (processed / failed and the error).

	The job is queued by a guest request, so it would run as Guest, and Frappe
	refuses Guest a private file whose content is already stored (the same
	document attached twice). The message was verified by its signature before
	it was queued, so the work is done as Administrator."""
	user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		if _is_inbound(event_type, data):
			_import_incoming_document(settings_name, transaction_id, data)
		else:
			_refresh_outgoing(event_type, transaction_id, data)
		_mark(log_name, "processed")
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	except Exception:
		frappe.db.rollback()
		error = frappe.get_traceback()
		frappe.log_error(error, f"AZDAN Webhook Processing Error - {event_type}")
		_mark(log_name, "failed", error[-2000:])
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	finally:
		frappe.set_user(user)  # a reprocess runs inside a user's own request


@frappe.whitelist(methods=["POST"])
def reprocess_webhook_logs(
	provider_settings: str | None = None,
	since: str | None = None,
	inbound_only: int = 0,
	now: int = 0,
	event_type: str | None = None,
	log_name: str | None = None,
	document_id: str | None = None,
):
	"""Queue process_webhook again, from the stored payload, for AZDAN Webhook
	Log rows that were accepted but never processed (processing_status empty,
	queued or failed). One run per event id, and one per event and transaction
	for rows without an event id. Optional filters: event_type, log_name (one
	row), document_id (the AZDAN transaction id), since (a date-time).
	bench --site <site> execute einvoice_erpgulf.countries.ae.providers.azdan.adapter.reprocess_webhook_logs
	  --kwargs "{'event_type': 'document.received', 'now': 1}"
	Returns the counts and the log names that were queued."""
	frappe.only_for("System Manager")
	if not provider_settings:
		rows = frappe.get_all("E-Invoice Provider Settings", filters={"provider": PROVIDER, "enabled": 1}, pluck="name")
		if len(rows) != 1:
			frappe.throw(_("Pass provider_settings: {0} enabled AZDAN rows found.").format(len(rows)))
		provider_settings = rows[0]

	# AZDAN's rows are told apart by their payload ("eventType"), not by the id:
	# an inbound transaction id is a bare UUID, an outbound one starts with txn_.
	filters = {"status": "accepted", "webhook_response": ["like", "%eventType%"]}
	if since:
		filters["creation"] = [">=", since]
	if event_type:
		filters["event_type"] = event_type
	if log_name:
		filters["name"] = log_name
	if document_id:
		filters["document_id"] = document_id
	logs = frappe.get_all(
		"E-Invoice Webhook Log", filters=filters, order_by="creation asc",
		fields=["name", "event_type", "event_id", "document_id", "processing_status", "webhook_response"],
	)
	done = {
		(row.event_id or (row.event_type, row.document_id))
		for row in logs if (row.processing_status or "").lower() == "processed"
	}
	queued, skipped = [], 0
	for row in logs:
		if (row.processing_status or "").lower() in ("processed", "duplicate", "skipped"):
			continue
		try:
			data = json.loads(row.webhook_response or "{}")
		except Exception:
			data = None
		if not isinstance(data, dict) or not data.get("eventType"):
			skipped += 1
			continue
		row_event, transaction_id = _event_fields(data)
		event_id = row.event_id or data.get("eventId")
		key = event_id or (row_event, transaction_id)
		if key in done:  # a repeat of an event that has run, or is about to
			_mark(row.name, "duplicate")
			skipped += 1
			continue
		if not transaction_id or (int(inbound_only) and not _is_inbound(row_event, data)):
			skipped += 1
			continue
		done.add(key)
		frappe.db.set_value(
			"E-Invoice Webhook Log", row.name, {"event_id": event_id, "processing_status": "queued", "error": None},
			update_modified=False,
		)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		_enqueue(provider_settings, row_event, transaction_id, data, row.name, now=bool(int(now)))
		queued.append(row.name)
	return {"queued": len(queued), "skipped": skipped, "logs": queued}


def _refresh_outgoing(event, transaction_id, data):
	"""tdd.reported carries the FTA's answer, which no read operation gives,
	so it is taken from the (signed) message. Every other event only triggers
	a fresh read of the status from AZDAN."""
	from einvoice_erpgulf.core.status_sync import attach_missing_documents, refresh_invoice_status

	tdd = data.get("tdd") if isinstance(data.get("tdd"), dict) else {}
	outcome = str(tdd.get("outcome") or "").lower() if event == "tdd.reported" else ""

	for doctype in ("Sales Invoice", "Purchase Invoice"):
		name = frappe.db.get_value(doctype, {"custom_document_id": transaction_id}, "name")
		if not name:
			continue
		if outcome == "rejected":
			frappe.db.set_value(doctype, name, "custom_reporting_status", "rejected")
		elif outcome == "accepted":
			frappe.db.set_value(doctype, name, "custom_reporting_status", "reported")
			attach_missing_documents(doctype, name)
		else:
			refresh_invoice_status(doctype, name)


def _import_incoming_document(settings_name, transaction_id, data):
	"""One E-Invoice Incoming Invoice per inbound transaction: checked here, and
	its title (the transaction id) is unique in the database as well."""
	if frappe.db.exists("E-Invoice Incoming Invoice", {"document_id": transaction_id}):
		return

	adapter = AzdanAdapter(frappe.get_doc("E-Invoice Provider Settings", settings_name))
	xml = adapter.fetch_incoming_xml(transaction_id)
	document = data.get("document") if isinstance(data.get("document"), dict) else {}

	payload = {"azdan_transaction_id": transaction_id, "document_type": document.get("kind"), "ubl_xml": xml}
	try:
		incoming = frappe.get_doc({
			"doctype": "E-Invoice Incoming Invoice",
			"document_id": transaction_id,
			"status": "Not Submitted",
			"submit_response": json.dumps(data),
		}).insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		return  # another delivery of the same document got there first

	file_doc = save_file(
		fname=f"azdan-incoming-{transaction_id}.json",
		content=json.dumps(payload, indent=2),
		dt="E-Invoice Incoming Invoice",
		dn=incoming.name,
		is_private=1,
	)
	incoming.db_set("incoming_invoice_file", file_doc.file_url)

	# Supplier, invoice number, date and total from the XML (the webhook has
	# none of them), then link a Purchase Invoice already entered for it.
	try:
		from einvoice_erpgulf.core.incoming import match_purchase_invoice, set_incoming_summary

		set_incoming_summary(incoming.name, adapter.parse_incoming_invoice(payload))
		match_purchase_invoice(incoming.name)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"AZDAN Incoming Summary Error - {transaction_id}")

	# The document itself, for people: the XML as received and AZDAN's PDF.
	# The import above reads the JSON file; these two are a convenience only.
	for kind, extension, content in (("invoice-xml", "xml", lambda: xml), ("invoice-pdf", "pdf", None)):
		messages = len(frappe.local.message_log)
		try:
			body = content() if content else adapter._download(transaction_id, kind).content
			save_file(
				fname=f"azdan-incoming-{transaction_id}.{extension}", content=body,
				dt="E-Invoice Incoming Invoice", dn=incoming.name, is_private=1,
			)
		except Exception:
			del frappe.local.message_log[messages:]  # no PDF for this document: not a failure
