from pathlib import Path
import unittest


class EmployeeApprovalTemplateTests(unittest.TestCase):
    def test_approval_posts_shopify_resource_id_separately(self):
        root = Path(__file__).parents[1]
        template = (root / "templates" / "employee_approvals_panel.html").read_text()
        script = (root / "static" / "employee-approvals.js").read_text()

        self.assertIn('data-order="{{ approval.order_id }}"', template)
        self.assertIn('data-shopify="{{ approval.shopify_id }}"', template)
        self.assertIn("order_id: order, shopify_id: shopify", script)


if __name__ == "__main__":
    unittest.main()
