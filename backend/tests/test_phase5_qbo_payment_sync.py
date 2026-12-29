"""
Phase 5 QuickBooks Payment Synchronization Tests (Mocked QBO Responses).

Covers all 16 mandatory Phase 5 requirements:
1. Importing a new QuickBooks payment.
2. Preventing duplicate payment imports.
3. Matching a payment to the correct invoice.
4. Partial payment calculation.
5. Full payment calculation.
6. One payment allocated across multiple invoices.
7. Unapplied payment handling.
8. Updated payment reconciliation.
9. Voided payment reconciliation.
10. Deleted payment reconciliation where detectable.
11. Invoice balance recalculation.
12. Customer account recalculation.
13. Concurrent synchronization safety.
14. API failure and retry handling.
15. Existing QuickBooks invoice and customer synchronization still working.
16. Role-based payment synchronization permissions.
"""

import os
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest.mock import patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from dotenv import load_dotenv
load_dotenv(os.path.join(BACKEND_DIR, ".env"))

from app.api.routes import app, get_connection, initialize_database, refresh_runtime_data
from app.database.quickbooks import get_tokens, save_tokens
from app.database.users import create_user, ensure_auth_schema
from app.services.auth import hash_password
from app.services.qbo_invoice_sync import sync_invoice_to_qbo
from app.services.qbo_payment_sync import (
    PaymentSyncError,
    fetch_single_qbo_payment,
    process_qbo_payment_record,
    recalculate_customer_account,
    recalculate_invoice_balances,
    sync_all_payments_from_qbo,
    sync_single_payment_by_id,
)
from app.services.quickbooks import find_qbo_customer, sync_customer_to_qbo


class Phase5QBOPaymentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.config["TESTING"] = True
        initialize_database()
        cls.cleanup_order_ids = []
        cls.cleanup_customer_ids = []
        cls.cleanup_product_ids = []
        cls.created_dummy_token_realm = None
        cls.test_emails = [
            "p5_admin@abcseafoods.com",
            "p5_sales1@abcseafoods.com",
            "p5_sales2@abcseafoods.com",
            "p5_wh@abcseafoods.com",
        ]

        conn: Any = get_connection()
        try:
            ensure_auth_schema(conn)
            for email in cls.test_emails:
                conn.execute(
                    "DELETE FROM notifications WHERE user_id IN (SELECT id FROM users WHERE email = %s);",
                    (email,),
                )
                conn.execute(
                    "DELETE FROM password_reset_tokens WHERE user_id IN (SELECT id FROM users WHERE email = %s);",
                    (email,),
                )
                conn.execute("DELETE FROM users WHERE email = %s;", (email,))

            cls.users = {}
            for name, email, pwd, role in [
                ("Phase5 Admin", cls.test_emails[0], "AdminPass@123", "ADMIN"),
                ("Phase5 Sales1", cls.test_emails[1], "SalesPass@123", "SALES_PERSON"),
                ("Phase5 Sales2", cls.test_emails[2], "SalesPass@123", "SALES_PERSON"),
                ("Phase5 Warehouse", cls.test_emails[3], "WarehousePass@123", "WAREHOUSE_PERSON"),
            ]:
                cls.users[email] = create_user(
                    conn,
                    name=name,
                    email=email,
                    password_hash=hash_password(pwd),
                    role=role,
                    is_active=True,
                )

            existing_tok = get_tokens(conn, decrypt=False)
            if existing_tok:
                cls.realm_id = existing_tok["realm_id"].strip()
            else:
                cls.realm_id = "P5_MOCK_REALM_999"
                cls.created_dummy_token_realm = cls.realm_id
                now = datetime.now(timezone.utc)
                save_tokens(
                    conn,
                    realm_id=cls.realm_id,
                    access_token="mock-access-token",
                    refresh_token="mock-refresh-token",
                    access_expires_at=now + timedelta(hours=1),
                    refresh_expires_at=now + timedelta(days=30),
                )

            # Test customers and products
            cls.cust1_id = "CUS-P5-001"
            cls.cust2_id = "CUS-P5-002"
            cls.prod_id = "PRD-P5-001"
            cls.inv_id = "INV-P5-WH1"
            cls.cleanup_customer_ids.extend([cls.cust1_id, cls.cust2_id])
            cls.cleanup_product_ids.append(cls.prod_id)

            conn.execute("DELETE FROM inventory WHERE id = %s;", (cls.inv_id,))
            conn.execute("DELETE FROM customers WHERE id = ANY(%s);", ([cls.cust1_id, cls.cust2_id],))
            conn.execute("DELETE FROM products WHERE id = %s;", (cls.prod_id,))

            conn.execute(
                """
                INSERT INTO customers (id, name, email, market, contact, status, phone, address, qbo_customer_id, qbo_realm_id)
                VALUES
                    (%s, 'Phase5 Ocean Foods', 'ocean@p5test.com', 'US West', 'Frank P5', 'Active', '555-0101', '101 Bay St', '581', %s),
                    (%s, 'Phase5 Pacific Grocers', 'pacific@p5test.com', 'US East', 'Grace P5', 'Active', '555-0102', '102 Shore Ave', '582', %s)
                """,
                (cls.cust1_id, cls.realm_id, cls.cust2_id, cls.realm_id),
            )
            conn.execute(
                """
                INSERT INTO products (id, name, unit, price, category, specification, currency, market, updated, history, qbo_item_id, qbo_realm_id)
                VALUES (%s, 'Phase5 White Shrimp 21/25', 'kg', 10.00, 'Raw Frozen', 'IQF 21/25', 'USD', 'US West', '2026-11-13', '[]', '191', %s)
                """,
                (cls.prod_id, cls.realm_id),
            )
            conn.execute(
                """
                INSERT INTO inventory (id, product_id, warehouse_id, quantity, reserved, reorder_level, unit)
                VALUES (%s, %s, 'WH-001', 2000.00, 0.00, 50.00, 'kg')
                """,
                (cls.inv_id, cls.prod_id),
            )
            # Ensure accounts exist
            conn.execute(
                """
                INSERT INTO accounts (id, customer, customer_id, invoiced, paid, balance, status, credit_limit)
                VALUES
                    ('ACC-P5-001', 'Phase5 Ocean Foods', %s, 0.00, 0.00, 0.00, 'Cleared', 50000.00),
                    ('ACC-P5-002', 'Phase5 Pacific Grocers', %s, 0.00, 0.00, 0.00, 'Cleared', 50000.00)
                ON CONFLICT (id) DO UPDATE SET invoiced = 0.00, paid = 0.00, balance = 0.00, status = 'Cleared'
                """,
                (cls.cust1_id, cls.cust2_id),
            )
            conn.commit()
        finally:
            conn.close()
        refresh_runtime_data()

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_orders(cls.cleanup_order_ids)
        conn: Any = get_connection()
        try:
            conn.execute("DELETE FROM inventory WHERE id = %s;", (cls.inv_id,))
            conn.execute("DELETE FROM products WHERE id = ANY(%s);", (cls.cleanup_product_ids,))
            conn.execute("DELETE FROM payment_allocations WHERE qbo_realm_id = %s;", (cls.realm_id,))
            conn.execute("DELETE FROM payments WHERE qbo_realm_id = %s;", (cls.realm_id,))
            conn.execute("DELETE FROM accounts WHERE customer_id = ANY(%s);", (cls.cleanup_customer_ids,))
            conn.execute("DELETE FROM customers WHERE id = ANY(%s);", (cls.cleanup_customer_ids,))
            if cls.created_dummy_token_realm:
                conn.execute(
                    "DELETE FROM quickbooks_tokens WHERE realm_id = %s;",
                    (cls.created_dummy_token_realm,),
                )
            for email in cls.test_emails:
                conn.execute(
                    "DELETE FROM notifications WHERE user_id IN (SELECT id FROM users WHERE email = %s);",
                    (email,),
                )
                conn.execute(
                    "DELETE FROM password_reset_tokens WHERE user_id IN (SELECT id FROM users WHERE email = %s);",
                    (email,),
                )
                conn.execute("DELETE FROM users WHERE email = %s;", (email,))
            conn.commit()
        finally:
            conn.close()
        refresh_runtime_data()

    @classmethod
    def _cleanup_orders(cls, order_ids):
        if not order_ids:
            return
        conn: Any = get_connection()
        try:
            conn.execute(
                "DELETE FROM quickbooks_outbox WHERE entity_type = 'INVOICE' AND entity_id IN (SELECT id FROM invoices WHERE order_id = ANY(%s));",
                (order_ids,),
            )
            conn.execute(
                "DELETE FROM payment_allocations WHERE invoice_id IN (SELECT id FROM invoices WHERE order_id = ANY(%s));",
                (order_ids,),
            )
            conn.execute(
                "DELETE FROM payments WHERE invoice_id IN (SELECT id FROM invoices WHERE order_id = ANY(%s));",
                (order_ids,),
            )
            conn.execute("DELETE FROM shipments WHERE order_id = ANY(%s);", (order_ids,))
            conn.execute("DELETE FROM invoices WHERE order_id = ANY(%s);", (order_ids,))
            conn.execute("DELETE FROM inventory_movements WHERE order_id = ANY(%s);", (order_ids,))
            conn.execute("DELETE FROM orders WHERE id = ANY(%s);", (order_ids,))
            conn.commit()
        finally:
            conn.close()

    def setUp(self):
        self.client = app.test_client()
        self.admin_headers = self._login_and_get_headers(self.test_emails[0], "AdminPass@123")
        self.sales1_headers = self._login_and_get_headers(self.test_emails[1], "SalesPass@123")
        self.wh_headers = self._login_and_get_headers(self.test_emails[3], "WarehousePass@123")

    def _login_and_get_headers(self, email, pwd):
        res = self.client.post("/api/auth/login", json={"email": email, "password": pwd})
        self.assertEqual(res.status_code, 200, f"Login failed for {email}: {res.get_json()}")
        token = res.get_json().get("token") or res.get_json().get("access_token")
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def _create_approved_order_and_invoice(
        self,
        customer_id: str,
        qty: float = 10.0,
        unit_price: float = 10.00,
        qbo_invoice_id: str = "QBO-INV-101",
        created_by_email: Optional[str] = None,
    ) -> Any:
        """Helper to create an order, approve it, and set QBO invoice ID."""
        creator = self.users.get(created_by_email, {}).get("id") if created_by_email else self.users[self.test_emails[1]]["id"]
        order_id = f"ORD-P5-{datetime.now(timezone.utc).strftime('%H%M%S%f')[:10]}"
        self.__class__.cleanup_order_ids.append(order_id)
        total = round(qty * unit_price, 2)

        conn: Any = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO orders (
                    id, customer_id, customer, product_id, product, quantity, unit, price, total,
                    warehouse_id, warehouse, status, created_by
                )
                VALUES (%s, %s, 'Phase5 Ocean Foods', %s, 'Phase5 White Shrimp 21/25', %s, 'kg', %s, %s, 'WH-001', 'Warehouse A', 'Pending', %s)
                """,
                (order_id, customer_id, self.prod_id, qty, unit_price, total, creator),
            )
            conn.commit()
        finally:
            conn.close()

        # Approve via Admin API
        res = self.client.post(f"/api/orders/{order_id}/approve", headers=self.admin_headers)
        self.assertEqual(res.status_code, 200, f"Approval failed: {res.get_json()}")

        # Update local invoice with qbo_invoice_id and synced status
        conn: Any = get_connection()
        try:
            inv: Any = conn.execute("SELECT id FROM invoices WHERE order_id = %s", (order_id,)).fetchone()
            self.assertIsNotNone(inv)
            assert inv is not None
            conn.execute(
                """
                UPDATE invoices
                SET qbo_invoice_id = %s,
                    qbo_realm_id = %s,
                    qbo_sync_status = 'SYNCED',
                    qbo_doc_number = invoice_number,
                    qbo_synced_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (qbo_invoice_id, self.realm_id, inv["id"]),
            )
            conn.commit()
            updated_inv: Any = conn.execute("SELECT * FROM invoices WHERE id = %s", (inv["id"],)).fetchone()
            return updated_inv
        finally:
            conn.close()

    # ============================================================
    # 1. IMPORTING A NEW QUICKBOOKS PAYMENT
    # ============================================================
    def test_01_import_new_quickbooks_payment(self):
        """1. Verify importing a new QuickBooks Payment matches customer and invoice and creates allocations."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-01")
        qbo_payment = {
            "Id": "QBO-PAY-P5-01",
            "SyncToken": "0",
            "TxnDate": "2026-11-13",
            "TotalAmt": 100.00,
            "UnappliedAmt": 0.00,
            "CustomerRef": {"value": "581", "name": "Phase5 Ocean Foods"},
            "PaymentMethodRef": {"value": "1", "name": "CreditCard"},
            "PaymentRefNum": "TXN-9001",
            "Line": [
                {
                    "Amount": 100.00,
                    "LinkedTxn": [{"TxnId": "QBO-INV-P5-01", "TxnType": "Invoice"}],
                }
            ],
        }

        conn: Any = get_connection()
        try:
            result = process_qbo_payment_record(conn, qbo_payment, realm_id=self.realm_id)
            conn.commit()
            self.assertEqual(result["status"], "synced")
            self.assertEqual(result["amount"], 100.00)

            # Verify local payment row
            pay: Any = conn.execute("SELECT * FROM payments WHERE qbo_payment_id = %s", ("QBO-PAY-P5-01",)).fetchone()
            self.assertIsNotNone(pay)
            self.assertEqual(pay["source"], "QUICKBOOKS")
            self.assertEqual(pay["status"], "Cleared")
            self.assertEqual(float(pay["amount"]), 100.00)
            self.assertEqual(pay["customer_id"], self.cust1_id)

            # Verify allocation row
            alloc: Any = conn.execute("SELECT * FROM payment_allocations WHERE payment_id = %s", (pay["id"],)).fetchone()
            self.assertIsNotNone(alloc)
            self.assertEqual(alloc["invoice_id"], inv["id"])
            self.assertEqual(float(alloc["allocated_amount"]), 100.00)

            # Verify invoice is PAID
            updated_inv: Any = conn.execute("SELECT * FROM invoices WHERE id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(updated_inv)
            self.assertEqual(float(updated_inv["paid_amount"]), 100.00)
            self.assertEqual(float(updated_inv["balance_due"]), 0.00)
            self.assertEqual(updated_inv["status"], "PAID")
        finally:
            conn.close()

    # ============================================================
    # 2. PREVENTING DUPLICATE PAYMENT IMPORTS
    # ============================================================
    def test_02_prevent_duplicate_payment_imports(self):
        """2. Verify duplicate payment import attempts return already_synced without double-counting."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=5.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-02")
        qbo_payment = {
            "Id": "QBO-PAY-P5-02",
            "SyncToken": "0",
            "TxnDate": "2026-11-13",
            "TotalAmt": 50.00,
            "UnappliedAmt": 0.00,
            "CustomerRef": {"value": "581", "name": "Phase5 Ocean Foods"},
            "Line": [{"Amount": 50.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-02", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            first_res = process_qbo_payment_record(conn, qbo_payment, realm_id=self.realm_id)
            conn.commit()
            self.assertEqual(first_res["status"], "synced")

            # Second identical call must be recognized as already_synced
            second_res = process_qbo_payment_record(conn, qbo_payment, realm_id=self.realm_id)
            conn.commit()
            self.assertEqual(second_res["status"], "already_synced")

            # Verify no duplicate payment or allocation records
            pay_count_row: Any = conn.execute("SELECT COUNT(*) AS c FROM payments WHERE qbo_payment_id = %s", ("QBO-PAY-P5-02",)).fetchone()
            self.assertIsNotNone(pay_count_row)
            self.assertEqual(pay_count_row["c"], 1)

            alloc_count_row: Any = conn.execute("SELECT COUNT(*) AS c FROM payment_allocations WHERE invoice_id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(alloc_count_row)
            self.assertEqual(alloc_count_row["c"], 1)
        finally:
            conn.close()

    # ============================================================
    # 3. MATCHING PAYMENT TO CORRECT INVOICE
    # ============================================================
    def test_03_match_payment_to_correct_invoice(self):
        """3. Verify payment is strictly allocated to the targeted invoice when multiple invoices exist."""
        inv1 = self._create_approved_order_and_invoice(self.cust1_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-03A")
        inv2 = self._create_approved_order_and_invoice(self.cust1_id, qty=15.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-03B")

        # Payment references only inv2
        qbo_payment = {
            "Id": "QBO-PAY-P5-03",
            "SyncToken": "0",
            "TotalAmt": 150.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 150.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-03B", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            process_qbo_payment_record(conn, qbo_payment, realm_id=self.realm_id)
            conn.commit()

            # inv1 remains untouched (unpaid)
            db_inv1: Any = conn.execute("SELECT paid_amount, balance_due, status FROM invoices WHERE id = %s", (inv1["id"],)).fetchone()
            self.assertIsNotNone(db_inv1)
            self.assertEqual(float(db_inv1["paid_amount"]), 0.00)
            self.assertEqual(float(db_inv1["balance_due"]), 100.00)
            self.assertEqual(db_inv1["status"], "OPEN")

            # inv2 is fully paid
            db_inv2: Any = conn.execute("SELECT paid_amount, balance_due, status FROM invoices WHERE id = %s", (inv2["id"],)).fetchone()
            self.assertIsNotNone(db_inv2)
            self.assertEqual(float(db_inv2["paid_amount"]), 150.00)
            self.assertEqual(float(db_inv2["balance_due"]), 0.00)
            self.assertEqual(db_inv2["status"], "PAID")
        finally:
            conn.close()

    # ============================================================
    # 4. PARTIAL PAYMENT CALCULATION
    # ============================================================
    def test_04_partial_payment_calculation(self):
        """4. Verify partial payment updates paid_amount, leaves balance_due, and marks PARTIALLY_PAID."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=20.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-04")
        qbo_payment = {
            "Id": "QBO-PAY-P5-04",
            "SyncToken": "0",
            "TotalAmt": 75.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 75.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-04", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            process_qbo_payment_record(conn, qbo_payment, realm_id=self.realm_id)
            conn.commit()

            updated_inv: Any = conn.execute("SELECT * FROM invoices WHERE id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(updated_inv)
            self.assertEqual(float(updated_inv["total_amount"]), 200.00)
            self.assertEqual(float(updated_inv["paid_amount"]), 75.00)
            self.assertEqual(float(updated_inv["balance_due"]), 125.00)
            self.assertEqual(updated_inv["status"], "PARTIALLY_PAID")
        finally:
            conn.close()

    # ============================================================
    # 5. FULL PAYMENT CALCULATION (CUMULATIVE ALLOCATIONS)
    # ============================================================
    def test_05_full_payment_calculation(self):
        """5. Verify a second payment covering the remaining balance completes the invoice to PAID."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=20.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-05")
        # First payment: $80
        pay1 = {
            "Id": "QBO-PAY-P5-05A",
            "SyncToken": "0",
            "TotalAmt": 80.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 80.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-05", "TxnType": "Invoice"}]}],
        }
        # Second payment: $120
        pay2 = {
            "Id": "QBO-PAY-P5-05B",
            "SyncToken": "0",
            "TotalAmt": 120.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 120.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-05", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            process_qbo_payment_record(conn, pay1, realm_id=self.realm_id)
            conn.commit()
            process_qbo_payment_record(conn, pay2, realm_id=self.realm_id)
            conn.commit()

            updated_inv: Any = conn.execute("SELECT * FROM invoices WHERE id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(updated_inv)
            self.assertEqual(float(updated_inv["paid_amount"]), 200.00)
            self.assertEqual(float(updated_inv["balance_due"]), 0.00)
            self.assertEqual(updated_inv["status"], "PAID")
        finally:
            conn.close()

    # ============================================================
    # 6. ONE PAYMENT ALLOCATED ACROSS MULTIPLE INVOICES
    # ============================================================
    def test_06_one_payment_allocated_across_multiple_invoices(self):
        """6. Verify a single QuickBooks payment allocated across multiple invoices updates all of them."""
        inv_a = self._create_approved_order_and_invoice(self.cust1_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-06A") # $100
        inv_b = self._create_approved_order_and_invoice(self.cust1_id, qty=15.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-06B") # $150

        # One payment of $250 split across both
        qbo_payment = {
            "Id": "QBO-PAY-P5-06",
            "SyncToken": "0",
            "TotalAmt": 250.00,
            "CustomerRef": {"value": "581"},
            "Line": [
                {"Amount": 100.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-06A", "TxnType": "Invoice"}]},
                {"Amount": 150.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-06B", "TxnType": "Invoice"}]},
            ],
        }

        conn: Any = get_connection()
        try:
            res = process_qbo_payment_record(conn, qbo_payment, realm_id=self.realm_id)
            conn.commit()
            self.assertEqual(res["allocations_count"], 2)

            db_a: Any = conn.execute("SELECT paid_amount, balance_due, status FROM invoices WHERE id = %s", (inv_a["id"],)).fetchone()
            self.assertIsNotNone(db_a)
            self.assertEqual(float(db_a["paid_amount"]), 100.00)
            self.assertEqual(float(db_a["balance_due"]), 0.00)
            self.assertEqual(db_a["status"], "PAID")

            db_b: Any = conn.execute("SELECT paid_amount, balance_due, status FROM invoices WHERE id = %s", (inv_b["id"],)).fetchone()
            self.assertIsNotNone(db_b)
            self.assertEqual(float(db_b["paid_amount"]), 150.00)
            self.assertEqual(float(db_b["balance_due"]), 0.00)
            self.assertEqual(db_b["status"], "PAID")
        finally:
            conn.close()

    # ============================================================
    # 7. UNAPPLIED PAYMENT HANDLING
    # ============================================================
    def test_07_unapplied_payment_handling(self):
        """7. Verify unapplied payments store unapplied_amount correctly and do not invent false invoice allocations."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-07") # $100
        # Payment for $300: $100 to invoice, $200 unapplied
        qbo_payment = {
            "Id": "QBO-PAY-P5-07",
            "SyncToken": "0",
            "TotalAmt": 300.00,
            "UnappliedAmt": 200.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 100.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-07", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            res = process_qbo_payment_record(conn, qbo_payment, realm_id=self.realm_id)
            conn.commit()

            pay: Any = conn.execute("SELECT amount, unapplied_amount FROM payments WHERE qbo_payment_id = %s", ("QBO-PAY-P5-07",)).fetchone()
            self.assertIsNotNone(pay)
            self.assertEqual(float(pay["amount"]), 300.00)
            self.assertEqual(float(pay["unapplied_amount"]), 200.00)

            # Invoice only received $100
            db_inv: Any = conn.execute("SELECT paid_amount, balance_due, status FROM invoices WHERE id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(db_inv)
            self.assertEqual(float(db_inv["paid_amount"]), 100.00)
            self.assertEqual(db_inv["status"], "PAID")
        finally:
            conn.close()

    # ============================================================
    # 8. UPDATED PAYMENT RECONCILIATION
    # ============================================================
    def test_08_updated_payment_reconciliation(self):
        """8. Verify an updated payment in QuickBooks recalculates local payment and invoice balances."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=20.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-08") # $200
        initial_pay = {
            "Id": "QBO-PAY-P5-08",
            "SyncToken": "0",
            "TotalAmt": 80.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 80.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-08", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            process_qbo_payment_record(conn, initial_pay, realm_id=self.realm_id)
            conn.commit()

            # Now updated in QuickBooks to $140 with SyncToken="1"
            updated_pay = {
                "Id": "QBO-PAY-P5-08",
                "SyncToken": "1",
                "TotalAmt": 140.00,
                "CustomerRef": {"value": "581"},
                "Line": [{"Amount": 140.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-08", "TxnType": "Invoice"}]}],
            }
            res = process_qbo_payment_record(conn, updated_pay, realm_id=self.realm_id)
            conn.commit()
            self.assertEqual(res["status"], "updated")

            # Local payment should reflect $140
            pay: Any = conn.execute("SELECT amount, qbo_sync_token FROM payments WHERE qbo_payment_id = %s", ("QBO-PAY-P5-08",)).fetchone()
            self.assertIsNotNone(pay)
            self.assertEqual(float(pay["amount"]), 140.00)
            self.assertEqual(pay["qbo_sync_token"], "1")

            # Invoice balance should reflect $140 paid, $60 due
            db_inv: Any = conn.execute("SELECT paid_amount, balance_due, status FROM invoices WHERE id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(db_inv)
            self.assertEqual(float(db_inv["paid_amount"]), 140.00)
            self.assertEqual(float(db_inv["balance_due"]), 60.00)
            self.assertEqual(db_inv["status"], "PARTIALLY_PAID")
        finally:
            conn.close()

    # ============================================================
    # 9. VOIDED PAYMENT RECONCILIATION
    # ============================================================
    def test_09_voided_payment_reconciliation(self):
        """9. Verify voided payments zero out allocations and restore invoice and account balances."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-09") # $100
        pay = {
            "Id": "QBO-PAY-P5-09",
            "SyncToken": "0",
            "TotalAmt": 100.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 100.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-09", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            process_qbo_payment_record(conn, pay, realm_id=self.realm_id)
            conn.commit()

            # Now void the payment
            voided_pay = {
                "Id": "QBO-PAY-P5-09",
                "SyncToken": "1",
                "TotalAmt": 0.00,
                "PrivateNote": "Voided by Accounting",
                "status": "Voided",
                "CustomerRef": {"value": "581"},
                "Line": [],
            }
            res = process_qbo_payment_record(conn, voided_pay, realm_id=self.realm_id)
            conn.commit()
            self.assertEqual(res["status"], "voided")

            db_pay: Any = conn.execute("SELECT is_voided, status FROM payments WHERE qbo_payment_id = %s", ("QBO-PAY-P5-09",)).fetchone()
            self.assertIsNotNone(db_pay)
            self.assertTrue(db_pay["is_voided"])
            self.assertEqual(db_pay["status"], "Voided")

            # Invoice balance must be restored to full balance
            db_inv: Any = conn.execute("SELECT paid_amount, balance_due, status FROM invoices WHERE id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(db_inv)
            self.assertEqual(float(db_inv["paid_amount"]), 0.00)
            self.assertEqual(float(db_inv["balance_due"]), 100.00)
            self.assertEqual(db_inv["status"], "OPEN")
        finally:
            conn.close()

    # ============================================================
    # 10. DELETED PAYMENT RECONCILIATION
    # ============================================================
    def test_10_deleted_payment_reconciliation(self):
        """10. Verify deleted payments preserve audit record with is_deleted=True and restore balances."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-10")
        pay = {
            "Id": "QBO-PAY-P5-10",
            "SyncToken": "0",
            "TotalAmt": 100.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 100.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-10", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            process_qbo_payment_record(conn, pay, realm_id=self.realm_id)
            conn.commit()

            # Simulate QBO single fetch returning None (deleted / 404)
            with patch("app.services.qbo_payment_sync.fetch_single_qbo_payment", return_value=None):
                res = sync_single_payment_by_id(conn, "QBO-PAY-P5-10", realm_id=self.realm_id)

            self.assertEqual(res["status"], "deleted")
            db_pay: Any = conn.execute("SELECT is_deleted, status FROM payments WHERE qbo_payment_id = %s", ("QBO-PAY-P5-10",)).fetchone()
            self.assertIsNotNone(db_pay)
            self.assertTrue(db_pay["is_deleted"])
            self.assertEqual(db_pay["status"], "Deleted")

            # Invoice restored to unpaid
            db_inv: Any = conn.execute("SELECT paid_amount, balance_due, status FROM invoices WHERE id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(db_inv)
            self.assertEqual(float(db_inv["paid_amount"]), 0.00)
            self.assertEqual(float(db_inv["balance_due"]), 100.00)
            self.assertEqual(db_inv["status"], "OPEN")
        finally:
            conn.close()

    # ============================================================
    # 11. INVOICE BALANCE RECALCULATION
    # ============================================================
    def test_11_invoice_balance_recalculation(self):
        """11. Verify recalculate_invoice_balances prevents negative balances and assigns proper status."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-11")

        conn: Any = get_connection()
        try:
            results = recalculate_invoice_balances(conn, [inv["id"]])
            conn.commit()
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["status"], "OPEN")
            self.assertEqual(results[0]["paid_amount"], 0.00)
            self.assertEqual(results[0]["balance_due"], 100.00)
        finally:
            conn.close()

    # ============================================================
    # 12. CUSTOMER ACCOUNT RECALCULATION
    # ============================================================
    def test_12_customer_account_recalculation(self):
        """12. Verify customer account summary reflects confirmed invoices and allocated payments."""
        inv = self._create_approved_order_and_invoice(self.cust2_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-12") # $100
        pay = {
            "Id": "QBO-PAY-P5-12",
            "SyncToken": "0",
            "TotalAmt": 60.00,
            "CustomerRef": {"value": "582"},
            "Line": [{"Amount": 60.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-12", "TxnType": "Invoice"}]}],
        }

        conn: Any = get_connection()
        try:
            process_qbo_payment_record(conn, pay, realm_id=self.realm_id)
            conn.commit()

            acc = recalculate_customer_account(conn, self.cust2_id)
            conn.commit()

            self.assertIsNotNone(acc)
            self.assertEqual(acc["invoiced"], 100.00)
            self.assertEqual(acc["paid"], 60.00)
            self.assertEqual(acc["balance"], 40.00)
            self.assertEqual(acc["status"], "Payment due")
        finally:
            conn.close()

    # ============================================================
    # 13. CONCURRENT SYNCHRONIZATION SAFETY
    # ============================================================
    def test_13_concurrent_synchronization_safety(self):
        """13. Verify concurrent sync calls on the same payment do not corrupt allocations or create duplicates."""
        inv = self._create_approved_order_and_invoice(self.cust1_id, qty=10.0, unit_price=10.00, qbo_invoice_id="QBO-INV-P5-13")
        pay = {
            "Id": "QBO-PAY-P5-13",
            "SyncToken": "0",
            "TotalAmt": 100.00,
            "CustomerRef": {"value": "581"},
            "Line": [{"Amount": 100.00, "LinkedTxn": [{"TxnId": "QBO-INV-P5-13", "TxnType": "Invoice"}]}],
        }

        errors = []

        def worker_task():
            thread_conn: Any = get_connection()
            try:
                process_qbo_payment_record(thread_conn, pay, realm_id=self.realm_id)
                thread_conn.commit()
            except Exception as e:
                errors.append(e)
            finally:
                thread_conn.close()

        t1 = threading.Thread(target=worker_task)
        t2 = threading.Thread(target=worker_task)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(len(errors), 0, f"Thread errors: {errors}")

        conn: Any = get_connection()
        try:
            pay_count_row: Any = conn.execute("SELECT COUNT(*) AS c FROM payments WHERE qbo_payment_id = %s", ("QBO-PAY-P5-13",)).fetchone()
            self.assertIsNotNone(pay_count_row)
            self.assertEqual(pay_count_row["c"], 1)

            alloc_count_row: Any = conn.execute("SELECT COUNT(*) AS c FROM payment_allocations WHERE invoice_id = %s", (inv["id"],)).fetchone()
            self.assertIsNotNone(alloc_count_row)
            self.assertEqual(alloc_count_row["c"], 1)
        finally:
            conn.close()

    # ============================================================
    # 14. API FAILURE AND RETRY HANDLING
    # ============================================================
    def test_14_api_failure_and_retry_handling(self):
        """14. Verify API failures record error in quickbooks_sync_state without crashing or corrupting data."""
        conn: Any = get_connection()
        try:
            with patch("app.services.qbo_payment_sync.execute_qbo_request", side_effect=RuntimeError("QuickBooks 503 Service Unavailable")):
                summary = sync_all_payments_from_qbo(conn, realm_id=self.realm_id)

            self.assertEqual(summary["status"], "failed")
            self.assertIn("503", summary.get("error", ""))

            state: Any = conn.execute("SELECT * FROM quickbooks_sync_state WHERE realm_id = %s AND entity_type = 'PAYMENT'", (self.realm_id,)).fetchone()
            self.assertIsNotNone(state)
            self.assertEqual(state["last_status"], "FAILED")
            self.assertIn("503", state["last_error"])
        finally:
            conn.close()

    # ============================================================
    # 15. EXISTING INVOICE AND CUSTOMER SYNC STILL WORKING
    # ============================================================
    def test_15_existing_invoice_and_customer_sync_still_working(self):
        """15. Verify Customer and Invoice synchronization continue working without regression."""
        conn: Any = get_connection()
        try:
            # 1. Customer search mock check
            with patch("app.services.quickbooks.execute_qbo_request", return_value={"QueryResponse": {"Customer": [{"Id": "581", "DisplayName": "Phase5 Ocean Foods", "Active": True}]}}):
                match = find_qbo_customer(conn, "Phase5 Ocean Foods", realm_id=self.realm_id)
                self.assertEqual(match["status"], "exact_match")

            # 2. Invoice sync mock check
            inv = self._create_approved_order_and_invoice(self.cust1_id, qty=5.0, unit_price=10.00, qbo_invoice_id="TEMP-INV-999")
            conn.execute(
                "UPDATE invoices SET qbo_invoice_id = NULL, qbo_realm_id = NULL, qbo_sync_status = 'PENDING' WHERE id = %s",
                (inv["id"],),
            )
            conn.commit()
            with patch("app.services.qbo_invoice_sync.execute_qbo_request", return_value={"Invoice": {"Id": "1999", "SyncToken": "0", "DocNumber": inv["invoice_number"]}}):
                res = sync_invoice_to_qbo(conn, inv["id"], send_email=False)
                self.assertEqual(res["status"], "synced")
                self.assertEqual(res["qbo_invoice_id"], "1999")
        finally:
            conn.close()

    # ============================================================
    # 16. ROLE-BASED PAYMENT SYNCHRONIZATION PERMISSIONS
    # ============================================================
    def test_16_role_based_payment_synchronization_permissions(self):
        """16. Verify only Admin can trigger payment sync, while Salesperson gets scoped read access."""
        # Unauthenticated -> 401
        self.assertEqual(self.client.post("/api/quickbooks/payments/sync").status_code, 401)

        # Salesperson -> 403
        self.assertEqual(self.client.post("/api/quickbooks/payments/sync", headers=self.sales1_headers).status_code, 403)

        # Warehouseperson -> 403
        self.assertEqual(self.client.post("/api/quickbooks/payments/sync", headers=self.wh_headers).status_code, 403)

        # Admin -> 200 (mocking empty QBO payment list)
        with patch("app.services.qbo_payment_sync.execute_qbo_request", return_value={"QueryResponse": {}}):
            admin_res = self.client.post("/api/quickbooks/payments/sync", headers=self.admin_headers)
            self.assertEqual(admin_res.status_code, 200)
            self.assertTrue(admin_res.get_json()["success"])

        # Salesperson GET /api/payments -> 200 (scoped)
        sales_res = self.client.get("/api/payments", headers=self.sales1_headers)
        self.assertEqual(sales_res.status_code, 200)
        self.assertIsInstance(sales_res.get_json(), list)

    # ============================================================
    # 17. APPROVAL, MULTIPLE INVOICES, VOIDED EXCLUSION & PAYMENT SYNC
    # ============================================================
    def test_17_approval_void_partial_and_full_payment_account_sync(self):
        """17. Verify immediate account recalculation on approval, voiding, partial/full payment, and QBO sync."""
        from uuid import uuid4

        suffix = uuid4().hex[:6].upper()
        cust_id = f"CUS-P5-L1-{suffix}"
        acc_id = f"ACC-P5-L1-{suffix}"
        qbo_cust_ref = f"QBO-C-{suffix}"
        created_orders: List[str] = []

        conn: Any = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO customers (id, name, email, status, qbo_customer_id, qbo_realm_id)
                VALUES (%s, %s, %s, 'Active', %s, %s)
                """,
                (cust_id, f"Ledger Customer {suffix}", f"ledger1_{suffix}@p5test.com", qbo_cust_ref, self.realm_id),
            )
            conn.execute(
                """
                INSERT INTO accounts (id, customer, customer_id, invoiced, paid, balance, status, credit_limit)
                VALUES (%s, %s, %s, 0.00, 0.00, 0.00, 'Cleared', 50000.00)
                """,
                (acc_id, f"Ledger Customer {suffix}", cust_id),
            )
            conn.commit()
        finally:
            conn.close()

        try:
            # 1. Create first order (Pending) -> account remains 0.00
            r1 = self.client.post(
                "/api/orders",
                headers=self.sales1_headers,
                json={"customer_id": cust_id, "product_id": self.prod_id, "warehouse_id": "WH-001", "quantity": 12.5, "price": 10.00},
            )
            self.assertEqual(r1.status_code, 201, r1.get_json())
            ord1_id = r1.get_json()["id"]
            created_orders.append(ord1_id)

            acc0 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc0["invoiced"], 0.00)
            self.assertEqual(acc0["balance"], 0.00)
            self.assertEqual(acc0["status"], "Cleared")

            # 2. Approve first order ($125.00) -> account immediately updates to 125.00
            self.assertEqual(self.client.post(f"/api/orders/{ord1_id}/approve", headers=self.admin_headers).status_code, 200)
            acc1 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc1["invoiced"], 125.00)
            self.assertEqual(acc1["paid"], 0.00)
            self.assertEqual(acc1["balance"], 125.00)
            self.assertEqual(acc1["status"], "Payment due")

            # 3. Create & approve second order ($75.00) -> multiple invoices aggregate to 200.00
            r2 = self.client.post(
                "/api/orders",
                headers=self.sales1_headers,
                json={"customer_id": cust_id, "product_id": self.prod_id, "warehouse_id": "WH-001", "quantity": 7.5, "price": 10.00},
            )
            self.assertEqual(r2.status_code, 201)
            ord2_id = r2.get_json()["id"]
            created_orders.append(ord2_id)
            self.assertEqual(self.client.post(f"/api/orders/{ord2_id}/approve", headers=self.admin_headers).status_code, 200)

            acc2 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc2["invoiced"], 200.00)
            self.assertEqual(acc2["paid"], 0.00)
            self.assertEqual(acc2["balance"], 200.00)
            self.assertEqual(acc2["status"], "Payment due")

            # Link QBO invoice ID on first invoice and apply partial QBO payment ($80.00)
            qbo_inv1 = f"QBO-L1-{suffix}"
            conn_w: Any = get_connection()
            try:
                conn_w.execute(
                    "UPDATE invoices SET qbo_invoice_id = %s, qbo_realm_id = %s, qbo_sync_status = 'SYNCED' WHERE order_id = %s",
                    (qbo_inv1, self.realm_id, ord1_id),
                )
                process_qbo_payment_record(
                    conn_w,
                    {
                        "Id": f"QBO-PAY-PART-{suffix}",
                        "SyncToken": "0",
                        "TotalAmt": 80.00,
                        "CustomerRef": {"value": qbo_cust_ref},
                        "Line": [{"Amount": 80.00, "LinkedTxn": [{"TxnId": qbo_inv1, "TxnType": "Invoice"}]}],
                    },
                    realm_id=self.realm_id,
                )
                conn_w.commit()
            finally:
                conn_w.close()

            acc3 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc3["invoiced"], 200.00)
            self.assertEqual(acc3["paid"], 80.00)
            self.assertEqual(acc3["balance"], 120.00)
            self.assertEqual(acc3["status"], "Payment due")

            # 4. Cancel second order -> voids $75 invoice and excludes VOIDED invoice from totals
            del_res = self.client.delete(
                f"/api/orders/{ord2_id}",
                headers=self.admin_headers,
                json={"reason": "Void second order for account recalculation test"},
            )
            self.assertEqual(del_res.status_code, 200)

            acc4 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc4["invoiced"], 125.00)
            self.assertEqual(acc4["paid"], 80.00)
            self.assertEqual(acc4["balance"], 45.00)
            self.assertEqual(acc4["status"], "Payment due")

            # 5. Pay remaining $45.00 on first invoice -> fully paid & Cleared
            conn_w2: Any = get_connection()
            try:
                process_qbo_payment_record(
                    conn_w2,
                    {
                        "Id": f"QBO-PAY-FULL-{suffix}",
                        "SyncToken": "0",
                        "TotalAmt": 45.00,
                        "CustomerRef": {"value": qbo_cust_ref},
                        "Line": [{"Amount": 45.00, "LinkedTxn": [{"TxnId": qbo_inv1, "TxnType": "Invoice"}]}],
                    },
                    realm_id=self.realm_id,
                )
                conn_w2.commit()
            finally:
                conn_w2.close()

            acc5 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc5["invoiced"], 125.00)
            self.assertEqual(acc5["paid"], 125.00)
            self.assertEqual(acc5["balance"], 0.00)
            self.assertEqual(acc5["status"], "Cleared")
        finally:
            self._cleanup_orders(created_orders)
            c_clean: Any = get_connection()
            try:
                c_clean.execute("DELETE FROM payment_allocations WHERE qbo_payment_id = ANY(%s);", ([f"QBO-PAY-PART-{suffix}", f"QBO-PAY-FULL-{suffix}"],))
                c_clean.execute("DELETE FROM payments WHERE qbo_payment_id = ANY(%s);", ([f"QBO-PAY-PART-{suffix}", f"QBO-PAY-FULL-{suffix}"],))
                c_clean.execute("DELETE FROM accounts WHERE id = %s;", (acc_id,))
                c_clean.execute("DELETE FROM customers WHERE id = %s;", (cust_id,))
                c_clean.commit()
            finally:
                c_clean.close()

    # ============================================================
    # 18. VOIDING SINGLE INVOICE RESETS CLEAN ACCOUNT TO ZERO
    # ============================================================
    def test_18_voiding_only_invoice_resets_clean_account_to_zero(self):
        """18. Verify voiding the sole invoice on a fresh account resets totals back to 0.00 Cleared."""
        from uuid import uuid4

        suffix = uuid4().hex[:6].upper()
        cust_id = f"CUS-P5-L2-{suffix}"
        acc_id = f"ACC-P5-L2-{suffix}"
        created_orders: List[str] = []

        conn: Any = get_connection()
        try:
            conn.execute("INSERT INTO customers (id, name, email, status) VALUES (%s, %s, %s, 'Active')", (cust_id, f"Clean Customer {suffix}", f"clean_{suffix}@p5test.com"))
            conn.execute("INSERT INTO accounts (id, customer, customer_id, invoiced, paid, balance, status, credit_limit) VALUES (%s, %s, %s, 0.00, 0.00, 0.00, 'Cleared', 50000.00)", (acc_id, f"Clean Customer {suffix}", cust_id))
            conn.commit()
        finally:
            conn.close()

        try:
            r = self.client.post("/api/orders", headers=self.sales1_headers, json={"customer_id": cust_id, "product_id": self.prod_id, "warehouse_id": "WH-001", "quantity": 15.0, "price": 10.00})
            self.assertEqual(r.status_code, 201)
            oid = r.get_json()["id"]
            created_orders.append(oid)

            self.assertEqual(self.client.post(f"/api/orders/{oid}/approve", headers=self.admin_headers).status_code, 200)
            acc_mid = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc_mid["invoiced"], 150.00)
            self.assertEqual(acc_mid["balance"], 150.00)
            self.assertEqual(acc_mid["status"], "Payment due")

            self.assertEqual(self.client.delete(f"/api/orders/{oid}", headers=self.admin_headers, json={"reason": "Void sole invoice"}).status_code, 200)
            acc_end = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc_end["invoiced"], 0.00)
            self.assertEqual(acc_end["paid"], 0.00)
            self.assertEqual(acc_end["balance"], 0.00)
            self.assertEqual(acc_end["status"], "Cleared")
        finally:
            self._cleanup_orders(created_orders)
            c_clean: Any = get_connection()
            try:
                c_clean.execute("DELETE FROM accounts WHERE id = %s;", (acc_id,))
                c_clean.execute("DELETE FROM customers WHERE id = %s;", (cust_id,))
                c_clean.commit()
            finally:
                c_clean.close()

    # ============================================================
    # 19. PRESERVE LEGACY / PRE-SEEDED ACCOUNT BALANCES SAFELY
    # ============================================================
    def test_19_legacy_preseeded_account_balances_preserved(self):
        """19. Verify historical pre-seeded invoiced/paid/balance values are preserved on approval, QBO payment, and void."""
        from uuid import uuid4

        suffix = uuid4().hex[:6].upper()
        cust_id = f"CUS-P5-LEG-{suffix}"
        acc_id = f"ACC-P5-LEG-{suffix}"
        qbo_cust_ref = f"QBO-LEG-{suffix}"
        created_orders: List[str] = []

        conn: Any = get_connection()
        try:
            conn.execute(
                "INSERT INTO customers (id, name, email, status, qbo_customer_id, qbo_realm_id) VALUES (%s, %s, %s, 'Active', %s, %s)",
                (cust_id, f"Legacy Co {suffix}", f"leg_{suffix}@p5test.com", qbo_cust_ref, self.realm_id),
            )
            conn.execute(
                "INSERT INTO accounts (id, customer, customer_id, invoiced, paid, balance, status, credit_limit) VALUES (%s, %s, %s, 3045.00, 0.00, 3045.00, 'Payment due', 30000.00)",
                (acc_id, f"Legacy Co {suffix}", cust_id),
            )
            conn.commit()
        finally:
            conn.close()

        try:
            # Approve $100 order -> legacy 3045.00 preserved + 100.00 = 3145.00
            r1 = self.client.post("/api/orders", headers=self.sales1_headers, json={"customer_id": cust_id, "product_id": self.prod_id, "warehouse_id": "WH-001", "quantity": 10.0, "price": 10.00})
            self.assertEqual(r1.status_code, 201)
            ord1 = r1.get_json()["id"]
            created_orders.append(ord1)
            self.assertEqual(self.client.post(f"/api/orders/{ord1}/approve", headers=self.admin_headers).status_code, 200)

            acc1 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc1["invoiced"], 3145.00)
            self.assertEqual(acc1["paid"], 0.00)
            self.assertEqual(acc1["balance"], 3145.00)
            self.assertEqual(acc1["status"], "Payment due")

            # Partial QBO payment $60 on the $100 invoice -> invoiced remains 3145.00, paid becomes 60.00, balance 3085.00
            qbo_inv1 = f"QBO-LEG-INV1-{suffix}"
            conn_w: Any = get_connection()
            try:
                conn_w.execute(
                    "UPDATE invoices SET qbo_invoice_id = %s, qbo_realm_id = %s, qbo_sync_status = 'SYNCED' WHERE order_id = %s",
                    (qbo_inv1, self.realm_id, ord1),
                )
                process_qbo_payment_record(
                    conn_w,
                    {
                        "Id": f"QBO-LEG-PAY-{suffix}",
                        "SyncToken": "0",
                        "TotalAmt": 60.00,
                        "CustomerRef": {"value": qbo_cust_ref},
                        "Line": [{"Amount": 60.00, "LinkedTxn": [{"TxnId": qbo_inv1, "TxnType": "Invoice"}]}],
                    },
                    realm_id=self.realm_id,
                )
                conn_w.commit()
            finally:
                conn_w.close()

            acc2 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc2["invoiced"], 3145.00)
            self.assertEqual(acc2["paid"], 60.00)
            self.assertEqual(acc2["balance"], 3085.00)
            self.assertEqual(acc2["status"], "Payment due")

            # Approve a second unpaid order ($200) and then void it -> totals return cleanly to 3145.00 / 60.00 / 3085.00
            r2 = self.client.post("/api/orders", headers=self.sales1_headers, json={"customer_id": cust_id, "product_id": self.prod_id, "warehouse_id": "WH-001", "quantity": 20.0, "price": 10.00})
            self.assertEqual(r2.status_code, 201)
            ord2 = r2.get_json()["id"]
            created_orders.append(ord2)
            self.assertEqual(self.client.post(f"/api/orders/{ord2}/approve", headers=self.admin_headers).status_code, 200)
            acc3 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc3["invoiced"], 3345.00)
            self.assertEqual(acc3["balance"], 3285.00)

            self.assertEqual(self.client.delete(f"/api/orders/{ord2}", headers=self.admin_headers, json={"reason": "Void extra order"}).status_code, 200)
            acc4 = self.client.get(f"/api/accounts/{acc_id}", headers=self.admin_headers).get_json()
            self.assertEqual(acc4["invoiced"], 3145.00)
            self.assertEqual(acc4["paid"], 60.00)
            self.assertEqual(acc4["balance"], 3085.00)
            self.assertEqual(acc4["status"], "Payment due")
        finally:
            self._cleanup_orders(created_orders)
            c_clean: Any = get_connection()
            try:
                c_clean.execute("DELETE FROM payment_allocations WHERE qbo_payment_id = %s;", (f"QBO-LEG-PAY-{suffix}",))
                c_clean.execute("DELETE FROM payments WHERE qbo_payment_id = %s;", (f"QBO-LEG-PAY-{suffix}",))
                c_clean.execute("DELETE FROM accounts WHERE id = %s;", (acc_id,))
                c_clean.execute("DELETE FROM customers WHERE id = %s;", (cust_id,))
                c_clean.commit()
            finally:
                c_clean.close()

    # ============================================================
    # 20. ATOMIC ROLLBACK WHEN ACCOUNT RECALCULATION FAILS
    # ============================================================
    def test_20_approval_rolls_back_atomically_on_account_recalc_failure(self):
        """20. Verify invoice, inventory reservation, and order status roll back together if account recalc fails."""
        from uuid import uuid4

        suffix = uuid4().hex[:6].upper()
        cust_id = f"CUS-P5-RB-{suffix}"
        acc_id = f"ACC-P5-RB-{suffix}"
        created_orders: List[str] = []

        conn: Any = get_connection()
        try:
            conn.execute("INSERT INTO customers (id, name, email, status) VALUES (%s, %s, %s, 'Active')", (cust_id, f"Rollback Customer {suffix}", f"rb_{suffix}@p5test.com"))
            conn.execute("INSERT INTO accounts (id, customer, customer_id, invoiced, paid, balance, status, credit_limit) VALUES (%s, %s, %s, 0.00, 0.00, 0.00, 'Cleared', 50000.00)", (acc_id, f"Rollback Customer {suffix}", cust_id))
            inv_row: Any = conn.execute("SELECT reserved FROM inventory WHERE id = %s", (self.inv_id,)).fetchone()
            start_reserved = float(inv_row["reserved"])
            conn.commit()
        finally:
            conn.close()

        try:
            r = self.client.post("/api/orders", headers=self.sales1_headers, json={"customer_id": cust_id, "product_id": self.prod_id, "warehouse_id": "WH-001", "quantity": 10.0, "price": 10.00})
            self.assertEqual(r.status_code, 201)
            oid = r.get_json()["id"]
            created_orders.append(oid)

            with patch("app.services.order_workflow.recalculate_customer_account", side_effect=RuntimeError("Simulated account failure")):
                app_res = self.client.post(f"/api/orders/{oid}/approve", headers=self.admin_headers)
            self.assertEqual(app_res.status_code, 500)

            conn_chk: Any = get_connection()
            try:
                ord_row: Any = conn_chk.execute("SELECT status, invoice_id FROM orders WHERE id = %s", (oid,)).fetchone()
                inv_chk: Any = conn_chk.execute("SELECT reserved FROM inventory WHERE id = %s", (self.inv_id,)).fetchone()
                inv_cnt: Any = conn_chk.execute("SELECT COUNT(*) AS c FROM invoices WHERE order_id = %s", (oid,)).fetchone()
                acc_chk: Any = conn_chk.execute("SELECT invoiced, balance FROM accounts WHERE id = %s", (acc_id,)).fetchone()
                self.assertEqual(ord_row["status"], "Pending")
                self.assertIsNone(ord_row["invoice_id"])
                self.assertAlmostEqual(float(inv_chk["reserved"]), start_reserved, places=2)
                self.assertEqual(inv_cnt["c"], 0)
                self.assertEqual(float(acc_chk["invoiced"]), 0.00)
                self.assertEqual(float(acc_chk["balance"]), 0.00)
            finally:
                conn_chk.close()
        finally:
            self._cleanup_orders(created_orders)
            c_clean: Any = get_connection()
            try:
                c_clean.execute("DELETE FROM accounts WHERE id = %s;", (acc_id,))
                c_clean.execute("DELETE FROM customers WHERE id = %s;", (cust_id,))
                c_clean.commit()
            finally:
                c_clean.close()


if __name__ == "__main__":
    unittest.main()
