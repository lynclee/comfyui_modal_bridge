"""scripts/deploy_ref.py:把指定提交部署到 Modal(回退也走它)。

git、清单读取和比对都真跑(在临时仓库里),只替换出网的几处:modal 命令、Modal 控制面查地址、/health、Volume 和 Dict。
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

import bridge_cli  # noqa: E402
import config  # noqa: E402
import health_client  # noqa: E402
import modal_volume  # noqa: E402
import node_sync  # noqa: E402

_spec = importlib.util.spec_from_file_location("deploy_ref", ROOT / "scripts" / "deploy_ref.py")
dr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dr)

REAL_RUN = subprocess.run
CFG = {"modal_app_name": "prod", "modal_endpoint_base": "https://ws--prod", "modal_volume_name": "vol", "comfyui_tag": "v9.0.0",
       "modal_token_id": "ak-cfg", "modal_token_secret": "as-cfg"}
NODES, REQS, PATHS = dr.STATE_FILES
YAML = node_sync.render_extra_model_paths_yaml([*node_sync.STANDARD_MODEL_TYPES, "unet_gguf"])


def node(name, commit="a" * 40):
    return {"name": name, "url": f"https://github.com/x/{name}", "commit": commit}


def _git(repo, *args):
    return REAL_RUN(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                    check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """提交:0.0(比 OLDEST 还早)、0.1(= OLDEST)、0.2 都已推送,0.3 没推送。每条测试拷一份用。"""
    r = tmp_path_factory.mktemp("template") / "plugin"
    (r / "modal_app").mkdir(parents=True)
    _git(r, "init", "-q", "-b", "main")
    shas = {}
    for v in ("0.0", "0.1", "0.2", "0.3"):
        (r / "pyproject.toml").write_text(f'[project]\nversion = "{v}"\n', encoding="utf-8")
        (r / "modal_app" / "modal_app.py").write_text(f"V = '{v}'\n", encoding="utf-8")
        _git(r, "add", "pyproject.toml", "modal_app")
        _git(r, "commit", "-q", "-m", v)
        shas[v] = _git(r, "rev-parse", "HEAD")
        if v == "0.2":
            _git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    return r, shas


@pytest.fixture
def st(monkeypatch, tmp_path, template):
    """calls 按顺序记下碰了哪些云端操作;各字段就是云端的样子,测试改它来制造异常。"""
    r, shas = shutil.copytree(template[0], tmp_path / "plugin"), template[1]
    with monkeypatch.context() as m:   # 用真实的写入函数造清单,格式和线上一致
        m.setattr(node_sync, "DATA_FILE", r / "modal_app" / NODES)
        m.setattr(node_sync, "LOCAL_REQS_FILE", r / "modal_app" / REQS)
        node_sync.write_baked_nodes([node("A")])
        node_sync.write_local_node_reqs(["req"])
    (r / "modal_app" / PATHS).write_text(YAML, encoding="utf-8")
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(CFG), encoding="utf-8")

    s = types.SimpleNamespace(root=r, ancient=shas["0.0"], old=shas["0.1"], unpushed=shas["0.3"], cfg_file=cfg_file, calls=[],
                              tokens={}, deployed=None, recorded=None, rc=0, publishes=True, endpoint="https://ws--prod",
                              history=[{"version": "v1", "tag": "before"}],
                              apps=[{"description": "prod", "state": "deployed", "tasks": "0"}, {"description": "other", "state": "deployed", "tasks": "5"}],
                              health=[{"app": "prod", "volume": "vol", "custom_nodes": ["A"], "custom_nodes_manifest": [node("A")]}],
                              files={"models/unet_gguf/x.gguf": b"", "models/vae/x": b"", "models/readme.txt": b"",
                                     "_local_nodes/mine.zip": b"", "_local_nodes/mine.requirements.json": b'["req"]'},
                              meta={"deployed_local_node_reqs": ["req"]})

    def run(cmd, **kw):
        if cmd[0] != sys.executable:
            return REAL_RUN(cmd, **kw)
        what = cmd[3] if cmd[3] == "deploy" else cmd[4]
        s.calls.append(what)
        s.tokens[what] = (kw.get("env") or os.environ).get("MODAL_TOKEN_ID")
        if what == "deploy":
            d = Path(kw["cwd"])
            s.deployed = types.SimpleNamespace(tag=cmd[5], env=kw["env"], files={f.name: f.read_text(encoding="utf-8") for f in d.iterdir()})
            if s.publishes:
                s.history = [{"version": "v2", "tag": s.deployed.tag}, *s.history]
            return types.SimpleNamespace(returncode=s.rc)
        out = s.apps if what == "list" else s.history
        return types.SimpleNamespace(returncode=0, stdout=out if isinstance(out, str) else json.dumps(out), stderr="")

    def cloud(name, value):
        def f(*a, **k):
            s.calls.append(name)
            v = value()
            if isinstance(v, Exception):
                raise v
            return v
        return f

    class Volume:
        """files 是整个 Volume:{路径: 内容},Exception 表示读不到。local_nodes 的读取逻辑都真跑。"""
        def __init__(self, create):
            s.calls.append("volume+create" if create else "volume")

        def reload(self):
            pass

        def listdir(self, path, recursive=False):
            if isinstance(s.files, Exception):
                raise s.files
            below = {p[len(path) + 1:].split("/")[0]: "/" in p[len(path) + 1:] for p in s.files if p.startswith(path + "/")}
            if not below:
                raise FileNotFoundError(path)
            return [types.SimpleNamespace(path=f"{path}/{n}", type="dir" if d else "file") for n, d in below.items()]

        def read_file_into_fileobj(self, path, buf):
            if path not in s.files:
                raise FileNotFoundError(path)
            buf.write(s.files[path])

    fake_modal = types.SimpleNamespace(
        __version__=dr.MODAL_SDK, volume=types.SimpleNamespace(FileEntryType=types.SimpleNamespace(DIRECTORY="dir")),
        Volume=types.SimpleNamespace(from_name=lambda name, create_if_missing=False: Volume(create_if_missing)),
        Dict=types.SimpleNamespace(from_name=lambda name, create_if_missing=False: s.meta))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "modal", fake_modal)
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-shell")
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "as-shell")
    monkeypatch.setattr(dr, "ROOT", r)
    monkeypatch.setattr(dr, "OLDEST", shas["0.1"])
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(config, "_config_path", lambda: cfg_file)
    monkeypatch.setattr(bridge_cli, "_lookup_deployed_endpoint", cloud("endpoint", lambda: s.endpoint))
    monkeypatch.setattr(health_client, "fetch", cloud("health", lambda: s.health.pop(0)))   # 只给一份:多读一次就出错
    monkeypatch.setattr(modal_volume, "record_deployed_reqs", lambda cfg, reqs: setattr(s, "recorded", list(reqs)))
    return s


def snapshot(st):
    return {f: (st.root / "modal_app" / f).read_bytes() for f in dr.STATE_FILES if (st.root / "modal_app" / f).exists()}


def refused(st, why, *argv, ref=None):
    """main() 必须带着 why 停下,没有部署,也没动本机文件。"""
    st.calls.clear()
    before = snapshot(st)
    with pytest.raises(SystemExit, match=why):
        dr.main([ref or st.old, *argv])
    assert "deploy" not in st.calls and snapshot(st) == before


def test_state_files_match_gitignore():
    ignored = {line.split("/", 1)[1] for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
               if line.startswith("modal_app/")}
    assert ignored == set(dr.STATE_FILES), "多了一种不进 git 的部署状态,回退脚本也要带上它"


def test_production_rollback_ships_old_code_with_current_state(st):
    before = snapshot(st)
    dr.main([st.old])
    # 数容器必须排在 /health(会自己起一个容器)之前;发 key 之前先向控制面核对地址
    assert [c for c in st.calls if c != "volume+create"] == ["list", "endpoint", "health", "volume", "deploy", "history"]
    assert st.calls.index("volume") < st.calls.index("volume+create"), "先确认 Volume 存在,再用会顺手新建的那个入口"
    assert st.deployed.files == {"modal_app.py": "V = '0.1'\n", **{f: b.decode() for f, b in before.items()}}
    env = st.deployed.env
    assert (env["MODAL_BRIDGE_APP_NAME"], env["MODAL_BRIDGE_SECRET"], env["MODAL_BRIDGE_VERSION"], env["MODAL_BRIDGE_COMFYUI_TAG"]) \
        == ("prod", "prod-secrets", "0.1", "v9.0.0")
    assert st.tokens == dict.fromkeys(("list", "deploy", "history"), "ak-cfg"), "每一步都要用插件 config 里的账号"
    assert st.recorded == ["req"] and snapshot(st) == before


def test_unsuitable_commit_is_refused(st):
    refused(st, "还没推送", ref=st.unpushed)
    refused(st, "失败", ref="nope")
    refused(st, "太早了", ref=st.ancient)
    _git(st.root, "update-ref", "refs/remotes/fork/x", st.unpushed)   # 别的远端有也不算
    refused(st, "还没推送", ref=st.unpushed)
    assert st.calls == []


@pytest.mark.parametrize("f, content", [
    *((f, None) for f in dr.STATE_FILES),
    (NODES, "CUSTOM_NODES = ["), (NODES, "X = []"), (NODES, "CUSTOM_NODES = {}"), (NODES, "CUSTOM_NODES = [{'name': 'A'}]"),
    (NODES, f"CUSTOM_NODES = [{node('A')}]\nCUSTOM_NODES = []"), (NODES, f"CUSTOM_NODES = [{node(' ')}]"),
    (NODES, f"CUSTOM_NODES = [{node('A')}, {node('A')}]"),
    (REQS, "LOCAL_NODE_REQS = None"), (REQS, "LOCAL_NODE_REQS = [1]"), (REQS, "LOCAL_NODE_REQS = [' ']"),
    (PATHS, "{}"), (PATHS, YAML + "    broken: ["), (PATHS, YAML.replace("    base_path", "    # base_path")),
    (PATHS, YAML.replace("models/vae/", "models/unet/")), (PATHS, node_sync.render_extra_model_paths_yaml(["vae"])),
    *((PATHS, node_sync.render_extra_model_paths_yaml([*node_sync.STANDARD_MODEL_TYPES, t])) for t in ("base_path", "custom_nodes", "configs", "vae", "[broken")),
])
def test_missing_or_broken_state_stops_before_touching_the_cloud(st, f, content):
    path = st.root / "modal_app" / f
    path.unlink() if content is None else path.write_text(content, encoding="utf-8")
    refused(st, f, "--force", "--use-local-state")
    assert st.calls == []


def test_only_the_snapshot_read_at_the_start_is_shipped(st, monkeypatch):
    """比对途中别的进程改了文件:发出去的仍是核对过的那一份。"""
    before, real = snapshot(st), health_client.fetch

    def racing(*a, **k):
        for f in dr.STATE_FILES:
            (st.root / "modal_app" / f).write_text("changed", encoding="utf-8")
        return real(*a, **k)
    monkeypatch.setattr(health_client, "fetch", racing)
    dr.main([st.old])
    assert {f: st.deployed.files[f].encode() for f in dr.STATE_FILES} == before and st.recorded == ["req"]


def test_missing_or_corrupt_config_is_refused_and_not_created(st):
    st.cfg_file.write_text("{oops", encoding="utf-8")
    refused(st, "解析失败")
    for name in ("", "evil.test/x", "Prod"):
        st.cfg_file.write_text(json.dumps({**CFG, "modal_app_name": name}), encoding="utf-8")
        refused(st, "modal_app_name")
    st.cfg_file.write_text(json.dumps({k: v for k, v in CFG.items() if k != "modal_volume_name"}), encoding="utf-8")
    refused(st, "modal_volume_name", "--force", "--use-local-state")
    st.cfg_file.unlink()
    refused(st, "没有插件 config")
    assert st.calls == [] and not st.cfg_file.exists()


def test_comfyui_tag_prefers_cli_then_pin_and_never_falls_back_silently(st):
    def tag(cfg, *argv):
        st.cfg_file.write_text(json.dumps({**CFG, **cfg}), encoding="utf-8")
        dr.main([st.old, "--use-local-state", *argv])
        return st.deployed.env["MODAL_BRIDGE_COMFYUI_TAG"]
    assert tag({"comfyui_tag_pin": " v7.0.0 "}) == "v7.0.0"
    assert tag({"comfyui_tag_pin": "v7.0.0"}, "--comfyui-tag", "v8.0.0") == "v8.0.0"
    for bad in ("v8.0.0; id", "master", "..."):
        refused(st, "版本不对", "--comfyui-tag", bad)
    st.cfg_file.write_text(json.dumps({**CFG, "comfyui_tag": " "}), encoding="utf-8")
    refused(st, "--comfyui-tag")
    assert st.calls == []


def test_wrong_sdk_or_foreign_app_is_refused(st, monkeypatch):
    for name in ("", "other", "prod-", "prod-X", "prodx"):
        refused(st, "要以 prod- 开头", "--app", name)
    monkeypatch.setattr(sys.modules["modal"], "__version__", "0")
    refused(st, "Modal SDK")
    assert st.calls == []


def _app(**kw):
    return {"description": "prod", "state": "deployed", "tasks": "0", **kw}


@pytest.mark.parametrize("breaks", [
    *({"apps": a} for a in ([], [_app(state="stopped")], [_app(), _app(tasks="8")], [_app(tasks=None)], [_app(tasks="")], [_app(tasks=False)],
                            [_app(tasks=0.9)], [{"description": "prod", "state": "deployed"}], "oops")),
    *({"endpoint": e} for e in ("", "https://ws-dev--prod", "https://other--prod", bridge_cli.EndpointLookupFailed("没登录"))),
])
def test_unverifiable_production_is_refused_before_any_key_is_sent(st, breaks):
    vars(st).update(breaks)
    for argv in ([], ["--app", "prod-x"], ["--force", "--use-local-state"]):
        refused(st, "生产 app|已部署的 prod", *argv)
        assert set(st.calls) <= {"list", "endpoint"}


def test_busy_production_needs_force(st):
    st.apps = [_app(tasks="2")]
    refused(st, "2 个容器在跑")
    assert "health" not in st.calls
    dr.main([st.old, "--force"])
    assert st.deployed


def test_reused_test_app_must_be_idle_too(st):
    st.apps = [_app(tasks="3"), _app(description="prod-x", tasks="4")]
    refused(st, "prod-x 有 4 个容器在跑", "--app", "prod-x")


@pytest.mark.parametrize("health, why", [
    (health_client.HealthUnavailable("not_deployed", "404"), "404"),
    ({"custom_nodes_manifest": None}, "没有报全"), ({"custom_nodes_manifest": [None]}, "没有报全"), ({"custom_nodes": None}, "没有报全"),
    ({"custom_nodes_manifest": [node("A", "b" * 40)]}, "不一样:A"),                                          # 版本不同
    ({"custom_nodes": ["A", "B"], "custom_nodes_manifest": [node("A"), node("B")]}, "不一样:B"),             # 云端多一个
    ({"custom_nodes": ["A", "B"]}, "不一样:B"),                                                              # 装着但没报来源
    ({"custom_nodes": [], "custom_nodes_manifest": []}, "不一样:A"),                                         # 云端少一个
    ({"custom_nodes": []}, "不一样:A"),                                                                      # 清单里有、实际没装上
])
def test_nodes_that_differ_from_production_stop_but_local_state_still_allows_rollback(st, health, why):
    st.health = [health if isinstance(health, Exception) else {**st.health[0], **health}]
    refused(st, f"(?s){why}.*--use-local-state")
    dr.main([st.old, "--use-local-state"])   # 不重置:上一次停下不能留下半份改动
    assert st.calls[-4:] == ["list", "endpoint", "deploy", "history"] and st.recorded == ["req"]


MANIFEST = "_local_nodes/mine.requirements.json"


@pytest.mark.parametrize("files, meta, why", [
    (OSError("超时"), {}, "超时"),
    ({MANIFEST: None}, {}, "没有可用的依赖清单.*mine"), ({MANIFEST: b"{oops"}, {}, "没有可用的依赖清单.*mine"), ({MANIFEST: b"[1]"}, {}, "没有可用的依赖清单.*mine"),
    ({MANIFEST: b"[]"}, {}, "Volume 上的私有节点包不一样"), ({MANIFEST: b'["req", "new"]'}, {}, "Volume 上的私有节点包不一样"),
    ({"_local_nodes/two.zip": b"", "_local_nodes/two.requirements.json": b'["b"]'}, {}, "Volume 上的私有节点包不一样"),
    ({}, {"deployed_local_node_reqs": ["old"]}, "上次部署登记的不一样"), ({}, {"deployed_local_node_reqs": None}, "没有记录"),
    ({"models/new_type/x": b""}, {}, "不在映射里.*new_type"),
])
def test_volume_that_differs_from_the_local_lists_stops(st, files, meta, why):
    """私有依赖要和 Volume、上次部署登记的都一样;清单缺了或坏了不能拿本机那份顶替。"""
    st.meta.update(meta)
    st.files = files if isinstance(files, Exception) else {k: v for k, v in {**st.files, **files}.items() if v is not None}
    refused(st, f"(?s){why}.*--use-local-state")


def test_requirement_order_matters_because_the_gui_fingerprint_does(st):
    (st.root / "modal_app" / REQS).write_text('LOCAL_NODE_REQS = ["b", "a"]\n', encoding="utf-8")
    st.files[MANIFEST], st.meta["deployed_local_node_reqs"] = b'["a", "b"]', ["b", "a"]
    refused(st, "Volume 上的私有节点包不一样")


def test_baseline_mapping_that_would_hide_models_stops(st):
    """2026-12-22 手工回退那次:映射退回标准目录,云端看不到自定义目录里的模型。"""
    (st.root / "modal_app" / PATHS).write_text(node_sync.render_extra_model_paths_yaml(node_sync.STANDARD_MODEL_TYPES), encoding="utf-8")
    refused(st, "不在映射里.*unet_gguf")


@pytest.mark.parametrize("wrong", [{"app": "prod-x"}, {"volume": "v2"}, {"volume": "v2", "custom_nodes_manifest": None}])
def test_wrong_target_is_not_offered_the_local_state_way_out(st, wrong):
    st.health[0].update(wrong)
    with pytest.raises(SystemExit) as e:
        dr.main([st.old])
    assert "不一致" in str(e.value) and "--use-local-state" not in str(e.value)
    assert st.calls == ["list", "endpoint", "health"], "Volume 名字没核对过就不能查:SDK 会顺手建一个"


def test_check_prepares_everything_but_never_deploys(st, monkeypatch):
    staged, real = [], dr.stage
    monkeypatch.setattr(dr, "stage", lambda sha, *a: staged.append(sha) or real(sha, *a))
    before = snapshot(st)
    dr.main([st.old, "--check"])
    assert st.deployed is None and st.recorded is None and staged == [st.old] and snapshot(st) == before


def test_test_app_borrows_production_secret_and_leaves_its_records_alone(st):
    st.apps = [_app(tasks="3")]   # 生产忙不影响部署测试 app
    dr.main([st.old, "--app", "prod-x"])
    assert (st.deployed.env["MODAL_BRIDGE_APP_NAME"], st.deployed.env["MODAL_BRIDGE_SECRET"]) == ("prod-x", "prod-secrets")
    assert st.recorded is None


@pytest.mark.parametrize("rc, history", [(0, None), (1, None), (0, []), (0, "not json"), (0, {}), (0, [1]), (1, [{"version": "v9"}])])
def test_not_seeing_this_deploy_in_history_is_never_success(st, rc, history, capsys):
    """失败、被跳过、历史没刷新、查不到:都不能说部署完成,也不登记依赖。None = 历史还停在上一次。"""
    dr.main([st.old, "--use-local-state"])
    st.recorded, st.rc, st.publishes = None, rc, False       # 同一个提交再部署一次,这次没有新版本
    st.history = st.history if history is None else history
    capsys.readouterr()
    with pytest.raises(SystemExit, match=f"没看到这次的标签.*退出码 {rc}"):
        dr.main([st.old])
    assert "部署完成" not in capsys.readouterr().out and st.recorded is None


def test_error_after_publishing_is_reported_as_live(st, capsys):
    st.rc = 1
    dr.main([st.old])
    assert "已经生效" in capsys.readouterr().out and st.recorded == ["req"]


def test_tag_is_accepted_by_modal_and_unique_per_deploy(st):
    tags = []
    for _ in range(2):
        dr.main([st.old, "--use-local-state"])
        tags.append(st.deployed.tag)
    assert tags[0] != tags[1] and all(len(t) <= 50 and dr.re.fullmatch(r"[A-Za-z0-9._-]+", t) for t in tags)


def test_risky_situations_are_called_out(st, capsys):
    _git(st.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    dr.main(["HEAD", "--use-local-state"])
    out = capsys.readouterr().out
    assert "没提交的改动" not in out and "重新部署" not in out
    (st.root / "modal_app" / "modal_app.py").write_text("dirty", encoding="utf-8")
    dr.main([st.old, "--use-local-state"])
    out = capsys.readouterr().out
    assert "没提交的改动" in out and "别从 ComfyUI 界面重新部署" in out and st.deployed.files["modal_app.py"] == "V = '0.1'\n"
