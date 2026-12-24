import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import portable


class LauncherTests(unittest.TestCase):
    def test_setup_and_restart(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True), \
                patch("src.auth.get_default_auth_dir", return_value=Path(temp)), \
                patch("builtins.input", return_value="owner"), \
                patch("getpass.getpass") as prompt, patch("subprocess.call", return_value=0) as launch:
            prompt.side_effect = KeyboardInterrupt
            self.assertEqual(portable.main(["setup"]), 1)
            self.assertEqual(portable.main(["run"]), 1)
            launch.assert_not_called()
            prompt.side_effect = None
            prompt.return_value = "Ströng#Test123"
            self.assertEqual(portable.main(["setup"]), 0)
            self.assertEqual(prompt.call_count, 3)
            self.assertEqual(portable.main(["run"]), 0)
            self.assertIn("--server.address=127.0.0.1", launch.call_args.args[0])
            self.assertEqual(launch.call_args.kwargs["env"][portable.AUTH_MODE_ENV_VAR], "portable")
            with closing(portable.AuthService.portable()) as service:
                self.assertTrue(service.authenticate("owner", prompt.return_value).session_token)

    def test_portable_roles_lockout_and_audit(self):
        from src.auth import AuthenticationError, AuthorizationError, RateLimitError, UserRole

        with tempfile.TemporaryDirectory() as temp, \
                patch("src.auth.get_default_auth_dir", return_value=Path(temp)), \
                closing(portable.AuthService.portable(create=True)) as service:
            password = "Strong#Test123"
            service.create_initial_admin("owner", password, password)
            admin = service.authenticate("owner", password).session_token
            service.create_user(admin, username="operator", password=password,
                                confirm_password=password, role=UserRole.USER)
            user = service.authenticate("operator", password).session_token
            with self.assertRaises(AuthorizationError):
                service.list_users(user)
            for _ in range(5):
                with self.assertRaises(AuthenticationError):
                    service.authenticate("operator", "incorrect")
            with self.assertRaises(RateLimitError):
                service.authenticate("operator", password)
            events = service.list_audit_events(admin)
            self.assertTrue(any("LOCK" in event.event_type.upper() or
                                "RATE" in event.event_type.upper() for event in events))
