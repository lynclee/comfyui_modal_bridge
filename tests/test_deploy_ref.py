"""scripts/deploy_ref.py:把指定提交部署到 Modal(回退也走它)。

git、节点对账、清单读写都真跑(在临时仓库里),只替换三处出网的地方:modal 命令、/health、Volume 列表。
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import health_client  # noqa: E402
import local_nodes  # noqa: E402
import modal_volume  # noqa: E402
import node_sync  # noqa: E402

_spec = importlib.util.spec_from_file_location("deploy_ref", ROOT / "scripts" / "deploy_ref.py")
dr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dr)

REAL_RUN = subprocess.run
CFG = {"modal_app_name": "prod", "modal_endpoint_base": "https://ws--prod", "modal_volume_name": "vol", "comfyui_tag": "v9",
       "modal_token_id": "ak-cfg", "modal_token_secret": "as-cfg"}
IMAGE = 'MODAL_BRIDGE_COMFYUI_TAG _custom_nodes_data _local_nodes_data extra_model_paths.yaml\n'
YAML = "comfyui-bridge:\n    base_path: /comfy-volume/\n    unet_gguf: models/unet_gguf/\n"
NODES, REQS, PATHS = dr.STATE_FILES


def node(name, commit="a" * 40):
    return {"name": name, "url": f"https://github.com/x/{name}", "commit": commit}


def _git(repo, *args):
    return REAL_RUN(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                    check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """提交:0.0(不认 tag 和清单)、0.1、0.2 都已推送,0.3 没推送。每条测试拷一份用。"""
    r = tmp_path_factory.mktemp("template") / "plugin"
    (r / "modal_app").mkdir(parents=True)
    _git(r, "init", "-q", "-b", "main")
    shas = {}
    for v in ("0.0", "0.1", "0.2", "0.3"):
        (r / "pyproject.toml").write_text(f'[project]\nversion = "{v}"\n', encoding="utf-8")
        (r / "modal_app" / "modal_app.py").write_text(f"V = '{v}'\n", encoding="utf-8")
        (r / "modal_app" / "modal_image.py").write_text("v0.22.0" if v == "0.0" else IMAGE, encoding="utf-8")
        _git(r, "add", "pyproject.toml", "modal_app")
        _git(r, "commit", "-q", "-m", v)
        shas[v] = _git(r, "rev-parse", "HEAD")
        if v == "0.2":
            _git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    return r, shas


@pytest.fixture
def st(monkeypatch, tmp_path, template):
    """calls 按顺序记下碰了哪些云端操作。"""
    r, shas = shutil.copytree(template[0], tmp_path / "plugin"), template[1]
    monkeypatch.setattr(node_sync, "DATA_FILE", r / "modal_app" / NODES)
    monkeypatch.setattr(node_sync, "LOCAL_REQS_FILE", r / "modal_app" / REQS)
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: {})   # 本机没装这些节点
    node_sync.write_baked_nodes([node("A")])
    node_sync.write_local_node_reqs(["old-req"])
    (r / "modal_app" / PATHS).write_text(YAML, encoding="utf-8")
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(CFG), encoding="utf-8")

    s = types.SimpleNamespace(root=r, ancient=shas["0.0"], old=shas["0.1"], unpushed=shas["0.3"], cfg_file=cfg_file, calls=[],
                              tokens={}, deployed=None, recorded=None, rc=0, history=None,
                              apps=[{"description": "prod", "state": "deployed", "tasks": "0"}, {"description": "other", "state": "deployed", "tasks": 5}],
                              health={"app": "prod", "volume": "vol", "custom_nodes": ["A"], "custom_nodes_manifest": [node("A")]},
                              volume={"mine": ["cloud-req"]})

    def run(cmd, **kw):
        if cmd[0] != sys.executable:
            return REAL_RUN(cmd, **kw)
        what = cmd[3] if cmd[3] == "deploy" else cmd[4]
        s.calls.append(what)
        if what == "deploy":
            d = Path(kw["cwd"])
            s.deployed = types.SimpleNamespace(tag=cmd[5], env=kw["env"], files={f.name: f.read_text(encoding="utf-8") for f in d.iterdir()})
            return types.SimpleNamespace(returncode=s.rc)
        s.tokens[what] = os.environ.get("MODAL_TOKEN_ID")
        history = s.history if s.history is not None else json.dumps([{"version": "v2", "tag": s.deployed and s.deployed.tag}])
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(s.apps) if what == "list" else history, stderr="")

    def cloud(name, value):
        def f(*a, **k):
            s.calls.append(name)
            v = value()
            if isinstance(v, Exception):
                raise v
            return v
        return f

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "modal", types.SimpleNamespace(__version__=dr.MODAL_SDK))
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-shell")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-shell")
    monkeypatch.setattr(dr, "ROOT", r)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(config, "_config_path", lambda: cfg_file)
    monkeypatch.setattr(health_client, "fetch", cloud("health", lambda: s.health))
    monkeypatch.setattr(local_nodes, "list_volume_local_nodes", cloud("volume", lambda: s.volume if isinstance(s.volume, Exception) else sorted(s.volume)))
    monkeypatch.setattr(local_nodes, "volume_local_node_requirements", lambda cfg, folders, strict=False: s.volume)
    monkeypatch.setattr(modal_volume, "record_deployed_reqs", lambda cfg, reqs: setattr(s, "recorded", list(reqs)))
    return s


def refused(st, why, *argv, ref=None):
    """main() 必须带着 why 停下,而且没有部署。"""
    st.calls.clear()
    with pytest.raises(SystemExit, match=why):
        dr.main([ref or st.old, *argv])
    assert "deploy" not in st.calls


def test_state_files_match_gitignore():
    ignored = {line.split("/", 1)[1] for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
               if line.startswith("modal_app/")}
    assert ignored == set(dr.STATE_FILES), "多了一种不进 git 的部署状态,回退脚本也要带上它"


def test_this_repo_is_deployable_by_the_script():
    """真实的 modal_image.py 要通过「认不认 tag 和清单」那道检查,别改个名字就把自己拦了。"""
    image = (ROOT / "modal_app" / "modal_image.py").read_text(encoding="utf-8")
    assert all(x in image for x in IMAGE.split())


def test_production_rollback_ships_old_code_with_current_state(st):
    st.health["custom_nodes"].append("B")                 # 云端独有的节点要并回来
    st.health["custom_nodes_manifest"].append(node("B"))
    dr.main([st.old])
    # 空闲检查必须排在 /health(会自己起一个容器)之前
    assert st.calls[0] == "list" and st.calls[-2:] == ["deploy", "history"] and {"health", "volume"} <= set(st.calls)
    files, env = st.deployed.files, st.deployed.env
    assert files["modal_app.py"] == "V = '0.1'\n" and files[PATHS] == YAML
    assert [n["name"] for n in dr._list_literal(files[NODES], "CUSTOM_NODES")] == ["A", "B"]
    assert dr._list_literal(files[REQS], "LOCAL_NODE_REQS") == ["cloud-req"] == st.recorded
    assert (env["MODAL_BRIDGE_APP_NAME"], env["MODAL_BRIDGE_SECRET"], env["MODAL_BRIDGE_VERSION"], env["MODAL_BRIDGE_COMFYUI_TAG"]) \
        == ("prod", "prod-secrets", "0.1", "v9")
    assert st.deployed.tag == f"0.1-{st.old[:7]}"
    assert st.tokens == {"list": "ak-cfg", "history": "ak-cfg"} and env["MODAL_TOKEN_ID"] == "ak-cfg", "每一步都要用插件 config 里的账号"


def test_unsuitable_commit_is_refused(st):
    refused(st, "还没推送", ref=st.unpushed)
    refused(st, "失败", ref="nope")
    refused(st, "太早了", ref=st.ancient)
    _git(st.root, "update-ref", "refs/remotes/fork/x", st.unpushed)   # 别的远端有也不算
    refused(st, "还没推送", ref=st.unpushed)
    assert st.calls == []


@pytest.mark.parametrize("f, content", [
    *((f, None) for f in dr.STATE_FILES),
    (NODES, "CUSTOM_NODES = ["), (NODES, "X = 1"), (NODES, "CUSTOM_NODES = {}"), (NODES, "CUSTOM_NODES = [{'name': 'A'}]"),
    (REQS, "LOCAL_NODE_REQS = None"), (REQS, "LOCAL_NODE_REQS = [1]"), (PATHS, "{}"), (PATHS, "comfyui-bridge:\n    base_path: /comfy-volume/\n"),
])
def test_missing_or_broken_state_stops_before_touching_the_cloud(st, f, content):
    path = st.root / "modal_app" / f
    path.unlink() if content is None else path.write_text(content, encoding="utf-8")
    refused(st, f, "--force", "--use-local-state")
    assert st.calls == [] and path.exists() == (content is not None)


def test_state_is_read_once_so_concurrent_edits_cannot_slip_in(st, monkeypatch):
    real = dr.stage

    def racing(*a):
        node_sync.write_local_node_reqs(["someone-else"])
        return real(*a)
    monkeypatch.setattr(dr, "stage", racing)
    dr.main([st.old])
    assert dr._list_literal(st.deployed.files[REQS], "LOCAL_NODE_REQS") == ["cloud-req"] == st.recorded


@pytest.mark.parametrize("base", [config.DEFAULT_CONFIG["modal_endpoint_base"], "", "http://ws--prod", "https://ws--other", "https://evil.test/ws--prod"])
def test_endpoint_that_is_not_production_never_gets_the_key(st, base):
    st.cfg_file.write_text(json.dumps({**CFG, "modal_endpoint_base": base}), encoding="utf-8")
    refused(st, "对不上")
    assert st.calls == []


def test_missing_or_corrupt_config_is_refused_and_not_created(st):
    st.cfg_file.write_text("{oops", encoding="utf-8")
    refused(st, "解析失败")
    st.cfg_file.unlink()
    refused(st, "没有插件 config")
    assert st.calls == [] and not st.cfg_file.exists()


def test_comfyui_tag_prefers_cli_then_pin_and_never_falls_back_silently(st):
    def tag(cfg, *argv):
        st.cfg_file.write_text(json.dumps({**CFG, **cfg}), encoding="utf-8")
        dr.main([st.old, *argv])
        return st.deployed.env["MODAL_BRIDGE_COMFYUI_TAG"]
    assert tag({"comfyui_tag_pin": " v7 "}) == "v7"
    assert tag({"comfyui_tag_pin": "v7"}, "--comfyui-tag", "v8") == "v8"
    refused(st, "版本不对", "--comfyui-tag", "v8; id")
    st.cfg_file.write_text(json.dumps({**CFG, "comfyui_tag": " "}), encoding="utf-8")
    refused(st, "--comfyui-tag")
    assert st.calls == []


def test_wrong_sdk_or_foreign_app_is_refused(st, monkeypatch):
    for name in ("", "other", "prod-", "prod-X", "prodx"):
        refused(st, "要以 prod- 开头", "--app", name)
    monkeypatch.setitem(sys.modules, "modal", types.SimpleNamespace(__version__="0"))
    refused(st, "Modal SDK")
    assert st.calls == []


def _app(**kw):
    return {"description": "prod", "state": "deployed", "tasks": 0, **kw}


@pytest.mark.parametrize("apps, why", [
    ([], "有 0 个"), ([_app(state="stopped")], "有 0 个"), ([_app(), _app(tasks=8)], "有 2 个"),
    ([_app(tasks=None)], "确认不了"), ([_app(tasks="")], "确认不了"), ([_app(tasks="?")], "确认不了"),
    ([{"description": "prod", "state": "deployed"}], "确认不了"), ("oops", "确认不了"),
])
def test_unverifiable_production_is_refused_even_in_an_emergency(st, apps, why):
    st.apps = apps
    refused(st, why)
    refused(st, why, "--force", "--use-local-state")
    assert st.calls == ["list"]


def test_busy_production_needs_force(st):
    st.apps = [_app(tasks="2")]
    refused(st, "2 个容器在跑")
    assert st.calls == ["list"]
    dr.main([st.old, "--force"])
    assert st.deployed


def _health(**kw):
    return lambda st: st.health.update(kw)


@pytest.mark.parametrize("breaks, why", [
    (lambda st: setattr(st, "health", health_client.HealthUnavailable("not_deployed", "404")), "404"),
    (lambda st: setattr(st, "health", health_client.HealthUnavailable("unreachable", "超时")), "超时"),
    (_health(app="prod-x"), "app=prod-x"), (_health(volume="v2"), "volume=v2"),
    (_health(custom_nodes_manifest=None), "没报全节点来源:A"), (lambda st: st.health.pop("custom_nodes"), "没有节点清单"),
    (_health(custom_nodes_manifest=[node("A", "b" * 40)]), "对不上"),
    (_health(custom_nodes=["A", "B"], custom_nodes_manifest=[node("A"), {**node("B"), "url": "/home/me/B"}]), "."),
    (lambda st: setattr(st, "volume", local_nodes.VolumeUnavailable("读不到")), "读不到"),
    (lambda st: setattr(st, "volume", {}), "一条私有依赖都没有"),
])
def test_anything_unreconciled_stops_but_local_state_still_allows_rollback(st, breaks, why):
    breaks(st)
    refused(st, f"(?s){why}.*--use-local-state")
    assert dr._list_literal((st.root / "modal_app" / REQS).read_text(encoding="utf-8"), "LOCAL_NODE_REQS") == ["old-req"], "停下时不该动私有依赖"
    node_sync.write_baked_nodes([node("A")])
    st.calls.clear()
    dr.main([st.old, "--use-local-state"])
    assert st.calls == ["list", "deploy", "history"] and st.recorded == ["old-req"]


def test_check_prepares_everything_but_never_deploys(st, monkeypatch):
    staged, real = [], dr.stage
    monkeypatch.setattr(dr, "stage", lambda sha, *a: staged.append(sha) or real(sha, *a))
    dr.main([st.old, "--check"])
    assert st.deployed is None and st.recorded is None and staged == [st.old]


def test_test_app_borrows_production_secret_and_leaves_its_records_alone(st):
    st.apps = [_app(tasks=3)]   # 生产忙不影响部署测试 app
    dr.main([st.old, "--app", "prod-x"])
    assert (st.deployed.env["MODAL_BRIDGE_APP_NAME"], st.deployed.env["MODAL_BRIDGE_SECRET"]) == ("prod-x", "prod-secrets")
    assert "list" not in st.calls and st.recorded is None


@pytest.mark.parametrize("history", ["[]", "not json", "{}", "[1]", '[{"version": "v9", "tag": "0.9-other"}]', '[{"version": "v9"}]'])
def test_success_is_only_claimed_when_history_shows_this_deploy(st, history, capsys):
    st.history = history
    with pytest.raises(SystemExit, match="确认不了线上"):
        dr.main([st.old])
    assert "部署完成" not in capsys.readouterr().out and st.recorded is None


def test_failed_deploy_shows_what_is_live(st, capsys):
    st.rc, st.history = 1, '[{"version": "v1", "tag": "before"}]'
    with pytest.raises(SystemExit, match="报错"):
        dr.main([st.old])
    assert "before" in capsys.readouterr().out and st.recorded is None


def test_uncommitted_changes_are_called_out(st, capsys):
    dr.main([st.old])
    assert "没提交的改动" not in capsys.readouterr().out
    (st.root / "modal_app" / "modal_app.py").write_text("dirty", encoding="utf-8")
    dr.main([st.old])
    assert "没提交的改动" in capsys.readouterr().out and st.deployed.files["modal_app.py"] == "V = '0.1'\n"
