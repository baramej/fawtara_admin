import requests
from markupsafe import Markup
from odoo import Command
import logging
from odoo import models, fields, api
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Spring Boot seeds this client for the Baramej admin API key (V7 migration)
ADMIN_CLIENT_ID = 'baramej-admin-000'


class FawtaraClient(models.Model):
    _name = 'fawtara.client'
    _description = 'Fawtara E-Invoicing Client'
    _inherit = ['mail.thread', 'mail.activity.mixin', 'fawtara.api.mixin']
    _order = 'onboarded_at desc'
    _check_company_auto = False

    # ── Identity ──────────────────────────────────────────────────
    name = fields.Char(
        string='Company Name (EN)', required=True, tracking=True)
    name_ar = fields.Char(
        string='Company Name (AR)', tracking=True)
    client_id = fields.Char(
        string='Client ID', readonly=True, copy=False,
        help='Unique ID assigned by Fawtara Spring Boot')
    cr_number = fields.Char(
        string='CR Number', required=True, tracking=True)
    vatin = fields.Char(
        string='VAT/TIN Number', required=True, tracking=True,
        help='OM + 10 digits e.g. OM1112345678')
    participant_id = fields.Char(
        string='Peppol Participant ID', readonly=True)

    # ── Odoo company this client logs into ────────────────────────
    # Each Fawtara client is one res.company in this Odoo database.
    # Record rules scope every client-facing model by this company.
    company_id = fields.Many2one(
        'res.company', string='Odoo Company', index=True, copy=False,
        tracking=True, ondelete='restrict',
        help='The Odoo company the client\'s users work in. Their portal '
             'shows only invoices of the Fawtara client linked here.')
    user_ids = fields.Many2many(
        'res.users', string='Client Users',
        compute='_compute_user_ids')

    _company_uniq = models.Constraint(
        'UNIQUE(company_id)',
        'An Odoo company can be linked to only one Fawtara client.')
    _client_id_uniq = models.Constraint(
        'UNIQUE(client_id)',
        'Fawtara Client ID must be unique.')

    # ── Contact ───────────────────────────────────────────────────
    contact_name = fields.Char(string='Contact Person')
    contact_email = fields.Char(
        string='Contact Email', required=True, tracking=True)
    contact_phone = fields.Char(string='Contact Phone')

    # ── Status ────────────────────────────────────────────────────
    status = fields.Selection([
        ('PENDING',     'Pending'),
        ('ACTIVE',      'Active'),
        ('SUSPENDED',   'Suspended'),
        ('OFFBOARDED',  'Offboarded'),
    ], string='Status', default='PENDING', tracking=True)

    smp_registered = fields.Boolean(
        string='SMP Registered', default=False, tracking=True)
    smp_registered_at = fields.Datetime(
        string='SMP Registration Date', readonly=True)
    tax_authority_id = fields.Char(
        string='Tax Authority ID (C6)', tracking=True,
        help='TDD ReceivingParty for this taxpayer, e.g. 001090-TaxAuthority.OM. '
             'Empty = environment default.')
    accept_sb_invoice = fields.Boolean(string='Receive Self-Billing Invoices', tracking=True)
    accept_sb_credit_note = fields.Boolean(string='Receive Self-Billing Credit Notes', tracking=True)
    smp_ids = fields.One2many('fawtara.client.smp', 'client_id', string='SMP Capabilities', readonly=True)
    smp_status = fields.Selection([
        ('none', 'Not registered'),
        ('partial', 'Partially registered'),
        ('registered', 'Registered'),
        ('failed', 'Failed'),
    ], compute='_compute_smp_status', string='SMP Status')
    relationship_ids = fields.One2many('fawtara.relationship.request', 'client_id', string='Relationship Requests')
    open_relationship_count = fields.Integer(compute='_compute_open_relationship_count')

    @api.depends('smp_ids.status', 'smp_ids.document_type')
    def _compute_smp_status(self):
        for rec in self:
            active = rec.smp_ids.filtered(lambda s: s.status != 'REMOVED')
            mandatory = active.filtered(lambda s: s.document_type in ('INVOICE', 'CREDIT_NOTE'))
            if not active:
                rec.smp_status = 'none'
            elif any(s.status == 'FAILED' for s in active):
                rec.smp_status = 'failed'
            elif len(mandatory.filtered(lambda s: s.status == 'REGISTERED')) == 2:
                rec.smp_status = 'registered'
            else:
                rec.smp_status = 'partial'

    def _compute_open_relationship_count(self):
        for rec in self:
            rec.open_relationship_count = len(rec.relationship_ids.filtered(
                lambda r: r.status in ('OPEN', 'ACCEPTED', 'OVERDUE')))

    # ── API Keys (display only — stored in Spring Boot) ───────────
    production_api_key = fields.Char(
        string='Production API Key',
        help='Shown once on creation. Store securely.')
    sandbox_api_key = fields.Char(
        string='Sandbox API Key',
        help='Shown once on creation. Store securely.')

    # ── Notes ─────────────────────────────────────────────────────
    notes = fields.Text(string='Internal Notes')
    onboarded_at = fields.Datetime(
        string='Onboarded At', default=fields.Datetime.now, readonly=True)
    onboarded_by = fields.Many2one(
        'res.users', string='Onboarded By',
        default=lambda self: self.env.user, readonly=True)

    # ── Invoice stats (computed) ───────────────────────────────────
    invoice_count = fields.Integer(
        string='Total Invoices', compute='_compute_invoice_stats')
    cleared_count = fields.Integer(
        string='Cleared', compute='_compute_invoice_stats')
    failed_count = fields.Integer(
        string='Failed', compute='_compute_invoice_stats')

    def _compute_user_ids(self):
        Users = self.env['res.users'].sudo()
        for rec in self:
            rec.user_ids = Users.search(
                [('company_ids', 'in', rec.company_id.ids)]
            ) if rec.company_id else Users.browse()

    @api.model
    def _get_current_client(self):
        """Fawtara client of the company the user is currently working in.

        This replaces the old "first ACTIVE client" lookup, which let every
        user see the first client's data regardless of their company.
        """
        return self.sudo().search(
            [('company_id', '=', self.env.company.id)], limit=1)

    @api.model
    def _resolve_from_fawtara(self, client_id=None, vatin=None):
        """Map a Spring Boot invoice to an Odoo client.

        Invoices submitted with the Baramej admin key carry the admin
        clientId, so fall back to the seller VATIN in that case.
        """
        Client = self.sudo()
        if client_id and client_id != ADMIN_CLIENT_ID:
            rec = Client.search([('client_id', '=', client_id)], limit=1)
            if rec:
                return rec
        if vatin:
            return Client.search([('vatin', '=', vatin)], limit=1)
        return Client.browse()

    @api.depends('client_id')
    def _compute_invoice_stats(self):
        for rec in self:
            Inv = self.env['fawtara.invoice'].sudo()
            dom = [('fawtara_client_id', '=', rec.id)]
            rec.invoice_count = Inv.search_count(dom)
            rec.cleared_count = Inv.search_count(
                dom + [('status_group', '=', 'cleared')])
            rec.failed_count = Inv.search_count(
                dom + [('status_group', '=', 'failed')])

    # ── Billing ───────────────────────────────────────────────────
    subscription_ids = fields.One2many(
        'fawtara.client.subscription',
        'client_id',
        string='Subscriptions')

    active_subscription_id = fields.Many2one(
        'fawtara.client.subscription',
        string='Active Plan',
        compute='_compute_active_subscription')

    plan_name = fields.Char(
        string='Current Plan',
        compute='_compute_active_subscription')

    quota_invoices = fields.Integer(
        string='Invoice Quota',
        compute='_compute_active_subscription')

    invoices_used = fields.Integer(
        string='Invoices Used This Period',
        compute='_compute_active_subscription')

    usage_percent = fields.Float(
        string='Usage %',
        compute='_compute_active_subscription',
        digits=(5, 1))

    overage_amount_omr = fields.Float(
        string='Overage Due (OMR)',
        compute='_compute_active_subscription',
        digits=(16, 3))

    @api.depends('subscription_ids', 'subscription_ids.state')
    def _compute_active_subscription(self):
        for rec in self:
            sub = self.env['fawtara.client.subscription'].sudo().search([
                ('client_id', '=', rec.id),
                ('state', '=', 'active'),
            ], limit=1, order='start_date desc')

            rec.active_subscription_id = sub
            rec.plan_name = sub.plan_id.name if sub else 'No Plan'
            rec.quota_invoices = sub.quota_invoices if sub else 0
            rec.invoices_used = sub.invoices_used if sub else 0
            rec.usage_percent = sub.usage_percent if sub else 0.0
            rec.overage_amount_omr = sub.overage_amount_omr if sub else 0.0

    def action_view_subscriptions(self):
        return {
            'type': 'ir.actions.act_window',
            'name': f'Subscriptions — {self.name}',
            'res_model': 'fawtara.client.subscription',
            'view_mode': 'list,form',
            'domain': [('client_id', '=', self.id)],
            'context': {'default_client_id': self.id},
        }

    # ── Actions ───────────────────────────────────────────────────

    def action_view_invoices(self):
        return {
            'type': 'ir.actions.act_window',
            'name': f'Invoices — {self.name}',
            'res_model': 'fawtara.invoice',
            'view_mode': 'list,form',
            'domain': [('fawtara_client_id', '=', self.id)],
            'context': {'default_fawtara_client_id': self.id},
        }

    # ── Peppol SMP (OTA central SMP via Fawtara) ──────────────────

    def _requested_smp_types(self):
        docs = []
        if self.accept_sb_invoice:
            docs.append('SB_INVOICE')
        if self.accept_sb_credit_note:
            docs.append('SB_CREDIT_NOTE')
        return docs

    def action_register_smp(self):
        """Register / update INVOICE + CREDIT_NOTE (+ chosen self-billing types) for 0248:<VATIN>."""
        self.ensure_one()
        if not self.client_id:
            raise UserError("Client has no Fawtara Client ID yet.")
        data = self._fawtara_admin('POST', f'/api/v1/clients/{self.client_id}/smp/register',
                                   {'documentTypes': self._requested_smp_types()}, timeout=180)
        all_ok = bool(data.get('allOk'))
        vals = {'participant_id': data.get('participantId'), 'smp_registered': all_ok}
        if all_ok:
            vals['smp_registered_at'] = fields.Datetime.now()
        self.write(vals)
        self.action_refresh_smp(notify=False)

        items = Markup('').join(
            Markup('<li>%s: <b>%s</b>%s</li>') % (
                r.get('documentType'), r.get('status'),
                (' — ' + r['error']) if r.get('error') else '')
            for r in data.get('results', []))
        self.message_post(body=Markup('%s SMP registration for %s<ul>%s</ul>') % (
            '✅' if all_ok else '⚠️', data.get('participantId'), items))
        try:
            self.env['fawtara.relationship.request'].sudo()._sync_from_fawtara()
        except UserError:
            pass
        return self._notify('SMP registration ' + ('completed' if all_ok else 'incomplete'),
                            f"{data.get('participantId')} — see the Peppol SMP tab.",
                            'success' if all_ok else 'warning')

    def action_refresh_smp(self, notify=True):
        self.ensure_one()
        rows = self._fawtara_admin('GET', f'/api/v1/clients/{self.client_id}/smp') or []
        self.smp_ids = [Command.clear()] + [Command.create({
            'document_type': r.get('documentType'),
            'status': r.get('status') or 'PENDING',
            'last_http_status': r.get('lastHttpStatus') or 0,
            'last_error': r.get('lastError'),
            'registered_at': self._fawtara_dt(r.get('registeredAt')),
            'removed_at': self._fawtara_dt(r.get('removedAt')),
        }) for r in rows if r.get('documentType') in ('INVOICE', 'CREDIT_NOTE', 'SB_INVOICE', 'SB_CREDIT_NOTE')]
        return self._notify('SMP status refreshed', self.participant_id or '', 'info') if notify else True

    def action_remove_self_billing(self):
        """Remove the optional self-billing capabilities (mandatory ones stay)."""
        self.ensure_one()
        removed = []
        for doc in ('SB_INVOICE', 'SB_CREDIT_NOTE'):
            if self.smp_ids.filtered(lambda s: s.document_type == doc and s.status == 'REGISTERED'):
                self._fawtara_admin('DELETE', f'/api/v1/clients/{self.client_id}/smp/document-types/{doc}')
                removed.append(doc)
        self.write({'accept_sb_invoice': False, 'accept_sb_credit_note': False})
        self.action_refresh_smp(notify=False)
        self.message_post(body="Self-billing capabilities removed from SMP: %s" % (', '.join(removed) or 'none'))
        return True

    def action_deregister_smp(self):
        """Delete the participant from SMP / SML / Directory (relationship ended or SP switch)."""
        self.ensure_one()
        data = self._fawtara_admin('DELETE', f'/api/v1/clients/{self.client_id}/smp/deregister', timeout=120)
        if data.get('allOk'):
            self.write({'smp_registered': False})
        self.action_refresh_smp(notify=False)
        self.message_post(body=Markup('%s Deregistered %s from the Oman SMP.') % (
            '⚠️' if data.get('allOk') else '❌', data.get('participantId')))
        try:
            self.env['fawtara.relationship.request'].sudo()._sync_from_fawtara()
        except UserError:
            pass
        return True

    def action_view_relationships(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': f'Relationship Requests — {self.name}',
            'res_model': 'fawtara.relationship.request',
            'view_mode': 'list,form',
            'domain': [('vatin', '=', self.vatin)],
            'context': {'default_vatin': self.vatin, 'default_company_name': self.name,
                        'default_client_id': self.id},
        }

    def _notify(self, title, message, kind='info'):
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': title, 'message': message, 'type': kind, 'sticky': kind == 'warning'}}

    def action_suspend(self):
        """Suspend client — revokes all API keys."""
        self.ensure_one()
        config = self.env['ir.config_parameter'].sudo()
        base_url = config.get_param('fawtara.api_url')
        admin_key = config.get_param('fawtara.admin_api_key')

        try:
            url = f"{base_url}/api/v1/clients/{self.client_id}/suspend"
            resp = requests.post(url, headers={
                'X-API-Key': admin_key,
            }, timeout=15)

            if resp.status_code == 200:
                self.write({'status': 'SUSPENDED'})
                self.message_post(body="🚫 Client suspended. All API keys revoked.")
            else:
                raise UserError(f"Suspend failed: {resp.text}")

        except requests.exceptions.RequestException as e:
            raise UserError(f"Cannot reach Fawtara API: {str(e)}")

    def action_rotate_key(self):
        """Rotate production API key."""
        self.ensure_one()
        config = self.env['ir.config_parameter'].sudo()
        base_url = config.get_param('fawtara.api_url')
        admin_key = config.get_param('fawtara.admin_api_key')

        try:
            url = (f"{base_url}/api/v1/clients/{self.client_id}"
                   f"/apikey/rotate?environment=PRODUCTION")
            resp = requests.post(url, headers={
                'X-API-Key': admin_key,
            }, timeout=15)

            if resp.status_code == 200:
                data = resp.json()
                new_key = data.get('newApiKey')
                self.write({'production_api_key': new_key})
                self.message_post(
                    body="🔑 Production API key rotated. Share new key with client.")
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': 'API Key Rotated',
                        'message': f"New key: {new_key}",
                        'type': 'warning',
                        'sticky': True,
                    }
                }
            else:
                raise UserError(f"Key rotation failed: {resp.text}")

        except requests.exceptions.RequestException as e:
            raise UserError(f"Cannot reach Fawtara API: {str(e)}")