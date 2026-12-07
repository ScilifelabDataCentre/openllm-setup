import base64
import importlib.util
import sys
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError


@pytest.fixture
def approval(monkeypatch, request):
    """Load the standalone Function with only Open WebUI's database APIs mocked."""
    for name in (
        "ACCOUNT_APPROVAL_SEND",
        "ACCOUNT_APPROVAL_SENDER_NAME",
        "ACCOUNT_APPROVAL_SUBJECT",
        "ACCOUNT_APPROVAL_LOGIN_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GMAIL_CREDENTIALS_JSON", "{}")
    monkeypatch.setenv("GMAIL_DELEGATED_USER", "delegate@example.org")
    monkeypatch.setenv("GMAIL_SENDER_EMAIL", "sender@example.org")
    for name, value in getattr(request, "param", {}).items():
        monkeypatch.setenv(name, value)

    for name in ("open_webui", "open_webui.models"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    for name, symbol in (("config", "Config"), ("users", "Users"), ("groups", "Groups")):
        module_name = f"open_webui.models.{name}"
        dependency = ModuleType(module_name)
        setattr(dependency, symbol, MagicMock())
        monkeypatch.setitem(sys.modules, module_name, dependency)

    path = Path(__file__).parents[2] / "functions" / "oi_account_approval_notification.py"
    spec = importlib.util.spec_from_file_location("approval_under_test", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    groups = {
        "account-verified": SimpleNamespace(id="verified-group"),
        "email-verified": SimpleNamespace(id="email-group"),
    }
    module.Groups.get_group_by_name = AsyncMock(side_effect=groups.get)
    module.Groups.get_groups_by_member_id = AsyncMock(return_value=[])
    module.Groups.add_users_to_group = AsyncMock(return_value=True)
    module.Groups.remove_users_from_group = AsyncMock()
    module.Config.get = AsyncMock(return_value="https://example.org")
    module.Users.update_user_by_id = AsyncMock()
    module.Users.update_user_role_by_id = AsyncMock()
    module.Users.get_users = AsyncMock(return_value={"users": [], "total": 0})
    return module


# Recorded by the registration questionnaire Function; required for approval by default.
SUBMITTED = {"scilifelab_questionnaire": {"id": "q-1", "submittedAt": "2026-11-13T12:00:00Z"}}


def make_user(role, marked=False, email="user@example.org", info=None):
    info = dict(info or {})
    if marked:
        info["scilifelab_awaiting_approval"] = True
    return SimpleNamespace(id="user-1", email=email, name="Ada", role=role, info=info)


def make_event(approval, user):
    event = approval.Event()
    event.send_approval_email = MagicMock()
    approval.Users.get_user_by_id = AsyncMock(return_value=user)
    return event


def saved_info(approval):
    user_id, update = approval.Users.update_user_by_id.call_args.args
    assert user_id == "user-1"
    return update["info"]


ROLE_UPDATED = ("user.role_updated", {"subject": {"id": "user-1"}, "data": {"role": "user"}})
SCIM_UPDATED = ("user.updated", {"subject": {"id": "user-1"}, "data": {"updated_fields": ["role"]}})


def test_defaults(approval):
    valves = approval.Event().valves
    assert valves.send_on_approval is True
    assert valves.sender_name == "SciLifeLab OpenLLM"
    assert valves.email_subject == "SciLifeLab OpenLLM: Your account has been approved"
    assert valves.login_url == ""
    assert valves.require_questionnaire is True


@pytest.mark.parametrize("approval", [{
    "ACCOUNT_APPROVAL_SEND": "false",
    "ACCOUNT_APPROVAL_SENDER_NAME": "Deployment name",
    "ACCOUNT_APPROVAL_SUBJECT": "Deployment subject",
    "ACCOUNT_APPROVAL_LOGIN_URL": " https://llm.example.org/ ",
    "ACCOUNT_APPROVAL_REQUIRE_QUESTIONNAIRE": "false",
}], indirect=True)
def test_environment_defaults_and_saved_overrides(approval):
    event = approval.Event()
    assert event.valves.send_on_approval is False
    assert event.valves.sender_name == "Deployment name"
    assert event.valves.email_subject == "Deployment subject"
    assert event.valves.login_url == "https://llm.example.org/"
    assert event.valves.require_questionnaire is False
    event.valves = event.Valves(send_on_approval=True, login_url="")
    assert event.valves.send_on_approval is True
    assert event.valves.login_url == ""


@pytest.mark.parametrize("field,value", [
    ("sender_name", " "),
    ("email_subject", "Hello\r\nBcc: other@example.org"),
    ("login_url", "http://example.org"),
    ("login_url", "example.org"),
])
def test_invalid_valves_rejected(approval, field, value):
    with pytest.raises(ValidationError):
        approval.Event.Valves(**{field: value})


@pytest.mark.parametrize("approval", [{"ACCOUNT_APPROVAL_LOGIN_URL": "ftp://x"}], indirect=True)
def test_environment_defaults_are_validated(approval):
    with pytest.raises(ValidationError):
        approval.Event()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,payload", [ROLE_UPDATED, SCIM_UPDATED])
async def test_marked_pending_user_approved_receives_email(approval, name, payload):
    event = make_event(approval, make_user("user", marked=True, info={"other": 1, **SUBMITTED}))
    await event.event(payload, __event_name__=name)
    event.send_approval_email.assert_called_once_with(
        "user@example.org", "Ada", "https://example.org"
    )
    approval.Groups.get_group_by_name.assert_any_await("account-verified")
    approval.Groups.add_users_to_group.assert_awaited_once_with("verified-group", ["user-1"])
    # The marker is cleared, preserving unrelated info.
    assert saved_info(approval) == {"other": 1, **SUBMITTED}


@pytest.mark.asyncio
async def test_repeated_event_sends_once(approval):
    user = make_user("user", marked=True, info=SUBMITTED)
    event = make_event(approval, user)
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    assert event.send_approval_email.call_count == 1
    approval.Groups.add_users_to_group.assert_awaited_once()


@pytest.mark.asyncio
async def test_unmarked_user_role_change_sends_nothing(approval):
    # E.g. an admin demoted to user: never pending as far as we know.
    event = make_event(approval, make_user("user"))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    event.send_approval_email.assert_not_called()
    approval.Users.update_user_by_id.assert_not_called()
    approval.Groups.add_users_to_group.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["user.created", "auth.signup", "user.role_updated"])
async def test_pending_user_is_marked(approval, name):
    event = make_event(approval, make_user("pending"))
    await event.event({"subject": {"id": "user-1"}}, __event_name__=name)
    assert saved_info(approval) == {"scilifelab_awaiting_approval": True}
    event.send_approval_email.assert_not_called()


@pytest.mark.asyncio
async def test_signup_then_approval_flow(approval):
    user = make_user("pending")
    event = make_event(approval, user)
    await event.event({"subject": {"id": "user-1"}}, __event_name__="user.created")
    user.info = {**user.info, **SUBMITTED}
    user.role = "user"
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    event.send_approval_email.assert_called_once()
    assert user.info == SUBMITTED


@pytest.mark.asyncio
async def test_pending_to_admin_clears_marker_without_email(approval):
    event = make_event(approval, make_user("admin", marked=True))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    event.send_approval_email.assert_not_called()
    assert saved_info(approval) == {}


@pytest.mark.asyncio
async def test_paused_sending_adds_group_and_clears_marker_without_email(approval):
    event = make_event(approval, make_user("user", marked=True, info=SUBMITTED))
    event.valves = event.Valves(send_on_approval=False)
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.add_users_to_group.assert_awaited_once_with("verified-group", ["user-1"])
    event.send_approval_email.assert_not_called()
    assert saved_info(approval) == SUBMITTED


@pytest.mark.asyncio
async def test_unrelated_user_update_ignored(approval):
    event = make_event(approval, make_user("user", marked=True))
    await event.event(
        {"subject": {"id": "user-1"}, "data": {"updated_fields": ["timezone"]}},
        __event_name__="user.updated",
    )
    approval.Users.get_user_by_id.assert_not_called()
    event.send_approval_email.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [
    "GMAIL_CREDENTIALS_JSON", "GMAIL_DELEGATED_USER", "GMAIL_SENDER_EMAIL",
])
async def test_missing_settings_keep_function_inactive(approval, monkeypatch, caplog, setting):
    monkeypatch.setenv(setting, " ")
    event = make_event(approval, make_user("user", marked=True))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0], __app__=object())
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    event.send_approval_email.assert_not_called()
    approval.Users.get_user_by_id.assert_not_called()
    approval.Users.get_users.assert_not_called()
    warnings = [r for r in caplog.records if "inactive" in r.getMessage()]
    assert len(warnings) == 1 and setting in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_backfill_marks_existing_pending_users_once_per_app(approval):
    unmarked = make_user("pending")
    marked = SimpleNamespace(**{**vars(make_user("pending", marked=True)), "id": "user-2"})
    approval.Users.get_users = AsyncMock(return_value={"users": [unmarked, marked], "total": 2})
    event = make_event(approval, None)
    app = object()
    await event.event({}, __event_name__="system.startup.completed", __app__=app)
    await event.event({}, __event_name__="system.startup.completed", __app__=app)
    approval.Users.get_users.assert_awaited_once_with(filter={"roles": ["pending"]})
    approval.Users.update_user_by_id.assert_awaited_once_with(
        "user-1", {"info": {"scilifelab_awaiting_approval": True}}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("valve,config,expected", [
    ("https://llm.example.org", "https://ignored.example.org", "https://llm.example.org"),
    ("", "https://example.org", "https://example.org"),
    ("", "http://localhost:8080", ""),
    ("", None, ""),
])
async def test_login_link(approval, valve, config, expected):
    approval.Config.get = AsyncMock(return_value=config)
    event = approval.Event()
    event.valves = event.Valves(login_url=valve)
    assert await event.login_link() == expected


def sent_message(approval, monkeypatch, link):
    session = MagicMock()
    session.__enter__.return_value = session
    monkeypatch.setattr(approval, "AuthorizedSession", MagicMock(return_value=session))
    monkeypatch.setattr(
        approval.service_account.Credentials, "from_service_account_info", MagicMock()
    )
    approval.Event().send_approval_email("user@example.org", "Ada", link)
    raw = session.post.call_args.kwargs["json"]["raw"]
    return BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))


def test_email_content(approval, monkeypatch):
    message = sent_message(approval, monkeypatch, "https://example.org")
    assert message["From"] == "SciLifeLab OpenLLM <sender@example.org>"
    assert message["To"] == "user@example.org"
    assert message["Subject"] == "SciLifeLab OpenLLM: Your account has been approved"
    body = message.get_content()
    assert "Hello Ada" in body
    assert "approved" in body
    assert "https://example.org" in body


def test_email_without_link(approval, monkeypatch):
    body = sent_message(approval, monkeypatch, "").get_content()
    assert "You can now sign in." in body
    assert "https://" not in body


@pytest.mark.asyncio
async def test_existing_membership_is_preserved(approval):
    approval.Groups.get_groups_by_member_id.return_value = [
        SimpleNamespace(id="other-group"), SimpleNamespace(id="verified-group")
    ]
    event = make_event(approval, make_user("user", marked=True, info=SUBMITTED))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.add_users_to_group.assert_not_awaited()
    event.send_approval_email.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "failed", "exception", "remove"])
async def test_group_failure_preserves_marker_for_retry(approval, failure):
    user = make_user("user", marked=True, info=SUBMITTED)
    event = make_event(approval, user)
    if failure == "missing":
        approval.Groups.get_group_by_name = AsyncMock(return_value=None)
    elif failure == "failed":
        approval.Groups.add_users_to_group.return_value = False
    elif failure == "exception":
        approval.Groups.add_users_to_group.side_effect = RuntimeError("Database unavailable")
    else:
        approval.Groups.get_groups_by_member_id = AsyncMock(return_value=[SimpleNamespace(id="email-group")])
        approval.Groups.remove_users_from_group.side_effect = RuntimeError("Database unavailable")
    with pytest.raises(RuntimeError):
        await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    assert user.info[approval.PENDING_MARKER] is True
    approval.Users.update_user_by_id.assert_not_awaited()
    event.send_approval_email.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("role,marked", [("pending", False), ("admin", True), ("user", False)])
async def test_non_approvals_do_not_assign_group(approval, role, marked):
    event = make_event(approval, make_user(role, marked=marked))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.get_group_by_name.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_email_does_not_prevent_group_assignment(approval):
    event = make_event(approval, make_user("user", marked=True, email="", info=SUBMITTED))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.add_users_to_group.assert_awaited_once_with("verified-group", ["user-1"])
    event.send_approval_email.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,payload", [ROLE_UPDATED, SCIM_UPDATED])
async def test_approval_without_questionnaire_is_undone(approval, name, payload, caplog):
    user = make_user("user", marked=True, info={"other": 1})
    event = make_event(approval, user)
    await event.event(payload, __event_name__=name)
    approval.Users.update_user_role_by_id.assert_awaited_once_with("user-1", "pending")
    approval.Groups.get_group_by_name.assert_not_awaited()
    approval.Groups.add_users_to_group.assert_not_awaited()
    event.send_approval_email.assert_not_called()
    # The marker stays, so a later approval after submission completes normally.
    approval.Users.update_user_by_id.assert_not_awaited()
    assert user.info == {"other": 1, "scilifelab_awaiting_approval": True}
    assert "without a registration questionnaire" in caplog.text


@pytest.mark.asyncio
async def test_reapproval_after_questionnaire_completes(approval):
    user = make_user("user", marked=True)
    event = make_event(approval, user)
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    assert user.role == "pending"
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])  # Repeated event.
    approval.Users.update_user_role_by_id.assert_awaited_once()
    user.info = {**user.info, **SUBMITTED}
    user.role = "user"
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.add_users_to_group.assert_awaited_once_with("verified-group", ["user-1"])
    event.send_approval_email.assert_called_once()
    assert user.info == SUBMITTED


@pytest.mark.asyncio
@pytest.mark.parametrize("role,marked", [("admin", True), ("user", False)])
async def test_questionnaire_not_required_for_admins_or_unmarked_users(approval, role, marked):
    event = make_event(approval, make_user(role, marked=marked))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Users.update_user_role_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_questionnaire_requirement_can_be_disabled(approval):
    event = make_event(approval, make_user("user", marked=True))
    event.valves = event.Valves(require_questionnaire=False)
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Users.update_user_role_by_id.assert_not_awaited()
    event.send_approval_email.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [True, False])
async def test_approval_removes_email_verified_membership(approval, send):
    approval.Groups.get_groups_by_member_id = AsyncMock(
        return_value=[SimpleNamespace(id="email-group"), SimpleNamespace(id="other-group")]
    )
    event = make_event(approval, make_user("user", marked=True, info=SUBMITTED))
    event.valves = event.Valves(send_on_approval=send)
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.add_users_to_group.assert_awaited_once_with("verified-group", ["user-1"])
    approval.Groups.remove_users_from_group.assert_awaited_once_with("email-group", ["user-1"])


@pytest.mark.asyncio
async def test_approval_without_email_verified_membership_removes_nothing(approval):
    event = make_event(approval, make_user("user", marked=True, info=SUBMITTED))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.remove_users_from_group.assert_not_awaited()
    event.send_approval_email.assert_called_once()


@pytest.mark.asyncio
async def test_approval_works_without_email_verified_group(approval):
    approval.Groups.get_group_by_name = AsyncMock(
        side_effect={"account-verified": SimpleNamespace(id="verified-group")}.get
    )
    event = make_event(approval, make_user("user", marked=True, info=SUBMITTED))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.add_users_to_group.assert_awaited_once()
    approval.Groups.remove_users_from_group.assert_not_awaited()
    event.send_approval_email.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("role,info", [("pending", SUBMITTED), ("user", {})])
async def test_unapproved_users_keep_email_verified(approval, role, info):
    approval.Groups.get_groups_by_member_id = AsyncMock(return_value=[SimpleNamespace(id="email-group")])
    event = make_event(approval, make_user(role, marked=True, info=info))
    await event.event(ROLE_UPDATED[1], __event_name__=ROLE_UPDATED[0])
    approval.Groups.remove_users_from_group.assert_not_awaited()
