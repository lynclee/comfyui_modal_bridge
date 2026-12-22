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
紧急回退时的两个开关(平时别加):
    --force            生产有容器在跑、或查不到生产 app 时也部署。在跑的任务可能被中断
    --use-local-state  不和云端对账,直接用本机现有的三份文件。/health 或 Volume 读不到时用
查 /health 会起一个容器,所以跑完 --check 要等约两分钟再部署,不然会被当成有任务在跑。
部署生产前先通知下游会话;部署后跑一单金丝雀看 /status 的 bridge_version。
"""
import argparse
import json
import re
import shutil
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
    if not git("branch", "-r", "--contains", sha):
        sys.exit(f"{sha[:7]} 还没推送到远端(推过的话先 git fetch)")
    m = re.search(r'^version = "([^"]+)"', git("show", f"{sha}:pyproject.toml"), re.M)
    if not m:
        sys.exit(f"{sha[:7]} 的 pyproject.toml 里读不到版本号")
    return sha, m.group(1)


def require_state_files():
    """缺了 modal_image 会自己补一份空的 / 标准的,部署照样成功,云端却少东西 —— 所以在碰云端之前就停。"""
    missing = [f for f in STATE_FILES if not (ROOT / "modal_app" / f).is_file()]
    if missing:
        sys.exit(f"modal_app/ 下缺 {', '.join(missing)}。请在平时用来部署的那个插件目录里跑")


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
    base = data.get("modal_endpoint_base") or ""
    if not data.get("modal_app_name") or not base or "YOUR_WORKSPACE" in base:
        sys.exit("插件 config 里没有生产 app 的信息(modal_app_name / modal_endpoint_base),像是还没部署过")
    return {**config.DEFAULT_CONFIG, **data}


def stage(sha, dest):
    """把那个提交的 modal_app/ 展开到 dest,再放上当前的部署状态文件 → 展开后的 modal_app 目录。"""
    subprocess.run(["tar", "-x", "-C", str(dest)], input=git("archive", sha, "modal_app", binary=True), check=True)
    app_dir = Path(dest) / "modal_app"
    for f in STATE_FILES:
        shutil.copy2(ROOT / "modal_app" / f, app_dir / f)
    return app_dir


def modal_json(*args):
    r = subprocess.run([sys.executable, "-m", "modal", *args, "--json"], capture_output=True, text=True, timeout=120, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"modal {' '.join(args)} 失败:{r.stderr[-300:]}")
    return json.loads(r.stdout)


def require_idle(app):
    """生产没有容器在跑才放行。查不到这个 app 也停:多半是连错了 workspace,不能当成「没任务」。"""
    try:
        tasks = next((int(a.get("tasks") or 0) for a in modal_json("app", "list")
                      if a.get("description") == app and a.get("state") == "deployed"), None)
    except (RuntimeError, ValueError, TypeError, subprocess.TimeoutExpired) as e:
        sys.exit(f"{e}\n确认不了生产是否空闲(紧急回退加 --force)")
    if tasks is None:
        sys.exit(f"当前 Modal 账号下没有已部署的 {app},确认一下 token 和 workspace(紧急回退加 --force)")
    if tasks:
        sys.exit(f"生产有 {tasks} 个容器在跑,等空闲再来。刚查过 /health 或跑过 --check 的话等约两分钟;"
                 f"生产坏了要紧急回退就加 --force")


def sync_state(cfg):
    """节点清单、私有依赖和云端对齐 → 私有依赖清单。对不上就停,不替维护者决定用哪边的。"""
    import local_nodes
    import node_sync
    hint = "\n要以本机现有的清单为准,加 --use-local-state"
    try:
        rec = node_sync.reconcile_baked_with_cloud(cfg)
        if rec.unchecked or rec.drift:
            sys.exit(f"中止:节点清单和云端对不上\n{node_sync.drift_message(rec)}{hint}")
        reqs = local_nodes.volume_node_requirements(cfg, node_sync.read_local_node_reqs())
    except (node_sync.DeployBlocked, local_nodes.VolumeUnavailable) as e:
        sys.exit(f"中止:{type(e).__name__}: {e}{hint}")
    node_sync.write_local_node_reqs(reqs)
    print(f"{node_sync.drift_message(rec)}节点清单和云端一致(并回 {rec.added or '无'})", flush=True)
    return reqs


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
    require_state_files()
    cfg = read_config()
    prod = cfg["modal_app_name"]
    app = prod if args.app is None else args.app
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", app):
        sys.exit(f"app 名不对:{app!r}")
    pin = (cfg.get("comfyui_tag_pin") or "").strip()
    tag = (args.comfyui_tag or "").strip() or pin or (cfg.get("comfyui_tag") or "").strip()
    if not tag:   # 空着的话 deploy_env 会落到一个很旧的默认版本
        sys.exit("不知道云端该装哪个 ComfyUI 版本,用 --comfyui-tag 指定")
    if pin and tag != pin:
        print(f"⚠ {tag} 和 config 的 comfyui_tag_pin={pin} 不同,要长期用记得改 pin")
    if git("status", "--porcelain", "--untracked-files=no"):
        print("⚠ 工作区有没提交的改动:modal_app/ 里的不会被部署,根目录的 node_sync.py 等会影响本脚本自己")
    print(f"{sha[:7]} / {version} → {app}{'(生产)' if app == prod else ''}", flush=True)

    modal_volume.apply_token(cfg)   # 下面的 modal 子进程和 deploy 用同一个账号
    # 空闲检查必须在 sync_state 查 /health 之前:那次请求自己就会起一个容器
    if app == prod and not args.force:
        require_idle(prod)
    reqs = node_sync.read_local_node_reqs() if args.use_local_state else sync_state(cfg)
    print(f"要装的节点 {len(node_sync.read_baked_nodes())} 个,私有依赖 {len(reqs)} 条")

    env = node_sync.deploy_env({**cfg, "modal_app_name": app, "comfyui_tag": tag})
    env["MODAL_BRIDGE_VERSION"] = version
    env["MODAL_BRIDGE_SECRET"] = f"{prod}-secrets"   # 测试 app 也用生产的密钥
    print({k: env.get(k) for k in ("MODAL_BRIDGE_APP_NAME", "MODAL_BRIDGE_COMFYUI_TAG", "MODAL_BRIDGE_VERSION",
                                   "MODAL_BRIDGE_DEFAULT_GPU", "MODAL_BRIDGE_SCALEDOWN", "MODAL_BRIDGE_SAGE_ATTENTION")}, flush=True)
    with tempfile.TemporaryDirectory(prefix="mb-deploy-") as td:
        app_dir = stage(sha, td)
        if args.check:
            print("检查通过,没有部署")
            return
        r = subprocess.run([sys.executable, "-m", "modal", "deploy", "--tag", f"{version}-{sha[:7]}", "modal_app.py"],
                           cwd=app_dir, env=env, check=False)
    if r.returncode != 0:
        sys.exit("modal deploy 失败,线上仍是原来的版本")
    if app == prod:
        modal_volume.record_deployed_reqs(cfg, reqs)
    print("部署完成")
    try:   # 部署已经生效,这里查不到只是少打一行
        top = modal_json("app", "history", app)[0]
        print({k: top.get(k) for k in ("version", "time_deployed", "client", "tag")})
    except Exception as e:
        print(f"⚠ 查部署历史失败(不影响部署):{e}")


if __name__ == "__main__":
    main()
