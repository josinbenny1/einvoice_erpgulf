"""Tally Software Solutions FZCO - UAE Accredited Service Provider.

NOT TallyPrime: this talks to Tally's ASP service over HTTPS, the same way
the other UAE adapters talk to their ASP.

Tally has not published its ASP API. Everything that depends on that
document is in the "TALLY API" block below and is None until it is filled in
from the API document Tally gives you at onboarding. Until then each button
shows "Tally API is not configured yet: <name>" instead of calling a guessed
URL. The rest of the file is written on the usual ASP pattern (OAuth2 client
credentials, POST the PINT-AE UBL document, GET status by document id);
change a method only where Tally's document says otherwise.

Provider Settings for this adapter: Auth Type = oauth2, Client ID, Client
Secret, Participant ID (0235:<10-digit TIN>), Base URL (or Base URL Override
for the sandbox).
"""

import frappe
import requests
from frappe import _
from frappe.utils import now_datetime

from einvoice_erpgulf.core.base import BaseAdapter

TIMEOUT = 60

# ====================================================================
# TALLY API - fill every value from Tally's API document.
# Paths are relative to the Base URL on Provider Settings; {id} is the
# document id Tally returns on submit.
# ====================================================================
TOKEN_PATH = None  # e.g. "/oauth/token"
SUBMIT_PATH = None  # e.g. "/invoices"
STATUS_PATH = None  # e.g. "/invoices/{id}"
XML_PATH = None  # e.g. "/invoices/{id}/xml"   (leave None if Tally has none)
PDF_PATH = None  # e.g. "/invoices/{id}/pdf"   (leave None if Tally has none)

SUBMIT_CONTENT_TYPE = "application/xml"  # Tally takes the UBL XML itself?
TOKEN_KEY = "access_token"  # key of the token in the login response
EXPIRES_KEY = "expires_in"  # key of the token lifetime (seconds), if any
DOCUMENT_ID_KEYS = ("id", "documentId", "uuid")  # key of the id in the submit response
STATUS_KEYS = ("status", "reportingStatus")  # key of the status in the status response

# Tally's status wording (lower case) -> our custom_reporting_status
# (sent / pending / reported / rejected / failed).
STATUS_MAP = {}
# ====================================================================


def _json_or_text(r):
	try:
		return r.json()
	except Exception:
		return r.text


def _first(body, keys):
	"""First of ``keys`` found in the response, at the top or under "data"."""
	if not isinstance(body, dict):
		return None
	data = body.get("data") if isinstance(body.get("data"), dict) else {}
	for key in keys:
		value = body.get(key) or data.get(key)
		if value:
			return value
	return None


class TallyAdapter(BaseAdapter):
	AUTO_FETCH_DOCUMENTS_ON_SUBMIT = False  # XML / PDF come with the status sync

	def _path(self, value, name, doc=None):
		if not value:
			frappe.throw(
				_("Tally API is not configured yet: {0}. Fill it in countries/ae/providers/tally/adapter.py "
				  "from Tally's API document.").format(name)
			)
		document_id = doc.get("custom_document_id") if doc is not None else None
		if "{id}" in value and not document_id:
			frappe.throw(_("Document ID not found on {0}. Send it to Tally first.").format(doc.name))
		return self.get_base_url() + value.replace("{id}", str(document_id or ""))

	# ---------------------------------------------------------- auth
	def _fetch_token(self):
		client_id = (self.settings.client_id or "").strip()
		client_secret = (self.settings.get_password("client_secret", raise_exception=False) or "").strip()
		if not client_id or not client_secret:
			frappe.throw(_("Enter the Tally Client ID and Client Secret on E-Invoice Provider Settings."))


		data = {"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret}
		if self.settings.get("scope"):
			data["scope"] = self.settings.scope
		r = requests.post(self._path(TOKEN_PATH, "TOKEN_PATH"), data=data, timeout=TIMEOUT)
		if not r.ok:
			frappe.throw(_("Tally login failed ({0}): {1}").format(r.status_code, r.text[:300]))

		body = _json_or_text(r)
		token = body.get(TOKEN_KEY) if isinstance(body, dict) else None
		if not token:
			frappe.throw(_("Tally login returned no token."))
		expires_in = int(body.get(EXPIRES_KEY) or 0)
		if expires_in > 120:
			self.set_cached_token(token, expires_in - 60)
		else:
			self.set_cached_token(token)
		return token

	def get_auth_headers(self, extra=None):
		headers = {"Authorization": f"Bearer {self.get_valid_token()}", "Accept": "application/json"}
		headers.update(extra or {})
		return headers

	def _request(self, method, url, **kwargs):
		extra = kwargs.pop("headers", None)
		r = requests.request(method, url, headers=self.get_auth_headers(extra), timeout=TIMEOUT, **kwargs)
		if r.status_code == 401:  # token expired early: log in once more
			frappe.cache().delete_value(self._cache_key())
			r = requests.request(method, url, headers=self.get_auth_headers(extra), timeout=TIMEOUT, **kwargs)
		return r

	def verify_auth(self):
		ok, message = False, ""
		try:
			self._fetch_token()
			ok, message = True, "Tally login OK."
		except Exception as e:
			message = str(e)
		self.settings.db_set("last_test_status", "Passed" if ok else "Failed")
		self.settings.db_set("last_test_on", now_datetime())
		return {"status": "success" if ok else "error", "message": message}

	# ---------------------------------------------------------- send
	def submit_invoice(self, doctype, doc, json_data=None):
		url = self._path(SUBMIT_PATH, "SUBMIT_PATH")
		# TODO when Tally's format is known: this is the shared UBL document.
		# The PINT-AE additions A-Cube needed (ACubeAdapter.build_pint_ae) are
		# not in it; if Tally validates the same rules, move that method to
		# the UAE profile and call it here. If Tally takes JSON, build it here.
		xml = self.build_ubl(doc)
		if isinstance(xml, str):
			xml = xml.encode("utf-8")
		self.save_outgoing_payload(doc, {"content_type": SUBMIT_CONTENT_TYPE, "ubl_xml": xml.decode("utf-8")})

		r = self._request("POST", url, data=xml, headers={"Content-Type": SUBMIT_CONTENT_TYPE})
		return r.status_code, _json_or_text(r)

	def parse_submit_response(self, status_code, response_data):
		document_id = _first(response_data, DOCUMENT_ID_KEYS)
		success = status_code in (200, 201, 202) and bool(document_id)
		raw = str(_first(response_data, STATUS_KEYS) or "").lower()
		return {
			"document_id": document_id,
			"reporting_status": STATUS_MAP.get(raw, raw or "sent") if success else "failed",
			"exchange_status": raw or None,
			"success": success,
		}

	# ---------------------------------------------------------- status
	def get_document_status(self, doctype, doc):
		r = self._request("GET", self._path(STATUS_PATH, "STATUS_PATH", doc))
		return {"http_status": r.status_code, "response": _json_or_text(r)}

	def get_status_from_document_status(self, body):
		raw = str(_first(body, STATUS_KEYS) or "").lower()
		return STATUS_MAP.get(raw, raw or None)

	# ---------------------------------------------------------- documents
	def get_document_xml(self, doctype, doc):
		if not XML_PATH:
			return super().get_document_xml(doctype, doc)
		r = self._request("GET", self._path(XML_PATH, "XML_PATH", doc), headers={"Accept": "application/xml"})
		if not r.ok:
			frappe.throw(_("Tally XML download failed ({0}): {1}").format(r.status_code, r.text[:300]))
		return r.text

	def get_document_pdf(self, doctype, doc):
		if not PDF_PATH:
			return super().get_document_pdf(doctype, doc)
		r = self._request("GET", self._path(PDF_PATH, "PDF_PATH", doc), headers={"Accept": "application/pdf"})
		if not r.ok:
			frappe.throw(_("Tally PDF download failed ({0}): {1}").format(r.status_code, r.text[:300]))
		return r.content

	# Webhooks and incoming invoices: left to the base class ("not supported
	# by Tally") until Tally's document says how it signs webhooks and
	# delivers received invoices. The 5-minute status sync covers outgoing
	# invoices without a webhook.
