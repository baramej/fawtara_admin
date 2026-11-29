import logging

from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

SMP_DOC_TYPES = [
    ('INVOICE', 'Invoice (mandatory)'),
    ('CREDIT_NOTE', 'Credit Note (mandatory)'),
    ('SB_INVOICE', 'Self-Billing Invoice'),
    ('SB_CREDIT_NOTE', 'Self-Billing Credit Note'),
]

REQUEST_TYPES = [
    ('CONNECT', 'Connect (new taxpayer)'),
    ('SWITCH_IN', 'Switch in (from another SP)'),
    ('DISCONNECT', 'Disconnect'),
    ('SWITCH_OUT', 'Switch out (to another SP)'),
]

REQUEST_STATUS = [
    ('DRAFT', 'Draft'),
    ('OPEN', 'Open'),
    ('ACCEPTED', 'Accepted'),
    ('COMPLETED', 'Completed'),
    ('OVERDUE', 'Overdue'),
    ('WITHDRAWN', 'Withdrawn'),
]


class FawtaraClientSmp(models.Model):
    """Mirror of Spring client_smp_registrations — refreshed from the API."""
    _name = 'fawtara.client.smp'
    _description = 'Client SMP Capability'
    _order = 'id'

    client_id = fields.Many2one('fawtara.client', required=True, ondelete='cascade', index=True)
    document_type = fields.Selection(SMP_DOC_TYPES, required=True)
    status = fields.Selection([
        ('PENDING', 'Pending'),
        ('REGISTERED', 'Registered'),
        ('FAILED', 'Failed'),
        ('REMOVED', 'Removed'),
    ], required=True, default='PENDING')
    last_http_status = fields.Integer(string='HTTP')
    last_error = fields.Text(string='Error')
    registered_at = fields.Datetime()
    removed_at = fields.Datetime()


class FawtaraRelationshipRequest(models.Model):
    """Fawtara Portal taxpayer ↔ SP relationship request (SA §3.2/§3.4) — SLA-tracked."""
    _name = 'fawtara.relationship.request'
    _description = 'Fawtara Portal Relationship Request'
    _inherit = ['mail.thread', 'fawtara.api.mixin']
    _order = 'due_at asc, received_at desc, id desc'

    name = fields.Char(compute='_compute_name', store=True)
    request_id = fields.Char(string='Fawtara Request ID', readonly=True, copy=False, index=True)
    client_id = fields.Many2one('fawtara.client', string='Client', tracking=True)
    vatin = fields.Char(string='VATIN', required=True, tracking=True)
    company_name = fields.Char(string='Company', tracking=True)
    request_type = fields.Selection(REQUEST_TYPES, required=True, default='CONNECT', tracking=True)
    status = fields.Selection(REQUEST_STATUS, default='DRAFT', required=True, tracking=True, index=True)
    portal_reference = fields.Char(string='Portal Reference', tracking=True)
    received_at = fields.Datetime(default=fields.Datetime.now, required=True)
    accepted_at = fields.Datetime(readonly=True)
    due_at = fields.Datetime(string='SLA Deadline', readonly=True, tracking=True)
    completed_at = fields.Datetime(readonly=True)
    warned_at = fields.Datetime(readonly=True)
    notes = fields.Text()

    deadline_state = fields.Selection([
        ('none', '—'),
        ('on_time', 'On time'),
        ('due_soon', 'Due ≤ 24 h'),
        ('overdue', 'Overdue'),
        ('done', 'Done'),
    ], compute='_compute_deadline', string='Deadline')
    hours_left = fields.Float(compute='_compute_deadline', digits=(16, 1))

    @api.depends('request_type', 'vatin', 'company_name')
    def _compute_name(self):
        labels = dict(REQUEST_TYPES)
        for r in self:
            r.name = f"{labels.get(r.request_type, r.request_type)} · {r.vatin or ''}" \
                     + (f" · {r.company_name}" if r.company_name else '')

    @api.depends('status', 'due_at')
    def _compute_deadline(self):
        now = fields.Datetime.now()
        for r in self:
            r.hours_left = 0.0
            if r.status in ('COMPLETED', 'WITHDRAWN'):
                r.deadline_state = 'done'
            elif r.status == 'OVERDUE' or (r.due_at and r.due_at < now):
                r.deadline_state = 'overdue'
            elif not r.due_at:
                r.deadline_state = 'none'
            else:
                r.hours_left = (r.due_at - now).total_seconds() / 3600.0
                r.deadline_state = 'due_soon' if r.hours_left <= 24 else 'on_time'

    @api.onchange('vatin')
    def _onchange_vatin(self):
        if self.vatin:
            client = self.env['fawtara.client'].search([('vatin', '=', self.vatin)], limit=1)
            if client:
                self.client_id = client
                self.company_name = self.company_name or client.name

    # ── Spring sync ───────────────────────────────────────────────

    def _apply_remote(self, data):
        self.ensure_one()
        client = self.env['fawtara.client'].search(
            [('client_id', '=', data.get('clientId'))], limit=1) if data.get('clientId') else False
        if not client and data.get('vatin'):
            client = self.env['fawtara.client'].search([('vatin', '=', data['vatin'])], limit=1)
        vals = {
            'request_id': data.get('requestId'),
            'vatin': data.get('vatin'),
            'company_name': data.get('companyName') or self.company_name,
            'request_type': data.get('requestType'),
            'status': data.get('status'),
            'portal_reference': data.get('portalReference'),
            'received_at': self._fawtara_dt(data.get('receivedAt')) or self.received_at,
            'accepted_at': self._fawtara_dt(data.get('acceptedAt')),
            'due_at': self._fawtara_dt(data.get('dueAt')),
            'completed_at': self._fawtara_dt(data.get('completedAt')),
            'warned_at': self._fawtara_dt(data.get('warnedAt')),
            'notes': data.get('notes') or self.notes,
        }
        if client:
            vals['client_id'] = client.id
        self.write(vals)

    def action_submit(self):
        for r in self:
            if r.status != 'DRAFT':
                raise UserError("Only draft requests can be submitted.")
            data = r._fawtara_admin('POST', '/api/v1/relationship-requests', {
                'vatin': r.vatin,
                'companyName': r.company_name or '',
                'requestType': r.request_type,
                'receivedAt': fields.Datetime.to_string(r.received_at).replace(' ', 'T') if r.received_at else None,
                'portalReference': r.portal_reference or '',
                'notes': r.notes or '',
            })
            r._apply_remote(data)
            r.message_post(body="Submitted to Fawtara.")

    def action_accept(self):
        """Record that the request was accepted on the Fawtara Portal — starts the 3-working-day clock."""
        for r in self:
            r._apply_remote(r._fawtara_admin('POST', f'/api/v1/relationship-requests/{r.request_id}/accept'))
            r.message_post(body=Markup("Accepted — SMP registration due by <b>%s</b>.") %
                           fields.Datetime.to_string(r.due_at))

    def action_withdraw(self):
        for r in self:
            if not r.request_id:
                r.status = 'WITHDRAWN'
                continue
            r._apply_remote(r._fawtara_admin('POST', f'/api/v1/relationship-requests/{r.request_id}/withdraw',
                                             {'reason': 'Withdrawn in Odoo by %s' % self.env.user.name}))

    def action_register_client(self):
        self.ensure_one()
        if not self.client_id:
            return {
                'type': 'ir.actions.act_window',
                'res_model': 'fawtara.onboard.wizard',
                'view_mode': 'form',
                'target': 'new',
                'context': {'default_vatin': self.vatin, 'default_company_name': self.company_name,
                            'default_relationship_request_id': self.id},
            }
        self.client_id.action_register_smp()
        self.action_refresh()
        return True

    def action_deregister_client(self):
        self.ensure_one()
        if not self.client_id:
            raise UserError("No Fawtara client linked to this VATIN.")
        self.client_id.action_deregister_smp()
        self.action_refresh()
        return True

    def action_refresh(self):
        self.env['fawtara.relationship.request'].sudo()._sync_from_fawtara()

    @api.model
    def _sync_from_fawtara(self):
        rows = self._fawtara_admin('GET', '/api/v1/relationship-requests') or []
        for data in rows:
            rec = self.search([('request_id', '=', data.get('requestId'))], limit=1)
            if not rec:
                rec = self.create({'vatin': data.get('vatin'), 'request_type': data.get('requestType'),
                                   'status': data.get('status')})
            rec._apply_remote(data)
        return True

    @api.model
    def _cron_sync_from_fawtara(self):
        try:
            self._sync_from_fawtara()
        except Exception as e:  # noqa: BLE001 — cron must never crash
            _logger.warning("Relationship request sync failed: %s", e)