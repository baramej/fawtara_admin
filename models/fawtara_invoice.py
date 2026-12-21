import logging

import psycopg2
import requests

from odoo import models, fields, api, Command
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Every status Spring Boot can emit (Invoice.status / ctx.failureStatus)
# Every status Spring Boot can emit (new model + legacy values kept for old rows)
FAWTARA_STATUSES = [
    ('QUEUED', 'Queued'),
    ('PROCESSING', 'Processing'),
    ('TRANSMITTING', 'Transmitting'),
    ('AWAITING_MLS', 'Awaiting Response'),
    ('COMPLETED', 'Completed'),
    ('ACTION_REQUIRED', 'Action Required'),
    ('VALIDATION_FAILED', 'Validation Failed'),
    ('FAILED', 'Failed'),
    ('ON_HOLD', 'On Hold'),
    ('CANCELLED', 'Cancelled'),
    ('SUPERSEDED', 'Superseded'),
    # legacy
    ('CLEARED', 'Cleared (legacy)'),
    ('FAILED_PERMANENT', 'Failed (permanent)'),
    ('SCHEMATRON_FAILED', 'Schematron Failed'),
    ('SCHEMATRON_ERROR', 'Schematron Error'),
    ('XML_BUILD_FAILED', 'XML Build Failed'),
    ('SIGNING_FAILED', 'Signing Failed'),
    ('QR_GENERATION_FAILED', 'QR Generation Failed'),
    ('OTA_FAILED', 'OTA Failed'),
    ('PROCESSING_FAILED', 'Processing Failed'),
    ('REJECTED', 'Rejected'),

]
_KNOWN_STATUSES = {code for code, _label in FAWTARA_STATUSES}
# Lower rank never overwrites higher rank (late/out-of-order pushes)
_STATUS_RANK = {'QUEUED': 1, 'PROCESSING': 2, 'TRANSMITTING': 3, 'AWAITING_MLS': 4}   # others = 9


def _status_group(status):
    if status == 'ON_HOLD':
        return 'queued'
    if status in ('CANCELLED', 'SUPERSEDED'):
        return 'cancelled'
    if not status or status in ('QUEUED', 'ON_HOLD'):
        return 'queued'
    if status in ('PROCESSING', 'TRANSMITTING', 'AWAITING_MLS'):
        return 'processing'
    if status in ('COMPLETED', 'CLEARED'):
        return 'cleared'
    return 'failed'


class FawtaraInvoice(models.Model):
    """Canonical ledger of every invoice Fawtara has received for a client,
    whatever the channel (direct API, Odoo portal form, Odoo Excel upload).

    Records are created/updated by Spring Boot's webhook
    (see fawtara_portal/controllers/webhook_controller.py → upsert_from_fawtara)
    and by the "Sync from Fawtara" action (GET /api/v1/invoice).
    """
    _name = 'fawtara.invoice'
    _description = 'Fawtara Invoice Record'
    _order = 'created_at desc, id desc'
    _check_company_auto = False

    _invoice_uuid_uniq = models.Constraint(
        'UNIQUE(invoice_uuid)', 'Invoice UUID must be unique.')

    # ── Name (required by Odoo as display name) ───────────────────
    name = fields.Char(
        string='Invoice Number',
        compute='_compute_name',
        store=True)

    # ── Identity ──────────────────────────────────────────────────
    invoice_uuid = fields.Char(
        string='Invoice UUID', readonly=True, index=True)
    invoice_number = fields.Char(
        string='Invoice Number (raw)', readonly=True, index=True)
    client_id = fields.Char(
        string='Client ID', readonly=True, index=True,
        help='Spring Boot clientId of the API key used to submit.')
    fawtara_client_id = fields.Many2one(
        'fawtara.client', string='Fawtara Client',
        index=True, readonly=True, ondelete='restrict')
    company_id = fields.Many2one(
        'res.company', string='Company',
        related='fawtara_client_id.company_id', store=True, index=True)
    client_name = fields.Char(
        string='Client',
        related='fawtara_client_id.name', store=True)

    source = fields.Selection([
        ('API', 'API'),
        ('PORTAL', 'Portal Form'),
        ('EXCEL', 'Excel Upload'),
        ('ODOO', 'Odoo Connector'),
    ], string='Channel', default='API', readonly=True, index=True)
    environment = fields.Selection([
        ('PRODUCTION', 'Production'),
        ('SANDBOX', 'Sandbox'),
    ], string='Environment', default='PRODUCTION', readonly=True, index=True)

    # ── Type ──────────────────────────────────────────────────────
    invoice_type_code = fields.Selection([
        ('380', '380 — Tax Invoice'),
        ('381', '381 — Credit Note'),
        ('384', '384 — Corrected Invoice'),
        ('389', '389 — Self-Billing Invoice'),
        ('261', '261 — Self-Billing Credit Note'),
    ], string='Type', readonly=True)

    transaction_type = fields.Selection([
        ('B2B', 'B2B'),
        ('B2C', 'B2C'),
        ('B2G', 'B2G'),
    ], string='Transaction', readonly=True)

    # ── Parties ───────────────────────────────────────────────────
    seller_vatin = fields.Char(string='Seller VATIN', readonly=True, index=True)
    seller_name = fields.Char(string='Seller Name', readonly=True)
    seller_address_line1 = fields.Char(string='Seller Address 1', readonly=True)
    seller_address_line2 = fields.Char(string='Seller Address 2', readonly=True)
    seller_address_line3 = fields.Char(string='Seller Address 3', readonly=True)
    seller_city = fields.Char(string='Seller City', readonly=True)
    seller_post_code = fields.Char(string='Seller Post Code', readonly=True)
    seller_country_code = fields.Char(string='Seller Country', readonly=True)
    seller_contact_name = fields.Char(string='Seller Contact', readonly=True)
    seller_contact_phone = fields.Char(string='Seller Phone', readonly=True)
    seller_contact_email = fields.Char(string='Seller Email', readonly=True)

    buyer_vatin = fields.Char(string='Buyer VATIN', readonly=True)
    buyer_name = fields.Char(string='Buyer Name', readonly=True)
    buyer_address_line1 = fields.Char(string='Buyer Address 1', readonly=True)
    buyer_address_line2 = fields.Char(string='Buyer Address 2', readonly=True)
    buyer_address_line3 = fields.Char(string='Buyer Address 3', readonly=True)
    buyer_city = fields.Char(string='Buyer City', readonly=True)
    buyer_post_code = fields.Char(string='Buyer Post Code', readonly=True)
    buyer_country_code = fields.Char(string='Buyer Country', readonly=True)

    # ── References ────────────────────────────────────────────────
    invoice_note = fields.Text(string='Note', readonly=True)
    contract_reference = fields.Char(string='Contract Reference', readonly=True)
    purchase_order_reference = fields.Char(string='PO Reference', readonly=True)
    preceding_invoice_number = fields.Char(string='Original Invoice', readonly=True)
    preceding_invoice_uuid = fields.Char(string='Original Invoice UUID', readonly=True)
    preceding_invoice_date = fields.Date(string='Original Invoice Date', readonly=True)
    credit_note_reason = fields.Char(string='Credit Note Reason', readonly=True)

    # ── Amounts ───────────────────────────────────────────────────
    currency_code = fields.Char(
        string='Currency', readonly=True, default='OMR')
    total_excl_tax = fields.Float(
        string='Total (excl. VAT)', readonly=True, digits=(16, 3))
    total_tax = fields.Float(
        string='VAT Amount', readonly=True, digits=(16, 3))
    total_incl_tax = fields.Float(
        string='Total (incl. VAT)', readonly=True, digits=(16, 3))
    amount_due = fields.Float(
        string='Amount Due', readonly=True, digits=(16, 3))

    line_ids = fields.One2many(
        'fawtara.invoice.line', 'invoice_id', string='Lines', readonly=True)

    # ── Dates ─────────────────────────────────────────────────────
    issue_date = fields.Date(string='Issue Date', readonly=True)
    issue_time = fields.Char(string='Issue Time', readonly=True)
    created_at = fields.Datetime(string='Received At', readonly=True)
    last_sync_at = fields.Datetime(string='Last Update from Fawtara', readonly=True)
    sync_version = fields.Float(string='Sync Version', readonly=True, digits=(16, 0),
                                help='Spring updatedAt (epoch ms) of the last applied push')

    # ── Phase 5.1 — operator actions ──
    allowed_actions = fields.Char(readonly=True)
    hold_reason = fields.Char(readonly=True)
    cancel_reason = fields.Char(readonly=True)
    superseded_by = fields.Char(string='Replaced by', readonly=True)
    can_hold = fields.Boolean(compute='_compute_can')
    can_release = fields.Boolean(compute='_compute_can')
    can_cancel = fields.Boolean(compute='_compute_can')
    can_retry = fields.Boolean(compute='_compute_can')
    can_resubmit_tdd = fields.Boolean(compute='_compute_can')
    can_correct = fields.Boolean(compute='_compute_can')

    @api.depends('allowed_actions')
    def _compute_can(self):
        for rec in self:
            acts = set((rec.allowed_actions or '').split(','))
            rec.can_hold = 'HOLD' in acts
            rec.can_release = 'RELEASE' in acts
            rec.can_cancel = 'CANCEL' in acts
            rec.can_retry = 'RETRY' in acts
            rec.can_resubmit_tdd = 'RESUBMIT_TDD' in acts
            rec.can_correct = 'CORRECT_AND_RESEND' in acts

    # ── Status ────────────────────────────────────────────────────
    status = fields.Selection(
        FAWTARA_STATUSES, string='Status', readonly=True, index=True)
    status_group = fields.Selection([
        ('queued', 'Queued'),
        ('processing', 'Processing'),
        ('cleared', 'Completed'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ], string='Status Group', compute='_compute_status_group',
        store=True, index=True)

    error_detail = fields.Text(
        string='Error Detail', readonly=True)
    invoice_uuid_v5 = fields.Char(
        string='UUID v5', readonly=True)
    tdd_uuid = fields.Char(
        string='TDD UUID', readonly=True)
    # ── Outcomes (Oman reporting model — no clearance) ────────────
    delivery_status = fields.Selection([
        ('PENDING', 'Pending'),
        ('NOT_APPLICABLE', 'Not applicable (TDD only)'),
        ('SENT', 'Sent — awaiting MLS'),
        ('AP', 'Delivered (confirmed)'),
        ('AB', 'Delivered'),
        ('RE', 'Rejected by receiver'),
        ('FAILED', 'Transmission failed'),
    ], string='Delivery', readonly=True, index=True)
    tax_status = fields.Selection([
        ('PENDING', 'Pending'),
        ('TDD_SENT', 'TDD sent — awaiting MLS'),
        ('AP', 'Reported (confirmed)'),
        ('AB', 'Reported'),
        ('RE', 'TDD rejected'),
        ('FAILED', 'TDD transmission failed'),
    ], string='Tax Reporting', readonly=True, index=True)
    routing_scenario = fields.Char(string='Routing', readonly=True)
    receiver_participant_id = fields.Char(string='Receiver Peppol ID', readonly=True)
    previous_invoice_uuid = fields.Char(string='Replaces', readonly=True)
    transmitted_at = fields.Datetime(string='Transmitted At', readonly=True)
    completed_at = fields.Datetime(string='Completed At', readonly=True)

    finding_ids = fields.One2many('fawtara.invoice.finding', 'invoice_id', string='Findings', readonly=True)
    event_ids = fields.One2many('fawtara.invoice.event', 'invoice_id', string='Timeline', readonly=True)
    transmission_ids = fields.One2many('fawtara.invoice.transmission', 'invoice_id',
                                       string='Transmissions', readonly=True)
    finding_count = fields.Integer(compute='_compute_finding_count')

    def _compute_finding_count(self):
        for rec in self:
            rec.finding_count = len(rec.finding_ids)

    # ── Computes ──────────────────────────────────────────────────

    @api.depends('invoice_number', 'invoice_uuid')
    def _compute_name(self):
        for rec in self:
            rec.name = rec.invoice_number or rec.invoice_uuid or 'New'

    @api.depends('status')
    def _compute_status_group(self):
        for rec in self:
            rec.status_group = _status_group(rec.status)

    # ── Upsert from Spring Boot ───────────────────────────────────

    @api.model
    def _vals_from_fawtara(self, data):
        """Translate a Spring Boot invoice dict (webhook snapshot or
        InvoiceSummaryResponse) into field values. Keys absent from
        `data` are left out so partial payloads never blank fields."""
        def num(v):
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        def dt(v):
            # Spring LocalDateTime → '2026-09-23T09:45:12.123'
            if not v:
                return None
            return str(v).replace('T', ' ')[:19]

        mapping = {
            'invoice_uuid': data.get('invoiceUuid'),
            'invoice_uuid_v5': data.get('invoiceUuidV5'),
            'tdd_uuid': data.get('tddUuid'),
            'invoice_number': data.get('invoiceNumber'),
            'client_id': data.get('clientId'),
            'environment': data.get('environment'),
            'source': data.get('source'),
            'invoice_type_code': data.get('invoiceTypeCode'),
            'transaction_type': data.get('transactionType'),
            'issue_date': data.get('issueDate'),
            'issue_time': data.get('issueTime'),
            'currency_code': data.get('currencyCode'),
            'invoice_note': data.get('invoiceNote'),
            'contract_reference': data.get('contractReference'),
            'purchase_order_reference': data.get('purchaseOrderReference'),
            'seller_name': data.get('sellerName'),
            'seller_vatin': data.get('sellerVatin') or data.get('companyVatin'),
            'seller_address_line1': data.get('sellerAddressLine1'),
            'seller_address_line2': data.get('sellerAddressLine2'),
            'seller_address_line3': data.get('sellerAddressLine3'),
            'seller_city': data.get('sellerCity'),
            'seller_post_code': data.get('sellerPostCode'),
            'seller_country_code': data.get('sellerCountryCode'),
            'seller_contact_name': data.get('sellerContactName'),
            'seller_contact_phone': data.get('sellerContactPhone'),
            'seller_contact_email': data.get('sellerContactEmail'),
            'buyer_name': data.get('buyerName'),
            'buyer_vatin': data.get('buyerVatin'),
            'buyer_address_line1': data.get('buyerAddressLine1'),
            'buyer_address_line2': data.get('buyerAddressLine2'),
            'buyer_address_line3': data.get('buyerAddressLine3'),
            'buyer_city': data.get('buyerCity'),
            'buyer_post_code': data.get('buyerPostCode'),
            'buyer_country_code': data.get('buyerCountryCode'),
            'preceding_invoice_number': data.get('precedingInvoiceNumber'),
            'preceding_invoice_uuid': data.get('precedingInvoiceUuid'),
            'preceding_invoice_date': data.get('precedingInvoiceDate'),
            'credit_note_reason': data.get('creditNoteReasonCode'),
            'total_excl_tax': num(data.get('totalAmountWithoutTax')),
            'total_tax': num(data.get('totalTaxAmount')),
            'total_incl_tax': num(data.get('totalAmountWithTax')),
            'amount_due': num(data.get('amountDueForPayment')),
            'error_detail': data.get('errorDetail'),
            'delivery_status': data.get('deliveryStatus'),
            'tax_status': data.get('taxStatus'),
            'routing_scenario': data.get('routingScenario'),
            'receiver_participant_id': data.get('receiverParticipantId'),
            'previous_invoice_uuid': data.get('previousInvoiceUuid'),
            'transmitted_at': dt(data.get('transmittedAt')),
            'completed_at': dt(data.get('completedAt')),
            'created_at': dt(data.get('createdAt')),
        }
        vals = {k: v for k, v in mapping.items() if v not in (None, '')}
        # Clear a stale error once the invoice clears
        if data.get('status') in ('COMPLETED', 'CLEARED'):
            vals.setdefault('error_detail', False)

        # Selection guards — never let an unknown code break the write
        sel = self._fields
        for fname in ('environment', 'source', 'invoice_type_code',
                      'transaction_type', 'delivery_status', 'tax_status'):
            if fname in vals:
                allowed = set(sel[fname].get_values(self.env))
                if vals[fname] not in allowed:
                    vals.pop(fname)
        status = data.get('status')
        if status:
            vals['status'] = status if status in _KNOWN_STATUSES else 'FAILED'
        if 'allowedActions' in data:
            vals['allowed_actions'] = ','.join(data.get('allowedActions') or []) or False
        for src, dst in (('holdReason', 'hold_reason'), ('cancelReason', 'cancel_reason'),
                         ('supersededBy', 'superseded_by'), ('previousInvoiceUuid', 'previous_invoice_uuid')):
            if src in data:
                vals[dst] = data.get(src) or False
        return vals

    @api.model
    def _line_commands(self, lines):
        cmds = [Command.clear()]
        for i, l in enumerate(lines or [], start=1):
            cmds.append(Command.create({
                'sequence': i,
                'line_ref': l.get('lineId'),
                'item_name': l.get('itemName') or '',
                'quantity': l.get('quantity') or 0.0,
                'unit_code': l.get('unitCode'),
                'unit_price': l.get('unitPrice') or 0.0,
                'line_total': l.get('lineNetAmount') or 0.0,
                'vat_category_code': l.get('vatCategoryCode'),
                'vat_rate': l.get('vatRate') or 0.0,
                'vat_amount': l.get('vatAmount') or 0.0,
                'service_type_code': l.get('serviceTypeCode'),
                'isic_code': l.get('isicCode'),
            }))
        return cmds

    @api.model
    def _child_commands(self, data):
        """Findings / transmissions / events from a v2 payload → o2m commands."""

        def dt(v):
            return str(v).replace('T', ' ')[:19] if v else False

        cmds = {}
        if 'findings' in data:
            cmds['finding_ids'] = [Command.clear()] + [Command.create({
                'source': f.get('source'),
                'severity': f.get('severity') if f.get('severity') in ('ERROR', 'WARNING', 'INFO') else 'ERROR',
                'rule_id': f.get('ruleId'),
                'status_reason_code': f.get('statusReasonCode'),
                'message': f.get('message'),
                'location': f.get('location'),
                'transmission_id': f.get('transmissionId'),
                'created_at': dt(f.get('createdAt')),
            }) for f in (data.get('findings') or [])]
        if 'transmissions' in data:
            cmds['transmission_ids'] = [Command.clear()] + [Command.create({
                'transmission_id': t.get('transmissionId'),
                'direction': t.get('direction'),
                'doc_kind': t.get('docKind'),
                'tdd_type': t.get('tddType'),
                'attempt': t.get('attempt') or 0,
                'status': t.get('status'),
                'sender_id': t.get('senderId'),
                'receiver_id': t.get('receiverId'),
                'counterpart_ap': t.get('counterpartAp'),
                'mls_code': t.get('mlsCode') if t.get('mlsCode') in ('AP', 'AB', 'RE') else False,
                'sent_at': dt(t.get('sentAt')),
                'mls_due_at': dt(t.get('mlsDueAt')),
                'mls_received_at': dt(t.get('mlsReceivedAt')),
                'error_detail': t.get('errorDetail'),
                'created_at': dt(t.get('createdAt')),
            }) for t in (data.get('transmissions') or [])]
        if 'events' in data:
            cmds['event_ids'] = [Command.clear()] + [Command.create({
                'event_type': e.get('eventType'),
                'from_status': e.get('fromStatus'),
                'to_status': e.get('toStatus'),
                'actor': e.get('actor'),
                'detail': e.get('detail'),
                'created_at': dt(e.get('createdAt')),
            }) for e in (data.get('events') or [])]
        return cmds

    @api.model
    def upsert_from_fawtara(self, data):
        """Create or update one invoice from Spring Boot data.

        Safe to call repeatedly and out of order:
          * matches on invoice_uuid (unique)
          * a late QUEUED/PROCESSING push never overwrites a terminal status
          * a concurrent create of the same UUID (webhook racing the
            portal's own create) falls back to an update
        Returns the record id.
        """
        uuid = data.get('invoiceUuid')
        if not uuid:
            raise UserError('invoiceUuid missing')

        Inv = self.sudo().with_context(tracking_disable=True)
        vals = self._vals_from_fawtara(data)
        vals['last_sync_at'] = fields.Datetime.now()

        client = self.env['fawtara.client']._resolve_from_fawtara(
            data.get('clientId'),
            data.get('sellerVatin') or data.get('companyVatin'))
        if client:
            vals['fawtara_client_id'] = client.id

        if data.get('lines'):
            vals['line_ids'] = self._line_commands(data['lines'])
        child_cmds = self._child_commands(data)

        rec = Inv.search([('invoice_uuid', '=', uuid)], limit=1)
        if not rec:
            try:
                with self.env.cr.savepoint():
                    rec = Inv.create(dict(vals, sync_version=float(data.get('syncVersion') or 0), **child_cmds))
                _logger.info('Fawtara invoice created from %s — uuid: %s, client: %s',
                             vals.get('source', 'API'), uuid,
                             client.name if client else 'UNMATCHED')
                return rec.id
            except psycopg2.IntegrityError:
                rec = Inv.search([('invoice_uuid', '=', uuid)], limit=1)
                if not rec:
                    raise

        # Out-of-order protection — a stale push changes neither status nor children
        incoming = vals.get('status')
        incoming_version = float(data.get('syncVersion') or 0)
        # syncVersion decides when present; the status rank is only the fallback for
        # versionless pushes (otherwise ON_HOLD → QUEUED after Release would be dropped)
        if incoming_version and rec.sync_version:
            stale = incoming_version < rec.sync_version
        else:
            stale = bool(incoming) and _STATUS_RANK.get(incoming, 9) < _STATUS_RANK.get(rec.status, 9)
        if stale:
            vals.pop('status', None)
            for k in ('delivery_status', 'tax_status'):
                vals.pop(k, None)
        else:
            # timeline only grows — never replace with a shorter (older) one
            if 'event_ids' in child_cmds and len(data.get('events') or []) < len(rec.event_ids):
                child_cmds.pop('event_ids')
            vals.update(child_cmds)
        # Don't let a summary (no source key) reset a known channel
        if 'source' not in data:
            vals.pop('source', None)
        if not stale and incoming_version:
            vals['sync_version'] = incoming_version
        rec.write(vals)
        return rec.id

    # ── Pull sync (recovers missed webhooks / historical invoices) ──

    @api.model
    def _fawtara_endpoints(self):
        """[(environment, base_url, admin_key)] configured in system parameters."""
        icp = self.env['ir.config_parameter'].sudo()
        out = []
        prod_url, prod_key = icp.get_param('fawtara.api_url'), icp.get_param('fawtara.admin_api_key')
        if prod_url and prod_key:
            out.append(('PRODUCTION', prod_url.rstrip('/'), prod_key))
        sb_url, sb_key = icp.get_param('fawtara.sandbox_url'), icp.get_param('fawtara.sandbox_admin_api_key')
        if sb_url and sb_key:
            out.append(('SANDBOX', sb_url.rstrip('/'), sb_key))
        return out

    @api.model
    def action_sync_from_fawtara(self, full=False):
        """Pull invoices from Spring Boot (GET /api/v1/invoice) and upsert them.

        Incremental: uses updatedSince = last Spring updatedAt seen per
        environment (stored in ir.config_parameter) unless `full`.
        """
        icp = self.env['ir.config_parameter'].sudo()
        total, errors = 0, []
        for env_name, base_url, key in self._fawtara_endpoints():
            param = f'fawtara.last_sync_updated_at.{env_name.lower()}'
            since = None if full else icp.get_param(param)
            params = {'updatedSince': since} if since else {}
            try:
                resp = requests.get(f'{base_url}/api/v1/invoice',
                                    headers={'X-API-Key': key},
                                    params=params, timeout=120)
                resp.raise_for_status()
                rows = resp.json()
            except Exception as e:  # noqa: BLE001 — report, don't crash cron
                errors.append(f'{env_name}: {e}')
                _logger.warning('Fawtara sync failed for %s: %s', env_name, e)
                continue

            newest = since
            for row in rows:
                row.setdefault('environment', env_name)
                try:
                    with self.env.cr.savepoint():
                        self.upsert_from_fawtara(row)
                    total += 1
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{row.get('invoiceUuid')}: {e}")
                upd = row.get('updatedAt')
                if upd and (not newest or upd > newest):
                    newest = upd
            if newest:
                icp.set_param(param, newest)

        _logger.info('Fawtara sync — %s invoices upserted, %s errors', total, len(errors))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Fawtara Sync',
                'message': f'{total} invoice(s) synced.'
                           + (f" {len(errors)} error(s): {'; '.join(errors[:3])}" if errors else ''),
                'type': 'warning' if errors else 'success',
                'sticky': bool(errors),
            },
        }

    @api.model
    def _cron_sync_from_fawtara(self):
        self.action_sync_from_fawtara()

    # ── Actions ───────────────────────────────────────────────────

    def _api_for_record(self):
        """(base_url, api_key) matching this invoice's environment."""
        self.ensure_one()
        icp = self.env['ir.config_parameter'].sudo()
        if self.environment == 'SANDBOX':
            return (icp.get_param('fawtara.sandbox_url'),
                    icp.get_param('fawtara.sandbox_admin_api_key')
                    or self.fawtara_client_id.sudo().sandbox_api_key)
        return (icp.get_param('fawtara.api_url'),
                icp.get_param('fawtara.admin_api_key'))

    def action_refresh_status(self):
        self.ensure_one()
        base_url, key = self._api_for_record()
        try:
            resp = requests.get(
                f"{base_url}/api/v1/invoice/{self.invoice_uuid}/summary",
                headers={'X-API-Key': key}, timeout=15)
        except requests.exceptions.RequestException as e:
            raise UserError(f"Cannot reach Fawtara API: {e}")
        if resp.status_code != 200:
            raise UserError(
                f"Status refresh failed: {resp.status_code} — {resp.text}")
        self.upsert_from_fawtara(resp.json())

    # ── Operator actions (Phase 5.1) ──
    def _ops_call(self, action, payload=None):
        """POST /api/v1/invoice/{uuid}/{action} with the owning client's key (admin key as fallback)."""
        self.ensure_one()
        icp = self.env['ir.config_parameter'].sudo()
        client = self.fawtara_client_id.sudo()
        if self.environment == 'SANDBOX':
            base, key = icp.get_param('fawtara.sandbox_url'), client.sandbox_api_key
        else:
            base, key = icp.get_param('fawtara.api_url'), client.production_api_key
        if not key:
            base, key = self._api_for_record()
        try:
            resp = requests.post(f"{(base or '').rstrip('/')}/api/v1/invoice/{self.invoice_uuid}/{action}",
                                 json=payload or {}, timeout=30,
                                 headers={'X-API-Key': key, 'X-Fawtara-User': self.env.user.name})
        except requests.exceptions.RequestException as e:
            raise UserError(f'Cannot reach Fawtara: {e}')
        if resp.status_code >= 400:
            try:
                msg = resp.json().get('message') or resp.text
            except ValueError:
                msg = resp.text
            raise UserError(msg)
        data = resp.json()
        self.sudo().write(self._vals_from_fawtara(data))
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': 'Fawtara', 'message': data.get('message') or 'Done', 'type': 'success',
                           'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'}}}

    def _op_wizard(self, operation):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'res_model': 'fawtara.invoice.op.wizard', 'view_mode': 'form',
                'target': 'new', 'name': 'Put on hold' if operation == 'hold' else 'Cancel invoice',
                'context': {'default_invoice_id': self.id, 'default_operation': operation}}

    def action_op_hold(self):
        return self._op_wizard('hold')

    def action_op_cancel(self):
        return self._op_wizard('cancel')

    def action_op_release(self):
        return self._ops_call('release')

    def action_op_retry(self):
        return self._ops_call('retry')

    def action_op_resubmit_tdd(self):
        return self._ops_call('resubmit-tdd')


class FawtaraInvoiceLine(models.Model):
    _name = 'fawtara.invoice.line'
    _description = 'Fawtara Invoice Line (from Spring Boot)'
    _order = 'invoice_id, sequence, id'

    invoice_id = fields.Many2one(
        'fawtara.invoice', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(
        related='invoice_id.company_id', store=True, index=True)
    sequence = fields.Integer(default=10)
    line_ref = fields.Char(string='Line ID')
    item_name = fields.Char(string='Item / Service')
    quantity = fields.Float(digits=(16, 3))
    unit_code = fields.Char(string='Unit')
    unit_price = fields.Float(digits=(16, 3))
    line_total = fields.Float(string='Net Amount', digits=(16, 3))
    vat_category_code = fields.Char(string='VAT Cat.')
    vat_rate = fields.Float(string='VAT %')
    vat_amount = fields.Float(string='VAT', digits=(16, 3))
    service_type_code = fields.Char(string='Service Type')
    isic_code = fields.Char(string='ISIC')
