# SPDX-License-Identifier: LGPL-3.0-or-later
import os
import re
from time import monotonic

from psycopg2.errors import LockNotAvailable

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from ..services.fineract import FineractClient, FineractDataError, FineractError, validate_url
from ..services.operations import RESOURCES


class MfierpBackend(models.Model):
    _name = "mfierp.backend"
    _description = "Fineract Connection"
    _check_company_auto = True

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    base_url = fields.Char(required=True, help="HTTPS base URL ending in /fineract-provider/api/v1")
    tenant = fields.Char(required=True, default="default")
    environment = fields.Selection([("development", "Development / Contract"), ("staging", "Canonical Staging"),
        ("production", "Production — Writes Blocked")], required=True, default="development")
    mutation_enabled = fields.Boolean(default=False, groups="mfierp.group_manager",
        help="Enable only for an approved synthetic development/staging acceptance lane. Production dispatch is blocked.")
    expected_version = fields.Char(groups="mfierp.group_manager", help="Exact version from Fineract actuator/info.")
    expected_commit = fields.Char(groups="mfierp.group_manager", help="Exact 40-character Fineract Git commit from actuator/info.")
    observed_version = fields.Char(readonly=True)
    observed_commit = fields.Char(readonly=True)
    verified_at = fields.Datetime(readonly=True)
    credential_prefix = fields.Char(required=True, default="MFIERP_DEFAULT",
        groups="mfierp.group_manager", help="Environment prefix; reads <PREFIX>_USERNAME and <PREFIX>_PASSWORD")
    timeout = fields.Integer(default=30, required=True)
    sync_enabled = fields.Boolean(default=False, help="Enable scheduled read synchronization for this connection.")
    last_sync = fields.Datetime(readonly=True)
    sync_status = fields.Char(readonly=True)
    record_ids = fields.One2many("mfierp.record", "backend_id")
    sync_ids = fields.One2many("mfierp.sync", "backend_id", readonly=True, groups="mfierp.group_manager")

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su and any({"last_sync", "sync_status"} & vals.keys() for vals in vals_list):
            raise AccessError(_("Synchronization metadata is maintained by the connection workflow."))
        return super().create(vals_list)

    @api.constrains("base_url", "tenant", "credential_prefix", "timeout")
    def _check_configuration(self):
        for backend in self:
            try:
                validate_url(backend.base_url)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", backend.tenant or ""):
                raise ValidationError(_("Use a valid Fineract tenant identifier."))
            if not re.fullmatch(r"MFIERP_[A-Z0-9_]{1,80}", backend.credential_prefix or ""):
                raise ValidationError(_("Credential prefix must start with MFIERP_ and use uppercase letters, digits or underscores."))
            if not 5 <= backend.timeout <= 120:
                raise ValidationError(_("Timeout must be between 5 and 120 seconds."))

    def write(self, vals):
        if not self.env.su and {"last_sync", "sync_status"} & vals.keys():
            raise AccessError(_("Synchronization metadata is read-only."))
        if {"company_id", "base_url", "tenant", "environment", "expected_version", "expected_commit"} & vals.keys():
            self.check_access("write")
            for backend in self.sorted("id"):
                # Check history only after acquiring the same connection lock as
                # sync; a queued write must not repoint a newly used connection.
                backend._lock_connection()
                if (self.env["mfierp.record"].sudo().search_count([("backend_id", "=", backend.id)])
                        or self.env["mfierp.command"].sudo().search_count([("backend_id", "=", backend.id)])
                        or self.env["mfierp.datatable"].sudo().search_count([("backend_id", "=", backend.id)])
                        or self.env["mfierp.sync"].sudo().search_count([("backend_id", "=", backend.id)])):
                    raise UserError(_("Create a new connection to change company, URL, tenant, environment or runtime pin after use."))
        return super().write(vals)

    def _lock_connection(self):
        self.ensure_one()
        self.check_access("read")
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("SELECT id FROM mfierp_backend WHERE id = %s FOR UPDATE NOWAIT", [self.id])
        except LockNotAvailable as exc:
            raise UserError(_("This connection is busy. Wait for its synchronization or configuration change to finish.")) from exc
        self.invalidate_recordset()

    def _client(self):
        self.ensure_one()
        if not self.active:
            raise UserError(_("This Fineract connection is archived."))
        prefix = self.sudo().credential_prefix
        try:
            return FineractClient(self.base_url, self.tenant,
                os.environ.get(f"{prefix}_USERNAME"), os.environ.get(f"{prefix}_PASSWORD"), self.timeout)
        except ValueError as exc:
            raise UserError(_("Check the connection URL, tenant and deployment credentials.")) from exc

    def action_test_connection(self):
        self.ensure_one()
        self.check_access("read")
        if not self.env.user.has_group("mfierp.group_manager"):
            raise AccessError(_("Only MFIERP administrators can test connections."))
        try:
            client = self._client()
            self._verify_runtime(client, require_pin=False)
            client.request("GET", "offices")
        except FineractError as exc:
            raise UserError(str(exc)) from exc
        return {"type": "ir.actions.client", "tag": "display_notification", "params": {
            "title": _("Fineract connection verified"), "message": _("Office API is reachable."), "type": "success"}}

    def _verify_runtime(self, client, require_pin=True):
        self.ensure_one()
        info = client.info()
        if not isinstance(info, dict):
            raise UserError(_("Fineract runtime provenance is unavailable."))
        git = info.get("git") or {}
        version = (git.get("build") or {}).get("version") or (info.get("build") or {}).get("version")
        commit = ((git.get("commit") or {}).get("id") or {}).get("full")
        if not isinstance(version, str) or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise UserError(_("Fineract must expose a version and full commit in actuator/info."))
        self.sudo().write({"observed_version": version, "observed_commit": commit, "verified_at": fields.Datetime.now()})
        # A version/commit match alone cannot attest a reproducible build.
        # Fineract git info normally publishes dirty as a bool or string.
        dirty = git.get("dirty")
        clean = dirty is False or (isinstance(dirty, str) and dirty.lower() == "false")
        if require_pin and not clean:
            raise UserError(_("A clean Fineract build (git.dirty=false) must be attested before dispatch."))
        pin = self.sudo()
        if require_pin and (not pin.expected_version or not pin.expected_commit):
            raise UserError(_("An administrator must pin the verified Fineract version and commit before dispatch."))
        if pin.expected_version and pin.expected_version != version:
            raise UserError(_("The Fineract version differs from the reviewed connection pin."))
        if pin.expected_commit and pin.expected_commit != commit:
            raise UserError(_("The Fineract commit differs from the reviewed connection pin."))

    def action_sync(self):
        self.ensure_one()
        self.check_access("read")
        if not self.env.user.has_group("mfierp.group_manager"):
            raise AccessError(_("Only MFIERP administrators can synchronize connections."))
        result = self._sync()
        return {"type": "ir.actions.client", "tag": "display_notification", "params": {
            "title": _("Portfolio Synchronization"),
            "message": _("%s resources read successfully; %s failed. Review the per-resource status on this connection.",
                result["succeeded"], result["failed"]),
            "type": "warning" if result["failed"] else "success", "sticky": bool(result["failed"])}}

    def _sync(self):
        self.ensure_one()
        self._lock_connection()
        statuses = self.env["mfierp.sync"]
        try:
            client = self._client()
        except UserError:
            attempted_at = fields.Datetime.now()
            for kind in RESOURCES:
                statuses._for_resource(self, kind)._record_failure(attempted_at, 0, "configuration")
            self.sudo().write({"sync_status": _("No resources read: check connection configuration. Previous snapshots retained.")})
            return {"succeeded": 0, "failed": len(RESOURCES), "rows": 0}
        count = succeeded = failed = 0
        for kind, (path, _label) in RESOURCES.items():
            status = statuses._for_resource(self, kind)
            attempted_at, started = fields.Datetime.now(), monotonic()
            rows = 0
            try:
                # The resource is atomic: a later-page error discards all rows
                # from this attempt, while other resources can still commit.
                with self.env.cr.savepoint():
                    for page in client.pages(path):
                        for row in page:
                            self.env["mfierp.record"]._upsert(self, kind, row)
                            rows += 1
            except FineractDataError:
                status._record_failure(attempted_at, max(0, monotonic() - started), "invalid_data")
                failed += 1
            except FineractError as exc:
                code = exc.status if type(exc.status) is int and 100 <= exc.status <= 599 else 0
                category = "authorization" if code in {401, 403} else "rate_limited" if code == 429 else "remote_http" if code else "remote_read"
                status._record_failure(attempted_at, max(0, monotonic() - started), category, code)
                failed += 1
            except (TypeError, ValueError):
                status._record_failure(attempted_at, max(0, monotonic() - started), "invalid_data")
                failed += 1
            else:
                status._record_success(attempted_at, max(0, monotonic() - started), rows)
                succeeded += 1
                count += rows
        values = {"sync_status": _("%s resources read; %s failed; %s rows processed in successful reads.", succeeded, failed, count)}
        if not failed:
            values["last_sync"] = fields.Datetime.now()
        self.sudo().write(values)
        return {"succeeded": succeeded, "failed": failed, "rows": count}

    @api.model
    def _cron_sync(self):
        for backend in self.sudo().search([("sync_enabled", "=", True)]):
            try:
                with self.env.cr.savepoint():
                    backend._sync()
            except UserError:
                # A busy connection has an active worker; do not overwrite its
                # status or turn a lock conflict into an unbounded retry loop.
                continue
