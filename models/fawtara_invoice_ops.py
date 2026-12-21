# -*- coding: utf-8 -*-
from odoo import fields, models


class FawtaraInvoiceOpWizard(models.TransientModel):
    _name = 'fawtara.invoice.op.wizard'
    _description = 'Hold / cancel an invoice'

    invoice_id = fields.Many2one('fawtara.invoice', required=True, readonly=True)
    operation = fields.Selection([('hold', 'Put on hold'), ('cancel', 'Cancel')], required=True, readonly=True)
    reason = fields.Text(required=True)

    def action_confirm(self):
        self.ensure_one()
        res = self.invoice_id._ops_call(self.operation, {'reason': self.reason})
        res['params']['next'] = {'type': 'ir.actions.act_window_close'}
        return res