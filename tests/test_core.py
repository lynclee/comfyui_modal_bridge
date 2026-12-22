"""
核心纯函数单测 —— 防回归(节点加/改/删规划、模型分类、下载中判定、VRAM 估算、ETA 格式)。

跑法(插件根目录):  python -m pytest tests/ -q
或不装 pytest:        python tests/test_core.py

只测不碰真实环境的纯逻辑;对依赖 ComfyUI(`import nodes`)/ 文件系统 / Modal 的点,用桩替换。
"""
import contextlib
import json
import sys
import subprocess
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))


def _stub_cloud_only_modules():
    """_comfy_ws 顶层 import requests / websocket,这两个只有云端容器装,CI 不装。

    放在文件开头统一补:以前只有 _comfy_ws() 里补空模块,直接 `import _comfy_ws` 的测试要靠别的
    测试先跑过它,换个顺序或换条跑法就缺模块(2026-12-22 之前 CI 的 pytest 步就是这么红的)。
    装了真模块就用真的。替身的 post 一被真的调用就报错,漏桩不会变成悄悄放行。"""
    def _no_network(*a, **k):
        raise AssertionError("测试漏桩:真的要发网络请求了")

    for name, attrs in (("requests", {"post": _no_network, "HTTPError": type("HTTPError", (OSError,), {})}),
                        ("websocket", {})):
        try:
            __import__(name)
        except ImportError:
            mod = types.ModuleType(name)
            mod.__dict__.update(attrs)
            sys.modules[name] = mod


_stub_cloud_only_modules()

import node_sync  # noqa: E402
import modal_volume  # noqa: E402
import model_deps  # noqa: E402
import contract  # noqa: E402
import categories  # noqa: E402
import config  # noqa: E402
import workflow_check  # noqa: E402


def code_only(text: str) -> str:
    """把 Python 注释挖成空格,**保持字符偏移不变**。

    为什么需要:源码字符串断言里,如果同一个串在注释里也出现过,**删掉真代码测试照样绿**
    —— 注释兜住了它。2026-09-02 实测:把真代码里的串改名、注释原样保留,本文件有 4 条
    测试仍然全绿(cpu_tier_when_no_model / plan_local_uploads ×2 / setuptools<81)。
    静态扫描发现不了这类:真代码在的时候,串在代码里也在注释里,两边都成立。

    偏移不变是刻意的 —— 于是可以**用原文 index 出来的位置去切挖空后的文本**:
    定位仍可用注释当锚点(改注释会响,是 fail-loud),断言只看真代码。
    """
    import io
    import tokenize

    off, acc = [], 0
    for line in text.splitlines(True):
        off.append(acc)
        acc += len(line)
    buf = list(text)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                a = off[tok.start[0] - 1] + tok.start[1]
                b = off[tok.end[0] - 1] + tok.end[1]
                for i in range(a, min(b, len(buf))):
                    if buf[i] != "\n":
                        buf[i] = " "
    except Exception:
        return text          # 剥不动就退回原文(宁可弱一点,不要假失败)
    return "".join(buf)


# ============================================================================
# node_sync.plan_node_sync — 双向同步(加/改/删)规划
# ============================================================================
def _stub_analyze(monkey_by_folder, builtin=None, unresolved=None):
    """替换 analyze_workflow,直接给定工作流解析结果(绕开 import nodes)。"""
    def fake(prompt):
        return {"builtin": builtin or [], "by_folder": monkey_by_folder,
                "unresolved": unresolved or []}
    node_sync.analyze_workflow = fake


def _stub_env(git_map, exists_set):
    """git_map: folder->{has_git,url,commit};  exists_set: 本地仍存在的 folder 集合。"""
    node_sync.folder_git_info = lambda f: {"folder": f, **git_map.get(
        f, {"has_git": False, "url": None, "commit": None})}
    node_sync.folder_exists_locally = lambda f: f in exists_set


def _restore():
    import importlib
    importlib.reload(node_sync)


def test_plan_add_missing_node():
    """工作流用到、本地有 git、baked 没有 → add。"""
    _stub_analyze({"ComfyUI-KJNodes": ["KSamplerX"]})
    _stub_env({"ComfyUI-KJNodes": {"has_git": True, "url": "https://x/kj.git", "commit": "abc123"}},
              exists_set={"ComfyUI-KJNodes"})
    try:
        p = node_sync.plan_node_sync({}, baked=[])
        assert len(p["add"]) == 1 and p["add"][0]["folder"] == "ComfyUI-KJNodes"
        assert p["update"] == [] and p["prune"] == []
        assert p["needs_deploy"] is True
        assert p["expect_baked"] == ["ComfyUI-KJNodes"]
        names = [n["name"] for n in p["new_baked"]]
        assert names == ["ComfyUI-KJNodes"]
    finally:
        _restore()


def test_plan_update_on_commit_change():
    """baked 有但本地 commit 变了 → update,new_baked 用新 commit。"""
    _stub_analyze({"rgthree-comfy": ["NodeA"]})
    _stub_env({"rgthree-comfy": {"has_git": True, "url": "https://x/rg.git", "commit": "NEW"}},
              exists_set={"rgthree-comfy"})
    try:
        p = node_sync.plan_node_sync({}, baked=[{"name": "rgthree-comfy", "url": "https://x/rg.git", "commit": "OLD"}])
        assert len(p["update"]) == 1
        assert p["update"][0]["old_commit"] == "OLD" and p["update"][0]["commit"] == "NEW"
        assert p["add"] == [] and p["prune"] == []
        assert p["new_baked"][0]["commit"] == "NEW"
        assert p["needs_deploy"] is True
        assert p["expect_baked"] == ["rgthree-comfy"]
    finally:
        _restore()


def test_plan_prune_default_keeps():
    """默认 allow_prune=False(多机并集):本地没有的列为 prune 候选,但不真删、不触发部署。"""
    _stub_analyze({})  # 工作流没用任何 custom node
    _stub_env({}, exists_set=set())  # gone-node 本地不存在了
    try:
        p = node_sync.plan_node_sync({}, baked=[{"name": "gone-node", "url": "u", "commit": "c"}])
        assert [x["name"] for x in p["prune"]] == ["gone-node"]  # 列为候选
        assert [n["name"] for n in p["new_baked"]] == ["gone-node"]  # 但仍保留
        assert p["needs_deploy"] is False  # 不因 prune 触发部署
    finally:
        _restore()


def test_plan_prune_when_allowed():
    """allow_prune=True(手动清理面板):本地没有的真从 new_baked 移除并触发部署。"""
    _stub_analyze({})
    _stub_env({}, exists_set=set())
    try:
        p = node_sync.plan_node_sync({}, baked=[{"name": "gone-node", "url": "u", "commit": "c"}],
                                     allow_prune=True)
        assert [x["name"] for x in p["prune"]] == ["gone-node"]
        assert p["new_baked"] == []
        assert p["needs_deploy"] is True
    finally:
        _restore()


def test_plan_noop_when_in_sync():
    """工作流用到的节点 baked 已有、commit 一致、本地都在 → 无需部署。"""
    _stub_analyze({"ComfyUI_essentials": ["E1"]})
    _stub_env({"ComfyUI_essentials": {"has_git": True, "url": "u", "commit": "same"}},
              exists_set={"ComfyUI_essentials"})
    try:
        p = node_sync.plan_node_sync({}, baked=[{"name": "ComfyUI_essentials", "url": "u", "commit": "same"}])
        assert p["add"] == [] and p["update"] == [] and p["prune"] == []
        assert p["needs_deploy"] is False
        assert p["ok_baked"] == 1
        assert p["expect_baked"] == ["ComfyUI_essentials"]
    finally:
        _restore()


def test_plan_no_git_goes_local_pack():
    """无 git 信息但目录在本地 → 走本地打包通道(local_pack),不算 add、不触发部署。
    (0.7.5 前这里判 missing_no_git「补不了」;现在有 Volume 打包通道,能补了。)"""
    _stub_analyze({"weird-node": ["W1"]})
    _stub_env({"weird-node": {"has_git": False, "url": None, "commit": None}},
              exists_set={"weird-node"})
    try:
        p = node_sync.plan_node_sync({}, baked=[])
        assert p["add"] == []
        assert [x["folder"] for x in p["local_pack"]] == ["weird-node"]
        assert p["missing_no_git"] == []
        assert p["needs_deploy"] is False, "本地通道是运行时挂载,不该重 build 镜像"
        assert p["needs_local_upload"] is True
    finally:
        _restore()


def test_plan_missing_no_git_only_when_not_a_dir():
    """目录都不在(单文件节点 / 解析异常)→ 才是真的补不了,进 missing_no_git。"""
    _stub_analyze({"single_file.py": ["S1"]})
    _stub_env({"single_file.py": {"has_git": False, "url": None, "commit": None}},
              exists_set=set())  # folder_exists_locally → False
    try:
        p = node_sync.plan_node_sync({}, baked=[])
        assert p["local_pack"] == []
        assert [x["folder"] for x in p["missing_no_git"]] == ["single_file.py"]
        assert p["missing_no_git"][0]["reason"] == "not_a_directory"
        assert p["needs_deploy"] is False
    finally:
        _restore()


# ============================================================================
# node_sync.write/read_baked_nodes — 往返
# ============================================================================
def test_baked_roundtrip(tmp_path=None):
    import tempfile
    d = Path(tempfile.mkdtemp())
    node_sync.DATA_FILE = d / "_custom_nodes_data.py"
    try:
        nodes = [{"name": "A", "url": "https://a.git", "commit": "111"},
                 {"name": "B", "url": "https://b.git", "commit": ""}]
        node_sync.write_baked_nodes(nodes)
        back = node_sync.read_baked_nodes()
        assert back == nodes
    finally:
        _restore()


def test_ensure_baked_file_creates_when_absent():
    """_custom_nodes_data.py 是 gitignore 的本地状态:缺失时 ensure 写空清单(供部署/打包用)。"""
    import tempfile
    d = Path(tempfile.mkdtemp())
    node_sync.DATA_FILE = d / "_custom_nodes_data.py"
    try:
        assert not node_sync.DATA_FILE.exists()
        node_sync.ensure_baked_file()
        assert node_sync.DATA_FILE.exists()
        assert node_sync.read_baked_nodes() == []  # 空清单且可被正常解析
    finally:
        _restore()


def test_ensure_baked_file_keeps_existing():
    """已存在则不覆盖(不能把同步好的清单清空)。"""
    import tempfile
    d = Path(tempfile.mkdtemp())
    node_sync.DATA_FILE = d / "_custom_nodes_data.py"
    try:
        nodes = [{"name": "X", "url": "https://x.git", "commit": "c"}]
        node_sync.write_baked_nodes(nodes)
        node_sync.ensure_baked_file()
        assert node_sync.read_baked_nodes() == nodes
    finally:
        _restore()


# ============================================================================
# node_sync.folder_git_info — .git 主路径 + pyproject 兜底(CNR / 压缩包装的节点)
# ============================================================================
def test_pyproject_repo_url_extracts_github():
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "pyproject.toml").write_text(
        '[project]\nname = "ComfyUI-GGUF"\n\n[project.urls]\n'
        'Repository = "https://github.com/city96/ComfyUI-GGUF"\n', encoding="utf-8")
    assert node_sync._pyproject_repo_url(d) == "https://github.com/city96/ComfyUI-GGUF"


def test_pyproject_repo_url_sanitizes_subpath():
    """Homepage 指向 /tree/main#readme 之类 → 截回 owner/repo 这一层。"""
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "pyproject.toml").write_text(
        '[project.urls]\nHomepage = "https://github.com/a/b/tree/main#readme"\n', encoding="utf-8")
    assert node_sync._pyproject_repo_url(d) == "https://github.com/a/b"


def test_pyproject_repo_url_none_when_absent():
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    assert node_sync._pyproject_repo_url(d) is None


def test_folder_git_info_fallback_to_pyproject():
    """没有 .git 但 pyproject 有仓库地址 → has_git=True、url 解析出、commit 留空。"""
    import tempfile
    root = Path(tempfile.mkdtemp())
    nd = root / "custom_nodes" / "ComfyUI-GGUF"
    nd.mkdir(parents=True)
    (nd / "pyproject.toml").write_text(
        '[project.urls]\nRepository = "https://github.com/city96/ComfyUI-GGUF"\n', encoding="utf-8")
    node_sync._comfyui_root = lambda: root
    node_sync._git = lambda args, cwd: None  # 模拟无 .git
    try:
        info = node_sync.folder_git_info("ComfyUI-GGUF")
        assert info["has_git"] is True
        assert info["url"] == "https://github.com/city96/ComfyUI-GGUF"
        assert info["commit"] == ""
    finally:
        _restore()


def test_folder_git_info_none_when_no_metadata():
    """没有 .git 也没有 pyproject → has_git=False(仍归 missing_no_git)。"""
    import tempfile
    root = Path(tempfile.mkdtemp())
    (root / "custom_nodes" / "weird-node").mkdir(parents=True)
    node_sync._comfyui_root = lambda: root
    node_sync._git = lambda args, cwd: None
    try:
        info = node_sync.folder_git_info("weird-node")
        assert info["has_git"] is False and info["url"] is None
    finally:
        _restore()


# ============================================================================
# modal_volume.check_models — present / missing_local / downloading / missing_no_source
# ============================================================================
def test_check_models_classification(monkeypatch=None):
    cfg = {}
    # Volume 已有:vae/ae.safetensors
    modal_volume.volume_files_by_type = lambda c, types: {
        "vae": {"ae.safetensors"}, "unet": set(), "loras": set()}
    fs = modal_volume.file_in_progress
    modal_volume.file_in_progress = lambda p, settle_check=True: "downloading" in str(p)

    # resolver: unet/present_local 有本地、unet/dl 在下载中、loras/none 本地没有
    def resolver(t, fn):
        if fn == "present_local.safetensors":
            return Path("/local/unet/present_local.safetensors")
        if fn == "dl.safetensors":
            return Path("/local/unet/downloading/dl.safetensors")
        return None
    # find_local 的 stat 会被调用 → 桩掉 size
    class _P:
        def __init__(s, n): s.n = n
        def __str__(s): return s.n      # file_in_progress 桩按 str(path) 判 "downloading"
        def stat(s): return types.SimpleNamespace(st_size=1024 * 1024 * 10)
    orig_resolver = resolver

    required = [
        {"type": "vae", "filename": "ae.safetensors"},           # present
        {"type": "unet", "filename": "present_local.safetensors"},  # missing_local
        {"type": "unet", "filename": "dl.safetensors"},          # downloading
        {"type": "loras", "filename": "none.safetensors"},       # missing_no_source
    ]
    try:
        # 让 missing_local 分支的 .stat() 不真去读盘
        def fake_resolver(t, fn):
            p = orig_resolver(t, fn)
            return _P(str(p)) if p is not None else None
        r = modal_volume.check_models(cfg, required, fake_resolver)
        assert [x["filename"] for x in r["present"]] == ["ae.safetensors"]
        assert [x["filename"] for x in r["missing_local"]] == ["present_local.safetensors"]
        assert [x["filename"] for x in r["downloading"]] == ["dl.safetensors"]
        assert [x["filename"] for x in r["missing_no_source"]] == ["none.safetensors"]
    finally:
        modal_volume.file_in_progress = fs
        import importlib
        importlib.reload(modal_volume)


# ============================================================================
# modal_volume.file_in_progress / _has_inprogress_sibling
# ============================================================================
def test_file_in_progress_zero_byte(tmp_path=None):
    import tempfile
    d = Path(tempfile.mkdtemp())
    f = d / "m.safetensors"
    f.write_bytes(b"")
    assert modal_volume.file_in_progress(f, settle_check=False) is True  # 0 字节 = 在下


def test_file_in_progress_with_aria2_sibling():
    import tempfile
    d = Path(tempfile.mkdtemp())
    f = d / "m.safetensors"
    f.write_bytes(b"x" * 100)
    (d / "m.safetensors.aria2").write_bytes(b"ctrl")
    assert modal_volume.file_in_progress(f, settle_check=False) is True  # 有 .aria2 控制文件


def test_file_in_progress_complete():
    import tempfile
    d = Path(tempfile.mkdtemp())
    f = d / "m.safetensors"
    f.write_bytes(b"x" * 100)
    assert modal_volume.file_in_progress(f, settle_check=False) is False  # 正常完成


# ============================================================================
# modal_volume._fmt_eta
# ============================================================================
def test_fmt_eta():
    assert modal_volume._fmt_eta(45) == "45s"
    assert modal_volume._fmt_eta(90) == "1m30s"
    assert modal_volume._fmt_eta(3725) == "1h02m"
    assert modal_volume._fmt_eta(-5) == "0s"


# ============================================================================
# model_deps — 模型解析(LOADER_MAP 命中 + 通用扩展名兜底)
# ============================================================================
def test_loader_models_flux2():
    """flux2 风格:UNETLoader / DualCLIPLoader / VAELoader → 正确 type + filename。"""
    prompt = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "flux2_dev_fp8.safetensors"}},
        "2": {"class_type": "DualCLIPLoader",
              "inputs": {"clip_name1": "a.safetensors", "clip_name2": "b.safetensors"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "ae.safetensors"}},
    }
    pairs = {(m["type"], m["filename"]) for m in model_deps.extract_loader_models(prompt)}
    assert ("diffusion_models", "flux2_dev_fp8.safetensors") in pairs
    assert ("text_encoders", "a.safetensors") in pairs
    assert ("text_encoders", "b.safetensors") in pairs
    assert ("vae", "ae.safetensors") in pairs


def test_generic_catches_unknown_loader():
    """不在 LOADER_MAP 的节点,但 input 指向模型文件 → 通用兜底捕获(保留相对路径)。
    2026-10-05 起不再取 basename(契约 C15):剥掉子目录后 routes 反推不出 type,模型从需求里消失。"""
    prompt = {"9": {"class_type": "SomeFutureLoader",
                    "inputs": {"weird_field": "sub/cool_model.gguf", "x": 7}}}
    assert model_deps.extract_generic_filenames(prompt) == {"sub/cool_model.gguf"}


def test_generic_ignores_images_and_nonmodel():
    """LoadImage 的 .png / 普通文本 input 不被通用兜底误中(扩展名集合是模型专属)。"""
    prompt = {"1": {"class_type": "LoadImage", "inputs": {"image": "ref.png"}},
              "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "a cat"}}}
    assert model_deps.extract_generic_filenames(prompt) == set()


# ============================================================================
# workflow_check.find_missing_required_inputs
# ============================================================================
def _req_getter(mapping):
    """把 {class_type: {必填名}} 包成 required_getter;未知类返回 None(跳过)。"""
    return lambda ct: mapping.get(ct)


def test_missing_required_catches_absent_widget():
    """老图节点缺了新版必填 widget(generate_type)→ 命中。"""
    prompt = {
        "2": {"class_type": "TencentImageToModelNode",
              "inputs": {"model": "3.0", "image": ["1", 0], "face_count": 500000, "seed": 0}},
    }
    req = {"TencentImageToModelNode": {"model", "image", "face_count", "generate_type", "seed"}}
    out = workflow_check.find_missing_required_inputs(prompt, _req_getter(req))
    assert len(out) == 1
    assert out[0]["node_id"] == "2"
    assert out[0]["class_type"] == "TencentImageToModelNode"
    assert out[0]["missing"] == ["generate_type"]


def test_missing_required_none_when_all_present():
    """必填项都在(widget 值或连线都算已提供)→ 不报。"""
    prompt = {
        "2": {"class_type": "TencentImageToModelNode",
              "inputs": {"model": "3.0", "image": ["1", 0], "face_count": 500000,
                         "generate_type": "Normal", "seed": 0}},
    }
    req = {"TencentImageToModelNode": {"model", "image", "face_count", "generate_type", "seed"}}
    assert workflow_check.find_missing_required_inputs(prompt, _req_getter(req)) == []


def test_missing_required_skips_unknown_class():
    """拿不到定义的节点(getter 返回 None)→ 跳过,不误报。"""
    prompt = {"5": {"class_type": "SomeUnknownNode", "inputs": {}}}
    assert workflow_check.find_missing_required_inputs(prompt, _req_getter({})) == []


def test_missing_required_ignores_autogrow_expanded_inputs():
    """V3 Autogrow 动态输入组:INPUT_TYPES() 的 required 里是模板名(values),
    prompt 里却是展开名(values.a / values.b)→ 已接上就不该报缺。
    真实案例:内置 ComfyMathExpression(comfy_extras/nodes_math.py)。"""
    prompt = {
        "105:107": {"class_type": "ComfyMathExpression",
                    "inputs": {"values.a": ["105:111", 0], "values.b": ["105:120", 0],
                               "expression": "max(5, round(a * 24))"}},
    }
    req = {"ComfyMathExpression": {"expression", "values"}}
    assert workflow_check.find_missing_required_inputs(prompt, _req_getter(req)) == []


def test_missing_required_still_catches_empty_autogrow():
    """Autogrow 组一个展开项都没有(min=1 要求至少一项)→ 仍要报缺。"""
    prompt = {"7": {"class_type": "ComfyMathExpression",
                    "inputs": {"expression": "a + b"}}}
    req = {"ComfyMathExpression": {"expression", "values"}}
    out = workflow_check.find_missing_required_inputs(prompt, _req_getter(req))
    assert len(out) == 1
    assert out[0]["missing"] == ["values"]


def test_missing_required_prefix_match_is_not_substring_match():
    """前缀豁免必须以 `名字.` 为界,不能被同前缀的无关输入(valuesX)顶掉。"""
    prompt = {"8": {"class_type": "N", "inputs": {"valuesX": 1, "values_b": 2}}}
    req = {"N": {"values"}}
    out = workflow_check.find_missing_required_inputs(prompt, _req_getter(req))
    assert len(out) == 1
    assert out[0]["missing"] == ["values"]


def _out_getter(output_types):
    """把 {会被当作 OUTPUT_NODE 的 class_type} 包成 is_output_getter。"""
    return lambda ct: (ct in output_types) if ct else None


def test_missing_required_skips_dangling_node():
    """输出悬空的节点不参与执行(ComfyUI 只跑 OUTPUT_NODE 的依赖闭包)→ 不该拦。
    真实案例:画布上顺手拖进来还没接线的 ImageScaleToTotalPixels,云端跑得好好的,
    预检却报它缺 image。"""
    prompt = {
        "92": {"class_type": "SaveVideo", "inputs": {"video": ["91", 0]}},
        "91": {"class_type": "CreateVideo", "inputs": {"images": ["10", 0]}},
        "10": {"class_type": "VAEDecode", "inputs": {"samples": ["14", 0], "vae": ["11", 0]}},
        "14": {"class_type": "SamplerCustomAdvanced", "inputs": {}},
        "11": {"class_type": "VAELoader", "inputs": {"vae_name": "x.safetensors"}},
        # 缺 image,但输出没接到任何地方 → ComfyUI 根本不执行它
        "119": {"class_type": "ImageScaleToTotalPixels",
                "inputs": {"upscale_method": "lanczos", "megapixels": 1.0}},
    }
    req = {"ImageScaleToTotalPixels": {"image", "upscale_method", "megapixels"},
           "SaveVideo": {"video"}}
    out = workflow_check.find_missing_required_inputs(
        prompt, _req_getter(req), _out_getter({"SaveVideo"}))
    assert out == []


def test_missing_required_still_catches_reachable_node():
    """同样缺 image,但接进了输出链 → 必须照报。"""
    prompt = {
        "92": {"class_type": "SaveVideo", "inputs": {"video": ["119", 0]}},
        "119": {"class_type": "ImageScaleToTotalPixels",
                "inputs": {"upscale_method": "lanczos", "megapixels": 1.0}},
    }
    req = {"ImageScaleToTotalPixels": {"image", "upscale_method", "megapixels"},
           "SaveVideo": {"video"}}
    out = workflow_check.find_missing_required_inputs(
        prompt, _req_getter(req), _out_getter({"SaveVideo"}))
    assert len(out) == 1
    assert out[0]["node_id"] == "119"
    assert out[0]["missing"] == ["image"]


def test_missing_required_falls_back_when_no_output_node():
    """一个 OUTPUT_NODE 都识别不出来(拿不到定义等)→ 退回全量检查,不因优化而漏报。"""
    prompt = {"119": {"class_type": "ImageScaleToTotalPixels", "inputs": {"megapixels": 1.0}}}
    req = {"ImageScaleToTotalPixels": {"image", "megapixels"}}
    out = workflow_check.find_missing_required_inputs(
        prompt, _req_getter(req), _out_getter(set()))
    assert len(out) == 1
    assert out[0]["missing"] == ["image"]


def test_reachable_follows_widget_values_safely():
    """inputs 里的标量 widget 值不能被当成连线(否则遍历会串到不相干的节点)。"""
    prompt = {
        "1": {"class_type": "SaveVideo", "inputs": {"video": ["2", 0], "fps": 24}},
        "2": {"class_type": "CreateVideo", "inputs": {"images": ["3", 0]}},
        "3": {"class_type": "VAEDecode", "inputs": {}},
        "24": {"class_type": "Dangling", "inputs": {}},  # id 恰好等于上面的 fps 值
    }
    got = workflow_check.reachable_from_outputs(prompt, _out_getter({"SaveVideo"}))
    assert got == {"1", "2", "3"}          # "24" 不该因为 fps=24 被拉进来


def test_missing_required_sorted_by_node_id():
    """多个缺失节点按 node_id 排序返回。"""
    prompt = {
        "10": {"class_type": "N", "inputs": {}},
        "3": {"class_type": "N", "inputs": {}},
    }
    req = {"N": {"a"}}
    out = workflow_check.find_missing_required_inputs(prompt, _req_getter(req))
    assert [r["node_id"] for r in out] == ["10", "3"]  # 字符串排序,稳定即可
    assert all(r["missing"] == ["a"] for r in out)


# ============================================================================
# node_sync.secret_create_cmd — comfy.org API key(API 节点鉴权)进 secret
# ============================================================================
def test_secret_cmd_includes_comfy_api_key():
    """传了 comfy.org API key → secret 命令带 COMFY_API_KEY_COMFY_ORG;没传则不出现(不污染普通部署)。"""
    cmd = node_sync.secret_create_cmd({"modal_app_name": "comfyui-bridge"},
                                      bridge_key="bk-x", comfy_api_key="comfy-KEY")
    assert any("COMFY_API_KEY_COMFY_ORG=comfy-KEY" in a for a in cmd)
    cmd2 = node_sync.secret_create_cmd({"modal_app_name": "comfyui-bridge"}, bridge_key="bk-x")
    assert not any("COMFY_API_KEY" in a for a in cmd2)


def test_secret_cmd_includes_aigc_studio():
    """aigc-r2 交付配置进 secret;没配则不出现;R2 长期密钥任何情况下都不该出现。"""
    cmd = node_sync.secret_create_cmd({"modal_app_name": "comfyui-bridge"}, bridge_key="bk-x",
                                      aigc_base_url="https://studio.example",
                                      aigc_bypass_secret="byp-1")
    assert any("AIGC_STUDIO_BASE_URL=https://studio.example" in a for a in cmd)
    assert any("AIGC_STUDIO_BYPASS_SECRET=byp-1" in a for a in cmd)
    assert not any("R2_ACCESS_KEY" in a or "R2_SECRET" in a for a in cmd)
    cmd2 = node_sync.secret_create_cmd({"modal_app_name": "comfyui-bridge"}, bridge_key="bk-x")
    assert not any("AIGC_STUDIO" in a for a in cmd2)


# ============================================================================
# node_sync.redact_cmd — 命令行回显打码(部署面板会把命令流给浏览器)
# ============================================================================
def test_redact_cmd_masks_credentials():
    """secret create 的 argv 里是明文凭据,回显必须打码 —— 用户复制部署日志求助就泄漏了。"""
    cmd = node_sync.secret_create_cmd(
        {"modal_app_name": "comfyui-bridge"}, hf_token="hf_SECRETVALUE123",
        civitai_token="civ_abcdef", bridge_key="bk-0123456789abcdef",
        comfy_api_key="comfy-XYZ", aigc_base_url="https://studio.example",
        aigc_bypass_secret="byp-topsecret")
    out = node_sync.redact_cmd(cmd)
    # 凭据原文一个都不许出现
    for leak in ("hf_SECRETVALUE123", "civ_abcdef", "bk-0123456789abcdef",
                 "comfy-XYZ", "byp-topsecret"):
        assert leak not in out, f"泄漏了 {leak}: {out}"
    # key 名要留着(不然日志失去排查价值),够长的露前 4 位 + 长度
    assert "BRIDGE_API_KEY=bk-0***(len=19)" in out
    assert "HF_TOKEN=hf_S***(len=17)" in out
    # 短值一位都不露(8 位的东西露 4 位等于露一半)
    assert "COMFY_API_KEY_COMFY_ORG=***(len=9)" in out
    assert "CIVITAI_TOKEN=***(len=10)" in out
    # 非凭据项保持明文:URL 是排查部署问题的关键信息,打码反而添乱
    assert "AIGC_STUDIO_BASE_URL=https://studio.example" in out
    # 命令本体不受影响
    assert "secret" in out and "create" in out


def test_redact_cmd_leaves_plain_args():
    """普通命令(deploy)没有 KEY=VALUE,应原样输出;命中敏感词则宁滥勿缺。"""
    assert node_sync.redact_cmd(node_sync.deploy_command()).endswith("deploy modal_app.py")
    assert node_sync.redact_cmd(["a", "MODE=fast", "TOKEN="]) == "a MODE=fast TOKEN=(empty)"
    # 名字里带 SECRET 就打码,哪怕它其实不是密钥 —— 漏打一个才是事故
    assert node_sync.redact_cmd(["NOT_SECRET=1"]) == "NOT_SECRET=***(len=1)"


# ============================================================================
# contract.is_safe_job_id — job_id 拼本地路径前的白名单
# ============================================================================
def test_is_safe_job_id():
    """job_id 会拼进 output/<subfolder>/<job_id>/,路径穿越必须挡住。"""
    import uuid
    assert contract.is_safe_job_id(str(uuid.uuid4()))       # 云端真实形态
    assert contract.is_safe_job_id("job_1.2-3")
    for evil in ("../../x", "..", "a/b", "a\\b", "", "x" * 65, None, 123,
                 "a\x00b", "a b", "a/../b"):
        assert not contract.is_safe_job_id(evil), f"必须拒绝: {evil!r}"


# ============================================================================
# categories — 工作流类别画像(显存 / 时长按类别)
# ============================================================================
def test_classify_video_by_savevideo():
    """工作流含 SaveVideo / VHS_VideoCombine → 归 video。"""
    assert categories.classify(
        {"1": {"class_type": "SaveVideo", "inputs": {}}}) == "video"
    assert categories.classify(
        {"9": {"class_type": "VHS_VideoCombine", "inputs": {}}}) == "video"


def test_classify_image_default():
    """没有视频输出节点 → 默认 image。"""
    assert categories.classify(
        {"1": {"class_type": "SaveImage", "inputs": {}},
         "2": {"class_type": "KSampler", "inputs": {}}}) == "image"
    assert categories.classify({}) == "image"


def test_estimate_vram_video_has_overhead():
    """同样权重大小,video 估算应高于 image(多帧激活开销 + 更大系数)。"""
    img = categories.estimate_vram_gb(10.0, "image")
    vid = categories.estimate_vram_gb(10.0, "video")
    assert vid > img
    assert img == 10.0 * 1.15            # image: 纯权重×系数,无额外开销
    assert vid == 10.0 * 1.3 + 8.0       # video: 权重×系数 + 多帧开销


def test_config_default_covers_slowest_category():
    """配置默认的 worker 超时上限必须 ≥ 最慢类别的时长 —— 否则视频会被提前杀。
    加了更慢的新类别却忘了抬高默认值,这条会失败(强制同步)。"""
    assert config.DEFAULT_CONFIG["worker_timeout_sec"] >= categories.max_worker_timeout_s()


def test_extract_pixels_frames_literal_whl():
    """节点同时带 width/height/length 字面量(H3 的 EmptyMiniMaxH3LatentAV 形态)→ 直接取。"""
    p = {"1": {"class_type": "EmptyMiniMaxH3LatentAV",
               "inputs": {"width": 1280, "height": 736, "length": 362}}}
    px, f = categories.extract_pixels_frames(p)
    assert px == 1280 * 736 and f == 362


def test_extract_pixels_frames_linked_wh_megapixels_fallback():
    """W/H 是连线(引用列表)拿不到字面量 → 退到图里 megapixels 字面量 ×1e6,帧数取最大帧字面量。"""
    p = {
        "1": {"class_type": "ResolutionSelector",
              "inputs": {"aspect_ratio": "16:9 (Widescreen)", "megapixels": 0.9, "multiple": 32}},
        "2": {"class_type": "MiniMaxH3ImageToVideo",
              "inputs": {"width": ["1", 0], "height": ["1", 1], "length": 362}},
    }
    px, f = categories.extract_pixels_frames(p)
    assert px == 0.9e6 and f == 362


def test_extract_pixels_frames_none():
    """全图抠不出尺寸/帧数字面量 → (0, 0),调用方回退兜底公式。"""
    assert categories.extract_pixels_frames(
        {"1": {"class_type": "SaveVideo", "inputs": {}}}) == (0.0, 0)
    assert categories.extract_pixels_frames({}) == (0.0, 0)


def test_bridge_client_endpoint_validation_and_urls():
    """独立客户端:endpoint 校验 + URL 拼装约定(与 modal_client._endpoint 同一约定)。"""
    import bridge_client
    try:
        bridge_client.BridgeClient("https://no-dashes.example", "k")
        assert False, "缺 -- 的 endpoint 应当拒绝"
    except bridge_client.BridgeError:
        pass
    c = bridge_client.BridgeClient("https://ws--comfyui-bridge", "k")
    assert c._url("run") == "https://ws--comfyui-bridge-run.modal.run"
    assert c._url("fetch") == "https://ws--comfyui-bridge-fetch.modal.run"


def test_bridge_client_pack_input_images(tmp_path):
    """输入图打包:LoadImage 类节点 → {name, image: data uri};找不到抛错。"""
    import base64
    import bridge_client
    (tmp_path / "a.png").write_bytes(b"\x89PNG-fake")
    wf = {"1": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
          "2": {"class_type": "KSampler", "inputs": {}}}
    out = bridge_client.BridgeClient.pack_input_images(wf, [str(tmp_path)])
    assert out[0]["name"] == "a.png"
    assert out[0]["image"].startswith("data:image/png;base64,")
    assert base64.b64decode(out[0]["image"].split(",", 1)[1]) == b"\x89PNG-fake"
    try:
        bridge_client.BridgeClient.pack_input_images(
            {"1": {"class_type": "LoadImage", "inputs": {"image": "missing.png"}}}, [str(tmp_path)])
        assert False, "缺输入图应当抛错"
    except bridge_client.BridgeError:
        pass


def test_bridge_client_pack_input_images_rejects_escape(tmp_path):
    """工作流不可信:绝对路径 / .. 逃逸必须拒绝;子目录相对路径合法。"""
    import bridge_client
    (tmp_path / "secret.txt").write_bytes(b"leak")
    (tmp_path / "in" / "sub").mkdir(parents=True)
    (tmp_path / "in" / "sub" / "b.png").write_bytes(b"ok")
    for evil in (str(tmp_path / "secret.txt"),          # 绝对路径
                 "../secret.txt",                        # 上跳
                 "sub/../../secret.txt"):                # 藏在中段的上跳
        try:
            bridge_client.BridgeClient.pack_input_images(
                {"1": {"class_type": "LoadImage", "inputs": {"image": evil}}},
                [str(tmp_path / "in")])
            assert False, f"应当拒绝: {evil}"
        except bridge_client.BridgeError as e:
            assert "非法" in str(e), f"逃逸路径要报'非法'而不是'找不到': {evil} -> {e}"
    out = bridge_client.BridgeClient.pack_input_images(
        {"1": {"class_type": "LoadImage", "inputs": {"image": "sub/b.png"}}},
        [str(tmp_path / "in")])
    assert out[0]["name"] == "sub/b.png"


def test_local_nodes_skip_rules():
    """打包排除规则:代码留下,.git/缓存/权重/素材剔除。"""
    import local_nodes as ln
    for keep in ("__init__.py", "nodes/my.py", "requirements.txt", "web/ui.js", "README.md"):
        assert not ln.should_skip(keep), f"不该排除: {keep}"
    for drop in (".git/config", "__pycache__/x.pyc", "a/__pycache__/b.py", "x.pyc",
                 ".DS_Store", "model.safetensors", "w/ckpt.pt", "node_modules/x/y.js",
                 "demo.mp4", "venv/lib/x.py"):
        assert ln.should_skip(drop), f"应当排除: {drop}"


def test_local_nodes_pack_and_digest(tmp_path):
    """打包:内容一致 → 指纹一致;改一个字节 → 指纹变;排除项不进包;超限抛错。"""
    import io
    import zipfile
    import local_nodes as ln
    d = tmp_path / "my_node"
    (d / "__pycache__").mkdir(parents=True)
    (d / "__init__.py").write_text("NODE_CLASS_MAPPINGS={}")
    (d / "helper.py").write_text("x = 1")
    (d / "__pycache__" / "c.pyc").write_bytes(b"junk")
    (d / "big.safetensors").write_bytes(b"0" * 1000)

    blob, digest, count, raw = ln.pack_node_dir(d)
    assert count == 2, "只该打包两个 .py"
    names = set(zipfile.ZipFile(io.BytesIO(blob)).namelist())
    assert names == {"__init__.py", "helper.py"}
    assert raw < 100, "权重/缓存不该计入体积"

    blob2, digest2, _, _ = ln.pack_node_dir(d)
    assert digest2 == digest and blob2 == blob, "同内容必须打出一致的包与指纹(幂等重传)"
    (d / "helper.py").write_text("x = 2")
    assert ln.pack_node_dir(d)[1] != digest, "内容变了指纹必须变"

    ln.MAX_PACK_BYTES, keep = 10, ln.MAX_PACK_BYTES
    try:
        ln.pack_node_dir(d)
        assert False, "超限应抛错"
    except ValueError as e:
        assert "上限" in str(e)
    finally:
        ln.MAX_PACK_BYTES = keep


def test_local_nodes_pack_reads_each_source_once(tmp_path):
    """digest 和 zip 必须使用同一次读取的 bytes,避免编辑器保存造成包/指纹分裂。
    ⚠ 手动 patch + finally 还原,不用 pytest 的 monkeypatch —— CI 跑的是本文件自带的
      裸 runner(python tests/test_core.py),它只供给 tmp_path,没有 monkeypatch。"""
    import local_nodes as ln
    d = tmp_path / "one-read"
    d.mkdir()
    src = d / "node.py"
    src.write_text("x = 1")
    original = Path.read_bytes
    reads = {}

    def tracked(path):
        reads[path] = reads.get(path, 0) + 1
        return original(path)

    Path.read_bytes = tracked
    try:
        ln.pack_node_dir(d)
    finally:
        Path.read_bytes = original
    assert reads[src] == 1, f"每个源文件应只读一次,实际 {reads.get(src)} 次"


def test_local_nodes_zip_slip_guard():
    """云端解压的路径囚笼:绝对路径 / .. 穿越必须被挡在目标目录外。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _local_nodes_boot as boot
    dest = Path("/comfyui/custom_nodes/my_node")
    ok, bad = boot.safe_members(
        ["__init__.py", "sub/a.py",
         "../../../etc/passwd", "/etc/shadow", "sub/../../out.py", "a/../b.py"], dest)
    assert ok == ["__init__.py", "sub/a.py", "a/../b.py"] or "a/../b.py" in bad
    for evil in ("../../../etc/passwd", "/etc/shadow", "sub/../../out.py"):
        assert evil in bad, f"必须拦截: {evil}"
    for good in ("__init__.py", "sub/a.py"):
        assert good in ok, f"正常条目不该被拦: {good}"


def test_plan_node_sync_routes_local_and_unpushed(tmp_path, monkeypatch=None):
    """分流:有 git 且已推 → add(重部署);无 git / 未推送 → local_pack(不重部署)。"""
    import node_sync as ns
    root = tmp_path
    (root / "custom_nodes" / "gitnode").mkdir(parents=True)
    (root / "custom_nodes" / "mynode").mkdir(parents=True)
    orig_root, orig_info = ns._comfyui_root, ns.folder_git_info
    ns._comfyui_root = lambda: root
    ns.folder_git_info = lambda f: {
        "gitnode": {"folder": f, "has_git": True, "url": "https://github.com/a/b",
                    "commit": "c" * 40, "pushed": True},
        "mynode": {"folder": f, "has_git": False, "url": None, "commit": None, "pushed": True},
        "unpushed": {"folder": f, "has_git": True, "url": "https://github.com/a/b",
                     "commit": "d" * 40, "pushed": False},
    }[f]
    try:
        ns.analyze_workflow = lambda p: {
            "builtin": [], "unresolved": [],
            "by_folder": {"gitnode": ["G"], "mynode": ["M"]}}
        plan = ns.plan_node_sync({}, baked=[])
        assert [a["folder"] for a in plan["add"]] == ["gitnode"]
        assert [p["folder"] for p in plan["local_pack"]] == ["mynode"]
        assert plan["local_pack"][0]["reason"] == "no_git"
        assert plan["needs_deploy"] is True and plan["needs_local_upload"] is True

        # 未推送的 commit 绝不能进清单 —— 云端 checkout 不到会让整个镜像 build 崩
        (root / "custom_nodes" / "unpushed").mkdir()
        ns.analyze_workflow = lambda p: {
            "builtin": [], "unresolved": [], "by_folder": {"unpushed": ["U"]}}
        plan2 = ns.plan_node_sync({}, baked=[])
        assert plan2["add"] == [], "未推送的不该走 git 路线"
        assert plan2["local_pack"][0]["reason"] == "unpushed"
        assert plan2["needs_deploy"] is False, "本地通道不该触发重新部署"
    finally:
        ns._comfyui_root, ns.folder_git_info = orig_root, orig_info


def test_local_nodes_safe_folder(tmp_path):
    """入口路径囚笼:folders 来自 HTTP body,`../x` 必须挡住,不能打包 custom_nodes 之外的东西。"""
    import local_nodes as ln
    root = tmp_path / "custom_nodes"
    (root / "good").mkdir(parents=True)
    (tmp_path / "secret").mkdir()
    assert ln.safe_folder(root, "good") == (root / "good").resolve()
    for evil in ("../secret", "..", ".", "", "a/b", "/etc", "..\\x"):
        try:
            ln.safe_folder(root, evil)
            assert False, f"应当拒绝: {evil!r}"
        except ValueError:
            pass


def test_local_nodes_needs_refresh(tmp_path):
    """暖容器纠偏判定:容器内指纹 ≠ 提交方期望 → 该节点要重装。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _local_nodes_boot as boot
    dest = tmp_path / "custom_nodes"
    (dest / "a").mkdir(parents=True)
    (dest / "b").mkdir()
    (dest / "a" / ".mb_local_digest").write_text("aaa")
    (dest / "b" / ".mb_local_digest").write_text("bbb")
    orig = boot.DEST_DIR
    boot.DEST_DIR = dest
    try:
        assert boot.current_digests() == {"a": "aaa", "b": "bbb"}
        assert boot.needs_refresh({"a": "aaa", "b": "bbb"}) == []        # 都最新
        assert boot.needs_refresh({"a": "NEW", "b": "bbb"}) == ["a"]      # a 改过
        assert boot.needs_refresh({"c": "ccc"}) == ["c"]                  # 容器里根本没装
        assert boot.needs_refresh({"a": boot.BAKED_SENTINEL}) == ["a"]    # 要 baked,却仍是本地覆盖
        assert boot.needs_refresh({}) == [] and boot.needs_refresh(None) == []
    finally:
        boot.DEST_DIR = orig


def test_local_nodes_restore_baked_and_remove_local_only(tmp_path):
    """本地覆盖退场:同名镜像节点恢复备份,纯本地节点则删除目录。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _local_nodes_boot as boot
    dest = tmp_path / "custom_nodes"
    backup = tmp_path / "backups"
    baked = dest / "baked-node"
    baked.mkdir(parents=True)
    (baked / "node.py").write_text("baked")
    orig_dest, orig_backup = boot.DEST_DIR, boot.BACKUP_DIR
    boot.DEST_DIR, boot.BACKUP_DIR = dest, backup
    try:
        boot._remember_baked(baked, "baked-node")
        (baked / "node.py").write_text("local")
        (baked / ".mb_local_digest").write_text("d")
        local_only = dest / "local-only"
        local_only.mkdir()
        (local_only / ".mb_local_digest").write_text("x")
        assert boot.restore_baked(["baked-node", "local-only"]) == ["baked-node", "local-only"]
        assert (baked / "node.py").read_text() == "baked"
        assert not (baked / ".mb_local_digest").exists()
        assert not local_only.exists()
    finally:
        boot.DEST_DIR, boot.BACKUP_DIR = orig_dest, orig_backup


def test_folder_git_info_does_not_inherit_comfyui_parent_repo(tmp_path):
    """无 .git 节点不能向上继承 ComfyUI 主仓库的 remote/HEAD。"""
    root = tmp_path / "ComfyUI"
    node = root / "custom_nodes" / "plain-node"
    node.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin",
                    "https://github.com/comfyanonymous/ComfyUI.git"], check=True)
    (node / "pyproject.toml").write_text(
        '[project.urls]\nRepository = "https://github.com/acme/plain-node"\n')
    original = node_sync._comfyui_root
    node_sync._comfyui_root = lambda: root
    try:
        info = node_sync.folder_git_info("plain-node")
        assert info["url"] == "https://github.com/acme/plain-node"
        assert info["commit"] == ""
        assert info["dirty"] is False
    finally:
        node_sync._comfyui_root = original


def test_cloud_stale_reason_matrix():
    """云端那份是不是旧的 —— 四条分支各一例(纯函数)。
    dirty 优先级最高:HEAD 没变但文件改了,云端按 commit clone 永远拿不到这些改动。"""
    f = node_sync._cloud_stale_reason
    same = "a" * 40
    assert f({"has_git": True, "pushed": True, "dirty": False}, same, same) is None
    assert f({"has_git": True, "pushed": True, "dirty": True}, same, same) == "dirty"
    assert f({"has_git": True, "pushed": True, "dirty": False}, "b" * 40, same) == "commit"
    assert f({"has_git": True, "pushed": False, "dirty": False}, "b" * 40, same) == "unpushed"
    assert f({"has_git": False, "pushed": True, "dirty": False}, "", same) == "no_git"
    # .git 丢了但 baked 里还留着旧记录 → 无从校验,按可能不一致处理(而不是默认「一致」)
    assert f({"has_git": True, "pushed": True, "dirty": False}, "", same) == "no_git"


def test_plan_baked_node_dirty_worktree():
    """已烤进镜像、HEAD 与 baked 相同、但工作树有未提交改动 → 必须进 local_pack。
    这是自写/调试节点最常见的状态(改一行试一下,不会先 commit),
    漏掉它 = 用户改完节点跑一遍、结果和没改一样,且没有任何提示。"""
    same = "s" * 40
    _stub_analyze({"baked-node": ["B1"]})
    _stub_env({"baked-node": {"has_git": True, "url": "https://github.com/a/b",
                              "commit": same, "pushed": True, "dirty": True}},
              exists_set={"baked-node"})
    try:
        baked = [{"name": "baked-node", "url": "https://github.com/a/b", "commit": same}]
        p = node_sync.plan_node_sync({}, baked=baked)
        assert p["update"] == []
        assert [x["folder"] for x in p["local_pack"]] == ["baked-node"]
        assert p["local_pack"][0]["reason"] == "dirty"
        assert p["needs_local_upload"] is True and p["needs_deploy"] is False
        assert p["expect_baked"] == []
    finally:
        _restore()


def test_plan_dirty_new_node_not_git_route():
    """还没进镜像、有 git 也推过、但工作树是脏的 → 不能走 git 路线(云端 clone 到的是干净版),
    必须走本地打包通道。"""
    _stub_analyze({"newnode": ["N1"]})
    _stub_env({"newnode": {"has_git": True, "url": "https://github.com/a/b",
                           "commit": "c" * 40, "pushed": True, "dirty": True}},
              exists_set={"newnode"})
    try:
        p = node_sync.plan_node_sync({}, baked=[])
        assert p["add"] == [], "脏工作树不该走 git 路线"
        assert [x["folder"] for x in p["local_pack"]] == ["newnode"]
    finally:
        _restore()


def test_plan_baked_node_with_unpushed_changes():
    """已烤进镜像的节点,本地改动没推 → 必须进 local_pack 盖掉旧版,
    绝不能静默 continue(那样云端跑旧代码,用户改完毫无变化且无任何线索)。"""
    _stub_analyze({"baked-node": ["B1"]})
    _stub_env({"baked-node": {"has_git": True, "url": "https://github.com/a/b",
                              "commit": "n" * 40, "pushed": False}},
              exists_set={"baked-node"})
    try:
        baked = [{"name": "baked-node", "url": "https://github.com/a/b", "commit": "o" * 40}]
        p = node_sync.plan_node_sync({}, baked=baked)
        assert p["update"] == [], "未推送的 commit 不该进清单(云端 checkout 不到会崩 build)"
        assert [x["folder"] for x in p["local_pack"]] == ["baked-node"]
        assert p["needs_local_upload"] is True
        assert p["needs_deploy"] is False
    finally:
        _restore()


def test_bridge_client_download_outputs_base64(tmp_path):
    """产物落盘(base64 路径,无网络):写文件 + 重名去重 + 未完成拒绝。"""
    import base64
    import bridge_client
    c = bridge_client.BridgeClient("https://ws--comfyui-bridge", "k")
    b64 = base64.b64encode(b"vid").decode()
    state = {"status": "completed", "id": "j1",
             "images": [{"filename": "out.mp4", "data_base64": b64},
                        {"filename": "out.mp4", "data_base64": b64}]}
    outs = c.download_outputs(state, str(tmp_path / "r"))
    assert [o["filename"] for o in outs] == ["out.mp4", "out_1.mp4"]
    assert (tmp_path / "r" / "out.mp4").read_bytes() == b"vid"
    try:
        c.download_outputs({"status": "running"}, str(tmp_path))
        assert False
    except bridge_client.BridgeError:
        pass


def test_download_outputs_never_overwrites_on_collision(tmp_path):
    """撞名生成的候选名可能**本来就在输入里** —— 只改一次名会静默覆盖前一份产物。

    a.png / a_2.png / a.png 三份不同内容:第三份撞名后算出 a_2.png,正好是第二份已占的名字。
    老实现把它 add 进 seen(已在)后原样返回 → 磁盘上只剩两个文件,而返回列表长度是 3、
    三条都报成功。这个 bug 的形状决定了它只能靠数磁盘文件发现,调用方看不出来。
    (2026-09-09 seedance 侧在 vendor 副本里复现。)
    """
    import base64
    import bridge_client
    c = bridge_client.BridgeClient("https://ws--comfyui-bridge", "k")

    def item(fn, body):
        return {"filename": fn, "data_base64": base64.b64encode(body).decode()}

    state = {"status": "completed", "id": "j1",
             "images": [item("a.png", b"one"), item("a_2.png", b"two"), item("a.png", b"three")]}
    outs = c.download_outputs(state, str(tmp_path / "r"))
    paths = {o["path"] for o in outs}
    assert len(outs) == 3
    assert len(paths) == 3, f"三份产物落到了 {len(paths)} 个路径,有一份被覆盖: {sorted(paths)}"
    assert sorted(p.read_bytes() for p in (tmp_path / "r").iterdir()) == [b"one", b"three", b"two"]


def _extract_nested(path: Path, name: str, ns: dict):
    """把某个函数(含嵌套函数)从源码里抠出来单独执行 —— routes.py / modal_app.py 都 import
    不进测试(相对导入 + folder_paths;模块级 modal.Dict.from_name),而这些 bug 是执行顺序
    问题,源码字符串断言看不出来,必须真跑一遍。

    ⚠ 刻意不用 exec():Registry 发布扫描把 exec/eval 标成 any-code-execute(本包已因这类
    标记被 Flag 过多次),官方也明说不久会直接拒发。改成"写临时模块 + importlib 导入",
    语义完全一样:ns 里的桩先塞进模块 __dict__,再让 loader 在这个命名空间里跑那段源码,
    所以抠出来的函数拿到的全局就是这些桩。ns 里的可变对象(job_state / seen)是同一份引用,
    调用后直接检查即可。"""
    import ast
    import importlib.util
    import os
    import tempfile
    import textwrap
    src = path.read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == name)
    fd, tmp = tempfile.mkstemp(suffix=".py", prefix=f"isolated_{name}_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(ast.get_source_segment(src, fn)))
        spec = importlib.util.spec_from_file_location(f"_isolated_{name}", tmp)
        mod = importlib.util.module_from_spec(spec)
        mod.__dict__.update(ns)          # 桩必须先于加载塞进去 —— 函数的全局就是它
        spec.loader.exec_module(mod)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return getattr(mod, name)


def test_dedup_identical_routes_and_bridge_client():
    """两份重名去重必须逐字同行为。bridge_client.py 是独立可 vendor 的单文件(下游会整份复制走),
    不能 import routes;routes 也不该反向依赖它。所以只能各写一份 —— 那就必须钉死。
    ⚠ 顺带钉住无扩展名那条:rpartition 找不到 "." 时返回 ("", "", 整串),ext 反而非空,
      只判 ext 会把 "noext" 变成 "_1.noext"。"""
    seq = ["a.png", "a_2.png", "a.png", "a.png", "noext", "noext", ".png", ".png", "b.tar.gz", "b.tar.gz"]

    seen_r = set()
    dedup = _extract_nested(ROOT / "routes.py", "_dedup", {"seen": seen_r})
    got_r = [dedup(x) for x in seq]

    seen_b = set()
    name = _extract_nested(ROOT / "bridge_client.py", "_name", {"seen": seen_b, "Path": Path})
    got_b = [name(x) for x in seq]

    assert got_r == got_b, f"两份去重行为漂移:\nroutes={got_r}\nclient={got_b}"
    assert len(set(got_r)) == len(seq), f"去重后仍有重名: {got_r}"
    assert got_r[:4] == ["a.png", "a_2.png", "a_3.png", "a_4.png"], got_r
    # 起始序号取 len(seen),不是 1 —— 只要唯一即可,别把序号当序列语义。
    assert got_r[4:6] == ["noext", "noext_5"], got_r
    assert not any(g.startswith("_") for g in got_r[4:6]), f"无扩展名被当成扩展名了: {got_r}"


def _load_endpoint(name, ns):
    """把 modal_app 的某个 endpoint 函数抠出来单独跑(模块级 modal.Dict.from_name 让它 import 不进来)。
    装饰器不在 FunctionDef 的源码区间里,所以取到的就是裸函数本身。"""
    ns.setdefault("_Header", lambda default="": default)
    ns.setdefault("_effective", lambda s, now: s)     # 默认不判死;要测判死的用 _status_ns / 显式传
    # 2026-10-05:cancel_endpoint 也要校验 job_id、cancel_noop 只回字段子集 —— 没显式传就给真函数
    if "_safe_job_id" not in ns:
        import ast as _ast
        import re as _re
        mod = ROOT / "modal_app" / "modal_app.py"
        pat = next(n.value.args[0] for n in _ast.parse(mod.read_text(encoding="utf-8")).body
                   if isinstance(n, _ast.Assign) and any(getattr(t, "id", "") == "_SAFE_JOB_ID" for t in n.targets))
        ns["_safe_job_id"] = _extract_nested(mod, "_safe_job_id",
                                             {"_SAFE_JOB_ID": _re.compile(_ast.literal_eval(pat))})
    ns.setdefault("_cancel_noop_view", _extract_nested(ROOT / "modal_app" / "modal_app.py", "_cancel_noop_view", {}))
    return _extract_nested(ROOT / "modal_app" / "modal_app.py", name, ns)


def test_status_endpoint_says_not_found_in_the_data_not_only_in_error():
    """查无此 job 必须带 status 字段。

    只回 {"error": ...} 的话,客户端归一状态时会落进「未知 → 兜底」,而最保守的兜底恰好是
    running(猜 completed 等于假装有产物,猜 failed 等于把还在烧钱的任务当结束)。于是一条
    被 GC 清掉的任务被读成「还在跑」,永远不收敛 —— comfyagent 侧实测就是这么中招的。
    本仓自己的 bridge_client.wait 同样只认 completed/failed/cancelled,缺 status 就一路
    轮询到 timeout_s(默认 1 小时)。"""
    fn = _load_endpoint("status_endpoint", _status_ns({}))
    r = fn("ghost")
    assert r["status"] == "not_found", f"缺 status 字段,客户端只能靠猜: {r}"
    assert r.get("error"), "同时保留 error,老客户端的判据不变"

    import time as _t
    live = {"j1": {"status": "running", "started_at": _t.time()}}
    fn = _load_endpoint("status_endpoint", _status_ns(live))
    assert fn("j1")["status"] == "running"


def _fake_clock():
    """随 sleep 推进的假时钟。⚠ 不能用固定返回 0.0 的 time 桩:按时间窗重读的循环
    (cancel 对 not_found 的确认)会因为时间永远不走而死循环。"""
    now = [0.0]
    return types.SimpleNamespace(time=lambda: now[0],
                                 sleep=lambda dt: now.__setitem__(0, now[0] + dt))


def test_cancel_endpoint_refuses_unknown_job_instead_of_inventing_a_record():
    """取消一个不存在的 job,曾经会**凭空写一条 cancelled 记录**并报成功。

    路径:s={} → call_id 空 → 占位分支不进 → if call_id 不进 → cur=None → merge 空 dict
    写回 job_state。对调用方是假成功(取消了根本不存在的任务),对云端是一条垃圾索引,
    而且之后 status 查它会回 cancelled 而不是 not found。(2026-09-10 comfyagent 侧读代码发现)"""
    state = {}
    fn = _load_endpoint("cancel_endpoint", {
        "job_state": state, "_check": lambda k: None, "_CALL_PENDING": "pending",
        "_call_id": lambda j: "", "time": _fake_clock(), "_CANCEL_NOT_FOUND_WAIT_S": 3.0,
    })
    r = fn({"job_id": "ghost", "auth_key": "k"})
    assert r["status"] == "not_found", f"不能报 cancelled: {r}"
    assert state == {}, f"不能凭空建记录,实际写进了: {state}"


def test_cancel_endpoint_still_waits_for_a_job_that_is_mid_spawn():
    """「不存在」的判据必须是**裸 :call 键**,不能用 _call_id()。

    run_endpoint 在 spawn 之前先写占位值,那段窗口里 job_state[job_id] 还不存在、
    _call_id() 也返回空串。拿 _call_id() 当判据(最直觉的写法)会把「正在提交中」
    误判成「不存在」,正好打掉专为这个窗口写的等待逻辑 —— 而那段逻辑存在的理由是:
    这时报 cancelled 就是谎报,函数下一毫秒就要开始烧钱。"""
    state = {"spawning:call": "pending"}
    fn = _load_endpoint("cancel_endpoint", {
        "job_state": state, "_check": lambda k: None, "_CALL_PENDING": "pending",
        "_call_id": lambda j: "", "time": _fake_clock(), "_CANCEL_NOT_FOUND_WAIT_S": 3.0,
    })
    r = fn({"job_id": "spawning", "auth_key": "k"})
    assert r["status"] != "not_found", f"正在提交中被误判成不存在: {r}"
    assert "提交中" in (r.get("error") or ""), r


def test_cancel_endpoint_rereads_before_declaring_not_found():
    """云端 cancel 不能凭一次读就回 not_found —— 那是根因,前端补丁只护得住一个调用方。

    job_state 是 modal.Dict,跨容器最终一致:/run 刚在另一个容器里写完,cancel 这边可能
    还读不到。一次读就回 not_found 且不执行取消,bridge_cli cancel / MCP cancel_job 这类
    直调云端的调用方会据此放弃,任务照常跑满计费。(2026-09-23 review 抓到。)"""
    class LaggyDict(dict):
        """前 lag 次读 job_id 都读不到,之后才「同步」过来 —— 模拟跨容器的陈旧读。"""
        def __init__(self, lag, *a, **kw):
            super().__init__(*a, **kw)
            self.lag = lag
            self.reads = 0
        def get(self, k, default=None):
            if not k.endswith(":call"):
                self.reads += 1
                if self.reads <= self.lag:
                    return default
            return super().get(k, default)

    state = LaggyDict(4, {"late": {"status": "queued"}})
    fn = _load_endpoint("cancel_endpoint", {
        "job_state": state, "_check": lambda k: None, "_CALL_PENDING": "pending",
        "_call_id": lambda j: "", "time": _fake_clock(), "_CANCEL_NOT_FOUND_WAIT_S": 3.0,
    })
    r = fn({"job_id": "late", "auth_key": "k"})
    assert r["status"] != "not_found", f"陈旧读被当成了不存在,取消没执行: {r}"
    assert r["status"] == "cancelled", r
    assert state["late"]["status"] == "cancelled", "必须真的写下取消"


def test_wait_gives_up_on_not_found_but_tolerates_one_stale_read():
    """not_found 要能终止 wait,但不能第一次看见就判死。

    job_state 是 modal.Dict,跨容器最终一致 —— /run 刚返回时另一个容器可能还读不到这条。
    一次就判死会把刚提交的任务当成不存在;不判死则会一路空转到 timeout_s(默认 1 小时)。"""
    import bridge_client
    c = bridge_client.BridgeClient("https://ws--comfyui-bridge", "k")

    seq = [{"status": "not_found", "error": "job not found"},
           {"status": "running", "progress": {"step": 1}},
           {"status": "completed"}]
    c.status = lambda jid: seq.pop(0)
    assert c.wait("j", timeout_s=30, poll_s=0)["status"] == "completed", "单次 stale 读不该判死"

    c.status = lambda jid: {"status": "not_found", "error": "job not found"}
    try:
        c.wait("j", timeout_s=30, poll_s=0)
        assert False, "连续 not_found 必须报错,不能空转到 timeout"
    except bridge_client.BridgeError as e:
        assert "查无此 job" in str(e), e


def _input_file_nodes(path: Path) -> dict:
    """把 _INPUT_FILE_NODES 这张表从源码里 literal_eval 出来(routes 是模块级,client 是类属性)。"""
    import ast
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_INPUT_FILE_NODES" for t in n.targets):
            return ast.literal_eval(n.value)
    raise AssertionError(f"{path.name} 里找不到 _INPUT_FILE_NODES")


def test_input_file_nodes_identical_routes_and_client():
    """两份「节点 → 输入键」映射必须逐字一致,并且必须覆盖视频/音频。

    bridge_client.py 是零依赖、可被下游整份 vendor 的独立客户端,不能 import routes,
    所以只能各写一份 —— 那就必须钉死(与 _SAFE_JOB_ID、产物去重同理)。
    ⚠ 键名不统一是这条测试存在的真正理由:LoadVideo 用 "file"、LoadAudio 用 "audio"
    (ComfyUI v0.34.6 源码核实)。只把 class 名加进白名单、沿用 ins.get("image") 的写法
    一个都取不到 —— 而表现是「文件没被打包」,云端报的却是工作流参数错。"""
    r = _input_file_nodes(ROOT / "routes.py")
    b = _input_file_nodes(ROOT / "bridge_client.py")
    assert r == b, f"两份映射漂移:\nroutes={r}\nclient={b}"
    assert r["LoadVideo"] == ("file",), r
    assert r["LoadAudio"] == ("audio",), r
    for cls in ("LoadImage", "LoadImageMask", "LoadImageOutput"):
        assert r[cls] == ("image",), r


def test_pack_input_images_covers_video_and_audio(tmp_path):
    """LoadVideo/LoadAudio 引用的文件必须被打包 —— 键仍是 "image"(云端契约),但取值来源不同。

    2026-09-19 之前只扫三个 LoadImage*,视频/音频参考的文件从来没进过 payload:
    云端 ComfyUI 找不到文件,报错长得像工作流参数错,看不出是少传了素材。"""
    import bridge_client
    for fn, body in (("a.png", b"\x89PNG"), ("b.mp4", b"\x00\x00\x00 ftypmp42"), ("c.wav", b"RIFF")):
        (tmp_path / fn).write_bytes(body)
    wf = {
        "1": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
        "2": {"class_type": "LoadVideo", "inputs": {"file": "b.mp4"}},
        "3": {"class_type": "LoadAudio", "inputs": {"audio": "c.wav"}},
        # 连线形态不是文件名,必须跳过(否则会拿 ["1", 0] 去找文件)
        "4": {"class_type": "LoadImage", "inputs": {"image": ["1", 0]}},
        "5": {"class_type": "KSampler", "inputs": {"seed": 1}},
    }
    out = bridge_client.BridgeClient.pack_input_images(wf, [str(tmp_path)])
    assert [o["name"] for o in out] == ["a.png", "b.mp4", "c.wav"], out
    mimes = {o["name"]: o["image"].split(";", 1)[0] for o in out}
    assert mimes == {"a.png": "data:image/png", "b.mp4": "data:video/mp4",
                     "c.wav": "data:audio/x-wav"}, mimes


def test_routes_extract_input_names_covers_video_and_audio():
    """routes 那份(本地面板走的路径)与 client 同步覆盖视频/音频。"""
    ns = {"_INPUT_FILE_NODES": _input_file_nodes(ROOT / "routes.py")}
    pick = _extract_nested(ROOT / "routes.py", "_extract_input_file_name", ns)
    ns2 = {"_extract_input_file_name": pick, "print": lambda *a, **k: None}
    names = _extract_nested(ROOT / "routes.py", "_extract_input_image_names", ns2)
    got = names({
        "1": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
        "2": {"class_type": "LoadVideo", "inputs": {"file": "b.mp4"}},
        "3": {"class_type": "LoadAudio", "inputs": {"audio": "c.wav"}},
        "4": {"class_type": "LoadVideo", "inputs": {"file": ["1", 0]}},   # 连线,跳过
        "5": {"class_type": "LoadImage", "inputs": {"image": "clipspace/x.png"}},
        "6": {"class_type": "LoadVideo", "inputs": {"file": "refs/clip.mp4"}},
        "7": {"class_type": "KSampler", "inputs": {"seed": 1}},
    })
    # 子目录必须**收下**,不能静默跳过 —— 跳过后提交流程照常往下走,用户看到的是提交成功,
    # 实际少传了素材(2026-09-20 codex review 抓到的 P2)。越界的由 _read_input_as_b64 抛错拦。
    assert got == ["a.png", "b.mp4", "c.wav", "clipspace/x.png", "refs/clip.mp4"], got


def test_container_id_is_not_baked_into_the_snapshot():
    """容器指纹只能在 snap=False 的钩子里掷,绝不能在模块级或 boot() 里生成。

    开内存快照时 `@modal.enter(snap=True)` 的 boot() 跑在**快照之前**,那时生成的值会被
    烤进快照 —— 所有从同一份快照恢复出来的容器共享同一个指纹,日志看着像热复用其实是
    不同容器。**假证据比没有证据更糟**:它会让人对着日志得出反的结论。
    (2026-09-20 加指纹时的设计约束;配置里 enable_snapshot 默认就是开的。)"""
    import ast
    src = (ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    # 模块级不许有 _CONTAINER_ID = <计算出来的值>,只能是空串常量
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_CONTAINER_ID" for t in n.targets):
            assert isinstance(n.value, ast.Constant) and n.value.value == "", \
                "模块级就把指纹算出来了 —— 会被烤进内存快照"

    # 掷指纹的调用不能出现在 _worker_boot 里(那是 snap=True 阶段)
    boot = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "_worker_boot")
    assert "_new_container_id" not in ast.get_source_segment(src, boot), \
        "_worker_boot 是 snap=True 阶段,在那里掷指纹会进快照"


def test_container_id_is_rolled_before_the_snapshot_early_return():
    """掷指纹必须排在 _worker_ensure_alive 那句 `if not _SNAPSHOT: return` 之前。

    排在后面的话,**关快照时永远不会掷** —— 而关快照恰恰是最需要靠指纹分辨冷热的场景
    (没有快照就没有恢复,每个容器都是真冷启)。这条和 deploy 那个「取上次 tag 必须早于
    cfg.update」是同一类:顺序错了功能就永远不触发,而测试不看顺序就发现不了。"""
    import ast
    src = (ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "_worker_ensure_alive")
    body = ast.get_source_segment(src, fn)
    roll = body.index("_new_container_id(")
    early = body.index("if not _SNAPSHOT:")
    assert roll < early, "掷指纹晚于 _SNAPSHOT 早返回,关快照时永远不会执行"


def test_container_id_changes_per_container_and_is_stable_within_one():
    """真跑一遍抠出来的两个函数,各自的契约分开验(隔离执行时它们不共享全局,不能串起来测)。"""
    import uuid as _uuid
    MOD = ROOT / "modal_app" / "modal_app.py"

    roll = _extract_nested(MOD, "_new_container_id", {"uuid": _uuid, "_CONTAINER_ID": ""})
    a, b = roll(), roll()
    assert a != b, "每次掷必须是新值,否则换容器看不出来"
    assert len(a) == 8 and all(c in "0123456789abcdef" for c in a), a
    assert roll.__globals__["_CONTAINER_ID"] == b, "掷完必须写回全局,否则 _container_id 取不到"

    # 已掷过 → 原样返回,不重掷(同一容器内必须稳定)
    get = _extract_nested(MOD, "_container_id",
                          {"_CONTAINER_ID": "abcd1234", "_new_container_id": lambda: "FRESH"})
    assert get() == "abcd1234" and get() == "abcd1234"
    # 没掷过 → 惰性补一个(兜底,正常路径不会走到)
    get2 = _extract_nested(MOD, "_container_id",
                           {"_CONTAINER_ID": "", "_new_container_id": lambda: "FRESH"})
    assert get2() == "FRESH"


def test_job_records_the_card_it_actually_ran_on():
    """gpu 字段是候选列表(H100→A100-80GB),不是实际卡型;同 seed 对比、性能归因都要知道到底跑在哪张卡上
    (sm80 / sm90 走不同 attention kernel,2026-09-28 comfyagent 同 seed 两单 26.8 dB 查不下去)。"""
    import ast
    src = MODAL_APP.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for n in tree.body:   # 同容器指纹:模块级只能是空串,否则会被烤进快照
        if isinstance(n, ast.Assign) and any(isinstance(x, ast.Name) and x.id == "_GPU_NAME" for x in n.targets):
            assert isinstance(n.value, ast.Constant) and n.value.value == ""
    def fn(name):
        return next(x for x in ast.walk(tree) if isinstance(x, ast.FunctionDef) and x.name == name)
    boot = ast.get_source_segment(src, fn("_worker_boot"))
    assert "_detect_gpu_name" not in boot and "_gpu_name" not in boot, "snap=True 阶段探测会被烤进快照"
    alive = ast.get_source_segment(src, fn("_worker_ensure_alive"))
    assert alive.index("_detect_gpu_name(") < alive.index("if not _SNAPSHOT:"), "关快照时永远不会探测"
    run = code_only(ast.get_source_segment(src, fn("_worker_run")))
    i = run.index('"status": "running"')
    assert '"gpu_actual"' in run[i:i + 400], "running 记录里没有实际卡型"

    det = _extract_nested(MODAL_APP, "_detect_gpu_name", {"_GPU_NAME": "", "subprocess": types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(stdout="NVIDIA A100-SXM4-80GB\n"))})
    assert det() == "NVIDIA A100-SXM4-80GB" and det.__globals__["_GPU_NAME"] == "NVIDIA A100-SXM4-80GB"

    def no_smi(*a, **k):
        raise FileNotFoundError("nvidia-smi")
    det_cpu = _extract_nested(MODAL_APP, "_detect_gpu_name", {"_GPU_NAME": "", "subprocess": types.SimpleNamespace(
        run=no_smi)})
    assert det_cpu() == "", "CPU 容器没有 nvidia-smi,返回空串而不是抛"


def test_job_start_log_carries_container_and_call_id():
    """job 起跑那行必须同时带 container= 和 call= —— 少任一个都归不了因。
    ⚠ 断言打在真代码上(挖掉注释):这两个串在注释里也出现过,不挖注释的话删掉真代码照样绿。"""
    body = code_only((ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8"))
    i = body.index('f"[bridge] job {job_id} start container=')
    seg = body[i:i + 200]
    assert "_container_id()" in seg, seg
    assert "modal.current_function_call_id()" in seg, seg


def test_upload_images_splits_subfolder_instead_of_stuffing_filename():
    """带子目录的素材必须拆成 subfolder 字段发,不能整串塞进 filename。

    ComfyUI 的 image_upload 是 open(join(input_dir, normpath(subfolder), filename)),
    而 makedirs 只建到 subfolder 那一层 —— filename 里带 "refs/" 时 input/refs/ 根本
    没被创建,open() 直接 FileNotFoundError → HTTP 500。
    (2026-09-20 codex review 对着 ComfyUI v0.34.6 server.py 复现。)"""
    import base64 as _b64
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _comfy_ws
    seen = []

    class _Resp:
        def raise_for_status(self): pass

    orig = _comfy_ws.requests.post
    _comfy_ws.requests.post = lambda url, files=None, timeout=None: (
        seen.append(files) or _Resp())
    try:
        uri = "data:video/mp4;base64," + _b64.b64encode(b"x").decode()
        r = _comfy_ws.upload_images([{"name": "refs/clip.mp4", "image": uri},
                                     {"name": "plain.png", "image": uri}])
    finally:
        _comfy_ws.requests.post = orig
    assert r["status"] == "success", r
    assert seen[0]["image"][0] == "clip.mp4", f"filename 里还带着目录: {seen[0]['image'][0]}"
    assert seen[0]["subfolder"][1] == "refs", seen[0]
    assert seen[1]["image"][0] == "plain.png"
    assert "subfolder" not in seen[1], "根目录素材不该带 subfolder 字段"


def test_upload_images_rejects_path_escape():
    """越界自己也要挡:ComfyUI 有 commonpath 兜底,但 name 来自调用方提交的工作流,
    不该把唯一的边界检查外包给对端。"""
    import base64 as _b64
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _comfy_ws
    uri = "data:image/png;base64," + _b64.b64encode(b"x").decode()
    for evil in ("../../etc/passwd", "/etc/shadow", "a/../../b.png"):
        r = _comfy_ws.upload_images([{"name": evil, "image": uri}])
        assert r["status"] == "error", f"没挡住: {evil}"
        assert "非法" in str(r["details"]), r


MODAL_APP = ROOT / "modal_app" / "modal_app.py"


def _status_ns(job_state, worker_timeout=1200):
    """status_endpoint 的桩全局:它现在要判「worker 是否已被 Modal 杀掉」,依赖 _stale_reason。"""
    import time as _t
    stale = _extract_nested(MODAL_APP, "_stale_reason",
                            {"WORKER_TIMEOUT": worker_timeout, "_STALE_GRACE_S": 120,
                             "_QUEUE_STALE_S": 6 * 3600})
    import re as _re
    safe = _re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
    eff = _extract_nested(MODAL_APP, "_effective", {"_stale_reason": stale})
    return {"job_state": job_state, "_check": lambda k: None, "time": _t, "_stale_reason": stale,
            "_effective": eff,
            "_safe_job_id": lambda j: isinstance(j, str) and bool(safe.match(j)) and ".." not in j}


# ── #9 ComfyUI tag 回落 ─────────────────────────────────────────────────────
def test_tag_resolution_never_falls_back_to_stale_default_on_network_failure():
    """拉不到 tag 列表时不能退回写死的 v0.22.0:那个版本不支持 H3、新节点全部导入失败,
    而部署 rc=0、只多一行 ⚠ —— 一次网络抖动就让云端大面积坏掉(2026-09-23 review)。"""
    tag, note = node_sync.resolve_comfyui_tag("0.34.6", [], prev_tag="v0.34.2")
    assert tag == "v0.34.6", f"本机版本已知时应直接用它,实际 {tag}"
    assert "拉不到" in note
    tag, _ = node_sync.resolve_comfyui_tag("", [], prev_tag="v0.34.2")
    assert tag == "v0.34.2", "本机版本未知时应沿用上次部署的 tag"
    tag, _ = node_sync.resolve_comfyui_tag("", [], prev_tag="")
    assert tag == node_sync.DEFAULT_COMFYUI_TAG, "两者都没有才用默认值"
    # 正常路径不受影响
    assert node_sync.resolve_comfyui_tag("0.34.6", ["v0.34.6", "v0.35.0"])[0] == "v0.34.6"


# ── #13 凭据:脱敏一处、持久化、CLI 不轮换 key ─────────────────────────────
def test_public_config_strips_every_secret_including_hf_and_civitai():
    """脱敏只有一份清单。以前 GET/POST /config 各维护一份 pop 列表,加字段要改两处,漏一处就泄漏。"""
    cfg = {k: f"SECRET-{k}" for k in contract.SECRET_CONFIG_FIELDS}
    cfg.update(gpu_tier="auto", local_node_reqs_deployed_hash="h")
    out = contract.public_config(cfg)
    leaked = [k for k, v in out.items() if isinstance(v, str) and v.startswith("SECRET-")]
    assert not leaked, f"凭据回吐到了浏览器: {leaked}"
    assert "hf_token" in contract.SECRET_CONFIG_FIELDS and "civitai_token" in contract.SECRET_CONFIG_FIELDS
    assert out["has_hf_token"] is True and out["has_civitai_token"] is True
    assert "local_node_reqs_deployed_hash" not in out and out["gpu_tier"] == "auto"


def test_deploy_reuses_stored_hf_and_civitai_tokens():
    """secret create 用的是 --force(整份替换)。HF/Civitai 以前只从请求体取、从不持久化,
    而面板根本不发这两个字段 —— 点一次「推送到云端」就把 deploy.py 配过的 token 抹掉。"""
    body = code_only((ROOT / "routes.py").read_text(encoding="utf-8"))
    assert 'or cfg.get("hf_token", "")' in body and 'or cfg.get("civitai_token", "")' in body
    assert '"hf_token": hf_token,' in body and '"civitai_token": civitai_token,' in body


def test_bridge_cli_deploy_reuses_plugin_bridge_key_instead_of_rotating():
    """没有 cli.json 的机器上跑 bridge_cli deploy,曾经新生成一把 BRIDGE_API_KEY 并 --force 覆盖
    Secret —— 插件 config 里那把随即失效,所有请求 401。必须先复用插件 config 里的 key。"""
    body = code_only((ROOT / "bridge_cli.py").read_text(encoding="utf-8"))
    i = body.index("bridge_key = (plugin.get(")
    seg = body[i:body.index(")", body.index("gen_bridge_key()", i)) + 1]
    assert 'plugin.get("bridge_api_key")' in seg, f"没有复用插件 config 里的 key: {seg!r}"
    # 同一个 app 时插件的 key 必须**最先**被用 —— 过时的 cli.json key 排在前面会 --force 覆盖 Secret,
    # 插件照样全部 401(2026-09-24 review:第一版顺序写反了)。
    assert seg.index('plugin.get("bridge_api_key")') < seg.index('saved.get("key")') \
        < seg.index("gen_bridge_key()"), f"优先级必须是 插件 → cli.json → 新生成: {seg!r}"


# ── #3 取消要让 ComfyUI 停下 ────────────────────────────────────────────────
def test_interrupt_comfy_clears_queue_before_interrupting():
    """顺序必须是先清队列再中断 —— 反过来,中断那一刻下一个排队的 prompt 会立刻开跑。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _comfy_ws
    calls = []
    orig = _comfy_ws.requests.post
    ok = types.SimpleNamespace(raise_for_status=lambda: None)
    _comfy_ws.requests.post = lambda url, json=None, timeout=None: (calls.append((url, json)), ok)[1]
    try:
        _comfy_ws.interrupt_comfy()
    finally:
        _comfy_ws.requests.post = orig
    assert [u.rsplit("/", 1)[-1] for u, _ in calls] == ["queue", "interrupt"], calls
    assert calls[0][1] == {"clear": True}


def test_worker_run_interrupts_comfy_on_cancellation_and_failure():
    """取消走 Modal 的 InputCancellation,它是 BaseException —— `except Exception` 接不住。
    以前没有 BaseException 分支,ComfyUI 子进程接着跑被取消的 prompt,暖容器的下一单排在它后面,
    用户为已取消的任务付全部剩余 GPU 时间(2026-09-23 review)。"""
    import ast
    src = MODAL_APP.read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "_worker_run")
    # 只看「带 BaseException 分支」的那个主 try —— _worker_run 里还嵌着 _on_progress 等函数,
    # 它们各有 except Exception: pass,按类型名收集会互相覆盖。
    main = next((t for t in ast.walk(fn) if isinstance(t, ast.Try) and any(
        isinstance(h.type, ast.Name) and h.type.id == "BaseException" for h in t.handlers)), None)
    assert main is not None, "缺 except BaseException:取消时 ComfyUI 不会被中断"
    handlers = {h.type.id: ast.get_source_segment(src, h)
                for h in main.handlers if isinstance(h.type, ast.Name)}
    for kind in ("BaseException", "Exception"):
        assert "interrupt_comfy()" in handlers[kind], f"except {kind} 分支没有中断 ComfyUI"


# ── #12 进度拆到独立键 ─────────────────────────────────────────────────────
def test_progress_never_rewrites_the_whole_job_entry():
    """_on_progress 读改写整条状态会和 cancel 竞态,把 cancelled 覆盖回 running。只能写独立键。"""
    import ast
    src = MODAL_APP.read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "_on_progress")
    body = code_only(ast.get_source_segment(src, fn))
    assert 'job_state[f"{job_id}:progress"]' in body
    assert "job_state[job_id] =" not in body, "进度写入又碰了整条状态,会和 cancel 竞态"


def test_status_serves_progress_from_its_own_key():
    import time as _t
    state = {"j": {"status": "running", "started_at": _t.time()},
             "j:progress": {"step": 3, "total": 20}}
    out = _load_endpoint("status_endpoint", _status_ns(state))("j")
    assert out["progress"] == {"step": 3, "total": 20}, out
    state["j"] = {"status": "cancelled", "completed_at": _t.time()}
    out = _load_endpoint("status_endpoint", _status_ns(state))("j")
    assert "progress" not in out, "非 running 不该带进度"


def test_sweep_drops_the_progress_key_too():
    import time as _t
    state = {"j": {"status": "completed", "completed_at": _t.time() - 7200},
             "j:call": "fc-1", "j:progress": {"step": 1}}
    sweep = _load_sweep(state, lambda path, recursive=False: None)
    sweep()
    assert state == {}, f"独立键成了孤儿: {state}"


# ── #4 worker 被 Modal 杀掉后状态不能永远 running ──────────────────────────
def test_status_declares_killed_worker_failed_after_timeout():
    """超时 / OOM / 崩溃时容器里什么都执行不了,没人写终态。以前永远 running:前端空等后报错因,
    CLI/MCP 等满 3600s,条目和产物永不回收。超过 worker 超时上限就判死。"""
    import time as _t
    now = _t.time()
    state = {"dead": {"status": "running", "started_at": now - 1200 - 200},
             "slow": {"status": "running", "started_at": now - 1000},
             "queued": {"status": "queued", "started_at": now - 99999}}
    fn = _load_endpoint("status_endpoint", _status_ns(state, worker_timeout=1200))
    r = fn("dead")
    assert r["status"] == "failed" and "强杀" in r["error"], r
    assert state["dead"]["status"] == "failed", "必须写回,否则 GC 永远收不掉"
    assert fn("slow")["status"] == "running", "还在超时上限内的不能误判"
    assert fn("queued")["status"] == "queued", "排队不计费,不按超时判死"


def test_sweep_collects_killed_workers_instead_of_keeping_them_forever():
    import time as _t
    state = {"dead": {"status": "running", "started_at": _t.time() - 99999}}
    removed = []
    sweep = _load_sweep(state, lambda path, recursive=False: removed.append(path))
    sweep.__globals__["_stale_reason"] = _extract_nested(
        MODAL_APP, "_stale_reason", {"WORKER_TIMEOUT": 1200, "_STALE_GRACE_S": 120,
                                     "_QUEUE_STALE_S": 6 * 3600})
    sweep()
    assert removed == ["_outputs/dead"] and state == {}, (removed, state)


# ── #6 结果写回:总量预算 + 最后一道兜底 ───────────────────────────────────
def test_inline_outputs_spill_to_volume_past_the_total_budget(monkeypatch):
    """逐文件阈值没有总量:16 张 7MB 的图每张都走 base64,合计 ~150MB 写 Dict 时 RequestSizeError,
    状态卡 running、产物拿不到。超过总预算的后续产物改走 Volume。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import io
    import _comfy_ws
    blob = b"x" * 1000
    monkeypatch.setattr(_comfy_ws, "get_image_data", lambda *a: blob)
    monkeypatch.setattr(_comfy_ws, "_VOL_THRESHOLD", 10_000)          # 单个都不超
    monkeypatch.setattr(_comfy_ws, "_INLINE_TOTAL_BUDGET", 2_500)     # 只容得下 2 个
    monkeypatch.setattr(_comfy_ws.os, "makedirs", lambda *a, **k: None)
    monkeypatch.setattr(_comfy_ws, "open", lambda *a, **k: io.BytesIO(), raising=False)
    refs = [{"filename": f"o{i}.png", "subfolder": "", "type": "output",
             "node_id": "9", "key": "images"} for i in range(4)]
    images, errors = _comfy_ws.materialize_desktop_outputs(refs, "job1")
    assert not errors, errors
    inline = [i for i in images if "data_base64" in i]
    spilled = [i for i in images if "volume_path" in i]
    assert len(inline) == 2 and len(spilled) == 2, (len(inline), len(spilled))


def test_final_completed_write_cannot_leave_the_job_running():
    """写 completed 那句以前在 try 外:一抛异常,没人写终态,状态卡在 running。"""
    body = code_only(MODAL_APP.read_text(encoding="utf-8"))
    i = body.index("        job_state[job_id] = done\n")
    assert body[:i].rstrip().endswith("try:"), "最后的写回必须包在 try 里"


# ── #7 下载永不删,删除走确认后的 ack ───────────────────────────────────────
def test_fetch_only_deletes_on_explicit_ack():
    """以前 delete=1 在响应交给 ingress 之后就删,不等客户端收完 —— 断线时付费产物彻底丢失。"""
    import ast
    src = MODAL_APP.read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "fetch_endpoint")
    seg = code_only(ast.get_source_segment(src, fn))
    assert "BackgroundTask" not in seg, "下载路径又挂上了删除任务"
    removes = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
               and ast.get_source_segment(src, n).startswith("os.remove")]
    assert removes, "ack 分支里应当有删除"
    ack_if = next(n for n in ast.walk(fn) if isinstance(n, ast.If)
                  and isinstance(n.test, ast.Name) and n.test.id == "ack")
    inside = {id(x) for x in ast.walk(ack_if)}
    assert all(id(r) in inside for r in removes), "有删除落在 ack 分支之外"


def test_bridge_client_acks_only_after_every_output_is_on_disk(tmp_path):
    """ack 要等**这个任务的全部产物**都落盘并校验之后才发。

    逐文件 ack 的话,后面某个文件断线失败,重试时前面已被删的文件 404,整个任务再也取不全
    (2026-09-24 review)。大小对不上的那个文件更是绝不能 ack。"""
    import io
    import bridge_client as bc
    c = bc.BridgeClient("https://ws--comfyui-bridge", "k")
    urls, acks = [], []

    class _Resp:
        def __init__(self, body, clen):
            self.b, self.headers = io.BytesIO(body), {"Content-Length": str(clen)}
        def read(self, n): return self.b.read(n)
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def run(clens):
        urls.clear()
        acks.clear()
        it = iter(clens)
        orig = bc._open_http
        bc._open_http = lambda req, timeout=None: (urls.append(req.full_url), _Resp(b"abc", next(it)))[1]
        c._req = lambda url, body, timeout: acks.append(url) or {}
        state = {"status": "completed", "id": "j", "images": [
            {"filename": "a.mp4", "volume_path": "_outputs/j/a.mp4"},
            {"filename": "b.wav", "volume_path": "_outputs/j/b.wav"}]}
        try:
            # 每次用新目录:同一任务取回成功后再取同一目录,会按回执直接返回(2026-10-05 起),测不到下载
            out = tmp_path / ("out_" + "_".join(map(str, clens)))
            return c.download_outputs(state, str(out), delete_remote=True)
        finally:
            bc._open_http = orig

    run([3, 3])
    assert all("delete" not in u for u in urls), "下载请求不能再让云端删"
    assert len(acks) == 2 and all("ack=1" in u for u in acks), acks

    try:
        run([3, 999])      # 第二个文件大小对不上
        assert False, "大小不符必须报错"
    except bc.BridgeError:
        pass
    assert acks == [], f"有文件没取成功,就一个都不能 ack(否则重试时前面的 404): {acks}"


# ── #1 节点清单:多机取并集、永不互删 ──────────────────────────────────────
def test_complete_baked_entries_prefers_cloud_manifest():
    """云端只报名字时,以前只用本机清单补 url —— 别的机器加的节点被填成空 url,出口丢弃,
    下次部署从镜像里删掉。云端 manifest 是镜像实际装的那份,优先用它。"""
    local = {"A": {"name": "A", "url": "https://x/A", "commit": "old"}}
    manifest = [{"name": "A", "url": "https://x/A", "commit": "new"},
                {"name": "X", "url": "https://x/X", "commit": "c"}]
    out = {e["name"]: e for e in node_sync.complete_baked_entries(["A", "X", "Z"], local, manifest)}
    assert out["X"]["url"] == "https://x/X", "别的机器加的节点必须拿到 url,否则会被丢"
    assert out["A"]["commit"] == "new", "云端 manifest 优先于本机「上次部署」的记录"
    assert out["Z"]["url"] == "", "两边都没有才留空"


def test_reconcile_adds_back_cloud_only_nodes_and_never_removes(tmp_path, monkeypatch):
    """插件被 Manager 重装、本机清单丢了 → 一次部署清空云端全部节点。部署前并回,只加不删。"""
    import health_client as hc
    monkeypatch.setattr(node_sync, "DATA_FILE", tmp_path / "_custom_nodes_data.py")
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: {"has_git": False})
    node_sync.write_baked_nodes([{"name": "local_only", "url": "https://x/L", "commit": "1"}])
    manifest = [{"name": "cloud_only", "url": "https://x/C", "commit": "2"},
                {"name": "local_only", "url": "https://x/L", "commit": "1"}]
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes",
                        lambda cfg: (["cloud_only", "local_only"], manifest))
    assert node_sync.reconcile_baked_with_cloud({}).added == ["cloud_only"]
    assert {n["name"] for n in node_sync.read_baked_nodes()} == {"local_only", "cloud_only"}

    def not_deployed(cfg):
        raise hc.HealthUnavailable("not_deployed", "404")
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", not_deployed)
    assert node_sync.reconcile_baked_with_cloud({}).added == [], "全新部署(404):没有可保护的,照常部署"


def test_reconcile_protects_nodes_even_when_the_cloud_is_too_old_to_report_sources(tmp_path, monkeypatch):
    """云端 < 0.8.48 没有 manifest —— Registry 的 latest 还是 0.7.9,所有从 Registry 升级的用户
    第一次部署都是这种云端(2026-09-24 review)。本机装着的用本机 git 补;补不出来的必须中止部署。"""
    monkeypatch.setattr(node_sync, "DATA_FILE", tmp_path / "_custom_nodes_data.py")
    node_sync.write_baked_nodes([])
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes",
                        lambda cfg: (["installed_here", "gone_everywhere"], None))
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: (
        {"has_git": True, "url": "https://x/installed_here", "commit": "c"} if name == "installed_here"
        else {"has_git": False}))
    try:
        node_sync.reconcile_baked_with_cloud({})
        assert False, "补不出来源的节点必须让部署中止,不能静默删掉"
    except node_sync.DeployBlocked as e:
        assert "gone_everywhere" in str(e)
    assert node_sync.read_baked_nodes() == [], "中止时不能半途写清单"


def test_reconcile_blocks_when_the_cloud_is_unreadable_and_the_local_list_is_empty(tmp_path, monkeypatch):
    """以前把 401、超时统统当「拿不到」,保护静默跳过(review #14)。读不到云端 + 本机清单空,
    正是「插件重装丢了清单」的形态,贸然部署就清空云端 —— 必须中止。本机有清单则照常。"""
    import health_client as hc
    monkeypatch.setattr(node_sync, "DATA_FILE", tmp_path / "_custom_nodes_data.py")
    for kind in ("unauthorized", "unreachable", "http"):
        def boom(cfg, kind=kind):
            raise hc.HealthUnavailable(kind, kind)
        monkeypatch.setattr(node_sync, "fetch_cloud_nodes", boom)
        node_sync.write_baked_nodes([])
        try:
            node_sync.reconcile_baked_with_cloud({})
            assert False, f"{kind} + 本机清单为空,必须中止"
        except node_sync.DeployBlocked:
            pass
        node_sync.write_baked_nodes([{"name": "a", "url": "https://x/a", "commit": "1"}])
        assert node_sync.reconcile_baked_with_cloud({}).added == [], f"{kind} + 本机有清单:尽力而为,照常部署"

    # 404 = app 还没部署 / 已删:全新部署,本机清单为空是正常的(用户可能根本没有自定义节点)。
    # 把它也当「读不到」会把第一次部署挡死。
    def not_deployed(cfg):
        raise hc.HealthUnavailable("not_deployed", "404")
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", not_deployed)
    node_sync.write_baked_nodes([])
    assert node_sync.reconcile_baked_with_cloud({}).added == [], "全新部署不能被挡"


def test_redacted_manifest_urls_are_never_copied_back(tmp_path, monkeypatch):
    """/health 会把带凭据的 url 脱敏;照抄脱敏后的地址,私有仓库下次就克隆失败。"""
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: {"has_git": False})
    out = node_sync.complete_baked_entries(
        ["priv"], {"priv": {"name": "priv", "url": "https://u:tok@x/priv", "commit": "1"}},
        [{"name": "priv", "url": "https://x/priv", "commit": "1", "url_redacted": True}])
    assert out[0]["url"] == "https://u:tok@x/priv", "脱敏条目应退回本机清单里的完整地址"


def test_every_deploy_path_aborts_on_unresolvable_nodes():
    for f, n in (("routes.py", 2), ("bridge_cli.py", 1), ("deploy.py", 1)):
        body = code_only((ROOT / f).read_text(encoding="utf-8"))
        assert body.count("except node_sync.DeployBlocked") == n, f"{f} 没有在 DeployBlocked 时中止部署"


def test_every_deploy_path_reconciles_before_deploying():
    """/deploy、/sync_local_nodes 自动重部署、bridge_cli、deploy.py 都拿本机清单当全局清单部署,
    四处都必须先并回。只有 /sync_nodes 例外 —— 它执行的是显式计划(含面板里有意的 prune)。"""
    import re as _re
    for f, n in (("routes.py", 2), ("bridge_cli.py", 1), ("deploy.py", 1)):
        body = code_only((ROOT / f).read_text(encoding="utf-8"))
        got = len(_re.findall(r"\breconcile_baked_with_cloud\b", body))
        assert got == n, f"{f} 部署前没有并回云端独有的节点(期望 {n} 处,实际 {got})"
    # /sync_nodes 执行的是显式计划(可能含面板里有意的 prune),不能在那里并回
    routes = (ROOT / "routes.py").read_text(encoding="utf-8")
    i = routes.index('@routes.post("/modal_bridge/sync_nodes")')
    seg = code_only(routes)[i:routes.index("@routes.", i + 10)]
    assert "reconcile_baked_with_cloud" not in seg, "/sync_nodes 里并回会让有意的删除永远删不掉"


# ── P2 #5 模型子目录 ────────────────────────────────────────────────────────
def test_model_relpath_keeps_subdirs_and_rejects_escapes():
    f = modal_volume.model_relpath
    assert f("SDXL/sd_xl_base.safetensors") == "SDXL/sd_xl_base.safetensors"
    assert f("SDXL\\sd_xl_base.safetensors") == "SDXL/sd_xl_base.safetensors", "反斜杠按分隔符"
    assert f("./a//b.safetensors") == "a/b.safetensors"
    for bad in ("../x.safetensors", "/etc/passwd", "a/../../b", "", None):
        assert f(bad) is None, f"没挡住: {bad!r}"


def test_listdir_names_recurses_and_keeps_relative_paths():
    """实查过真实 Volume:recursive 返回完整卷路径 models/<type>/...,目录也作为条目出现。"""
    from types import SimpleNamespace as NS
    FILE, DIR = NS(name="FILE"), NS(name="DIRECTORY")
    vol = NS(listdir=lambda path, recursive=False: [
        NS(path="models/checkpoints/flat.safetensors", type=FILE),
        NS(path="models/checkpoints/SDXL", type=DIR),
        NS(path="models/checkpoints/SDXL/base.safetensors", type=FILE),
    ] if recursive else [NS(path="models/checkpoints/flat.safetensors", type=FILE)])
    got = modal_volume._listdir_names(vol, "checkpoints")
    assert got == {"flat.safetensors", "SDXL/base.safetensors"}, got


def test_check_models_does_not_treat_flattened_copy_as_present(monkeypatch, tmp_path):
    """工作流引用 SDXL/x,Volume 上只有被拍平的 x —— 云端 ComfyUI 找不到 SDXL/x。
    以前按 basename 判「已齐」,这个工作流就永远跑不通(先烧约 43s GPU 才失败)。"""
    local = tmp_path / "x.safetensors"
    local.write_bytes(b"w")
    monkeypatch.setattr(modal_volume, "volume_files_by_type",
                        lambda cfg, types: {"checkpoints": {"x.safetensors"}})
    monkeypatch.setattr(modal_volume, "file_in_progress", lambda p, **k: False)
    r = modal_volume.check_models({}, [{"type": "checkpoints", "filename": "SDXL/x.safetensors"}],
                                  lambda t, fn: local)
    assert not r["present"], f"拍平的同名文件被当成了已存在: {r['present']}"
    assert [m["filename"] for m in r["missing_local"]] == ["SDXL/x.safetensors"], \
        "上传目标必须保留子目录,否则云端路径和工作流对不上"


def test_upload_models_validates_remote_path_before_putting():
    """/sync_models 完全信任请求体,upload_models 是远端路径唯一的闸。"""
    import ast
    src = (ROOT / "modal_volume.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "upload_models")
    body = code_only(ast.get_source_segment(src, fn))
    assert body.index("model_relpath(") < body.index("put_file("), "远端路径没校验就写了"


# ── P2 #8 部署收尾不冲掉并发改动 ───────────────────────────────────────────
def test_merge_after_deploy_keeps_changes_made_during_the_deploy():
    """部署要跑 3-5 分钟,这期间用户切的 GPU 档位、别的请求生成的 capability 不能被冲掉。"""
    base = {"gpu_tier": "auto", "comfyui_tag": "v1"}
    ours = {"gpu_tier": "auto", "comfyui_tag": "v2"}
    theirs = {"gpu_tier": "top", "comfyui_tag": "v1", "local_api_capability": "cap-made-meanwhile"}
    out = contract.merge_after_deploy(base, ours, theirs)
    assert out["gpu_tier"] == "top", "部署期间用户切的档位被冲掉了"
    assert out["comfyui_tag"] == "v2", "部署自己的结果必须写进去"
    assert out["local_api_capability"] == "cap-made-meanwhile", "部署不管的字段必须原样保留"
    assert contract.merge_after_deploy({"gpu_tier": "auto"}, {"gpu_tier": "cheap"},
                                       {"gpu_tier": "auto"})["gpu_tier"] == "cheap"


def test_merge_after_deploy_never_keeps_a_key_the_cloud_does_not_have():
    """两个并发的首次部署(双击 / 两个 tab)各生成一把 key:A 写 Secret=K1 存 K1,B 再 --force 写
    Secret=K2。第一版合并时对所有字段「别处改过就以别处为准」,保留了 K1 —— config 与 Secret 不一致,
    之后所有请求 401(2026-09-24 review)。定义「刚部署出去的东西」的字段必须用部署的值。"""
    out = contract.merge_after_deploy(
        {"bridge_api_key": ""}, {"bridge_api_key": "K2", "modal_token_secret": "S2"},
        {"bridge_api_key": "K1", "modal_token_secret": "S1"})
    assert out["bridge_api_key"] == "K2" and out["modal_token_secret"] == "S2", out


def test_deploy_writes_config_through_the_merge_not_the_stale_snapshot():
    routes = (ROOT / "routes.py").read_text(encoding="utf-8")
    i = routes.index("# 4) 写本地 config")
    seg = code_only(routes)[i:i + 600]
    assert "merge_after_deploy(" in seg and "load_config()" in seg, seg
    assert "save_config(cfg)" not in seg, "又把部署开始时的快照整份写回了"


# ── P2 #15 未跟踪文件只看源码 ──────────────────────────────────────────────
def test_worktree_dirty_ignores_runtime_junk_but_catches_uncommitted_code(tmp_path):
    """只豁免**已知的运行时垃圾**,其余未跟踪文件都算改动。

    0.8.48 改成「只有源码才算」方向反了:用户往节点里加的 .json 预设、.txt 通配词会被判干净,
    云端 clone 里没有它们,静默出错(2026-09-24 review)。误判 dirty 最多多传一次包,误判干净是静默出错。"""
    import shutil
    import subprocess as sp
    def git(*a):
        sp.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (tmp_path / "node.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-qm", "init")
    assert node_sync.worktree_dirty(tmp_path) is False

    (tmp_path / "run.log").write_text("log")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "blob.bin").write_bytes(b"x")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "m.pyc").write_bytes(b"x")
    (tmp_path / ".DS_Store").write_bytes(b"x")
    assert node_sync.worktree_dirty(tmp_path) is False, "日志 / 缓存 / 字节码不该算改动"

    for f in ("presets/my_style.json", "wildcards/foo.txt", "new_helper.py"):
        (tmp_path / f).parent.mkdir(exist_ok=True)
        (tmp_path / f).write_text("x")
        assert node_sync.worktree_dirty(tmp_path) is True, f"用户新加的 {f} 必须算改动"
        (tmp_path / f).unlink()
    shutil.rmtree(tmp_path / "presets")
    shutil.rmtree(tmp_path / "wildcards")
    assert node_sync.worktree_dirty(tmp_path) is False

    (tmp_path / "node.py").write_text("x = 2\n")
    assert node_sync.worktree_dirty(tmp_path) is True, "已跟踪文件的任何改动照旧算"


# ── P3 #10 GC 不再每次 /run 全量拉两遍 ─────────────────────────────────────
class _CountingDict(dict):
    """记录 items() 被调了几次 —— 每调一次就是把整个 Dict(含 base64 产物)拉一遍。"""
    pulls = 0

    def items(self):
        type(self).pulls += 1
        return super().items()


def test_sweep_pulls_the_dict_once_even_when_the_count_cap_kicks_in():
    import time as _time
    _CountingDict.pulls = 0
    state = _CountingDict({f"j{i}": {"status": "completed", "completed_at": _time.time() - i}
                           for i in range(5)})
    sweep = _load_sweep(state, lambda path, recursive=False: None, job_max=2)
    sweep()
    assert _CountingDict.pulls == 1, f"一次 sweep 拉了 {_CountingDict.pulls} 遍整个 Dict"
    assert len(state) == 2, f"数量兜底没生效: {sorted(state)}"


def test_sweep_is_throttled_per_container():
    """一串连续提交时,每次 /run 都全量拉一遍 Dict 会吃掉 run_endpoint 的超时。"""
    import time as _time
    _CountingDict.pulls = 0
    state = _CountingDict({"j": {"status": "completed", "completed_at": _time.time() - 99999}})
    sweep = _load_sweep(state, lambda path, recursive=False: None)
    sweep.__globals__["_SWEEP_EVERY_S"] = 60
    sweep.__globals__["_last_sweep"] = [0.0]
    sweep()
    sweep()
    sweep()
    assert _CountingDict.pulls == 1, f"60s 内扫了 {_CountingDict.pulls} 次"


def test_status_treats_non_job_keys_as_not_found():
    """拿 "<id>:call" 这类独立键当 job_id 查,以前 {**s} 对字符串展开直接 500。"""
    state = {"j:call": "fc-123", "j:progress": {"step": 1}}
    fn = _load_endpoint("status_endpoint", _status_ns(state))
    assert fn("j:call")["status"] == "not_found"


# ── P3 #11 async 路由里不许直接做阻塞 I/O ───────────────────────────────────
def test_async_routes_do_not_block_the_event_loop():
    """routes 跑在 ComfyUI 的事件循环里:同步做 git / Modal SDK / 读大文件 / 递归扫目录,
    期间 websocket 进度、别的请求、版本检查全部卡住 —— 注释里记过的「/version 6s 超时误判」
    就是这么来的(2026-09-23 review)。这类调用必须经 asyncio.to_thread。"""
    import ast
    import re as _re
    src = (ROOT / "routes.py").read_text(encoding="utf-8")
    blocking = _re.compile(r"^(node_sync\.(plan_node_sync)|local_nodes\.(list_volume_local_nodes|"
                           r"remove_volume_local_node|expected_digests|plan_local_uploads|"
                           r"upload_local_nodes)|_read_input_as_b64|resolver)$")
    offenders = []
    for fn in ast.walk(ast.parse(src)):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        # 嵌套的同步 def(交给线程跑的 work / do_upload / _sizes 之类)里面的调用不算
        nested = {id(n) for d in ast.walk(fn) if isinstance(d, (ast.FunctionDef, ast.Lambda))
                  for n in ast.walk(d)}
        for n in ast.walk(fn):
            if isinstance(n, ast.Call) and id(n) not in nested and blocking.match(ast.unparse(n.func)):
                offenders.append(f"{fn.name}:{n.lineno} {ast.unparse(n.func)}()")
    assert not offenders, "这些阻塞调用直接跑在事件循环里:\n  " + "\n  ".join(offenders)


# ── 0.8.52:review 0.8.48–0.8.51 的修复 ─────────────────────────────────────
def test_cancel_is_finalised_by_the_worker_itself():
    """cancel_endpoint 写的 cancelled 会被 worker 起跑 / 交付时的读改写覆盖,之后没人写终态 ——
    停在 running,22 分钟后被误报成「被 Modal 强杀、已计费」,而那是用户自己取消的(2026-09-24 review)。"""
    import ast
    src = MODAL_APP.read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "_worker_run")
    main = next(t for t in ast.walk(fn) if isinstance(t, ast.Try) and any(
        isinstance(h.type, ast.Name) and h.type.id == "BaseException" for h in t.handlers))
    h = next(h for h in main.handlers if isinstance(h.type, ast.Name) and h.type.id == "BaseException")
    seg = code_only(ast.get_source_segment(src, h))
    assert "InputCancellation" in seg and "_cancellation_outcome(" in seg, "取消分支没有落定终态"
    body = code_only(ast.get_source_segment(src, fn))
    i = body.index('if cur.get("status") in ("cancelled", "failed"):')
    assert i < body.index('"status": "running", "started_at"'), "起跑时会覆盖已到的取消 / 判死"


def test_stale_check_uses_the_timeout_the_job_started_with():
    """调小超时并重部署时,老部署上还在跑的长任务不能被新部署按新上限判死。"""
    import time as _t
    stale = _extract_nested(MODAL_APP, "_stale_reason", {"WORKER_TIMEOUT": 1200, "_STALE_GRACE_S": 120,
                                                        "_QUEUE_STALE_S": 6 * 3600})
    now = _t.time()
    long_job = {"status": "running", "started_at": now - 2000, "timeout_s": 3600}
    assert stale(long_job, now) == "", "按起跑时的 3600s 算它还活着"
    assert stale({"status": "running", "started_at": now - 2000}, now), "老条目没记超时就退回当前值"


def test_status_rejects_every_non_job_key():
    state = {"j:progress": {"step": 1, "total": 20}, "j:call": "fc-1"}
    fn = _load_endpoint("status_endpoint", _status_ns(state))
    for k in ("j:progress", "j:call"):
        assert fn(k)["status"] == "not_found", f"{k} 被当成了任务记录"


def test_health_redacts_credentials_in_node_urls():
    """/health 的 manifest 来自 git remote url,私有节点常带 token。bridge key 会给 AIGC Studio、
    MCP、导出的脚本 —— 凭据不能经 /health 外泄(2026-09-24 review)。依赖清单也不再经 /health。"""
    red = _extract_nested(MODAL_APP, "_redact_url", {})
    assert red("https://u:ghp_x@github.com/o/r.git") == ("https://github.com/o/r.git", True)
    assert red("https://ghp_x@github.com/o/r.git") == ("https://github.com/o/r.git", True)
    assert red("https://github.com/o/r.git") == ("https://github.com/o/r.git", False)
    import ast
    src = MODAL_APP.read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "health_endpoint")
    seg = code_only(ast.get_source_segment(src, fn))
    assert "_redact_url(" in seg, "manifest 没脱敏"
    assert "local_node_reqs" not in seg, "依赖行可能带 git+https://TOKEN@,不能经 /health 报"


def test_threshold_zero_still_means_everything_inline(monkeypatch):
    """阈值 0 的约定是「关闭、全部内联」。总量预算不能绕过它(2026-09-24 review)。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _comfy_ws
    monkeypatch.setattr(_comfy_ws, "get_image_data", lambda *a: b"x" * 1000)
    monkeypatch.setattr(_comfy_ws, "_VOL_THRESHOLD", 0)
    monkeypatch.setattr(_comfy_ws, "_INLINE_TOTAL_BUDGET", 10)
    refs = [{"filename": f"o{i}.png", "subfolder": "", "type": "output", "node_id": "9", "key": "images"}
            for i in range(3)]
    images, _ = _comfy_ws.materialize_desktop_outputs(refs, "job1")
    assert all("data_base64" in i for i in images), "阈值 0 时不该有任何产物走 Volume"


def test_inline_budget_setting_actually_reaches_the_container():
    """只在 deploy_env 里设不够 —— 不在 modal_image 的 .env 烤入清单里,容器里读不到,开关静默失效。"""
    img = code_only((ROOT / "modal_app" / "modal_image.py").read_text(encoding="utf-8"))
    assert '"MODAL_BRIDGE_INLINE_TOTAL_MB"' in img
    assert node_sync.deploy_env({})["MODAL_BRIDGE_INLINE_TOTAL_MB"] == "24"


def test_bridge_cli_never_overrides_plugin_deploy_settings_with_its_own_defaults():
    """CLI 部署到插件的 app 上时,拿自己的默认值会把云端静默退回 v0.30.2、换 Volume、关 sage。"""
    body = code_only((ROOT / "bridge_cli.py").read_text(encoding="utf-8"))
    for flag in ("--comfyui-tag", "--gpu", "--cheap-gpu", "--top-gpu", "--timeout-s", "--sage"):
        i = body.index(f'p.add_argument("{flag}"')
        assert "default=None" in body[i:body.index(")", i)], f"{flag} 的默认值会覆盖插件配置"
    # 2026-10-05:tag 不再走 pick(空串会落到 v0.22.0 兜底、也不认 pin),改为 --comfyui-tag >
    # 插件的 comfyui_tag_pin > 插件的 comfyui_tag > CLI 上次部署的,都没有就拒绝。行为测试见 test_fix_build.py
    assert '"comfyui_tag_pin"' in body and 'plugin.get("comfyui_tag")' in body
    assert '"modal_volume_name"' in body


def test_sync_models_script_uses_relative_paths_like_the_gui():
    body = code_only((ROOT / "sync_models.py").read_text(encoding="utf-8"))
    assert "relative_to(" in body and "f.name in existing" not in body


def test_deploy_paths_record_the_deployed_reqs_for_other_machines():
    body = code_only((ROOT / "routes.py").read_text(encoding="utf-8"))
    assert body.count("record_deployed_reqs,") == 3, "三条部署成功路径都要记下依赖清单"


# ── 0.8.53:review #12 实际状态、#14 共享的 /health 规则 ────────────────────
def test_queued_forever_is_eventually_declared_dead():
    """容器在 @modal.enter 就失败时 run() 根本不执行,状态永远 queued —— 不回收、Dict 一直涨、
    CLI / MCP 一直等(review #12)。判死线给得很宽:排队不计费,也可能只是在等 GPU。"""
    import time as _t
    stale = _extract_nested(MODAL_APP, "_stale_reason",
                            {"WORKER_TIMEOUT": 1200, "_STALE_GRACE_S": 120, "_QUEUE_STALE_S": 6 * 3600})
    now = _t.time()
    assert stale({"status": "queued", "queued_at": now - 7 * 3600}, now), "排队 7 小时应判死"
    assert stale({"status": "queued", "queued_at": now - 3600}, now) == "", "排队 1 小时可能只是等 GPU"


def test_cancel_on_a_dead_worker_answers_with_the_real_outcome():
    """去 cancel 一个早已结束的调用会报「取消失败」,前端据此提示「可能仍在计费」—— 正好说反。"""
    import time as _t
    cancels = []
    ns = _status_ns({"dead": {"status": "running", "started_at": _t.time() - 99999}})
    ns.update({"_CALL_PENDING": "pending", "_call_id": lambda j: "fc-dead",
               "modal": types.SimpleNamespace(FunctionCall=types.SimpleNamespace(
                   from_id=lambda cid: types.SimpleNamespace(cancel=lambda: cancels.append(cid)))),
               "_CANCEL_NOT_FOUND_WAIT_S": 3.0})
    ns["_release_stale_call"] = _extract_nested(MODAL_APP, "_release_stale_call", {
        "_call_id": lambda j: "fc-dead", "modal": ns["modal"], "print": lambda *a, **k: None})
    r = _load_endpoint("cancel_endpoint", ns)({"job_id": "dead", "auth_key": "k"})
    assert r["status"] == "failed" and r.get("cancel_noop"), r
    # 判死只是推断:抢占 / 内存错误时 Modal 会自动重试 input,重试可能还在排队(2026-09-26 review)
    assert cancels == ["fc-dead"], "要先真的取消一次原调用"
    assert ns["job_state"]["dead"]["status"] == "failed", "要写回,否则 GC 收不掉"


def test_run_treats_a_dead_prior_as_finished():
    """/run 以前把死任务当活的:对重复提交回 queued / running,而不是真实结局(失败)。"""
    import ast
    src = MODAL_APP.read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "run_endpoint")
    body = code_only(ast.get_source_segment(src, fn))
    assert body.index("_effective(prior") < body.index("if prior_status:")


def test_health_client_tells_why_it_could_not_read():
    """401、404、5xx、非 JSON 以前被一律当「拿不到」,调用方无从决定该继续还是该停(review #14)。"""
    import health_client as hc
    for status, body, kind in ((401, '{"error":"x"}', "unauthorized"), (404, "", "not_deployed"),
                               (502, "bad gateway", "http"), (200, "<html>", "unreachable"),
                               (200, "[1,2]", "unreachable")):
        try:
            hc.interpret(status, body)
            assert False, f"{status} {body!r} 应抛"
        except hc.HealthUnavailable as e:
            assert e.kind == kind, (status, body, e.kind)
    assert hc.interpret(200, '{"healthy": true}') == {"healthy": True}
    assert issubclass(hc.HealthUnavailable, RuntimeError), "调用方原来按 RuntimeError / Exception 接"


def test_every_health_reader_goes_through_the_shared_rules():
    """URL、鉴权头、状态码语义只许有一份。"""
    mc = code_only((ROOT / "modal_client.py").read_text(encoding="utf-8"))
    i = mc.index("async def health(")
    seg = mc[i:mc.index("async def ", i + 10)]
    assert "health_client.interpret(" in seg and "health_client.url(" in seg
    ns = code_only((ROOT / "node_sync.py").read_text(encoding="utf-8"))
    i = ns.index("def fetch_cloud_nodes(")
    assert "health_client.fetch(" in ns[i:ns.index("\ndef ", i + 10)]
    assert "-health.modal.run" not in ns, "node_sync 里又自己拼了一份 /health URL"


def test_comfyui_tag_pin_overrides_following_the_local_version():
    """本机 Desktop 还没出新版、云端要先升时用。没有钉,面板下一次部署会按本机版本把云端退回去。"""
    tag, note = node_sync.resolve_comfyui_tag("0.34.6", ["v0.34.6", "v0.37.2"], prev_tag="v0.37.2",
                                              pin="v0.37.2")
    assert tag == "v0.37.2", "钉住时必须用钉的版本,不能按本机 0.34.6 退回去"
    assert "comfyui_tag_pin" in note and "0.34.6" in note, "日志要写清是故意不一致、以及怎么恢复"
    assert node_sync.resolve_comfyui_tag("0.34.6", ["v0.34.6"], pin="")[0] == "v0.34.6", "不钉照常跟随"
    body = code_only((ROOT / "routes.py").read_text(encoding="utf-8"))
    assert 'pin=cfg.get("comfyui_tag_pin", "")' in body, "GUI 部署没把钉传进去"


# ── 0.8.55:review 0854 —— 排队判死要先放掉原调用、同名节点降级可见、重定向不带 key、中断查状态码 ──
def _fake_modal_calls(events, fail=False):
    def from_id(cid):
        def cancel():
            events.append(("cancel", cid))
            if fail:
                raise RuntimeError("rpc down")
        return types.SimpleNamespace(cancel=cancel)
    return types.SimpleNamespace(FunctionCall=types.SimpleNamespace(from_id=from_id))


def _release_fn(state, events, fail=False):
    call_id = _extract_nested(MODAL_APP, "_call_id", {"job_state": state, "_CALL_PENDING": "pending"})
    return _extract_nested(MODAL_APP, "_release_stale_call",
                           {"_call_id": call_id, "modal": _fake_modal_calls(events, fail),
                            "print": lambda *a, **k: None})


def test_release_cancels_every_judged_dead_call_and_never_raises():
    """判死只是推断:排队判死的可能还在队列里,执行超时判死的可能在等抢占重试(Modal 的 timeout
    按每次 attempt 计、不含排队)。正常终态不发 RPC。"""
    events = []
    rel = _release_fn({"j:call": "fc-1"}, events)
    assert rel("j", {"status": "completed"}) == "" and events == [], "正常终态不该发取消"
    for src in ("queued", "running"):
        events.clear()
        assert rel("j", {"status": "failed", "stale_from": src}) == "" and events == [("cancel", "fc-1")], src
    assert _release_fn({"j:call": "fc-1"}, [], fail=True)("j", {"stale_from": "queued"}), "取消失败要报出来"

    class NotFoundError(Exception):
        pass

    def gone(cid):
        def cancel():
            raise NotFoundError(f"No Function Call with ID '{cid}' found")
        return types.SimpleNamespace(cancel=cancel)
    rel_gone = _extract_nested(MODAL_APP, "_release_stale_call", {
        "_call_id": lambda j: "fc-old", "print": lambda *a, **k: None,
        "modal": types.SimpleNamespace(FunctionCall=types.SimpleNamespace(from_id=gone))})
    assert rel_gone("j", {"stale_from": "queued"}) == "", "查不到的调用(过了保留期)不会再开跑,当作已释放"

    def boom(j):
        raise ConnectionError("dict down")
    rel_boom = _extract_nested(MODAL_APP, "_release_stale_call", {
        "_call_id": boom, "print": lambda *a, **k: None, "modal": _fake_modal_calls([])})
    assert "ConnectionError" in rel_boom("j", {"stale_from": "queued"}), "Dict 读失败要报成错误,不能抛"


def test_cancel_on_a_queue_stale_job_really_cancels_the_call():
    """排队 6 小时判死只是推断:Modal 的 timeout 不含排队时间。以前 /cancel 直接回 cancel_noop,
    取消次数 0,原调用留在队列里随时开跑(2026-09-26 review 隔离复现)。"""
    import time as _t
    events = []
    ns = _status_ns({"q": {"status": "queued", "queued_at": _t.time() - 7 * 3600}})
    ns.update({"_CALL_PENDING": "pending", "_call_id": lambda j: "fc-q",
               "modal": _fake_modal_calls(events), "_CANCEL_NOT_FOUND_WAIT_S": 3.0})
    ns["_release_stale_call"] = _extract_nested(MODAL_APP, "_release_stale_call", {
        "_call_id": lambda j: "fc-q", "modal": ns["modal"], "print": lambda *a, **k: None})
    r = _load_endpoint("cancel_endpoint", ns)({"job_id": "q", "auth_key": "k"})
    assert events == [("cancel", "fc-q")], f"原调用没被取消: {r}"
    assert r["status"] == "failed" and r.get("cancel_noop"), r

    # 取消失败:如实报失败,不写回终态
    ns = _status_ns({"q": {"status": "queued", "queued_at": _t.time() - 7 * 3600}})
    ns.update({"_CALL_PENDING": "pending", "_call_id": lambda j: "fc-q", "_CANCEL_NOT_FOUND_WAIT_S": 3.0,
               "_release_stale_call": lambda j, s: "RuntimeError: rpc down"})
    r = _load_endpoint("cancel_endpoint", ns)({"job_id": "q", "auth_key": "k"})
    assert r.get("error") and not r.get("cancel_noop"), r

    # 占位句柄残留(run_endpoint 写了 pending 后被杀):照旧按终态回,不能永远报「提交中」
    state = {"p": {"status": "queued", "queued_at": _t.time() - 7 * 3600}, "p:call": "pending"}
    ns = _status_ns(state)
    call_id = _extract_nested(MODAL_APP, "_call_id", {"job_state": state, "_CALL_PENDING": "pending"})
    ns.update({"_CALL_PENDING": "pending", "_call_id": call_id, "_CANCEL_NOT_FOUND_WAIT_S": 3.0,
               "_release_stale_call": _extract_nested(MODAL_APP, "_release_stale_call", {
                   "_call_id": call_id, "modal": _fake_modal_calls([]), "print": lambda *a, **k: None})})
    r = _load_endpoint("cancel_endpoint", ns)({"job_id": "p", "auth_key": "k"})
    assert r["status"] == "failed" and r.get("cancel_noop"), f"卡在「提交中」: {r}"


class _PutDict(dict):
    def put(self, k, v, skip_if_exists=False):
        if skip_if_exists and k in self:
            return False
        self[k] = v
        return True


def _run_ns(state, events, fail=False):
    import uuid as _uuid

    def spawn(*a):
        events.append(("spawn",))
        return types.SimpleNamespace(object_id="fc-new")
    def worker():
        return types.SimpleNamespace(run=types.SimpleNamespace(spawn=spawn))
    ns = _status_ns(state)
    ns.update({"normalize_delivery": lambda p: ({"mode": "desktop"}, None), "public_delivery": lambda d: d,
               "uuid": _uuid, "_CHEAP_ENABLED": False, "_TOP_ENABLED": False, "ComfyWorkerCPU": worker,
               "_TIER_WORKERS": {"40g": worker}, "_TIER_GPU_DISPLAY": {"40g": "H100"},
               "_sweep_job_state": lambda: None, "_CALL_PENDING": "pending", "print": lambda *a, **k: None,
               "_release_stale_call": _release_fn(state, events, fail)})
    return ns


def test_a_job_id_runs_once_and_rerun_is_gone():
    """rerun=1 复用终态 id 要删旧句柄、覆盖记录,和判死任务的原调用、并发 rerun、GC 各有一个竞态窗口,
    多轮 review 反复抓到,而没有任何调用方用过它(2026-09-27 删除)。重跑用新 id。"""
    import time as _t
    req = {"auth_key": "k", "job_id": "j", "workflow": {"1": {}}, "rerun": True}
    for prior in ({"status": "completed", "completed_at": _t.time()},
                  {"status": "queued", "queued_at": _t.time() - 7 * 3600}):
        events = []
        state = _PutDict({"j": dict(prior), "j:call": "fc-old"})
        r = _load_endpoint("run_endpoint", _run_ns(state, events))(dict(req))
        assert events == [] and r.get("duplicate"), f"不许复用 id 重跑,也不该去取消旧调用: {events} {r}"
        assert state["j:call"] == "fc-old"
    assert r["status"] == "failed", "判死的按真实结局回,不是 queued"
    events = []
    state = _PutDict({})
    _load_endpoint("run_endpoint", _run_ns(state, events))({**req, "job_id": "fresh"})
    assert events == [("spawn",)], "新 id 照常提交"
    src = code_only(MODAL_APP.read_text(encoding="utf-8"))
    assert 'payload.get("rerun")' not in src
def test_sweep_releases_a_queue_stale_call_before_forgetting_it():
    """GC 删掉记录后,旧调用开跑时读到空记录,起跑检查同样拦不住。取消失败就整条留着下次再试。"""
    import time as _t
    stale = _extract_nested(MODAL_APP, "_stale_reason",
                            {"WORKER_TIMEOUT": 1200, "_STALE_GRACE_S": 120, "_QUEUE_STALE_S": 6 * 3600})
    eff = _extract_nested(MODAL_APP, "_effective", {"_stale_reason": stale})
    for fail in (False, True):
        events = []
        state = {"q": {"status": "queued", "queued_at": _t.time() - 30 * 3600}, "q:call": "fc-q"}
        sweep = _load_sweep(state, lambda path, recursive=False: None, ttl=3600)
        sweep.__globals__.update({"_stale_reason": stale, "_effective": eff,
                                  "_release_stale_call": _release_fn(state, events, fail)})
        sweep()
        assert events == [("cancel", "fc-q")], events
        if fail:
            assert state.get("q:call") == "fc-q" and "q" in state, "取消失败时记录与句柄都要留着"
        else:
            assert state == {}, state


def test_deploy_resolves_same_name_drift_against_what_is_actually_installed(tmp_path, monkeypatch):
    """部署以本机清单为准;清单陈旧时同名节点会被换成旧 commit。只看清单和云端分不出方向,
    再对照本机实际装的:= 云端 → 清单陈旧,就地更正、不降级;否则留作差异(显式部署照推、自动部署停)。"""
    monkeypatch.setattr(node_sync, "DATA_FILE", tmp_path / "_custom_nodes_data.py")
    node_sync.write_baked_nodes([{"name": "stale", "url": "https://x/stale", "commit": "old"},
                                 {"name": "rolled", "url": "https://x/rolled", "commit": "old"},
                                 {"name": "gone", "url": "https://x/gone", "commit": "old"},
                                 {"name": "equal", "url": "https://x/equal.git", "commit": "c1"},
                                 {"name": "priv", "url": "https://u:tok@x/priv", "commit": "p1"}])
    manifest = [{"name": n, "url": f"https://x/{n}", "commit": "new"} for n in ("stale", "rolled", "gone")]
    manifest += [{"name": "equal", "url": "https://x/equal", "commit": "c1"},
                 {"name": "priv", "url": "https://x/priv", "commit": "p1", "url_redacted": True}]
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", lambda cfg: ([m["name"] for m in manifest], manifest))
    installed = {"stale": "new", "rolled": "old"}
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: (
        {"has_git": True, "url": f"https://x/{name}", "commit": installed[name]} if name in installed
        else {"has_git": False}))
    rec = node_sync.reconcile_baked_with_cloud({})
    assert [c.split(":")[0] for c in rec.corrected] == ["stale"], rec
    assert sorted(d.split(":")[0] for d in rec.drift) == ["gone", "rolled"], rec
    baked = {n["name"]: n for n in node_sync.read_baked_nodes()}
    assert baked["stale"]["commit"] == "new", "清单陈旧的要按实际安装更正,不能拿旧 commit 去部署"
    assert baked["rolled"]["commit"] == "old" and baked["priv"]["url"] == "https://u:tok@x/priv"
    msg = node_sync.drift_message(rec)
    assert "stale" in msg and "rolled" in msg and "tok" not in msg
    assert node_sync.drift_message(node_sync.Reconciled([], [])) == ""
    assert node_sync.auto_deploy_blocker(rec), "有判断不了的差异,自动部署必须停"
    assert node_sync.auto_deploy_blocker(node_sync.Reconciled([], [], ["x"])) == "", "只有更正的照常"
    assert node_sync.auto_deploy_blocker(node_sync.Reconciled([], [], unchecked="timeout")), "没读到云端也要停"
    assert "来源仓库也不同" in node_sync._drift_line({"name": "a", "url": "https://x/fork", "commit": "1"},
                                                   {"name": "a", "url": "https://x/orig", "commit": "1"})
def test_drift_ignores_credentials_and_names_registry_installs_correctly(tmp_path, monkeypatch):
    """一台机器带 token 克隆、另一台不带:不是「来源仓库不同」,否则永远更正不了、自动部署永远被挡。
    Registry / 压缩包装的节点有来源但没有 commit,不能说成「没装」。"""
    assert node_sync._norm_repo("https://ghp_x@github.com/o/p.git/") == node_sync._norm_repo("https://github.com/O/p")
    assert node_sync._norm_repo("https://u:pw@github.com/o/p") == "https://github.com/o/p"
    monkeypatch.setattr(node_sync, "DATA_FILE", tmp_path / "_custom_nodes_data.py")
    node_sync.write_baked_nodes([{"name": "tok", "url": "https://tok@github.com/o/p", "commit": "N"},
                                 {"name": "cnr", "url": "https://github.com/o/cnr", "commit": "old"}])
    manifest = [{"name": "tok", "url": "https://github.com/o/p", "commit": "N"},
                {"name": "cnr", "url": "https://github.com/o/cnr", "commit": "new"}]
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", lambda cfg: (["tok", "cnr"], manifest))
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: {"has_git": True, "url": "https://github.com/o/cnr",
                                                                   "commit": ""})
    rec = node_sync.reconcile_baked_with_cloud({})
    assert [d.split(":")[0] for d in rec.drift] == ["cnr"], rec
    assert "已装" in rec.drift[0] and "没装" not in rec.drift[0], rec.drift
    stop = node_sync.auto_deploy_blocker(rec)
    assert "\n" not in stop and "cnr" in stop and "推送到云端" in stop, "阻断说明要单行、点名、给出路"


def test_missing_versions_are_never_passed_off_as_no_drift(tmp_path, monkeypatch):
    """云端报了节点名却没报版本(云端早于 0.8.48 / 它读清单失败),以前当成「没差异」,自动部署照推本机的
    旧 commit(2026-09-28 review)。整份缺 → unchecked;缺个别 → 那一条列为 drift。"""
    monkeypatch.setattr(node_sync, "DATA_FILE", tmp_path / "_custom_nodes_data.py")
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: {"has_git": False})
    node_sync.write_baked_nodes([{"name": "pub", "url": "https://x/pub", "commit": "old"},
                                 {"name": "other", "url": "https://x/other", "commit": "o1"}])
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", lambda cfg: (["pub", "other"], None))
    rec = node_sync.reconcile_baked_with_cloud({})
    assert rec.unchecked and node_sync.auto_deploy_blocker(rec), rec
    assert "\n" not in node_sync.auto_deploy_blocker(rec)

    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", lambda cfg: (["cloud_only"], None))
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: (
        {"has_git": True, "url": "https://x/cloud_only", "commit": "c"} if name == "cloud_only" else {"has_git": False}))
    rec = node_sync.reconcile_baked_with_cloud({})
    assert rec.added == ["cloud_only"] and rec.unchecked == "", "没有同名节点就没什么可比,别挡"
    node_sync.write_baked_nodes([{"name": "pub", "url": "https://x/pub", "commit": "old"},
                                 {"name": "other", "url": "https://x/other", "commit": "o1"}])

    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", lambda cfg: (
        ["pub", "other"], [{"name": "other", "url": "https://x/other", "commit": "o1"}]))
    rec = node_sync.reconcile_baked_with_cloud({})
    assert [d.split(":")[0] for d in rec.drift] == ["pub"] and "没报它的版本" in rec.drift[0], rec


def test_redacted_cloud_url_still_compares_host_and_path(tmp_path, monkeypatch):
    """脱敏只去掉 userinfo,host / path 都在。以前见 url_redacted 就跳过仓库比较,自动更正拼出
    「清单里的旧仓库地址 + 云端新仓库的 commit」,commit 不在旧仓库时构建失败(2026-09-28 review)。"""
    monkeypatch.setattr(node_sync, "DATA_FILE", tmp_path / "_custom_nodes_data.py")
    node_sync.write_baked_nodes([{"name": "moved", "url": "https://tok@x/old-repo", "commit": "old"}])
    manifest = [{"name": "moved", "url": "https://x/new-repo", "commit": "new", "url_redacted": True}]
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", lambda cfg: (["moved"], manifest))
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: {
        "has_git": True, "url": "https://tok@x/new-repo", "commit": "new"})
    rec = node_sync.reconcile_baked_with_cloud({})
    baked = node_sync.read_baked_nodes()[0]
    assert rec.corrected and baked["commit"] == "new" and node_sync._norm_repo(baked["url"]) == "https://x/new-repo", \
        f"commit 和地址必须一起更正: {baked}"

    # 云端地址解析不了(脱敏时回空串)= 来源未知:不许自动更正
    node_sync.write_baked_nodes([{"name": "moved", "url": "https://x/old-repo", "commit": "old"}])
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", lambda cfg: (
        ["moved"], [{"name": "moved", "url": "", "commit": "new", "url_redacted": True}]))
    rec = node_sync.reconcile_baked_with_cloud({})
    assert not rec.corrected and rec.drift and "云端没报来源" in rec.drift[0], rec
    assert node_sync.read_baked_nodes()[0]["commit"] == "old"
    assert not node_sync._same_repo("", ""), "两边都不知道来源,不能算同一仓库"

    # 密码里有未转义的 @:要按最后一个 @ 切,否则留下半截凭据、每次都判成「来源不同」
    assert node_sync._norm_repo("https://u:p@ss@host/o/p") == "https://host/o/p"

    # 私有仓库搬家 + 本机地址不带凭据:换过去的地址构建时克隆不下来,不许自动更正
    node_sync.write_baked_nodes([{"name": "moved", "url": "https://tok@github.com/o/p-old", "commit": "old"}])
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", lambda cfg: (
        ["moved"], [{"name": "moved", "url": "https://github.com/o/p-new", "commit": "NEW", "url_redacted": True}]))
    monkeypatch.setattr(node_sync, "folder_git_info", lambda name: {
        "has_git": True, "url": "https://github.com/o/p-new", "commit": "NEW"})
    rec = node_sync.reconcile_baked_with_cloud({})
    assert not rec.corrected and rec.drift and "没有自动改地址" in rec.drift[0], rec
    assert node_sync.read_baked_nodes()[0]["url"] == "https://tok@github.com/o/p-old"


def test_frontend_gives_the_blocked_auto_deploy_its_own_explanation():
    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")
    i = js.index("const res = await syncLocalNodes(")
    seg = js[i:i + 900]
    assert "自动部署已中止" in seg and "node.auto_deploy_blocked" in seg, "被阻断时不能落到「查 requirements」的通用文案"
    assert "requirements" not in js[js.index('"node.auto_deploy_blocked"'):js.index('"node.local_fail":')]


def test_unreadable_cloud_is_reported_not_passed_off_as_no_drift(tmp_path, monkeypatch):
    """读不到云端时返回的「没并回、没差异」和「查过了、确实没有」长得一样,部署日志里什么都不写。"""
    import health_client as hc
    monkeypatch.setattr(node_sync, "DATA_FILE", tmp_path / "_custom_nodes_data.py")
    node_sync.write_baked_nodes([{"name": "a", "url": "https://x/a", "commit": "1"}])

    def unreachable(cfg):
        raise hc.HealthUnavailable("unreachable", "timed out")
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", unreachable)
    rec = node_sync.reconcile_baked_with_cloud({})
    assert rec.unchecked and "读不到" in node_sync.drift_message(rec), rec

    def not_deployed(cfg):
        raise hc.HealthUnavailable("not_deployed", "404")
    monkeypatch.setattr(node_sync, "fetch_cloud_nodes", not_deployed)
    assert node_sync.drift_message(node_sync.reconcile_baked_with_cloud({})) == "", "全新部署没什么可比"


def test_every_deploy_path_shows_the_commit_drift():
    for f, n in (("routes.py", 2), ("bridge_cli.py", 1), ("deploy.py", 1)):
        body = code_only((ROOT / f).read_text(encoding="utf-8"))
        assert body.count("drift_message(") == n, f"{f} 部署前没把同名节点的版本差异报出来"
        assert "drift_message(_rec.drift)" not in body and "drift_message(rec.drift)" not in body, \
            f"{f}: 要传整个结果,否则「没查」会被当成「没差异」"


def _serve(handler):
    import http.server
    import threading
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _redirect_pair():
    """起两个本地服务:origin 永远 302 到 sink(另一个端口 = 另一个 origin),sink 记下收到的 key。"""
    import http.server
    got = []

    class Sink(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _any(self):
            got.append(self.headers.get("X-Bridge-Key"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"healthy": true, "custom_nodes": []}')
        do_GET = do_POST = _any
    sink = _serve(Sink)

    class Origin(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _any(self):
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{sink.server_port}/foreign")
            self.end_headers()
        do_GET = do_POST = _any
    return _serve(Origin), sink, got


def test_health_readers_never_follow_a_redirect_with_the_key(monkeypatch):
    """同步版以前用裸 urlopen,跨域 302 把 X-Bridge-Key 原样带过去、响应照收(2026-09-26 review 实测);
    异步版(aiohttp)跨域跳转只剥 Authorization,自定义头照带。"""
    import asyncio
    import aiohttp
    import health_client as hc
    import modal_client as mc
    for sync in (True, False):
        origin, sink, got = _redirect_pair()
        try:
            monkeypatch.setattr(hc, "url", lambda cfg: f"http://127.0.0.1:{origin.server_port}/health")
            cfg = {"modal_endpoint_base": "fixture", "bridge_api_key": "FAKE-KEY"}
            try:
                if sync:
                    hc.fetch(cfg, timeout=5)
                else:
                    async def go():
                        async with aiohttp.ClientSession() as s:
                            return await mc.health(s, cfg)
                    asyncio.run(go())
                assert False, "跟着重定向拿到了另一个站点的响应"
            except (hc.HealthUnavailable, RuntimeError):
                pass
            assert got == [], f"{'同步' if sync else '异步'}版把 key 带去了别的站点: {got}"
        finally:
            origin.shutdown()
            sink.shutdown()
    try:
        hc.interpret(307, "")
        assert False
    except hc.HealthUnavailable as e:
        assert e.kind == "http" and "重定向" in str(e), "3xx 要如实说是重定向,别报成「不是 JSON」"


def test_every_keyed_aiohttp_request_refuses_redirects():
    """aiohttp 默认跟随重定向;带 key 的请求(X-Bridge-Key 头 / body 里的 auth_key)一律不跟。"""
    import re as _re
    call_re = _re.compile(r"\.(?:get|post)\((?:[^()]|\([^()]*\))*\)\s+as r\b")   # 参数里允许一层括号
    keyed = 0
    for f in ("modal_client.py", "routes.py"):
        for m in call_re.finditer(code_only((ROOT / f).read_text(encoding="utf-8"))):
            call = m.group(0)
            if any(k in call for k in ("_key(cfg)", "health_client.headers", "json=payload")):
                keyed += 1
                assert "allow_redirects=False" in call, f"{f}: 带 key 的请求会跟随重定向: {call[:120]!r}"
    assert keyed >= 5, f"只认出 {keyed} 处带 key 的请求,匹配规则失效了"


def test_interrupt_comfy_does_not_claim_success_on_http_errors(capsys):
    """/queue、/interrupt 回 500 时请求「发出去了」,ComfyUI 并没停。以前只接网络异常,照样记「已停下」。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _comfy_ws
    import requests

    def bad():
        raise requests.HTTPError("500 Server Error")
    orig = _comfy_ws.requests.post
    _comfy_ws.requests.post = lambda url, json=None, timeout=None: types.SimpleNamespace(raise_for_status=bad)
    try:
        _comfy_ws.interrupt_comfy()
    finally:
        _comfy_ws.requests.post = orig
    out = capsys.readouterr().out
    assert "已让 ComfyUI 停下" not in out, out
    assert "/queue 失败" in out and "/interrupt 失败" in out, out


def test_sweep_never_breaks_the_submission_and_budgets_its_rpcs():
    """GC 在 /run 里跑:它抛异常就是用户这次提交 500;它的 RPC 也吃 /run 的 60s,要受预算约束。"""
    import time as _t
    stale = _extract_nested(MODAL_APP, "_stale_reason",
                            {"WORKER_TIMEOUT": 1200, "_STALE_GRACE_S": 120, "_QUEUE_STALE_S": 6 * 3600})
    eff = _extract_nested(MODAL_APP, "_effective", {"_stale_reason": stale})
    rec = {"status": "queued", "queued_at": _t.time() - 30 * 3600}
    events = []
    state = {f"q{i:02d}": dict(rec) for i in range(30)}
    state.update({f"q{i:02d}:call": f"fc-{i}" for i in range(30)})
    sweep = _load_sweep(state, lambda path, recursive=False: None, ttl=3600, budget=10)
    sweep.__globals__.update({"_stale_reason": stale, "_effective": eff,
                              "_release_stale_call": _release_fn(state, events)})
    sweep()
    assert 0 < len(events) <= 10, f"一轮的取消 RPC 要受预算约束,实际 {len(events)} 次"

    # 判死条目取消持续失败:不许饿死正常回收,同一条一轮内也不许重复发 RPC(count-trim 阶段)
    events = []
    old = _t.time() - 30 * 3600
    state = {f"q{i:02d}": dict(rec) for i in range(10)}
    state.update({f"q{i:02d}:call": f"fc-{i}" for i in range(10)})
    state.update({f"c{i}": {"status": "completed", "completed_at": old} for i in range(5)})
    removed = []
    sweep = _load_sweep(state, lambda path, recursive=False: removed.append(path), ttl=3600, budget=10, job_max=1)
    sweep.__globals__.update({"_stale_reason": stale, "_effective": eff,
                              "_release_stale_call": _release_fn(state, events, fail=True)})
    sweep()
    assert not any(f"c{i}" in state for i in range(5)), f"正常过期条目被判死条目饿死: {sorted(state)}"
    assert len(events) == len(set(events)), f"同一条一轮内重复取消: {events}"

    class Flaky(dict):
        def get(self, k, default=None):
            raise ConnectionError("dict down")
    flaky = Flaky({"q": dict(rec)})
    sweep = _load_sweep(flaky, lambda path, recursive=False: None, ttl=3600)
    sweep.__globals__.update({"_stale_reason": stale, "_effective": eff,
                              "_release_stale_call": _release_fn(flaky, [])})
    sweep()   # 不许抛
    assert "q" in flaky


def test_sweep_cancels_the_handle_it_checked_not_whatever_is_there_now():
    """GC 核对的是快照里的那次提交。取消时若现读句柄,核对之后、取消之前被换掉的话取消的就是新调用
    (2026-09-27 review 复现:cancel(old) → spawn(new) → cancel(new))。"""
    import time as _t
    stale = _extract_nested(MODAL_APP, "_stale_reason",
                            {"WORKER_TIMEOUT": 1200, "_STALE_GRACE_S": 120, "_QUEUE_STALE_S": 6 * 3600})
    eff = _extract_nested(MODAL_APP, "_effective", {"_stale_reason": stale})
    rec = {"status": "queued", "queued_at": _t.time() - 30 * 3600}

    class Snapshotted(dict):
        def items(self):
            return [("q", rec), ("q:call", "fc-old")]
    events = []
    state = Snapshotted({"q": dict(rec), "q:call": "fc-new"})
    sweep = _load_sweep(state, lambda path, recursive=False: None, ttl=3600)
    sweep.__globals__.update({"_stale_reason": stale, "_effective": eff,
                              "_release_stale_call": _release_fn(state, events)})
    sweep()
    assert events == [("cancel", "fc-old")], events

    # 占位句柄(run_endpoint 写了 pending 后被杀,spawn 没成):没有可取消的,别拿 "pending" 去发 RPC
    events = []
    state = {"p": dict(rec), "p:call": "pending"}
    sweep = _load_sweep(state, lambda path, recursive=False: None, ttl=3600)
    sweep.__globals__.update({"_stale_reason": stale, "_effective": eff,
                              "_release_stale_call": _release_fn(state, events)})
    sweep()
    assert events == [] and state == {}, (events, state)


def test_sweep_does_not_forget_a_job_that_came_back_to_life():
    """快照里判死,之后 Modal 的自动重试(或迟到的原调用)开跑、写回 running。照快照删 = 任务在跑、在计费,
    记录和产物却没了(2026-09-26 review 复现)。"""
    import time as _t
    stale = _extract_nested(MODAL_APP, "_stale_reason",
                            {"WORKER_TIMEOUT": 1200, "_STALE_GRACE_S": 120, "_QUEUE_STALE_S": 6 * 3600})
    eff = _extract_nested(MODAL_APP, "_effective", {"_stale_reason": stale})
    snap = {"status": "running", "queued_at": _t.time() - 30 * 3600, "started_at": _t.time() - 29 * 3600,
            "timeout_s": 1200}
    alive = {**snap, "started_at": _t.time() - 60}

    class Snapshotted(dict):
        def items(self):
            return [("x", snap), ("x:call", "fc-x")]
    events, removed = [], []
    state = Snapshotted({"x": alive, "x:call": "fc-x"})
    sweep = _load_sweep(state, lambda path, recursive=False: removed.append(path), ttl=3600)
    sweep.__globals__.update({"_stale_reason": stale, "_effective": eff,
                              "_release_stale_call": _release_fn(state, events)})
    sweep()
    assert removed == [] and events == [] and state.get("x") == alive, (removed, events, dict(state))


def test_sweep_caps_cancel_rpcs_when_they_keep_failing():
    """取消持续失败的判死条目,每轮每条都要重读 + 取消;不设额度,条目多时这一串 RPC 全压在 /run 的 60s 里。
    同一条失败后,count-trim 阶段也不许再试一次。"""
    import time as _t
    stale = _extract_nested(MODAL_APP, "_stale_reason",
                            {"WORKER_TIMEOUT": 1200, "_STALE_GRACE_S": 120, "_QUEUE_STALE_S": 6 * 3600})
    eff = _extract_nested(MODAL_APP, "_effective", {"_stale_reason": stale})
    rec = {"status": "queued", "queued_at": _t.time() - 30 * 3600}
    for n, job_max in ((30, 200), (1, 0)):
        events = []
        state = {f"q{i:02d}": dict(rec) for i in range(n)}
        state.update({f"q{i:02d}:call": f"fc-{i}" for i in range(n)})
        sweep = _load_sweep(state, lambda path, recursive=False: None, ttl=3600, budget=10, job_max=job_max)
        sweep.__globals__.update({"_stale_reason": stale, "_effective": eff,
                                  "_release_stale_call": _release_fn(state, events, fail=True)})
        sweep()
        assert len(events) <= 10 and len(events) == len(set(events)), (n, job_max, events)


def test_sweep_never_rereads_terminal_records():
    """终态记录带着内联 base64 产物(最多 ~32MB);删之前为了核对再拉一遍,就是本函数一直在避免的全量拉取。"""
    import time as _t
    reads = []

    class Counting(dict):
        def get(self, k, default=None):
            reads.append(k)
            return super().get(k, default)
    state = Counting({"c": {"status": "completed", "completed_at": _t.time() - 7200, "images": ["..."]},
                      "c:call": "fc-c"})
    _load_sweep(state, lambda path, recursive=False: None)()
    assert "c" not in reads, f"重读了整条终态记录: {reads}"
    assert "c" not in state


def test_cancel_treats_an_expired_call_as_ended_not_as_still_billing():
    """7 天前的调用 Modal 已查不到(NotFoundError)。报「取消失败、可能仍在计费」正好说反。"""
    import time as _t

    class NotFoundError(Exception):
        pass

    def gone(cid):
        def cancel():
            raise NotFoundError("No Function Call found")
        return types.SimpleNamespace(cancel=cancel)
    ns = _status_ns({"old": {"status": "completed", "completed_at": _t.time() - 8 * 86400}})
    ns.update({"_CALL_PENDING": "pending", "_call_id": lambda j: "fc-old", "_CANCEL_NOT_FOUND_WAIT_S": 3.0,
               "modal": types.SimpleNamespace(FunctionCall=types.SimpleNamespace(from_id=gone))})
    r = _load_endpoint("cancel_endpoint", ns)({"job_id": "old", "auth_key": "k"})
    assert r.get("cancel_noop") and r["status"] == "completed" and "cancel failed" not in (r.get("error") or ""), r


def test_cli_cancel_does_not_cry_billing_when_the_job_already_ended(monkeypatch):
    """cancel_noop 时 error 是**任务的**失败原因,不是取消失败;报「仍在计费」正好说反。"""
    import bridge_cli
    for resp, should_exit in (({"status": "failed", "error": "OOM", "cancel_noop": True}, False),
                              ({"status": "running", "error": "cancel failed: rpc"}, True),
                              ({"status": "not_found", "error": "job not found"}, True)):
        monkeypatch.setattr(bridge_cli, "_client",
                            lambda a, resp=resp: types.SimpleNamespace(cancel=lambda jid: resp))
        try:
            bridge_cli.cmd_cancel(types.SimpleNamespace(job_id="j"))
            exited, msg = False, ""
        except SystemExit as e:
            exited, msg = True, str(e.code)
        assert exited == should_exit, resp
        if resp["status"] == "not_found":
            assert "计费" not in msg, f"查无此任务不是「仍在计费」: {msg}"


def test_estimate_vram_video_v2_anchors():
    """激活公式的三个实测锚点(MiniMax H3,主模型 20GB):
    0.9MP×362 帧应放行 48G 卡(实测峰值 38-40G 无 offload);2K×362 应对 80G 卡报警(实测 offload)。
    旧公式对同一工作流估 ~60G,在 48G 卡上纯误报 —— 这组断言防止公式回退。"""
    e_09 = categories.estimate_vram_video_gb(20.0, 1280 * 736, 362)
    assert e_09 <= 48.0, e_09                 # 0.9MP 在 L40S/L20 上必须放行
    e_native = categories.estimate_vram_video_gb(20.0, 1344 * 768, 362)
    assert e_native <= 48.0, e_native         # 原生画布 1344×768 也应放行
    e_2k = categories.estimate_vram_video_gb(20.0, 2048 * 1152, 362)
    assert e_2k > 80.0, e_2k                  # 2K 必须对 80G 卡报警


# ============================================================================
# contract.compute_contract — 版本 / GPU 契约
# ============================================================================
def test_contract_version_match():
    c = contract.compute_contract("0.2.9", "0.2.9", True, "H100", "H100")
    assert c["match"] is True and c["gpu_match"] is True


def test_contract_version_mismatch():
    c = contract.compute_contract("0.2.9", "0.2.8", True, "H100", "H100")
    assert c["match"] is False


def test_contract_unreachable_not_blocked_on_gpu():
    """不可达 → match=False,但显卡不拦(交版本契约先逼一次重部署)。"""
    c = contract.compute_contract("0.2.9", None, False, "L40S", None)
    assert c["match"] is False and c["reachable"] is False
    assert c["gpu_match"] is True


def test_contract_gpu_mismatch_blocks():
    """版本一致但所选显卡 ≠ 云端在跑 → gpu_match=False(前端据此拦 + 逼重部署)。"""
    c = contract.compute_contract("0.2.9", "0.2.9", True, "L40S", "H100")
    assert c["match"] is True and c["gpu_match"] is False


def test_contract_old_image_gpu_none_not_blocked():
    """老镜像不上报 deployed_gpu(None)→ 不拦显卡。"""
    c = contract.compute_contract("0.2.9", "0.2.9", True, "L40S", None)
    assert c["gpu_match"] is True


# ============================================================================
# node_sync.resolve_comfyui_tag — ComfyUI 版本跟随(纯函数)
# ============================================================================
def test_comfyui_tag_change_note():
    """变了才出声;相同 / 首次部署 / 空值一律沉默,免得每次部署都挂一条无意义警告。"""
    note = node_sync.comfyui_tag_change_note("v0.34.2", "v0.34.6")
    assert "v0.34.2" in note and "v0.34.6" in note and "产物" in note
    assert node_sync.comfyui_tag_change_note("v0.34.6", "v0.34.6") == ""
    assert node_sync.comfyui_tag_change_note("", "v0.34.6") == ""      # 首次部署
    assert node_sync.comfyui_tag_change_note(None, "v0.34.6") == ""
    assert node_sync.comfyui_tag_change_note("v0.34.2", "") == ""      # 测不到新值时别乱报
    assert node_sync.comfyui_tag_change_note("  v0.34.6  ", "v0.34.6") == ""  # 空白不算变化


def test_deploy_reads_previous_tag_before_overwriting_it():
    """部署里取上次 tag 必须早于 cfg.update —— 取晚了两值永远相等,警告永不触发。

    这条防的是「顺序对了才成立」的不变量:代码看起来都在,调换两行就静默失效,
    而单测覆盖不到路由内部的语句顺序。"""
    src = (ROOT / "routes.py").read_text(encoding="utf-8")
    body = code_only(src)
    read = body.index("comfyui_tag_change_note(")
    update = body.index('"comfyui_tag": comfyui_tag')
    assert read < update, "取上次 comfyui_tag 的位置晚于 cfg.update,警告会永远不触发"


def test_resolve_comfyui_tag_exact():
    tag, note = node_sync.resolve_comfyui_tag("0.22.0", ["v0.21.0", "v0.22.0", "v0.23.0"])
    assert tag == "v0.22.0" and note == ""


def test_resolve_comfyui_tag_closest_prefers_older():
    # 0.22.3 无对应 tag → 最接近(平手/更近取 ≤ 本机的 v0.22.0,不让云端比本地新)
    tag, note = node_sync.resolve_comfyui_tag("0.22.3", ["v0.22.0", "v0.23.0"])
    assert tag == "v0.22.0" and note != ""


def test_resolve_comfyui_tag_unknown_version():
    tag, note = node_sync.resolve_comfyui_tag("", ["v0.22.0"])
    assert tag == node_sync.DEFAULT_COMFYUI_TAG and note != ""


def test_resolve_comfyui_tag_no_tags():
    tag, note = node_sync.resolve_comfyui_tag("0.22.0", [])
    assert tag == node_sync.DEFAULT_COMFYUI_TAG and note != ""


# ============================================================================
# comfy_log.parse_import_failures — 节点导入结果解析(纯函数)
# ============================================================================
def _comfy_log():
    sys.path.insert(0, str(ROOT / "modal_app"))
    import comfy_log
    return comfy_log


def test_parse_import_failures_basic():
    cl = _comfy_log()
    log = (
        "Import times for custom nodes:\n"
        "   0.0 seconds: /comfyui/custom_nodes/websocket_image_save.py\n"
        "   0.1 seconds: /comfyui/custom_nodes/rgthree-comfy\n"
        "   0.5 seconds (IMPORT FAILED): /comfyui/custom_nodes/ComfyUI-Broken\n"
        "Starting server\n"
    )
    r = cl.parse_import_failures(log)
    assert "rgthree-comfy" in r["ok"] and "websocket_image_save" in r["ok"]
    assert [f["name"] for f in r["failed"]] == ["ComfyUI-Broken"]


def test_parse_import_failures_with_error():
    cl = _comfy_log()
    log = (
        "Cannot import /comfyui/custom_nodes/ComfyUI-Broken module for custom nodes: No module named 'foo'\n"
        "Import times for custom nodes:\n"
        "   0.5 seconds (IMPORT FAILED): /comfyui/custom_nodes/ComfyUI-Broken\n"
        "Starting server\n"
    )
    r = cl.parse_import_failures(log)
    assert r["failed"][0]["error"] == "No module named 'foo'"


def test_parse_import_failures_survives_ansi_log_prefix():
    """ComfyUI 新版给每行加了带 ANSI 色码的 [INFO] 前缀,解析器必须扛得住。

    2026-09-02 在 ComfyUI v0.34.2 上实测:真实字节是
        "\x1b[32m[INFO]\x1b[0m    0.0 seconds: /comfyui/custom_nodes/foo"
    而 _TIME_LINE 从行首锚定,前缀一来第一行就失配 → 循环里那个"块结束就 break"
    立刻退出 → 返回 {"ok": [], "failed": []}。

    ⚠ **失配的表现不是报错,是静默返回空**,于是:
      · node_compat_check 打「全部导入成功 ✓」—— 假绿;
      · import_failure_hint() 永远返回空串 —— 那条专门用来止住用户"反复点同步"
        的提示直接哑掉,而它存在的全部理由就是 ComfyUI 对"包 import 失败"和
        "包根本没装"给的是同一句话。
    上面两条老测试全用无前缀的旧格式,所以一个都没红。
    """
    cl = _comfy_log()
    log = (
        "\x1b[1m\x1b[33m[WARNING]\x1b[0m Cannot import /comfyui/custom_nodes/ComfyUI-Broken"
        " module for custom nodes: No module named 'foo'\n"
        "Import times for custom nodes:\n"
        "\x1b[32m[INFO]\x1b[0m    0.0 seconds: /comfyui/custom_nodes/websocket_image_save.py\n"
        "\x1b[32m[INFO]\x1b[0m    0.1 seconds: /comfyui/custom_nodes/rgthree-comfy\n"
        "\x1b[32m[INFO]\x1b[0m    0.5 seconds (IMPORT FAILED): /comfyui/custom_nodes/ComfyUI-Broken\n"
        "\x1b[32m[INFO]\x1b[0m \n"
        "\x1b[32m[INFO]\x1b[0m Starting server\n"
    )
    r = cl.parse_import_failures(log)
    assert r["ok"] == ["websocket_image_save", "rgthree-comfy"], r["ok"]
    assert [f["name"] for f in r["failed"]] == ["ComfyUI-Broken"]
    assert r["failed"][0]["error"] == "No module named 'foo'", "带前缀的 Cannot import 行没认出来"


def test_node_compat_check_does_not_call_zero_nodes_all_green():
    """一个节点都没解析到 ≠ 全绿 —— 那是解析器坏了,不是没问题。

    这条正是上面那个 bug 的"第二道门":即便解析器又被 ComfyUI 的日志改动打瘸,
    检测结果也必须显式说"没解析到",而不是打「全部导入成功 ✓」把人骗过去。
    """
    src = (ROOT / "modal_app" / "node_compat_check.py").read_text(encoding="utf-8")
    i = src.index('print("全部导入成功 ✓")')
    branch = src[max(0, i - 200):i]
    assert "elif ok:" in branch, \
        "「全部导入成功 ✓」没有以「确实解析到了节点」为前提 —— 解析器一坏就报假绿"
    assert "没有从启动日志里解析到任何节点" in src, "缺少 ok 与 failed 都为空时的显式告警分支"


# ============================================================================
# contract.compute_contract — ComfyUI 版本契约
# ============================================================================
def test_contract_comfyui_default_no_info():
    # 无 comfyui 信息(老 config / 没传)→ comfyui_match True,向后兼容不拦
    c = contract.compute_contract("0.5.1", "0.5.1", True, "H100", "H100")
    assert c["comfyui_match"] is True


def test_contract_comfyui_changed_soft():
    c = contract.compute_contract("0.5.1", "0.5.1", True, "H100", "H100",
                                  local_comfyui="0.23.0", deploy_comfyui="0.22.0")
    assert c["comfyui_match"] is False


def test_contract_comfyui_same():
    c = contract.compute_contract("0.5.1", "0.5.1", True, "H100", "H100",
                                  local_comfyui="0.22.0", deploy_comfyui="0.22.0")
    assert c["comfyui_match"] is True


# ============================================================================
# node_sync.render_extra_model_paths_yaml — 云端模型目录映射(纯函数)
# ============================================================================
def test_render_extra_model_paths_custom_category():
    y = node_sync.render_extra_model_paths_yaml(["checkpoints", "geometry_estimation"])
    assert "base_path: /comfy-volume/" in y
    # 自定义类别也映射,且与上传路径 models/<type>/ 一致
    assert "geometry_estimation: models/geometry_estimation/" in y
    assert "checkpoints: models/checkpoints/" in y


def test_local_model_folder_types_includes_standard():
    # folder_paths 不可用时退回标准基线(CI 环境无 ComfyUI)
    types = node_sync.local_model_folder_types()
    assert "checkpoints" in types and "loras" in types
    assert "custom_nodes" not in types  # 黑名单


# ============================================================================
# _comfy_ws — 产物「发现」(discover_outputs / classify_asset_type,纯函数)
# ============================================================================
def _comfy_ws():
    """只测纯函数,不碰网络(缺的 requests / websocket 在文件开头补过替身)。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _comfy_ws
    return _comfy_ws


def test_classify_asset_type():
    cw = _comfy_ws()
    assert cw.classify_asset_type("a.png") == "image"
    assert cw.classify_asset_type("b.MP4") == "video"
    assert cw.classify_asset_type("c.glb") == "model3d"
    assert cw.classify_asset_type("noext", "gifs") == "video"   # 扩展名不认识 → 输出键兜底
    assert cw.classify_asset_type("noext", "images") == "image"  # 再兜底 image


def test_discover_outputs_never_returns_the_input_media():
    """v0.37.2 的 LoadVideo 返回 ui=preview_input_video(...),history outputs 里多一条 type="input" 的视频。
    只跳 temp 的话,参考视频被当成产物、还排在真产物前面(2026-09-27 comfyagent h3_r2v 实测)。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _comfy_ws as cw
    outputs = {"12": {"images": [{"filename": "e5952147c218d7ea.mp4", "subfolder": "", "type": "input"}],
                      "animated": [True]},
               "92": {"images": [{"filename": "MiniMax_H3_00001_.mp4", "subfolder": "", "type": "output"}]}}
    assert [r["filename"] for r in cw.discover_outputs(outputs)] == ["MiniMax_H3_00001_.mp4"]


def test_discover_outputs_dict_and_bare_string():
    """dict 形态照收;裸文件名按扩展名筛(camera_info 等非文件串不收);temp 跳过;去重。"""
    cw = _comfy_ws()
    outputs = {
        "9": {"images": [
            {"filename": "img.png", "subfolder": "", "type": "output"},
            {"filename": "img.png", "subfolder": "", "type": "output"},   # 重复 → 去重
            {"filename": "tmp.png", "subfolder": "", "type": "temp"},     # temp → 跳过
        ]},
        "42": {"gifs": [{"filename": "clip.mp4", "subfolder": "v", "type": "output"}]},
        "7": {"result": ["mesh.glb", "camera_info", "bg"]},               # 裸串:只收 .glb
    }
    refs = cw.discover_outputs(outputs)
    by_file = {r["filename"]: r for r in refs}
    assert set(by_file) == {"img.png", "clip.mp4", "mesh.glb"}
    assert by_file["img.png"]["asset_type"] == "image"
    assert by_file["clip.mp4"]["asset_type"] == "video"
    assert by_file["clip.mp4"]["subfolder"] == "v" and by_file["clip.mp4"]["node_id"] == "42"
    assert by_file["mesh.glb"]["asset_type"] == "model3d"
    assert cw.discover_outputs({}) == []


def test_upload_images_reports_shape_errors_clearly():
    """缺 image 键 / 非 dict 元素 → status=error 且报错点名形态与收到的键;正常形态照旧上传。
    以前缺键只抛 KeyError('image'),整条报错就一个 'image'(comfyagent 接 videos/audios 槽位时撞到)。"""
    cw = _comfy_ws()
    r = cw.upload_images([{"name": "clip.mp4", "file": "data:video/mp4;base64,AAAA"}])
    assert r["status"] == "error"
    assert "只支持图片参考" in r["details"][0] and "'file'" in r["details"][0] and "clip.mp4" in r["details"][0]
    r = cw.upload_images(["not-a-dict"])
    assert r["status"] == "error" and "str" in r["details"][0]
    r = cw.upload_images([{"image": "data:image/png;base64,AAAA"}])   # 缺 name
    assert r["status"] == "error" and r["details"][0].startswith("upload ? failed")
    assert cw.upload_images([]) == {"status": "success"}
    calls = []
    class _R:
        def raise_for_status(self):
            pass
    original = getattr(cw.requests, "post", None)
    cw.requests.post = lambda url, files=None, timeout=None: (calls.append((files["image"][0], files["overwrite"])), _R())[1]
    try:
        r = cw.upload_images([{"name": "ref.png", "image": "data:image/png;base64,iVBORw0KGgo="}])
    finally:
        if original is None:
            del cw.requests.post
        else:
            cw.requests.post = original
    assert r == {"status": "success"} and calls == [("ref.png", (None, "true"))]


def _with_history(cw, payload):
    """临时替换 _comfy_ws.get_history(不用 monkeypatch —— CI 跑的是裸 runner,不是 pytest)。"""
    original = cw.get_history

    class _Ctx:
        def __enter__(self):
            cw.get_history = lambda pid: payload() if callable(payload) else payload
        def __exit__(self, *a):
            cw.get_history = original
    return _Ctx()


def test_history_settled_completed():
    """WS 丢了完成事件时的兜底:history 说跑完了就该收尾(否则主循环空转到 worker 超时)。"""
    cw = _comfy_ws()
    with _with_history(cw, {"p1": {"status": {"status_str": "success", "completed": True},
                                   "outputs": {"9": {}}}}):
        assert cw._history_settled("p1") == (True, [])


def test_history_settled_error_carries_message():
    """history 报错 → 已终结 + 带错误,让 caller 走正常报错路径而不是"没有完成"。"""
    cw = _comfy_ws()
    msgs = [["execution_start", {}],
            ["execution_error", {"node_id": "7", "node_type": "KSampler",
                                 "exception_message": "OOM"}]]
    with _with_history(cw, {"p1": {"status": {"status_str": "error", "completed": False,
                                              "messages": msgs}}}):
        done, errs = cw._history_settled("p1")
    assert done and len(errs) == 1
    assert "KSampler" in errs[0] and "OOM" in errs[0]


def test_history_settled_not_done_and_never_fakes():
    """还没跑完 / 查不到 / 查炸了 —— 一律「未终结」。兜底绝不能制造假终态。"""
    cw = _comfy_ws()
    with _with_history(cw, {}):                                   # prompt 还不在 history
        assert cw._history_settled("p1") == (False, [])
    with _with_history(cw, {"p1": {"status": {"completed": False}}}):
        assert cw._history_settled("p1") == (False, [])
    def _boom(pid=None):
        raise RuntimeError("connection refused")
    with _with_history(cw, _boom):                                # 查询本身失败
        assert cw._history_settled("p1") == (False, [])


def test_history_settled_legacy_no_status_field():
    """老版 ComfyUI 的 history 没有 status 字段:有 outputs 才算跑完。"""
    cw = _comfy_ws()
    with _with_history(cw, {"p1": {"outputs": {"9": {"images": []}}}}):
        assert cw._history_settled("p1") == (True, [])
    with _with_history(cw, {"p1": {"outputs": {}}}):
        assert cw._history_settled("p1") == (False, [])


# ============================================================================
# aigc_delivery — delivery 契约(desktop / aigc-r2)
# ============================================================================
def _aigc_delivery():
    sys.path.insert(0, str(ROOT / "modal_app"))
    import aigc_delivery
    return aigc_delivery


def test_delivery_default_desktop():
    """没传 delivery(老客户端)→ 默认 desktop,不报错。"""
    ad = _aigc_delivery()
    d, err = ad.normalize_delivery({"workflow": {}})
    assert err is None and d == {"mode": "desktop"}


def test_delivery_desktop_explicit():
    ad = _aigc_delivery()
    d, err = ad.normalize_delivery({"delivery": {"mode": "desktop"}})
    assert err is None and d["mode"] == "desktop"


def test_delivery_unsupported_mode_rejected():
    ad = _aigc_delivery()
    _, err = ad.normalize_delivery({"delivery": {"mode": "ftp"}})
    assert err == "unsupported delivery mode"
    _, err2 = ad.normalize_delivery({"delivery": "aigc-r2"})  # 非 dict 也拒
    assert err2 is not None


def test_delivery_aigc_r2_requires_job_id_and_token():
    ad = _aigc_delivery()
    _, e1 = ad.normalize_delivery({"delivery": {"mode": "aigc-r2", "token": "t"}})
    assert e1 == "aigc-r2 delivery requires 'job_id'"
    _, e2 = ad.normalize_delivery({"delivery": {"mode": "aigc-r2", "job_id": "j"}})
    assert e2 == "aigc-r2 delivery requires 'token'"
    d, e3 = ad.normalize_delivery({"delivery": {"mode": "aigc-r2", "job_id": "j", "token": "t"}})
    assert e3 is None and d["job_id"] == "j"


def test_delivery_public_strips_token():
    """public_delivery 是唯一进 job_state/日志的形态 —— 必须不含 token。"""
    ad = _aigc_delivery()
    pub = ad.public_delivery({"mode": "aigc-r2", "job_id": "j", "token": "SECRET"})
    assert pub == {"mode": "aigc-r2", "job_id": "j"}
    assert "token" not in pub
    assert ad.public_delivery(None) == {"mode": "desktop"}


# ============================================================================
# aigc_delivery — R2 交付引擎(注入假 HTTP,不碰网络;覆盖计划 §6/§7 的重试与恢复矩阵)
# ============================================================================
def _delivery_env():
    """准备可测的 aigc_delivery:配好 base_url、退避 sleep 换成 no-op。"""
    import os
    ad = _aigc_delivery()
    os.environ["AIGC_STUDIO_BASE_URL"] = "https://studio.example"
    ad._sleep = lambda s: None
    return ad


def _fake_streamer(ref):
    """假流式落盘:真写个临时小文件(deliver_one 的 finally 会删它)。"""
    import tempfile
    fd, p = tempfile.mkstemp(prefix="aigc_test_")
    import os as _os
    with _os.fdopen(fd, "wb") as f:
        f.write(b"x" * 10)
    return p, 10, "deadbeef"


def _ok_intake(body):
    return 200, {"r2_key": f"aigc/u/j/{body['asset_type']}-{body['position']}.bin",
                 "put_url": "https://r2/presigned", "asset_type": body["asset_type"],
                 "content_type": body["content_type"],
                 "required_headers": {"Content-Type": body["content_type"]}, "expires_in": 300}


def test_delivery_happy_path_positions_per_type():
    """多产物全成功:position 按 asset_type 各自从 0 计(幂等键),complete 只调一次。"""
    ad = _delivery_env()
    calls = {"intake": 0, "put": 0, "complete": 0}

    def poster(url, body, headers, timeout):
        assert body["token"] == "TOK"
        if url.endswith("asset-intake"):
            calls["intake"] += 1
            return _ok_intake(body)
        calls["complete"] += 1
        assert len(body["assets"]) == 3 and body["provider_job_id"] == "fc-1"
        return 200, {"ok": True}

    def putter(put_url, path, headers, timeout):
        calls["put"] += 1
        return 200, {"ETag": '"abc"'}

    refs = [{"filename": "a.png", "asset_type": "image"},
            {"filename": "b.png", "asset_type": "image"},
            {"filename": "v.mp4", "asset_type": "video"}]
    res = ad.deliver_outputs("j", refs, {"mode": "aigc-r2", "job_id": "j", "token": "TOK"},
                             provider_job_id="fc-1",
                             poster=poster, putter=putter, streamer=_fake_streamer)
    assert res["status"] == "completed"
    assert [a["r2_key"] for a in res["assets"]] == [
        "aigc/u/j/image-0.bin", "aigc/u/j/image-1.bin", "aigc/u/j/video-0.bin"]
    assert calls == {"intake": 3, "put": 3, "complete": 1}
    assert all(a["checksum_sha256"] == "deadbeef" and a["size_bytes"] == 10 for a in res["assets"])


def test_delivery_put_expiry_reintakes():
    """PUT 撞预签名过期(403)→ 重新 intake 换新地址再传,最终成功。"""
    ad = _delivery_env()
    calls = {"intake": 0, "put": 0}

    def poster(url, body, headers, timeout):
        if url.endswith("asset-intake"):
            calls["intake"] += 1
            return _ok_intake(body)
        return 200, {"ok": True}

    def putter(put_url, path, headers, timeout):
        calls["put"] += 1
        return (403, {}) if calls["put"] == 1 else (200, {"ETag": '"e"'})

    rec = ad.deliver_one("j", "TOK", 0, {"filename": "a.png", "asset_type": "image"},
                         poster=poster, putter=putter, streamer=_fake_streamer)
    assert rec["r2_key"] == "aigc/u/j/image-0.bin"
    assert calls == {"intake": 2, "put": 2}  # 过期那轮多一次 intake(幂等,恒返同一 r2_key)


def test_delivery_token_invalid_no_retry():
    """intake 401(token 失效/任务不属己)→ 不重试,立即 DeliveryError(retryable=False)。"""
    ad = _delivery_env()
    calls = {"intake": 0}

    def poster401(url, body, headers, timeout):
        calls["intake"] += 1
        return 401, {"error": "bad token"}

    try:
        ad.deliver_one("j", "TOK", 0, {"filename": "a.png", "asset_type": "image"},
                       poster=poster401, putter=lambda *a: (200, {}), streamer=_fake_streamer)
        raise AssertionError("should have raised")
    except ad.DeliveryError as e:
        assert e.retryable is False and e.status == 401
    assert calls["intake"] == 1  # 4xx 一次都不多试


def test_delivery_5xx_retries_then_gives_up():
    """intake 一直 503 → 重试到 INTAKE_TRIES 用尽,DeliveryError(retryable=True)。"""
    ad = _delivery_env()
    calls = {"n": 0}

    def poster503(url, body, headers, timeout):
        calls["n"] += 1
        return 503, "unavailable"

    try:
        ad.post_json_with_retry("https://studio.example/api/internal/asset-intake",
                                {"token": "TOK"}, {}, ad.INTAKE_TRIES, poster=poster503)
        raise AssertionError("should have raised")
    except ad.DeliveryError as e:
        assert e.retryable is True
    assert calls["n"] == ad.INTAKE_TRIES


def test_delivery_callback_failed_keeps_manifest():
    """文件全部传上 R2 但 job-complete 用尽重试 → 不算失败:status=callback_failed,
    manifest 完整保留(caller 存 job_state,AIGC Studio 轮询 /status 兜底落库)。"""
    ad = _delivery_env()

    def poster(url, body, headers, timeout):
        if url.endswith("asset-intake"):
            return _ok_intake(body)
        return 503, "unavailable"

    res = ad.deliver_outputs("j", [{"filename": "a.png", "asset_type": "image"}],
                             {"mode": "aigc-r2", "job_id": "j", "token": "TOK"},
                             poster=poster, putter=lambda *a: (200, {"ETag": '"e"'}),
                             streamer=_fake_streamer)
    assert res["status"] == "callback_failed"
    assert len(res["assets"]) == 1 and res["assets"][0]["r2_key"] == "aigc/u/j/image-0.bin"


def test_delivery_complete_accepts_empty_2xx_body():
    """job-complete 回 204/空 body 的 200 也算成功 —— 不能误判成 callback_failed。"""
    ad = _delivery_env()

    def poster(url, body, headers, timeout):
        if url.endswith("asset-intake"):
            return _ok_intake(body)
        return 204, ""  # 无 JSON body

    res = ad.deliver_outputs("j", [{"filename": "a.png", "asset_type": "image"}],
                             {"mode": "aigc-r2", "job_id": "j", "token": "TOK"},
                             poster=poster, putter=lambda *a: (200, {"ETag": '"e"'}),
                             streamer=_fake_streamer)
    assert res["status"] == "completed"


def test_delivery_no_outputs_raises():
    ad = _delivery_env()
    try:
        ad.deliver_outputs("j", [], {"mode": "aigc-r2", "job_id": "j", "token": "TOK"})
        raise AssertionError("should have raised")
    except ad.DeliveryError:
        pass


def test_delivery_helpers():
    """safe_filename 防路径注入;content-type 识别含 3D;错误分类 5xx/网络可重试、4xx 不可。"""
    ad = _delivery_env()
    assert ad.safe_filename("../../etc/passwd") == "passwd"
    assert ad.safe_filename("") == "output.bin"
    assert ad.detect_content_type("m.glb") == "model/gltf-binary"
    assert ad.detect_content_type("v.mp4") == "video/mp4"
    assert ad.detect_content_type("weird.zzz") == "application/octet-stream"
    assert ad.is_retryable_status(503) and ad.is_retryable_status(None)
    assert not ad.is_retryable_status(401) and not ad.is_retryable_status(400)


def test_local_nodes_orphan_zip_marks_unknown_digest(tmp_path):
    """残包(有 .zip 无 .digest)解压后必须留下"未知版本"痕迹。

    这是一条完整的静默错误链:Volume 上删 zip 失败、digest 却删成功 → 冷容器照样解压出
    旧本地代码,但因为没有 .digest 而不写 marker → needs_refresh 看不到 marker,把容器
    判成「已经是 baked」→ 早该退场的旧覆盖版一直跑下去,日志全绿、无人察觉。"""
    sys.path.insert(0, str(ROOT / "modal_app"))
    import _local_nodes_boot as boot
    import zipfile
    vol, dest = tmp_path / "_local_nodes", tmp_path / "custom_nodes"
    vol.mkdir(parents=True)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(vol / "mynode.zip", "w") as z:
        z.writestr("__init__.py", "# 旧的本地代码")
    # 故意不写 mynode.digest —— 这就是残包
    orig_vol, orig_dest = boot.VOL_DIR, boot.DEST_DIR
    boot.VOL_DIR, boot.DEST_DIR = vol, dest
    try:
        assert boot.extract_all() == ["mynode"]
        marker = dest / "mynode" / ".mb_local_digest"
        assert marker.exists(), "残包解压后必须留 marker,否则会被误判成 baked"
        assert marker.read_text(encoding="utf-8").strip() == boot.UNKNOWN_DIGEST
        # 两条路都得能自愈:声明 baked → 判定该退场;声明具体指纹 → 判定要重装。
        assert boot.needs_refresh({"mynode": boot.BAKED_SENTINEL}) == ["mynode"]
        assert boot.needs_refresh({"mynode": "realdigest"}) == ["mynode"]
    finally:
        boot.VOL_DIR, boot.DEST_DIR = orig_vol, orig_dest


def test_remove_local_node_keeps_digest_when_zip_delete_fails():
    """zip 没删掉就必须停手,不能接着删 digest —— 那正是上一条测试里那种残包的来源。"""
    import local_nodes as ln
    calls = []

    class _Vol:
        def remove_file(self, path, recursive=False):
            calls.append(path)
            if path.endswith(".zip"):
                raise RuntimeError("boom: volume unavailable")

    orig = ln._mv
    ln._mv = lambda: types.SimpleNamespace(get_volume=lambda cfg: _Vol())
    try:
        res = ln.remove_volume_local_node({}, "mynode")
    finally:
        ln._mv = orig
    assert res["ok"] is False, "删除失败必须如实回报"
    assert any(c.endswith(".zip") for c in calls)
    assert not any(c.endswith(".digest") for c in calls), \
        f"zip 删失败后不该再动 digest,实际调用: {calls}"


def test_job_id_rule_identical_local_and_cloud():
    """job_id 白名单在本地(contract)和云端(modal_app)各有一份 —— 云端不能 import
    contract,那个模块不在镜像的 add_local_python_source 名单里。两份必须逐字一致:
    规则漂移 = 一边挡住的脏 id 另一边照单全收,而这个 id 会被拿去 remove_file(recursive)。"""
    import re
    pat = re.compile(r"_SAFE_JOB_ID = re\.compile\((r?['\"].*?['\"])\)")
    a = pat.search((ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8"))
    b = pat.search((ROOT / "contract.py").read_text(encoding="utf-8"))
    assert a and b, "云端与本地都应有 _SAFE_JOB_ID 定义"
    assert a.group(1) == b.group(1), f"规则漂移: 云端 {a.group(1)} vs 本地 {b.group(1)}"


def _load_sweep(job_state, remove_file, *, budget=10, ttl=3600, job_max=200):
    """把 modal_app._sweep_job_state 从源码里抠出来单独执行。

    modal_app.py import 不进测试:模块级就 `modal.Dict.from_name()` / `modal.Volume.from_name()`,
    没有 Modal 凭据直接炸。但这个函数的 bug 是**执行顺序**问题,源码字符串断言看不出来
    (顺序对不对得真跑一遍才知道),所以用 ast 取真函数体 + 桩全局的方式跑真代码。
    """
    import re as _re
    import time as _time
    safe_re = _re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
    vol = types.SimpleNamespace(remove_file=remove_file)
    ns = {
        "time": _time, "job_state": job_state, "models_vol": vol,
        "_safe_job_id": lambda j: isinstance(j, str) and bool(safe_re.match(j)) and ".." not in j,
        "JOB_TTL_S": ttl, "JOB_MAX": job_max, "_VOL_GC_PER_SWEEP": budget,
        "print": lambda *a, **k: None,
        "_stale_reason": lambda s, now: "",
        "_effective": lambda s, now: s,
        "_release_stale_call": lambda jid, s, call_id=None: "",
        "_CALL_PENDING": "pending",
        "_SWEEP_EVERY_S": 0, "_last_sweep": [0.0],      # 默认关节流,节流另有专门测试
        "_sweep_orphan_outputs": lambda records, now: None,   # 孤儿目录扫描另有专门测试(test_fix_cloud)
        "_is_already_gone": _extract_nested(ROOT / "modal_app" / "modal_app.py",
                                            "_is_already_gone", {}),
    }
    return _extract_nested(ROOT / "modal_app" / "modal_app.py", "_sweep_job_state", ns)


def test_sweep_volume_gc_budget_never_orphans_a_directory():
    """预算用完的那个 job 必须**原样留着**,下次 sweep 还能被看见。

    曾经的写法是「先无条件 del job_state[jid],再判预算」:一次 sweep 撞上 11 个过期 job,
    第 11 个索引没了、`_outputs/` 目录还在 —— 下次 sweep 遍历 job_state 时再也看不到这个
    jid,目录从此无人认领。限流本意是「这次先清 10 个,剩下的下次」,实际成了
    「超出的部分永久泄漏」。GC 唯一的入口是 /run,漏掉就是漏一辈子。
    (2026-09-09 seedance 侧 codex 复验发现,11 个过期目录首轮清 10 个、次轮一个都清不掉。)
    """
    import time as _time
    old = _time.time() - 7200                      # 早已过 TTL
    ids = [f"job-{i:02d}" for i in range(11)]
    state = {j: {"status": "completed", "completed_at": old} for j in ids}
    removed = []
    sweep = _load_sweep(state, lambda path, recursive=False: removed.append(path), budget=10)

    sweep()
    assert len(removed) == 10, f"一次 sweep 应当只删 10 个(限流),实际 {len(removed)}"
    assert len(state) == 1, f"被限流跳过的那个索引必须留着,实际剩 {sorted(state)}"

    sweep()                                        # 第二次:预算重置,收尾
    assert len(removed) == 11, "第二次 sweep 必须能看见并清掉剩下那个"
    assert sorted(removed) == sorted(f"_outputs/{j}" for j in ids)
    assert state == {}, f"两轮之后索引应清空,实际剩 {sorted(state)}"


def test_sweep_drops_index_for_dirty_job_id_without_touching_volume():
    """脏 id 不碰 Volume(remove_file 是 recursive,拿不可信的 id 去删等于给人删库),
    但索引照删、也不占预算 —— 留着只会让 Dict 白涨,而它本来就没有对应的合法目录。"""
    import time as _time
    old = _time.time() - 7200
    state = {"../../etc": {"status": "completed", "completed_at": old},
             "good-1": {"status": "completed", "completed_at": old}}
    removed = []
    sweep = _load_sweep(state, lambda path, recursive=False: removed.append(path), budget=1)
    sweep()
    assert removed == ["_outputs/good-1"], f"只有干净 id 能进 remove_file,实际 {removed}"
    assert state == {}, f"两条索引都该清掉,实际剩 {sorted(state)}"


def test_sweep_treats_server_side_no_such_file_as_already_gone():
    """v2 Volume 对不存在的路径回 InvalidError("No such file or directory."),不是 FileNotFoundError。

    0.8.42 起把「其它异常」当真失败、保留索引重试 —— 这些条目永远删不掉、每轮都吃一格预算,
    10 个僵尸就吃光了每轮的预算,真正过期的任务一个都回收不了(2026-09-23 线上日志实证:
    同一批 job id 每次 sweep 都在重复报错)。旧测试用 FileNotFoundError 模拟,所以一直是绿的。"""
    import time as _time

    class InvalidError(Exception):
        pass

    old = _time.time() - 7200
    ids = [f"zombie-{i:02d}" for i in range(12)] + ["real"]
    state = {j: {"status": "completed", "completed_at": old} for j in ids}
    removed = []

    def remove_file(path, recursive=False):
        removed.append(path)
        if "zombie" in path:
            raise InvalidError("No such file or directory.")

    sweep = _load_sweep(state, remove_file, budget=10)
    sweep()
    sweep()
    assert state == {}, f"僵尸条目没被清掉、或挤占了真任务的预算: {sorted(state)}"


def test_sweep_keeps_index_when_volume_delete_fails():
    """删目录失败也不能丢索引 —— 丢了就又变成一个无人认领的孤儿目录。
    FileNotFoundError 例外:那是「已经取回了」的常态,不是失败。"""
    import time as _time
    old = _time.time() - 7200
    state = {"boom": {"status": "completed", "completed_at": old},
             "gone": {"status": "completed", "completed_at": old}}

    def remove_file(path, recursive=False):
        if path.endswith("boom"):
            raise RuntimeError("volume rpc down")
        raise FileNotFoundError(path)

    sweep = _load_sweep(state, remove_file)
    sweep()
    assert "gone" not in state, "FileNotFoundError = 产物已取回,索引照清"
    assert "boom" in state, "Volume 删失败时索引必须留着,下次 sweep 重试"


def test_bridge_client_wait_tolerates_transient_errors():
    """轮询撞上瞬态错误只能重试,不能打死整个 wait —— 任务在云端照常跑、照常计费,
    而 _req 只重试一次,两次连续网络错就足以让长任务失去接管者、产物再也取不回。"""
    import bridge_client as bc
    c = bc.BridgeClient("https://ws--comfyui-bridge", "k")
    calls = {"n": 0}

    def flaky(job_id):
        calls["n"] += 1
        if calls["n"] <= 3:              # 前三拍连续失败
            raise bc.BridgeError("transient")
        return {"status": "completed"}

    c.status = flaky
    assert c.wait("j", timeout_s=30, poll_s=0)["status"] == "completed"
    assert calls["n"] == 4, "失败后要继续轮询,成功即清零"

    # 但连续失败到上限必须如实报错 —— 绝不能假装成终态把任务判死
    c2 = bc.BridgeClient("https://ws--comfyui-bridge", "k")

    def always_down(job_id):
        raise bc.BridgeError("down")

    c2.status = always_down
    try:
        c2.wait("j", timeout_s=30, poll_s=0, max_consecutive_errors=3)
        assert False, "连续失败到上限应当抛错"
    except bc.BridgeError as e:
        assert "连续" in str(e), f"错误信息要说清是连续失败: {e}"


def test_save_config_atomic_and_private(tmp_path):
    """config.json 里有 modal token / bridge key 四种凭据:必须原子写且不可他人读。
    非原子的半个 JSON 会让 load_config 解析失败后**静默回落默认配置** ——
    表现成"插件突然没配置过",没有任何报错指向真实原因。"""
    import json
    import os
    import stat
    import config as cfg_mod
    p = tmp_path / "sub" / "config.json"
    orig = cfg_mod._config_path
    cfg_mod._config_path = lambda: p
    try:
        cfg_mod.save_config({"bridge_api_key": "s3cret", "x": 1})
        assert json.loads(p.read_text(encoding="utf-8"))["bridge_api_key"] == "s3cret"
        assert not list(p.parent.glob("*.tmp")), "临时文件必须被 replace 掉,不能残留"
        mode = stat.S_IMODE(os.stat(p).st_mode)
        assert mode & 0o077 == 0, f"组/其他不该有任何权限,实际 {oct(mode)}"
    finally:
        cfg_mod._config_path = orig


def test_write_baked_nodes_drops_empty_url(tmp_path):
    """空 url/name 的条目不能进 baked 清单:镜像 build 时会生成 `git clone ''`,
    整个 RUN 崩掉而报错和「哪个节点」完全对不上号。"""
    import node_sync as ns
    f = tmp_path / "_custom_nodes_data.py"
    orig = ns.DATA_FILE
    ns.DATA_FILE = f
    try:
        ns.write_baked_nodes([
            {"name": "good", "url": "https://github.com/a/b", "commit": "c" * 40},
            {"name": "no-url", "url": "", "commit": "c" * 40},
            {"name": "", "url": "https://github.com/a/c", "commit": ""},
            {"name": "ws-url", "url": "   ", "commit": ""},
        ])
        names = {n.get("name") for n in ns.read_baked_nodes()}
        assert names == {"good"}, f"只有合法条目该留下,实际 {names}"
    finally:
        ns.DATA_FILE = orig


# ============================================================================
# 无 pytest 时的简易运行器
# ============================================================================


def test_selfrun_entrypoint_is_last_so_no_test_is_skipped():
    """`if __name__ == "__main__":` 必须是文件里**最后一个**顶层语句。

    2026-09-02 codex 抓到:它当时在 2957 行文件的第 1685 行。`python tests/test_core.py`
    从上往下执行,跑到那儿就 `sys.exit()` —— 后面 1272 行的 **36 条测试连定义都没执行到**。
    而 CI 用的正是这条路径,于是这些从来没在 CI 里跑过:
      路径囚笼(test_output_path_jail ×3)、admin 守卫、`test_no_api_key_in_query_string`、
      `test_no_runtime_pip_install_anywhere`(Registry 合规)、全部 sage 与 basicsr 补丁测试。
    **CI 一直是绿的** —— 漏跑和全过在报告里长得一模一样。

    所以这条不测行为,测的是"门禁自己有没有被绕过"。
    """
    import ast

    src = (HERE / "test_core.py").read_text(encoding="utf-8")
    body = ast.parse(src).body
    idx = [i for i, n in enumerate(body)
           if isinstance(n, ast.If) and ast.unparse(n.test) == "__name__ == '__main__'"]
    assert len(idx) == 1, f"期望恰好一个 __main__ 块,实际 {len(idx)} 个"
    after = [n for n in body[idx[0] + 1:]]
    names = [getattr(n, "name", type(n).__name__) for n in after]
    assert not after, (
        f"__main__ 块后面还有 {len(after)} 个顶层语句:{names[:8]} —— "
        f"`python tests/test_core.py` 执行到 sys.exit() 就停,它们永远不会被定义、更不会被跑。"
        f"把 __main__ 块移到文件最末尾。")


def test_config_written_without_any_0644_window(tmp_path, monkeypatch):
    """写 config 必须**直接以 0600 创建**,不能"先落地再 chmod"。

    2026-09-02 codex 抓到:save_config 的 docstring 明写"不能先 write_text 再 chmod"
    (会有 0644 窗口、崩在 chmod 前会留下明文凭据、还吞掉 chmod 失败),而实现正是那三条。
    这条不看源码字符串 —— 钩住 os.open 抓它实际传的创建模式,再核最终文件权限。
    """
    import os
    import stat

    modes = []
    real_open = os.open

    def spy(path, flags, mode=0o777, **kw):
        if flags & os.O_CREAT:
            modes.append(mode)
        return real_open(path, flags, mode, **kw)

    monkeypatch.setattr(os, "open", spy)
    monkeypatch.setattr(config, "_config_path", lambda: tmp_path / "config.json")

    config.save_config({"endpoint": "https://example.invalid", "bridge_api_key": "bk-x"})

    assert modes, "没有用 os.open 创建 —— 说明还是 write_text 那条路径,存在 0644 窗口"
    for m in modes:
        assert m & 0o077 == 0, f"创建模式 {oct(m)} 带了 group/other 位,窗口期同机可读凭据"

    got = stat.S_IMODE((tmp_path / "config.json").stat().st_mode)
    assert got == 0o600, f"最终权限 {oct(got)},应为 0600"


def test_config_write_does_not_swallow_permission_failure(tmp_path, monkeypatch):
    """创建私有临时文件失败必须抛出；不再复用旧文件，因此不再需要 fchmod。"""
    import tempfile

    monkeypatch.setattr(config, "_config_path", lambda: tmp_path / "config.json")

    def boom(*a, **kw):
        raise PermissionError("private temporary file creation denied")

    # 只注入本次私有文件创建失败，不影响自跑入口随后清理 TemporaryDirectory。
    monkeypatch.setattr(tempfile, "mkstemp", boom)
    with raises(OSError):
        config.save_config({"endpoint": "x"})


@contextlib.contextmanager
def raises(exc):
    """`pytest.raises` 的最小替身。

    ⚠ 不能在测试里直接 `import pytest`:README 给了"不装 pytest 就 `python tests/test_core.py`"
    这条备选跑法,而那条路径下 import 会直接挂。2026-09-02 把自跑入口挪到文件末尾后,
    原本落在被跳过区段里的 `import pytest` 才第一次真正生效 —— 在装了 pytest 的机器上
    看不出问题,正是"漏跑和全过长得一样"的又一例。
    """
    try:
        yield
    except exc:
        return
    except Exception as e:                       # noqa: BLE001
        raise AssertionError(f"期望 {exc.__name__},实际 {type(e).__name__}: {e}") from e
    raise AssertionError(f"期望抛 {exc.__name__},但什么都没抛")


def test_aigc_secret_can_actually_be_cleared():
    """停用 AIGC 集成必须能把旁路密钥**清掉**,不能只允许更新 —— 但清理只在部署时做。

    2026-09-02 codex 抓到:密码框留空 = 沿用已存(密码框的标准语义),而后端也是
    `new or stored` —— 于是密钥**只能被更新、无法被删除**。用户清掉 URL 停用集成后,
    密钥仍躺在本地 config.json 里,并被烤进下一次创建的 Modal Secret。

    当时的做法是设置页把 URL 置空就连带清密钥。2026-10-05 深度 review(契约 C10)改成**不**清:
    设置页边输边存,删空 URL 准备重填 / 全选粘贴新地址的中间那次保存,就会把不回显的密钥无声抹掉。
    清理统一交给部署:URL 为空时 /deploy 不把它写进 Secret、并从 config 里清掉
    (见 test_deploy_aigc_secret_three_states)。
    """
    cur = {"aigc_studio_base_url": "https://x.example", "aigc_bypass_secret": "byp-1",
           "gpu_tier": "auto"}

    # ① 设置页置空 URL(可能只是在重填)→ 密钥原样保留,清理留给部署
    out = contract.merge_public_config(cur, {"aigc_studio_base_url": ""})
    assert out["aigc_studio_base_url"] == ""
    assert out["aigc_bypass_secret"] == "byp-1", "改 URL 的中间态把不回显的密钥无声抹掉了"

    # ② 改别的字段不能有副作用 —— 用户可能先填了密钥还没填 URL
    cur2 = {"aigc_studio_base_url": "", "aigc_bypass_secret": "byp-1", "gpu_tier": "auto"}
    out2 = contract.merge_public_config(cur2, {"gpu_tier": "top"})
    assert out2["aigc_bypass_secret"] == "byp-1", "改无关字段把密钥无声抹掉了"

    # ③ 密钥本身仍然不能经这个 API 写入(原有的两步绕过闸不许被这次改动打开)
    try:
        contract.merge_public_config(cur, {"aigc_bypass_secret": "byp-2"})
    except ValueError:
        pass
    else:
        raise AssertionError("aigc_bypass_secret 竟然能经通用 config API 写入")


def test_deploy_aigc_secret_three_states():
    """/setup 里旁路密钥必须是三态,且顺序固定:显式输入 > URL 存在则沿用 > 否则清掉。

    review 抓到第一版写成"URL 为空就清":用户在部署面板刚输入的密钥也被静默丢掉 ——
    而 /config 那条路径对"先填密钥、URL 稍后填"这个场景是特意保护过的,两边自相矛盾。
    这里取三个 guard 行整行逐字比对(子串包含会被 else-if 包一层骗过,本轮已踩四次)。
    """
    src = code_only((ROOT / "routes.py").read_text(encoding="utf-8"))
    i = src.index('_typed = (body.get("aigc_bypass_secret") or "").strip()')
    seg = src[i:i + 500]
    lines = [ln.strip() for ln in seg.splitlines() if ln.strip()]
    assert lines[:6] == [
        '_typed = (body.get("aigc_bypass_secret") or "").strip()',
        "if _typed:",
        "aigc_bypass = _typed",
        "elif aigc_base_url:",
        'aigc_bypass = cfg.get("aigc_bypass_secret", "")',
        "else:",
    ], f"密钥三态或顺序被改了。实际读到:{lines[:6]}"
    assert lines[6] == 'aigc_bypass = ""', f"URL 为空时没有真的清掉:{lines[6]!r}"


def test_fetch_stage_label_tells_the_truth_about_which_path():
    """取回阶段的文案必须按**实际走的通道**分支,不能写死「Decoding base64」。

    2026-09-03 用户反馈:8K 全景图工作流"卡在 Downloading result",下面一行是
    「Decoding base64...」,前后一小时。实际没卡 —— 大产物 >volume_threshold_mb(默认 8MB)
    走 Volume 直连下载,**根本不解码**。那句文案是无条件写死的,于是几十分钟的下载被
    显示成一句既静态、又说错了路径的提示;而"慢"和"挂住"在静态文案下完全一样。

    分流规则在云端 _comfy_ws.materialize_*:>阈值 → rec["volume_path"],否则 rec["data_base64"]。
    所以前端在调 /fetch_result 之前就能从 final.images 判断走哪条。
    """
    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")

    # ⚠ 断言必须盯**代码形态**,不能搜那句散文。写成 `"Decoding base64..." not in js`
    #   会撞上本次修复在源码里留下的解释性注释 —— 这轮已经第三次踩到"断言匹配到自己
    #   写的注释",而这次是反方向(否定式断言被注释触发,永远为假)。
    #   这里锚的是那个模板字面量本身,散文里不会出现。
    assert "${batchSuffix}Decoding base64" not in js, \
        "又出现了写死的解码文案 —— 走 Volume 时它是错的,而且一挂一小时"

    i = js.index('ctx.stage("downloading"')
    seg = js[i - 900:i + 400]
    assert "volume_path" in seg, "取回文案没有按 volume_path 分支,又变回一句写死的了"
    assert 't("run.fetch_volume"' in seg and 't("run.fetch_decode"' in seg, \
        "两条通道必须各有自己的文案"

    # 进度轮询必须存在:/fetch_result 是一次阻塞 POST,没有它大文件下载期间前端零信号
    assert "/modal_bridge/fetch_progress" in js, "没有取回进度轮询"
    # 三个数缺一不可 —— 用户明确要的是速度,而停滞时长才回答"到底卡没卡"
    for key in ("run.fetch_progress", "run.fetch_stalled"):
        assert f'"{key}"' in js, f"缺文案 {key}"
    # ⚠ 不能写 `"j.stalled_s" in js` —— 那只证明**字符串存在**,不证明分支会执行。
    #   实测:把 `if (j.stalled_s >= 20) {` 改成 `if (false) {`,该串仍留在下面那句
    #   t("run.fetch_stalled", { secs: j.stalled_s }) 里,断言照样绿(2026-09-03 当场踩到,
    #   本轮第四次同类)。和 codex 演示的"把校验包进 if false 仍能骗过字符串断言"同源。
    #   所以取整行逐字比对。
    guards = [ln.strip() for ln in js.splitlines() if "stalled_s >=" in ln]
    assert guards == ["if (j.stalled_s >= 20) {"], \
        f"停滞判据被改写或去掉了 —— 那就无法区分「慢」和「挂住」。实际读到:{guards}"
    rate = [ln.strip() for ln in js.splitlines() if "fmtRate(" in ln and "function" not in ln]
    assert rate == ["const spd = j.bps ? fmtRate(j.bps) : \"\";"], \
        f"下载速度的显示被改了(用户明确要的就是这个)。实际读到:{rate}"


def test_config_save_works_where_fchmod_is_missing(tmp_path, monkeypatch):
    """没有 os.fchmod 的平台(Windows + Python ≤3.12)上保存配置必须照常成功。

    os.fchmod 在 Windows 上 **3.13 才有**(python/cpython#113191)。ComfyUI Desktop 大量跑在
    Windows + 3.12,而 review 抓到第一版无条件调用它 —— 等于让 Windows 上每一次保存配置
    都 AttributeError,插件直接不可用。这条模拟"属性不存在",不是"调用失败":两者语义不同,
    前者要跳过,后者仍须抛(见下一条)。
    """
    import os

    monkeypatch.setattr(config, "_config_path", lambda: tmp_path / "config.json")
    monkeypatch.delattr(os, "fchmod", raising=True)
    config.save_config({"endpoint": "https://example.invalid", "bridge_api_key": "bk-x"})
    assert (tmp_path / "config.json").exists(), "无 fchmod 的平台上保存失败了"
    import json
    assert json.loads((tmp_path / "config.json").read_text())["bridge_api_key"] == "bk-x"


def test_download_stall_is_shown_even_at_zero_bytes():
    """一个字节都没到就挂住,是最坏的那种挂法 —— 停滞提示必须先于"没字节就返回"。

    review 抓到第一版 `if (!j.ok || !j.done) return;` 排在停滞判断之前:恰好让 0 字节的
    挂住永远显示不出来,而那正是用户最需要被告知的情况。整行按顺序比对。
    """
    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")
    i = js.index("/modal_bridge/fetch_progress?job_id=")
    seg = js[i:i + 1800]
    order = [ln.strip() for ln in seg.splitlines()
             if ln.strip() in ("if (!j.ok) return;",
                               "if (j.stalled_s >= 20) {",
                               "if (!j.done) return;   // 还没开始写、且没停滞 → 保持静态文案")]
    assert order == [
        "if (!j.ok) return;",
        "if (j.stalled_s >= 20) {",
        "if (!j.done) return;   // 还没开始写、且没停滞 → 保持静态文案",
    ], f"停滞判断与「无字节即返回」的顺序不对,0 字节挂住会显示不出来。实际:{order}"


def test_read_local_capability_file(tmp_path):
    """MCP 本地模式从 0600 config.json 读 capability:只读那一个键,其它情况一律空串不抛。

    0.8.36 起管理路由含 localhost 都要 capability;把 token 写进 .mcp.json / env 都会
    多一处明文落点。让同机的 MCP 进程直接读插件自己的 config.json,值不出文件。
    """
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"local_api_capability": "  cap-xyz  ", "bridge_api_key": "bk"}), encoding="utf-8")
    assert config.read_local_capability_file(str(f)) == "cap-xyz"
    f.write_text("{not json", encoding="utf-8")
    assert config.read_local_capability_file(str(f)) == ""
    f.write_text(json.dumps({"other": 1}), encoding="utf-8")
    assert config.read_local_capability_file(str(f)) == ""
    f.write_text(json.dumps({"local_api_capability": 123}), encoding="utf-8")
    assert config.read_local_capability_file(str(f)) == ""
    assert config.read_local_capability_file(str(tmp_path / "missing.json")) == ""


def test_mcp_server_reads_capability_from_config_file_and_hints_on_403():
    """mcp_server 必须接上文件读取,并在 403+capability-required 时给出可操作提示。

    mcp_server 顶层 import mcp 包(不是插件依赖),测试里不 import 它,按源码整行比对
    (子串包含会被注释/别处引用骗过,本会话已踩多次)。
    """
    src = code_only((ROOT / "mcp_server.py").read_text(encoding="utf-8"))
    lines = [ln.strip() for ln in src.splitlines() if ln.strip()]
    i = lines.index('_LOCAL_CONFIG = os.environ.get("MODAL_BRIDGE_LOCAL_CONFIG", "").strip()')
    assert lines[i + 1:i + 5] == [
        "if not _LOCAL_CAPABILITY and _LOCAL_CONFIG:",
        "sys.path.insert(0, str(Path(__file__).resolve().parent))",
        "from config import read_local_capability_file",
        "_LOCAL_CAPABILITY = read_local_capability_file(_LOCAL_CONFIG)",
    ], f"文件读取没接上或顺序变了:{lines[i:i + 5]}"
    assert 'if e.code == 403 and e.headers.get("X-Modal-Bridge-Auth") == "capability-required":' in lines, \
        "403+capability-required 没有专门处理 —— agent 只会看到裸 403"
    assert any(ln.startswith('body["hint"] = (') for ln in lines), "403 时没有 hint 字段"


def _sage_patch_cmd() -> str:
    """从 modal_image.py 源码里抽出那条 sage 补丁命令。

    用 ast 而不是 import —— modal_image 顶层 `import modal`,CI 与宿主机都不保证装了。
    """
    import ast

    src = (ROOT / "modal_app" / "modal_image.py").read_text(encoding="utf-8")
    cmds = [
        n.args[0].value
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "run_commands"
        and n.args
        and isinstance(n.args[0], ast.Constant)
        and isinstance(n.args[0].value, str)
    ]
    patch = [c for c in cmds if "tl.int64" in c]
    assert len(patch) == 1, f"期望恰好一条 sage 补丁命令,实际 {len(patch)} 条"
    return patch[0]


def test_modal_image_has_sage_patches():
    """镜像必须带 SageAttention 的三个上游缺陷补丁,且校验是 fail-closed 的。

    ① int32 行偏移溢出(**已致尾帧塌坏**):H3 的 fused QKV(seq-stride=21504)下
       行号 ≥ 2^31/21504 ≈ 99865 即 wrap 成负 → 尾几帧塌灰噪 / 偶发 illegal memory access。
    ② V 走 strided 视图时 kernel 地址算术在 uint32 域回绕(**当前打不着,前瞻防护**):
       TransposePadPermuteKernel 的 stride 与 thread_base_token 全是 uint32_t,
       回绕点 = 2^32/stride_seq = 199,729;还要 kv_len % 128 == 0(否则 core.py:976
       的 cat 把 V 物化成连续、stride 降到 128)。详见 modal_image.py 的长注释。
    ③ batch × head 数 × 长度 × head_dim 超过 int32:H3 在 H100 上长度 > 299,520 时整个进程 SIGABRT。

    三个上游都未修。这层删了不会有任何报错,只会在特定配置下静默出坏帧或崩掉,
    所以这里静态钉死它还在、且保留了全部校验闸。
    """
    import re

    cmd = _sage_patch_cmd()

    # ① int64
    assert "sed -i -E" in cmd and "offs_n" in cmd and "stride_" in cmd
    assert '" = 0' in cmd, "缺少『脆弱写法清零』断言"

    # 必须打**整个 triton/ 目录**,不能退回单文件。同一条正则在 quant_per_block.py 与
    # quant_per_block_varlen.py 也逐字命中,而那两个文件一处 int64 都没有。它们只在
    # sm86 走到,当前被 _worker_boot 的 compute_cap {8.9, 9.0} 门控挡住 —— 但那是
    # 两个独立决定之间的隐式耦合:白名单一放宽到 8.6(A10G)就无声打开同一个 bug。
    assert '"$T"/*.py' in cmd, "① 必须对整个 triton/ 目录打补丁,退回单文件会漏 quant_per_block*"
    assert "'triton'" in cmd, "取的应该是 triton 目录,不是某个具体文件"

    m = re.search(r"-ge (\d+)", cmd)
    assert m, "缺少『int64 转换够数』断言"
    assert int(m.group(1)) >= 16, (
        f"int64 下限只有 {m.group(1)},但全目录实际应命中 16 处"
        "(quant_per_thread 12 + quant_per_block 2 + quant_per_block_varlen 2)——"
        "下限设低了,漏打文件也能过闸")
    # ② v.contiguous()
    assert "v = v.contiguous()" in cmd, "缺少 V strided 补丁"
    assert "transpose_pad_permute_cuda" in cmd, "V 补丁锚点丢失"
    assert "grep -q 'v = v.contiguous()'" in cmd, "V 补丁缺少幂等判断"
    # ③ 超长序列分批算 head
    assert "bridge patch: split heads" in cmd, "缺少超长序列的 head 分批补丁"
    assert "off_(h|b) = tl" in cmd and "-ge 12" in cmd, "缺少 head / batch 偏移的 int64 补丁或它的够数断言"
    # ④ 语法校验(目录级)
    assert "ast.parse" in cmd, "缺少补丁后语法校验"
    assert "glob.glob" in cmd, "语法校验必须覆盖整个目录,不能只查单个文件"


def _fake_sage_tree(tmp, *, with_per_block=True):
    """造一棵最小的 sageattention 包树,行形态取自 d1a57a5 真源码。

    返回值可直接用 PYTHONPATH 指过去 —— 补丁命令里那两句
    `python -c "import sageattention..."` 就能原样跑,不必改命令。
    """
    import os

    pkg = os.path.join(tmp, "sageattention")
    trt = os.path.join(pkg, "triton")
    os.makedirs(trt, exist_ok=True)
    open(os.path.join(pkg, "__init__.py"), "w").close()
    open(os.path.join(trt, "__init__.py"), "w").close()

    # ① 量化 kernel:offs_n 跨整个序列(off_blk = program_id(0))→ 真有洞,必须被打
    # 计数照实反映 d1a57a5 真源码:quant_per_thread 共 12 处
    # (plain offs_n ×8、offs_n0 ×2、offs_n1 ×2),per_block 两个文件各 2 处 —— 合计 16。
    # 假树造瘦了会被 `-ge 16` 闸拦下(第一版就是这么炸的,闸本身是对的)。
    per_thread = (
        "import triton.language as tl\n"
        "def kern():\n"
        # 真源码这个文件里有 4 个 kernel,各自定义一次 off_h / off_b
        + "    off_h = tl.program_id(1)\n    off_b = tl.program_id(2)\n" * 4
        + "    offs_n = off_blk * BLK + tl.arange(0, BLK // 8) * 8 + off_tld\n"
        + "".join(
            f"    p{i} = P + offs_n[:, None] * stride_in + offs_k[None, :]\n"
            f"    q{i} = Q + offs_n[:, None] * stride_on + offs_k[None, :]\n"
            for i in range(4)
        )
        + "    a = A + offs_n0[:, None] * stride_in\n"
        "    b = B + offs_n0[:, None] * stride_on\n"
        "    c = C + offs_n1[:, None] * stride_in\n"
        "    d = D + offs_n1[:, None] * stride_on\n"
    )
    open(os.path.join(trt, "quant_per_thread.py"), "w").write(per_thread)

    if with_per_block:
        per_block = (
            "import triton.language as tl\n"
            "def kern():\n"
            "    off_h = tl.program_id(1)\n"
            "    off_b = tl.program_id(2)\n"
            "    offs_n = off_blk * BLK + tl.arange(0, BLK)\n"
            "    input_ptrs = Input + offs_n[:, None] * stride_in + offs_k[None, :]\n"
            "    output_ptrs = Output + offs_n[:, None] * stride_on + offs_k[None, :]\n"
        )
        open(os.path.join(trt, "quant_per_block.py"), "w").write(per_block)
        open(os.path.join(trt, "quant_per_block_varlen.py"), "w").write(per_block)

    # ② attention kernel:offs_n = tl.arange(0, BLOCK_N),BLOCK_N=64 → 最大 63,溢不出。
    #    形态与上面一模一样,只有 stride 名不同 —— **必须原样不动**。
    attn = (
        "import triton.language as tl\n"
        "def kern():\n"
        "    off_z = tl.program_id(2).to(tl.int64)\n"
        "    off_h = tl.program_id(1).to(tl.int64)\n"
        "    offs_n = tl.arange(0, BLOCK_N)\n"
        "    V_ptrs = V + offs_n[:, None] * stride_vn + offs_k[None, :]\n"
    )
    # 真源码有 4 个 attention 文件,各自带 2 处上游的 int64(共 8 处)。假树必须照实造满:
    # 只造 1 个时,「数全目录的 to(tl.int64)」这种松闸看上去是对的,放到真树上 12 + 8 = 20
    # 照样 ≥ 16,漏打 quant_per_block* 会被放行。
    for name in ("attn_qk_int8_per_block.py", "attn_qk_int8_per_block_causal.py",
                 "attn_qk_int8_block_varlen.py", "attn_qk_int8_per_block_causal_varlen.py"):
        open(os.path.join(trt, name), "w").write(attn)

    open(os.path.join(pkg, "quant.py"), "w").write(
        "def per_channel_fp8(v):\n"
        "    _fused.transpose_pad_permute_cuda(v, v_transposed_permutted, _tensor_layout)\n"
        "    return v\n"
    )
    # ③ 入口函数:签名与锚点行取自 d1a57a5 的 core.py
    open(os.path.join(pkg, "core.py"), "w").write(
        "def sageattn(q, k, v, tensor_layout='HND', is_causal=False, sm_scale=None, return_lse=False, **kwargs):\n"
        '    """doc"""\n'
        "    arch = get_cuda_arch_versions()[q.device.index]\n"
        "    return KERNEL(q, k, v, tensor_layout, is_causal, sm_scale, return_lse, kwargs)\n"
    )
    return pkg


def _run_sage_patch(cmd, tmp):
    """在 tmp 这棵假树上真跑补丁命令,返回 (rc, output)。"""
    import os
    import shutil
    import subprocess
    import tempfile

    binhome = tempfile.mkdtemp(prefix="mb-sage-bin-")
    real_py = shutil.which("python") or shutil.which("python3")
    link = os.path.join(binhome, "python")
    if not os.path.exists(link):
        os.symlink(real_py, link)
    env = dict(os.environ,
               PATH=binhome + os.pathsep + os.environ.get("PATH", ""),
               PYTHONPATH=tmp)
    r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env)
    return r.returncode, r.stdout + r.stderr


def test_sage_patch_actually_runs_and_hits_exactly_the_right_lines():
    """**真跑那条 sage 补丁命令**,把两条边界都锁住 —— 不是检查源码字符串。

    为什么必须真跑:同文件里那条 test_modal_image_has_sage_patches 是字符串检查,
    而 2026-09-02 这一轮它对一个真 bug **毫无反应** —— 当时残留断言被写成宽松的
    `stride_` 任意后缀,把 attn_qk_int8_*.py 里 4 处安全代码算成残留,144 条测试
    全绿,是**镜像构建炸了**才发现。字符串检查看不出范围对不对。

    两条边界(缺一不可):
      · 范围要够宽 —— quant_per_block* 必须被打(它们和 quant_per_thread 同样是
        `offs_n = off_blk * BLK + ...`,off_blk 是 program_id(0),跨整个序列);
      · 范围不能更宽 —— attn_qk_int8_* 里的 `stride_vn` 必须**原样不动**
        (那里 `offs_n = tl.arange(0, BLOCK_N)`,BLOCK_N=64,最大 63,溢不出;
        跨序列部分靠指针累加,而上游已把 off_z/off_h 转成 int64)。
    """
    import os
    import tempfile

    cmd = _sage_patch_cmd()
    tmp = tempfile.mkdtemp(prefix="mb-sage-")
    pkg = _fake_sage_tree(tmp)

    rc, out = _run_sage_patch(cmd, tmp)
    assert rc == 0, f"补丁命令在正常树上失败了: {out}"
    assert "sage patches OK" in out, out

    trt = os.path.join(pkg, "triton")

    def read(name):
        return open(os.path.join(trt, name), encoding="utf-8").read()

    # 范围够宽:三个量化文件都打上,且不留脆弱写法
    for name, want in (("quant_per_thread.py", 12), ("quant_per_block.py", 2),
                       ("quant_per_block_varlen.py", 2)):
        src = read(name)
        got = src.count(".to(tl.int64)[:, None] * stride_")
        assert got == want, f"{name} 期望 {want} 处行偏移 int64,实际 {got}"
        assert "offs_n[:, None] * stride_in" not in src, f"{name} 仍有脆弱写法"
        assert "offs_n[:, None] * stride_on" not in src, f"{name} 仍有脆弱写法"

    # head / batch 偏移:每个定义都转,不留 32 位的
    for name, want in (("quant_per_thread.py", 4), ("quant_per_block.py", 1), ("quant_per_block_varlen.py", 1)):
        src = read(name)
        for var, dim in (("off_h", 1), ("off_b", 2)):
            assert src.count(f"{var} = tl.program_id({dim}).to(tl.int64)\n") == want, f"{name} 的 {var} 没转全:\n{src}"
            assert f"{var} = tl.program_id({dim})\n" not in src, f"{name} 的 {var} 还有 32 位定义"

    # 范围不更宽:attention kernel 的 stride_vn 一个字节都不许动
    attn = read("attn_qk_int8_per_block.py")
    assert "offs_n[:, None] * stride_vn" in attn, \
        "stride_vn 被改了 —— 那里 offs_n 最大 63,不该动;改了会让『哪里真有洞』失真"
    assert attn.count("to(tl.int64)") == 2, "attention kernel 里只该有上游自带的两处 int64"

    # ② V contiguous:恰好一处,且在调用之前
    q = open(os.path.join(pkg, "quant.py"), encoding="utf-8").read()
    assert q.count("v = v.contiguous()") == 1, q
    assert q.index("v = v.contiguous()") < q.index("_fused.transpose_pad_permute_cuda"), \
        "contiguous 必须在调用之前"

    # 幂等:再跑一次不重复改、也不报错
    rc2, out2 = _run_sage_patch(cmd, tmp)
    assert rc2 == 0, f"幂等路径失败: {out2}"
    assert ".to(tl.int64).to(tl.int64)" not in read("quant_per_thread.py"), "第二次跑重复转换了"
    q2 = open(os.path.join(pkg, "quant.py"), encoding="utf-8").read()
    assert q2.count("v = v.contiguous()") == 1, "第二次跑重复插入了"
    core = open(os.path.join(pkg, "core.py"), encoding="utf-8").read()
    assert core.count("bridge patch: split heads") == 1, "head 分批被重复插入"


def test_sage_patch_fails_closed_when_a_file_is_missing():
    """少打一个文件必须让**构建失败**,而不是悄悄少覆盖。

    这正是 2026-09-02 之前的状态:补丁只打 quant_per_thread.py,quant_per_block*
    漏着;而当时的断言是 `to(tl.int64) >= 4` —— **计数只能证明「打过」,证明不了
    「打全了」**,于是漏打一直没被发现。现在的 int64 下限 16 就是为了挡住这个。

    副作用是上游若删掉 quant_per_block* 会让构建失败 —— 这是刻意的:那种结构变更
    必须由人重新核一遍分派,不能默认放行。
    """
    import tempfile

    cmd = _sage_patch_cmd()
    tmp = tempfile.mkdtemp(prefix="mb-sage-short-")
    _fake_sage_tree(tmp, with_per_block=False)   # 只有 quant_per_thread(12 处)

    rc, out = _run_sage_patch(cmd, tmp)
    assert rc != 0, f"少了 quant_per_block* 却通过了闸 —— 漏打会被静默放行: {out}"
    assert "sage patches OK" not in out, out


def test_sage_patch_splits_heads_only_when_int32_would_overflow():
    """真跑补丁后**真调**改过的 sageattn(假张量,不需要 torch / GPU),锁住分批的行为。

    假 kernel 按真 kernel 的补齐规则算 32 位要装的量:长度补到 128 的倍数,head_dim 补到 64 / 128。
    每次真正调 kernel 都必须压在 2^31 以内,head 不重不漏、顺序不变;普通长度仍是一次调用;
    分不了的必须抛 RuntimeError(ComfyUI 会接住并改用 pytorch attention),而不是照样进 kernel。
    """
    import importlib.util
    import os
    import tempfile
    from types import SimpleNamespace

    tmp = tempfile.mkdtemp(prefix="mb-sage-split-")
    pkg = _fake_sage_tree(tmp)
    rc, out = _run_sage_patch(_sage_patch_cmd(), tmp)
    assert rc == 0, out

    class T:
        device = SimpleNamespace(index=0)

        def __init__(self, shape, head_dim_index, heads):
            assert shape[head_dim_index] == len(heads)
            self.shape, self.hi, self.heads = shape, head_dim_index, heads

        def size(self, d):
            return self.shape[d]

        def narrow(self, dim, start, n):
            assert dim == self.hi, "切错了维:只该沿 head 切"
            shape = list(self.shape)
            assert n > 0 and start + n <= shape[dim]
            shape[dim] = n
            return T(tuple(shape), self.hi, self.heads[start:start + n])

    def cat(ts, dim):
        assert dim == ts[0].hi, "拼错了维:只该沿 head 拼"
        heads = [h for t in ts for h in t.heads]
        shape = list(ts[0].shape)
        shape[dim] = len(heads)
        return T(tuple(shape), dim, heads)

    calls = []

    def kernel(q, k, v, layout, causal, scale, lse, kwargs):
        seq = 2 if layout == "HND" else 1
        length = -(-max(q.size(seq), k.size(seq)) // 128) * 128
        dim = 64 if q.size(3) <= 64 else 128
        calls.append((len(q.heads), q.size(0) * len(q.heads) * length * dim))
        assert k.shape == v.shape and k.heads == v.heads and (causal, scale, kwargs) == (False, 0.5, {"smooth_k": False})
        return q

    spec = importlib.util.spec_from_file_location("mb_fake_sage_core", os.path.join(pkg, "core.py"))
    core = importlib.util.module_from_spec(spec)
    core.torch, core.get_cuda_arch_versions, core.KERNEL = SimpleNamespace(cat=cat), lambda: ["sm90"], kernel
    spec.loader.exec_module(core)

    def run(lq, layout="HND", batch=1, heads=56, lk=None, dim=128, kv_heads=None, **kw):
        calls.clear()

        def make(length, n):
            shape = (batch, n, length, dim) if layout == "HND" else (batch, length, n, dim)
            return T(shape, 1 if layout == "HND" else 2, list(range(n)))

        q, kv = make(lq, heads), make(lk or lq, kv_heads or heads)
        got = core.sageattn(q, kv, kv, tensor_layout=layout, sm_scale=0.5, smooth_k=False, **kw)
        assert got.shape == q.shape and got.heads == q.heads, "输出形状变了,或 head 丢了、重了、乱序了"
        assert max(size for _, size in calls) < 2 ** 31, calls
        return [n for n, _ in calls]

    for layout in ("HND", "NHD"):
        assert run(90_720, layout) == [56], "普通长度不该分批"
        assert run(299_520, layout) == [56], "阈值以内最长的 128 倍数,不该分批"
        # 299,521 本身没超,补到 299,648 就超了:不按 128 取整会漏
        assert run(299_521, layout) == [55, 1]
        assert run(368_640, layout) == [45, 11]
        # head_dim 96 会先补到 128;按 96 算会以为还装得下
        assert run(320_000, layout, dim=96) == [52, 4]
        assert run(320_000, layout, dim=48) == [56], "48 补到 64,仍在范围内"
        # Q / K 长度不同时看长的那个;batch 也占这 32 位
        assert len(run(1_000, layout, lk=368_640)) == 2 and len(run(368_640, layout, lk=1_000)) == 2
        assert run(160_000, layout, batch=3) == [34, 22]

    # 没超就原样放行;超了又分不了 → 抛异常,一次 kernel 都不许进
    assert run(90_720, return_lse=True) == [56] and run(90_720, kv_heads=8) == [56]
    for kw in ({"lq": 368_640, "return_lse": True}, {"lq": 299_648, "kv_heads": 8},
               {"lq": 65_536, "batch": 257, "heads": 1}):
        try:                       # 不用 pytest.raises:CI 有一条不装 pytest 的自跑路径
            run(**kw)
        except RuntimeError as e:
            assert "int32" in str(e), e
        else:
            raise AssertionError(f"分不了却没有抛异常: {kw}")
        assert not calls, f"分不了却进了 kernel: {kw}"


def test_sage_patch_fails_closed_when_head_offset_is_spelled_differently():
    """上游换了 off_h 的写法(sed 认不出)时必须让构建失败,不能当成「没有残留」放行。"""
    import os
    import tempfile

    tmp = tempfile.mkdtemp(prefix="mb-sage-headoff-")
    pkg = _fake_sage_tree(tmp)
    p = os.path.join(pkg, "triton", "quant_per_thread.py")
    src = open(p, encoding="utf-8").read()
    open(p, "w", encoding="utf-8").write(src.replace("off_h = tl.program_id(1)", "off_h = tl.program_id(axis=1)"))
    rc, out = _run_sage_patch(_sage_patch_cmd(), tmp)
    assert rc != 0 and "sage patches OK" not in out, out


def test_sage_patch_fails_closed_when_entry_point_changes():
    """sageattn 的锚点行变了时必须让构建失败,不能悄悄少一个补丁。"""
    import os
    import tempfile

    tmp = tempfile.mkdtemp(prefix="mb-sage-entry-")
    pkg = _fake_sage_tree(tmp)
    p = os.path.join(pkg, "core.py")
    src = open(p, encoding="utf-8").read()
    open(p, "w", encoding="utf-8").write(src.replace("[q.device.index]", "[0]"))
    rc, out = _run_sage_patch(_sage_patch_cmd(), tmp)
    assert rc != 0 and "sage patches OK" not in out, out


def test_no_api_key_in_query_string():
    """鉴权 key 不得出现在 query string 里。

    query 会落进反代 / CDN 访问日志、浏览器历史和 Referer,是长期暴露面。
    GET 一律走 X-Bridge-Key 头(云端 modal_app 仍兼容旧的 ?key=,但本仓库自己的
    客户端不许再往 query 里放)。这条测试钉死方向,防止新代码顺手写回 params={"key": ...}。
    """
    import re

    bad = []
    pat = re.compile(r'(?:params|urlencode\()\s*=?\s*\{[^}]*["\']key["\']\s*:')
    for f in ("bridge_client.py", "modal_client.py", "routes.py", "web/modal_bridge.js"):
        p = ROOT / f
        if not p.exists():
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if pat.search(line):
                bad.append(f"{f}:{i}: {line.strip()}")
    assert not bad, "这些地方把 key 放进了 query:\n" + "\n".join(bad)

    # 反向:客户端确实在用请求头
    assert 'X-Bridge-Key' in (ROOT / "bridge_client.py").read_text(encoding="utf-8")
    assert 'X-Bridge-Key' in (ROOT / "modal_client.py").read_text(encoding="utf-8")


def test_advanced_toggles_not_in_setup_panel():
    """SageAttention 与 AIGC Studio 必须留在设置页的 Advanced,不许回到 Modal Setup 面板。

    两者都是少数人才用的进阶功能,曾经占着部署面板最显眼的位置,逼每个新用户先读懂
    两段免责说明才敢点部署。

    AIGC 的两个字段在 2026-08-31 从「面板输入 + 设置页开关」改成**全部放设置页**
    (用户明确选择):URL 用 text、旁路密钥用 password。已知代价是设置值会明文落进
    comfy.settings.json(0644、前端可读),password 只遮显示不改存储 —— 换来配置集中在一处。
    """
    src = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")

    # ① 面板里不该再有这些控件
    assert 'id="mb-dep-sage"' not in src, "SageAttention 复选框被挪回了 Setup 面板"
    # AIGC 的两个字段刻意分处两地:URL 在设置页(非凭据、可经 /config 写),
    # 旁路密钥留在面板的专用密码框(凭据,不进 comfy.settings.json)。
    assert 'id="mb-dep-aigc-url"' not in src, "AIGC URL 应该在设置页,不该回到面板"

    # ② sage 开关：注册、默认关、归 Advanced
    i = src.find('id: "ModalBridge.useSageAttention"')
    assert i > 0, "设置项 ModalBridge.useSageAttention 没注册"
    block = src[i:i + 400]
    assert "defaultValue: false" in block, "sage 默认值不是 false"
    assert '"Advanced"' in block, "sage 没归到 Advanced 分组"

    # ③ 只有 URL 进 Settings；**密钥绝不能是 ComfyUI Setting**
    k = src.find('id: "ModalBridge.aigcStudioUrl"')
    assert k > 0, "设置项 ModalBridge.aigcStudioUrl 没注册"
    blk = src[k:k + 400]
    assert '"Advanced"' in blk and 'type: "text"' in blk
    assert "syncAigcFieldToConfig" in blk, "URL 没有把值同步回 config"

    # ⚠ 旁路密钥是凭据。注册成 ComfyUI Setting 会明文落进 comfy.settings.json(0644),
    # 且任何第三方 custom node 的 JS 都读得到;而 /config 的 allowlist 是为挡住
    # 「先改配置再取 key」那类两步绕过设的,把凭据加进去等于自己开口子。
    # 2026-08-31 一度两者都进了 Settings —— 结果是最糟的组合:泄露面扩大,而 allowlist
    # 又拒收,部署根本没拿到新值(codex review 抓到)。密钥只走部署面板的专用密码框。
    assert 'id: "ModalBridge.aigcBypassSecret"' not in src, \
        "旁路密钥不许注册成 ComfyUI Setting(明文落盘 + 第三方插件可读)"
    assert 'id="mb-dep-aigc-bypass"' in src, "部署面板缺少密钥的专用密码框"
    assert 'setSettingValue("ModalBridge.aigcStudioUrl"' in src, "URL 应当用 config 真值回填"

    import contract as _c
    assert "aigc_studio_base_url" in _c.PUBLIC_CONFIG_WRITE_FIELDS, \
        "URL 不在 allowlist 里,设置页改了也写不进 config"
    assert "aigc_bypass_secret" not in _c.PUBLIC_CONFIG_WRITE_FIELDS, \
        "凭据进了通用 config allowlist —— 那道闸就是为挡住这个而设的"


def test_all_settings_share_one_category():
    """所有 ModalBridge 设置项必须显式写 category,且顶级分类名一致。

    不写 category 时 ComfyUI 按 id 的 "." 拆分归类(ModalBridge.batchCount → 分类
    "ModalBridge"、小节 "batchCount"),于是顶级名只能是无空格的 "ModalBridge",
    且每个设置各占一个小节。只要有一项写了带空格的 "Modal Bridge",就会和没写的
    那些在设置页分裂成两个同名分类 —— 2026-08-30 真踩过。
    """
    import re

    src = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")
    blk = src[src.index("const SETTINGS = ["):]
    blk = blk[:blk.index("\n];")]

    ids = re.findall(r'id:\s*"(ModalBridge\.\w+)"', blk)
    assert len(ids) >= 8, f"只解析到 {len(ids)} 个设置项,正则可能失效"

    cats = re.findall(r'category:\s*\[\s*"([^"]+)"\s*,\s*"([^"]+)"', blk)
    assert len(cats) == len(ids), (
        f"{len(ids)} 个设置项里只有 {len(cats)} 个写了 category —— "
        "漏写的会按 id 前缀单独归类,设置页出现两个 Modal Bridge"
    )
    tops = {c[0] for c in cats}
    assert len(tops) == 1, f"顶级分类名不统一: {sorted(tops)}"
    subs = {c[1] for c in cats}
    assert subs <= {"General", "Advanced"}, f"意外的小节名: {sorted(subs - {'General', 'Advanced'})}"


def test_sage_copy_matches_worker_gate():
    """SageAttention 的用户文案必须和 worker 的实际门控一致。

    worker 用 compute_cap 白名单门控(modal_app.py 的 `cap in ("8.9", "9.0")`),
    即 L40S(sm_89)与 H100(sm_90)都生效、B200(sm_100)回退 SDPA。
    2026-08-30 踩过:把 multiarch wheel 之前的旧文案(「仅 H100 生效」)搬进了设置页,
    会误导用户为了用 sage 去选更贵的 H100。
    """
    gate = (ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8")
    assert '("8.9", "9.0")' in gate, "worker 门控白名单变了,文案断言需要同步更新"

    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")
    i = js.find('"set.sage":')
    assert i > 0, "set.sage 文案不见了"
    block = js[i:i + 1600]
    assert "L40S" in block, "sage 文案没提 L40S —— 但 worker 门控放行 sm_89"
    assert "仅标准档 H100 生效" not in block, "又抄回了 multiarch wheel 之前的旧文案"
    assert "Standard H100 tier only" not in block, "英文文案仍是旧的 H100-only 说法"


def test_no_runtime_pip_install_anywhere():
    """包里不许有「运行时用 subprocess 装包」——ComfyUI Registry 的硬禁令。

    官方原文:「Runtime package installation through subprocess calls is not permitted.」
    2026-08-30 定位到这是 0.8.x 连续被判 Flagged 的最可能原因(0.7.9 里同样有这段代码,
    只是当时规则还没收紧)。依赖统一由 ComfyUI Manager 装(pyproject.dependencies +
    requirements.txt),自写节点的依赖改在镜像 build 期装(_local_nodes_data.py)。

    这里扫真实代码行(剥掉注释与文档串),避免把说明文字误判成调用。
    """
    import ast

    # 只扫 git 跟踪的文件 —— 那正是 `comfy node publish` 会打进 Registry 包的内容。
    # 不用 rglob:插件目录下有第三方 lib/(已 gitignore、不进包),扫它既慢又会误报。
    out = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    rels = [x for x in out.stdout.splitlines() if x.strip()] if out.returncode == 0 else []
    assert rels, "拿不到 git 跟踪的 py 文件清单(不在 git 仓库?),该测试失去意义"

    offenders = []
    for rel in rels:
        if rel.startswith("tests/"):
            continue
        try:
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        except Exception:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            # 取所有字面量字符串实参（含列表里的），拼起来判断是不是 pip 安装命令
            flat = []
            for a in ast.walk(node):
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    flat.append(a.value)
            joined = " ".join(flat)
            if "pip" in joined and "install" in joined:
                fn = node.func
                name = getattr(fn, "attr", None) or getattr(fn, "id", "")
                if name in ("run", "Popen", "call", "check_call", "check_output", "system"):
                    offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, "运行时装包(Registry 禁令):\n  " + "\n  ".join(offenders)


def test_local_node_reqs_roundtrip_and_sanitize(tmp_path):
    """自写节点依赖:收集时要剔掉在云端没有意义的行,并能写入/读回。

    -r/-e/-f/--index-url/本地路径在云端没有对应的文件系统上下文,必须剔除；
    远程 wheel 和 git+ VCS 是合法云端依赖,必须保留。
    """
    import local_nodes as ln
    import node_sync as ns

    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "requirements.txt").write_text(
        "# c\ntorch>=2.0\n\nnumpy==1.26.4\n-r other.txt\n-e .\nhttps://x/y.whl\n"
        "git+https://github.com/x/y.git@abc#egg=y\n--index-url http://p\n",
        encoding="utf-8")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "requirements.txt").write_text("numpy==1.26.4\nrich\n", encoding="utf-8")
    (tmp_path / "c").mkdir()          # 没有 requirements

    got = ln.collect_requirements(["a", "b", "c", "../escape"], tmp_path)
    assert got == ["torch>=2.0", "numpy==1.26.4", "https://x/y.whl",
                   "git+https://github.com/x/y.git@abc#egg=y", "rich"], got

    old = ns.LOCAL_REQS_FILE
    try:
        ns.LOCAL_REQS_FILE = tmp_path / "_local_nodes_data.py"
        ns.write_local_node_reqs(got)
        assert ns.read_local_node_reqs() == got
        ns.write_local_node_reqs([])
        assert ns.read_local_node_reqs() == []
    finally:
        ns.LOCAL_REQS_FILE = old


def test_local_node_upload_carries_dependency_manifest(tmp_path, monkeypatch):
    """zip/digest/requirements manifest 必须同批上传,供另一台机器重建依赖层。"""
    import json
    import types
    import local_nodes as ln

    node = tmp_path / "private_node"
    node.mkdir()
    (node / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (node / "requirements.txt").write_text(
        "numpy==1.26.4\ngit+https://github.com/x/y.git\n", encoding="utf-8")

    uploaded = {}

    class Batch:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def put_file(self, src, dst): uploaded[dst] = src.read()

    class Vol:
        def batch_upload(self, force=False):
            assert force is True
            return Batch()

    monkeypatch.setattr(ln, "_mv", lambda: types.SimpleNamespace(get_volume=lambda cfg: Vol()))
    result = ln.upload_local_nodes({}, ["private_node"], tmp_path)
    assert not result["failed"]
    manifest = json.loads(uploaded["_local_nodes/private_node.requirements.json"])
    assert manifest == ["numpy==1.26.4", "git+https://github.com/x/y.git"]


def test_legacy_local_node_without_manifest_forces_migration(tmp_path, monkeypatch):
    """旧 zip digest 即使相同,缺 manifest 也必须重传一次。"""
    import local_nodes as ln

    node = tmp_path / "private_node"
    node.mkdir()
    (node / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    files, _ = ln.scan_node_dir(node)
    digest = ln.compute_digest(files)
    monkeypatch.setattr(ln, "volume_digests", lambda cfg, folders: {"private_node": digest})
    monkeypatch.setattr(ln, "volume_local_node_requirements", lambda cfg, folders, **kw: {})
    plan = ln.plan_local_uploads({}, ["private_node"], tmp_path)
    assert [x["folder"] for x in plan["upload"]] == ["private_node"]
    assert not plan["uptodate"]


def test_output_path_jail():
    """volume_path 必须囚在 _outputs/<job_id>/ 内。

    这条路(routes._write_results)**绕过云端 fetch_endpoint、直连 Volume SDK**,
    云端那道校验管不到;而 volume_path 整个来自浏览器提交的 modal_state。
    伪造成 models/... 就能把上传过的模型下载走**并删掉**(取回后即删是既定行为),
    删除不可逆 —— 几十 GB 的模型重传代价极高。
    """
    from contract import is_safe_output_path as ok

    assert ok("job1", "_outputs/job1/a.png")
    assert ok("job1", "_outputs/job1/sub/a.png")
    # 攻击向量
    assert not ok("job1", "models/checkpoints/x.safetensors")
    assert not ok("job1", "_local_nodes/foo.zip")
    assert not ok("job1", "_outputs/job2/a.png")          # 别人的 job
    assert not ok("job1", "_outputs/job1/../../models/x")
    assert not ok("job1", "./_outputs/job1/a.png")
    assert not ok("job1", "_outputs/job1//a.png")
    assert not ok("job1", "")
    assert not ok("job1", None)
    assert not ok("job1", "_outputs/job10/a.png")         # 前缀相近的别的 job


def test_output_path_jail_identical_local_and_cloud():
    """云端 fetch_endpoint 里另有一份同规则实现(云端不能 import contract)。

    ⚠ 两边不能逐字比较:本地必须用 posixpath.normpath —— 插件会跑在 Windows 上,
    而 os.path.normpath 在 Windows 会把 / 转成 \\,把合法路径判成越界。
    云端跑在 Linux 容器里,两者等价。所以这里比对的是「三重判据都在」。
    """
    cloud = (ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8")
    i = cloud.find('prefix = f"_outputs/{job_id}/"')
    assert i > 0, "云端的输出路径囚笼不见了"
    seg = cloud[i:i + 320]
    assert "startswith(prefix)" in seg, "云端缺前缀校验"
    assert '".." in path' in seg, "云端缺 .. 校验"
    assert "normpath(path)" in seg, "云端缺规范化校验"

    local = (ROOT / "contract.py").read_text(encoding="utf-8")
    assert "posixpath.normpath" in local, "本地必须用 posixpath(Windows 兼容)"
    assert 'f"_outputs/{job_id}/"' in local, "本地缺前缀校验"


def test_write_results_actually_calls_the_jail():
    """routes._write_results 必须在用 vp 之前调用囚笼 —— 光有函数没人调等于没有。

    这是静态检查(比对源码顺序),不是真实调用:routes.py 用相对导入且依赖
    aiohttp/server,单测里 import 不进来。covering 真实路由需要另起一套测试基建
    (codex review 也指出了这个缺口),在那之前先用顺序断言挡住"摘掉调用"这类回归 ——
    上一版测试就漏过了它。
    """
    src = (ROOT / "routes.py").read_text(encoding="utf-8")
    i = src.index("async def _write_results(")
    body = src[i:src.index("\n\n\n", i)]

    call = body.find("contract.is_safe_output_path(job_id, vp)")
    dl = body.find("download_volume_file")
    rm = body.find("remove_volume_path")
    assert call > 0, "_write_results 里没调用 is_safe_output_path —— 囚笼被摘了"
    assert dl > 0 and rm > 0, "下载/删除调用不见了,测试锚点需更新"
    assert call < dl, "囚笼必须在 download_volume_file 之前"
    assert call < rm, "囚笼必须在 remove_volume_path 之前"


def test_execution_error_never_becomes_completed():
    """ComfyUI 报 execution_error 时必须让任务失败,不能因为 history 里有前序产物就当成功。

    旧写法 `if not execution_done and not errors: raise` 在 errors 非空时**不抛**,
    于是继续往下从 history 捞产物返回,而 worker 那边无条件写 completed。
    一个 BrokenNode 报错的工作流,只要前面某节点落过一张图,就会被报成"成功"、
    照常计费、还被当完整产物交付出去。

    静态检查:错误分支必须在 discover_outputs 之前 raise。真实的 WS 时序测试需要
    另起基建(codex review 指出的缺口),在那之前先挡住这类回归。
    """
    src = (ROOT / "modal_app" / "_comfy_ws.py").read_text(encoding="utf-8")

    raise_at = src.find('raise RuntimeError("工作流执行出错')
    discover_at = src.find("refs = discover_outputs(")
    assert raise_at > 0, "execution_error 的失败分支不见了 —— 错误会被吞成 completed"
    assert discover_at > 0, "discover_outputs 调用不见了,测试锚点需更新"
    assert raise_at < discover_at, "必须在捞产物之前就失败"

    # 旧的「errors 非空反而不抛」写法不许回来
    assert "if not execution_done and not errors:" not in src, \
        "回退成了 errors 非空时不抛的旧逻辑"

    # worker 侧确实会把异常转成 failed（否则上面的 raise 白抛）
    worker = (ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8")
    assert '"status": "failed"' in worker, "worker 不再把异常写成 failed"


def test_find_local_model_stays_in_root(tmp_path):
    """模型查找必须囚在 roots 内 —— filename 来自工作流 JSON,找到的文件会被上传进 Volume。

    ⚠ Python 的 `Path("/models") / "/etc/passwd"` **丢弃左边**,直接等于那个绝对路径。
    所以不能只靠"拼一下再判 is_file",必须 resolve 后确认仍在 root 内。
    符号链接也要挡:rglob 的结果天然在 root 下,但链接可以指到外面。
    """
    import os as _os
    import modal_volume as mv

    root = tmp_path / "models"
    root.mkdir()
    (root / "ok.safetensors").write_bytes(b"x")
    outside = tmp_path / "secrets"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"s")

    assert mv.find_local_model("ckpt", "ok.safetensors", [root]) is not None
    assert mv.find_local_model("ckpt", str(outside / "secret.txt"), [root]) is None   # 绝对路径
    assert mv.find_local_model("ckpt", "../secrets/secret.txt", [root]) is None       # ..
    try:
        _os.symlink(outside / "secret.txt", root / "link.safetensors")
    except (OSError, NotImplementedError):
        return                                    # Windows 无权限建链接时跳过这一段
    assert mv.find_local_model("ckpt", "link.safetensors", [root]) is None            # 符号链接

    # 真实 resolver 先走 ComfyUI folder_paths.get_full_path；该命中也必须过同一囚笼，
    # 不能只修 fallback 的 find_local_model。
    src = (ROOT / "routes.py").read_text(encoding="utf-8")
    i = src.index("def _local_model_resolver()")
    body = src[i:src.index("\n\n\n", i)]
    get_full = body.index("folder_paths.get_full_path")
    cage = body.index("modal_volume.is_path_within_roots")
    returned = body.index("return Path(full)")
    assert get_full < cage < returned


def test_volume_download_is_atomic():
    """Volume 下载必须写 .part 再 rename。

    直接写正式名的话,下载中断会在 ComfyUI 的 output 里留下一个**看起来完整**的
    截断视频/3D 文件,用户点开才发现坏了,同名去重还会把它当成已存在的产物。
    """
    src = (ROOT / "modal_volume.py").read_text(encoding="utf-8")
    i = src.index("def download_volume_file(")
    body = src[i:src.index("\n\ndef ", i)]
    assert '".part"' in body, "下载没写 .part"
    assert "os.replace(" in body, "没有原子 rename"
    assert body.index('".part"') < body.index("os.replace("), "顺序不对"


def test_commit_failure_is_not_completed():
    """Volume commit 失败必须让任务失败,不能照样写 completed。

    commit 失败 = 本地 SDK 看不到刚写进 _outputs 的文件。以前只 print 一句就继续,
    用户看到"成功"却取不回产物,且没有任何线索指向真实原因。
    """
    src = (ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8")
    i = src.index("models_vol.commit()")
    seg = src[i:i + 700]
    assert '"status": "failed"' in seg, "commit 失败没写 failed"
    assert "raise" in seg, "commit 失败没有中断流程"
    completed_at = seg.find('"status": "completed"')
    assert completed_at == -1 or seg.index('"status": "failed"') < completed_at, \
        "failed 分支必须在写 completed 之前"


def test_explicit_tier_never_routed_to_cpu():
    """用户显式选了 GPU 档位时,不许再用"扫不到模型"把它推翻成 CPU worker。

    以前 needs_gpu 只看 extract_required_models():只要工作流里扫不到本地模型文件名,
    哪怕用户明明选了 H100,也照样被送进强制 --cpu 的 worker。而那条推断本身不可靠 ——
    节点内部下载权重、无模型文件的 CUDA/Triton 图像处理与 3D/光流节点、模型参数不是
    文件名字符串的节点,都扫不到却真要 GPU。给错 CPU = 跑不动耗到超时、白烧钱零产出。
    """
    # 断言全部只看真代码:注释里也讲了 cpu_tier_when_no_model,不挖空的话
    # 把判据从代码里删掉、只留注释,这条测试照样绿(2026-09-02 变异实测)。
    src = code_only((ROOT / "routes.py").read_text(encoding="utf-8"))
    i = src.index("needs_gpu = (")
    expr = src[i:src.index(")", src.index("cpu_tier_when_no_model", i))]

    assert '_tier_sel != "auto"' in expr, "显式选档没有短路成 needs_gpu"
    assert "extract_required_models(prompt)" in expr, "丢了原有的模型扫描判据"
    assert "cpu_tier_when_no_model" in expr, "没接策略开关"

    # 开关默认值必须是 True —— 改默认等于改所有既有用户的账单，那是用户的决定
    import config as cfg_mod
    assert cfg_mod.DEFAULT_CONFIG["cpu_tier_when_no_model"] is True, \
        "改这个默认值会改变既有用户的账单模型,应由用户显式决定"


def test_cli_deploy_keeps_secret_fields_and_atomic_config():
    """CLI 部署不能丢 Secret 字段,也不能绕过 config 的原子写 + 0600。

    以前 secret_create_cmd 只传了 hf_token 和 bridge_key,comfy_api_key / aigc_* 吃函数
    默认的空串 —— 用 CLI 部署一次,工作流里的 ComfyUI API 节点鉴权和 aigc-r2 交付就
    静默失效(config 里明明配着)。config 又是直接 write_text:非原子(写一半崩 → 半个
    JSON → 加载静默回落默认值,表现成"配置没了"),权限还是 0644,而里面有四种凭据。
    """
    src = (ROOT / "deploy.py").read_text(encoding="utf-8")

    # 2026-10-05:改用合并语义的 secret_upsert_cmd(参数顺序与 secret_create_cmd 相同),字段要求不变
    i = src.index("secret_upsert_cmd(")
    call = src[i:src.index(")", src.index("aigc_bypass_secret", i))]
    for field in ("comfy_api_key", "aigc_studio_base_url", "aigc_bypass_secret"):
        assert field in call, f"CLI 部署漏传 Secret 字段: {field}"

    assert "save_config(" in src, "config 写入没走 save_config(原子 + 0600)"
    assert "CONFIG_DST.write_text" not in src, "还在直接 write_text 写 config"
    # 别再宣称与 GUI 等价 —— 它确实少做了几步
    assert "不等价于 GUI" in src, "docstring 应如实交代与 GUI 的差距"


def test_admin_capability_closes_bridge_key_and_config_bypass():
    """本机 Origin 边界识别；管理路由必须 capability，且通用 config 不能改安全字段。"""
    from contract import is_direct_loopback_request, merge_public_config

    assert is_direct_loopback_request("127.0.0.1", "127.0.0.1:8188")
    assert is_direct_loopback_request("::1", "[::1]:8188")
    assert is_direct_loopback_request("::ffff:127.0.0.1", "localhost:8188")
    assert not is_direct_loopback_request("10.0.0.23", "10.0.0.5:8188")
    # 反向代理的 TCP peer 是 loopback,但浏览器访问 Host 是外部域名,不能当本机。
    assert not is_direct_loopback_request("127.0.0.1", "comfy.example.com")
    # 即使代理把 Host 也改成上游 localhost,常见 X-Forwarded-For 仍能识别远端。
    assert not is_direct_loopback_request("127.0.0.1", "127.0.0.1:8188", "10.0.0.23")

    cur = {"gpu_tier": "auto", "local_api_capability": "lc-secret",
           "bridge_api_key": "bk-secret"}
    assert merge_public_config(cur, {"gpu_tier": "top"})["gpu_tier"] == "top"
    for forbidden in ("local_api_capability", "bridge_api_key", "allow_remote_bridge_key"):
        with raises(ValueError):
            merge_public_config(cur, {forbidden: "attacker"})

    src = (ROOT / "routes.py").read_text(encoding="utf-8")
    # /modal_bridge/bridge_key 已整段删除(契约 C9,2026-10-05):回吐 key 的入口一个都不留。
    assert '"/modal_bridge/bridge_key"' not in src, "回吐 bridge key 的路由又回来了"

    i = src.index('@routes.post("/modal_bridge/config")')
    config_body = src[i:src.index("@routes.", i + 10)]
    assert "@_admin_only" in config_body
    assert "contract.merge_public_config" in config_body


def test_local_api_capability_is_persistent_and_private(tmp_path, monkeypatch):
    import stat
    import config as cfg_mod

    path = tmp_path / "config.json"
    monkeypatch.setattr(cfg_mod, "_config_path", lambda: path)
    first = cfg_mod.ensure_local_api_capability()
    second = cfg_mod.ensure_local_api_capability()
    assert first == second and first.startswith("lc-") and len(first) >= 40
    assert cfg_mod.load_config()["local_api_capability"] == first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_privileged_local_routes_are_all_admin_guarded():
    """只有脱敏配置/健康/平台状态/版本四个 GET 可匿名；其余路由不能漏装 guard。"""
    import re

    src = (ROOT / "routes.py").read_text(encoding="utf-8")
    public = {
        ("get", "/modal_bridge/config"),
        ("get", "/modal_bridge/health"),
        ("get", "/modal_bridge/platform_status"),
        ("get", "/modal_bridge/version"),
    }
    # /submit 在 guard 外面多套一层 @_tag_submit_origin(给 403 / 400 也打来源头,见 routes 的说明)
    found = re.findall(r'@routes\.(get|post)\("([^"]+)"\)(?:\n\s+@_tag_submit_origin)?(\n\s+@_admin_only)?', src)
    assert found
    for method, path, guard in found:
        if (method, path) in public:
            assert not guard, f"公开只读端点意外要求 capability:{method} {path}"
        else:
            assert guard, f"高权限端点漏了 @_admin_only:{method} {path}"


def test_local_busy_is_not_reported_as_modal_outage():
    """本地 ComfyUI 忙导致的版本检查超时,不许被归因成「Modal 平台故障」,更不许拦住提交。

    ComfyUI 是单进程 aiohttp + 同步执行图:KSampler 的 PyTorch 采样是同步阻塞调用,
    采样期间 event loop 调度不到。/version 那个 6 秒是**挂钟**超时,3 s/it 的工作流
    两个迭代就吃满 —— 请求还没轮到处理就 TimeoutError。

    2026-08-31 实测:本地跑图时点 RunModal 弹「Modal 平台故障」,而队列空闲后同一接口
    1.4 s 返回、各项全匹配,云端完全正常。归因是反的。

    ⚠ 而且它是**阻断式**的(checkVersionOrBlock 返回 false 就取消提交)——
    "本地忙的时候把活推到云端"恰恰是 RunModal 存在的理由,拦掉等于废掉核心场景。
    """
    py = (ROOT / "routes.py").read_text(encoding="utf-8")
    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")

    # 后端：超时时先问本地队列，忙就归因成 local_busy
    assert "def _local_queue_busy(" in py, "缺少本地队列忙判定"
    i = py.index("except asyncio.TimeoutError:")
    seg = py[i:i + 900]
    assert "_local_queue_busy()" in seg, "超时分支没有区分本地忙"
    assert '"local_busy"' in seg, "没有 local_busy 这个归因"

    # 前端：local_busy 必须放行，且必须在查状态页之前
    k = js.index("if (!v.reachable) {")
    body = js[k:k + 2000]
    busy_at = body.find('v.err_kind === "local_busy"')
    outage_at = body.find("await isModalOutage()")
    assert busy_at > 0, "前端没有处理 local_busy"
    assert busy_at < outage_at, "local_busy 必须先短路，不该还去查状态页"
    assert "return true" in body[busy_at:outage_at], "local_busy 必须放行提交，不能拦"

    # platform 判定只认状态页，不再把 timeout/unreachable 算作平台故障
    assert 'outage || v.err_kind === "timeout"' not in js, \
        "又把 timeout 当成平台故障了 —— 本地一忙就会误报 Modal 挂了"


def test_command_failure_reaches_comfyui_log_and_frontend():
    """命令失败(典型:私有节点依赖装不上导致镜像构建挂掉)必须在两个地方留下真实原因。

    2026-08-31 实测报告:用户点 RunModal 后只看到「本地节点上传失败」,而
    **宿主机 ComfyUI 日志里一行痕迹都没有** —— 必须自己去 `modal app logs` 才看得到
    真错误(当时是 basicsr 在 Python 3.13 下 setup.py 取版本号失败)。

    两处缺口:
      1. _run_streamed 的输出只写进 HTTP 流,没有 print 到 ComfyUI 控制台;
      2. 前端拿到了完整错误行,却只 console.log 一份、再截断成 72 字符闪过进度窗,
         最后抛的是通用文案 —— 而且归因还错了:上传其实成功了,挂的是随后的依赖重部署。
    """
    py = (ROOT / "routes.py").read_text(encoding="utf-8")
    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")

    # 后端：失败时把输出尾部回灌到服务端日志
    i = py.index("async def _run_streamed(")
    body = py[i:py.index("\n\n\n", i)]
    assert "tail" in body, "没有保留输出尾部"
    assert "if rc != 0 and tail:" in body, "失败时没有回灌日志"
    assert "print(" in body.split("if rc != 0 and tail:")[1], "尾部没有 print 到 ComfyUI 控制台"

    # 前端：失败要带出真实原因，不能只报一句通用文案
    j = js.index("async function syncLocalNodes(")
    fn = js[j:js.index("\n}", j)]
    assert "lastError" in fn, "前端没有留存后端标记的失败原因"
    assert "return { ok: false, message:" in fn, "失败没有把原因带回调用方"
    assert "return { ok: true }" in fn, "成功路径的返回值没有跟着改"
    assert "node.local_fail_detail" in js, "缺少带详情的失败文案"


def test_single_push_entry_point():
    """「把本机状态弄到云端」必须只有一个入口,且它自己会分流。

    历史:0.8.15 为了解互锁加过一个独立的「同步本机私有节点」按钮,与「部署」并列。
    但两者职责高度重叠(同步后依赖变了会自动部署;部署前会自动比对 digest 推节点),
    用户却要先想明白"我这次改的是代码还是依赖"才知道点哪个 —— 而这恰恰是系统自己
    完全能判断的事(digest 比对 + 依赖指纹比对)。2026-08-31 用户明确要求合并。

    根源不是命名,是私有节点的代码和依赖走了两条路:代码进 Volume 的 zip(worker 启动
    解压、秒级生效),依赖的**声明**进 Volume 的 manifest、**安装**却发生在镜像 build 期。
    这个分离有它的理由(改代码不必重建镜像),但那是实现约束,不该变成用户的认知负担。
    """
    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")

    # 只剩一个主动作，且名字说的是目的而不是手段
    assert "mb-nodes-resync" not in js, "又出现了与主按钮并列的第二个推送入口"
    assert "推送到云端" in js, "主按钮应叫「推送到云端」而不是「部署」"

    # 而它真的会分流：推节点 + 按需重建（后端顺序由 test_deploy_syncs_... 钉死）
    py = (ROOT / "routes.py").read_text(encoding="utf-8")
    i = py.index("# 3) 部署 app")          # 锚点用原文(注释;改了会响,fail-loud)
    # 截到下一个路由为止,而不是固定 3000 字符 —— 在中间插代码(2026-09-23 加了部署前并回节点)
    # 就会把后面的调用挤出窗口,测试因为距离而不是因为行为转红。
    j = py.index("@routes.", i)
    seg = code_only(py)[i:j]               # 断言用挖空版(偏移相同)
    assert "plan_local_uploads" in seg, "主流程没有自动比对本机 digest"
    assert "await asyncio.to_thread(local_nodes.upload_local_nodes" in seg, \
        "主流程没有自动推送有改动的私有节点"

def test_diagnose_build_failure():
    """构建失败要能从 pip 输出里认出包名,给一句可操作的话;认不出就别硬猜。

    2026-08-31 实测:用户点部署 → 白等一轮构建 → 看到的是
    `File "<string>", line 79, in get_version` / `KeyError: '__version__'`,
    要翻 30 行 traceback 才能找到包名叫 basicsr。原始日志留着,但得有一句人话。
    """
    from node_sync import diagnose_build_failure as d

    # ① 真实形态：现代 pip 只打 Collecting，报错紧跟其后，没有 "Failed building wheel" 行
    real = (
        "Collecting py360convert\n"
        "  Downloading py360convert-1.0.3-py3-none-any.whl\n"
        "Collecting basicsr\n"
        "  Downloading basicsr-1.4.2.tar.gz (172 kB)\n"
        "  Preparing metadata (setup.py) ... error\n"
        "  error: subprocess-exited-with-error\n"
        "  × python setup.py egg_info did not run successfully.\n"
        '  File "<string>", line 79, in get_version\n'
        "  KeyError: '__version__'\n"
    )
    out = d(real)
    assert "basicsr" in out, "没认出失败的包名"
    assert "py360convert" not in out, "认成了前一个成功的包"
    assert "requirements.txt" in out, "没给出可操作的处理办法"

    # ② 有显式标记时也要认
    assert "basicsr" in d("Collecting a\nFailed building wheel for basicsr\n")

    # ③ 认不出就返回空 —— 硬猜一个包名比不猜更糟
    assert d("some unrelated error\n") == ""
    assert d("") == ""


def test_deploy_syncs_local_nodes_before_reading_manifest():
    """部署流程必须先把本机私有节点推上 Volume,再去读 manifest 生成依赖清单。

    用户点「部署」的心智模型是"把我现在的状态推上去"。而依赖清单以 Volume 的 manifest
    为准,于是「本地改了私有节点 requirements → 点部署」会用旧 manifest 构建、照样失败。
    2026-08-31 实测:0.8.15 加了「同步本机私有节点」按钮,但用户不知道要先点它,
    白等了一轮构建 —— 入口存在 ≠ 用户知道要用它。
    """
    src = (ROOT / "routes.py").read_text(encoding="utf-8")
    i = src.index("# 3) 部署 app")          # 锚点用原文(注释)
    # 窗口要够大：这一段随着 fail-closed 分支的加入长了不少，切太短会把锚点切掉
    seg = code_only(src)[i:i + 6000]       # 断言用挖空版(偏移相同)

    # ⚠ 锚点要用真实调用而不是裸名字:注释里也提到了 _refresh_local_node_reqs,
    # 用裸名字会匹配到那句注释、把顺序判反(这个坑本会话踩过三次)。
    sync_at = seg.find("await asyncio.to_thread(local_nodes.upload_local_nodes")
    read_at = seg.find("await asyncio.to_thread(_refresh_local_node_reqs")
    assert sync_at > 0, "部署流程里没有把本机私有节点推上 Volume"
    assert read_at > 0, "找不到依赖清单刷新调用,测试锚点需更新"
    assert sync_at < read_at, "同步必须在读 manifest 之前，否则读到的还是旧的"
    assert "plan_local_uploads" in seg, "没有先比对 digest（应只推有改动的）"


def test_import_failure_hint_and_boot_capture():
    """节点整包 import 失败时,必须能把真因带回前端,而不是只报「节点不存在」。

    2026-08-31 实测(art-venture):setuptools≥84 移除了 pkg_resources,整包 IMPORT FAILED。
    worker 日志里写得清清楚楚是 ModuleNotFoundError,但回到前端只剩一句
    "Node 'LLM API Config' not found. The custom node may not be installed."
    —— 用户完全无从推断是依赖缺失,只会以为节点没同步上去、反复去点同步(而同步是好的)。

    ComfyUI 对「包 import 失败」和「包根本没装」给的是同一句话,但处理办法完全相反。
    """
    src = (ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8")

    # ① 启动输出必须被捕获，否则无从得知 IMPORT FAILED
    assert "stdout=subprocess.PIPE" in src, "worker 没有捕获 ComfyUI 启动输出"
    assert "_pump_comfy_output" in src, "缺少输出转发线程"
    # ⚠ stdout=PIPE 而不持续读会让 ComfyUI 阻塞在 write 上，pump 是硬要求
    pump = src[src.index("def _pump_comfy_output"):src.index("def import_failure_hint")]
    assert "print(line" in pump, "转发线程没把输出打回容器日志(可观测性会丢)"
    assert "for line in proc.stdout" in pump, "没有持续读管道"
    # 捕获失败要能退化，不能让 worker 起不来
    boot = src[src.index("_BOOT_LOG[:] = []"):]
    boot = boot[:boot.index("wait_comfy_ready")]
    assert "except Exception" in boot and "subprocess.Popen(cmd)" in boot, \
        "捕获失败时没有退化成不捕获 —— 这会让 worker 起不来"

    # ② 失败路径要调用诊断
    i = src.index("import_failure_hint(m.group(1)")
    seg = src[max(0, i - 700):i + 300]
    assert "not found" in seg, "没有针对「节点不存在」这类错误"
    assert '"status": "failed"' in seg, "诊断没有接在写 failed 状态的路径上"


def test_image_pins_setuptools_for_pkg_resources():
    """镜像必须钉住提供 pkg_resources 的 setuptools。

    setuptools 84.0.0 把 pkg_resources 整个移除了(实测:80.9.0 的 wheel 里 19 个文件、
    84.0.0 里 0 个),而 `import pkg_resources` 是 2023 年前一大批 custom_node 的标配。
    云端装到 ≥84 时这些节点会整包 IMPORT FAILED,而本地 venv 自带旧 setuptools 从不暴露
    —— 和 basicsr 那次同构:本地"缺了也能跑",上云是全有或全无。

    不怕拖累构建:pip 默认开 build isolation,构建别的包用的是隔离环境里的新 setuptools。

    ⚠ 这条原来写的是 `assert "setuptools<81" in src`,**是恒真的**(2026-09-02 变异实测):
      · 把整行钉法删掉 → 仍然绿,因为同文件的注释里也有 "setuptools<81";
      · 把它改成坏钉法 `setuptools<811`(放行 84+,正是本条要防的)→ 也仍然绿,
        因为原串是它的前缀。
      字符串包含关系既证明不了"存在于代码",也证明不了"值是对的"。
      现在改成从 ast 里取 pip_install 的真实参数、并解析版本上界。
    """
    import ast
    import re

    tree = ast.parse((ROOT / "modal_app" / "modal_image.py").read_text(encoding="utf-8"))
    args = [
        a.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "pip_install"
        for a in n.args
        if isinstance(a, ast.Constant) and isinstance(a.value, str)
    ]
    pins = [a for a in args if a.replace(" ", "").lower().startswith("setuptools")]
    assert pins, "镜像的 pip_install 里根本没有 setuptools —— 老节点会因缺 pkg_resources 整包挂掉"

    bounds = []
    for pin in pins:
        m = re.search(r"setuptools\s*<\s*(\d+)", pin.replace(" ", ""))
        assert m, f"setuptools 依赖写成了 {pin!r},没有上界 —— 会装到移除了 pkg_resources 的版本"
        bounds.append(int(m.group(1)))
    assert max(bounds) <= 81, (
        f"setuptools 上界是 {max(bounds)},但 84.0.0 起 pkg_resources 已被整个移除"
        f"(实测 80.9.0 的 wheel 里 19 个文件、84.0.0 里 0 个)—— 上界必须 ≤ 81")


def test_image_python_version_is_consistent_everywhere():
    """镜像的 Python 版本在三处出现,任何一处走散都是**部署直接失败**或**诊断说瞎话**。

      ① modal_image.py 的 add_python=      —— 镜像装哪个解释器
      ② 同文件里 SageAttention wheel 的 ABI tag(cpXY)—— 那个 wheel 带 C 扩展,
         ABI 锁死在某个 CPython;和 ① 对不上时 pip 判 not supported、镜像构建失败。
         这是**成对的**,历史上正是它把 3.13→3.12 卡住了(得先重编一份 cp312 wheel)。
      ③ node_sync.IMAGE_PYTHON_VERSION —— 构建失败时那句"当前 X.Y"提示。写死版本号
         而不是 import modal_image,是因为后者 `import modal`,而宿主机不保证装了 modal。

    ①② 走散会在部署时炸(响);③ 走散只会让提示悄悄说错版本(不响)—— 后者更该测。
    """
    import re

    src = (ROOT / "modal_app" / "modal_image.py").read_text(encoding="utf-8")

    m = re.search(r'add_python="(\d+\.\d+)"', src)
    assert m, "modal_image.py 里找不到 add_python="
    pyver = m.group(1)

    abis = set(re.findall(r"sageattention-[\d.]+-(cp\d+)-cp\d+-", src))
    assert len(abis) == 1, f"wheel 的 ABI tag 不唯一: {abis}"
    want_abi = "cp" + pyver.replace(".", "")
    assert abis == {want_abi}, (
        f"add_python={pyver} 但 sage wheel 是 {abis.pop()} —— pip 会判 not supported,"
        f"镜像构建直接失败。换 Python 版本必须连着换 wheel(两个 ABI 都挂在同一个 Release 下)")

    assert node_sync.IMAGE_PYTHON_VERSION == pyver, (
        f"node_sync.IMAGE_PYTHON_VERSION={node_sync.IMAGE_PYTHON_VERSION} "
        f"与镜像实际的 {pyver} 不一致 —— 构建失败提示会报错版本号,把人往错方向带")


def _basicsr_shim_cmd() -> str:
    """从 modal_image.py 源码里抽出 shim 的 shell 文本。

    用 ast 而不是 import —— modal_image 顶层 `import modal`,而 CI 与宿主机都不保证装了。
    """
    import ast

    src = (ROOT / "modal_app" / "modal_image.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_BASICSR_SHIM_CMD":
            return node.value.value
    raise AssertionError("modal_image.py 里找不到 _BASICSR_SHIM_CMD")


def test_basicsr_shim_three_paths():
    """basicsr 的 functional_tensor shim —— **真跑那段 shell**,不是检查源码字符串。

    torchvision 0.17 删了 transforms.functional_tensor,而 basicsr 1.4.2 的
    data/degradations.py 还从那里取 rgb_to_grayscale。函数本体挪到了公开的
    transforms.functional,签名与数值都没变(2026-09-02 实测最大绝对误差 0.0)。

    三条路径都必须走对,尤其第一条:
      ① basicsr 没装 → 跳过并 exit 0。**这是最重要的一条** —— basicsr 是用户依赖,
         绝大多数用户根本没装;这里要是跟 sage 那层一样 fail-closed,等于让他们
         全都部署不了。
      ② 有旧写法 → 改写、校验、exit 0
      ③ 再跑一次 → 幂等,不重复改也不报错

    ⚠ 第一版在 ② 上炸过:残留检查 `grep -q functional_tensor` 匹配到了 sed 自己
    追加的那句注释,把成功判成失败。所以这条测试必须真执行,源码字符串检查看不出来。
    """
    import ast
    import os
    import shutil
    import subprocess
    import tempfile

    cmd = _basicsr_shim_cmd()

    # ⚠ 必须是单行。Modal 把每条 run_commands 原样变成 Dockerfile 的一行 RUN,
    # 多行 shell 会让 Dockerfile 解析器报 "expected any_breakable" —— 镜像当场构建不出来,
    # 而这段 shell 在 bash 里单独跑是完全正常的,所以只测行为发现不了。
    assert "\n" not in cmd.strip(), "shim 必须写成单行,否则 Dockerfile 解析失败"

    # shim 里写的是 `python`,而不少环境只有 `python3` —— 造一个给它
    binhome = tempfile.mkdtemp(prefix="mb-shim-bin-")
    real_py = shutil.which("python") or shutil.which("python3")
    assert real_py, "环境里既没有 python 也没有 python3"
    os.symlink(real_py, os.path.join(binhome, "python"))
    env = dict(os.environ, PATH=binhome + os.pathsep + os.environ.get("PATH", ""))

    def run(path):
        e = dict(env, MB_BASICSR_DEGRADATIONS=path)
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=e)
        return r.returncode, (r.stdout + r.stderr)

    work = tempfile.mkdtemp(prefix="mb-shim-")

    rc, out = run(os.path.join(work, "does-not-exist.py"))
    assert rc == 0, f"basicsr 没装时不该失败(会让绝大多数用户部署不了): {out}"
    assert "跳过" in out, out

    f = os.path.join(work, "degradations.py")
    with open(f, "w", encoding="utf-8") as fh:
        fh.write("import math\n"
                 "from torchvision.transforms.functional_tensor import rgb_to_grayscale\n"
                 "\n"
                 "def noop():\n"
                 "    return math.pi\n")
    rc, out = run(f)
    assert rc == 0, f"有旧写法时改写失败: {out}"
    assert "applied" in out, out

    txt = open(f, encoding="utf-8").read()
    assert "from torchvision.transforms.functional import rgb_to_grayscale" in txt
    assert "functional_tensor" not in txt, "改完仍有残留(含补丁自己写下的注释)"
    ast.parse(txt)  # 改完必须仍是合法 Python

    rc, out = run(f)
    assert rc == 0, f"幂等路径失败: {out}"
    assert "applied" not in out, "已修过的文件不该再改一次"


def test_no_copy_points_at_removed_ui():
    """面向用户的文案不许指向已经不存在的按钮 —— JS、Python 字符串、文档三处都要查。

    0.8.15 加过「同步本机私有节点」按钮,并在多处引导用户去点它;0.8.19 把它合并进
    「推送到云端」后,那些话就成了指向空气的指路牌 —— 比没有引导更糟,用户会在界面上
    翻找一个不存在的东西。

    ⚠ 这条测试第一版只搜了 JS,于是漏掉 node_sync.py 的构建失败提示和 SETUP.md 的
    配置说明(codex review 抓到)。现在三处都查:
      - JS:直接搜;
      - Python:只看**字符串字面量**,跳过注释与 docstring(那里讲历史是应该的);
      - Markdown:搜正文。
    """
    import ast

    gone_names = ("同步本机私有节点", "Sync local private nodes")
    offenders = []

    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")
    for g in gone_names:
        if g in js:
            offenders.append(f"web/modal_bridge.js: {g}")

    out = subprocess.run(["git", "ls-files", "*.py", "*.md"], cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    for rel in [x for x in out.stdout.splitlines() if x.strip()]:
        if rel.startswith("tests/"):
            continue
        text = (ROOT / rel).read_text(encoding="utf-8")
        if not any(g in text for g in gone_names):
            continue
        if rel.endswith(".md"):
            offenders += [f"{rel}: {g}" for g in gone_names if g in text]
            continue
        # .py：只查真正会显示给用户的字符串字面量，注释和 docstring 里讲历史是应该的
        try:
            tree = ast.parse(text)
        except Exception:
            continue
        docs = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                body = getattr(node, "body", None) or []
                if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                    docs.add(id(body[0].value))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and id(node) not in docs
                    and any(g in node.value for g in gone_names)):
                offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, "这些地方仍指向已移除的按钮:\n  " + "\n  ".join(offenders)

    # 主按钮与状态文案口径一致（都说"推送"，不再说"部署"）
    for key in ('"dlg.btn.deploy"', '"dep.ok"', '"dep.ok.toast"', '"dep.running"'):
        i = js.index(key)
        line = js[i:js.index("\n", i)]
        assert "推送" in line, f"{key} 的中文文案没跟主按钮统一口径: {line[:80]}"


def test_push_fails_closed_on_node_upload_failure():
    """推送时私有节点上传失败必须**中止并报错**,不能继续用旧依赖构建还报成功。

    codex review 抓到:部署前那段同步一次性丢掉了三处失败信号 ——
    plan_local_uploads 的 failed 没看、upload_local_nodes 的返回值直接丢弃、
    异常只打一句 warning 就往下走,最终仍 rc=0、前端显示"已推送到云端",
    而云端跑的可能还是旧代码旧依赖。

    /sync_local_nodes 一直是"任意节点失败即失败",统一入口后更该一致。
    这正是本插件反复强调要避免的那类"静默成功"。
    """
    src = (ROOT / "routes.py").read_text(encoding="utf-8")
    i = src.index("# 3.0) 先把**本机**的私有节点推上 Volume")
    seg = src[i:i + 4200]

    # ⚠ 不能只查"字符串出现过" —— 把 `if _pfail:` 改成 `if False:` 也照样能过。
    # 要查它真的被用作分支条件，并且分支里会抛。
    assert '_pfail = _plan.get("failed")' in seg, "打包阶段的 failed 没有被取出"
    assert "if _pfail:" in seg, "打包失败没有被用作分支条件"
    assert '_ufail = (_ures or {}).get("failed")' in seg, "上传返回值的 failed 没有被取出"
    assert "if _ufail:" in seg, "上传失败没有被用作分支条件"
    # 两个分支里各要有一个 raise
    assert "raise RuntimeError" in seg[seg.index("if _pfail:"):seg.index("_todo = ")], \
        "打包失败分支没有抛错"
    assert "raise RuntimeError" in seg[seg.index("if _ufail:"):], "上传失败分支没有抛错"
    # 2026-10-05 起流式路由由 routes._stream_run 统一收尾输出 __DEPLOY_DONE__,分支里返回 rc 即可
    assert "return 1" in seg[seg.index("except Exception as _e:"):], "异常分支没有以失败码结束"
    # 并发保护：与 /sync_local_nodes 争同一把锁
    assert "_UPLOAD_LOCK" in seg, "部署路径的上传绕过了 _UPLOAD_LOCK，会与其它上传竞态"


def test_submit_asks_before_pushing_private_nodes():
    """提交前推送私有节点必须先问一句,取消则中止提交(不给"跳过继续")。

    改动前:检测到私有节点有改动就**全自动**推送,而这一步可能顺带重建镜像
    (依赖变了的话几分钟)。于是点一次「运行」会突然卡住,用户不知道在等什么。
    「运行」就该是运行 —— 把重建镜像这种事悄悄塞进去,整个流程就不可预测了。

    ⚠ 取消时**不能**提供"跳过继续跑"的选项:私有节点不同步就提交,云端用的是旧代码,
    结果和用户改的不一样、且不会有任何报错。这种静默偏差比明确失败难查得多
    (本仓库为"残包静默跑旧码"专门修过一轮)。对照:镜像节点那条路径给了跳过选项,
    因为缺节点会**明确报错**,风险性质不同。
    """
    js = (ROOT / "web" / "modal_bridge.js").read_text(encoding="utf-8")

    i = js.index("if (local_pack.length) {")
    seg = js[i:i + 3000]

    # ⚠ local_pack 只表示"走 Volume 通道",不等于有改动。必须先问后端真实 digest 差异,
    # 否则只要工作流含自写节点就每次都弹确认(codex review 抓到)。
    diff_at = seg.find("/modal_bridge/local_nodes_diff")
    assert diff_at > 0, "弹确认前没有先比对真实差异,会变成每次运行都打扰用户"
    # ⚠ 这里不能用子串包含,**两个方向的边界都要**(2026-09-02 当场踩到):
    #    · 只写 `_changed.length === 0` → 放宽成 `... || true` 仍含原串,恒真;
    #    · 补上闭括号写成 `if (_changed.length === 0) {` → 仍然恒真!因为
    #      `} else if (_changed.length === 0) {` **原样包含它**。我按这个写法改完之后
    #      把跳过条件的语义改掉了,这条测试一声没吭。
    #    所以改成:把所有相关的 guard 行整行取出来,和预期逐字比对。任何一条被改写、
    #    被 else-if 包一层、或加一个 `|| ...`,都会立刻不等。
    guards = [ln.strip() for ln in seg.splitlines() if "_changed.length === 0" in ln]
    assert guards == [
        "if (_changed.length === 0 && !_reqsPending) {",
        "} else if (_changed.length === 0) {",
    ], (
        "私有节点的跳过判定变了。它必须是两段:内容一致**且**不欠镜像重建才静默跳过;"
        f"内容一致但欠重建要单独确认(那条路径以前完全不问,点一次运行会毫无征兆卡几分钟)。"
        f"实际读到:{guards}")

    confirm_at = seg.find('confirm(t("node.local_push_confirm"')
    assert diff_at < confirm_at, "差异预检必须在确认之前"
    sync_at = seg.find("await syncLocalNodes(")
    assert confirm_at > 0, "推送私有节点前没有确认"
    assert sync_at > 0, "找不到同步调用,测试锚点需更新"
    assert confirm_at < sync_at, "确认必须在推送之前"
    assert "return false" in seg[confirm_at:sync_at], "取消后没有中止提交"
    # 不许出现"跳过继续"那种二次确认
    assert "node.skip_confirm" not in seg[confirm_at:sync_at], \
        "私有节点不同步就跑会让云端静默跑旧代码，不该给跳过选项"

    # 文案要讲清楚代价：可能重建镜像、以及不推的后果
    blk = js[js.index('"node.local_push_confirm"'):][:1200]
    assert "重建镜像" in blk, "确认文案没说明可能要重建镜像"
    assert "旧代码" in blk, "确认文案没说明不推的后果"


def test_partial_output_loss_is_a_failure():
    """多输出任务只取回一部分,必须失败,不能报 completed。

    codex review 抓到:旧写法只在"一个产物都没成功"时抛,于是「2 个输出只拿到 1 个」
    会照常返回,worker 无条件写 completed,连 errors 都丢掉 —— 用户拿到残缺结果却显示
    全成功,而且照常计费。这和之前修过的「执行错误被吞成 completed」是同一类漏洞。

    判据用 len(images) < len(refs) 而不是 not images:materialize 对每个 ref 要么产出
    一条记录、要么记一条 error 后 continue,所以数量对不上就是真丢了东西。
    """
    src = (ROOT / "modal_app" / "_comfy_ws.py").read_text(encoding="utf-8")
    # ⚠ 这里不能用 `"len(images) < len(refs)" in seg` —— 那是**恒真**的:把条件放宽成
    #    `len(images) < len(refs) - 1`(静默容忍丢一个产物,恰是本条要防的)子串原样还在,
    #    测试照样绿(2026-09-02 变异实测)。用 ast 比对**整个条件表达式**才挡得住。
    import ast as _ast

    guard = [
        n for n in _ast.walk(_ast.parse(src))
        if isinstance(n, _ast.If) and _ast.unparse(n.test) == "len(images) < len(refs)"
    ]
    assert guard, "没有按数量严格比对(条件必须恰好是 len(images) < len(refs)),部分丢失会被当成功"
    assert any(isinstance(x, _ast.Raise) for x in _ast.walk(guard[0])), "数量对不上没有抛错"

    # worker 侧即使成功也要留痕，便于事后追溯
    # ⚠ 锚点要精确:文件里有多处 "status": "completed"（aigc-r2 交付分支也有一处），
    # 用裸字符串会命中错的那个。
    worker = (ROOT / "modal_app" / "modal_app.py").read_text(encoding="utf-8")
    j = worker.index('done = {**job_state.get(job_id, {}), "status": "completed"')
    assert "warnings" in worker[j:j + 700], "worker 把 result['errors'] 丢掉了,出问题无从追溯"


if __name__ == "__main__":
    import inspect
    import io
    import tempfile

    class _MonkeyPatch:
        """pytest monkeypatch 的最小替身:只实现本文件用到的 setattr + 自动回滚。

        ⚠ 2026-09-02 之前这个自跑入口**放在文件中段**,`sys.exit()` 一执行,后面
        1272 行里的 36 条测试连定义都没跑到 —— 而 CI 用的正是这条路径,于是
        路径囚笼、admin 守卫、Registry 合规、sage 补丁那些测试**从来没在 CI 里跑过**,
        CI 却一直是绿的。挪到文件末尾后才暴露出这三条依赖 monkeypatch 的测试跑不了。
        """

        def __init__(self):
            self._undo = []

        _MISSING = object()

        def setattr(self, target, name, value, raising=True):
            old = getattr(target, name, self._MISSING)
            if raising and old is self._MISSING:       # 与 pytest 一致:打错属性名要响,不能静默加一个
                raise AttributeError(name)
            self._undo.append((target, name, old))
            setattr(target, name, value)

        def delattr(self, target, name, raising=True):
            # 模拟"属性不存在"(如 Windows + Python ≤3.12 没有 os.fchmod)。
            # 本文件有测试靠它,而第一版替身只有 setattr —— 于是那条测试在 pytest 下绿、
            # 自跑路径下红:又一个"两条跑法看到的测试集不一样"。
            if not hasattr(target, name):
                if raising:
                    raise AttributeError(name)
                return
            self._undo.append((target, name, getattr(target, name)))
            delattr(target, name)

        def undo(self):
            for target, name, old in reversed(self._undo):
                if old is self._MISSING:
                    if hasattr(target, name):
                        delattr(target, name)
                else:
                    setattr(target, name, old)
            self._undo.clear()

    class _CapSys(io.StringIO):
        """pytest capsys 的最小替身:只有 readouterr().out。"""

        def readouterr(self):
            out = self.getvalue()
            self.seek(0)
            self.truncate()
            return types.SimpleNamespace(out=out)

    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = failed = skipped = 0
    for fn in fns:
        mp = _MonkeyPatch()
        cap = _CapSys()
        try:
            # 极简 fixture:按签名**按名字**注入 tmp_path / monkeypatch / capsys(与 pytest 语义对齐)
            with tempfile.TemporaryDirectory() as td:
                fixtures = {"tmp_path": Path(td), "monkeypatch": mp, "capsys": cap}
                kw = {k: fixtures[k] for k in inspect.signature(fn).parameters if k in fixtures}
                with contextlib.redirect_stdout(cap) if "capsys" in kw else contextlib.nullcontext():
                    fn(**kw)
            print(f"  ✓ {fn.__name__}")
            passed += 1
        except AssertionError as e:
            print(f"  ✗ {fn.__name__}  — {e}")
            failed += 1
        except Exception as e:
            if isinstance(e, ModuleNotFoundError) and e.name == "aiohttp":
                # 只放过这一个:它是插件依赖,CI 在后面的 pytest 步才装,那一步会真跑这条
                print(f"  - {fn.__name__}  — 跳过:没装 aiohttp")
                skipped += 1
            else:
                print(f"  ✗ {fn.__name__}  — ERROR {type(e).__name__}: {e}")
                failed += 1
        finally:
            mp.undo()
    print(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    sys.exit(1 if failed else 0)
