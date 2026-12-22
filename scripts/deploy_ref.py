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

ComfyUI 版本取插件 config 的 comfyui_tag,要一起退的话加 --comfyui-tag(不改 config,记得自己改 pin)。
生产有容器在跑时会停下;生产已经坏了、容器一直不退时用 --force 跳过这项检查(在跑的任务可能被中断)。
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


def git(*args, root=ROOT, binary=False):
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    if r.returncode != 0:
        sys.exit(f"git {' '.join(args)} 失败:{r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout if binary else r.stdout.decode("utf-8").strip()


def resolve(ref, root=ROOT):
    """→ (完整 sha, 那个提交的插件版本号)。没推送的提交不让部署:生产跑的代码必须在远端找得到。"""
    sha = git("rev-parse", "--verify", f"{ref}^{{commit}}", root=root)
    if not git("branch", "-r", "--contains", sha, root=root):
        sys.exit(f"{sha[:7]} 还没推送到远端")
    m = re.search(r'^version = "([^"]+)"', git("show", f"{sha}:pyproject.toml", root=root), re.M)
    if not m:
        sys.exit(f"{sha[:7]} 的 pyproject.toml 里读不到版本号")
    return sha, m.group(1)


def stage(sha, dest, root=ROOT):
    """把那个提交的 modal_app/ 展开到 dest,再放上当前的部署状态文件 → 展开后的 modal_app 目录。"""
    missing = [f for f in STATE_FILES if not (root / "modal_app" / f).is_file()]
    if missing:   # 缺了 modal_image 会自己补一份空的 / 标准的,部署照样成功,云端却少东西 —— 所以在这里停
        sys.exit(f"modal_app/ 下缺 {', '.join(missing)}。请在平时用来部署的那个插件目录里跑")
    subprocess.run(["tar", "-x", "-C", str(dest)], input=git("archive", sha, "modal_app", root=root, binary=True), check=True)
    app_dir = Path(dest) / "modal_app"
    for f in STATE_FILES:
        shutil.copy2(root / "modal_app" / f, app_dir / f)
    return app_dir


def modal_json(*args):
    r = subprocess.run([sys.executable, "-m", "modal", *args, "--json"], capture_output=True, text=True, timeout=120, check=False)
    if r.returncode != 0:
        sys.exit(f"modal {' '.join(args)} 失败:{r.stderr[-300:]}")
    return json.loads(r.stdout)


def running_tasks(app):
    return next((int(a.get("tasks") or 0) for a in modal_json("app", "list")
                 if a.get("description") == app and a.get("state") == "deployed"), None)


def main(argv=None):
    ap = argparse.ArgumentParser(description="把一个已推送的提交部署到 Modal")
    ap.add_argument("ref")
    ap.add_argument("--app", help="默认是插件 config 里的生产 app")
    ap.add_argument("--comfyui-tag", help="默认取插件 config")
    ap.add_argument("--check", action="store_true", help="只做检查和准备,不部署")
    ap.add_argument("--force", action="store_true", help="生产有容器在跑也部署(在跑的任务可能被中断)")
    args = ap.parse_args(argv)

    sha, version = resolve(args.ref)
    import modal
    if modal.__version__ != MODAL_SDK:
        sys.exit(f"Modal SDK 是 {modal.__version__},要用 {MODAL_SDK}(命令见本文件开头)")
    sys.path.insert(0, str(ROOT))
    import config
    import local_nodes
    import modal_volume
    import node_sync

    cfg = dict(config.load_config())
    prod = cfg["modal_app_name"]
    app = args.app or prod
    print(f"{sha[:7]} / {version} → {app}{'(生产)' if app == prod else ''}", flush=True)
    # 空闲检查必须在下面查 /health 之前:那次请求自己就会起一个容器,放后面会误判成有任务在跑
    if app == prod and not args.force and running_tasks(prod):
        sys.exit("生产有在跑的容器,等空闲再来(生产坏了要紧急回退就加 --force)")

    node_sync.ensure_baked_file()
    try:
        rec = node_sync.reconcile_baked_with_cloud(cfg)
        print(node_sync.drift_message(rec) or f"节点清单和云端一致(并回 {rec.added or '无'})", flush=True)
        reqs = local_nodes.volume_node_requirements(cfg, node_sync.read_local_node_reqs())
    except (node_sync.DeployBlocked, local_nodes.VolumeUnavailable) as e:
        sys.exit(f"中止:{type(e).__name__}: {e}")
    node_sync.write_local_node_reqs(reqs)

    cfg["modal_app_name"] = app
    cfg["comfyui_tag"] = args.comfyui_tag or cfg.get("comfyui_tag")
    env = node_sync.deploy_env(cfg)
    env["MODAL_BRIDGE_VERSION"] = version
    if app != prod:
        env["MODAL_BRIDGE_SECRET"] = f"{prod}-secrets"
    print({k: env.get(k) for k in ("MODAL_BRIDGE_APP_NAME", "MODAL_BRIDGE_COMFYUI_TAG", "MODAL_BRIDGE_VERSION",
                                   "MODAL_BRIDGE_DEFAULT_GPU", "MODAL_BRIDGE_SCALEDOWN", "MODAL_BRIDGE_SAGE_ATTENTION")}, flush=True)
    with tempfile.TemporaryDirectory(prefix="mb-deploy-") as td:
        app_dir = stage(sha, td)
        if args.check:
            print("检查通过,没有部署")
            return
        r = subprocess.run([sys.executable, "-m", "modal", "deploy", "--tag", f"{version}-{sha[:7]}", "modal_app.py"],
                           cwd=app_dir, env=env, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        sys.exit(f"modal deploy 失败,线上仍是原来的版本:\n{(r.stdout + r.stderr)[-1500:]}")
    if app == prod:
        modal_volume.record_deployed_reqs(cfg, reqs)
    top = modal_json("app", "history", app)[0]
    print("部署完成:", {k: top.get(k) for k in ("version", "time_deployed", "client", "tag")})


if __name__ == "__main__":
    main()
