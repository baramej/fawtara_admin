import logging

import requests

from odoo import api, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class FawtaraApiMixin(models.AbstractModel):
    """Calls the Fawtara Spring Boot ADMIN API (fawtara.api_url + fawtara.admin_api_key)."""
    _name = 'fawtara.api.mixin'
    _description = 'Fawtara Admin API helper'

    @api.model
    def _fawtara_admin(self, method, path, payload=None, timeout=60, ok=(200, 201)):
        config = self.env['ir.config_parameter'].sudo()
        base = (config.get_param('fawtara.api_url') or '').rstrip('/')
        key = config.get_param('fawtara.admin_api_key')
        if not base or not key:
            raise UserError("Fawtara API URL / admin key not configured "
                            "(Settings → Technical → System Parameters: fawtara.api_url, fawtara.admin_api_key).")
        try:
            resp = requests.request(
                method, f"{base}{path}",
                headers={'X-API-Key': key, 'Content-Type': 'application/json'},
                json=payload, timeout=timeout)
        except requests.exceptions.RequestException as e:
            raise UserError(f"Cannot reach Fawtara API: {e}")

        if resp.status_code not in ok:
            msg = resp.text
            try:
                body = resp.json()
                msg = body.get('message') or body.get('error') or msg
            except ValueError:
                pass
            _logger.warning("Fawtara API %s %s → HTTP %s: %s", method, path, resp.status_code, msg)
            raise UserError(f"Fawtara API {method} {path} → HTTP {resp.status_code}: {msg}")

        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {}

    @api.model
    def _fawtara_dt(self, value):
        """Spring LocalDateTime (UTC) → Odoo Datetime string."""
        return str(value).replace('T', ' ')[:19] if value else False