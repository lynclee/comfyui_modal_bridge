"""把任意一个已推送的提交部署到 Modal(生产或测试 app)。平时部署和回退走同一条路。

为什么需要它:当前 Modal 套餐不支持 `modal app rollback`(2026-12-22 实测被拒),回退只能用旧提交重新部署。
镜像缓存还在时约半分钟;缓存没了会重建,没钉版本的依赖可能漂移。

    RUN="uv run --no-project --with modal==1.5.4 --with python-socks --with aiohttp-socks --with aiohttp --with pyyaml python"
    $RUN scripts/deploy_ref.py HEAD --check                 # 只做检查,不部署
    $RUN scripts/deploy_ref.py HEAD                         # 部署到生产
    $RUN scripts/deploy_ref.py 7724a1a                      # 回退生产到旧提交
    $RUN scripts/deploy_ref.py HEAD --app comfyui-bridge-x  # 部署测试 app(共用生产的 Volume 和密钥,用完自己 stop)

要在装着插件的那个目录里跑:代码取自指定的提交,但有三份不进 git 的部署状态(节点清单、私有依赖、模型目录
映射)取当前的,少了哪份都会让云端悄悄缺节点或缺模型目录(2026-12-22 手工回退时就漏过模型目录映射)。
节点清单和私有依赖会先和云端对齐,所以 --check 也会访问一次云端,并可能更新本机这两份文件。

ComfyUI 版本依次取 --comfyui-tag、config 的 comfyui_tag_pin、comfyui_tag。
紧急回退时的两个开关(平时别加;都仍会核对当前账号下确实有这个生产 app):
    --force            生产有容器在跑也部署。在跑的任务可能被中断
    --use-local-state  不和云端对账,直接用本机现有的三份文件。/health 或 Volume 读不到时用
空闲检查只看那一刻有没有容器,看不到排队的单,所以部署生产前要先通知下游会话停止交单。
查 /health 会起一个容器,所以跑完 --check 要等约两分钟再部署,不然会被当成有任务在跑。
部署后跑一单金丝雀看 /status 的 bridge_version。
回退只换云端代码,本机插件还是新的:ComfyUI 界面里的 RunModal 会因为版本不同停下来提示重新部署,点了
(或自动重部署)就会把本机的新代码又推上去。修好之前别从界面部署;走 API 交单不受影响。
"""
import argparse
import ast
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODAL_SDK = "1.5.4"          # 历次生产部署用的版本;换版本要当成单独一次变更来验
# modal_app/ 下不进 git 的部署状态;和 .gitignore 对得上(tests/test_deploy_ref.py 盯着)
STATE_FILES = ("_custom_nodes_data.py", "_local_nodes_data.py", "extra_model_paths.yaml")


def git(*args, binary=False):
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, check=False)
    if r.returncode != 0:
        sys.exit(f"git {' '.join(args)} 失败:{r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout if binary else r.stdout.decode("utf-8").strip()


def resolve(ref):
    """→ (完整 sha, 那个提交的插件版本号)。没推送的提交不让部署:生产跑的代码必须在远端找得到。"""
    sha = git("rev-parse", "--verify", f"{ref}^{{commit}}")
    if not git("branch", "-r", "--list", "origin/*", "--contains", sha):
        sys.exit(f"{sha[:7]} 还没推送到远端(推过的话先 git fetch)")
    m = re.search(r'^version = "([^"]+)"', git("show", f"{sha}:pyproject.toml"), re.M)
    if not m:
        sys.exit(f"{sha[:7]} 的 pyproject.toml 里读不到版本号")
    # 很早的提交把 ComfyUI 版本写死、也不读私有依赖:部署会成功,但传进去的 tag 和清单都不起作用
    image = git("show", f"{sha}:modal_app/modal_image.py")
    unread = [x for x in ("MODAL_BRIDGE_COMFYUI_TAG", *(f.removesuffix(".py") for f in STATE_FILES)) if x not in image]
    if unread:
        sys.exit(f"{sha[:7]} 太早了,不认 {', '.join(unread)},不能用这个脚本部署")
    return sha, m.group(1)


def _list_literal(src, name):
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == name for t in node.targets):
            value = ast.literal_eval(node.value)
            if isinstance(value, list):
                return value
    raise ValueError(f"没有列表 {name}")


def read_state():
    """三份部署状态 → (文件内容, 私有依赖, 一行小结)。缺了、坏了都在这里停。

    modal_image 遇到缺失或读不懂的文件会当成空的 / 标准的,部署照样成功,云端却少东西。
    部署和登记都用这里读到的同一份内容,中途文件被别的进程改了也不受影响。"""
    files = {}
    for f in STATE_FILES:
        try:
            files[f] = (ROOT / "modal_app" / f).read_bytes()
        except FileNotFoundError:
            sys.exit(f"modal_app/ 下缺 {f}。请在平时用来部署的那个插件目录里跑")
    f = STATE_FILES[0]
    try:
        nodes = _list_literal(files[f], "CUSTOM_NODES")
        if not all(isinstance(n, dict) and n.get("name") and n.get("url") for n in nodes):
            raise ValueError("有节点缺 name 或 url")
        f = STATE_FILES[1]
        reqs = _list_literal(files[f], "LOCAL_NODE_REQS")
        if not all(isinstance(r, str) for r in reqs):
            raise ValueError("依赖不全是字符串")
        f = STATE_FILES[2]
        text = files[f].decode("utf-8")
        dirs = re.findall(r"^    \S+: models/", text, re.M)
        if "base_path: /comfy-volume/" not in text or not dirs:
            raise ValueError("没有 base_path 或模型目录")
    except (ValueError, SyntaxError) as e:
        sys.exit(f"modal_app/{f} 读不懂({type(e).__name__}: {e}),先修好再部署")
    return files, reqs, f"节点 {len(nodes)} 个,私有依赖 {len(reqs)} 条,模型目录 {len(dirs)} 个"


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
    app, base = data.get("modal_app_name") or "", (data.get("modal_endpoint_base") or "").rstrip("/")
    # 查 /health 会带上 bridge key,地址不对就不能发
    if not app or not re.fullmatch(rf"https://[a-z0-9-]+--{re.escape(app)}", base):
        sys.exit("插件 config 里的 modal_app_name / modal_endpoint_base 对不上(或还没部署过),"
                 "应该是 https://<workspace>--<app 名>")
    return {**config.DEFAULT_CONFIG, **data}


def stage(sha, dest, files):
    """把那个提交的 modal_app/ 展开到 dest,再放上部署状态文件 → 展开后的 modal_app 目录。"""
    subprocess.run(["tar", "-x", "-C", str(dest)], input=git("archive", sha, "modal_app", binary=True), check=True)
    app_dir = Path(dest) / "modal_app"
    for f, content in files.items():
        (app_dir / f).write_bytes(content)
    return app_dir


def modal_json(*args):
    r = subprocess.run([sys.executable, "-m", "modal", *args, "--json"], capture_output=True, text=True, timeout=120, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"modal {' '.join(args)} 失败:{r.stderr[-300:]}")
    return json.loads(r.stdout)


def require_idle(app, force):
    """当前账号下恰好有一个已部署的 app,而且没有容器在跑。查不到或读不懂都停,不能当成「没任务」。"""
    try:
        rows = [a for a in modal_json("app", "list") if a.get("description") == app and a.get("state") == "deployed"]
        tasks = [int(a["tasks"]) for a in rows]
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, subprocess.TimeoutExpired) as e:
        sys.exit(f"确认不了生产 app 的状态:{type(e).__name__}: {e}")
    if len(tasks) != 1:
        sys.exit(f"当前 Modal 账号下已部署的 {app} 有 {len(tasks)} 个,应该正好 1 个。确认一下 token 和 workspace")
    if tasks[0] and not force:
        sys.exit(f"生产有 {tasks[0]} 个容器在跑,等空闲再来。刚查过 /health 或跑过 --check 的话等约两分钟;"
                 f"生产坏了要紧急回退就加 --force")


def sync_state(cfg):
    """把云端独有的节点和私有依赖并回本机那两份文件。对不上就停,不替维护者决定用哪边的。

    比 GUI 部署严:那边要照顾第一次部署,/health 404 会当成「还没部署过」;这里生产一定存在。"""
    import health_client
    import local_nodes
    import node_sync

    def stop(why):
        sys.exit(f"中止:{why}\n要以本机现有的清单为准,加 --use-local-state")
    try:
        info = health_client.fetch(cfg)
        if (info.get("app"), info.get("volume")) != (cfg["modal_app_name"], cfg["modal_volume_name"]):
            stop(f"/health 报的是 app={info.get('app')}、volume={info.get('volume')},和插件 config 不一致")
        cloud = {n for n in info.get("custom_nodes") or []}
        known = {n.get("name") for n in info.get("custom_nodes_manifest") or [] if n.get("url")}
        if "custom_nodes" not in info or cloud - known:
            stop(f"云端没报全节点来源:{', '.join(sorted(cloud - known)) or '没有节点清单'}")
        rec = node_sync.reconcile_baked_with_cloud(cfg)
        if rec.unchecked or rec.drift:
            stop(f"节点清单和云端对不上\n{node_sync.drift_message(rec)}")
        lost = cloud - {n.get("name") for n in node_sync.read_baked_nodes()}
        if lost:
            stop(f"云端的节点没能并回本机清单:{', '.join(sorted(lost))}")
        had = node_sync.read_local_node_reqs()
        reqs = local_nodes.volume_node_requirements(cfg, had)
    except (health_client.HealthUnavailable, node_sync.DeployBlocked, local_nodes.VolumeUnavailable) as e:
        stop(f"{type(e).__name__}: {e}")
    if had and not reqs:
        stop(f"Volume 上一条私有依赖都没有,本机清单里有 {len(had)} 条")
    node_sync.write_local_node_reqs(reqs)
    print(f"{node_sync.drift_message(rec)}节点清单和云端一致(并回 {rec.added or '无'})", flush=True)


def latest_deploy(app):
    """部署历史里最新的一条;查不到返回空 dict(部署命令已经跑完,这里不能再让它报失败)。"""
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
    ap.add_argument("--use-local-state", action="store_true", help="紧急回退:不和云端对账,用本机现有的清单")
    args = ap.parse_args(argv)

    sys.path.insert(0, str(ROOT))
    import modal

    import modal_volume
    import node_sync
    if modal.__version__ != MODAL_SDK:
        sys.exit(f"Modal SDK 是 {modal.__version__},要用 {MODAL_SDK}(命令见本文件开头)")
    sha, version = resolve(args.ref)
    files, reqs, summary = read_state()
    cfg = read_config()
    prod = cfg["modal_app_name"]
    app = prod if args.app is None else args.app
    if app != prod and not re.fullmatch(rf"{re.escape(prod)}(-[a-z0-9]+)+", app):   # 免得盖掉同账号下别的项目
        sys.exit(f"测试 app 的名字要以 {prod}- 开头,不能是 {app!r}")
    pin = (cfg.get("comfyui_tag_pin") or "").strip()
    tag = (args.comfyui_tag or "").strip() or pin or (cfg.get("comfyui_tag") or "").strip()
    if not tag:   # 空着的话 deploy_env 会落到一个很旧的默认版本
        sys.exit("不知道云端该装哪个 ComfyUI 版本,用 --comfyui-tag 指定")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", tag):   # 会拼进镜像的构建命令
        sys.exit(f"ComfyUI 版本不对:{tag!r}")
    if pin and tag != pin:
        print(f"⚠ {tag} 和 config 的 comfyui_tag_pin={pin} 不同,要长期用记得改 pin")
    if git("status", "--porcelain", "--untracked-files=no"):
        print("⚠ 工作区有没提交的改动:modal_app/ 里的不会被部署,根目录的 node_sync.py 等会影响本脚本自己")
    print(f"{sha[:7]} / {version} → {app}{'(生产)' if app == prod else ''}", flush=True)

    modal_volume.apply_token(cfg)   # 下面的 modal 子进程和 deploy 用同一个账号
    # 空闲检查必须在 sync_state 查 /health 之前:那次请求自己就会起一个容器
    if app == prod:
        require_idle(prod, args.force)
    if not args.use_local_state:
        sync_state(cfg)
        files, reqs, summary = read_state()
    print("要部署的:", summary)
    if app == prod and version != node_sync.plugin_version():
        print(f"⚠ 本机插件是 {node_sync.plugin_version()},部署后和云端版本不同:别从 ComfyUI 界面重新部署,会把这次的又盖掉")

    env = node_sync.deploy_env({**cfg, "modal_app_name": app, "comfyui_tag": tag})
    env["MODAL_BRIDGE_VERSION"] = version
    env["MODAL_BRIDGE_SECRET"] = f"{prod}-secrets"   # 测试 app 也用生产的密钥
    print({k: env.get(k) for k in ("MODAL_BRIDGE_APP_NAME", "MODAL_BRIDGE_COMFYUI_TAG", "MODAL_BRIDGE_VERSION",
                                   "MODAL_BRIDGE_DEFAULT_GPU", "MODAL_BRIDGE_SCALEDOWN", "MODAL_BRIDGE_SAGE_ATTENTION")}, flush=True)
    with tempfile.TemporaryDirectory(prefix="mb-deploy-") as td:
        app_dir = stage(sha, td, files)
        if args.check:
            print("检查通过,没有部署")
            return
        mark = f"{version}-{sha[:7]}"
        r = subprocess.run([sys.executable, "-m", "modal", "deploy", "--tag", mark, "modal_app.py"], cwd=app_dir, env=env, check=False)
    top = latest_deploy(app)
    print("线上最新部署:", {k: top.get(k) for k in ("version", "time_deployed", "client", "tag")})
    if r.returncode != 0:
        sys.exit("modal deploy 报错。多半没换上,但以上面这条为准:tag 是这次的就说明其实已经生效")
    if top.get("tag") != mark:
        sys.exit(f"部署命令成功了,但确认不了线上就是 {mark}:可能查询失败,也可能别处又部署了。查清楚再继续")
    if app == prod:
        modal_volume.record_deployed_reqs(cfg, reqs)
    print("部署完成")


if __name__ == "__main__":
    main()
