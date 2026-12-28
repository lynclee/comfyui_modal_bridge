"""把一个已推送的提交部署到 Modal(生产或测试 app)。平时换代码版本和回退走同一条路。

为什么需要它:当前 Modal 套餐不支持 `modal app rollback`(2026-12-22 实测被拒),回退只能用旧提交重新部署。
镜像缓存还在时约半分钟;缓存没了会重建,没钉版本的依赖可能漂移。

    RUN="uv run --no-project --with modal==1.5.4 --with python-socks --with aiohttp-socks --with aiohttp --with pyyaml python"
    $RUN scripts/deploy_ref.py HEAD --check                 # 只做检查,不部署
    $RUN scripts/deploy_ref.py HEAD                         # 部署到生产
    $RUN scripts/deploy_ref.py 04df4b2                      # 回退生产到旧提交
    $RUN scripts/deploy_ref.py HEAD --app comfyui-bridge-x  # 部署测试 app(共用生产的 Volume 和密钥,用完自己 stop)

只换代码,不增删节点:代码取自指定的提交,三份不进 git 的部署状态(节点清单、私有依赖、模型目录映射)取
插件目录里现有的。节点和私有依赖必须和生产现在的一样,Volume 上有的模型目录必须都在映射里,否则就停。脚本不改本机任何文件。要增删节点、更新私有
依赖,从 ComfyUI 界面部署。所以它要在平时用来部署的那个插件目录里跑,生产也必须已经部署过。

ComfyUI 版本依次取 --comfyui-tag、config 的 comfyui_tag_pin、comfyui_tag。
紧急回退时的两个开关(平时别加;都仍会向 Modal 核对生产 app 是不是这一个):
    --force            生产有容器在跑也部署。在跑的任务可能被中断
    --use-local-state  不和生产比对,直接用本机现有的三份文件。/health 或 Volume 读不到时用
空闲检查只看那一刻有没有容器,看不到排队的单:部署生产前先让下游会话停止交单,并确认排队的都跑完了;
从开始检查到金丝雀通过,也别从 ComfyUI 界面部署、上传节点。
查 /health 会起一个容器,所以跑完 --check 要等约两分钟再部署,不然会被当成有任务在跑。
部署后跑一单金丝雀看 /status 的 bridge_version。
回退只换云端代码,本机插件还是新的:ComfyUI 界面里的 RunModal 会因为版本不同停下来提示重新部署,点了
(或自动重部署)就会把本机的新代码又推上去。修好之前别从界面部署;走 API 交单不受影响。
04df4b2 之前的提交没有 sage 超长序列保护:H3 长度超过 299,520 的单会让 ComfyUI 进程崩掉。
"""
import argparse
import ast
import json
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODAL_SDK = "1.5.4"          # 历次生产部署用的版本;换版本要当成单独一次变更来验
OLDEST = "7724a1a42b2dce4d1caca88aaa90964585e08f0f"   # 在 v0.49.3 生产上跑过的最早一版;更早的不认现在的清单和 tag
# modal_app/ 下不进 git 的部署状态;和 .gitignore 对得上(tests/test_deploy_ref.py 盯着)
STATE_FILES = ("_custom_nodes_data.py", "_local_nodes_data.py", "extra_model_paths.yaml")


def _run_git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, check=False)


def git(*args, binary=False):
    r = _run_git(*args)
    if r.returncode != 0:
        sys.exit(f"git {' '.join(args)} 失败:{r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout if binary else r.stdout.decode("utf-8").strip()


def resolve(ref):
    """→ (完整 sha, 那个提交的插件版本号)。没推送的提交不让部署:生产跑的代码必须在远端找得到。"""
    sha = git("rev-parse", "--verify", f"{ref}^{{commit}}")
    if not git("branch", "-r", "--list", "origin/*", "--contains", sha):
        sys.exit(f"{sha[:7]} 还没推送到远端(推过的话先 git fetch)")
    if _run_git("merge-base", "--is-ancestor", OLDEST, sha).returncode != 0:
        sys.exit(f"{sha[:7]} 不是 {OLDEST[:7]} 或它之后的提交,太早了,不能用这个脚本部署")
    m = re.search(r'^version = "([^"]+)"', git("show", f"{sha}:pyproject.toml"), re.M)
    if not m:
        sys.exit(f"{sha[:7]} 的 pyproject.toml 里读不到版本号")
    return sha, m.group(1)


def _only_list(src, name):
    """文件里除了说明文字只能有一句 `name = [...]`:多一句赋值,这里读到的和镜像 import 到的就可能不同。"""
    body = [n for n in ast.parse(src).body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    if len(body) != 1 or not isinstance(body[0], ast.Assign) or [getattr(t, "id", "") for t in body[0].targets] != [name]:
        raise ValueError(f"应该只有一句 {name} = [...]")
    value = ast.literal_eval(body[0].value)
    if not isinstance(value, list):
        raise ValueError(f"{name} 不是列表")
    return value


def _text(x):
    return isinstance(x, str) and bool(x.strip())


def read_state():
    """三份部署状态 → (文件内容, 节点, 私有依赖, 模型目录)。整个部署只在开头读这一次,比对、上传、登记都用它。

    modal_image 遇到缺失或读不懂的文件会当成空的 / 标准的,部署照样成功,云端却少东西,所以缺了、坏了都停。"""
    import node_sync
    files = {}
    for f in STATE_FILES:
        try:
            files[f] = (ROOT / "modal_app" / f).read_bytes()
        except FileNotFoundError:
            sys.exit(f"modal_app/ 下缺 {f}。请在平时用来部署的那个插件目录里跑")
    f = STATE_FILES[0]
    try:
        nodes = _only_list(files[f], "CUSTOM_NODES")
        if not all(isinstance(n, dict) and _text(n.get("name")) and _text(n.get("url")) for n in nodes):
            raise ValueError("有节点缺 name 或 url")
        if len({n["name"] for n in nodes}) != len(nodes):
            raise ValueError("有重名的节点")
        f = STATE_FILES[1]
        reqs = _only_list(files[f], "LOCAL_NODE_REQS")
        if not all(map(_text, reqs)):
            raise ValueError("有空的或不是字符串的依赖")
        f = STATE_FILES[2]
        text = files[f].decode("utf-8")
        types = re.findall(r"^    (\S+): models/", text, re.M)
        code = [[ln for ln in t.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
                for t in (text, node_sync.render_extra_model_paths_yaml(types))]
        if code[0] != code[1] or not set(node_sync.STANDARD_MODEL_TYPES) <= set(types):
            raise ValueError("不是 node_sync 生成的样子,或少了标准目录")
        bad = [t for t in types if not re.fullmatch(r"[\w.+-]+", t) or types.count(t) > 1
               or t in (*node_sync._MODEL_TYPE_DENY, "base_path", "is_default")]
        if bad:
            raise ValueError(f"不该有的或重复的目录:{', '.join(bad)}")
    except (ValueError, SyntaxError) as e:
        sys.exit(f"modal_app/{f} 不能用({type(e).__name__}: {e}),先修好再部署")
    print(f"本机状态:节点 {len(nodes)} 个,私有依赖 {len(reqs)} 条,模型目录 {len(types)} 个"
          f"(自定义 {len(set(types) - set(node_sync.STANDARD_MODEL_TYPES))} 个)", flush=True)
    return files, nodes, reqs, types


def read_config():
    """只读插件 config。不用 load_config():文件不存在时它会写一份默认的,之后就会拿默认参数盖掉生产。"""
    import config
    path = config._config_path()
    try:
        data = config._read_config_file(path)
    except config.ConfigCorrupt as e:
        sys.exit(str(e))
    if data is None:
        sys.exit(f"没有插件 config:{path}。请在平时用来部署的那个插件目录里跑")
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", data.get("modal_app_name") or ""):
        sys.exit("插件 config 里没有正确的 modal_app_name")
    if not _text(data.get("modal_volume_name")):   # 缺了会用默认名,而云端按名字挂载,没有就新建一个空的
        sys.exit("插件 config 里没有 modal_volume_name")
    return {**config.DEFAULT_CONFIG, **data}


def modal_json(*args):
    r = subprocess.run([sys.executable, "-m", "modal", *args, "--json"], capture_output=True, text=True, timeout=120, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"modal {' '.join(args)} 失败:{r.stderr[-300:]}")
    return json.loads(r.stdout)


def require_production(cfg):
    """当前 Modal 账号下的生产 app 就是 config 里那一个 → {已部署的 app: [容器数]}。

    问的都是 Modal 控制面,不碰容器、不发 bridge key。确认不了一律停,--force 也不放行:连错账号时部署,
    会新建一个 app 或盖掉别的。"""
    import bridge_cli
    app = cfg["modal_app_name"]
    try:
        running = {}
        for a in modal_json("app", "list"):
            if a.get("state") == "deployed":
                running.setdefault(a["description"], []).append(str(a["tasks"]))
        endpoint = bridge_cli._lookup_deployed_endpoint(app)
    except Exception as e:
        sys.exit(f"确认不了生产 app 的状态:{type(e).__name__}: {e}")
    tasks = running.get(app, [])
    if len(tasks) != 1 or not tasks[0].isdecimal():
        sys.exit(f"当前 Modal 账号下应该正好有一个已部署的 {app},查到的任务数是 {tasks}。确认一下 token 和 workspace")
    if not endpoint or endpoint != (cfg.get("modal_endpoint_base") or "").rstrip("/"):
        sys.exit("当前 Modal 账号下生产 app 的地址和插件 config 的 modal_endpoint_base 不一样,可能连错了账号或环境")
    return running


def require_same_as_production(cfg, nodes, reqs, types):
    """节点和私有依赖必须和生产现在的一样,Volume 上的模型目录必须都有映射,否则停。只比对,两边都不改。"""
    import modal

    import health_client
    import local_nodes
    import modal_volume

    def stop(why):
        sys.exit(f"中止:{why}\n从 ComfyUI 界面部署一次可以把两边对齐;要以本机现有的清单为准,加 --use-local-state")

    def source(n):
        return n["url"], n.get("commit") or ""
    try:
        info = health_client.fetch(cfg)
    except health_client.HealthUnavailable as e:
        stop(f"读不到生产的 /health:{e}")
    seen = info.get("app"), info.get("volume")
    if seen != (cfg["modal_app_name"], cfg["modal_volume_name"]):
        sys.exit(f"中止:/health 报的 app / Volume 是 {seen},和插件 config 不一致。先查清楚连到了哪里")
    try:
        installed, cloud = set(info["custom_nodes"]), {n["name"]: source(n) for n in info["custom_nodes_manifest"]}
    except (KeyError, TypeError, AttributeError) as e:
        stop(f"生产没有报全节点和来源({type(e).__name__}: {e})")
    local = {n["name"]: source(n) for n in nodes}
    diff = sorted(n for n in installed | set(cloud) | set(local) if n not in installed or cloud.get(n) != local.get(n) or n not in cloud)
    if diff:
        stop(f"这些节点本机清单和生产不一样:{', '.join(diff)}")
    try:
        # 先用不会新建的方式打开:local_nodes 用的 get_volume 遇到不存在的 Volume 会建一个空的
        entries = modal.Volume.from_name(cfg["modal_volume_name"]).listdir("models")
        packs = local_nodes.list_volume_local_nodes(cfg, max_age=0)
        manifests = local_nodes.volume_local_node_requirements(cfg, packs, strict=True)
    except Exception as e:
        stop(f"读不到 Volume:{type(e).__name__}: {e}")
    unmapped = {Path(e.path).name for e in entries if e.type == modal.volume.FileEntryType.DIRECTORY} - set(types)
    if unmapped:
        stop(f"Volume 上这些模型目录不在映射里,部署后云端就看不到它们的模型:{', '.join(sorted(unmapped))}")
    if set(packs) - set(manifests):
        stop(f"这些私有节点包没有可用的依赖清单,重新上传一次:{', '.join(sorted(set(packs) - set(manifests)))}")
    # 三处都要一样,顺序也要一样(界面按顺序算指纹,顺序变了会触发自动重建)。登记的是上次真正部署出去的那份
    wanted = list(dict.fromkeys(r for p in sorted(manifests) for r in manifests[p]))
    for where, got in (("Volume 上的私有节点包", wanted), ("上次部署登记的", modal_volume.deployed_reqs(cfg))):
        if got != reqs:
            stop(f"私有依赖清单和{where}不一样(本机 {len(reqs)} 条,那边 {'没有记录' if got is None else f'{len(got)} 条'})")
    print("节点、私有依赖、模型目录与生产一致", flush=True)


def stage(sha, dest, files):
    """把那个提交的 modal_app/ 展开到 dest,再放上部署状态文件 → 展开后的 modal_app 目录。"""
    subprocess.run(["tar", "-x", "-C", str(dest)], input=git("archive", sha, "modal_app", binary=True), check=True)
    app_dir = Path(dest) / "modal_app"
    for f, content in files.items():
        (app_dir / f).write_bytes(content)
    return app_dir


def latest_deploy(app):
    """部署历史里最新的一条;查不到返回空 dict(部署命令已经跑完,由调用方决定怎么说)。"""
    try:
        return dict(modal_json("app", "history", app)[0])
    except Exception as e:
        print(f"⚠ 查部署历史失败:{type(e).__name__}: {e}")
        return {}


def main(argv=None):
    ap = argparse.ArgumentParser(description="把一个已推送的提交部署到 Modal")
    ap.add_argument("ref")
    ap.add_argument("--app", help="默认是插件 config 里的生产 app")
    ap.add_argument("--comfyui-tag", help="默认取插件 config")
    ap.add_argument("--check", action="store_true", help="只做检查和准备,不部署")
    ap.add_argument("--force", action="store_true", help="紧急回退:生产有容器在跑也部署(在跑的任务可能被中断)")
    ap.add_argument("--use-local-state", action="store_true", help="紧急回退:不和生产比对,用本机现有的清单")
    args = ap.parse_args(argv)

    sys.path.insert(0, str(ROOT))
    import modal

    import modal_volume
    import node_sync
    if modal.__version__ != MODAL_SDK:
        sys.exit(f"Modal SDK 是 {modal.__version__},要用 {MODAL_SDK}(命令见本文件开头)")
    sha, version = resolve(args.ref)
    files, nodes, reqs, types = read_state()
    cfg = read_config()
    prod = cfg["modal_app_name"]
    app = prod if args.app is None else args.app
    if app != prod and not re.fullmatch(rf"{re.escape(prod)}(-[a-z0-9]+)+", app):   # 免得盖掉同账号下别的项目
        sys.exit(f"测试 app 的名字要以 {prod}- 开头,不能是 {app!r}")
    pin = (cfg.get("comfyui_tag_pin") or "").strip()
    tag = (args.comfyui_tag or "").strip() or pin or (cfg.get("comfyui_tag") or "").strip()
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):   # 空着的话 deploy_env 会落到一个很旧的默认版本
        sys.exit(f"ComfyUI 版本不对:{tag!r},用 --comfyui-tag vX.Y.Z 指定")
    if pin and tag != pin:
        print(f"⚠ {tag} 和 config 的 comfyui_tag_pin={pin} 不同,要长期用记得改 pin")
    if git("status", "--porcelain", "--untracked-files=no"):
        print("⚠ 工作区有没提交的改动:modal_app/ 里的不会被部署,根目录的 node_sync.py 等会影响本脚本自己")
    if app == prod and sha != git("rev-parse", "HEAD"):
        print("⚠ 部署的不是本机插件现在的版本:之后别从 ComfyUI 界面重新部署,会把这次的又盖掉")
    print(f"{sha[:7]} / {version} → {app}{'(生产)' if app == prod else ''}", flush=True)

    modal_volume.apply_token(cfg)   # 下面查询和部署用同一个账号
    # 要在查 /health 之前数容器:那次请求自己就会起一个
    tasks = require_production(cfg).get(app, ["0"])   # 测试 app 还没部署过就没有记录
    if tasks != ["0"] and not args.force:
        sys.exit(f"{app} 有 {'、'.join(tasks)} 个容器在跑,等空闲再来。刚查过 /health 或跑过 --check 的话等约两分钟;"
                 f"生产坏了要紧急回退就加 --force")
    if not args.use_local_state:
        require_same_as_production(cfg, nodes, reqs, types)

    env = node_sync.deploy_env({**cfg, "modal_app_name": app, "comfyui_tag": tag})
    env["MODAL_BRIDGE_VERSION"] = version
    env["MODAL_BRIDGE_SECRET"] = f"{prod}-secrets"   # 测试 app 也用生产的密钥
    print({k: env.get(k) for k in ("MODAL_BRIDGE_APP_NAME", "MODAL_BRIDGE_VOLUME", "MODAL_BRIDGE_COMFYUI_TAG", "MODAL_BRIDGE_VERSION",
                                   "MODAL_BRIDGE_DEFAULT_GPU", "MODAL_BRIDGE_SCALEDOWN", "MODAL_BRIDGE_SAGE_ATTENTION")}, flush=True)
    mark = f"{version}-{sha[:7]}-{uuid.uuid4().hex[:8]}"   # 每次都不同,才认得出线上是不是这一次的
    with tempfile.TemporaryDirectory(prefix="mb-deploy-") as td:
        app_dir = stage(sha, td, files)
        if args.check:
            print("检查通过,没有部署")
            return
        r = subprocess.run([sys.executable, "-m", "modal", "deploy", "--tag", mark, "modal_app.py"], cwd=app_dir, env=env, check=False)
    top = latest_deploy(app)
    print("线上最新部署:", {k: top.get(k) for k in ("version", "time_deployed", "client", "tag")})
    if top.get("tag") != mark:
        sys.exit(f"没看到这次的标签 {mark},不算部署成功(modal deploy 退出码 {r.returncode})。可能是部署失败、历史没刷新、"
                 f"别处又部署了,或内容没变被 Modal 跳过(上面会有 Deployment skipped)。先用 modal app history {app} 查清楚,别直接重跑")
    if app == prod:
        modal_volume.record_deployed_reqs(cfg, reqs)
    print("部署完成" if r.returncode == 0 else f"部署已经生效,但 modal deploy 最后报了错(退出码 {r.returncode}),看一下上面的输出")


if __name__ == "__main__":
    main()
