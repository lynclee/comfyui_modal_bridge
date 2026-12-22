"""scripts/deploy_ref.py:把指定提交部署到 Modal(回退也走它)。

git 用临时仓库真跑,modal 命令和云端查询全是替身,不碰真的云端。
"""
import importlib.util
import json
import os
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

REAL_RUN = subprocess.run
CFG = {"modal_app_name": "prod", "modal_endpoint_base": "https://ws--prod", "comfyui_tag": "v9",
       "modal_token_id": "ak-cfg", "modal_token_secret": "as-cfg"}


def _git(repo, *args):
    return REAL_RUN(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                    check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def st(monkeypatch, tmp_path):
    """两个已推送的提交(0.1 / 0.2)加一个没推送的(0.3);calls 按顺序记下碰了哪些云端操作。"""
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
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(CFG), encoding="utf-8")

    s = types.SimpleNamespace(root=r, old=shas[0], unpushed=shas[2], cfg_file=cfg_file, calls=[], tokens={}, deployed=None,
                              apps=[{"description": "prod", "state": "deployed", "tasks": 0}],
                              rc=0, history='[{"version": "v2"}]', rec=node_sync.Reconciled([], []))

    def run(cmd, **kw):
        if cmd[0] != sys.executable:
            return REAL_RUN(cmd, **kw)
        what = cmd[3] if cmd[3] == "deploy" else cmd[4]
        s.calls.append(what)
        if what == "deploy":
            d = Path(kw["cwd"])
            s.deployed = types.SimpleNamespace(cmd=cmd, env=kw["env"], files={f.name: f.read_text(encoding="utf-8") for f in d.iterdir()})
            return types.SimpleNamespace(returncode=s.rc)
        s.tokens[what] = os.environ.get("MODAL_TOKEN_ID")
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(s.apps) if what == "list" else s.history, stderr="")

    def note(name, ret=None):
        return lambda *a, **k: (s.calls.append(name), ret)[1]

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "modal", types.SimpleNamespace(__version__=dr.MODAL_SDK))
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-shell")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-shell")
    monkeypatch.setattr(dr, "ROOT", r)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(config, "_config_path", lambda: cfg_file)
    monkeypatch.setattr(node_sync, "reconcile_baked_with_cloud", lambda cfg: (s.calls.append("reconcile"), s.rec)[1])
    monkeypatch.setattr(node_sync, "read_baked_nodes", lambda: [])
    monkeypatch.setattr(node_sync, "read_local_node_reqs", lambda: ["local"])
    monkeypatch.setattr(node_sync, "write_local_node_reqs", note("write_reqs"))
    monkeypatch.setattr(local_nodes, "volume_node_requirements", note("volume_reqs", ["cloud"]))
    monkeypatch.setattr(modal_volume, "record_deployed_reqs", lambda cfg, reqs: s.calls.append(("record", *reqs)))
    return s


def test_state_files_match_gitignore():
    ignored = {line.split("/", 1)[1] for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
               if line.startswith("modal_app/")}
    assert ignored == set(dr.STATE_FILES), "多了一种不进 git 的部署状态,回退脚本也要带上它"


def test_production_rollback_ships_old_code_with_current_state(st):
    dr.main([st.old])
    # 空闲检查必须排在 reconcile(会查 /health、自己起一个容器)之前
    assert st.calls == ["list", "reconcile", "volume_reqs", "write_reqs", "deploy", ("record", "cloud"), "history"]
    assert st.deployed.files == {"modal_app.py": "V = '0.1'\n", **{f: f"current {f}" for f in dr.STATE_FILES}}
    env = st.deployed.env
    assert (env["MODAL_BRIDGE_APP_NAME"], env["MODAL_BRIDGE_SECRET"], env["MODAL_BRIDGE_VERSION"], env["MODAL_BRIDGE_COMFYUI_TAG"]) \
        == ("prod", "prod-secrets", "0.1", "v9")
    assert f"0.1-{st.old[:7]}" in st.deployed.cmd
    assert st.tokens == {"list": "ak-cfg", "history": "ak-cfg"} and env["MODAL_TOKEN_ID"] == "ak-cfg", "每一步都要用插件 config 里的账号"


def test_unpushed_or_unknown_commit_is_refused(st):
    for ref, why in ((st.unpushed, "还没推送"), ("nope", "失败")):
        with pytest.raises(SystemExit, match=why):
            dr.main([ref])
    assert st.calls == []


@pytest.mark.parametrize("gone", dr.STATE_FILES)
def test_missing_state_file_stops_before_touching_anything(st, gone):
    (st.root / "modal_app" / gone).unlink()
    with pytest.raises(SystemExit, match=gone):
        dr.main([st.old, "--force", "--use-local-state"])
    assert st.calls == [] and not (st.root / "modal_app" / gone).exists()


def test_missing_or_never_deployed_config_is_refused_and_not_created(st):
    st.cfg_file.write_text(json.dumps({**CFG, "modal_endpoint_base": config.DEFAULT_CONFIG["modal_endpoint_base"]}), encoding="utf-8")
    with pytest.raises(SystemExit, match="还没部署过"):
        dr.main([st.old])
    st.cfg_file.write_text("{oops", encoding="utf-8")
    with pytest.raises(SystemExit, match="解析失败"):
        dr.main([st.old])
    st.cfg_file.unlink()
    with pytest.raises(SystemExit, match="没有插件 config"):
        dr.main([st.old])
    assert st.calls == [] and not st.cfg_file.exists()


def test_comfyui_tag_prefers_cli_then_pin_and_never_falls_back_silently(st):
    def tag(cfg, *argv):
        st.cfg_file.write_text(json.dumps({**CFG, **cfg}), encoding="utf-8")
        dr.main([st.old, *argv])
        return st.deployed.env["MODAL_BRIDGE_COMFYUI_TAG"]
    assert tag({"comfyui_tag_pin": " v7 "}) == "v7"
    assert tag({"comfyui_tag_pin": "v7"}, "--comfyui-tag", "v8") == "v8"
    st.calls.clear()
    with pytest.raises(SystemExit, match="--comfyui-tag"):
        tag({"comfyui_tag": " "})
    assert st.calls == []


def test_wrong_sdk_or_app_name_is_refused(st, monkeypatch):
    for name in ("", "Prod", "a b"):
        with pytest.raises(SystemExit, match="app 名不对"):
            dr.main([st.old, "--app", name])
    monkeypatch.setitem(sys.modules, "modal", types.SimpleNamespace(__version__="0"))
    with pytest.raises(SystemExit, match="Modal SDK"):
        dr.main([st.old])
    assert st.calls == []


@pytest.mark.parametrize("apps, why", [
    ([{"description": "prod", "state": "deployed", "tasks": 1}], "1 个容器在跑"),
    ([{"description": "prod", "state": "stopped", "tasks": 0}], "没有已部署的 prod"),
    ([], "没有已部署的 prod"),
])
def test_production_must_be_found_and_idle_unless_forced(st, apps, why):
    st.apps = apps
    with pytest.raises(SystemExit, match=why):
        dr.main([st.old])
    assert st.calls == ["list"]
    dr.main([st.old, "--force"])
    assert "deploy" in st.calls


def test_unreadable_app_list_stops_with_the_way_out(st):
    st.apps = [{"description": "prod", "state": "deployed", "tasks": "?"}]
    with pytest.raises(SystemExit, match="--force"):
        dr.main([st.old])
    assert st.calls == ["list"]


@pytest.mark.parametrize("rec", [node_sync.Reconciled([], [], unchecked="超时"), node_sync.Reconciled([], ["X: 版本不同"])])
def test_node_mismatch_stops_unless_local_state_is_chosen(st, rec):
    st.rec = rec
    with pytest.raises(SystemExit, match="--use-local-state"):
        dr.main([st.old])
    assert "deploy" not in st.calls


@pytest.mark.parametrize("mod, name, exc", [
    # 异常类用名字、跑的时候再取:test_core 会 reload(node_sync),收集时拿到的是旧类
    (node_sync, "reconcile_baked_with_cloud", "DeployBlocked"),
    (local_nodes, "volume_node_requirements", "VolumeUnavailable"),
])
def test_unreachable_cloud_stops_but_local_state_still_allows_rollback(st, monkeypatch, mod, name, exc):
    def boom(*a, **k):
        raise getattr(mod, exc)("云端读不到")
    monkeypatch.setattr(mod, name, boom)
    with pytest.raises(SystemExit, match="云端读不到"):
        dr.main([st.old])
    assert "deploy" not in st.calls and "write_reqs" not in st.calls
    st.calls.clear()
    dr.main([st.old, "--use-local-state"])
    assert st.calls == ["list", "deploy", ("record", "local"), "history"]


def test_check_prepares_everything_but_never_deploys(st, monkeypatch):
    staged, real = [], dr.stage
    monkeypatch.setattr(dr, "stage", lambda sha, td: staged.append(sha) or real(sha, td))
    dr.main([st.old, "--check"])
    assert st.calls == ["list", "reconcile", "volume_reqs", "write_reqs"] and staged == [st.old]


def test_test_app_borrows_production_secret_and_leaves_its_records_alone(st):
    st.apps = [{"description": "prod", "state": "deployed", "tasks": 3}]   # 生产忙不影响部署测试 app
    dr.main([st.old, "--app", "prod-x"])
    assert (st.deployed.env["MODAL_BRIDGE_APP_NAME"], st.deployed.env["MODAL_BRIDGE_SECRET"]) == ("prod-x", "prod-secrets")
    assert "list" not in st.calls and ("record", "cloud") not in st.calls


def test_failed_deploy_is_not_recorded(st):
    st.rc = 1
    with pytest.raises(SystemExit, match="失败"):
        dr.main([st.old])
    assert st.calls[-1] == "deploy"


@pytest.mark.parametrize("history", ["[]", "not json", "{}", "[1]"])
def test_history_hiccup_after_a_successful_deploy_is_not_a_failure(st, history, capsys):
    st.history = history
    dr.main([st.old])
    assert "部署完成" in capsys.readouterr().out


def test_uncommitted_changes_are_called_out(st, capsys):
    dr.main([st.old])
    assert "没提交的改动" not in capsys.readouterr().out
    (st.root / "modal_app" / "modal_app.py").write_text("dirty", encoding="utf-8")
    dr.main([st.old])
    assert "没提交的改动" in capsys.readouterr().out and st.deployed.files["modal_app.py"] == "V = '0.1'\n"
