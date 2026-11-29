from odoo import models, fields


class FawtaraInvoiceFinding(models.Model):
    _name = 'fawtara.invoice.finding'
    _description = 'Fawtara Invoice Finding (validation error / MLS reason)'
    _order = 'id'

    invoice_id = fields.Many2one('fawtara.invoice', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='invoice_id.company_id', store=True, index=True)
    source = fields.Char(string='Source')            # BUSINESS / PINT / TDD / MLS_C3 / MLS_C5 / AS4 / SYSTEM
    severity = fields.Selection([
        ('ERROR', 'Error'), ('WARNING', 'Warning'), ('INFO', 'Info'),
    ], string='Severity')
    rule_id = fields.Char(string='Rule')
    status_reason_code = fields.Char(string='Reason Code')
    message = fields.Text(string='Message')
    location = fields.Char(string='Location')
    transmission_id = fields.Char(string='Transmission')
    created_at = fields.Datetime(string='At')


class FawtaraInvoiceEvent(models.Model):
    _name = 'fawtara.invoice.event'
    _description = 'Fawtara Invoice Timeline Event'
    _order = 'created_at, id'

    invoice_id = fields.Many2one('fawtara.invoice', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='invoice_id.company_id', store=True, index=True)
    event_type = fields.Char(string='Event')
    from_status = fields.Char(string='From')
    to_status = fields.Char(string='To')
    actor = fields.Char(string='By')
    detail = fields.Text(string='Detail')
    created_at = fields.Datetime(string='At')


class FawtaraInvoiceTransmission(models.Model):
    _name = 'fawtara.invoice.transmission'
    _description = 'Fawtara Peppol Transmission'
    _order = 'created_at, id'

    invoice_id = fields.Many2one('fawtara.invoice', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='invoice_id.company_id', store=True, index=True)
    transmission_id = fields.Char(string='Transmission ID')
    direction = fields.Char(string='Direction')
    doc_kind = fields.Char(string='Document')
    tdd_type = fields.Char(string='TDD Type')
    attempt = fields.Integer(string='Attempt')
    status = fields.Char(string='Status')
    sender_id = fields.Char(string='Sender')
    receiver_id = fields.Char(string='Receiver')
    counterpart_ap = fields.Char(string='Remote AP')
    mls_code = fields.Selection([
        ('AP', 'AP — Accepted, confirmed'),
        ('AB', 'AB — Accepted'),
        ('RE', 'RE — Rejected'),
    ], string='MLS')
    sent_at = fields.Datetime(string='Sent')
    mls_due_at = fields.Datetime(string='MLS Due')
    mls_received_at = fields.Datetime(string='MLS Received')
    error_detail = fields.Text(string='Error')
    created_at = fields.Datetime(string='Created')