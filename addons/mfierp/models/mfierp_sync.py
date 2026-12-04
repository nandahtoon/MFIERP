# SPDX-License-Identifier: LGPL-3.0-or-later
from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from ..services.operations import RESOURCES


class MfierpSync(models.Model):
    _name = "mfierp.sync"
    _description = "Fineract Resource Synchronization Status"
    _order = "backend_id, resource"
    _check_company_auto = True

    backend_id = fields.Many2one("mfierp.backend", string="Connection", required=True, readonly=True,
        ondelete="restrict", check_company=True, index=True)
    company_id = fields.Many2one(related="backend_id.company_id", store=True, index=True)
    resource = fields.Selection([(key, label) for key, (_path, label) in RESOURCES.items()], required=True, readonly=True)
    state = fields.Selection([("new", "Not Refreshed"), ("success", "Complete"),
        ("failed", "Failed")], default="new", required=True, readonly=True)
    last_attempt_at = fields.Datetime(readonly=True)
    last_success_at = fields.Datetime(readonly=True)
    last_failure_at = fields.Datetime(readonly=True)
    last_success_count = fields.Integer(string="Rows in Last Successful Read", readonly=True)
    last_duration = fields.Float(string="Last Attempt Duration (seconds)", digits=(12, 3), readonly=True)
    failure_count = fields.Integer(string="Failed Attempts", readonly=True)
    error_class = fields.Selection([("configuration", "Connection Configuration"), ("invalid_data", "Invalid Remote Data"),
        ("authorization", "Remote Authorization"), ("rate_limited", "Remote Rate Limit"),
        ("remote_http", "Remote HTTP Failure"), ("remote_read", "Remote Read Failure")], readonly=True)
    http_status = fields.Integer(string="Remote HTTP Status", readonly=True)

    _resource_unique = models.Constraint("UNIQUE(backend_id, resource)", "Resource status must be unique per connection.")

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            raise AccessError(_("Synchronization status is maintained by the connection workflow."))
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su:
            raise AccessError(_("Synchronization status is read-only."))
        return super().write(vals)

    def unlink(self):
        if not self.env.su:
            raise AccessError(_("Synchronization status cannot be deleted manually."))
        return super().unlink()

    @api.model
    def _for_resource(self, backend, resource):
        backend.ensure_one()
        backend.check_access("read")
        if resource not in RESOURCES:
            raise ValueError("Unsupported synchronization resource.")
        statuses = self.sudo()
        status = statuses.search([("backend_id", "=", backend.id), ("resource", "=", resource)], limit=1)
        return status or statuses.create({"backend_id": backend.id, "resource": resource})

    def _record_success(self, attempted_at, duration, count):
        self.ensure_one()
        self.sudo().write({"state": "success", "last_attempt_at": attempted_at,
            "last_success_at": fields.Datetime.now(), "last_success_count": count,
            "last_duration": duration, "error_class": False, "http_status": 0})

    def _record_failure(self, attempted_at, duration, error_class, http_status=0):
        self.ensure_one()
        if error_class not in dict(self._fields["error_class"].selection):
            raise ValueError("Unsupported synchronization failure category.")
        # Only fixed categories/status codes are retained, never exception text,
        # response bodies, customer data, URLs or deployment credentials.
        self.sudo().write({"state": "failed", "last_attempt_at": attempted_at,
            "last_failure_at": fields.Datetime.now(), "last_duration": duration,
            "error_class": error_class, "http_status": http_status,
            "failure_count": self.failure_count + 1})
