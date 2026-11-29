# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

DELIVERY_MODES = [
    ('API', 'API (client pulls)'),
    ('ODOO', 'Odoo portal (push)'),
    ('WEBHOOK', 'Client webhook (push)'),
]


def _dt(v):
    from datetime import datetime
    try:
        return fields.Datetime.to_string(datetime.fromisoformat(str(v).replace('Z', '')[:26])) if v else False
    except ValueError:
        return False


class FawtaraReceivedMeta(models.Model):
    """Baramej back office view of received documents — amounts & status ONLY (confidentiality)."""
    _name = 'fawtara.received.meta'
    _description = 'Received document (metadata)'
    _order = 'received_at desc, id desc'

    _uuid_uniq = models.Constraint('UNIQUE(received_uuid)', 'Duplicate received document.')

    received_uuid = fields.Char(required=True, readonly=True, index=True)
    client_id = fields.Many2one('fawtara.client', readonly=True, index=True)
    fawtara_client_ref = fields.Char(string='Client ID', readonly=True)
    environment = fields.Char(readonly=True)
    doc_kind = fields.Char(readonly=True)
    sender_participant = fields.Char(string='Sender', readonly=True)
    currency_code = fields.Char(string='Currency', readonly=True)
    total_incl_tax = fields.Float(string='Total', digits=(18, 3), readonly=True)
    status = fields.Char(readonly=True)
    delivery_channel = fields.Char(readonly=True)
    delivery_confirmed = fields.Boolean(readonly=True)
    delivery_attempts = fields.Integer(readonly=True)
    last_push_error = fields.Text(readonly=True)
    mls_code = fields.Char(string='MLS', readonly=True)
    tax_status = fields.Char(readonly=True)
    business_status = fields.Char(readonly=True)
    received_at = fields.Datetime(readonly=True)

    @api.model
    def action_sync(self):
        api_mixin = self.env['fawtara.api.mixin']
        Client = self.env['fawtara.client'].sudo()
        page, count = 0, 0
        while page < 50:
            data = api_mixin._fawtara_admin('GET', f'/api/v1/admin/received?page={page}&size=200', None) or {}
            items = data.get('items') or []
            for it in items:
                client = Client.search([('client_id', '=', it.get('clientId'))], limit=1) if it.get('clientId') else Client
                vals = {
                    'received_uuid': it.get('receivedUuid'),
                    'client_id': client.id or False,
                    'fawtara_client_ref': it.get('clientId'),
                    'environment': it.get('environment'),
                    'doc_kind': it.get('docKind'),
                    'sender_participant': it.get('senderParticipant'),
                    'currency_code': it.get('currencyCode'),
                    'total_incl_tax': float(it.get('totalInclTax') or 0),
                    'status': it.get('status'),
                    'delivery_channel': it.get('deliveryChannel'),
                    'delivery_confirmed': bool(it.get('deliveryConfirmed')),
                    'delivery_attempts': int(it.get('deliveryAttempts') or 0),
                    'last_push_error': it.get('lastPushError'),
                    'mls_code': it.get('mlsCode'),
                    'tax_status': it.get('taxStatus'),
                    'business_status': it.get('businessStatus'),
                    'received_at': _dt(it.get('receivedAt')),
                }
                rec = self.sudo().search([('received_uuid', '=', vals['received_uuid'])], limit=1)
                rec.write(vals) if rec else self.sudo().create(vals)
                count += 1
            if len(items) < 200:
                break
            page += 1
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': 'Received documents', 'message': f'{count} synced', 'type': 'success'}}

    @api.model
    def _cron_sync(self):
        try:
            self.action_sync()
        except Exception as e:  # noqa: BLE001
            _logger.warning('Received metadata sync failed: %s', e)


class FawtaraClientInboundMode(models.Model):
    _inherit = 'fawtara.client'

    inbound_delivery_mode = fields.Selection(DELIVERY_MODES, string='Received invoices delivery',
                                             default='API', tracking=True)

    def _set_inbound_mode(self, mode):
        for rec in self:
            self.env['fawtara.api.mixin']._fawtara_admin(
                'PUT', f'/api/v1/admin/received/settings/{rec.client_id}', {'mode': mode})
            rec.inbound_delivery_mode = mode
            rec.message_post(body=f'Received-invoice delivery set to {dict(DELIVERY_MODES)[mode]}')

    def action_inbound_mode_odoo(self):
        self._set_inbound_mode('ODOO')

    def action_inbound_mode_api(self):
        self._set_inbound_mode('API')