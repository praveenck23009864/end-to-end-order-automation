import unittest

import new


class FakeButton:
    def __init__(self, label):
        self.label = label
        self.clicked = False

    def is_enabled(self):
        return True

    def is_visible(self):
        return True

    def click(self, **kwargs):
        if not kwargs.get("trial"):
            self.clicked = True


class FakeButtons:
    def __init__(self, items):
        self.items = items

    def count(self):
        return len(self.items)

    def filter(self, **kwargs):
        assert kwargs == {"visible": True}
        return self

    @property
    def first(self):
        return self.items[0]


class FakeScope:
    def __init__(self, labels):
        self.buttons = [FakeButton(label) for label in labels]

    def get_by_role(self, role, name):
        assert role == "button"
        return FakeButtons([button for button in self.buttons if name.fullmatch(button.label)])


class FakePage:
    def wait_for_timeout(self, _ms):
        pass


class NavigationTests(unittest.TestCase):
    def test_unique_supported_navigation_clicks(self):
        for label in ("Forward", "Forward >", "Continue", "Continue >", "Next", "Next >"):
            with self.subTest(label=label):
                scope = FakeScope([label])
                new.navigate_safely(FakePage(), scope, lambda: True, "test")
                self.assertTrue(scope.buttons[0].clicked)


    def test_missing_and_ambiguous_navigation_hands_off(self):
        import builtins
        from unittest.mock import patch
        for labels in ([], ["Forward >", "Continue"]):
            with self.subTest(labels=labels), patch.object(builtins, "input", return_value=""), patch("builtins.print") as printed:
                scope = FakeScope(labels)
                new.navigate_safely(FakePage(), scope, lambda: True, "test")
                self.assertTrue(printed.called)
                self.assertIn(new.MANUAL_NAVIGATION_MESSAGE, printed.call_args.args)
                self.assertFalse(any(button.clicked for button in scope.buttons))

    def test_dynamic_discovery_changed_labels_disabled_duplicates_and_stale(self):
        import error_recovery as recovery

        class Control:
            def __init__(self, label, enabled=True, visible=True):
                self.label, self.enabled, self.visible, self.clicked = label, enabled, visible, 0
            def is_visible(self): return self.visible
            def is_enabled(self): return self.enabled
            def evaluate(self, script):
                if 'return {label:' in script:
                    return {'label': self.label, 'tag': 'button', 'type': '', 'editable': False}
                return self.label
            def click(self, **kwargs):
                if not kwargs.get('trial'): self.clicked += 1
        class Locator:
            def __init__(self, controls): self.controls = controls
            def count(self): return len(self.controls)
            def nth(self, index): return self.controls[index]
            def all(self): return self.controls
            def locator(self, _selector): return self
            def evaluate_all(self, _script): return []
        class Frame:
            def __init__(self, controls): self.controls = controls
            def locator(self, selector):
                if selector.startswith(('.ui-widget-overlay', '[aria-modal', '[role="dialog"')):
                    return Locator([])
                return Locator(self.controls)
        class Page:
            def __init__(self, frame): self.frames = [frame]

        controls = [Control('View Details'), Control('View Details'), Control('Checkout', False), Control('Back', visible=False)]
        page = Page(Frame(controls))
        options = recovery.discover_actions(page)
        self.assertEqual([item['label'] for item in options], ['View Details', 'View Details', 'Checkout'])
        self.assertEqual([item['enabled'] for item in options], [True, True, False])
        self.assertTrue(recovery.select_action(page, options, '2'))
        self.assertEqual([control.clicked for control in controls], [0, 1, 0, 0])
        fresh = recovery.discover_actions(page)
        self.assertFalse(recovery.select_action(page, fresh, '3'))
        controls[1].label = 'Continue'
        self.assertFalse(recovery.select_action(page, options, '2'))
        self.assertEqual(recovery.discover_actions(Page(Frame([]))), [])


if __name__ == "__main__":
    unittest.main()
