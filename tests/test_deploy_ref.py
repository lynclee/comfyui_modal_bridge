"""scripts/deploy_ref.py:把指定提交部署到 Modal(回退也走它)。全部用替身,不碰真的云端。"""
import importlib.util
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import local_nodes  # noqa: E402
import modal_volume  # noqa: E402
import node_sync  # noqa: E402

_spec = importlib.util.spec_from_file_location("deploy_ref", ROOT / "scripts" / "deploy_ref.py")
dr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dr)


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """两个已推送的提交(0.1 / 0.2)加一个没推送的,工作区里放着当前的部署状态文件。"""
    r = tmp_path / "plugin"
    (r / "modal_app").mkdir(parents=True)
    _git(r, "init", "-q", "-b", "main")
    shas = []
    for v in ("0.1", "0.2", "0.3"):
        (r / "pyproject.toml").write_text(f'[project]\nversion = "{v}"\n', encoding="utf-8")
        (r / "modal_app" / "modal_app.py").write_text(f"V = '{v}'\n", encoding="utf-8")
        _git(r, "add", "pyproject.toml", "modal_app/modal_app.py")
        _git(r, "commit", "-q", "-m", v)
        shas.append(_git(r, "rev-parse", "HEAD"))
        if v == "0.2":
            _git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    for f in dr.STATE_FILES:
        (r / "modal_app" / f).write_text(f"current {f}", encoding="utf-8")
    return r, shas


def test_state_files_match_gitignore():
    ignored = {line.split("/", 1)[1] for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
               if line.startswith("modal_app/")}
    assert ignored == set(dr.STATE_FILES), "多了一种不进 git 的部署状态,回退脚本也要带上它"


def test_old_code_goes_out_with_the_current_state_files(repo, tmp_path):
    r, shas = repo
    sha, version = dr.resolve(shas[0], root=r)
    out = tmp_path / "out"
    out.mkdir()
    app_dir = dr.stage(sha, out, root=r)
    assert version == "0.1"
    assert (app_dir / "modal_app.py").read_text(encoding="utf-8") == "V = '0.1'\n"
    assert all((app_dir / f).read_text(encoding="utf-8") == f"current {f}" for f in dr.STATE_FILES)


def test_unpushed_or_unknown_commit_is_refused(repo):
    r, shas = repo
    with pytest.raises(SystemExit, match="还没推送"):
        dr.resolve(shas[2], root=r)
    with pytest.raises(SystemExit, match="失败"):
        dr.resolve("nope", root=r)


@pytest.mark.parametrize("gone", dr.STATE_FILES)
def test_missing_state_file_stops_instead_of_shipping_a_default(repo, tmp_path, gone):
    r, shas = repo
    (r / "modal_app" / gone).unlink()
    with pytest.raises(SystemExit, match=gone):
        dr.stage(shas[0], tmp_path, root=r)


@pytest.fixture
def cloud(monkeypatch, tmp_path):
    """记录 main() 按什么顺序碰了云端。tasks = 生产在跑的容器数,rc = modal deploy 的退出码。"""
    st = types.SimpleNamespace(calls=[], tasks=0, rc=0, env=None, cmd=None)
    monkeypatch.setitem(sys.modules, "modal", types.SimpleNamespace(__version__=dr.MODAL_SDK))
    monkeypatch.setattr(dr, "resolve", lambda ref: ("a" * 40, "0.1"))
    monkeypatch.setattr(dr, "stage", lambda sha, td: tmp_path)
    monkeypatch.setattr(config, "load_config", lambda: {"modal_app_name": "prod", "comfyui_tag": "v9"})

    def note(name, ret=None):
        return lambda *a, **k: (st.calls.append(name), ret)[1]

    def fake_json(*args):
        st.calls.append(args[1])
        return [{"description": "prod", "state": "deployed", "tasks": st.tasks}] if args[1] == "list" else [{"version": "v2"}]

    def fake_run(cmd, **kw):
        st.calls.append("deploy")
        st.cmd, st.env = cmd, kw["env"]
        return types.SimpleNamespace(returncode=st.rc, stdout="", stderr="boom")

    monkeypatch.setattr(dr, "modal_json", fake_json)
    monkeypatch.setattr(dr, "subprocess", types.SimpleNamespace(run=fake_run))
    monkeypatch.setattr(node_sync, "ensure_baked_file", note("ensure"))
    monkeypatch.setattr(node_sync, "reconcile_baked_with_cloud", note("reconcile", node_sync.Reconciled([], [])))
    monkeypatch.setattr(node_sync, "read_local_node_reqs", lambda: [])
    monkeypatch.setattr(node_sync, "write_local_node_reqs", note("write_reqs"))
    monkeypatch.setattr(local_nodes, "volume_node_requirements", note("volume_reqs", ["x"]))
    monkeypatch.setattr(modal_volume, "record_deployed_reqs", note("record"))
    return st


def test_production_deploy_checks_idle_before_touching_health(cloud):
    dr.main(["old"])
    assert cloud.calls == ["list", "ensure", "reconcile", "volume_reqs", "write_reqs", "deploy", "record", "history"]
    assert (cloud.env["MODAL_BRIDGE_APP_NAME"], cloud.env["MODAL_BRIDGE_VERSION"], cloud.env["MODAL_BRIDGE_COMFYUI_TAG"]) == ("prod", "0.1", "v9")
    assert "0.1-aaaaaaa" in cloud.cmd


def test_busy_production_blocks_unless_forced(cloud):
    cloud.tasks = 1
    with pytest.raises(SystemExit, match="--force"):
        dr.main(["old"])
    assert cloud.calls == ["list"]
    dr.main(["old", "--force"])
    assert "deploy" in cloud.calls


def test_check_never_deploys(cloud):
    dr.main(["old", "--check"])
    assert "deploy" not in cloud.calls and "record" not in cloud.calls


def test_test_app_borrows_production_secret_and_leaves_its_records_alone(cloud):
    cloud.tasks = 1   # 生产忙不影响部署测试 app
    dr.main(["old", "--app", "prod-x", "--comfyui-tag", "v8"])
    assert (cloud.env["MODAL_BRIDGE_APP_NAME"], cloud.env["MODAL_BRIDGE_SECRET"], cloud.env["MODAL_BRIDGE_COMFYUI_TAG"]) == ("prod-x", "prod-secrets", "v8")
    assert "record" not in cloud.calls


def test_failed_deploy_is_reported_and_not_recorded(cloud):
    cloud.rc = 1
    with pytest.raises(SystemExit, match="boom"):
        dr.main(["old"])
    assert "record" not in cloud.calls


def test_blocked_node_sync_stops_the_deploy(cloud, monkeypatch):
    def blocked(cfg):
        raise node_sync.DeployBlocked("会删节点")
    monkeypatch.setattr(node_sync, "reconcile_baked_with_cloud", blocked)
    with pytest.raises(SystemExit, match="会删节点"):
        dr.main(["old"])
    assert "deploy" not in cloud.calls
