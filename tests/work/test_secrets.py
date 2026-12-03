"""Work mode: secrets and work databases are unreadable; nothing self-approves."""

import json
import os
import sys

import pytest

from openjarvis.core.types import ToolCall, ToolResult
from openjarvis.security.file_policy import is_sensitive_file
from openjarvis.tools import proactive_tools
from openjarvis.tools._stubs import ToolExecutor
from openjarvis.tools.approval_store import (
    DECISION_ALWAYS_APPROVE,
    DECISION_ALWAYS_DENY,
    STATUS_APPROVED,
    STATUS_PENDING,
    ApprovalStore,
)
from openjarvis.tools.file_read import FileReadTool
from openjarvis.tools.proactive_tools import (
    ExecutePendingActionsTool,
    RecordDecisionTool,
    parse_approval_response,
)
from openjarvis.work import approvals as ap

# ---------------------------------------------------------------------------
# Secrets and work databases
# ---------------------------------------------------------------------------

UNDER_CONFIG_DIR = [
    "env",
    "config.toml",
    "cloud-keys.env",
    ".vault_key",
    "connectors/gmail.json",
    "mcp/trello.json",  # tokens written by `jarvis add`
    "approvals.db",
    "work_approvals.db",
    "work_approvals.db-wal",
    "work_approvals.db-shm",
    "memory.sqlite",
    "memory.sqlite3",
    "sub/dir/state.db",
    "whatsapp_baileys_bridge/auth/creds.json",
    "ENV",  # same file on a case-insensitive disk
    "Approvals.DB",
]


@pytest.fixture
def work_home(tmp_path, monkeypatch):
    """Work mode on; config dir, config file and named secret files apart."""
    home, other = tmp_path / "home", tmp_path / "other"
    home.mkdir()
    other.mkdir()
    cfg = other / "work.toml"
    cfg.write_text(
        "[work]\nenabled = true\n"
        f'[security]\nvault_key_path = "{other / "vault.bin"}"\n'
        f'[tools.mcp]\nenabled = true\nservers = "{other / "servers.json"}"\n'
    )
    monkeypatch.setenv("OPENJARVIS_HOME", str(home))
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(cfg))
    return home, other


def _make(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("secret\n")
    return path


def _refused(path):
    assert is_sensitive_file(path)
    result = FileReadTool().execute(path=str(path))
    assert result.success is False
    assert result.content != "secret\n"


@pytest.mark.parametrize("name", UNDER_CONFIG_DIR)
def test_work_db_and_secrets_refused(work_home, name):
    home, _ = work_home
    _refused(_make(home / name))


@pytest.mark.parametrize("name", ["work.toml", "vault.bin", "servers.json"])
def test_named_secret_files_refused(work_home, name):
    _, other = work_home
    path = other / name
    if not path.exists():
        _make(path)
    _refused(path)


def test_relative_mcp_servers_file_refused(work_home):
    home, other = work_home
    (other / "work.toml").write_text(
        '[work]\nenabled = true\n[tools.mcp]\nservers = "mcp/servers.json"\n'
    )
    _refused(_make(home / "mcp" / "servers.json"))


def test_link_to_a_secret_is_refused(work_home, tmp_path):
    home, _ = work_home
    target = _make(home / "env")
    link = tmp_path / "notes.txt"
    link.symlink_to(target)
    _refused(link)
    # a link to the config dir, then the name inside it
    (tmp_path / "jarvis").symlink_to(home)
    _refused(tmp_path / "jarvis" / "env")


@pytest.mark.parametrize("name", ["env", "config.toml", ".vault_key"])
def test_secret_that_is_a_link_elsewhere_refused(work_home, tmp_path, name):
    # e.g. the env file kept in a dotfiles folder and linked into the config dir
    home, _ = work_home
    target = _make(tmp_path / "dotfiles" / f"real_{name.strip('.')}")
    (home / name).symlink_to(target)
    _refused(target)


@pytest.mark.parametrize(
    "name", ["env", "config.toml", "work_approvals.db", "connectors/a.json"]
)
def test_other_name_for_the_same_folder_refused(work_home, name):
    # macOS reaches the same files under /System/Volumes/Data as well.
    home, _ = work_home
    plain = _make(home / name).resolve()
    alias = "/System/Volumes/Data" + str(plain)
    if sys.platform != "darwin" or not os.path.exists(alias):
        pytest.skip("no /System/Volumes/Data alias here")
    assert os.path.samefile(alias, plain)
    _refused(alias)


def test_hard_link_to_a_secret_refused(work_home, tmp_path):
    home, _ = work_home
    link = tmp_path / "notes.txt"
    os.link(_make(home / "env"), link)
    _refused(link)


def test_process_files_refused(work_home):
    assert is_sensitive_file("/proc/self/environ")
    assert is_sensitive_file("/dev/fd/3")


def test_ordinary_files_still_readable(work_home, tmp_path):
    home, _ = work_home
    for path in (_make(home / "notes.txt"), _make(tmp_path / "plain.db.txt")):
        assert not is_sensitive_file(path)
        result = FileReadTool().execute(path=str(path))
        assert result.success and result.content == "secret\n"


def test_work_off_policy_unchanged(work_off, tmp_path):
    for name in ("env", "config.toml", "approvals.db", "connectors/gmail.json"):
        path = _make(tmp_path / name) if name != "config.toml" else tmp_path / name
        assert not is_sensitive_file(path)
        assert FileReadTool().execute(path=str(path)).success
    assert is_sensitive_file(tmp_path / ".env")  # upstream rule still applies


# ---------------------------------------------------------------------------
# Proactive approvals
# ---------------------------------------------------------------------------


@pytest.fixture
def pstore(tmp_path, monkeypatch):
    store = ApprovalStore(str(tmp_path / "proactive.db"))
    monkeypatch.setattr(proactive_tools, "_store", store)
    return store


class Recorder:
    def __init__(self):
        self.ran = []

    def __call__(self, action):
        self.ran.append(action.id)
        return True, "ran"


def _proposal(store, tier="medium", key="sms_send:x"):
    return store.queue_action(
        action_type="sms_send",
        description="Text the team",
        payload={"contact": "c", "body": "b"},
        permission_key=key,
        tier=tier,
    )


def test_proactive_tools_cannot_touch_work_items(work_on, pstore):
    ws = ap.work_store()
    try:
        item = ap.queue(ws, "fake_write", "x:y", {"a": 1}, timeout=30.0)
    finally:
        ws.close()
    rec = Recorder()
    for item_id in (item.id, item.id[2:]):
        RecordDecisionTool().execute(action_id=item_id, approved=True)
        ExecutePendingActionsTool(executor_fn=rec).execute(action_ids=[item_id])
    ws = ap.work_store()
    try:
        assert ap.get(ws, item.id).state == "waiting"
    finally:
        ws.close()
    assert rec.ran == []


class FakeEngine:
    engine_id = "fake"

    def __init__(self, proposals):
        self._content = "```json\n" + json.dumps(proposals) + "\n```"

    def generate(self, messages, **kwargs):
        return {"content": self._content, "usage": {}}


def _run_agent(monkeypatch, store, proposals):
    from openjarvis.agents.proactive_agent import ProactiveAgent
    from openjarvis.tools.digest_collect import DigestCollectTool
    from openjarvis.work import gate

    ran = []
    monkeypatch.setattr(
        DigestCollectTool,
        "execute",
        lambda self, **kw: ToolResult(tool_name="digest_collect", content="id=1 hi"),
    )
    # The class the agent builds, read now: agents/tool_resolver.py may have
    # reloaded the tool module since this file imported it.
    monkeypatch.setattr(
        proactive_tools.ExecutePendingActionsTool,
        "_run_action",
        lambda self, action: ran.append(action.id) or (True, "ran"),
    )
    real_check = gate.check

    def check(tool, name, params, *args, **kwargs):
        if name == "digest_collect":  # stands in for the collected mail
            return None
        return real_check(tool, name, params, *args, **kwargs)

    monkeypatch.setattr(gate, "check", check)
    agent = ProactiveAgent(FakeEngine(proposals), "m", approval_store=store)
    agent.run()
    return ran


def _sms(tier="medium"):
    return {
        "action_type": "sms_send",
        "tier": tier,
        "permission_key": "sms_send:x",
        "description": "Text the team",
        "payload": {"contact": "c", "body": "b"},
    }


def test_proactive_trivial_tier_not_auto_approved_in_work_mode(
    work_on, pstore, monkeypatch
):
    ran = _run_agent(monkeypatch, pstore, [_sms("trivial")])
    [action] = pstore.list_pending()
    assert action.status == STATUS_PENDING
    assert pstore.list_approved() == []
    assert ran == []


def test_always_rule_ignored_in_work_mode(work_on, pstore, monkeypatch):
    pstore.set_permission("sms_send:x", DECISION_ALWAYS_APPROVE, approved=True)
    ran = _run_agent(monkeypatch, pstore, [_sms()])
    assert [a.status for a in pstore.list_pending()] == [STATUS_PENDING]
    assert ran == []

    pstore.set_permission("sms_send:x", DECISION_ALWAYS_DENY, approved=False)
    before = len(pstore.list_pending())
    _run_agent(monkeypatch, pstore, [_sms()])
    assert len(pstore.list_pending()) == before  # skipped, not queued


def test_proactive_work_off_still_auto_approves(work_off, pstore, monkeypatch):
    ran = _run_agent(monkeypatch, pstore, [_sms("trivial")])
    assert len(ran) == 1


def test_execute_pending_needs_ids_in_work_mode(work_on, pstore):
    action = _proposal(pstore)
    pstore.update_status(action.id, STATUS_APPROVED)
    rec = Recorder()
    result = ExecutePendingActionsTool(executor_fn=rec).execute()
    assert result.success is False
    assert result.content == "Work mode: name the action ids to run."
    assert rec.ran == []


def test_execute_pending_without_ids_work_off(work_off, pstore):
    action = _proposal(pstore)
    pstore.update_status(action.id, STATUS_APPROVED)
    rec = Recorder()
    assert ExecutePendingActionsTool(executor_fn=rec).execute().success
    assert rec.ran == [action.id]


def test_execute_pending_card_shows_actions(work_on, pstore):
    action = _proposal(pstore)
    ex = ToolExecutor([ExecutePendingActionsTool()])
    result = ex.execute(
        ToolCall(
            id="1",
            name="execute_pending_actions",
            arguments=json.dumps({"action_ids": [action.id]}),
        )
    )
    item_id = result.metadata["work_approval"]
    ws = ap.work_store()
    try:
        item = ap.get(ws, item_id)
    finally:
        ws.close()
    assert "sms_send" in item.description
    assert "Text the team" in item.description


def test_typed_parser_is_inert_in_work_mode(work_on, pstore):
    action = _proposal(pstore)
    assert parse_approval_response("yes all", pstore) == []
    assert parse_approval_response(f"{action.id} yes", pstore) == []
    assert pstore.get_action(action.id).status == STATUS_PENDING


def test_typed_parser_work_off_unchanged(work_off, pstore):
    action = _proposal(pstore)
    assert len(parse_approval_response("yes all", pstore)) == 1
    assert pstore.get_action(action.id).status == STATUS_APPROVED


def test_record_decision_is_gated(work_on, pstore):
    action = _proposal(pstore)
    ex = ToolExecutor([RecordDecisionTool()])
    result = ex.execute(
        ToolCall(
            id="1",
            name="record_decision",
            arguments=json.dumps({"action_id": action.id, "approved": True}),
        )
    )
    assert result.success is False
    assert result.metadata["work_approval"].startswith("w-")
    assert pstore.get_action(action.id).status == STATUS_PENDING
