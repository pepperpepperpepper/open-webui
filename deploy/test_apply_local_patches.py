#!/usr/bin/env python3
"""Focused tests for the OAuth app-redirect patch in deploy/apply_local_patches.py.

Covers the app=chat (owui-chat Android client) CSRF `state` compatibility:
  - valid 43-char base64url state is persisted at login and echoed on callback
  - missing / malformed state is rejected at login
  - state (and the app-chat marker) are consumed exactly once
  - app=1 (voice) and normal web flows are unchanged, byte-for-byte

Stdlib only (no pytest on this host). Run from anywhere:

    /var/www/open-webui/.venv/bin/python -m unittest discover \
        -s /var/www/open-webui/deploy -p 'test_apply_local_patches.py' -v
"""
from __future__ import annotations

import asyncio
import difflib
import importlib.util
import io
import json
import contextlib
import os
import shutil
import string
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent
SCRIPT_PATH = DEPLOY_DIR / "apply_local_patches.py"
REAPPLY_SCRIPT_PATH = DEPLOY_DIR / "reapply_after_open_webui_upgrade.sh"
UPGRADE_SCRIPT_PATH = DEPLOY_DIR / "upgrade_open_webui.sh"
WHEEL_PIN_PATH = DEPLOY_DIR / "open_webui_wheel_pin.json"
WHEEL_OAUTH_MEMBER = "open_webui/utils/oauth.py"


def _pinned_wheel_path(pin_path: Path = WHEEL_PIN_PATH) -> Path:
    """Resolve the wheel from deploy/open_webui_wheel_pin.json.

    Deliberately NOT tolerant: a hardcoded wheel name used to turn the only
    test that exercises real upstream source into a silent skip on the next
    wheel bump, so anchor drift would go unnoticed while the suite reported OK.
    Every failure mode here raises.
    """

    if not pin_path.exists():
        raise AssertionError(f"wheel pin file missing: {pin_path}")
    pin = json.loads(pin_path.read_text(encoding="utf-8"))
    wheel_rel = pin.get("wheel_path")
    if not wheel_rel:
        raise AssertionError(f"{pin_path} has no 'wheel_path' key: {sorted(pin)}")
    wheel = (pin_path.parent / wheel_rel).resolve()
    if not wheel.exists():
        raise AssertionError(
            f"pinned wheel missing: {wheel} (from {pin_path} 'wheel_path'={wheel_rel!r}). "
            "Fetch the pinned wheel or re-pin; this test must not be skipped."
        )
    return wheel

# The client sends a 43-char base64url nonce (32 bytes, unpadded).
STATE_ALPHABET = string.ascii_letters + string.digits + "-_"
VALID_STATE = (STATE_ALPHABET * 2)[:43]

# Minimal stand-in for the upstream oauth.py: the two patch anchors embedded
# byte-for-byte at their real 8-space indentation, inside runnable functions
# with tiny fakes for the pieces the patch touches. The patch anchors on exact
# text, so if apply_local_patches.py's anchors drift from upstream, patching
# this fixture fails in setUpClass.
FIXTURE_SOURCE = '''\
import re
import urllib.parse


class RedirectResponse:
    def __init__(self, url, headers=None, **kwargs):
        self.url = url
        self.headers = headers if headers is not None else {}
        self.cookies = []

    def set_cookie(self, **kwargs):
        self.cookies.append(kwargs)


class FakeClient:
    calls = 0

    async def authorize_redirect(self, request, redirect_uri, **kwargs):
        FakeClient.calls += 1
        return RedirectResponse(url="https://idp.example/authorize")


class Manager:
    async def handle_login(self, request, client, redirect_uri, **kwargs):
        return await client.authorize_redirect(request, redirect_uri, **kwargs)

    async def handle_callback(self, request, response, error_message=None, jwt_token="test-jwt"):
        redirect_base_url = "https://chat.example"
        redirect_url = f'{redirect_base_url}/auth'

        if error_message:
            redirect_url = f'{redirect_url}?error={urllib.parse.quote_plus(error_message)}'
            return RedirectResponse(url=redirect_url, headers=response.headers)

        response = RedirectResponse(url=redirect_url, headers=response.headers)
        return response
'''


class FakeQueryParams(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


class FakeRequest:
    def __init__(self, params=None, session=None):
        self.query_params = FakeQueryParams(params or {})
        self.session = session if session is not None else {}


class FakeResponse:
    def __init__(self):
        self.headers = {"x-fake-response": "1"}


def _load_script():
    spec = importlib.util.spec_from_file_location("apply_local_patches_under_test", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OAuthAppRedirectPatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.alp = _load_script()
        cls.tmpdir = Path(tempfile.mkdtemp(prefix="owui-oauth-patch-test-"))
        cls.fixture_path = cls.tmpdir / "fixture_oauth.py"
        cls.fixture_path.write_text(FIXTURE_SOURCE, encoding="utf-8")
        applied, msg = cls.alp._patch_oauth_app_redirect(cls.fixture_path, dry_run=False)
        if not applied:
            raise AssertionError(f"patch did not apply to fixture: {msg}")
        spec = importlib.util.spec_from_file_location("patched_fixture_oauth", cls.fixture_path)
        cls.patched = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.patched)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    # -- helpers ----------------------------------------------------------

    def login(self, params, session=None):
        request = FakeRequest(params, session=session)
        manager = self.patched.Manager()
        response = asyncio.run(
            manager.handle_login(
                request, self.patched.FakeClient(), "https://chat.example/oauth/google/login/callback"
            )
        )
        return request, response

    def callback(self, session, error_message=None):
        request = FakeRequest(session=session)
        manager = self.patched.Manager()
        return asyncio.run(
            manager.handle_callback(request, FakeResponse(), error_message=error_message)
        )

    # -- login: app=chat state validation ---------------------------------

    def test_login_chat_valid_state_persisted_before_authorize_redirect(self):
        self.patched.FakeClient.calls = 0
        request, response = self.login({"app": "chat", "state": VALID_STATE})
        self.assertEqual(
            request.session,
            {"owui_app_chat_login": True, "owui_app_chat_state": VALID_STATE},
        )
        # Valid state proceeds to the IdP authorize redirect.
        self.assertEqual(response.url, "https://idp.example/authorize")
        self.assertEqual(self.patched.FakeClient.calls, 1)

    def test_login_chat_valid_state_alphabet_variants(self):
        variants = [
            "A" * 43,
            "a" * 43,
            "0" * 43,
            "-" + "A" * 42,
            "A" * 42 + "_",
            "Ab0-_" * 8 + "Ab0",
        ]
        for state in variants:
            with self.subTest(state=state):
                self.assertEqual(len(state), 43)
                request, _ = self.login({"app": "chat", "state": state})
                self.assertEqual(request.session["owui_app_chat_state"], state)

    def test_login_chat_missing_state_rejected(self):
        self.patched.FakeClient.calls = 0
        request, response = self.login({"app": "chat"})
        self.assertEqual(response.url, "oopswtfchat://auth?error=invalid+state")
        # No app-chat marker was stored and the IdP flow never started.
        self.assertEqual(request.session, {})
        self.assertEqual(self.patched.FakeClient.calls, 0)

    def test_login_chat_empty_state_rejected(self):
        request, response = self.login({"app": "chat", "state": ""})
        self.assertEqual(response.url, "oopswtfchat://auth?error=invalid+state")
        self.assertEqual(request.session, {})

    def test_login_chat_malformed_state_rejected(self):
        bad_states = [
            ("length 42", VALID_STATE[:42]),
            ("length 44", (STATE_ALPHABET * 2)[:44]),
            ("plus", "A" * 42 + "+"),
            ("slash", "A" * 42 + "/"),
            ("equals padding", "A" * 42 + "="),
            ("dot", "A" * 21 + "." + "A" * 21),
            ("space", "A" * 21 + " " + "A" * 21),
            ("percent", "A" * 21 + "%" + "A" * 21),
            ("ampersand", "A" * 21 + "&" + "A" * 21),
            ("question", "A" * 21 + "?" + "A" * 21),
            ("newline", "A" * 21 + "\n" + "A" * 21),
            ("unicode letter", "A" * 21 + "é" + "A" * 21),
            ("unicode digit", "A" * 21 + "٣" + "A" * 21),
        ]
        for label, state in bad_states:
            with self.subTest(case=label):
                self.patched.FakeClient.calls = 0
                request, response = self.login({"app": "chat", "state": state})
                self.assertEqual(response.url, "oopswtfchat://auth?error=invalid+state")
                self.assertEqual(request.session, {})
                self.assertEqual(self.patched.FakeClient.calls, 0)

    # -- login: stale-marker clearing (last-started flow wins) -------------

    def test_login_web_clears_stale_native_markers(self):
        # An abandoned native flow must not hijack a later normal web login's
        # callback into either app scheme.
        stale = {
            "owui_app_login": True,
            "owui_app_chat_login": True,
            "owui_app_chat_state": VALID_STATE,
        }
        request, response = self.login({}, session=stale)
        self.assertEqual(request.session, {})
        self.assertEqual(response.url, "https://idp.example/authorize")
        # The web callback after it stays on the web.
        callback_response = self.callback(request.session)
        self.assertEqual(callback_response.url, "https://chat.example/auth")

    def test_login_chat_clears_stale_voice_marker(self):
        # A chat flow must never route its token to the voice scheme, even if
        # an abandoned ?app=1 flow left a voice marker behind.
        stale = {"owui_app_login": True}
        request, _ = self.login({"app": "chat", "state": VALID_STATE}, session=stale)
        self.assertEqual(
            request.session,
            {"owui_app_chat_login": True, "owui_app_chat_state": VALID_STATE},
        )
        response = self.callback(request.session)
        self.assertEqual(response.url, f"oopswtfchat://auth?token=test-jwt&state={VALID_STATE}")

    def test_login_voice_clears_stale_chat_marker_and_state(self):
        # Starting a voice flow drops an abandoned chat marker/state so it
        # cannot hijack this or a later callback; the voice flow itself is
        # unchanged.
        stale = {"owui_app_chat_login": True, "owui_app_chat_state": VALID_STATE}
        request, _ = self.login({"app": "1"}, session=stale)
        self.assertEqual(request.session, {"owui_app_login": True})
        response = self.callback(request.session)
        self.assertEqual(response.url, "oopswtfvoice://auth?token=test-jwt")
        # And the later web callback cannot be hijacked either.
        web = self.callback(request.session)
        self.assertEqual(web.url, "https://chat.example/auth")

    def test_login_chat_rejection_clears_prior_app_markers(self):
        # Every new login clears prior markers before setting the mode, so a
        # rejected chat attempt also supersedes an older abandoned flow.
        stale = {"owui_app_login": True}
        request, response = self.login({"app": "chat", "state": "not-valid"}, session=stale)
        self.assertEqual(response.url, "oopswtfchat://auth?error=invalid+state")
        self.assertEqual(request.session, {})

    # -- login: voice and web flows unchanged ------------------------------

    def test_login_app1_voice_unchanged(self):
        request, response = self.login({"app": "1"})
        self.assertEqual(request.session, {"owui_app_login": True})
        self.assertEqual(response.url, "https://idp.example/authorize")

    def test_login_web_unchanged(self):
        request, response = self.login({})
        self.assertEqual(request.session, {})
        self.assertEqual(response.url, "https://idp.example/authorize")

    # -- callback: app=chat echo -------------------------------------------

    def test_callback_chat_token_redirect_echoes_state(self):
        session = {"owui_app_chat_login": True, "owui_app_chat_state": VALID_STATE}
        response = self.callback(session)
        self.assertEqual(response.url, f"oopswtfchat://auth?token=test-jwt&state={VALID_STATE}")

    def test_callback_chat_error_redirect_echoes_state(self):
        session = {"owui_app_chat_login": True, "owui_app_chat_state": VALID_STATE}
        response = self.callback(session, error_message="access denied")
        self.assertEqual(
            response.url, f"oopswtfchat://auth?error=access+denied&state={VALID_STATE}"
        )

    def test_callback_chat_without_session_state_no_suffix(self):
        # Upgrade edge: marker set by the pre-state patch, no state stored.
        # The token still goes to the app, without a (possibly empty) &state=.
        session = {"owui_app_chat_login": True}
        response = self.callback(session)
        self.assertEqual(response.url, "oopswtfchat://auth?token=test-jwt")

    # -- callback: one-time consumption -------------------------------------

    def test_callback_chat_state_consumed_exactly_once(self):
        session = {"owui_app_chat_login": True, "owui_app_chat_state": VALID_STATE}
        first = self.callback(session)
        self.assertEqual(first.url, f"oopswtfchat://auth?token=test-jwt&state={VALID_STATE}")
        # Both the marker and the state are gone from the session.
        self.assertEqual(session, {})
        # A replayed callback with the same session falls back to the web flow.
        second = self.callback(session)
        self.assertEqual(second.url, "https://chat.example/auth")

    def test_callback_chat_state_consumed_on_error_path(self):
        session = {"owui_app_chat_login": True, "owui_app_chat_state": VALID_STATE}
        self.callback(session, error_message="denied")
        self.assertEqual(session, {})

    # -- callback: voice and web flows unchanged ----------------------------

    def test_callback_voice_token_redirect_unchanged(self):
        response = self.callback({"owui_app_login": True})
        self.assertEqual(response.url, "oopswtfvoice://auth?token=test-jwt")

    def test_callback_voice_error_redirect_unchanged(self):
        response = self.callback({"owui_app_login": True}, error_message="access denied")
        self.assertEqual(response.url, "oopswtfvoice://auth?error=access+denied")

    def test_callback_voice_marker_wins_over_chat(self):
        session = {
            "owui_app_login": True,
            "owui_app_chat_login": True,
            "owui_app_chat_state": VALID_STATE,
        }
        response = self.callback(session)
        self.assertEqual(response.url, "oopswtfvoice://auth?token=test-jwt")
        # The chat branch is not evaluated; its marker/state stay put.
        self.assertIn("owui_app_chat_state", session)

    def test_callback_web_unchanged(self):
        response = self.callback({})
        self.assertEqual(response.url, "https://chat.example/auth")

    def test_callback_web_error_unchanged(self):
        response = self.callback({}, error_message="access denied")
        self.assertEqual(response.url, "https://chat.example/auth?error=access+denied")

    # -- patch mechanics -----------------------------------------------------

    def test_patch_is_idempotent(self):
        target = self.tmpdir / "idempotent_oauth.py"
        target.write_text(FIXTURE_SOURCE, encoding="utf-8")
        first = self.alp._patch_oauth_app_redirect(target, dry_run=False)
        self.assertEqual(first, (True, "patched"))
        once = target.read_text(encoding="utf-8")
        second = self.alp._patch_oauth_app_redirect(target, dry_run=False)
        self.assertEqual(second, (False, "already patched"))
        self.assertEqual(target.read_text(encoding="utf-8"), once)

    def test_patch_is_deterministic(self):
        outputs = []
        for i in range(2):
            target = self.tmpdir / f"deterministic_{i}_oauth.py"
            target.write_text(FIXTURE_SOURCE, encoding="utf-8")
            applied, msg = self.alp._patch_oauth_app_redirect(target, dry_run=False)
            self.assertEqual((applied, msg), (True, "patched"))
            outputs.append(target.read_text(encoding="utf-8"))
        self.assertEqual(outputs[0], outputs[1])

    def test_patch_applies_to_pinned_wheel_and_output_compiles(self):
        wheel_path = _pinned_wheel_path()
        with zipfile.ZipFile(wheel_path) as zf:
            pristine = zf.read(WHEEL_OAUTH_MEMBER).decode("utf-8")
        target = self.tmpdir / "wheel_oauth.py"
        target.write_text(pristine, encoding="utf-8")
        applied, msg = self.alp._patch_oauth_app_redirect(target, dry_run=False)
        self.assertEqual((applied, msg), (True, "patched"))
        patched = target.read_text(encoding="utf-8")
        compile(patched, str(target), "exec")
        self.assertIn("owui_app_chat_state", patched)
        self.assertIn("&state=", patched)
        self.assertIn("oopswtfvoice", patched)
        # The upstream file is touched ONLY by insertions: no upstream line is
        # modified or deleted (web/voice code paths are preserved verbatim).
        diff = list(
            difflib.unified_diff(pristine.splitlines(), patched.splitlines(), n=0)
        )
        removed = [l for l in diff if l.startswith("-") and not l.startswith("---")]
        self.assertEqual(removed, [])
        inserted = [l for l in diff if l.startswith("+") and not l.startswith("+++")]
        self.assertGreater(len(inserted), 0)


class WheelPinResolutionTests(unittest.TestCase):
    """The pinned wheel is resolved from the pin file and never silently skipped."""

    def test_pin_file_resolves_to_an_existing_wheel(self):
        wheel = _pinned_wheel_path()
        self.assertTrue(wheel.exists())
        self.assertEqual(wheel.suffix, ".whl")

    def test_pin_file_declares_wheel_path_and_tag(self):
        pin = json.loads(WHEEL_PIN_PATH.read_text(encoding="utf-8"))
        self.assertIn("wheel_path", pin)
        self.assertIn("tag", pin)
        # Relative to deploy/, so the pin stays valid if the checkout moves.
        self.assertFalse(Path(pin["wheel_path"]).is_absolute())

    def test_pinned_wheel_contains_the_oauth_member(self):
        with zipfile.ZipFile(_pinned_wheel_path()) as zf:
            self.assertIn(WHEEL_OAUTH_MEMBER, zf.namelist())

    def test_missing_pinned_wheel_raises_instead_of_skipping(self):
        tmp = Path(tempfile.mkdtemp(prefix="owui-pin-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        pin = tmp / "open_webui_wheel_pin.json"
        pin.write_text(json.dumps({"wheel_path": "vendor/nope.whl"}), encoding="utf-8")
        with self.assertRaises(AssertionError) as ctx:
            _pinned_wheel_path(pin)
        self.assertIn("pinned wheel missing", str(ctx.exception))

    def test_missing_pin_file_raises(self):
        tmp = Path(tempfile.mkdtemp(prefix="owui-pin-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with self.assertRaises(AssertionError) as ctx:
            _pinned_wheel_path(tmp / "absent.json")
        self.assertIn("wheel pin file missing", str(ctx.exception))

    def test_pin_without_wheel_path_key_raises(self):
        tmp = Path(tempfile.mkdtemp(prefix="owui-pin-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        pin = tmp / "open_webui_wheel_pin.json"
        pin.write_text(json.dumps({"tag": "v0.0.0"}), encoding="utf-8")
        with self.assertRaises(AssertionError) as ctx:
            _pinned_wheel_path(pin)
        self.assertIn("no 'wheel_path' key", str(ctx.exception))


class ReapplyScriptTests(unittest.TestCase):
    """The +pepper branch must still re-apply the (not-baked-in) oauth patch."""

    @classmethod
    def setUpClass(cls):
        cls.text = REAPPLY_SCRIPT_PATH.read_text(encoding="utf-8")
        # The `*+pepper.*)` case arm, up to its `;;` terminator.
        start = cls.text.index("*+pepper.*)")
        cls.pepper_branch = cls.text[start : cls.text.index(";;", start)]

    def test_script_is_valid_shell(self):
        proc = subprocess.run(
            ["sh", "-n", str(REAPPLY_SCRIPT_PATH)], capture_output=True, text=True
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_pepper_branch_reapplies_oauth_patch(self):
        # The regression this guards: the branch used to be echo-only, so a
        # reinstall silently reverted native app login with no error.
        self.assertIn("apply_local_patches.py", self.pepper_branch)
        self.assertIn("--only oauth-app-redirect", self.pepper_branch)

    def test_pepper_branch_fails_loudly_on_anchor_drift(self):
        self.assertIn("--fail-on-unpatched", self.pepper_branch)

    def test_pepper_branch_does_not_reapply_baked_patches(self):
        # audio-cartesia / openai-provider-timing are baked into the fork
        # wheel; re-running them here would be wasted work at best. Comments
        # name them, so assert against the executable lines only.
        code = "\n".join(
            line
            for line in self.pepper_branch.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotIn("audio-cartesia", code)
        self.assertNotIn("openai-provider-timing", code)
        # ...and the one selector it does pass is the oauth patch.
        self.assertIn("--only oauth-app-redirect", code)

    def test_non_pepper_branch_still_applies_everything(self):
        tail = self.text[self.text.index(";;", self.text.index("*+pepper.*)")) :]
        fallback = tail[tail.index("*)") : tail.index("esac")]
        self.assertIn("apply_local_patches.py", fallback)
        self.assertNotIn("--only", fallback)

    def test_script_still_restarts_the_service_last(self):
        self.assertIn("s6-svc -r /service/open-webui", self.text)


class UpgradeScriptRecoveryTests(unittest.TestCase):
    """A failed upgrade must still restore the stack AND exit nonzero.

    upgrade_open_webui.sh stops every s6 service before pinning the wheel. If
    pin/reapply fails under `set -e`, the pre-trap version aborted with the whole
    stack down. These tests run the REAL script in a sandbox: only absolute paths
    are rewritten, so the control flow, trap and ordering under test are the
    shipped ones.
    """

    SERVICES = (
        "open-webui",
        "open-webui-livekit-server",
        "open-webui-livekit-portal",
        "open-webui-livekit-agent",
        "open-webui-pressure-watch",
        "open-webui-serper-tool",
    )

    def _sandbox(self, *, reapply_rc: int = 0, pin_rc: int = 0):
        box = Path(tempfile.mkdtemp(prefix="owui-upgrade-test-"))
        self.addCleanup(shutil.rmtree, box, ignore_errors=True)

        for svc in self.SERVICES:
            (box / "service" / svc).mkdir(parents=True)
            (box / "deploy" / "s6" / svc).mkdir(parents=True)

        calls = box / "s6-svc.log"
        bindir = box / "bin"
        bindir.mkdir()

        def shim(name, body):
            p = bindir / name
            p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            p.chmod(0o755)

        # `sudo` runs the command directly; `test` is a builtin, so route it to
        # the real binary the way sudo would.
        shim("sudo", 'if [ "$1" = "test" ]; then shift; exec /usr/bin/test "$@"; fi\nexec "$@"\n')
        shim("s6-svc", f'echo "$@" >> "{calls}"\nexit 0\n')
        shim("s6-svstat", "echo true\n")

        deploy = box / "deploy"
        for name, rc in (
            ("pin_open_webui_wheel.sh", pin_rc),
            ("reapply_after_open_webui_upgrade.sh", reapply_rc),
        ):
            p = deploy / name
            p.write_text(f'#!/bin/sh\necho "ran {name}" >> "{box}/steps.log"\nexit {rc}\n', encoding="utf-8")
            p.chmod(0o755)

        text = UPGRADE_SCRIPT_PATH.read_text(encoding="utf-8")
        text = text.replace("/var/www/open-webui/deploy/s6/", f"{box}/deploy/s6/")
        text = text.replace("cd /var/www/open-webui", f"cd {box}")
        text = text.replace('"/service/', f'"{box}/service/')
        script = box / "upgrade_open_webui.sh"
        script.write_text(text, encoding="utf-8")
        script.chmod(0o755)

        wheel = box / "fake.whl"
        wheel.write_bytes(b"not really a wheel")

        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
        proc = subprocess.run(
            ["sh", str(script), str(wheel)],
            capture_output=True, text=True, env=env, cwd=str(box),
        )
        log = calls.read_text(encoding="utf-8") if calls.exists() else ""
        started = [l.split()[-1].rsplit("/", 1)[-1] for l in log.splitlines() if l.startswith("-u ")]
        stopped = [l.split()[-1].rsplit("/", 1)[-1] for l in log.splitlines() if l.startswith("-d ")]
        return proc, started, stopped, log

    def test_failing_reapply_restores_every_service_and_exits_nonzero(self):
        proc, started, stopped, log = self._sandbox(reapply_rc=7)
        self.assertEqual(proc.returncode, 7, f"stdout={proc.stdout} stderr={proc.stderr}")
        self.assertCountEqual(stopped, list(self.SERVICES))
        self.assertCountEqual(
            started, list(self.SERVICES),
            f"failed upgrade left services down; s6-svc log:\n{log}",
        )
        self.assertIn("restoring previously-running services", proc.stderr)

    def test_failing_pin_restores_every_service_and_exits_nonzero(self):
        proc, started, stopped, _ = self._sandbox(pin_rc=3)
        self.assertEqual(proc.returncode, 3)
        self.assertCountEqual(started, list(self.SERVICES))

    def test_success_path_starts_each_service_exactly_once(self):
        proc, started, _, log = self._sandbox()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertCountEqual(started, list(self.SERVICES))
        # No double-start: the tail loop was replaced by the trap, not duplicated.
        for svc in self.SERVICES:
            with self.subTest(svc=svc):
                self.assertEqual(started.count(svc), 1, log)

    def test_recovery_runs_after_every_stop(self):
        _, started, stopped, log = self._sandbox(reapply_rc=7)
        lines = log.splitlines()
        last_stop = max(i for i, l in enumerate(lines) if l.startswith("-d "))
        first_start = min(i for i, l in enumerate(lines) if l.startswith("-u "))
        self.assertLess(last_stop, first_start, log)

    def test_services_not_up_before_are_not_started(self):
        # s6-svstat reports "true" for everything in _sandbox, so instead assert
        # the recovery loop is driven by the recorded list, not the static one.
        text = UPGRADE_SCRIPT_PATH.read_text(encoding="utf-8")
        body = text[text.index("restore_s6_services()") : text.index("trap restore_s6_services")]
        self.assertIn("for svc in $S6_UP_BEFORE", body)
        self.assertNotIn("for svc in $S6_SERVICES", body)

    def test_script_is_valid_shell(self):
        proc = subprocess.run(["sh", "-n", str(UPGRADE_SCRIPT_PATH)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_recovery_preserves_status_and_guards_reentry(self):
        text = UPGRADE_SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn("s6_status=$?", text)
        self.assertIn('exit "$s6_status"', text)
        self.assertIn("S6_RECOVERY_DONE", text)
        self.assertIn("trap restore_s6_services EXIT", text)


class PatchSelectorTests(unittest.TestCase):
    """--only / --fail-on-unpatched plumbing used by the deploy script."""

    @classmethod
    def setUpClass(cls):
        cls.alp = _load_script()

    def test_oauth_patch_is_a_valid_selector(self):
        self.assertIn(self.alp.PATCH_OAUTH_APP_REDIRECT, self.alp.ALL_PATCHES)
        self.assertEqual(self.alp.PATCH_OAUTH_APP_REDIRECT, "oauth-app-redirect")

    def test_oauth_patch_is_declared_not_baked_into_pepper_wheel(self):
        self.assertIn(
            self.alp.PATCH_OAUTH_APP_REDIRECT, self.alp.NOT_BAKED_INTO_PEPPER_WHEEL
        )
        self.assertNotIn(
            self.alp.PATCH_AUDIO_CARTESIA, self.alp.NOT_BAKED_INTO_PEPPER_WHEEL
        )
        self.assertNotIn(
            self.alp.PATCH_OPENAI_PROVIDER_TIMING, self.alp.NOT_BAKED_INTO_PEPPER_WHEEL
        )

    def test_success_messages_are_not_failures(self):
        for msg in ("patched", "already patched", "already", "would patch (3 replacements)",
                    "patched (pane=B, resize=2, isExpanded=1, getSize=0)"):
            with self.subTest(msg=msg):
                self.assertFalse(self.alp._is_unpatched_failure(msg))

    def test_failure_messages_are_failures(self):
        for msg in ("unpatched (pattern not found; upstream changed?)",
                    "no change",
                    "anchors not found (Open WebUI oauth.py changed?) — NOT patched",
                    "unpatched (target not found: /nope/oauth.py)"):
            with self.subTest(msg=msg):
                self.assertTrue(self.alp._is_unpatched_failure(msg))

    def test_only_oauth_dry_run_touches_nothing_else(self):
        # End-to-end against the deployed venv, in dry-run (writes nothing):
        # exactly what reapply_after_open_webui_upgrade.sh invokes.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.alp.main(
                ["--only", "oauth-app-redirect", "--fail-on-unpatched", "--dry-run"]
            )
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertIn("[oauth-app-redirect]", out)
        for other in ("[audio-cartesia]", "[openai-provider-timing]",
                      "[call-overlay]", "[chat-controls]"):
            with self.subTest(other=other):
                self.assertNotIn(other, out)


if __name__ == "__main__":
    unittest.main()
