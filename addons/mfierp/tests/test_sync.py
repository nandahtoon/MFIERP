# SPDX-License-Identifier: LGPL-3.0-or-later
from unittest.mock import MagicMock, patch

from psycopg2.errors import LockNotAvailable

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from ..services.fineract import FineractError
from ..services.operations import RESOURCES
from .test_workflows import TestMfierpWorkflows


@tagged("post_install", "-at_install")
class TestResourceSync(TestMfierpWorkflows):
    def _refresh(self, pages):
        with patch("odoo.addons.mfierp.models.mfierp_backend.MfierpBackend._client") as client:
            client.return_value.pages.side_effect = pages
            result = self.backend.with_user(self.manager).action_sync()
            self.assertEqual(client.call_count, 1)
            self.assertEqual(client.return_value.request.call_count, 0)
        return result

    def _status(self, resource, backend=None):
        return self.env["mfierp.sync"].search([
            ("backend_id", "=", (backend or self.backend).id), ("resource", "=", resource)])

    @staticmethod
    def _one_page(path):
        return iter([[{"id": 1001, "name": "Synthetic " + path}]])

    def test_each_success_has_its_own_freshness_and_aggregate_success(self):
        result = self._refresh(self._one_page)
        self.assertEqual(result["params"]["type"], "success")
        self.assertTrue(self.backend.last_sync)
        statuses = self.backend.sync_ids
        self.assertEqual(set(statuses.mapped("resource")), set(RESOURCES))
        for status in statuses:
            self.assertEqual(status.state, "success")
            self.assertTrue(status.last_attempt_at)
            self.assertTrue(status.last_success_at)
            self.assertFalse(status.last_failure_at)
            self.assertEqual(status.last_success_count, 1)
            self.assertGreaterEqual(status.last_duration, 0)
            self.assertFalse(status.error_class)
        self.assertEqual(statuses, self.env["mfierp.sync"].search([("backend_id", "=", self.backend.id)]))

    def test_later_page_failure_rolls_back_only_its_resource(self):
        old = self.env["mfierp.record"]._upsert(self.backend, "client", {"id": 101, "displayName": "Old client"})

        def pages(path):
            if path != "clients":
                yield [{"id": 1001, "name": "Healthy " + path}]
                return
            yield [{"id": 101, "displayName": "Uncommitted replacement"}, {"id": 202, "displayName": "Uncommitted new"}]
            raise FineractError("private response or credential must not be retained", status=403)

        result = self._refresh(pages)
        old.invalidate_recordset()
        self.assertEqual(old.name, "Old client")
        self.assertFalse(self.env["mfierp.record"].search([
            ("backend_id", "=", self.backend.id), ("kind", "=", "client"), ("remote_id", "=", 202)]))
        self.assertTrue(self.env["mfierp.record"].search([
            ("backend_id", "=", self.backend.id), ("kind", "=", "office"), ("remote_id", "=", 1001)]))
        status = self._status("client")
        self.assertEqual(status.state, "failed")
        self.assertEqual(status.error_class, "authorization")
        self.assertEqual(status.http_status, 403)
        self.assertFalse(status.last_success_at)
        self.assertEqual(status.last_success_count, 0)
        self.assertTrue(status.last_failure_at)
        self.assertEqual(status.failure_count, 1)
        self.assertFalse(self.backend.last_sync)
        self.assertEqual(result["params"]["type"], "warning")
        self.assertNotIn("private", self.backend.sync_status)

    def test_failure_retains_last_success_and_successful_count(self):
        self._refresh(self._one_page)
        status = self._status("client")
        old_success = status.last_success_at
        old_all = fields.Datetime.subtract(fields.Datetime.now(), days=1)
        self.backend.write({"last_sync": old_all})

        def rate_limited(path):
            if path == "clients":
                raise FineractError("customer-private rate-limit body", status=429)
            return self._one_page(path)

        self._refresh(rate_limited)
        self.assertEqual(status.state, "failed")
        self.assertEqual(status.error_class, "rate_limited")
        self.assertEqual(status.http_status, 429)
        self.assertEqual(status.last_success_at, old_success)
        self.assertEqual(status.last_success_count, 1)
        self.assertEqual(self.backend.last_sync, old_all)
        self.assertEqual(self._status("office").state, "success")

    def test_configuration_failure_records_truthful_status_without_exception_text(self):
        with patch("odoo.addons.mfierp.models.mfierp_backend.MfierpBackend._client",
                side_effect=UserError("Synthetic password and private deployment details")):
            result = self.backend.with_user(self.manager).action_sync()
        self.assertEqual(result["params"]["type"], "warning")
        self.assertEqual(len(self.backend.sync_ids), len(RESOURCES))
        self.assertEqual(set(self.backend.sync_ids.mapped("error_class")), {"configuration"})
        self.assertEqual(set(self.backend.sync_ids.mapped("state")), {"failed"})
        self.assertFalse(self.backend.last_sync)
        self.assertNotIn("password", self.backend.sync_status)

    def test_malformed_remote_rows_are_isolated_and_classified(self):
        for row in ({"id": True}, {"id": 0}, {"id": -1}, {"id": "1"},
                {"id": 11, "currency": ["private"]}, {"id": 11, "summary": "private"},
                {"id": 11, "timeline": []}, {"id": 11, "status": []}):
            with self.subTest(row=row):
                result = self._refresh(lambda path, invalid=row: iter([[invalid]]) if path == "clients" else iter([[]]))
                status = self._status("client")
                self.assertEqual(status.error_class, "invalid_data")
                self.assertFalse(status.last_success_at)
                self.assertEqual(result["params"]["type"], "warning")
                self.assertEqual(self._status("office").state, "success")
        self.assertFalse(self.env["mfierp.record"].search([
            ("backend_id", "=", self.backend.id), ("kind", "=", "client")]))

    def test_empty_lists_keep_history_and_list_reads_keep_financial_detail_age(self):
        self.loan.write({"outstanding": 25,
            "financial_details_at": fields.Datetime.subtract(fields.Datetime.now(), days=2)})
        old_details = self.loan.financial_details_at
        self.loan._replace_lines({"transactions": [{"id": 99, "date": [2026, 11, 18], "amount": 10}]})
        old_lines = self.loan.line_ids
        self._refresh(lambda path: iter([[{"id": 7, "accountNo": "LN-7"}]]) if path == "loans" else iter([[]]))
        self.assertEqual(self.loan.financial_details_at, old_details)
        self.assertEqual(self.loan.outstanding, 25)
        self.assertEqual(self.loan.line_ids, old_lines)
        self.assertEqual(self._status("client").last_success_count, 0)
        self.assertTrue(self._status("client").last_success_at)
        self._refresh(lambda _path: iter([[]]))
        self.assertTrue(self.loan.exists())
        self.assertEqual(self.loan.line_ids, old_lines)

    def test_status_and_metadata_cannot_be_forged_through_normal_rpc(self):
        self._refresh(self._one_page)
        status = self._status("client")
        for action in (lambda: status.with_user(self.manager).write({"state": "success"}),
                lambda: status.with_user(self.manager).unlink(),
                lambda: self.env["mfierp.sync"].with_user(self.manager).create({"backend_id": self.backend.id, "resource": "client"}),
                lambda: self.backend.with_user(self.manager).write({"last_sync": fields.Datetime.now()}),
                lambda: self.backend.with_user(self.manager).write({"sync_status": "Forged success"}),
                lambda: self.backend.with_user(self.manager).write({"sync_ids": [Command.update(status.id, {"state": "success"})]})):
            with self.assertRaises(AccessError):
                action()
        with self.assertRaises(AccessError):
            status.with_user(self.reader).read(["state"])
        with self.assertRaises(AccessError):
            self.backend.with_user(self.reader).read(["sync_ids"])
        with self.assertRaises(AccessError):
            self.backend.with_user(self.reader).action_sync()
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            self.env["mfierp.backend"].with_user(self.manager).create({"name": "Injected status",
                "base_url": "https://injection.example/fineract-provider/api/v1",
                "sync_ids": [Command.create({"resource": "client", "state": "success"})]})
        with self.assertRaises(AccessError):
            self.env["mfierp.backend"].with_user(self.manager).create({"name": "Forged metadata",
                "base_url": "https://injection.example/fineract-provider/api/v1", "sync_status": "Forged success"})
        fresh = self.env["mfierp.backend"].create({"name": "Different status connection",
            "base_url": "https://different.example/fineract-provider/api/v1"})
        other_status = self.env["mfierp.sync"]._for_resource(fresh, "client")
        with self.assertRaises(AccessError):
            self.backend.with_user(self.manager).write({"sync_ids": [Command.link(other_status.id)]})
        self.assertEqual(other_status.backend_id, fresh)

    def test_company_boundary_and_identity_freeze_with_status_history_only(self):
        fresh = self.env["mfierp.backend"].create({"name": "Status-only connection",
            "base_url": "https://fresh.example/fineract-provider/api/v1", "tenant": "initial"})
        status = self.env["mfierp.sync"]._for_resource(fresh, "client")
        self.assertEqual(status, self.env["mfierp.sync"]._for_resource(fresh, "client"))
        self.assertFalse(fresh.record_ids)
        for values in ({"tenant": "different"}, {"base_url": "https://changed.example/fineract-provider/api/v1"},
                {"expected_commit": "b" * 40}, {"company_id": self.other_company.id}):
            with self.assertRaises(UserError):
                fresh.with_user(self.manager).write(values)
        self.assertEqual(fresh.tenant, "initial")
        hidden = self.env["mfierp.sync"]._for_resource(self.other_backend, "client")
        self.assertFalse(self.env["mfierp.sync"].with_user(self.manager).search([("id", "=", hidden.id)]))
        with self.assertRaises(AccessError):
            hidden.with_user(self.manager).read(["state"])
        with self.assertRaises(AccessError):
            self.other_backend.with_user(self.manager).action_sync()

    def test_busy_connection_does_no_remote_work_or_status_writes(self):
        cursor_class = type(self.env.cr)
        original_execute = cursor_class.execute

        def busy(cursor, query, *args, **kwargs):
            if isinstance(query, str) and query.startswith("SELECT id FROM mfierp_backend WHERE"):
                raise LockNotAvailable("synthetic busy connection")
            return original_execute(cursor, query, *args, **kwargs)

        with patch.object(cursor_class, "execute", new=busy), patch(
                "odoo.addons.mfierp.models.mfierp_backend.MfierpBackend._client") as client:
            with self.assertRaisesRegex(UserError, "busy"):
                self.backend.with_user(self.manager).action_sync()
            client.assert_not_called()
        self.assertFalse(self.backend.sync_ids)
        self.assertFalse(self.backend.sync_status)

    def test_cron_configuration_failure_does_not_block_another_connection(self):
        self.backend.sync_enabled = True
        self.other_backend.sync_enabled = True
        backend_class = type(self.backend)
        empty_client = MagicMock()
        empty_client.pages.side_effect = lambda _path: iter([[]])

        def client_for(backend):
            if backend == self.backend:
                raise UserError("private connection configuration")
            return empty_client

        with patch.object(backend_class, "_client", autospec=True, side_effect=client_for):
            self.env["mfierp.backend"]._cron_sync()
        self.assertEqual(set(self.backend.sync_ids.mapped("state")), {"failed"})
        self.assertEqual(set(self.other_backend.sync_ids.mapped("state")), {"success"})
        self.assertFalse(self.backend.last_sync)
        self.assertTrue(self.other_backend.last_sync)

    def test_cron_busy_connection_is_skipped_without_status_write(self):
        self.backend.write({"sync_enabled": True, "sync_status": "Existing worker status"})
        self.other_backend.sync_enabled = True
        backend_class = type(self.backend)
        cursor_class = type(self.env.cr)
        original_execute, original_write = cursor_class.execute, backend_class.write
        empty_client = MagicMock()
        empty_client.pages.side_effect = lambda _path: iter([[]])

        def busy(cursor, query, *args, **kwargs):
            params = args[0] if args else kwargs.get("params")
            if (isinstance(query, str) and query.startswith("SELECT id FROM mfierp_backend WHERE")
                    and params == [self.backend.id]):
                raise LockNotAvailable("synthetic other worker owns this connection")
            return original_execute(cursor, query, *args, **kwargs)

        def write_other_only(backend, values):
            self.assertNotIn(self.backend.id, backend.ids, "A busy connection's status must not be overwritten.")
            return original_write(backend, values)

        def client_for(backend):
            self.assertNotEqual(backend.id, self.backend.id, "A busy connection must not perform remote work.")
            return empty_client

        with patch.object(cursor_class, "execute", new=busy), patch.object(backend_class, "write", new=write_other_only), patch.object(
                backend_class, "_client", autospec=True, side_effect=client_for):
            self.env["mfierp.backend"]._cron_sync()
        self.assertEqual(self.backend.sync_status, "Existing worker status")
        self.assertFalse(self.backend.sync_ids)
        self.assertFalse(self.backend.last_sync)
        self.assertTrue(self.other_backend.last_sync)
